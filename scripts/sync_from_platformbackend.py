#!/usr/bin/env python3
"""Sync generated Docs content from PlatformBackend.

This script keeps the post-restructure Docs IA intact. It refreshes generated
OpenAPI specs and localized guide/MCP pages, but it does not regenerate the
whole site or overwrite docs.json.
"""

from __future__ import annotations

import argparse
import copy
import html
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from http.client import RemoteDisconnected
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

START = time.time()

BASE_URL = "https://api.acedata.cloud"
DOCUMENTS_URL = "https://platform.acedata.cloud/api/v1/documents/"
SHARED_GUIDE_ALIASES = {"kling_assets": ("kling_elements", "kling_voices")}
TRANSACTION_FILE = ".docs-sync-transaction.json"
BACKUP_DIR = ".docs-sync-backup"
EXACT_MAP_PATH = Path(__file__).parent / "data" / "coding-docs-map.json"
DIGITALHUMAN_OPENAPI = Path("openapi/digitalhuman.json")
LEGACY_FACE_OPENAPI = Path("openapi/face.json")
LEGACY_FACE_PATHS = frozenset({
    "/face/analyze", "/face/beautify", "/face/cartoon", "/face/change-age",
    "/face/change-gender", "/face/detect-live", "/face/swap",
})
LEGACY_FACE_FIELDS = {
    "/face/detect-live": "face_model_version",
    "/face/swap": "async",
}
GUIDE_DESCRIPTIONS = {
    "zh-Hans": "{service} 集成指南 - Ace Data Cloud",
    "zh-Hant": "{service} 整合指南 - Ace Data Cloud",
    "en": "{service} integration guide - Ace Data Cloud",
}

LANGUAGE_SOURCE_DIRS: dict[str, str] = {
    "zh-Hans": "zh-CN",
    "zh-Hant": "zh-tw",
    "en": "en",
    "ja": "ja",
    "ko": "ko",
    "es": "es",
    "fr": "fr",
    "de": "de",
    "pt": "pt",
    "ru": "ru",
    "ar": "ar",
    "it": "it",
    "sv": "sv",
    "uk": "uk",
    "pl": "pl",
    "el": "el",
    "fi": "fi",
    "sr": "sr",
}

EXCLUDED_SERVICES = {
    "chatdoc",
    "digitalhuman",
    "pika",
    "pixverse",
    "riffusion",
    "udio",
}
DOC_ONLY_SERVICES = {"coding", "platform"}

# Hold these operations even when the Backend mapping has not yet refreshed.
PRIVATE_API_PATHS = {
    "/kling/apparel",
    "/kling/virtual-try-on",
    "/kling/voices",
    "/kling/elements",
}

SKIP_DOC_KEYS = {
    "acedataext",
    # These endpoints are private pending successful production acceptance.
    "kling_apparel",
    "kling_virtual_try_on",
    "kling_assets",
    "application_remaining_amount",
    "nexior_vercel_deployment",
    "acedatacloud_chat_api_integration_article",
    "tw_comments",
    "tw_posts",
    "tw_users",
    "pika_tasks",
    "pika_videos",
    "pixverse_character",
    "pixverse_tasks",
    "pixverse_videos",
    "riffusion_audios",
    "riffusion_tasks",
    "riffusion_upload",
    "udio_audios",
    "udio_tasks",
}

VALID_SCHEMA_KEYS = {
    "$ref",
    "additionalProperties",
    "allOf",
    "anyOf",
    "const",
    "default",
    "deprecated",
    "description",
    "discriminator",
    "enum",
    "example",
    "examples",
    "exclusiveMaximum",
    "exclusiveMinimum",
    "format",
    "items",
    "maximum",
    "maxItems",
    "maxLength",
    "maxProperties",
    "minimum",
    "minItems",
    "minLength",
    "minProperties",
    "multipleOf",
    "not",
    "nullable",
    "oneOf",
    "pattern",
    "properties",
    "readOnly",
    "required",
    "title",
    "type",
    "uniqueItems",
    "writeOnly",
}


def log(message: str) -> None:
    elapsed = time.time() - START
    print(f"[{elapsed:6.1f}s] {message}", flush=True)


def load_json(path: Path) -> Any:
    with path.open(encoding="utf-8") as file:
        return json.load(file)


def load_denylist(*, required: bool = False) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    groups: dict[str, list[str]] = {"identifier": [], "host": [], "term": []}
    for raw in os.environ.get("PUBLIC_EXAMPLE_DENYLIST", "").splitlines():
        kind, separator, value = raw.strip().partition(":")
        if separator and kind in groups and value.strip():
            groups[kind].append(value.strip().casefold().removeprefix("*."))
    result = tuple(groups["identifier"]), tuple(groups["host"]), tuple(groups["term"])
    if required and any(not values for values in result):
        raise RuntimeError("PUBLIC_EXAMPLE_DENYLIST is required")
    return result


def decode_layers(value: str, limit: int = 3) -> str:
    decoded = value
    for _ in range(limit):
        next_value = html.unescape(unquote(decoded))
        if next_value == decoded:
            return decoded
        decoded = next_value
    if html.unescape(unquote(decoded)) != decoded:
        raise ValueError("encoding depth exceeds limit")
    return decoded


def response_blocks(content: str) -> list[str]:
    blocks: list[str] = []
    fence_re = re.compile(r"^(?P<prefix>(?:\s*>\s?|\s*(?:[-+*]|\d+[.)])\s+)*\s{0,3})(?P<fence>`{3,}|~{3,})(?P<info>.*)$")
    opened = None
    body: list[str] = []
    offset = 0
    for line in content.splitlines(keepends=True):
        match = fence_re.match(line.rstrip("\r\n"))
        if opened is None:
            if match:
                opened = (match.group("fence")[0], len(match.group("fence")), offset, match.group("prefix"))
                body = []
        else:
            marker, length, start, prefix = opened
            continuation = line[: len(prefix)]
            same = not prefix or continuation == prefix or continuation.isspace()
            if match and same and match.group("fence")[0] == marker and len(match.group("fence")) >= length and not match.group("info").strip():
                context = content[max(0, start - 200) : start]
                if re.search(r"(?:response|result|output|返回|响应|结果)", context, re.IGNORECASE):
                    blocks.append("".join(body))
                opened = None
                body = []
            else:
                body.append(line[len(prefix) :] if prefix and (line.startswith(prefix) or continuation.isspace()) else line)
        offset += len(line)
    return blocks


def contains_host(content: str, hosts: tuple[str, ...]) -> bool:
    for url in re.findall(r"https?://[^\s\"'<>]+", content, re.IGNORECASE):
        try:
            hostname = (urlsplit(url).hostname or "").rstrip(".").casefold()
        except ValueError:
            continue
        if any(hostname == host or hostname.endswith(f".{host}") for host in hosts):
            return True
    return False


def sanitize_artifact_values(value: Any, counters: dict[str, int], field: str | None = None) -> Any:
    if isinstance(value, dict):
        return {key: sanitize_artifact_values(item, counters, key) for key, item in value.items()}
    if isinstance(value, list):
        return [sanitize_artifact_values(item, counters, field) for item in value]
    if not isinstance(value, str) or not field or not invalid_artifact_urls(value, field):
        return value
    lowered = field.casefold()
    kind = "video" if "video" in lowered else "audio" if "audio" in lowered or "voice" in lowered else "image"
    counters[kind] += 1
    bases = {
        "image": "https://cdn.acedata.cloud/e724d7f13d.png",
        "video": "https://cdn.acedata.cloud/assets/examples/gemini/04a043bd-6b23-4b4e-945c-ce48158c3eee-3a89912507c7.mp4",
        "audio": "https://cdn.acedata.cloud/assets/examples/fish/5ade0339-5f11-487e-aacc-06a908271706-8e3fcb0e5547.mp3",
    }
    return f"{bases[kind]}?example={kind}-{counters[kind]:03d}"


def neutralize_response_terms(content: str, terms: tuple[str, ...], sanitize_artifacts: bool = True) -> str:
    pattern = re.compile(r"^(`{3,}|~{3,})[^\n]*\n(.*?)^\1\s*$", re.MULTILINE | re.DOTALL)
    pieces: list[str] = []
    cursor = 0
    for match in pattern.finditer(content):
        context = content[max(0, match.start() - 200) : match.start()]
        body = match.group(2)
        if re.search(r"(?:response|result|output|返回|响应|结果)", context, re.IGNORECASE):
            for term in terms:
                body = re.sub(re.escape(term), "model service", body, flags=re.IGNORECASE)
            if sanitize_artifacts:
                try:
                    payload = json.loads(body)
                except json.JSONDecodeError:
                    pass
                else:
                    payload = sanitize_artifact_values(payload, {"image": 0, "video": 0, "audio": 0})
                    body = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        pieces.extend((content[cursor : match.start(2)], body))
        cursor = match.end(2)
    pieces.append(content[cursor:])
    return "".join(pieces)


RETIRED_PUBLIC_ASSETS = {
    "https://platform2.cdn.acedata.cloud/fish/64adc04b-c196-4a0f-9070-222ba101ce6c.wav":
        "https://cdn.acedata.cloud/assets/examples/fish/64adc04b-c196-4a0f-9070-222ba101ce6c-fc50de38c165.wav",
}


def neutralize_generated_tree(root: Path, denylist: tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]) -> None:
    terms = denylist[2]
    for path in root.rglob("*"):
        if path.is_file() and path.suffix.casefold() in {".md", ".mdx"}:
            content = path.read_text(encoding="utf-8")
            for old_url, new_url in RETIRED_PUBLIC_ASSETS.items():
                content = content.replace(old_url, new_url)
            relative = str(path.relative_to(root))
            content_result = any(name in relative for name in ("serp_google", "tw_comments", "tw_posts", "tw_users"))
            updated = neutralize_response_terms(content, terms, sanitize_artifacts=not content_result)
            if updated != content:
                path.write_text(updated, encoding="utf-8")


def invalid_artifact_urls(value: Any, field: str | None = None) -> bool:
    if isinstance(value, dict):
        return any(invalid_artifact_urls(item, key) for key, item in value.items())
    if isinstance(value, list):
        return any(invalid_artifact_urls(item, field) for item in value)
    if not isinstance(value, str) or not field or not field.casefold().endswith(("_url", "_urls")):
        return False
    if field.casefold() in {"callback_url", "webhook_url", "payment_url", "expanded_url", "display_url", "site_url"} or not value.strip():
        return False
    try:
        parsed = urlsplit(decode_layers(value))
    except ValueError:
        return True
    host = (parsed.hostname or "").rstrip(".").casefold()
    if parsed.scheme.casefold() != "https" or host not in {"cdn.acedata.cloud", "cdn.acedata2.cloud", "platform.cdn.acedata.cloud", "suro.id"}:
        return True
    path = parsed.path.casefold()
    return path.startswith("/examples/") and not path.startswith("/assets/examples/")


def invalid_openapi_response_artifact_urls(spec: Any) -> bool:
    if not isinstance(spec, dict):
        return True
    for path_item in spec.get("paths", {}).values():
        if not isinstance(path_item, dict):
            continue
        for operation in path_item.values():
            if isinstance(operation, dict) and invalid_artifact_urls(operation.get("responses", {})):
                return True
    return False


def find_generated_tree_violations(root: Path, denylist: tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]) -> list[str]:
    findings: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.casefold() not in {".json", ".md", ".mdx"}:
            continue
        relative = str(path.relative_to(root))
        try:
            raw_content = path.read_text(encoding="utf-8")
            content = decode_layers(raw_content).casefold()
        except ValueError:
            findings.append(f"{relative} [undecodable]")
            continue
        identifiers, hosts, terms = denylist
        categories: list[str] = []
        if any(re.search(rf"(?<![\w-]){re.escape(value)}(?![\w-])", content) for value in identifiers):
            categories.append("identifier")
        if contains_host(content, hosts):
            categories.append("host")
        if path.suffix.casefold() == ".json" and relative.startswith("openapi/"):
            has_term = any(term in content for term in terms)
        else:
            has_term = any(term in block.casefold() for block in response_blocks(content) for term in terms)
        if has_term:
            categories.append("term")
        invalid_url = False
        if path.suffix.casefold() == ".json" and relative.startswith("openapi/"):
            try:
                invalid_url = invalid_openapi_response_artifact_urls(json.loads(raw_content))
            except json.JSONDecodeError:
                invalid_url = True
        elif not any(name in relative for name in ("serp_google", "tw_comments", "tw_posts", "tw_users")):
            for block in response_blocks(raw_content):
                try:
                    payload = json.loads(block)
                except json.JSONDecodeError:
                    continue
                invalid_url = invalid_url or invalid_artifact_urls(payload)
        if invalid_url:
            categories.append("artifact-url")
        if categories:
            findings.append(f"{relative} [{','.join(categories)}]")
    return findings


def validate_generated_tree(root: Path, denylist: tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]) -> None:
    findings = find_generated_tree_violations(root, denylist)
    if findings:
        details = "\n".join(f"  - {finding}" for finding in findings)
        raise RuntimeError(f"Generated customer-facing tree contains managed values in {len(findings)} file(s):\n{details}")


def write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def fsync_dir(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_write_json(path: Path, data: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
        file.flush()
        os.fsync(file.fileno())
    os.replace(temporary, path)
    fsync_dir(path.parent)


def transaction_paths(output_dir: Path) -> tuple[Path, Path]:
    return output_dir.parent / TRANSACTION_FILE, output_dir.parent / BACKUP_DIR


def validate_manifest(manifest: Any) -> None:
    phases = {"initializing", "publishing", "committed"}
    states = {"pending", "backing_up", "backed_up", "publishing", "published", "restoring", "restored"}
    if not isinstance(manifest, dict) or manifest.get("phase") not in phases or not isinstance(manifest.get("items"), list):
        raise RuntimeError("Invalid Docs sync transaction manifest")
    seen: set[str] = set()
    for item in manifest["items"]:
        if not isinstance(item, dict) or not isinstance(item.get("relative"), str) or not isinstance(item.get("had_target"), bool) or item.get("state") not in states:
            raise RuntimeError("Invalid Docs sync transaction item")
        relative = Path(item["relative"])
        parts = relative.parts
        allowed = relative in {Path("openapi"), Path("docs.json")} or (len(parts) == 2 and parts[0] in LANGUAGE_SOURCE_DIRS and parts[1] in {"guides", "mcp", "api-reference.mdx"})
        if relative.is_absolute() or ".." in parts or not allowed or item["relative"] in seen:
            raise RuntimeError("Unsafe Docs sync transaction path")
        seen.add(item["relative"])


def restore_transaction(output_dir: Path) -> None:
    manifest_path, backup_root = transaction_paths(output_dir)
    if not manifest_path.exists():
        if backup_root.exists():
            if any(backup_root.iterdir()):
                raise RuntimeError("Docs sync recovery found backup without manifest")
            backup_root.rmdir()
        return
    manifest = load_json(manifest_path)
    validate_manifest(manifest)
    if manifest.get("phase") == "committed":
        shutil.rmtree(backup_root, ignore_errors=True)
        fsync_dir(backup_root.parent)
        manifest_path.unlink(missing_ok=True)
        fsync_dir(manifest_path.parent)
        return
    errors: list[str] = []
    for item in reversed(manifest.get("items", [])):
        target = output_dir / item["relative"]
        backup = backup_root / item["relative"]
        try:
            if item.get("had_target"):
                if backup.exists():
                    item["state"] = "restoring"
                    atomic_write_json(manifest_path, manifest)
                    if target.exists():
                        shutil.rmtree(target) if target.is_dir() else target.unlink()
                        fsync_dir(target.parent)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(backup, target)
                    fsync_dir(target.parent)
                elif item.get("state") == "restoring" and target.exists():
                    pass
                elif item.get("state") in {"backed_up", "publishing", "published", "restoring"}:
                    raise FileNotFoundError(str(backup))
                elif not target.exists():
                    raise FileNotFoundError(str(target))
            elif item.get("state") in {"publishing", "published", "restoring"} and target.exists():
                shutil.rmtree(target) if target.is_dir() else target.unlink()
                fsync_dir(target.parent)
            item["state"] = "restored"
            atomic_write_json(manifest_path, manifest)
        except (OSError, ValueError) as exc:
            errors.append(type(exc).__name__)
    if errors:
        raise RuntimeError(f"Docs sync recovery incomplete for {len(errors)} item(s)")
    shutil.rmtree(backup_root, ignore_errors=True)
    fsync_dir(backup_root.parent)
    manifest_path.unlink(missing_ok=True)
    fsync_dir(manifest_path.parent)


def publish_generated_tree(staging_dir: Path, output_dir: Path, managed: list[Path]) -> None:
    restore_transaction(output_dir)
    manifest_path, backup_root = transaction_paths(output_dir)
    manifest = {
        "phase": "initializing",
        "items": [
            {"relative": str(path), "had_target": (output_dir / path).exists(), "state": "pending"}
            for path in managed
        ]
    }
    atomic_write_json(manifest_path, manifest)
    backup_root.mkdir(parents=True, exist_ok=False)
    fsync_dir(backup_root.parent)
    manifest["phase"] = "publishing"
    atomic_write_json(manifest_path, manifest)
    try:
        for item in manifest["items"]:
            relative = Path(item["relative"])
            target = output_dir / relative
            staged = staging_dir / relative
            backup = backup_root / relative
            if item["had_target"]:
                backup.parent.mkdir(parents=True, exist_ok=True)
                fsync_dir(backup.parent.parent if backup.parent != backup_root else backup_root)
                item["state"] = "backing_up"
                atomic_write_json(manifest_path, manifest)
                os.replace(target, backup)
                fsync_dir(target.parent)
                fsync_dir(backup.parent)
                item["state"] = "backed_up"
                atomic_write_json(manifest_path, manifest)
            if staged.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                item["state"] = "publishing"
                atomic_write_json(manifest_path, manifest)
                os.replace(staged, target)
                fsync_dir(staged.parent)
                fsync_dir(target.parent)
                item["state"] = "published"
                atomic_write_json(manifest_path, manifest)
        manifest["phase"] = "committed"
        atomic_write_json(manifest_path, manifest)
        shutil.rmtree(backup_root)
        fsync_dir(backup_root.parent)
        manifest_path.unlink()
        fsync_dir(manifest_path.parent)
    except BaseException:
        restore_transaction(output_dir)
        raise


def normalize(value: str) -> str:
    return value.lower().replace("-", "").replace("_", "")


def yaml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def title_from_t_key(key: str) -> str:
    for prefix in ("api_description_", "service_title_", "service_description_"):
        if key.startswith(prefix):
            key = key[len(prefix) :]
            break
    return key.replace("_", " ").title()


def resolve_t_keys(value: Any, english: dict[str, str] | None = None) -> Any:
    if isinstance(value, str):
        return re.sub(r"\$t\(([^)]+)\)", lambda match: (english or {}).get(match[1], title_from_t_key(match[1])), value)
    if isinstance(value, dict):
        english = value.get("x-english-translations", english)
        return {
            key: resolve_t_keys(item, english) for key, item in value.items()
            if key not in {"translations", "x-english-translations"}
        }
    if isinstance(value, list):
        return [resolve_t_keys(item, english) for item in value]
    return value


def clean_schema(value: Any) -> Any:
    if isinstance(value, list):
        return [clean_schema(item) for item in value]
    if not isinstance(value, dict):
        return value

    cleaned: dict[str, Any] = {}
    for key, item in value.items():
        if key not in VALID_SCHEMA_KEYS and not key.startswith("x-"):
            continue
        if key == "type" and item == "float":
            cleaned["type"] = "number"
            cleaned.setdefault("format", "float")
        elif key == "type" and item == "int":
            cleaned["type"] = "integer"
        elif key == "const":
            cleaned["enum"] = [item]
        elif key in {"exclusiveMinimum", "exclusiveMaximum"} and isinstance(item, (int, float)) and not isinstance(item, bool):
            bound = "minimum" if key == "exclusiveMinimum" else "maximum"
            cleaned[bound] = item
            cleaned[key] = True
        elif key in {"items", "additionalProperties", "not"}:
            cleaned[key] = clean_schema(item)
        elif key == "properties" and isinstance(item, dict):
            cleaned[key] = {name: clean_schema(schema) for name, schema in item.items()}
        elif key in {"oneOf", "allOf", "anyOf"}:
            cleaned[key] = clean_schema(item)
        else:
            cleaned[key] = item

    if cleaned.get("required") == []:
        cleaned.pop("required")
    return cleaned


def clean_media_type(media_type: dict[str, Any], valid_keys: set[str]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    has_examples = isinstance(media_type.get("examples"), dict)
    for key, item in media_type.items():
        if key not in valid_keys or (key == "example" and has_examples):
            continue
        if key == "schema":
            cleaned[key] = clean_schema(item)
        elif key == "examples" and isinstance(item, dict):
            cleaned[key] = {
                name: example
                if isinstance(example, dict) and any(field in example for field in ("value", "$ref", "externalValue", "summary", "description"))
                else {"value": example}
                for name, example in item.items()
            }
        else:
            cleaned[key] = item
    return cleaned


def clean_openapi_spec(spec: dict[str, Any]) -> dict[str, Any]:
    response_keys = {"description", "headers", "content", "links"}
    request_body_keys = {"description", "content", "required"}
    media_type_keys = {"schema", "example", "examples", "encoding"}
    cleaned = dict(spec)
    cleaned_paths: dict[str, Any] = {}

    for path, path_item in spec.get("paths", {}).items():
        if not isinstance(path_item, dict):
            cleaned_paths[path] = path_item
            continue
        next_path_item: dict[str, Any] = {}
        for method, operation in path_item.items():
            if not isinstance(operation, dict):
                next_path_item[method] = operation
                continue
            next_operation = dict(operation)

            request_body = next_operation.get("requestBody")
            if isinstance(request_body, dict):
                next_request_body = {
                    key: item for key, item in request_body.items() if key in request_body_keys or key.startswith("x-")
                }
                if isinstance(next_request_body.get("content"), dict):
                    next_request_body["content"] = {
                        content_type: clean_media_type(media_type, media_type_keys)
                        for content_type, media_type in next_request_body["content"].items()
                        if isinstance(media_type, dict)
                    }
                next_operation["requestBody"] = next_request_body

            responses = next_operation.get("responses")
            if isinstance(responses, dict):
                next_responses: dict[str, Any] = {}
                for status_code, response in responses.items():
                    if not isinstance(response, dict):
                        next_responses[status_code] = response
                        continue
                    next_response = {key: item for key, item in response.items() if key in response_keys or key.startswith("x-")}
                    next_response.setdefault("description", "Response")
                    if isinstance(next_response.get("content"), dict):
                        next_response["content"] = {
                            content_type: clean_media_type(media_type, media_type_keys)
                            for content_type, media_type in next_response["content"].items()
                            if isinstance(media_type, dict)
                        }
                    next_responses[status_code] = next_response
                next_operation["responses"] = next_responses

            parameters = next_operation.get("parameters")
            if isinstance(parameters, list):
                next_operation["parameters"] = [
                    {key: clean_schema(item) if key == "schema" else item for key, item in parameter.items()}
                    for parameter in parameters
                    if isinstance(parameter, dict)
                ]

            next_path_item[method] = next_operation
        cleaned_paths[path] = next_path_item

    cleaned["paths"] = cleaned_paths
    components = cleaned.get("components")
    if isinstance(components, dict) and isinstance(components.get("schemas"), dict):
        cleaned["components"] = dict(components)
        cleaned["components"]["schemas"] = {
            name: clean_schema(schema) for name, schema in components["schemas"].items()
        }
    return inline_path_refs(cleaned)


def inline_path_refs(spec: dict[str, Any]) -> dict[str, Any]:
    """Inline any ``$ref`` that points into ``#/paths/...``.

    Such cross-operation refs (e.g. one model's requestBody reusing another's
    schema) are non-idiomatic targets that Mintlify's OpenAPI validator rejects,
    failing the entire docs build. A single bad spec silently froze the whole
    site for weeks. Resolving these refs to self-contained schemas keeps every
    generated spec valid no matter how the upstream source was authored. No-op
    for specs without such refs.
    """

    def resolve(ref: str) -> Any:
        cur: Any = spec
        for token in unquote(ref)[2:].split("/"):
            cur = cur[token.replace("~1", "/").replace("~0", "~")]
        return cur

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/paths/"):
                try:
                    return walk(copy.deepcopy(resolve(ref)))
                except (KeyError, TypeError):
                    return node
            return {key: walk(value) for key, value in node.items()}
        if isinstance(node, list):
            return [walk(item) for item in node]
        return node

    return walk(spec)


def path_short_title(path: str, method: str) -> str:
    segments = [segment for segment in path.strip("/").split("/") if segment]
    if len(segments) > 1:
        segments = segments[1:]
    title = " ".join(segment.replace("-", " ").replace("_", " ") for segment in segments).title()
    return title or f"{method.upper()} {path}"


def clean_verbose_summaries(spec: dict[str, Any]) -> None:
    for path, methods in spec.get("paths", {}).items():
        if not isinstance(methods, dict):
            continue
        for method, operation in methods.items():
            if not isinstance(operation, dict):
                continue
            summary = operation.get("summary", "")
            if isinstance(summary, str) and len(summary) > 80:
                operation.setdefault("description", summary)
                operation["summary"] = path_short_title(path, method)


def collect_page_paths(value: Any, result: list[str]) -> None:
    if isinstance(value, str):
        result.append(value)
    elif isinstance(value, list):
        for item in value:
            collect_page_paths(item, result)
    elif isinstance(value, dict):
        for item in value.values():
            collect_page_paths(item, result)


def discoverable_openapi_specs(root: Path) -> list[Path]:
    return sorted(path for path in (root / "openapi").glob("*.json") if path.relative_to(root) != LEGACY_FACE_OPENAPI)


def get_documented_service_aliases(output_dir: Path) -> set[str]:
    aliases = {path.stem for path in discoverable_openapi_specs(output_dir)}
    docs_json = load_json(output_dir / "docs.json")
    page_paths: list[str] = []
    collect_page_paths(docs_json.get("navigation", {}), page_paths)
    for page_path in page_paths:
        parts = page_path.split("/")
        if "guides" not in parts:
            continue
        index = parts.index("guides")
        if index + 1 < len(parts) and len(parts) > index + 2:
            aliases.add(parts[index + 1])
    return aliases


def load_services(backend_dir: Path, documented_aliases: set[str]) -> list[dict[str, Any]]:
    services = load_json(backend_dir / "cost" / "service_api_mapping.json")
    return [
        service
        for service in services
        if service.get("alias") not in EXCLUDED_SERVICES
        and (not service.get("private") or service.get("alias") in documented_aliases)
    ]


def load_openapi_spec(backend_dir: Path, api_id: str) -> dict[str, Any] | None:
    path = backend_dir / "openapi" / f"{api_id}.json"
    if not path.exists():
        return None
    return load_json(path)


def merge_openapi_specs(backend_dir: Path, service: dict[str, Any]) -> dict[str, Any] | None:
    apis = service.get("apis") or []
    if not apis:
        return None

    display_name = service.get("display_name") or service.get("alias", "API")
    merged: dict[str, Any] = {
        "openapi": "3.0.0",
        "info": {
            "title": display_name,
            "version": "1.0.0",
            "description": f"API reference for {display_name} on Ace Data Cloud.",
        },
        "servers": [{"url": BASE_URL, "description": "Ace Data Cloud API"}],
        "components": {
            "securitySchemes": {
                "bearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": "API token from https://platform.acedata.cloud",
                }
            }
        },
        "security": [{"bearerAuth": []}],
        "paths": {},
    }

    for api in apis:
        if api.get("private"):
            continue
        spec = load_openapi_spec(backend_dir, api["id"])
        if not spec:
            raise RuntimeError(f"Missing public OpenAPI spec for {api.get('id')} ({service.get('alias')})")
        spec = resolve_t_keys(spec)
        if spec.get("x-private"):
            continue
        merged["paths"].update({path: operation for path, operation in spec.get("paths", {}).items()
                                if path not in PRIVATE_API_PATHS})
        for key in ("schemas", "requestBodies", "responses", "parameters"):
            values = spec.get("components", {}).get(key)
            if values:
                merged["components"].setdefault(key, {}).update(values)

    if not merged["paths"]:
        return None

    merged = resolve_t_keys(merged)
    clean_verbose_summaries(merged)
    return clean_openapi_spec(merged)


def load_exact_doc_records(
    backend_dir: Path,
    services: list[dict[str, Any]],
    path: Path = EXACT_MAP_PATH,
) -> dict[str, dict[str, Any]]:
    bundle = load_json(path)
    records = bundle.get("records") if isinstance(bundle, dict) else None
    if bundle.get("schema_version") != 1 or not isinstance(records, list):
        raise RuntimeError("Invalid Coding document map")

    aliases = {service["alias"] for service in services} | DOC_ONLY_SERVICES
    result: dict[str, dict[str, Any]] = {}
    output_paths: set[str] = set()
    for record in records:
        source_key = record.get("source_doc_key")
        service_alias = record.get("service_alias")
        output_path = record.get("output_path")
        if not all(isinstance(value, str) and value for value in (source_key, service_alias, output_path)):
            raise RuntimeError("Invalid Coding exact-map record")
        doc_key = source_key.removeprefix("development_")
        source = backend_dir / "docs" / f"{source_key}.md"
        relative = Path(output_path)
        expected_prefix = Path("guides") / service_alias
        if source_key in result or doc_key in result:
            raise RuntimeError(f"Duplicate Coding exact-map source {source_key}")
        if service_alias not in aliases:
            raise RuntimeError(f"Unknown Coding exact-map service {service_alias}")
        if not source.is_file():
            raise RuntimeError(f"Missing Coding exact-map source {source_key}")
        if relative.is_absolute() or ".." in relative.parts or relative.suffix != ".mdx" or not relative.is_relative_to(expected_prefix):
            raise RuntimeError(f"Unsafe Coding exact-map output {output_path}")
        if output_path in output_paths:
            raise RuntimeError(f"Duplicate Coding exact-map output {output_path}")
        output_paths.add(output_path)
        result[doc_key] = {
            "source_doc_key": source_key,
            "service_alias": service_alias,
            "output_path": output_path,
            "canonical_alias": record["canonical_alias"],
            "show_in_navigation": record.get("show_in_navigation", True),
        }
    return result


def build_doc_service_map(
    services: list[dict[str, Any]],
    backend_dir: Path,
    exact_records: dict[str, dict[str, Any]] | None = None,
) -> dict[str, str | None]:
    path_to_alias: dict[str, str] = {}
    for service in services:
        alias = service["alias"]
        for api in service.get("apis") or []:
            path = api.get("path") or ""
            normalized = normalize(path.strip("/").replace("/", "_"))
            if normalized:
                path_to_alias[normalized] = alias

    alias_norms = sorted(((service["alias"], normalize(service["alias"])) for service in services), key=lambda item: -len(item[1]))
    result: dict[str, str | None] = {}
    zh_docs = backend_dir / "docs"

    markdown_files = sorted(zh_docs.glob("development_*.md"))
    if not markdown_files:
        raise RuntimeError(f"No development docs found in {zh_docs}")

    for markdown_file in markdown_files:
        doc_key = markdown_file.stem.removeprefix("development_")
        if doc_key.endswith("_title"):
            continue
        if doc_key in SKIP_DOC_KEYS:
            result[doc_key] = None
            continue
        exact = (exact_records or {}).get(doc_key)
        if exact:
            result[doc_key] = exact["service_alias"]
            continue

        normalized_key = normalize(doc_key)
        if normalized_key in path_to_alias:
            result[doc_key] = path_to_alias[normalized_key]
            continue

        matched_alias: str | None = None
        for normalized_path, alias in sorted(path_to_alias.items(), key=lambda item: -len(item[0])):
            if normalized_key.startswith(normalized_path):
                matched_alias = alias
                break
        if matched_alias:
            result[doc_key] = matched_alias
            continue

        best_alias: str | None = None
        best_overlap = 0
        for normalized_path, alias in path_to_alias.items():
            common = 0
            for left, right in zip(normalized_key, normalized_path):
                if left != right:
                    break
                common += 1
            min_length = min(len(normalized_key), len(normalized_path))
            if min_length and common / min_length >= 0.8 and common > best_overlap:
                best_overlap = common
                best_alias = alias
        if best_alias:
            result[doc_key] = best_alias
            continue

        for alias, normalized_alias in alias_norms:
            if normalized_key.startswith(normalized_alias):
                matched_alias = alias
                break
        if matched_alias:
            result[doc_key] = matched_alias
            continue

        result[doc_key] = None

    return result


def fetch_document_list(language: str) -> dict[str, Any]:
    items = []
    expected = None
    seen = set()
    while expected is None or len(items) < expected:
        request = Request(f"{DOCUMENTS_URL}?lang={language}&limit=1000&offset={len(items)}",
                          headers={"Origin": "https://platform.acedata.cloud", "Accept-Language": language})
        for attempt in range(3):
            try:
                with urlopen(request, timeout=60) as response:
                    payload = json.load(response)
                break
            except (HTTPError, URLError, RemoteDisconnected, OSError, json.JSONDecodeError):
                if attempt == 2:
                    raise
                time.sleep(2**attempt)
        total, page = payload.get("count"), payload.get("items")
        if not isinstance(total, int) or total < 0 or not isinstance(page, list):
            raise RuntimeError(f"Invalid document list for {language}")
        if expected is not None and total != expected:
            raise RuntimeError("Document list changed during pagination; retry")
        expected = total
        if not page and len(items) < expected:
            raise RuntimeError("Document list ended before its reported count")
        for item in page:
            document_id = item.get("id")
            if not document_id or document_id in seen:
                raise RuntimeError("Missing or repeated document identity during pagination")
            seen.add(document_id)
        items.extend(page)
        if len(items) > expected:
            raise RuntimeError("Document list exceeds its reported count")
    return {"count": expected, "items": items}


def load_publication_catalog(language: str, catalog_dir: Path | None = None) -> dict[str, Any]:
    """Normalize the existing document list; no separate API or export mode."""
    language = language.lower()
    payload = load_json(catalog_dir / f"{language}.json") if catalog_dir else fetch_document_list(language)
    if (not isinstance(payload, dict) or not isinstance(payload.get("items"), list)
            or not payload["items"] or payload.get("count") != len(payload["items"])):
        raise RuntimeError(f"Incomplete document list for {language}")
    records = {}
    api_ids = set()
    for document in payload["items"]:
        if document.get("private") is not False:
            continue
        if "content_source" not in document:
            raise RuntimeError("Document list lacks content_source metadata; deploy the backend update first")
        if document.get("api_id"):
            api_ids.add(str(document["api_id"]))
        metadata = document["content_source"]
        if metadata is None:
            continue
        if not isinstance(metadata, dict):
            raise RuntimeError(f"Invalid document source metadata for {language}")
        key = metadata.get("source_key", "")
        if (not re.fullmatch(r"(?:development_|mcp_)[a-zA-Z0-9_-]+|x402_integration_guide", key)
                or metadata.get("language") != language
                or metadata.get("status") not in {"ready", "missing", "stale", "missing_source", "ambiguous"}):
            raise RuntimeError(f"Invalid document source identity for {language}")
        source_hash = metadata.get("source_hash")
        if source_hash is not None and not re.fullmatch(r"[0-9a-f]{64}", source_hash):
            raise RuntimeError(f"Invalid source hash for {language}/{key}")
        body = document.get("content")
        if metadata["status"] == "ready":
            if not source_hash or not isinstance(body, str) or not body or digest(body) != metadata.get("content_hash"):
                raise RuntimeError(f"Document content changed during rendering for {language}/{key}")
        item = {**metadata, "content": body if metadata["status"] == "ready" else None}
        alias = document.get("alias") or str(document.get("id") or "")
        if not alias:
            raise RuntimeError(f"Missing document address for {language}/{key}")
        previous = records.get(key)
        if previous:
            if {k: v for k, v in previous.items() if k != "aliases"} != item:
                raise RuntimeError(f"Conflicting document source {key} for {language}")
            previous["aliases"] = sorted(set(previous["aliases"]) | {alias})
        else:
            records[key] = {**item, "aliases": [alias]}
    if not records:
        raise RuntimeError(f"No public source-backed documents for {language}")
    identity = {"sources": [{k: item[k] for k in ("source_key", "aliases", "source_hash")}
                            for _, item in sorted(records.items())], "public_api_ids": sorted(api_ids)}
    return {"records": records, "public_api_ids": sorted(api_ids),
            "catalog_hash": digest(json.dumps(identity, sort_keys=True, ensure_ascii=False))}


def digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def load_publication_catalogs(languages: list[str], catalog_dir: Path | None = None) -> dict[str, Any]:
    catalogs = {}
    identity = None
    for language in languages:
        catalog = load_publication_catalog(LANGUAGE_SOURCE_DIRS[language], catalog_dir)
        current = (catalog["catalog_hash"], sorted(catalog["public_api_ids"]),
                   sorted((key, item["source_hash"]) for key, item in catalog["records"].items()))
        if identity is not None and current != identity:
            raise RuntimeError("Public source catalog changed between locale reads; retry with a consistent snapshot")
        identity = current
        catalogs[language] = catalog
    return catalogs


def guide_description(output_language: str, service_name: str) -> str:
    template = GUIDE_DESCRIPTIONS.get(output_language, "{service} API guide - Ace Data Cloud")
    return template.format(service=service_name)


def sanitize_html_for_mdx(content: str) -> str:
    # A closing fence cannot carry an info string. Translations sometimes have
    # a language-marked fence inside an unlabelled block; treating it as the
    # closer leaves later HTML inside a false code block and skips MDX cleanup.
    parts = re.split(
        r"(^```[^\n]*\n.*?^```[ \t]*$|^~~~[^\n]*\n.*?^~~~[ \t]*$|^\$\$.*?^\$\$)",
        content,
        flags=re.MULTILINE | re.DOTALL,
    )
    for index, part in enumerate(parts):
        if part.startswith(("```", "~~~", "$$")):
            continue
        part = re.sub(r"(<[a-zA-Z][^>]*)\bclass=", r"\1className=", part)
        for tag in ("img", "br", "hr", "input", "source", "meta", "link"):
            part = re.sub(rf"(<{tag}\b[^>]*?)(?<!/)>", r"\1 />", part)
        part = re.sub(r"<(https?://[^>]+)>", r"[\1](\1)", part)
        part = re.sub(r"<(?![a-zA-Z/!])", r"&lt;", part)
        # These sources are Markdown, not executable JSX. Literal braces in
        # prose (including malformed translated code fences) must stay text.
        # Keep inline code unchanged, just as fenced examples are unchanged.
        escaped = []
        cursor = 0
        for match in re.finditer(r"(?P<ticks>`+).*?(?P=ticks)|\$[^$\n]+\$", part, flags=re.DOTALL):
            escaped.append(part[cursor:match.start()].replace("{", "&#123;").replace("}", "&#125;"))
            escaped.append(match[0])
            cursor = match.end()
        escaped.append(part[cursor:].replace("{", "&#123;").replace("}", "&#125;"))
        part = "".join(escaped)
        # Git rejects trailing whitespace in generated pages. Preserve Markdown
        # hard breaks with a backslash; a lone trailing space has no meaning.
        part = re.sub(r" {2,}(?=\r?\n)", lambda _: "\\", part)
        parts[index] = part
    # Fenced examples can also contain accidental line-end spaces.
    return re.sub(r"[ \t]+(?=\r?\n)", "", "".join(parts))


def sanitize_example_credentials(content: str) -> str:
    """Never publish literal platform API credentials copied into examples."""
    return re.sub(r"(?i)(\bbearer\s+)[a-f0-9]{32}(?![a-f0-9])", r"\1YOUR_API_TOKEN", content)


def convert_markdown_to_mdx(content: str, fallback_title: str, description: str | None = None) -> str:
    content = sanitize_example_credentials(content)
    title_match = re.search(r"^#\s+(.+)$", content, re.MULTILINE)
    title = title_match.group(1).strip() if title_match else fallback_title
    if title_match:
        content = content[: title_match.start()] + content[title_match.end() :]

    content = re.sub(r"\$t\(([^)]+)\)", lambda match: title_from_t_key(match.group(1)), content)
    content = sanitize_html_for_mdx(content).strip()

    frontmatter = ["---", f"title: {yaml_quote(title)}"]
    if description:
        frontmatter.append(f"description: {yaml_quote(description)}")
    frontmatter.append("---")
    return "\n".join(frontmatter) + "\n\n" + content + "\n"


def sync_openapi(backend_dir: Path, output_dir: Path, services: list[dict[str, Any]]) -> None:
    log("Syncing OpenAPI specs")
    openapi_dir = output_dir / "openapi"
    openapi_dir.mkdir(parents=True, exist_ok=True)
    generated = 0
    for service in services:
        spec = merge_openapi_specs(backend_dir, service)
        if not spec:
            continue
        write_json(openapi_dir / f"{service['alias']}.json", spec)
        generated += 1
    log(f"  wrote {generated} OpenAPI specs")


def retain_digitalhuman_bookmarks(previous: Path, output: Path, backend: Path, languages: list[str]) -> None:
    """Retain existing guide URLs and refresh previously published operations."""
    for language in languages:
        for guide in ("digitalhuman_tasks.mdx", "digitalhuman_videos.mdx"):
            path = Path(language) / "guides/digitalhuman" / guide
            if (previous / path).is_file():
                (output / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(previous / path, output / path)

    if not (previous / DIGITALHUMAN_OPENAPI).is_file():
        return
    old_paths = load_json(previous / DIGITALHUMAN_OPENAPI)["paths"]
    services = load_json(backend / "cost/service_api_mapping.json")
    service = next((s for s in services if s["alias"] == "digitalhuman"), None)
    if service:
        apis = [api for api in service["apis"] if api.get("path") in old_paths]
        spec = merge_openapi_specs(backend, {**service, "apis": apis})
        if spec:
            spec["paths"] = {path: op for path, op in spec["paths"].items() if path in old_paths}
            if spec["paths"]:
                write_json(output / DIGITALHUMAN_OPENAPI, spec)


def sync_legacy_face_openapi(backend_dir: Path, output_dir: Path, previous_dir: Path) -> None:
    """Refresh two request fields at the already-published Face OpenAPI URL."""
    previous = previous_dir / LEGACY_FACE_OPENAPI
    if not previous.is_file():
        return
    legacy = load_json(previous)
    if set(legacy["paths"]) != LEGACY_FACE_PATHS:
        raise RuntimeError("Legacy Face OpenAPI path inventory changed")

    services = load_json(backend_dir / "cost" / "service_api_mapping.json")
    service = next((record for record in services if record["alias"] == "face-change"), None)
    if not service:
        return
    apis = {api["path"]: api for api in service.get("apis", []) if api["path"] in LEGACY_FACE_PATHS}
    if set(apis) != LEGACY_FACE_PATHS or any(api.get("private") for api in apis.values()):
        log("Omitting legacy Face OpenAPI because a mapped operation is missing or private")
        return

    definitions = {path: load_openapi_spec(backend_dir, api["id"]) for path, api in apis.items()}
    if any(not spec or spec.get("x-private") or path in PRIVATE_API_PATHS
           or "post" not in spec.get("paths", {}).get(path, {}) for path, spec in definitions.items()):
        log("Omitting legacy Face OpenAPI because a source operation is missing or held")
        return

    def request_properties(document: dict[str, Any], path: str) -> dict[str, Any]:
        return document["paths"][path]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]

    fields_to_refresh = ("type", "enum", "example", "default")
    for path, field in LEGACY_FACE_FIELDS.items():
        current = request_properties(definitions[path], path)[field]
        properties = request_properties(legacy, path)
        retained = {key: value for key, value in properties.get(field, {}).items() if key not in fields_to_refresh}
        retained.update({key: current[key] for key in fields_to_refresh if key in current})
        properties[field] = retained

    for path_item in legacy["paths"].values():
        operation = path_item["post"]
        operation["responses"] = sanitize_artifact_values(operation["responses"], {"image": 0, "video": 0, "audio": 0})
    write_json(output_dir / LEGACY_FACE_OPENAPI, legacy)


# overview is hand-authored; every other MCP page is generated in every locale.
MANUAL_MCP_PAGES = {"overview.mdx"}
MORE_GUIDES = {
    "zh-Hans": "更多指南", "zh-Hant": "更多指南", "en": "More guides", "ja": "その他のガイド",
    "ko": "추가 가이드", "es": "Más guías", "fr": "Autres guides", "de": "Weitere Anleitungen",
    "pt": "Mais guias", "ru": "Другие руководства", "ar": "المزيد من الأدلة", "it": "Altre guide",
    "sv": "Fler guider", "uk": "Інші посібники", "pl": "Więcej przewodników",
}


def publication_routes(backend_dir: Path, catalog: dict[str, Any], doc_service_map: dict[str, str | None],
                       exact_records: dict[str, Any]) -> tuple[dict[str, Path], dict[str, str]]:
    routes = {}
    excluded = {}
    for key in catalog["records"]:
        source = backend_dir / "docs" / f"{key}.md"
        doc_key = key.removeprefix("development_")
        if not source.is_file():
            excluded[key] = "no_repository_source"
            continue
        if doc_key in SKIP_DOC_KEYS or any(key.startswith(f"development_{alias}_") for alias in EXCLUDED_SERVICES):
            excluded[key] = "publication_hold"
            continue
        if key.startswith("mcp_"):
            relative = Path("mcp") / f"{key.removeprefix('mcp_')}.mdx"
        elif key == "x402_integration_guide":
            relative = Path("guides/x402.mdx")
        elif key == "development_oauth_apps":
            relative = Path("guides/oauth.mdx")
        elif doc_key in exact_records:
            relative = Path(exact_records[doc_key]["output_path"])
        else:
            # Preserve established URLs; public standalone guides have a stable
            # platform path rather than silently disappearing from the export.
            alias = doc_service_map.get(doc_key) or "platform"
            relative = Path("guides") / alias / f"{doc_key}.mdx"
        if relative in routes.values():
            raise RuntimeError(f"Conflicting publication output: {relative}")
        routes[key] = relative
    if not routes:
        raise RuntimeError("No public source documents to publish")
    return routes, excluded


def sync_document_pages(backend_dir: Path, output_dir: Path, previous: Path,
                        catalogs: dict[str, Any], routes: dict[str, Path],
                        services_by_alias: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    results = []
    for language, catalog in catalogs.items():
        for name in MANUAL_MCP_PAGES:
            source = previous / language / "mcp" / name
            if source.is_file():
                target = output_dir / language / "mcp" / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        for key, relative in routes.items():
            record = catalog["records"][key]
            source = (backend_dir / "docs" / f"{key}.md").read_text(encoding="utf-8")
            status = record["status"]
            if record["source_hash"] is not None and record["source_hash"] != digest(source):
                status = "source_not_deployed"
            target = output_dir / language / relative
            old = previous / language / relative
            retained = False
            if status == "ready":
                description = None
                if relative.parts[0] == "mcp":
                    description = f"{relative.stem} MCP server integration"
                elif len(relative.parts) == 3:
                    alias = relative.parts[1]
                    service = (services_by_alias or {}).get(alias, {})
                    name = service.get("display_name") or alias.replace("-", " ").title()
                    description = guide_description(language, name)
                write_text(target, convert_markdown_to_mdx(record["content"], key.replace("_", " ").title(), description))
            elif old.is_file():
                # Availability and freshness are separate: retain the published
                # page, but report incomplete and make the workflow fail its gate.
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(old, target)
                retained = True
            results.append({"language": language, "source_key": key, "path": str(Path(language) / relative),
                            "source_hash": digest(source), "status": status, "retained_previous": retained})
    return results



# Group public API guides by the operation a developer wants to perform.
# Paths remain owned by the Backend publication mapping.
API_GUIDE_GROUPS = {
    "openai": ("comments", "OpenAI"),
    "claude": ("comments", "Claude"),
    "gemini": ("comments", "Gemini"),
    "deepseek": ("comments", "DeepSeek"),
    "grok": ("comments", "Grok"),
    "glm": ("comments", "GLM"),
    "kimi": ("comments", "Kimi"),
    "mimo": ("comments", "MiMo"),
    "aichat": ("comments", "AI Chat"),
    "nano-banana": ("image", "Nano Banana"),
    "seedream": ("image", "Seedream"),
    "flux": ("image", "FLUX"),
    "qwen-image": ("image", "Qwen Image"),
    "veo": ("video", "Veo"),
    "seedance": ("video", "Seedance"),
    "kling": ("video", "Kling"),
    "hailuo": ("video", "Hailuo"),
    "luma": ("video", "Luma"),
    "wan": ("video", "Wan"),
    "happyhorse": ("video", "HappyHorse"),
    "magi": ("video", "MAGI"),
    "minimax": ("video", "MiniMax"),
    "maestro": ("video", "Maestro"),
    "dreamina": ("video", "Dreamina"),
    "digitalhuman": ("video", "Digital Human"),
    "suno": ("music", "Suno"),
    "acemusic": ("music", "ACE Music"),
    "producer": ("music", "Producer"),
    "fish": ("music", "Fish Audio"),
    "serp": ("globe", "Google Search"),
    "webextrator": ("globe", "WebExtrator"),
    "shorturl": ("globe", "Short URL"),
    "localization": ("globe", "Localization"),
    "turnstile": ("shield-halved", "Turnstile"),
    "recaptcha": ("shield-halved", "reCAPTCHA"),
    "hcaptcha": ("shield-halved", "hCaptcha"),
    "image2text": ("shield-halved", "Image2Text"),
    "identity": ("id-card", "Identity"),
}


def api_guide_group(page: str) -> tuple[str, str] | None:
    parts = page.split("/")
    if len(parts) != 4 or parts[1] != "guides":
        return None
    service, operation = parts[2:]
    group = API_GUIDE_GROUPS.get(service)
    if service == "openai":
        if operation.startswith("openai_images") or operation == "openai_tasks":
            return "image", "GPT Image"
        if operation.startswith("openai_audio") or operation == "openai_live":
            return "music", "OpenAI Audio"
        if operation == "openai_embeddings":
            return "globe", "Embeddings"
    if service in {"gemini", "grok"} and operation.endswith(("_videos", "_tasks")):
        return "video", service.title() + " Video"
    if service == "minimax" and operation == "minimax_chat_completions":
        return "comments", "MiniMax"
    if service == "flux" and operation == "flux_generate_video":
        return "video", "FLUX Video"
    return group


def organize_api_guides(root: Path, locale: str, groups: list[dict[str, Any]]) -> None:
    categorized: dict[tuple[str, str], list[str]] = {}
    for path in sorted((root / locale / "guides").rglob("*.mdx")):
        page = str(path.relative_to(root).with_suffix(""))
        category = api_guide_group(page)
        if category:
            categorized.setdefault(category, []).append(page)
    classified = {page for pages in categorized.values() for page in pages}

    def retain_other_pages(pages: list[Any]) -> list[Any]:
        result = []
        for page in pages:
            if isinstance(page, str):
                if page not in classified:
                    result.append(page)
            elif isinstance(page, dict):
                page["pages"] = retain_other_pages(page.get("pages", []))
                if page["pages"] or page.get("openapi"):
                    result.append(page)
        return result

    for group in groups:
        group["pages"] = retain_other_pages(group.get("pages", []))
    for (icon, name), pages in categorized.items():
        category = next((group for group in groups if group.get("icon") == icon), None)
        if category is None:
            # An unconfigured category stays in More guides until it has a localized label.
            continue
        pages.sort(key=lambda page: (page.endswith("_tasks"),
                                     name == "Fish Audio" and not page.endswith("/fish_tts"), page))
        group = {"group": name, "pages": pages}
        if name == API_GUIDE_GROUPS["digitalhuman"][1]:
            group["hidden"] = True
        category.setdefault("pages", []).append(group)


def refresh_generated_navigation(root: Path, languages: list[str], exact_records: dict[str, Any]) -> None:
    config = load_json(root / "docs.json")
    specs = discoverable_openapi_specs(root)
    spec_paths = {str(spec.relative_to(root)) for spec in specs}
    for language in config["navigation"]["languages"]:
        locale = language["language"]
        if locale not in languages:
            continue
        tabs = language.get("tabs", [])
        if not tabs:
            raise RuntimeError(f"Missing guide navigation for {locale}")
        api_tab = next((tab for tab in tabs if any("openapi" in group for group in tab.get("groups", []))), None)
        if api_tab:
            api_tab["groups"] = [group for group in api_tab["groups"]
                                 if "openapi" not in group or group["openapi"]["source"].lstrip("/") in spec_paths]
            known_specs = {group["openapi"]["source"] for group in api_tab["groups"] if "openapi" in group}
            for spec in specs:
                source = f"/openapi/{spec.name}"
                if source not in known_specs:
                    directory = f"api-reference/{spec.stem}" if locale == "zh-Hans" else f"{locale}/api-reference/{spec.stem}"
                    api_tab["groups"].append({"group": load_json(spec)["info"]["title"],
                                               "openapi": {"source": source, "directory": directory}})
            for group in api_tab["groups"]:
                if group.get("openapi", {}).get("source") == f"/{DIGITALHUMAN_OPENAPI}":
                    group["hidden"] = True
            index_path = f"{locale}/api-reference"
            cards = [f'<Card title="{html.escape(load_json(spec)["info"]["title"], quote=True)}" href="/openapi/{spec.name}">OpenAPI JSON</Card>'
                     for spec in specs if spec.relative_to(root) != DIGITALHUMAN_OPENAPI]
            write_text(root / f"{index_path}.mdx", "---\ntitle: " + yaml_quote(api_tab["tab"])
                       + '\n---\n\n<CardGroup cols={2}>\n' + "\n".join(cards) + "\n</CardGroup>\n")
            if not any(index_path in group.get("pages", []) for group in api_tab["groups"]):
                api_tab["groups"].insert(0, {"group": api_tab["tab"], "pages": [index_path]})
        prefixes = (f"{locale}/guides/", f"{locale}/mcp/")

        def prune(value: Any) -> None:
            if isinstance(value, dict):
                if isinstance(value.get("pages"), list):
                    value["pages"] = [p for p in value["pages"] if not isinstance(p, str)
                                      or not p.startswith(prefixes) or (root / f"{p}.mdx").is_file()]
                for child in value.values():
                    prune(child)
            elif isinstance(value, list):
                for child in value:
                    prune(child)

        prune(tabs)
        groups = tabs[0].setdefault("groups", [])
        groups[:] = [g for g in groups if g.get("group") != MORE_GUIDES[locale]]
        for group in groups:
            if group.get("group") == "Coding":
                group["pages"] = [f"{locale}/{r['output_path'].removesuffix('.mdx')}" for r in exact_records.values()
                                  if r.get("show_in_navigation", True) and (root / locale / r["output_path"]).is_file()]
        organize_api_guides(root, locale, groups)
        known: list[str] = []
        collect_page_paths(tabs, known)
        additional = sorted(str(p.relative_to(root).with_suffix("")) for p in (root / locale / "guides").rglob("*.mdx")
                            if str(p.relative_to(root).with_suffix("")) not in known)
        if additional:
            groups.append({"group": MORE_GUIDES[locale], "icon": "book-open", "pages": additional})
        mcp_tab = next((t for t in tabs if "MCP" in t.get("tab", "")), None)
        if mcp_tab:
            group = mcp_tab["groups"][0]
            group["pages"] = sorted({p for p in group.get("pages", []) if isinstance(p, str)}
                                    | {str(p.relative_to(root).with_suffix("")) for p in (root / locale / "mcp").glob("*.mdx")})
    write_json(root / "docs.json", config)


def rewrite_generated_links(root: Path, catalogs: dict[str, Any], routes: dict[str, Path]) -> None:
    """Resolve source-file and platform-relative links in the output namespace."""
    for language, catalog in catalogs.items():
        local_guides = {
            f"/documents/{alias}": "/" + str((Path(language) / relative).with_suffix(""))
            for key, relative in routes.items() if (root / language / relative).is_file()
            for alias in catalog["records"][key].get("aliases", [])
        }

        def destination(target: str) -> str:
            parsed = urlsplit(target)
            same_platform = (not parsed.scheme and not parsed.netloc) or (
                parsed.scheme == "https" and parsed.netloc == "platform.acedata.cloud"
            )
            if same_platform and not parsed.query and parsed.path in local_guides:
                return local_guides[parsed.path] + ("#" + parsed.fragment if parsed.fragment else "")
            if parsed.scheme or parsed.netloc or not parsed.path:
                return target
            if parsed.path.startswith("/documents/"):
                return "https://platform.acedata.cloud" + target
            key = Path(parsed.path).name.removesuffix(".md").removesuffix(".mdx")
            if key in routes:
                relative = Path(language) / routes[key]
                if (root / relative).is_file():
                    path = "/" + str(relative.with_suffix(""))
                else:
                    aliases = catalog["records"][key].get("aliases") or []
                    if not aliases:
                        return target
                    path = "https://platform.acedata.cloud/documents/" + aliases[0]
                return path + ("?" + parsed.query if parsed.query else "") + ("#" + parsed.fragment if parsed.fragment else "")
            if parsed.path.startswith("/") and (root / language / (parsed.path.lstrip("/") + ".mdx")).is_file():
                return f"/{language}" + target
            return target

        for relative in routes.values():
            filename = root / language / relative
            if not filename.is_file():
                continue
            content = filename.read_text(encoding="utf-8")
            parts = re.split(r"(^```.*?^```|^~~~.*?^~~~)", content, flags=re.MULTILINE | re.DOTALL)
            tokens = re.compile(r'''(?P<link>\[[^\]\n]*\]\()(?P<target>[^\s)]+)(?P<end>[^)]*\))|(?P<code>`+[^`\n]*`+)|(?P<href>href=["'])(?P<value>[^"']+)(?P<quote>["'])''')
            def rewrite_token(match: re.Match) -> str:
                if match["link"]:
                    return match["link"] + destination(match["target"]) + match["end"]
                if match["code"]:
                    return match[0]
                return match["href"] + destination(match["value"]) + match["quote"]
            for index, part in enumerate(parts):
                if part.startswith(("```", "~~~")):
                    continue
                parts[index] = tokens.sub(rewrite_token, part)
            write_text(filename, "".join(parts))


def get_docs_languages(output_dir: Path) -> list[str]:
    docs_json = load_json(output_dir / "docs.json")
    languages = [entry["language"] for entry in docs_json.get("navigation", {}).get("languages", [])]
    result = [language for language in languages if language in LANGUAGE_SOURCE_DIRS]
    # Unlisted legacy locale URLs are still served by Mintlify. Existing
    # generated directories must not remain permanently stale or unparseable.
    result.extend(language for language in LANGUAGE_SOURCE_DIRS if language not in result
                  and any((output_dir / language / folder).is_dir() for folder in ("guides", "mcp")))
    return result


def managed_paths(languages: list[str]) -> list[Path]:
    paths = [Path("openapi"), Path("docs.json")]
    paths.extend(Path(language) / folder for language in languages for folder in ("guides", "mcp"))
    paths.extend(Path(language) / "api-reference.mdx" for language in languages)
    return paths


def clear_managed_paths(root: Path, managed: list[Path]) -> None:
    for relative in managed:
        path = root / relative
        if path.exists():
            shutil.rmtree(path) if path.is_dir() else path.unlink()


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Docs generated content from PlatformBackend")
    parser.add_argument("--backend-dir", type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--require-denylist", action="store_true")
    parser.add_argument("--catalog-dir", type=Path, help="Read complete document-list snapshots for offline verification")
    parser.add_argument("--report", type=Path, help="Write publication completeness report outside the output tree")
    parser.add_argument("--dry-run", action="store_true", help="Validate and report without publishing generated files")
    parser.add_argument("--preview-dir", type=Path, help="Save dry-run output to a new directory for review")
    args = parser.parse_args()

    output_dir = args.output_dir.resolve()
    if args.preview_dir and (not args.dry_run or args.preview_dir.resolve().is_relative_to(output_dir)):
        raise SystemExit("--preview-dir requires --dry-run and a directory outside the output tree")
    restore_transaction(output_dir)
    denylist = load_denylist(required=args.require_denylist or not (args.validate_only or args.dry_run))
    if args.dry_run and not all(denylist):
        log("Dry run: private-value denylist is unavailable; publication still requires it")
    if args.validate_only:
        validate_generated_tree(output_dir, denylist)
        log("Generated tree validation passed")
        return 0
    if args.backend_dir is None:
        raise SystemExit("--backend-dir is required unless --validate-only is used")
    backend_dir = args.backend_dir.resolve()
    if not (backend_dir / "cost" / "service_api_mapping.json").exists():
        raise SystemExit(f"Invalid PlatformBackend directory: {backend_dir}")
    if not (output_dir / "docs.json").exists():
        raise SystemExit(f"Invalid Docs output directory: {output_dir}")

    documented_aliases = get_documented_service_aliases(output_dir)
    services = load_services(backend_dir, documented_aliases)
    exact_records = load_exact_doc_records(backend_dir, services)
    doc_service_map = build_doc_service_map(services, backend_dir, exact_records)
    languages = get_docs_languages(output_dir)
    if not languages:
        raise RuntimeError("No supported publication languages configured")
    log(f"Languages: {', '.join(languages)}")

    catalogs = load_publication_catalogs(languages, args.catalog_dir)
    source_catalog = catalogs[languages[0]]
    routes, excluded = publication_routes(backend_dir, source_catalog, doc_service_map, exact_records)
    public_api_ids = set(source_catalog["public_api_ids"])
    public_services = [{**service, "apis": [api for api in service.get("apis", []) if api["id"] in public_api_ids]}
                       for service in services]
    managed = managed_paths(languages)
    with tempfile.TemporaryDirectory(prefix="docs-sync-", dir=output_dir.parent) as temporary_directory:
        staging_dir = Path(temporary_directory) / "output"
        shutil.copytree(output_dir, staging_dir, ignore=shutil.ignore_patterns(
            ".git", "node_modules", ".cache", "__pycache__", "test-results", "playwright-report"
        ))
        clear_managed_paths(staging_dir, managed)
        # docs.json is committed atomically with generated pages, not cleared.
        shutil.copy2(output_dir / "docs.json", staging_dir / "docs.json")
        sync_openapi(backend_dir, staging_dir, public_services)
        sync_legacy_face_openapi(backend_dir, staging_dir, output_dir)
        results = sync_document_pages(backend_dir, staging_dir, output_dir, catalogs, routes,
                                      {service["alias"]: service for service in services})
        retain_digitalhuman_bookmarks(output_dir, staging_dir, backend_dir, languages)
        refresh_generated_navigation(staging_dir, languages, exact_records)
        rewrite_generated_links(staging_dir, catalogs, routes)
        neutralize_generated_tree(staging_dir, denylist)
        validate_generated_tree(staging_dir, denylist)
        pending = [item for item in results if item["status"] != "ready"]
        report = {"schema_version": 1, "complete": not pending, "catalog_hash": source_catalog["catalog_hash"],
                  "private_value_validation": all(denylist),
                  "total": len(results), "ready": len(results) - len(pending), "pending": pending, "excluded": excluded}
        if args.report:
            write_json(args.report, report)
        if args.preview_dir:
            shutil.copytree(staging_dir, args.preview_dir)
        if not args.dry_run:
            publish_generated_tree(staging_dir, output_dir, managed)
    log(f"Publication: {report['ready']}/{report['total']} current; {len(pending)} pending")
    for item in pending[:20]:
        log(f"  PENDING {item['language']}/{item['source_key']}: {item['status']}")
    return 2 if pending else 0


if __name__ == "__main__":
    raise SystemExit(main())

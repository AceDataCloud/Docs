import importlib.util
import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path


SCRIPT_PATH = Path(__file__).parents[1] / "scripts" / "sync_from_platformbackend.py"
SPEC = importlib.util.spec_from_file_location("sync_from_platformbackend", SCRIPT_PATH)
assert SPEC and SPEC.loader
sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync)


class SyncFromPlatformBackendTests(unittest.TestCase):
    def test_authored_english_openapi_text_is_published_without_localization_metadata(self):
        spec = {"description": "$t(magi_duration)", "translations": {"magi_duration": "时长"},
                "x-english-translations": {"magi_duration": "Duration in seconds."}}
        self.assertEqual(sync.resolve_t_keys(spec), {"description": "Duration in seconds."})

    def test_flux_video_beta_is_published_alongside_image_and_task_specs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            backend = Path(temporary_directory)
            (backend / "openapi").mkdir()
            service = {"alias": "flux", "apis": []}
            for index, path in enumerate(["/flux/images", "/flux/tasks", "/flux/videos"]):
                api_id = str(index)
                (backend / "openapi" / f"{api_id}.json").write_text(json.dumps({
                    "paths": {path: {"post": {"responses": {"200": {"description": "OK"}}}}}
                }), encoding="utf-8")
                service["apis"].append({"id": api_id, "path": path})
            merged = sync.merge_openapi_specs(backend, service)
            self.assertEqual(set(merged["paths"]), {"/flux/images", "/flux/tasks", "/flux/videos"})

    def test_private_api_marker_is_respected_without_a_path_hold(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            backend = Path(temporary_directory)
            (backend / "openapi").mkdir()
            (backend / "openapi/private.json").write_text(json.dumps({
                "x-private": True, "paths": {"/internal/test": {"post": {}}}
            }), encoding="utf-8")
            self.assertIsNone(sync.merge_openapi_specs(backend, {"alias": "test", "apis": [{"id": "private"}]}))


    def test_private_kling_operations_are_excluded_from_stale_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            backend = Path(temporary_directory)
            (backend / "openapi").mkdir()
            paths = sync.PRIVATE_API_PATHS | {"/kling/videos", "/kling/goods-studio", "/kling/video-commerce"}
            service = {"alias": "kling", "apis": []}
            for index, path in enumerate(sorted(paths)):
                api_id = str(index)
                spec = {"paths": {path: {"post": {"responses": {"200": {"description": "OK"}}}}}}
                (backend / "openapi" / f"{api_id}.json").write_text(json.dumps(spec), encoding="utf-8")
                service["apis"].append({"id": api_id, "path": path})
            merged = sync.merge_openapi_specs(backend, service)
            self.assertEqual(set(merged["paths"]), paths - sync.PRIVATE_API_PATHS)



    def test_build_doc_service_map_reads_flattened_docs_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            backend_dir = Path(temporary_directory)
            docs_dir = backend_dir / "docs"
            docs_dir.mkdir()
            (docs_dir / "development_gemini_videos.md").write_text("# Gemini", encoding="utf-8")

            services = [
                {
                    "alias": "gemini",
                    "apis": [{"path": "/gemini/videos"}],
                }
            ]

            self.assertEqual(sync.build_doc_service_map(services, backend_dir), {"gemini_videos": "gemini"})

    def test_exact_records_override_heuristic_service_and_output(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            backend = root / "backend"
            docs = backend / "docs"
            docs.mkdir(parents=True)
            (docs / "development_tool_route.md").write_text("# Tool", encoding="utf-8")
            records = [
                {
                    "canonical_alias": "tool-route",
                    "source_doc_key": "development_tool_route",
                    "service_alias": "coding",
                    "output_path": "guides/coding/custom_name.mdx",
                }
            ]
            bundle = {"schema_version": 1, "records": records}
            bundle_path = root / "exact.json"
            bundle_path.write_text(json.dumps(bundle), encoding="utf-8")
            services = [{"alias": "tool", "apis": []}]

            exact = sync.load_exact_doc_records(backend, services, bundle_path)
            mapping = sync.build_doc_service_map(services, backend, exact)

            self.assertEqual(mapping["tool_route"], "coding")
            self.assertEqual(exact["tool_route"]["output_path"], "guides/coding/custom_name.mdx")


    def test_exact_records_fail_closed_on_invalid_authority(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            backend = root / "backend"
            docs = backend / "docs"
            docs.mkdir(parents=True)
            (docs / "development_route.md").write_text("# Route", encoding="utf-8")
            services: list[dict] = []
            base = {
                "canonical_alias": "route",
                "source_doc_key": "development_route",
                "service_alias": "coding",
                "output_path": "guides/coding/route.mdx",
            }

            for label, mutate, error in (
                ("service", lambda rows: [{**rows[0], "service_alias": "missing"}], "Unknown"),
                ("source", lambda rows: [{**rows[0], "source_doc_key": "development_missing"}], "Missing"),
                ("traversal", lambda rows: [{**rows[0], "output_path": "guides/coding/../route.mdx"}], "Unsafe"),
                ("duplicate", lambda rows: rows + [dict(rows[0])], "Duplicate"),
            ):
                rows = mutate([dict(base)])
                path = root / f"{label}.json"
                path.write_text(json.dumps({"schema_version": 1, "records": rows}), encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, error):
                    sync.load_exact_doc_records(backend, services, path)

    def test_coding_nav_manifest_covers_all_locales_and_preserves_urls(self) -> None:
        root = Path(__file__).parents[1]
        nav = json.loads((root / "scripts/data/coding-nav.generated.json").read_text(encoding="utf-8"))
        docs_json = json.loads((root / "docs.json").read_text(encoding="utf-8"))
        self.assertEqual(len(nav["locales"]), 15)
        records = json.loads((root / "scripts/data/coding-docs-map.json").read_text())["records"]
        active_aliases = [record["canonical_alias"] for record in records if record.get("show_in_navigation", True)]
        self.assertEqual([route["canonical_alias"] for route in nav["routes"]], active_aliases)
        self.assertEqual(active_aliases[0], "codex-desktop-integration")
        self.assertIn("xcode-coding-integration", active_aliases)
        self.assertNotIn("roo-code-vscode-integration", active_aliases)
        self.assertTrue(all(set(route["paths"]) == set(nav["locales"]) for route in nav["routes"]))
        language_by_id = {
            language["language"]: language for language in docs_json["navigation"]["languages"]
        }
        for locale in nav["locales"]:
            coding_groups = [
                group
                for group in language_by_id[locale]["tabs"][0]["groups"]
                if group.get("group") == "Coding"
            ]
            self.assertEqual(len(coding_groups), 1)
            expected = [
                route["paths"][locale]
                for route in nav["routes"]
                if (root / f"{route['paths'][locale]}.mdx").is_file()
            ]
            self.assertEqual(coding_groups[0]["pages"], [
                page for page in expected if sync.api_guide_group(page) is None
            ])
            published = []
            sync.collect_page_paths(language_by_id[locale]["tabs"], published)
            self.assertTrue(set(expected).issubset(published))
            self.assertTrue(all((root / f"{page}.mdx").is_file() for page in expected))







    def test_minimax_chat_and_video_guides_follow_their_own_categories(self) -> None:
        for locale in ("en", "zh-Hans"):
            prefix = f"{locale}/guides/minimax/minimax_"
            self.assertEqual(sync.api_guide_group(prefix + "chat_completions"), ("comments", "MiniMax"))
            for operation in ("videos", "tasks"):
                self.assertEqual(sync.api_guide_group(prefix + operation), ("video", "MiniMax"))

    def test_api_guides_move_to_task_categories_and_new_guides_follow_on_sync(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            pages = [
                "en/guides/acemusic/acemusic_tasks",
                "en/guides/acemusic/acemusic_audios",
                "en/guides/openai/openai_images_generations",
                "en/guides/openai/openai_embeddings",
                "en/guides/veo/veo_videos",
            ]
            for page in pages:
                path = root / f"{page}.mdx"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("# Guide", encoding="utf-8")
            config = {"navigation": {"languages": [{"language": "en", "tabs": [{
                "tab": "Guides", "groups": [
                    {"group": "Images", "icon": "image", "pages": []},
                    {"group": "Video", "icon": "video", "pages": []},
                    {"group": "Audio", "icon": "music", "pages": []},
                    {"group": "Data", "icon": "globe", "pages": []},
                    {"group": "More guides", "pages": pages},
                ],
            }]}]}}
            redirects = [{"source": "/legacy.json", "destination": "https://example.test/schema"}]
            config["redirects"] = redirects
            sync.write_json(root / "docs.json", config)
            sync.refresh_generated_navigation(root, ["en"], {})
            first = sync.load_json(root / "docs.json")
            self.assertEqual(first["redirects"], redirects)
            groups = first["navigation"]["languages"][0]["tabs"][0]["groups"]
            by_icon = {group.get("icon"): group for group in groups}
            self.assertEqual(by_icon["music"]["pages"], [{
                "group": "ACE Music",
                "pages": [pages[1], pages[0]],
            }])
            self.assertEqual(by_icon["image"]["pages"][0]["group"], "GPT Image")
            self.assertEqual(by_icon["globe"]["pages"][0]["group"], "Embeddings")
            self.assertEqual(by_icon["video"]["pages"], [{"group": "Veo", "pages": [pages[4]]}])
            self.assertFalse(any(group["group"] == "More guides" for group in groups))
            sync.refresh_generated_navigation(root, ["en"], {})
            self.assertEqual(first, sync.load_json(root / "docs.json"))

    def test_withdrawn_services_cannot_return_from_stale_publication_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backend = root / "backend"
            (backend / "cost").mkdir(parents=True)
            (backend / "docs").mkdir()
            names = ("hailuo", "producer", "luma", "tripo", "digitalhuman", "sora", "pixverse")
            services = [{"alias": name, "private": True} for name in (*names, "face")]
            services.append({"alias": "other", "catalog_hidden": True})
            sync.write_json(backend / "cost/service_api_mapping.json", services)
            self.assertEqual([s["alias"] for s in sync.load_services(backend, {*names, "face"})], ["face"])
            records = {"mcp_veo": {}, "development_veo_tasks": {}}
            for alias in names:
                records[f"development_{alias}_tasks"] = {}
                records[f"mcp_{alias}"] = {}
            for key in records:
                (backend / "docs" / f"{key}.md").write_text("source")
            routes, excluded = sync.publication_routes(backend, {"records": records}, {}, {})
            self.assertEqual(set(routes), {"mcp_veo", "development_veo_tasks"})
            self.assertEqual(len(excluded), 2 * len(names))

    def test_withdrawal_removes_managed_files_before_navigation_rebuild(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tabs = [{"tab": "Guides", "groups": []},
                    {"tab": "MCP", "groups": [{"pages": ["en/mcp/luma", "en/mcp/overview"]}]},
                    {"tab": "API", "groups": [{"openapi": {"source": "/openapi/digitalhuman.json"}}]}]
            sync.write_json(root / "docs.json", {"navigation": {"languages": [{"language": "en", "tabs": tabs}]}})
            keep = ["en/mcp/overview.mdx", "en/mcp/veo.mdx", "en/guides/veo/veo_tasks.mdx", "openapi/face.json"]
            removed = ["en/mcp/luma.mdx", "en/guides/digitalhuman/digitalhuman_tasks.mdx",
                       "fi/mcp/tripo.mdx", "openapi/digitalhuman.json", "openapi/hailuo.json"]
            for name in keep + removed:
                page = root / name
                page.parent.mkdir(parents=True, exist_ok=True)
                page.write_text("content")
            for _ in range(2):
                sync.refresh_generated_navigation(root, ["en", "fi"], {})
                self.assertTrue(all((root / p).is_file() for p in keep))
                self.assertFalse(any((root / p).exists() for p in removed))
                self.assertNotRegex((root / "docs.json").read_text(), "luma|digitalhuman|hailuo|tripo")

    def test_unconfigured_or_unknown_guide_categories_remain_discoverable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            pages = ["ja/guides/acemusic/acemusic_audios", "ja/guides/new-service/example"]
            for page in pages:
                path = root / f"{page}.mdx"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("# Guide", encoding="utf-8")
            config = {"navigation": {"languages": [{"language": "ja", "tabs": [{
                "tab": "Guides", "groups": [{"group": "はじめに", "pages": []}],
            }]}]}}
            sync.write_json(root / "docs.json", config)
            sync.refresh_generated_navigation(root, ["ja"], {})
            groups = sync.load_json(root / "docs.json")["navigation"]["languages"][0]["tabs"][0]["groups"]
            self.assertEqual(groups[-1]["group"], sync.MORE_GUIDES["ja"])
            self.assertEqual(groups[-1]["pages"], pages)

    def test_legacy_face_openapi_preserves_routes_without_public_navigation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            backend, previous, output = root / "backend", root / "previous", root / "output"

            def operation(properties: dict) -> dict:
                return {
                    "requestBody": {"content": {"application/json": {
                        "schema": {"type": "object", "properties": properties},
                    }}},
                    "responses": {"200": {"content": {"application/json": {
                        "example": {"image_url": "https://example.test/old.png"},
                    }}}},
                }

            source, legacy = [], {"openapi": "3.0.0", "paths": {}}
            for path in sorted(sync.LEGACY_FACE_PATHS):
                api_id = path.rsplit("/", 1)[-1]
                source.append({"id": api_id, "path": path})
                normal = {"image_url": {"type": "string"}}
                old, current = dict(normal), dict(normal)
                if path == "/face/detect-live":
                    old["face_model_version"] = {"type": "number"}
                    current["face_model_version"] = {"type": "string", "enum": ["3.0"], "example": "3.0"}
                elif path == "/face/swap":
                    current["async"] = {"type": "boolean"}
                legacy["paths"][path] = {"post": operation(old)}
                sync.write_json(backend / "openapi" / f"{api_id}.json", {"paths": {path: {"post": operation(current)}}})
            service = {"alias": "face-change", "private": True, "apis": source}
            mapping = backend / "cost" / "service_api_mapping.json"
            sync.write_json(mapping, [service])
            sync.write_json(previous / sync.LEGACY_FACE_OPENAPI, legacy)

            sync.sync_legacy_face_openapi(backend, output, previous)
            result = sync.load_json(output / sync.LEGACY_FACE_OPENAPI)
            self.assertEqual(set(result["paths"]), sync.LEGACY_FACE_PATHS)
            live_schema = result["paths"]["/face/detect-live"]["post"]["requestBody"]["content"]["application/json"]["schema"]
            swap_schema = result["paths"]["/face/swap"]["post"]["requestBody"]["content"]["application/json"]["schema"]
            self.assertEqual(live_schema["properties"]["face_model_version"], {"type": "string", "enum": ["3.0"], "example": "3.0"})
            self.assertEqual(swap_schema["properties"]["async"], {"type": "boolean"})
            self.assertFalse(sync.invalid_openapi_response_artifact_urls(result))

            nav = {"navigation": {"languages": [{"language": "en", "tabs": [
                {"tab": "Guides", "groups": [{"group": "Start", "pages": []}]},
                {"tab": "API", "groups": [
                    {"group": "Legacy Face", "openapi": {"source": "/openapi/face.json", "directory": "api-reference/face"}},
                    {"group": "Public", "openapi": {"source": "/openapi/public.json", "directory": "api-reference/public"}},
                ]},
            ]}]}}
            sync.write_json(output / "docs.json", nav)
            sync.write_json(output / "openapi/public.json", {"info": {"title": "Public"}})
            sync.refresh_generated_navigation(output, ["en"], {})
            self.assertEqual(sync.get_documented_service_aliases(output), {"public"})
            self.assertNotIn("/openapi/face.json", (output / "docs.json").read_text())
            self.assertNotIn("/openapi/face.json", (output / "en/api-reference.mdx").read_text())
            self.assertIn("/openapi/public.json", (output / "en/api-reference.mdx").read_text())

            source[0]["private"] = True
            sync.write_json(mapping, [service])
            withheld = root / "withheld"
            sync.sync_legacy_face_openapi(backend, withheld, previous)
            self.assertFalse((withheld / sync.LEGACY_FACE_OPENAPI).exists())

    def test_guide_description_uses_output_language(self) -> None:
        self.assertEqual(sync.guide_description("zh-Hans", "Gemini"), "Gemini 集成指南 - Ace Data Cloud")
        self.assertEqual(sync.guide_description("en", "Gemini"), "Gemini integration guide - Ace Data Cloud")
        self.assertEqual(sync.guide_description("ja", "Gemini"), "Gemini API guide - Ace Data Cloud")

    def test_mdx_sanitizer_does_not_close_fence_on_language_marker(self) -> None:
        translated = (
            "```\nexample\n```javascript\n<img class=\"code\">\n```\n\n"
            "<p><img src=\"https://example.com/image.png\" class=\"m-auto\"></p>\n\n"
            "```python\nprint('ok')\n```\n"
        )
        result = sync.convert_markdown_to_mdx(translated, "Translated guide")
        self.assertIn('<img class="code">', result)
        self.assertIn('<p><img src="https://example.com/image.png" className="m-auto" /></p>', result)
        self.assertIn("```python\nprint('ok')\n```", result)

    def test_mdx_sanitizer_preserves_hard_breaks_without_trailing_spaces(self) -> None:
        content = "First line  \nSecond line \n```text\ncode  \n```\n"
        result = sync.convert_markdown_to_mdx(content, "Guide")
        self.assertIn("First line\\\nSecond line\n", result)
        self.assertIn("```text\ncode\n```", result)
        self.assertNotIn("Second line \n", result)

    def test_response_blocks_include_commonmark_containers(self) -> None:
        content = (
            "Response:\n> ```json\n> {\"error\":\"restricted source\"}\n> ```\n"
            "Result:\n- ~~~yaml\n  error: restricted source\n  ~~~\n"
        )
        blocks = sync.response_blocks(content)
        self.assertEqual(len(blocks), 2)
        self.assertTrue(all("restricted source" in block for block in blocks))

    def test_structured_response_artifacts_are_sanitized_deterministically(self) -> None:
        content = (
            "Response:\n```json\n"
            '{"image_url":"https://media.invalid/a.png","video_urls":["https://media.invalid/a.mp4","https://media.invalid/b.mp4"]}'
            "\n```\n"
        )
        result = sync.neutralize_response_terms(content, ())
        self.assertIn("e724d7f13d.png?example=image-001", result)
        self.assertIn("04a043bd-6b23-4b4e-945c-ce48158c3eee-3a89912507c7.mp4?example=video-001", result)
        self.assertIn("04a043bd-6b23-4b4e-945c-ce48158c3eee-3a89912507c7.mp4?example=video-002", result)
        self.assertEqual(sync.neutralize_response_terms(content, (), sanitize_artifacts=False), content)

    def test_neutralize_terms_only_in_response_fence(self) -> None:
        content = (
            "Background restricted source.\n"
            "Request:\n```json\n{\"note\":\"restricted source\"}\n```\n"
            "Response:\n```json\n{\"error\":\"restricted source\"}\n```\n"
        )
        result = sync.neutralize_response_terms(content, ("restricted source",))
        self.assertEqual(result.count("restricted source"), 2)
        self.assertIn("model service", result)

    def test_validate_generated_tree_detects_nested_and_overencoded_values(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            nested = root / "en" / "guides"
            nested.mkdir(parents=True)
            target = nested / "guide.mdx"
            target.write_text("private%252Droute", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, r"en/guides/guide\.mdx \[identifier\]") as raised:
                sync.validate_generated_tree(root, (("private-route",), (), ()))
            self.assertNotIn("private-route", str(raised.exception))

            target.write_text("private%2525252Droute", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, r"en/guides/guide\.mdx \[undecodable\]"):
                sync.validate_generated_tree(root, (("private-route",), (), ()))

    def test_validate_generated_tree_reports_categories_without_values(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            target = root / "openapi" / "service.json"
            target.parent.mkdir(parents=True)
            target.write_text('{"description":"restricted source","url":"https://private.invalid/a"}', encoding="utf-8")

            with self.assertRaises(RuntimeError) as raised:
                sync.validate_generated_tree(root, ((), ("private.invalid",), ("restricted source",)))

            message = str(raised.exception)
            self.assertIn("openapi/service.json [host,term]", message)
            self.assertNotIn("private.invalid", message)
            self.assertNotIn("restricted source", message)

    def test_clean_schema_downgrades_numeric_exclusive_bounds(self) -> None:
        self.assertEqual(
            sync.clean_schema({"type": "number", "exclusiveMinimum": 0}),
            {"type": "number", "minimum": 0, "exclusiveMinimum": True},
        )

    def test_clean_openapi_normalizes_components_and_media_examples(self) -> None:
        spec = {
            "openapi": "3.0.0",
            "paths": {
                "/items": {
                    "post": {
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {"$ref": "#/components/schemas/Envelope"},
                                        "example": {"ok": True},
                                        "examples": {
                                            "raw": {"ok": True},
                                            "wrapped": {"summary": "Done", "value": {"ok": True}},
                                        },
                                    }
                                }
                            }
                        }
                    }
                }
            },
            "components": {
                "schemas": {
                    "Envelope": {
                        "type": "object",
                        "required": [],
                        "properties": {"ok": {"type": "boolean"}},
                    }
                }
            },
        }

        cleaned = sync.clean_openapi_spec(spec)

        self.assertNotIn("required", cleaned["components"]["schemas"]["Envelope"])
        examples = cleaned["paths"]["/items"]["post"]["responses"]["200"]["content"]["application/json"]["examples"]
        self.assertEqual(examples["raw"], {"value": {"ok": True}})
        self.assertEqual(examples["wrapped"], {"summary": "Done", "value": {"ok": True}})
        self.assertNotIn("example", cleaned["paths"]["/items"]["post"]["responses"]["200"]["content"]["application/json"])

    def test_openapi_artifact_validation_rejects_result_cdn_only_in_responses(self) -> None:
        request_only = {
            "paths": {
                "/items": {
                    "post": {
                        "requestBody": {"content": {"application/json": {"example": {"product_url": "https://input.example/item"}}}},
                        "responses": {"200": {"content": {"application/json": {"example": {"video_url": "https://platform2.cdn.acedata.cloud/video.mp4"}}}}},
                    }
                }
            }
        }
        self.assertTrue(sync.invalid_openapi_response_artifact_urls(request_only))

        request_only["paths"]["/items"]["post"]["responses"]["200"]["content"]["application/json"]["example"]["video_url"] = "https://media.invalid/video.mp4"
        self.assertTrue(sync.invalid_openapi_response_artifact_urls(request_only))

    def test_managed_paths_owns_all_generated_locales(self) -> None:
        paths = sync.managed_paths(["zh-Hans", "en"])
        self.assertIn(Path("zh-Hans/mcp"), paths)
        self.assertIn(Path("en/mcp"), paths)

    def test_clear_managed_paths_removes_stale_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            stale = root / "en" / "guides" / "stale.mdx"
            stale.parent.mkdir(parents=True)
            stale.write_text("stale", encoding="utf-8")

            sync.clear_managed_paths(root, [Path("en/guides")])

            self.assertFalse(stale.exists())

    def test_publish_cleans_manifest_and_backup_after_success(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            output = root / "output"
            staging = root / "staging"
            for base, value in ((output, "old"), (staging, "new")):
                path = base / "openapi"
                path.mkdir(parents=True)
                (path / "value.txt").write_text(value, encoding="utf-8")

            sync.publish_generated_tree(staging, output, [Path("openapi")])

            manifest, backup = sync.transaction_paths(output)
            self.assertEqual((output / "openapi/value.txt").read_text(), "new")
            self.assertFalse(manifest.exists())
            self.assertFalse(backup.exists())

    def test_baseexception_mid_publish_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            output = root / "output"
            staging = root / "staging"
            managed = [Path("openapi"), Path("en/guides")]
            for base, value in ((output, "old"), (staging, "new")):
                for relative in managed:
                    path = base / relative
                    path.mkdir(parents=True)
                    (path / "value.txt").write_text(value, encoding="utf-8")
            original_replace = sync.os.replace
            staged_swaps = 0

            def interrupting_replace(source, target):
                nonlocal staged_swaps
                if Path(source).is_relative_to(staging):
                    staged_swaps += 1
                    if staged_swaps == 2:
                        raise KeyboardInterrupt()
                return original_replace(source, target)

            sync.os.replace = interrupting_replace
            self.addCleanup(setattr, sync.os, "replace", original_replace)
            with self.assertRaises(KeyboardInterrupt):
                sync.publish_generated_tree(staging, output, managed)

            for relative in managed:
                self.assertEqual((output / relative / "value.txt").read_text(), "old")

    def test_next_run_recovers_unfinished_transaction(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            output = root / "output"
            target = output / "openapi"
            target.mkdir(parents=True)
            (target / "value.txt").write_text("new", encoding="utf-8")
            manifest_path, backup_root = sync.transaction_paths(output)
            backup = backup_root / "openapi"
            backup.mkdir(parents=True)
            (backup / "value.txt").write_text("old", encoding="utf-8")
            sync.atomic_write_json(
                manifest_path,
                {"phase": "publishing", "items": [{"relative": "openapi", "had_target": True, "state": "published"}]},
            )

            sync.restore_transaction(output)

            self.assertEqual((target / "value.txt").read_text(), "old")
            self.assertFalse(manifest_path.exists())
            self.assertFalse(backup_root.exists())

    def test_orphan_empty_backup_is_cleaned_on_next_run(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "output"
            output.mkdir()
            _manifest, backup = sync.transaction_paths(output)
            backup.mkdir()
            sync.restore_transaction(output)
            self.assertFalse(backup.exists())

    def test_orphan_nonempty_backup_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "output"
            output.mkdir()
            _manifest, backup = sync.transaction_paths(output)
            backup.mkdir()
            (backup / "evidence").write_text("old", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                sync.restore_transaction(output)
            self.assertTrue(backup.exists())

    def test_invalid_manifest_path_and_state_fail_closed(self) -> None:
        for item in (
            {"relative": "../outside", "had_target": True, "state": "published"},
            {"relative": "openapi", "had_target": True, "state": "unknown"},
        ):
            with self.assertRaises(RuntimeError):
                sync.validate_manifest({"phase": "publishing", "items": [item]})

    def test_restoring_state_completes_after_backup_rename_crash(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "output"
            target = output / "openapi"
            target.mkdir(parents=True)
            (target / "value.txt").write_text("old", encoding="utf-8")
            manifest, backup = sync.transaction_paths(output)
            backup.mkdir()
            sync.atomic_write_json(
                manifest,
                {"phase": "publishing", "items": [{"relative": "openapi", "had_target": True, "state": "restoring"}]},
            )
            sync.restore_transaction(output)
            self.assertEqual((target / "value.txt").read_text(), "old")
            self.assertFalse(manifest.exists())

    def test_published_state_without_backup_never_accepts_current_target(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "output"
            target = output / "openapi"
            target.mkdir(parents=True)
            (target / "value.txt").write_text("new", encoding="utf-8")
            manifest, backup = sync.transaction_paths(output)
            backup.mkdir()
            sync.atomic_write_json(
                manifest,
                {"phase": "publishing", "items": [{"relative": "openapi", "had_target": True, "state": "published"}]},
            )
            with self.assertRaises(RuntimeError):
                sync.restore_transaction(output)
            self.assertTrue(manifest.exists())
            self.assertEqual((target / "value.txt").read_text(), "new")

    def test_incomplete_recovery_keeps_manifest_and_backup(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "output"
            output.mkdir()
            manifest_path, backup_root = sync.transaction_paths(output)
            backup_root.mkdir()
            sync.atomic_write_json(
                manifest_path,
                {"phase": "publishing", "items": [{"relative": "openapi", "had_target": True, "state": "published"}]},
            )

            with self.assertRaises(RuntimeError):
                sync.restore_transaction(output)

            self.assertTrue(manifest_path.exists())
            self.assertTrue(backup_root.exists())


if __name__ == "__main__":
    unittest.main()

class PublicAssetUrlTests(unittest.TestCase):
    def test_content_addressed_primary_cdn_examples_are_allowed(self) -> None:
        payload = {
            "video_url": "https://cdn.acedata.cloud/assets/examples/kling/example-6a664a591a53.mp4"
        }
        self.assertFalse(sync.invalid_artifact_urls(payload))

    def test_suno_delivery_cdn_urls_follow_public_artifact_rules(self) -> None:
        path = "/suno/3f8c1800-7a96-4a2b-811f-5fee716a9e32.mp3"
        self.assertFalse(sync.invalid_artifact_urls({"audio_url": f"https://cdn.acedata2.cloud{path}"}))
        for url in (
            f"https://cdn.acedata2.cloud.example.org{path}",
            f"http://cdn.acedata2.cloud{path}",
            "https://cdn.acedata2.cloud/examples/audio-placeholder.mp3",
        ):
            with self.subTest(url=url):
                self.assertTrue(sync.invalid_artifact_urls({"audio_url": url}))

    def test_placeholder_examples_are_rejected(self) -> None:
        payload = {"video_url": "https://cdn.acedata.cloud/examples/video-placeholder.mp4"}
        self.assertTrue(sync.invalid_artifact_urls(payload))

    def test_sanitizer_uses_durable_primary_cdn_assets(self) -> None:
        counters = {"image": 0, "video": 0, "audio": 0}
        value = sync.sanitize_artifact_values(
            {"video_url": "https://bad.example/result.mp4"}, counters
        )
        self.assertTrue(value["video_url"].startswith("https://cdn.acedata.cloud/assets/examples/"))
        self.assertNotIn("platform2.cdn.acedata.cloud", value["video_url"])

    def test_result_cdn_is_rejected_for_published_artifacts(self) -> None:
        payload = {"video_url": "https://platform2.cdn.acedata.cloud/gemini/result.mp4"}
        self.assertTrue(sync.invalid_artifact_urls(payload))


class RetiredPublicAssetTests(unittest.TestCase):
    def test_generated_tree_rewrites_retired_fallback_assets(self) -> None:
        old_url, new_url = next(iter(sync.RETIRED_PUBLIC_ASSETS.items()))
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            page = root / "el/guides/producer/producer_wav.mdx"
            page.parent.mkdir(parents=True)
            page.write_text(f"Response:\n```json\n{{\"audio_url\":\"{old_url}\"}}\n```\n")
            sync.neutralize_generated_tree(root, ((), (), ()))
            content = page.read_text()
            self.assertIn(new_url, content)
            self.assertNotIn(old_url, content)

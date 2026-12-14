import json
import re
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
PAGES = ("authentication", "quickstart", "introduction", "services", "concepts/async-tasks")
IMAGE_ROOT = "https://raw.githubusercontent.com/AceDataCloud/NanoBananaDify/2522b2f57210597af2db866445319334a1677a23/_assets/tutorial/"


class PlatformEntryLinksTests(unittest.TestCase):
    def test_entry_pages_send_readers_to_localized_platform_pages(self):
        for language, locale in (("en", "en"), ("zh-Hans", "zh-cn")):
            for name in PAGES:
                with self.subTest(language=language, page=name):
                    text = (ROOT / language / f"{name}.mdx").read_text()
                    self.assertNotIn("create-api-key", text)
                    links = re.findall(r'(?<=\]\()[^)]+|(?<=href=")[^"]+', text)
                    self.assertTrue(links)
                    for link in links:
                        parsed = urlparse(link)
                        if parsed.netloc == "raw.githubusercontent.com":
                            self.assertTrue(link.startswith(IMAGE_ROOT))
                            continue
                        self.assertEqual(parsed.netloc, "platform.acedata.cloud", link)
                        self.assertEqual(parse_qs(parsed.query).get("lang"), [locale], link)

    def test_key_instructions_keep_only_the_copy_screen_before_the_request(self):
        for language in ("en", "zh-Hans"):
            authentication = (ROOT / language / "authentication.mdx").read_text()
            self.assertIn("platform.acedata.cloud/console/applications?", authentication)
            self.assertIn(IMAGE_ROOT + "get-api-key-en.png", authentication)
            self.assertNotIn("create-api-key", authentication)
            quickstart = (ROOT / language / "quickstart.mdx").read_text()
            self.assertIn("platform.acedata.cloud/console/applications?", quickstart)
            self.assertIn(IMAGE_ROOT + "get-api-key-en.png", quickstart)
            self.assertLess(quickstart.index("get-api-key-en.png"), quickstart.index("export ACEDATACLOUD_API_KEY"))

    def test_each_chat_first_request_has_a_response_json(self):
        for language in ("en", "zh-Hans"):
            for name in ("quickstart", "authentication"):
                with self.subTest(language=language, page=name):
                    text = (ROOT / language / f"{name}.mdx").read_text()
                    self.assertIn("platform.acedata.cloud/documents/openai-chat-completions-integration?", text)
                    request_end = text.index("```", text.index("curl --fail-with-body"))
                    response = re.search(r"```json\n(.*?)\n```", text[request_end:], re.S)
                    self.assertIsNotNone(response)
                    payload = json.loads(response.group(1))
                    self.assertEqual(payload["object"], "chat.completion")
                    self.assertEqual(payload["model"], "gpt-6-luna")
                    self.assertTrue(payload["choices"][0]["message"]["content"])
                    self.assertEqual(payload["choices"][0]["finish_reason"], "stop")

    def test_localized_quickstarts_pair_current_requests_with_response_json(self):
        spec = json.loads((ROOT / "openapi/claude.json").read_text())
        schema = spec["paths"]["/v1/chat/completions"]["post"]["requestBody"]["content"]["application/json"]["schema"]
        pages = [page for page in ROOT.glob("*/quickstart.mdx") if page.parent.name not in ("en", "zh-Hans")]
        self.assertTrue(pages)
        for page in pages:
            with self.subTest(page=page):
                text = page.read_text()
                tabs = re.findall(r'<Tab title="([^"]+)">\n(.*?)\n</Tab>', text, re.S)
                self.assertEqual([title for title, _ in tabs], ["cURL", "Python", "JavaScript"])
                for title, body in tabs:
                    blocks = re.findall(r"```([^\n]*)\n(.*?)\n```", body, re.S)
                    self.assertEqual(len(blocks), 2)
                    request, result = blocks
                    self.assertEqual(result[0], "json")
                    self.assertNotIn("claude-sonnet-4-20250514", request[1])
                    model = re.search(r'model"?:\s*"([^"]+)"', request[1]).group(1)
                    self.assertIn(model, schema["properties"]["model"]["enum"])
                    for field in schema["required"]:
                        self.assertRegex(request[1], rf'{field}"?:')
                    self.assertIn('"Hello"', request[1])
                    payload = json.loads(result[1])
                    self.assertEqual(payload["model"], model)
                    self.assertEqual(payload["object"], "chat.completion")
                    self.assertEqual(payload["choices"][0]["message"]["content"], "Hello! How can I help you today?")
                    self.assertEqual(payload["choices"][0]["finish_reason"], "stop")
                    self.assertIn("choices[0].message.content", text)

    def test_localized_quickstarts_keep_general_key_steps_and_platform_help(self):
        for page in ROOT.glob("*/quickstart.mdx"):
            if page.parent.name in ("en", "zh-Hans"):
                continue
            with self.subTest(page=page):
                text = page.read_text()
                locale = "zh-tw" if page.parent.name == "zh-Hant" else page.parent.name
                self.assertIn(f"platform.acedata.cloud/console/applications?lang={locale}", text)
                self.assertIn("General application", text)
                self.assertIn("Initialize General Application", text)
                self.assertIn(IMAGE_ROOT + "get-api-key-en.png", text)
                self.assertLess(text.index("get-api-key-en.png"), text.index("curl --fail-with-body"))
                self.assertIn(f"platform.acedata.cloud/models?lang={locale}", text)
                self.assertIn(f"platform.acedata.cloud/documents/acedatacloud-sdk?lang={locale}", text)
                self.assertIn(f'href="https://platform.acedata.cloud/documents/claude-chat-completion-integration?lang={locale}"', text)
                self.assertNotIn("create-api-key", text)
                self.assertNotIn("platform-credential-create", text)
                self.assertNotIn("docs.acedata.cloud", text)

    def test_introductions_do_not_promote_retired_image_models(self):
        for page in ROOT.glob("*/introduction.mdx"):
            with self.subTest(page=page):
                self.assertNotIn("DALL·E", page.read_text())

    def test_dify_accepts_sonnet_5_5_chat_completions(self):
        for language, locale, support_text, excluded_text in (
            ("en", "en", "`claude-sonnet-5-5` now supports", "Messages-only models"),
            ("zh-Hans", "zh-cn", "`claude-sonnet-5-5` 现已支持", "仅支持 Messages 的模型"),
        ):
            with self.subTest(language=language):
                text = (ROOT / language / "integrations/dify.mdx").read_text()
                self.assertIn(support_text, text)
                self.assertIn(
                    f"[Chat Completions](https://platform.acedata.cloud/documents/claude-chat-completion-integration?lang={locale})",
                    text,
                )
                excluded_sentence = next(sentence for sentence in re.split(r"[.。]", text) if excluded_text in sentence)
                self.assertNotIn("claude-sonnet-5-5", excluded_sentence)
                self.assertIn("`gpt-4.1-mini`", text)
                self.assertIn("`/v1/models`", text)

    def test_async_example_shows_submission_pending_and_complete_results(self):
        for language in ("en", "zh-Hans"):
            text = (ROOT / language / "concepts/async-tasks.mdx").read_text()
            self.assertIn("platform.acedata.cloud/documents/acemusic-audios-integration?", text)
            self.assertIn("platform.acedata.cloud/documents/acemusic-tasks-integration?", text)
            examples = [json.loads(value) for value in re.findall(r"```json\n(.*?)\n```", text, re.S)]
            submitted, pending, completed = examples[:3]
            self.assertEqual(submitted["status"], "created")
            self.assertEqual(submitted["task_id"], pending["id"])
            self.assertEqual(pending["id"], completed["id"])
            self.assertEqual(pending["state"], "processing")
            self.assertIsNone(pending["finished_at"])
            self.assertFalse(pending["response"]["success"])
            self.assertEqual(completed["state"], "succeeded")
            self.assertTrue(completed["response"]["success"])
            tracks = completed["response"]["data"]
            self.assertEqual(len(tracks), 2)
            self.assertEqual(len({track["id"] for track in tracks}), 2)
            self.assertTrue(all(track["state"] == "succeeded" and track["audio_url"] for track in tracks))


if __name__ == "__main__":
    unittest.main()

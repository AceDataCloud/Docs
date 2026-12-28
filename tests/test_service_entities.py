from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
OPERATOR = "GERMEY TECHNOLOGY (HONG KONG) LIMITED"
AFFILIATES = ("Germey Technology, LLC", "山东静觅网络科技有限公司", "北京静觅网络科技有限公司")


class ServiceEntityTests(unittest.TestCase):
    def test_legal_resources_identify_the_operator_across_locales(self):
        languages = [p.parent for p in ROOT.glob("*/resources") if p.is_dir()]
        self.assertTrue(languages)
        for locale in languages:
            with self.subTest(language=locale.name):
                for name in ("terms", "privacy", "support"):
                    text = (locale / "resources" / f"{name}.mdx").read_text(encoding="utf-8")
                    self.assertIn(OPERATOR, text)
                    self.assertIn("office@acedata.cloud", text)
                    self.assertNotIn("office@germey.tech", text)
                    for entity in AFFILIATES:
                        if name == "terms":
                            self.assertIn(f"- {entity} (", text)
                            self.assertEqual(text.count(entity), 1)
                        else:
                            self.assertNotIn(entity, text)

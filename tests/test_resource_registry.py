import copy
import datetime
import json
import re
import tempfile
import unittest
from pathlib import Path

from plate_core.resource_registry import (
    ResourceRegistryError,
    is_valid_resource_registry,
    load_resource_registry,
    validate_resource_registry,
)


SCHEMA_PATH = Path(__file__).resolve().parents[1] / "src" / "plate_core" / "data" / "resource_registry.schema.json"

VALID_REGISTRY = {
    "schema_version": 1,
    "resources": [
        {
            "name": "Example Atlas",
            "url": "https://example.com/atlas",
            "maker": "example.com",
            "license": "unconfirmed",
            "good_for": "Reference for example systems.",
            "module_tags": ["game-design", "reference"],
            "vetted": "2026-12-29",
        }
    ],
}


class ResourceRegistryTests(unittest.TestCase):
    def test_valid_entry(self):
        validate_resource_registry(VALID_REGISTRY)
        self.assertTrue(is_valid_resource_registry(VALID_REGISTRY))

    def test_missing_required_field(self):
        registry = copy.deepcopy(VALID_REGISTRY)
        del registry["resources"][0]["maker"]
        with self.assertRaises(ResourceRegistryError):
            validate_resource_registry(registry)
        self.assertFalse(is_valid_resource_registry(registry))

    def test_bad_urls(self):
        for bad_url in ("example.com/atlas", "ftp://example.com/atlas", "https://", "https://user@example.com"):
            with self.subTest(url=bad_url):
                registry = copy.deepcopy(VALID_REGISTRY)
                registry["resources"][0]["url"] = bad_url
                with self.assertRaises(ResourceRegistryError):
                    validate_resource_registry(registry)

    def registry_with_url(self, url):
        registry = copy.deepcopy(VALID_REGISTRY)
        registry["resources"][0]["url"] = url
        return registry

    def assert_invalid(self, registry, message):
        with self.assertRaisesRegex(ResourceRegistryError, message):
            validate_resource_registry(registry)

    def test_schema_version_must_be_an_integer(self):
        for version in (True, 1.0, "1", 2, None):
            with self.subTest(version=version):
                self.assert_invalid({**VALID_REGISTRY, "schema_version": version}, "schema_version")

    def test_duplicates_ignore_case_and_trailing_slash(self):
        cases = (
            ("name", {"name": "EXAMPLE atlas ", "url": "https://example.com/other"}),
            ("url", {"name": "Other", "url": "https://example.com/atlas"}),
            ("url", {"name": "Other", "url": "https://example.com/atlas/"}),
            ("url", {"name": "Other", "url": "HTTPS://Example.com/Atlas"}),
        )
        for field, overrides in cases:
            with self.subTest(**overrides):
                registry = copy.deepcopy(VALID_REGISTRY)
                registry["resources"].append({**registry["resources"][0], **overrides})
                self.assert_invalid(registry, rf"resources\[1\]\.{field} duplicates")

    def test_vetted_formats(self):
        today = datetime.datetime.now(datetime.timezone.utc).date()
        future = (today + datetime.timedelta(days=2)).isoformat()
        registry = copy.deepcopy(VALID_REGISTRY)
        for vetted in ("unconfirmed", "2024-02-29", today.isoformat()):
            with self.subTest(vetted=vetted):
                registry["resources"][0]["vetted"] = vetted
                validate_resource_registry(registry)
        for vetted in ("20240229", "2024-W09-4", "2023-02-29", "2024-2-9", "2024-02-29\n", "Unconfirmed", future):
            with self.subTest(vetted=vetted):
                registry["resources"][0]["vetted"] = vetted
                self.assert_invalid(registry, "vetted")

    def test_load_errors_are_registry_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "registry.json"
            with self.assertRaisesRegex(ResourceRegistryError, "unable to read"):
                load_resource_registry(path)
            for content, message in ((b"{", "invalid registry JSON"), (b"\xff", "not valid UTF-8"), (b"[]", "object")):
                with self.subTest(content=content):
                    path.write_bytes(content)
                    with self.assertRaisesRegex(ResourceRegistryError, message):
                        load_resource_registry(path)

    def test_schema_patterns_match_shipped_entries_and_reject_bad_values(self):
        resources = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))["properties"]["resources"]
        self.assertTrue(resources["uniqueItems"])
        properties = resources["items"]["properties"]
        url_pattern = properties["url"]["pattern"]
        unconfirmed, date = properties["vetted"]["anyOf"]
        self.assertEqual(unconfirmed, {"const": "unconfirmed"})

        entries = load_resource_registry()["resources"]
        self.assertEqual(len(entries), 2)
        for entry in entries:
            with self.subTest(name=entry["name"]):
                self.assertRegex(entry["url"], url_pattern)
                self.assertRegex(entry["vetted"], date["pattern"])
        for url in ("ftp://example.com", "https://", "https://?q=1", "https://#top", "https://user@example.com", "https://example.com/a b"):
            with self.subTest(url=url):
                self.assertIsNone(re.search(url_pattern, url))
                self.assertFalse(is_valid_resource_registry(self.registry_with_url(url)))
        for url in ("https://example.com?q=1", "https://example.com#top", "http://example.com:8080/a?b#c", "https://example.com/@user"):
            with self.subTest(url=url):
                self.assertRegex(url, url_pattern)
                validate_resource_registry(self.registry_with_url(url))
        for vetted in ("20240229", "2024-W09-4", "2024-13-01", "2024-02-32", "soon"):
            with self.subTest(vetted=vetted):
                self.assertIsNone(re.search(date["pattern"], vetted))

    def test_payload_registry_contains_loopyhop_entries(self):
        registry = load_resource_registry()
        validate_resource_registry(registry)
        by_name = {entry["name"]: entry for entry in registry["resources"]}
        self.assertEqual(by_name["Gameplay Atlas"]["url"], "https://gameplayatlas.loopyhop.com/")
        self.assertEqual(by_name["Game Art Style"]["url"], "https://gameartstyle.loopyhop.com/")
        for entry in by_name.values():
            self.assertEqual(entry["maker"], "loopyhop.com")
            self.assertEqual(entry["license"], "unconfirmed")


if __name__ == "__main__":
    unittest.main()

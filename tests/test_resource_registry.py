import copy
import unittest

from plate_core.resource_registry import (
    ResourceRegistryError,
    is_valid_resource_registry,
    load_resource_registry,
    validate_resource_registry,
)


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

"""Offline unit tests for :mod:`plate_core.version_sync` (#1627)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from plate_core import version_sync


VERSION = "1.2.3"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _json_text(data: object) -> str:
    return json.dumps(data, indent=2) + "\n"


def make_repo(root: Path, version: str = VERSION) -> None:
    _write(root / "pyproject.toml", f'[project]\nname = "plate"\nversion = "{version}"\n')
    _write(root / "src" / "plate_core" / "__init__.py", f'__version__ = "{version}"\n')
    _write(root / "plugin" / "plugin.json", _json_text({"name": "plugin", "version": version}))
    _write(root / ".plugin" / "plugin.json", _json_text({"name": "dotplugin", "version": version}))
    _write(
        root / ".github" / "plugin" / "marketplace.json",
        _json_text(
            {
                "metadata": {"version": version, "name": "meta"},
                "plugins": [{"version": version, "id": "p"}],
            }
        ),
    )
    _write(
        root / ".grok-plugin" / "marketplace.json",
        _json_text({"plugins": [{"version": version, "id": "p"}]}),
    )


CANONICAL_KEYS = [
    "src/plate_core/__init__.py",
    "pyproject.toml",
    "plugin/plugin.json",
    ".plugin/plugin.json",
    ".github/plugin/marketplace.json",
    ".grok-plugin/marketplace.json",
]


class VersionSyncUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def copilot_market(self) -> Path:
        return self.root / ".github" / "plugin" / "marketplace.json"

    def grok_market(self) -> Path:
        return self.root / ".grok-plugin" / "marketplace.json"

    def init_file(self) -> Path:
        return self.root / "src" / "plate_core" / "__init__.py"

    def pyproject(self) -> Path:
        return self.root / "pyproject.toml"

    def plugin_json(self) -> Path:
        return self.root / "plugin" / "plugin.json"

    def snapshot(self, paths: list[Path]) -> dict[Path, bytes]:
        return {p: p.read_bytes() for p in paths if p.exists()}

    def assert_unchanged(self, snap: dict[Path, bytes]) -> None:
        for path, data in snap.items():
            self.assertEqual(path.read_bytes(), data, f"{path} changed")

    # ---- repository_version_targets -------------------------------------

    def test_repository_version_targets_six_canonical_paths_in_order(self) -> None:
        targets = version_sync.repository_version_targets(self.root)
        expected = [
            self.root.resolve() / "src" / "plate_core" / "__init__.py",
            self.root.resolve() / "pyproject.toml",
            self.root.resolve() / "plugin" / "plugin.json",
            self.root.resolve() / ".plugin" / "plugin.json",
            self.root.resolve() / ".github" / "plugin" / "marketplace.json",
            self.root.resolve() / ".grok-plugin" / "marketplace.json",
        ]
        self.assertEqual(targets, expected)
        self.assertEqual(len(targets), 6)

    # ---- find_repo_root -------------------------------------------------

    def test_find_repo_root_from_root_nested_and_file(self) -> None:
        make_repo(self.root)
        self.assertEqual(version_sync.find_repo_root(self.root), self.root.resolve())

        nested = self.root / "a" / "b"
        nested.mkdir(parents=True)
        self.assertEqual(version_sync.find_repo_root(nested), self.root.resolve())

        marker = self.root / "somefile.txt"
        marker.write_text("x", encoding="utf-8")
        self.assertEqual(version_sync.find_repo_root(marker), self.root.resolve())

    def test_find_repo_root_raises_when_no_root(self) -> None:
        with self.assertRaises(RuntimeError):
            version_sync.find_repo_root(self.root)

    # ---- read_repository_versions --------------------------------------

    def test_read_versions_missing_canonical_files_returns_empty(self) -> None:
        self.assertEqual(version_sync.read_repository_versions(self.root), {})

    def test_read_versions_returns_all_six(self) -> None:
        make_repo(self.root)
        versions = version_sync.read_repository_versions(self.root)
        self.assertEqual(list(versions.keys()), CANONICAL_KEYS)
        self.assertEqual(versions, {key: VERSION for key in CANONICAL_KEYS})

    def test_read_versions_missing_copilot_metadata_version(self) -> None:
        make_repo(self.root)
        _write(
            self.copilot_market(),
            _json_text({"metadata": {}, "plugins": [{"version": VERSION}]}),
        )
        with self.assertRaises(RuntimeError):
            version_sync.read_repository_versions(self.root)

    def test_read_versions_zero_copilot_plugins(self) -> None:
        make_repo(self.root)
        _write(
            self.copilot_market(),
            _json_text({"metadata": {"version": VERSION}, "plugins": []}),
        )
        with self.assertRaises(RuntimeError):
            version_sync.read_repository_versions(self.root)

    def test_read_versions_multiple_copilot_plugins(self) -> None:
        make_repo(self.root)
        _write(
            self.copilot_market(),
            _json_text(
                {
                    "metadata": {"version": VERSION},
                    "plugins": [{"version": VERSION}, {"version": VERSION}],
                }
            ),
        )
        with self.assertRaises(RuntimeError):
            version_sync.read_repository_versions(self.root)

    def test_read_versions_non_dict_copilot_plugin(self) -> None:
        make_repo(self.root)
        _write(
            self.copilot_market(),
            _json_text({"metadata": {"version": VERSION}, "plugins": [VERSION]}),
        )
        with self.assertRaises(RuntimeError):
            version_sync.read_repository_versions(self.root)

    def test_read_versions_missing_copilot_plugin_version(self) -> None:
        make_repo(self.root)
        _write(
            self.copilot_market(),
            _json_text({"metadata": {"version": VERSION}, "plugins": [{}]}),
        )
        with self.assertRaises(RuntimeError):
            version_sync.read_repository_versions(self.root)

    def test_read_versions_copilot_metadata_plugin_mismatch(self) -> None:
        make_repo(self.root)
        _write(
            self.copilot_market(),
            _json_text({"metadata": {"version": VERSION}, "plugins": [{"version": "9.9.9"}]}),
        )
        with self.assertRaises(RuntimeError):
            version_sync.read_repository_versions(self.root)

    def test_read_versions_missing_grok_plugin_version(self) -> None:
        make_repo(self.root)
        _write(self.grok_market(), _json_text({"plugins": [{}]}))
        with self.assertRaises(RuntimeError):
            version_sync.read_repository_versions(self.root)

    def test_read_versions_invalid_grok_plugin_entries(self) -> None:
        make_repo(self.root)
        _write(self.grok_market(), _json_text({"plugins": []}))
        with self.assertRaises(RuntimeError):
            version_sync.read_repository_versions(self.root)

        make_repo(self.root)
        _write(self.grok_market(), _json_text({"plugins": [VERSION]}))
        with self.assertRaises(RuntimeError):
            version_sync.read_repository_versions(self.root)

    def test_read_versions_grok_copilot_mismatch(self) -> None:
        make_repo(self.root)
        _write(self.grok_market(), _json_text({"plugins": [{"version": "9.9.9"}]}))
        with self.assertRaises(RuntimeError):
            version_sync.read_repository_versions(self.root)

    def test_read_versions_empty_non_string_or_missing_json_plugin_version(self) -> None:
        for bad in ({"version": ""}, {"version": 123}, {}):
            with self.subTest(bad=bad):
                make_repo(self.root)
                _write(self.plugin_json(), _json_text(bad))
                with self.assertRaises(RuntimeError):
                    version_sync.read_repository_versions(self.root)

    def test_read_versions_missing_or_duplicate_text_version_fields(self) -> None:
        cases = [
            (self.init_file, "# no version here\n"),
            (self.init_file, '__version__ = "1.0.0"\n__version__ = "1.2.3"\n'),
            (self.pyproject, '[project]\nname = "plate"\n'),
            (self.pyproject, '[project]\nversion = "1.0.0"\nversion = "1.2.3"\n'),
        ]
        for target, text in cases:
            with self.subTest(target=target.__name__, text=text):
                make_repo(self.root)
                _write(target(), text)
                with self.assertRaises(RuntimeError):
                    version_sync.read_repository_versions(self.root)

    # ---- sync_repository_version ---------------------------------------

    def test_sync_returns_empty_when_canonical_files_missing(self) -> None:
        self.assertEqual(version_sync.sync_repository_version("9.9.9", self.root), [])

    def test_sync_updates_all_six_preserves_content_and_returns_targets(self) -> None:
        make_repo(self.root)
        targets = version_sync.sync_repository_version("9.9.9", self.root)
        self.assertEqual(targets, version_sync.repository_version_targets(self.root))

        self.assertEqual(
            self.init_file().read_text(encoding="utf-8"),
            '__version__ = "9.9.9"\n',
        )
        pyproject_text = self.pyproject().read_text(encoding="utf-8")
        self.assertIn('name = "plate"', pyproject_text)
        self.assertIn('version = "9.9.9"', pyproject_text)

        plugin = json.loads(self.plugin_json().read_text(encoding="utf-8"))
        self.assertEqual(plugin["name"], "plugin")
        self.assertEqual(plugin["version"], "9.9.9")

        dot_plugin = json.loads(
            (self.root / ".plugin" / "plugin.json").read_text(encoding="utf-8")
        )
        self.assertEqual(dot_plugin["name"], "dotplugin")
        self.assertEqual(dot_plugin["version"], "9.9.9")

        copilot = json.loads(self.copilot_market().read_text(encoding="utf-8"))
        self.assertEqual(copilot["metadata"]["name"], "meta")
        self.assertEqual(copilot["metadata"]["version"], "9.9.9")
        self.assertEqual(copilot["plugins"][0]["id"], "p")
        self.assertEqual(copilot["plugins"][0]["version"], "9.9.9")

        grok = json.loads(self.grok_market().read_text(encoding="utf-8"))
        self.assertEqual(grok["plugins"][0]["id"], "p")
        self.assertEqual(grok["plugins"][0]["version"], "9.9.9")

    def test_sync_dry_run_returns_targets_and_leaves_files_unchanged(self) -> None:
        make_repo(self.root)
        targets = version_sync.repository_version_targets(self.root)
        snap = self.snapshot(targets)
        result = version_sync.sync_repository_version("9.9.9", self.root, dry_run=True)
        self.assertEqual(result, targets)
        self.assert_unchanged(snap)

    def test_sync_to_current_version_is_stable(self) -> None:
        make_repo(self.root)
        targets = version_sync.repository_version_targets(self.root)
        snap = self.snapshot(targets)
        version_sync.sync_repository_version(VERSION, self.root)
        self.assert_unchanged(snap)

    def test_sync_missing_text_target_raises(self) -> None:
        make_repo(self.root)
        real = version_sync.repository_version_targets(self.root)
        patched = [self.root / "missing_init.py", *real[1:]]
        with mock.patch.object(version_sync, "repository_version_targets", return_value=patched):
            with self.assertRaises(RuntimeError):
                version_sync.sync_repository_version("9.9.9", self.root)

    def test_sync_text_target_without_version_field_raises(self) -> None:
        make_repo(self.root)
        _write(self.init_file(), "# no version here\n")
        with self.assertRaises(RuntimeError):
            version_sync.sync_repository_version("9.9.9", self.root)

        make_repo(self.root)
        _write(self.pyproject(), '[project]\nname = "plate"\n')
        with self.assertRaises(RuntimeError):
            version_sync.sync_repository_version("9.9.9", self.root)

    def test_sync_invalid_marketplace_plugin_entries_raise(self) -> None:
        make_repo(self.root)
        _write(
            self.copilot_market(),
            _json_text({"metadata": {"version": VERSION}, "plugins": []}),
        )
        with self.assertRaises(RuntimeError):
            version_sync.sync_repository_version("9.9.9", self.root)

        make_repo(self.root)
        _write(self.grok_market(), _json_text({"plugins": [VERSION]}))
        with self.assertRaises(RuntimeError):
            version_sync.sync_repository_version("9.9.9", self.root)


if __name__ == "__main__":
    unittest.main()

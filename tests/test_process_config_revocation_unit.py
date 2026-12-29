"""Offline unit tests for process_config and lease revocation (#1618).

Asserts the CURRENT behaviour of ``src/plate_core/process_config.py`` and
``src/plate_core/leases/revocation.py``. Uses temporary files only; no network
and no subprocess.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml

from plate_core.process_config import (
    DEFAULT_LEASES_CONFIG,
    load_merged_process_config,
    load_process_yaml_dict,
    merge_process_config_with_defaults,
    normalize_leases_config,
    parse_duration_value,
)
from plate_core.leases.revocation import RevocationLedger


class ParseDurationValueTests(unittest.TestCase):
    def test_zero_and_positive_ints(self) -> None:
        self.assertEqual(parse_duration_value(0), 0)
        self.assertEqual(parse_duration_value(5), 5)
        self.assertEqual(parse_duration_value(3600), 3600)

    def test_positive_integral_float(self) -> None:
        self.assertEqual(parse_duration_value(30.0), 30)

    def test_negative_integral_float_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            parse_duration_value(-5.0)

    def test_numeric_strings_with_whitespace(self) -> None:
        self.assertEqual(parse_duration_value(" 30 "), 30)
        self.assertEqual(parse_duration_value("\t0\n"), 0)

    def test_suffixes_uppercase_and_internal_whitespace(self) -> None:
        self.assertEqual(parse_duration_value("2h"), 7200)
        self.assertEqual(parse_duration_value("2H"), 7200)
        self.assertEqual(parse_duration_value("90m"), 5400)
        self.assertEqual(parse_duration_value("90M"), 5400)
        self.assertEqual(parse_duration_value("30s"), 30)
        self.assertEqual(parse_duration_value("30S"), 30)
        self.assertEqual(parse_duration_value(" 2 h "), 7200)
        self.assertEqual(parse_duration_value("3\tm"), 180)

    def test_none_and_booleans_raise_value_error(self) -> None:
        with self.assertRaises(ValueError):
            parse_duration_value(None)
        with self.assertRaises(ValueError):
            parse_duration_value(True)
        with self.assertRaises(ValueError):
            parse_duration_value(False)

    def test_negative_ints_raise_value_error(self) -> None:
        with self.assertRaises(ValueError):
            parse_duration_value(-1)

    def test_fractional_floats_inf_and_lists_raise_type_error(self) -> None:
        with self.assertRaises(TypeError):
            parse_duration_value(1.5)
        with self.assertRaises(TypeError):
            parse_duration_value(float("inf"))
        with self.assertRaises(TypeError):
            parse_duration_value([1])
        with self.assertRaises(TypeError):
            parse_duration_value({"seconds": 1})

    def test_empty_negative_string_and_unknown_unit_raise_value_error(self) -> None:
        with self.assertRaises(ValueError):
            parse_duration_value("")
        with self.assertRaises(ValueError):
            parse_duration_value("-5")
        with self.assertRaises(ValueError):
            parse_duration_value("5x")


class NormalizeLeasesConfigTests(unittest.TestCase):
    def test_none_gives_defaults_plus_derived_deadline(self) -> None:
        result = normalize_leases_config(None)
        self.assertEqual(result["adapter"], "local")
        self.assertEqual(result["ttl_s"], 600)
        self.assertEqual(result["grace_s"], 60)
        self.assertEqual(result["no_capacity_deadline"], "6h")
        self.assertEqual(result["revocations_before_human"], 3)
        self.assertEqual(result["no_capacity_deadline_s"], 21600)

    def test_empty_mapping_gives_defaults(self) -> None:
        self.assertEqual(normalize_leases_config({}), normalize_leases_config(None))

    def test_adapter_whitespace_stripped(self) -> None:
        self.assertEqual(normalize_leases_config({"adapter": "  local  "})["adapter"], "local")

    def test_non_string_and_blank_adapter_rejected(self) -> None:
        with self.assertRaises(ValueError):
            normalize_leases_config({"adapter": 5})
        with self.assertRaises(ValueError):
            normalize_leases_config({"adapter": "   "})

    def test_non_mapping_rejected(self) -> None:
        with self.assertRaises(TypeError):
            normalize_leases_config(["local"])
        with self.assertRaises(TypeError):
            normalize_leases_config("local")

    def test_extra_keys_preserved(self) -> None:
        result = normalize_leases_config({"adapter": "local", "extra": "keep-me"})
        self.assertEqual(result["extra"], "keep-me")

    def test_ttl_rejections(self) -> None:
        with self.assertRaises(ValueError):
            normalize_leases_config({"ttl_s": 0})
        with self.assertRaises(ValueError):
            normalize_leases_config({"ttl_s": -1})
        with self.assertRaises(ValueError):
            normalize_leases_config({"ttl_s": "10"})

    def test_grace_zero_allowed_negative_rejected(self) -> None:
        self.assertEqual(normalize_leases_config({"grace_s": 0})["grace_s"], 0)
        with self.assertRaises(ValueError):
            normalize_leases_config({"grace_s": -1})

    def test_revocations_before_human_zero_rejected(self) -> None:
        with self.assertRaises(ValueError):
            normalize_leases_config({"revocations_before_human": 0})

    def test_overriding_duration_recomputes_seconds(self) -> None:
        result = normalize_leases_config({"no_capacity_deadline": "90m"})
        self.assertEqual(result["no_capacity_deadline"], "90m")
        self.assertEqual(result["no_capacity_deadline_s"], 5400)

    def test_input_not_mutated(self) -> None:
        raw = {"adapter": "  local  ", "extra": "x"}
        normalize_leases_config(raw)
        self.assertEqual(raw, {"adapter": "  local  ", "extra": "x"})


class LoadProcessYamlDictTests(unittest.TestCase):
    def test_mapping_from_path_and_str(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "process.yml"
            p.write_text("leases:\n  adapter: local\n", encoding="utf-8")
            by_path = load_process_yaml_dict(p)
            by_str = load_process_yaml_dict(str(p))
            self.assertEqual(by_path, {"leases": {"adapter": "local"}})
            self.assertEqual(by_str, by_path)

    def test_empty_document_gives_empty_dict(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "empty.yml"
            p.write_text("", encoding="utf-8")
            self.assertEqual(load_process_yaml_dict(p), {})

    def test_top_level_list_raises_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "list.yml"
            p.write_text("- a\n- b\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_process_yaml_dict(p)

    def test_missing_file_raises_file_not_found(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "nope.yml"
            with self.assertRaises(FileNotFoundError):
                load_process_yaml_dict(p)

    def test_invalid_yaml_raises_yaml_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bad.yml"
            p.write_text("key: [unterminated\n", encoding="utf-8")
            with self.assertRaises(yaml.YAMLError):
                load_process_yaml_dict(p)


class MergeProcessConfigTests(unittest.TestCase):
    def test_preserves_other_keys_and_defaults_leases(self) -> None:
        data = {"other": {"a": 1}, "leases": {"adapter": "local"}}
        result = merge_process_config_with_defaults(data)
        self.assertEqual(result["other"], {"a": 1})
        self.assertEqual(result["leases"]["ttl_s"], DEFAULT_LEASES_CONFIG["ttl_s"])
        self.assertEqual(result["leases"]["adapter"], "local")

    def test_does_not_mutate_input(self) -> None:
        data = {"other": 1, "leases": {"adapter": "local"}}
        result = merge_process_config_with_defaults(data)
        self.assertEqual(data, {"other": 1, "leases": {"adapter": "local"}})
        result["other"] = 2
        result["leases"]["adapter"] = "changed"
        self.assertEqual(data, {"other": 1, "leases": {"adapter": "local"}})

    def test_load_merged_process_config_preserves_and_does_not_mutate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "process.yml"
            p.write_text("other: 7\nleases:\n  grace_s: 0\n", encoding="utf-8")
            result = load_merged_process_config(p)
            self.assertEqual(result["other"], 7)
            self.assertEqual(result["leases"]["grace_s"], 0)
            self.assertEqual(result["leases"]["ttl_s"], DEFAULT_LEASES_CONFIG["ttl_s"])


class RevocationLedgerTests(unittest.TestCase):
    @staticmethod
    def _recorder(order: list[str]):
        def rollback() -> None:
            order.append("rollback")

        def requeue() -> None:
            order.append("requeue")

        return rollback, requeue

    def test_rollback_runs_before_requeue(self) -> None:
        order: list[str] = []
        rollback, requeue = self._recorder(order)
        ledger = RevocationLedger(threshold=3)
        ledger.note_revoked_renew("r", rollback_reservation=rollback, requeue=requeue)
        self.assertEqual(order, ["rollback", "requeue"])

    def test_returns_requeue_below_threshold_and_needs_human_at_or_above(self) -> None:
        order: list[str] = []
        rollback, requeue = self._recorder(order)
        ledger = RevocationLedger(threshold=2)
        self.assertEqual(
            ledger.note_revoked_renew("r", rollback_reservation=rollback, requeue=requeue),
            "requeue",
        )
        self.assertEqual(
            ledger.note_revoked_renew("r", rollback_reservation=rollback, requeue=requeue),
            "needs_human",
        )
        self.assertEqual(
            ledger.note_revoked_renew("r", rollback_reservation=rollback, requeue=requeue),
            "needs_human",
        )

    def test_separate_requesters_counted_separately(self) -> None:
        order: list[str] = []
        rollback, requeue = self._recorder(order)
        ledger = RevocationLedger(threshold=2)
        self.assertEqual(
            ledger.note_revoked_renew("a", rollback_reservation=rollback, requeue=requeue),
            "requeue",
        )
        self.assertEqual(
            ledger.note_revoked_renew("b", rollback_reservation=rollback, requeue=requeue),
            "requeue",
        )
        self.assertEqual(ledger.counts, {"a": 1, "b": 1})

    def test_separate_ledgers_do_not_share_counts(self) -> None:
        order: list[str] = []
        rollback, requeue = self._recorder(order)
        first = RevocationLedger(threshold=3)
        second = RevocationLedger(threshold=3)
        first.note_revoked_renew("r", rollback_reservation=rollback, requeue=requeue)
        self.assertEqual(first.counts, {"r": 1})
        self.assertEqual(second.counts, {})

    def test_rollback_raises_requeue_not_called_and_count_unchanged(self) -> None:
        requeue_calls: list[str] = []

        def rollback() -> None:
            raise RuntimeError("rollback boom")

        def requeue() -> None:
            requeue_calls.append("requeue")

        ledger = RevocationLedger(threshold=2)
        with self.assertRaises(RuntimeError):
            ledger.note_revoked_renew("r", rollback_reservation=rollback, requeue=requeue)
        self.assertEqual(requeue_calls, [])
        self.assertEqual(ledger.counts, {})

    def test_requeue_raises_count_unchanged(self) -> None:
        def rollback() -> None:
            return None

        def requeue() -> None:
            raise RuntimeError("requeue boom")

        ledger = RevocationLedger(threshold=2)
        with self.assertRaises(RuntimeError):
            ledger.note_revoked_renew("r", rollback_reservation=rollback, requeue=requeue)
        self.assertEqual(ledger.counts, {})


if __name__ == "__main__":
    unittest.main()

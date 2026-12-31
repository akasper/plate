"""Offline unit tests for plate_core.issue_closed_usage (#1629).

Covers label normalization/matching, author trust, usage-block parsing, COSTS.md
cell/row formatting, and trusted-row selection. No network or subprocess use.
"""

from __future__ import annotations

import dataclasses
import unittest

from plate_core.issue_closed_usage import (
    COST_ROW_MARKER,
    RECORDED_COST_ROW_BOT,
    UsageCostRow,
    extract_usage_block,
    is_trusted_recorded_cost_row_comment,
    is_trusted_usage_report_author,
    issue_has_harvest_type_label,
    md_cell_escape,
    normalize_label_names,
    parse_validated_usage_fields,
    resolve_harvest_issue_type,
    select_trusted_usage_report_comment,
)

VALID_BODY = (
    "=== USAGE REPORT ===\n"
    "tokens: 100\n"
    "cost: $0.05\n"
    "duration: 00:00:01\n"
    "=== END USAGE REPORT ==="
)


def make_row(**overrides: object) -> UsageCostRow:
    base = {
        "closed_at_iso": "2024-01-01T00:00:00Z",
        "issue_number": 7,
        "issue_html_url": "https://github.com/o/r/issues/7",
        "issue_type": "Feature",
        "tokens": "100",
        "cost": "$0.05",
        "duration": "00:00:01",
        "source_comment_url": "https://github.com/o/r/issues/7#issuecomment-1",
    }
    base.update(overrides)
    return UsageCostRow(**base)  # type: ignore[arg-type]


class NormalizeLabelNamesTests(unittest.TestCase):
    def test_none_and_empty(self) -> None:
        self.assertEqual(normalize_label_names(None), [])
        self.assertEqual(normalize_label_names([]), [])

    def test_plain_strings(self) -> None:
        self.assertEqual(normalize_label_names(["Feature", "Question"]), ["Feature", "Question"])

    def test_dicts_with_names(self) -> None:
        self.assertEqual(
            normalize_label_names([{"name": "Feature"}, {"name": "bug"}]),
            ["Feature", "bug"],
        )

    def test_missing_or_empty_dict_names(self) -> None:
        labels = [{"id": 1}, {}, {"name": ""}, {"name": None}]
        self.assertEqual(normalize_label_names(labels), [])

    def test_falsy_entries_skipped(self) -> None:
        self.assertEqual(normalize_label_names(["", None, 0, False, ""]), [])

    def test_numeric_entries_stringified(self) -> None:
        self.assertEqual(normalize_label_names([5, 0, 3.14]), ["5", "3.14"])


class HarvestLabelMatchingTests(unittest.TestCase):
    def test_feature_label(self) -> None:
        self.assertTrue(issue_has_harvest_type_label(["Feature"]))
        self.assertEqual(resolve_harvest_issue_type(["Feature"]), "Feature")

    def test_question_label(self) -> None:
        self.assertTrue(issue_has_harvest_type_label(["Question"]))
        self.assertEqual(resolve_harvest_issue_type(["Question"]), "Question")

    def test_both_labels_feature_wins(self) -> None:
        self.assertTrue(issue_has_harvest_type_label(["Question", "Feature"]))
        self.assertEqual(resolve_harvest_issue_type(["Question", "Feature"]), "Feature")
        self.assertEqual(resolve_harvest_issue_type(["Feature", "Question"]), "Feature")

    def test_unrelated_labels(self) -> None:
        self.assertFalse(issue_has_harvest_type_label(["Bug", "Documentation"]))
        self.assertIsNone(resolve_harvest_issue_type(["Bug", "Documentation"]))

    def test_lowercase_and_substrings_not_matched(self) -> None:
        self.assertFalse(issue_has_harvest_type_label(["feature"]))
        self.assertFalse(issue_has_harvest_type_label(["Features"]))
        self.assertFalse(issue_has_harvest_type_label(["Questioning"]))
        self.assertIsNone(resolve_harvest_issue_type(["feature"]))
        self.assertIsNone(resolve_harvest_issue_type(["Features", "Questions"]))

    def test_dict_labels_resolved(self) -> None:
        labels = [{"name": "Feature"}]
        self.assertTrue(issue_has_harvest_type_label(labels))
        self.assertEqual(resolve_harvest_issue_type(labels), "Feature")

    def test_empty_and_none(self) -> None:
        self.assertFalse(issue_has_harvest_type_label([]))
        self.assertFalse(issue_has_harvest_type_label(None))
        self.assertIsNone(resolve_harvest_issue_type(None))


class TrustedUsageReportAuthorTests(unittest.TestCase):
    def test_each_trusted_association(self) -> None:
        for assoc in ("OWNER", "MEMBER", "COLLABORATOR"):
            with self.subTest(assoc=assoc):
                self.assertTrue(
                    is_trusted_usage_report_author(
                        author_association=assoc, login=None
                    )
                )

    def test_trusted_association_lowercase(self) -> None:
        for assoc in ("owner", "member", "collaborator"):
            with self.subTest(assoc=assoc):
                self.assertTrue(
                    is_trusted_usage_report_author(
                        author_association=assoc, login=None
                    )
                )

    def test_each_trusted_bot_login_with_whitespace(self) -> None:
        for login in ("github-actions[bot]", "copilot-swe-agent", "cursor[bot]"):
            with self.subTest(login=login):
                self.assertTrue(
                    is_trusted_usage_report_author(
                        author_association="NONE", login=f"  {login}\t"
                    )
                )

    def test_untrusted_values(self) -> None:
        self.assertFalse(
            is_trusted_usage_report_author(
                author_association="NONE", login="random-user"
            )
        )
        self.assertFalse(
            is_trusted_usage_report_author(
                author_association="FIRST_TIME_CONTRIBUTOR", login="someone"
            )
        )

    def test_none_values(self) -> None:
        self.assertFalse(
            is_trusted_usage_report_author(author_association=None, login=None)
        )


class ExtractUsageBlockTests(unittest.TestCase):
    def test_terminated_block(self) -> None:
        block = extract_usage_block(VALID_BODY)
        self.assertEqual(block, "tokens: 100\ncost: $0.05\nduration: 00:00:01")

    def test_unterminated_block(self) -> None:
        body = "=== USAGE REPORT ===\ntokens: 100\ncost: $0.05"
        self.assertEqual(extract_usage_block(body), "tokens: 100\ncost: $0.05")

    def test_case_insensitive_markers(self) -> None:
        body = "=== usage report ===\ntokens: 1\n=== end usage report ==="
        self.assertEqual(extract_usage_block(body), "tokens: 1")

    def test_missing_block(self) -> None:
        self.assertIsNone(extract_usage_block("no report here"))

    def test_empty_body(self) -> None:
        self.assertIsNone(extract_usage_block(""))
        self.assertIsNone(extract_usage_block(None))


class ParseValidatedUsageFieldsTests(unittest.TestCase):
    def test_valid_fields(self) -> None:
        block = "tokens: 1234\ncost: $0.12\nduration: 00:00:05"
        self.assertEqual(
            parse_validated_usage_fields(block),
            {"tokens": "1234", "cost": "$0.12", "duration": "00:00:05"},
        )

    def test_each_missing_field(self) -> None:
        self.assertIsNone(parse_validated_usage_fields("cost: $1\nduration: 00:00:01"))
        self.assertIsNone(parse_validated_usage_fields("tokens: 1\nduration: 00:00:01"))
        self.assertIsNone(parse_validated_usage_fields("tokens: 1\ncost: $1"))

    def test_invalid_tokens(self) -> None:
        block = "tokens: abc\ncost: $0.12\nduration: 00:00:05"
        self.assertIsNone(parse_validated_usage_fields(block))

    def test_invalid_cost(self) -> None:
        block = "tokens: 100\ncost: 5\n duration: 00:00:05"
        self.assertIsNone(parse_validated_usage_fields(block))
        block2 = "tokens: 100\ncost: $x\nduration: 00:00:05"
        self.assertIsNone(parse_validated_usage_fields(block2))

    def test_invalid_duration(self) -> None:
        block = "tokens: 100\ncost: $0.12\nduration: 5s"
        self.assertIsNone(parse_validated_usage_fields(block))

    def test_maximum_digit_lengths(self) -> None:
        block = "tokens: 123456789012\ncost: $12345678.99\nduration: 99:59:59"
        self.assertEqual(
            parse_validated_usage_fields(block),
            {"tokens": "123456789012", "cost": "$12345678.99", "duration": "99:59:59"},
        )

    def test_over_maximum_digit_lengths(self) -> None:
        over_tokens = "tokens: 1234567890123\ncost: $0.12\nduration: 00:00:05"
        self.assertIsNone(parse_validated_usage_fields(over_tokens))
        over_cost = "tokens: 100\ncost: $123456789\nduration: 00:00:05"
        self.assertIsNone(parse_validated_usage_fields(over_cost))

    def test_empty_input(self) -> None:
        self.assertIsNone(parse_validated_usage_fields(""))
        self.assertIsNone(parse_validated_usage_fields(None))


class MdCellEscapeTests(unittest.TestCase):
    def test_pipes_escaped(self) -> None:
        self.assertEqual(md_cell_escape("a|b"), "a\\|b")

    def test_carriage_returns_and_newlines(self) -> None:
        self.assertEqual(md_cell_escape("a\rb"), "a b")
        self.assertEqual(md_cell_escape("a\nb"), "a b")
        self.assertEqual(md_cell_escape("a\r\nb"), "a  b")

    def test_surrounding_whitespace_stripped(self) -> None:
        self.assertEqual(md_cell_escape("  a | b\r\nc  "), "a \\| b  c")


class UsageCostRowTests(unittest.TestCase):
    def test_issue_cell(self) -> None:
        self.assertEqual(make_row().issue_cell(), "[#7](https://github.com/o/r/issues/7)")

    def test_markdown_table_row(self) -> None:
        self.assertEqual(
            make_row().markdown_table_row(),
            "| 2024-01-01T00:00:00Z | [#7](https://github.com/o/r/issues/7) | "
            "Feature | 100 | $0.05 | 00:00:01 | "
            "[comment](https://github.com/o/r/issues/7#issuecomment-1) |",
        )

    def test_recorded_comment_body(self) -> None:
        body = make_row().recorded_comment_body()
        self.assertTrue(body.startswith(COST_ROW_MARKER))
        self.assertIn("Validated usage cost row", body)
        self.assertIn(make_row().markdown_table_row(), body)

    def test_frozen_dataclass(self) -> None:
        row = make_row()
        with self.assertRaises(dataclasses.FrozenInstanceError):
            row.tokens = "999"  # type: ignore[misc]


class IsTrustedRecordedCostRowCommentTests(unittest.TestCase):
    def test_valid_row(self) -> None:
        comment = {
            "body": f"{COST_ROW_MARKER}\nsource: https://github.com/o/r/issues/7#issuecomment-1",
            "user": {"login": RECORDED_COST_ROW_BOT},
        }
        self.assertTrue(
            is_trusted_recorded_cost_row_comment(
                comment, source_comment_url="https://github.com/o/r/issues/7#issuecomment-1"
            )
        )

    def test_missing_marker(self) -> None:
        comment = {
            "body": "source: https://github.com/o/r/issues/7#issuecomment-1",
            "user": {"login": RECORDED_COST_ROW_BOT},
        }
        self.assertFalse(
            is_trusted_recorded_cost_row_comment(
                comment, source_comment_url="https://github.com/o/r/issues/7#issuecomment-1"
            )
        )

    def test_different_source_url(self) -> None:
        comment = {
            "body": f"{COST_ROW_MARKER}\nsource: https://github.com/o/r/issues/7#issuecomment-2",
            "user": {"login": RECORDED_COST_ROW_BOT},
        }
        self.assertFalse(
            is_trusted_recorded_cost_row_comment(
                comment, source_comment_url="https://github.com/o/r/issues/7#issuecomment-1"
            )
        )

    def test_other_author(self) -> None:
        comment = {
            "body": f"{COST_ROW_MARKER}\nsource: https://github.com/o/r/issues/7#issuecomment-1",
            "user": {"login": "someone-else"},
        }
        self.assertFalse(
            is_trusted_recorded_cost_row_comment(
                comment, source_comment_url="https://github.com/o/r/issues/7#issuecomment-1"
            )
        )

    def test_missing_body_or_user(self) -> None:
        url = "https://github.com/o/r/issues/7#issuecomment-1"
        self.assertFalse(
            is_trusted_recorded_cost_row_comment(
                {"body": None, "user": {"login": RECORDED_COST_ROW_BOT}},
                source_comment_url=url,
            )
        )
        self.assertFalse(
            is_trusted_recorded_cost_row_comment(
                {"body": f"{COST_ROW_MARKER} {url}"},
                source_comment_url=url,
            )
        )


def review_comment(
    body: str,
    *,
    login: str | None = "reviewer",
    association: str | None = "MEMBER",
) -> dict:
    comment = {"body": body, "author_association": association}
    if login is not None:
        comment["user"] = {"login": login}
    return comment


class SelectTrustedUsageReportCommentTests(unittest.TestCase):
    def test_empty_list(self) -> None:
        self.assertIsNone(select_trusted_usage_report_comment([]))
        self.assertIsNone(select_trusted_usage_report_comment(None))

    def test_most_recent_valid_trusted_wins(self) -> None:
        older = review_comment(VALID_BODY)
        newer = review_comment(VALID_BODY.replace("100", "200"))
        result = select_trusted_usage_report_comment([older, newer])
        self.assertIs(result, newer)

    def test_skips_newer_untrusted(self) -> None:
        trusted = review_comment(VALID_BODY)
        untrusted = review_comment(VALID_BODY, login="random-user", association="NONE")
        result = select_trusted_usage_report_comment([trusted, untrusted])
        self.assertIs(result, trusted)

    def test_skips_newer_invalid(self) -> None:
        trusted = review_comment(VALID_BODY)
        invalid = review_comment(
            "=== USAGE REPORT ===\ntokens: nope\ncost: $0\nduration: 00:00:01",
            association="MEMBER",
        )
        result = select_trusted_usage_report_comment([trusted, invalid])
        self.assertIs(result, trusted)

    def test_skips_unrelated_comments(self) -> None:
        trusted = review_comment(VALID_BODY)
        unrelated = review_comment("just a normal comment")
        result = select_trusted_usage_report_comment([trusted, unrelated])
        self.assertIs(result, trusted)

    def test_none_valid_returns_none(self) -> None:
        comments = [
            review_comment("hello"),
            review_comment(VALID_BODY, login="random", association="NONE"),
            review_comment("=== USAGE REPORT ===\ntokens: bad"),
        ]
        self.assertIsNone(select_trusted_usage_report_comment(comments))

    def test_unterminated_valid_block_selected(self) -> None:
        body = "=== USAGE REPORT ===\ntokens: 5\ncost: $0.01\nduration: 00:00:09"
        comment = review_comment(body)
        self.assertIs(select_trusted_usage_report_comment([comment]), comment)


if __name__ == "__main__":
    unittest.main()

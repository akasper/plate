"""Regression tests for strict PR closing-keyword parsing (#1231)."""

from __future__ import annotations

import json
import os
import subprocess
import unittest

from plate_core.pr_gates_checks import closing_keyword_fix_message
from plate_core.pr_gates_closing import (
    body_has_strict_closing_keyword,
    parse_fence_opener,
    parse_strict_closing_issue_numbers,
    strip_closing_scan_text,
)
from plate_core.pr_gates_contract import (
    validate_closing_keyword_parsing_contract,
    validate_feature_fragment_ignores_removed_files,
    validate_sidebar_link_replay_contract,
    workflow_paths,
)
from tests.test_template_payload_ci_yml import _extract_github_script_for_step

# Runs the unmodified github-script source the way actions/github-script does,
# with a PR that has no Development-sidebar links so only the body can satisfy the gate.
_ISSUE_LINK_GATE_HARNESS = """
const { script, body, helperAvailable } = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const result = { failures: [], info: [] };
const core = {
  info: (msg) => result.info.push(msg),
  warning: () => {},
  setFailed: (msg) => result.failures.push(msg),
};
const context = {
  eventName: 'pull_request',
  repo: { owner: 'akasper', repo: 'plate' },
  payload: { pull_request: { number: 1, body, labels: [{ name: 'Bug' }] } },
};
const github = {
  graphql: async () => ({
    repository: {
      pullRequest: {
        timelineItems: { nodes: [], pageInfo: { hasNextPage: false, endCursor: null } },
      },
    },
  }),
};
const scriptRequire = (name) => {
  if (name === 'child_process' && !helperAvailable) {
    throw new Error('plate_core helper unavailable');
  }
  return require(name);
};
const AsyncFunction = (async () => {}).constructor;
new AsyncFunction('github', 'context', 'core', 'require', script)(github, context, core, scriptRequire)
  .then(() => console.log(JSON.stringify(result)))
  .catch((error) => { console.error(error); process.exit(1); });
"""


def _run_issue_link_gate(
    workflow_text: str, body: str, *, helper_available: bool = True
) -> dict[str, list[str]]:
    script = _extract_github_script_for_step(workflow_text, "Gate — issue links")
    proc = subprocess.run(
        ["node", "-e", _ISSUE_LINK_GATE_HARNESS],
        input=json.dumps({"script": script, "body": body, "helperAvailable": helper_available}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "GITHUB_WORKSPACE": str(workflow_paths()[0].parents[2])},
        timeout=60,
    )
    if proc.returncode != 0:
        raise AssertionError(f"issue-link gate script crashed: {proc.stderr}")
    return json.loads(proc.stdout)


class TestStrictClosingKeywords(unittest.TestCase):
    def test_refs_only_does_not_match(self):
        body = "Refs #1585\n"
        self.assertFalse(body_has_strict_closing_keyword(body))
        self.assertEqual(parse_strict_closing_issue_numbers(body), [])

    def test_closes_matches(self):
        body = "Closes #1585\n"
        self.assertTrue(body_has_strict_closing_keyword(body))
        self.assertEqual(parse_strict_closing_issue_numbers(body), [1585])

    def test_release_closes_with_refs_passes_strict_parser(self):
        body = "Closes #1585\n\nRefs #1483\nReferences #1620\n"
        self.assertTrue(body_has_strict_closing_keyword(body))
        self.assertEqual(parse_strict_closing_issue_numbers(body), [1585])

    def test_fixes_three_race_conditions_does_not_match(self):
        body = "This PR fixes 3 race conditions in the gate runner."
        self.assertFalse(body_has_strict_closing_keyword(body))
        self.assertEqual(parse_strict_closing_issue_numbers(body), [])

    def test_explicit_hash_reference_matches(self):
        body = "Summary\n\nFixes #1231\n"
        self.assertTrue(body_has_strict_closing_keyword(body))
        self.assertEqual(parse_strict_closing_issue_numbers(body), [1231])

    def test_issue_url_matches(self):
        body = "Closes https://github.com/akasper/plate/issues/99"
        self.assertEqual(parse_strict_closing_issue_numbers(body), [99])

    def test_fenced_code_ignored(self):
        body = "Real link: Closes #10\n\n```md\nCloses #999\n```\n"
        self.assertEqual(parse_strict_closing_issue_numbers(body), [10])

    def test_html_comment_ignored(self):
        body = "Closes #11\n<!-- Closes #888 -->\n"
        self.assertEqual(parse_strict_closing_issue_numbers(body), [11])

    def test_strip_closing_scan_text(self):
        raw = "a<!-- hide Closes #1 -->b\n```js\nCloses #2\n```\nCloses #3"
        stripped = strip_closing_scan_text(raw)
        self.assertNotIn("#1", stripped)
        self.assertNotIn("#2", stripped)
        self.assertIn("#3", stripped)

    def test_tilde_fence_info_may_contain_backticks(self):
        body = "Closes #60\n~~~ `note` `x`\n~~~\nCloses #61\n"
        self.assertEqual(parse_strict_closing_issue_numbers(body), [60, 61])

    def test_backtick_fence_rejected_when_info_contains_backtick(self):
        # CommonMark: not a fence — inline/code-span line; tail must not be dropped.
        body = "Closes #70\n``` `literal` ```\nCloses #71\n"
        self.assertEqual(parse_strict_closing_issue_numbers(body), [70, 71])

    def test_parse_fence_opener_rejects_backtick_info_with_inner_ticks(self):
        self.assertIsNone(parse_fence_opener("```literal```"))
        self.assertIsNotNone(parse_fence_opener("```md"))
        opened = parse_fence_opener("~~~ `ticks` ok ~~~")
        self.assertEqual(opened, ("~", 3))

    def test_unclosed_fence_ignores_tail(self):
        body = "Closes #30\n```\nCloses #31\n"
        self.assertEqual(parse_strict_closing_issue_numbers(body), [30])

    def test_four_backtick_fence_may_contain_triple_ticks(self):
        body = "Closes #40\n````\n```\nCloses #41\n```\n````\nCloses #42\n"
        self.assertEqual(parse_strict_closing_issue_numbers(body), [40, 42])

    def test_comment_inside_fence_is_literal(self):
        body = "Closes #50\n```\n<!-- Closes #51 -->\n```\n"
        self.assertEqual(parse_strict_closing_issue_numbers(body), [50])

    def test_url_without_owner_repo_segments_rejected(self):
        body = "Closes https://github.com/example/issues/42"
        self.assertFalse(body_has_strict_closing_keyword(body))
        self.assertEqual(parse_strict_closing_issue_numbers(body), [])

    def test_url_wrong_repo_rejected_with_owner_filter(self):
        body = "Closes https://github.com/other/repo/issues/7"
        self.assertFalse(
            body_has_strict_closing_keyword(body, owner="akasper", repo="plate")
        )
        self.assertEqual(
            parse_strict_closing_issue_numbers(body, owner="akasper", repo="plate"),
            [],
        )


class TestWorkflowContracts1231(unittest.TestCase):
    def test_refs_and_references_are_not_accepted_by_workflow(self):
        repo_path, payload_path = workflow_paths()
        for path in (repo_path, payload_path):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("|refs?|references?", text, msg=f"{path}: loose body regex still accepts Refs")
            self.assertIn(
                "`Refs #N` and `References #N` are informational references and do not satisfy this gate.",
                text,
                msg=f"{path}: missing strict gate failure text",
            )

    def test_committed_workflows_satisfy_1231_contracts(self):
        repo_path, payload_path = workflow_paths()
        for path in (repo_path, payload_path):
            text = path.read_text(encoding="utf-8")
            for validator in (
                validate_closing_keyword_parsing_contract,
                validate_sidebar_link_replay_contract,
                validate_feature_fragment_ignores_removed_files,
            ):
                errors = validator(text)
                self.assertEqual(errors, [], msg=f"{path}: {errors}")


class TestWorkflowIssueLinkGateExecution(unittest.TestCase):
    def _assert_gate(self, body: str, linked: str | None) -> None:
        for path in workflow_paths():
            with self.subTest(workflow=str(path), body=body):
                result = _run_issue_link_gate(path.read_text(encoding="utf-8"), body)
                if linked is None:
                    self.assertEqual(len(result["failures"]), 1, msg=result)
                    self.assertIn("No linked issue detected", result["failures"][0])
                    self.assertNotIn("Issue link requirement satisfied.", result["info"])
                else:
                    self.assertEqual(result["failures"], [])
                    self.assertIn(
                        f"Development sidebar or closing-reference issues found: {linked}",
                        result["info"],
                    )

    def test_refs_only_body_fails_gate(self):
        self._assert_gate("Refs #1585\n", None)
        self._assert_gate("References https://github.com/akasper/plate/issues/1585\n", None)

    def test_refs_only_failure_never_suggests_closing_referenced_issue(self):
        for path in workflow_paths():
            for helper_available in (True, False):
                with self.subTest(workflow=str(path), helper_available=helper_available):
                    result = _run_issue_link_gate(
                        path.read_text(encoding="utf-8"),
                        "Refs #1585\n",
                        helper_available=helper_available,
                    )
                    message = result["failures"][0]
                    self.assertIn(closing_keyword_fix_message(), message)
                    self.assertNotIn("1585", message)
                    self.assertNotIn("should stay open", message)

    def test_closes_body_passes_gate(self):
        self._assert_gate("Closes #1585\n", "1585")

    def test_release_body_links_only_closed_issue(self):
        self._assert_gate("Closes #1585\n\nRefs #1483\nReferences #1620\n", "1585")


if __name__ == "__main__":
    unittest.main()

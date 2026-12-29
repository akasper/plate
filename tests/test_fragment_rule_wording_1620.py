"""#1620: every statement of the release fragment rule matches the enforced gate."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

from plate_core.pr_gates_checks import FRAGMENT_REQUIRED_PR_TYPES
from plate_core.template_payload import payload_root

REPO_ROOT = Path(__file__).resolve().parents[1]
WHO = f"Every {' and '.join(sorted(FRAGMENT_REQUIRED_PR_TYPES))} PR"
RULE = f"{WHO} needs a fragment under `.agentic/releases/unreleased/<slug>.json`"
PROSE_FILES = (
    ".agentic/releases/unreleased/README.md",
    ".github/PULL_REQUEST_TEMPLATE.md",
    ".github/copilot-instructions.md",
    "AGENTS.md",
    "CONTRIBUTING.md",
)
NARROWED = re.compile(
    r"\b(?:chang\w+|affect\w*|touch\w*)\b.*(?:PLATE (?:process|behavior)|templates|agent surfaces)",
    re.IGNORECASE,
)


def _narrowed_sentences(text: str) -> list[str]:
    """Sentences that limit the fragment rule by what changed; Epic PRs keep their own condition."""
    blocks = re.split(r"\n\s*\n|\n(?=\s*[-|#])", text)
    sentences = (
        " ".join(sentence.split())
        for block in blocks
        for sentence in re.split(r"(?<=\.)\s+", block)
    )
    return [
        s
        for s in sentences
        if NARROWED.search(s)
        and re.search(r"fragment|\.agentic/releases", s)
        and not s.startswith("Epic PRs ")
    ]


class FragmentRuleWordingTests(unittest.TestCase):
    def test_prose_states_the_gate_rule_without_narrowing_it(self):
        for root in (REPO_ROOT, payload_root()):
            for rel in PROSE_FILES:
                with self.subTest(path=str(root / rel)):
                    text = (root / rel).read_text(encoding="utf-8")
                    self.assertIn(RULE, " ".join(text.split()))
                    self.assertEqual(_narrowed_sentences(text), [])

    def test_process_yml_fragment_contract_matches_the_gate(self):
        for root in (REPO_ROOT, payload_root()):
            with self.subTest(root=str(root)):
                text = (root / ".agentic/process.yml").read_text(encoding="utf-8")
                contracts = list(_find_key(yaml.safe_load(text), "fragment_contract"))
                self.assertEqual(len(contracts), 1)
                self.assertEqual(contracts[0]["required_for"], WHO)
                self.assertEqual(contracts[0]["source_dir"], ".agentic/releases/unreleased/")


def _find_key(node: object, key: str):
    if isinstance(node, dict):
        for name, value in node.items():
            if name == key:
                yield value
            yield from _find_key(value, key)
    elif isinstance(node, list):
        for value in node:
            yield from _find_key(value, key)


if __name__ == "__main__":
    unittest.main()

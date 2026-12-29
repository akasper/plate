"""Project Manager / Orchestrator core (#660).

Long-running coordination loop: poll what_next + feed signals, assign work to
specialized personas within budget, surface checkpoints, and emit quiet cycle
reports. GitHub remains source of truth; this module holds ephemeral runtime
queue state and durable markers under .agentic/pm/.

Slices:
- v1 (#660 first): team catalog, assign_work, run_cycle, MCP/CLI
- v2 (orchestrator loop deepen): durable assignment queue, checkpoint module
  open-count, ledger provenance on cycles, complete_assignment, multi-cycle
  run_loop, ask_user_question payloads on assignment presentation, high-impact
  assignments open #648 checkpoints before execute
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .state_store import (
    CorruptStateError,
    IllegalTransition,
    Machine,
    _mark_corrupt,
    assert_terminal_states_have_no_outgoing,
    atomic_write_json,
    clear_save_refusal,
    file_lock,
    load_strict,
    locked_json,
)

PM_DIR = Path(".agentic/pm")
QUEUE_FILE = "queue.json"
LAST_CYCLE_FILE = "last_cycle.json"
DISPATCH_LOCK_DIR = "dispatch_locks"
MARKER_BEGIN = "<!-- PLATE-PM-CYCLE:BEGIN -->"
MARKER_END = "<!-- PLATE-PM-CYCLE:END -->"

# Pre-defined sub-agent personas (initial team for #660)
TEAM: list[dict[str, Any]] = [
    {
        "id": "dev-cautious",
        "role": "developer",
        "name": "Cautious Implementer",
        "style": "TDD-first, high coverage, risk-averse",
        "skills": ["implement", "test", "bugfix"],
        "risk_bias": "low",
    },
    {
        "id": "dev-pragmatic",
        "role": "developer",
        "name": "Pragmatic Hacker",
        "style": "Fast MVP, working code first",
        "skills": ["implement", "prototype", "bugfix"],
        "risk_bias": "medium",
    },
    {
        "id": "dev-refactorer",
        "role": "developer",
        "name": "Refactorer",
        "style": "Clean architecture, rearch, debt paydown",
        "skills": ["refactor", "architecture", "implement"],
        "risk_bias": "medium",
    },
    {
        "id": "design-minimal",
        "role": "designer",
        "name": "Minimalist",
        "style": "Clean accessible UI",
        "skills": ["design", "wireframe", "a11y"],
        "risk_bias": "low",
    },
    {
        "id": "design-storyteller",
        "role": "designer",
        "name": "Creative Storyteller",
        "style": "Rich visuals, marketing, GIFs",
        "skills": ["design", "media", "marketing"],
        "risk_bias": "medium",
    },
    {
        "id": "research-analyst",
        "role": "researcher",
        "name": "Research Analyst",
        "style": "Evidence synthesis, market scans",
        "skills": ["research", "docs", "audit"],
        "risk_bias": "low",
    },
    {
        "id": "release-engineer",
        "role": "release",
        "name": "Release Engineer",
        "style": "Ceremony, packaging, tags",
        "skills": ["release", "packaging", "docs"],
        "risk_bias": "low",
    },
    {
        "id": "pm-orchestrator",
        "role": "pm",
        "name": "PM Orchestrator",
        "style": "Coordination, budgeting, handoffs",
        "skills": ["orchestrate", "budget", "checkpoint"],
        "risk_bias": "medium",
    },
]


@dataclass
class Assignment:
    assignment_id: str
    work_id: str
    work_title: str
    work_type: str
    agent_id: str
    agent_name: str
    rationale: str
    estimated_tokens: int
    requires_checkpoint: bool = False
    status: str = "proposed"  # proposed | delegated | blocked | done | cancelled
    packet: dict[str, Any] = field(default_factory=dict)
    checkpoint_id: str | None = None
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PMStatus:
    enabled: bool = True
    risk_tolerance: str = "off"
    budget_remaining_tokens: int | None = None
    burn_rate: float = 0.0
    autopilot_score: int = 0
    team_size: int = 0
    open_assignments: int = 0
    open_checkpoints: int = 0
    last_cycle: str | None = None
    queue_size: int = 0
    proposed: int = 0
    delegated: int = 0
    blocked: int = 0
    done: int = 0
    # #660 harden: cost dashboard / durable budget gates
    budget_pressure: str = "ok"  # ok | elevated | critical | exhausted
    would_pause_next_cycle: bool = False
    spent_today_durable: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# Durable queue rows that still need PM attention (what_next / status routing).
ACTIVE_QUEUE_STATUSES = frozenset({"proposed", "delegated", "blocked"})

# PM assignment queue state machine (#1371)
PM_ASSIGNMENT_STATUS_DOC = "proposed | delegated | blocked | done | cancelled"

PM_ASSIGNMENT_MACHINE = Machine(
    name="pm_assignment",
    states=("proposed", "delegated", "blocked", "done", "cancelled"),
    initial="proposed",
    terminal=("done", "cancelled"),
    table=(
        ("proposed", "dispatch_ok", "delegated"),
        ("blocked", "dispatch_ok", "delegated"),
        ("proposed", "block", "blocked"),
        ("delegated", "block", "blocked"),
        ("blocked", "unblock", "proposed"),
        ("delegated", "complete", "done"),
        ("blocked", "complete", "done"),
        ("proposed", "complete", "done"),
        *[(s, "cancel", "cancelled") for s in ("proposed", "delegated", "blocked")],
    ),
)
assert_terminal_states_have_no_outgoing(PM_ASSIGNMENT_MACHINE)

PM_APPROVE_RUN_ALIASES = frozenset(
    {"run", "approve", "approved", "approve_run", "approve-and-run"}
)

PM_COMPLETE_STATUS_TO_EVENT: dict[str, str] = {
    "done": "complete",
    "cancelled": "cancel",
    "cancel": "cancel",
    "blocked": "block",
    "proposed": "unblock",
}


def normalize_pm_assignment_status(raw: str) -> str:
    status = (raw or PM_ASSIGNMENT_MACHINE.initial).lower().strip()
    if status not in PM_ASSIGNMENT_MACHINE.states:
        raise IllegalTransition(f"pm_assignment: unknown state {status!r}")
    return status


def pm_assignment_event(
    asg: dict[str, Any],
    event: str,
    *,
    block_reason: str | None = None,
) -> None:
    """Apply one PM queue transition; raises ``IllegalTransition`` when illegal."""
    current = normalize_pm_assignment_status(str(asg.get("status") or PM_ASSIGNMENT_MACHINE.initial))
    new_status = PM_ASSIGNMENT_MACHINE.next(current, event)
    asg["status"] = new_status
    asg["updated_at"] = _now()
    if block_reason is not None and new_status == "blocked":
        asg.setdefault("packet", {})["block_reason"] = block_reason


def pm_assignment_transition_error(
    asg: dict[str, Any],
    event: str,
    exc: IllegalTransition,
) -> dict[str, Any]:
    cur = str(asg.get("status") or "")
    try:
        from_state = normalize_pm_assignment_status(cur)
    except IllegalTransition:
        from_state = cur
    return {
        "ok": False,
        "error": str(exc),
        "illegal_transition": True,
        "from_state": from_state,
        "event": event,
    }


def quarantine_unknown_pm_assignment_status(asg: dict[str, Any]) -> bool:
    """On load: move unknown status rows to blocked with structured quarantine."""
    if not isinstance(asg, dict):
        return False
    raw = str(asg.get("status") or "")
    try:
        normalize_pm_assignment_status(raw)
        return False
    except IllegalTransition:
        asg["status"] = "blocked"
        pkt = asg.setdefault("packet", {})
        if isinstance(pkt, dict):
            pkt["block_reason"] = "unknown_status"
            pkt["status_quarantine"] = raw or None
        asg["updated_at"] = _now()
        return True


def resolve_pm_assignment_id(
    assignments: list[dict[str, Any]],
    assignment_id: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Exact id match first; unique prefix only — reject ambiguous prefixes (#1371)."""
    aid = str(assignment_id or "")
    if not aid:
        return None, {"ok": False, "error": "assignment_id required"}

    exact = [a for a in assignments if a.get("assignment_id") == aid]
    if len(exact) == 1:
        return exact[0], None
    if len(exact) > 1:
        return None, {
            "ok": False,
            "error": f"ambiguous assignment_id: {aid!r}",
            "matches": [a.get("assignment_id") for a in exact],
        }

    prefix_matches = [
        a
        for a in assignments
        if str(a.get("assignment_id") or "").startswith(aid)
    ]
    if len(prefix_matches) == 1:
        return prefix_matches[0], None
    if len(prefix_matches) > 1:
        return None, {
            "ok": False,
            "error": f"ambiguous assignment_id prefix: {aid!r}",
            "matches": [a.get("assignment_id") for a in prefix_matches],
        }
    return None, {"ok": False, "error": f"assignment not found: {aid}"}


def _ensure_pm_dir(base: Path | None = None) -> Path:
    d = base or PM_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d


def count_active_queue(assignments: list[dict[str, Any]] | None) -> int:
    """Count proposed/delegated/blocked only — ignore done/cancelled residue (#660)."""
    n = 0
    for a in assignments or []:
        if str((a or {}).get("status") or "") in ACTIVE_QUEUE_STATUSES:
            n += 1
    return n


def list_team() -> list[dict[str, Any]]:
    return list(TEAM)


def get_persona(agent_id: str) -> dict[str, Any] | None:
    for p in TEAM:
        if p["id"] == agent_id:
            return dict(p)
    return None


def _catalog_agent_id_for_assignment(assignment: dict[str, Any]) -> str:
    """Resolve PM persona rows to baseline catalog agent ids for delegation (#1476)."""
    from .baseline_catalog import BaselineCatalogError, load_baseline_catalog

    persona_id = str(assignment.get("agent_id") or "")
    pkt = assignment.get("packet") or {}
    persona = pkt.get("persona") if isinstance(pkt.get("persona"), dict) else {}
    role = str(persona.get("role") or "")
    catalog = load_baseline_catalog()
    for candidate in (
        persona_id,
        {
            "developer": "software-engineer",
            "designer": "designer",
            "researcher": "research-agent",
            "release": "project-manager",
            "pm": "project-manager",
        }.get(role, ""),
        "project-manager",
        "plate",
    ):
        if not candidate:
            continue
        try:
            catalog.agent_by_id(candidate)
            return candidate
        except BaselineCatalogError:
            continue
    return "plate"


def _delegation_task_description(assignment: dict[str, Any]) -> str:
    pkt = assignment.get("packet") or {}
    text = str(pkt.get("prompt_segment") or pkt.get("task_summary") or "")
    if text.strip():
        return text
    title = str(assignment.get("work_title") or assignment.get("work_type") or "work item")
    return f"Execute assignment: {title}"


def classify_work_type(item: dict[str, Any]) -> str:
    """Map feed/what_next item to work type for assignment."""
    t = str(item.get("item_type") or item.get("type") or item.get("kind") or "").lower()
    title = str(item.get("title") or item.get("next_action") or "").lower()
    labels = item.get("labels") or []
    lab_lower = {
        str(x.get("name") if isinstance(x, dict) else x).lower() for x in labels
    }
    if t in ("task", "checkpoint") or "checkpoint" in title:
        return "checkpoint"
    if t == "question" or "question" in title or "question" in lab_lower:
        return "qanda"
    if "design" in title or t == "design" or "design" in lab_lower:
        return "design"
    if "research" in title or t == "research" or "research" in lab_lower:
        return "research"
    if "release" in title or "cut" in title or "finalize" in title or "release" in lab_lower:
        return "release"
    if "bug" in title or "fix" in title or t == "bug" or "bug" in lab_lower:
        return "bugfix"
    if "refactor" in title or "rearch" in title:
        return "refactor"
    if t in ("feature", "implement") or "feature" in lab_lower:
        return "implement"
    return "implement"


def pm_assignment_was_quarantined_on_load(asg: dict[str, Any]) -> bool:
    """True when load-time quarantine marked this row (#1371)."""
    pkt = asg.get("packet") or {}
    if not isinstance(pkt, dict):
        return False
    return pkt.get("status_quarantine") is not None or pkt.get("block_reason") == "unknown_status"


def normalize_pm_assignment_row_on_load(asg: dict[str, Any]) -> bool:
    """Lowercase known statuses read from disk; returns True when mutated."""
    if not isinstance(asg, dict):
        return False
    raw = str(asg.get("status") or "")
    try:
        norm = normalize_pm_assignment_status(raw)
    except IllegalTransition:
        return False
    if norm == raw:
        return False
    asg["status"] = norm
    asg["updated_at"] = _now()
    return True


def migrate_legacy_risk_off_blocked_assignment(asg: dict[str, Any]) -> bool:
    """Rewrite pre-#890 ``blocked: risk_tolerance=off`` rows to proposed (in-place).

    Old PM versions marked implement work ``blocked`` under risk=off, which stranded
    durable queue rows forever. Current policy proposes with ``auto_delegate=false``.
    Returns True when the assignment was migrated.
    """
    if not isinstance(asg, dict):
        return False
    if pm_assignment_was_quarantined_on_load(asg):
        return False
    if str(asg.get("status") or "") != "blocked":
        return False
    rat = str(asg.get("rationale") or "")
    if "blocked: risk_tolerance=off" not in rat:
        return False
    # Keep real budget blocks
    if "blocked: est" in rat or "budget remaining" in rat.lower():
        return False
    pm_assignment_event(asg, "unblock")
    pkt = asg.setdefault("packet", {})
    if isinstance(pkt, dict):
        pkt["auto_delegate"] = False
        pkt["migrated_from"] = "legacy_risk_off_blocked"
        pkt.pop("block_reason", None)
    asg["rationale"] = rat.replace(
        "blocked: risk_tolerance=off",
        "auto-delegate disabled: risk_tolerance=off (migrated from legacy blocked)",
    )
    asg["updated_at"] = _now()
    return True


def _ready_issue_candidates_from_what_next(wn: dict[str, Any]) -> list[dict[str, Any]]:
    """Expand what_next ready_issue / issue_number into assignable PM work rows (#660)."""
    out: list[dict[str, Any]] = []
    seen: set[int] = set()

    def _add(num: Any, title: str, labels: list[Any] | None = None, *, source: str) -> None:
        try:
            n = int(num)
        except (TypeError, ValueError):
            return
        if n in seen or n <= 0:
            return
        seen.add(n)
        labs = list(labels or [])
        row = {
            "id": f"issue-{n}",
            "number": n,
            "issue_number": n,
            "title": (title or f"Issue #{n}").strip() or f"Issue #{n}",
            "type": "feature",
            "item_type": "feature",
            "labels": labs,
            "impact": "medium",
            "reason": f"ready candidate #{n}",
            "source": source,
            "prompt_segment": (
                f"Implement GitHub issue #{n}: {title}. "
                "TDD, fragment under .agentic/releases/unreleased/, PR to release "
                f"with Closes #{n} in body only. Quiet ops."
            ),
        }
        # refine type from labels for bugfix / docs etc.
        wt = classify_work_type(row)
        if wt == "bugfix":
            row["type"] = "bug"
            row["item_type"] = "bug"
            row["prompt_segment"] = (
                f"Fix GitHub Bug #{n}: {title}. Reproduce, regression test, PR to "
                f"release with Closes #{n} in body only. Quiet ops."
            )
        elif "documentation" in {
            str(x.get("name") if isinstance(x, dict) else x).lower() for x in labs
        }:
            row["type"] = "documentation"
            row["item_type"] = "documentation"
            row["prompt_segment"] = (
                f"Documentation issue #{n}: {title}. Commit docs artifact, PR to "
                f"release with Closes #{n} in body only. Quiet ops."
            )
        out.append(row)

    if wn.get("issue_number") is not None:
        _add(
            wn.get("issue_number"),
            str(wn.get("issue_title") or wn.get("next_action") or ""),
            None,
            source="what_next.issue_number",
        )
    for ri in wn.get("ready_issues") or []:
        if not isinstance(ri, dict):
            continue
        _add(
            ri.get("number") or ri.get("issue_number"),
            str(ri.get("title") or ""),
            list(ri.get("labels") or []) or None,
            source="what_next.ready_issues",
        )
    return out


def estimate_assignment_tokens(work_type: str) -> int:
    bases = {
        "qanda": 1500,
        "design": 4000,
        "research": 5000,
        "implement": 6000,
        "bugfix": 3500,
        "refactor": 5500,
        "release": 7000,
        "checkpoint": 800,
    }
    return bases.get(work_type, 3000)


def pick_agent(work_type: str, risk_tolerance: str = "medium") -> dict[str, Any]:
    """Choose persona by skill match + risk bias."""
    skill_map = {
        "qanda": "docs",
        "design": "design",
        "research": "research",
        "implement": "implement",
        "bugfix": "bugfix",
        "refactor": "refactor",
        "release": "release",
        "checkpoint": "checkpoint",
    }
    want = skill_map.get(work_type, "implement")
    risk_rank = {"off": 0, "low": 1, "medium": 2, "high": 3}
    tol = risk_rank.get((risk_tolerance or "medium").lower(), 2)

    candidates = []
    for p in TEAM:
        if p["role"] == "pm":
            continue
        skills = p.get("skills") or []
        if want not in skills and work_type not in ("qanda",):
            # soft match: researchers handle qanda
            if work_type == "qanda" and "docs" in skills:
                pass
            elif work_type == "qanda" and p["role"] == "researcher":
                pass
            else:
                if want not in skills:
                    continue
        bias = risk_rank.get(str(p.get("risk_bias") or "medium"), 2)
        # prefer agents whose bias <= tolerance
        score = 10 if want in skills else 5
        if bias <= tol:
            score += 3
        if work_type == "refactor" and p["id"] == "dev-refactorer":
            score += 5
        if work_type == "implement" and p["id"] == "dev-cautious" and tol <= 1:
            score += 4
        if work_type == "implement" and p["id"] == "dev-pragmatic" and tol >= 2:
            score += 4
        candidates.append((score, p))
    if not candidates:
        # fallback cautious dev
        return dict(TEAM[0])
    candidates.sort(key=lambda x: (-x[0], x[1]["id"]))
    return dict(candidates[0][1])


def build_assignment_tui(assignment: dict[str, Any]) -> dict[str, Any]:
    """ask_user_question-shaped payload for host TUI on one assignment."""
    aid = assignment.get("assignment_id") or "asg"
    title = assignment.get("work_title") or "work"
    agent = assignment.get("agent_name") or assignment.get("agent_id") or "agent"
    status = assignment.get("status") or "proposed"
    return {
        "question": f"PM assignment [{status}]: {title} → {agent}?",
        "options": [
            {
                "id": "approve_run",
                "label": "Approve & run (Recommended)",
                "description": (
                    f"Explicit human approve → delegate to {agent} "
                    f"(plate_pm_complete status=run; works under risk=off)"
                ),
            },
            {
                "id": "reassign",
                "label": "Reassign",
                "description": "Pick a different persona",
            },
            {
                "id": "defer",
                "label": "Defer",
                "description": "Leave proposed; revisit next cycle",
            },
            {
                "id": "cancel",
                "label": "Cancel",
                "description": "Mark assignment cancelled (plate_pm_complete status=cancelled)",
            },
        ],
        "multi_select": False,
        "assignment_id": aid,
        "host_hint": (
            "Present via ask_user_question. Approve & run → "
            f"plate_pm_complete {aid} status=run (or gh plate pm --complete {aid} "
            "--complete-status run). Done after agent finishes → status=done."
        ),
    }


def _issue_number_from_assignment(asg: dict[str, Any]) -> int | None:
    """Best-effort GitHub issue number for loop start from assignment/work fields."""
    for key in ("work_number", "issue_number", "number", "feature_number", "bug_number"):
        raw = asg.get(key)
        if raw is None and isinstance(asg.get("packet"), dict):
            raw = asg["packet"].get(key)
        if raw is None and isinstance(asg.get("item"), dict):
            raw = asg["item"].get(key) or asg["item"].get("number")
        if raw is None:
            continue
        try:
            return int(raw)
        except (TypeError, ValueError):
            pass
    wid = str(asg.get("work_id") or "")
    if wid.isdigit():
        return int(wid)
    # e.g. "issue-123" or "#42"
    m = re.search(r"(?:#|issue[-_]?|feature[-_]?|bug[-_]?)(\d+)", wid, re.I)
    if m:
        return int(m.group(1))
    return None


def dispatch_loop_from_assignment(
    asg: dict[str, Any],
    *,
    budget_remaining: int | None = None,
    feature_loop_base_dir: Path | None = None,
    bug_loop_base_dir: Path | None = None,
    artifact_base_dir: Path | None = None,
    budget_base_dir: Path | None = None,
    record_ledger: bool = True,
) -> dict[str, Any]:
    """Open durable #638/#639 loop or #632 artifact from a delegated PM assignment (#660 bridge).

    - work_type ``implement`` / feature-like → ``start_feature_loop`` (live budget hydrate)
    - work_type ``bugfix`` → ``start_bug_loop``
    - work_type ``design`` / ``research`` → ``propose_artifact`` (#632 pending approval)
    Other types are skipped (release/qanda stay as packets/fleet only).
    Never merges; loops emit agent packets only; artifacts stay pending until human decide.
    """
    work_type = str(asg.get("work_type") or "").lower()
    title = str(asg.get("work_title") or asg.get("title") or "PM work")
    risk = str(asg.get("risk") or asg.get("impact") or "medium").lower()
    if risk in ("critical",):
        risk = "high"
    risk_tol = str(
        asg.get("risk_tolerance")
        or (asg.get("packet") or {}).get("risk_tolerance")
        or "medium"
    )
    labels = list(asg.get("labels") or (asg.get("packet") or {}).get("labels") or [])
    issue_n = _issue_number_from_assignment(asg)
    dispatch_id = str(asg.get("dispatch_id") or "") or None

    if work_type in ("implement", "feature", "refactor"):
        from .feature_loop import start_feature_loop

        size = "medium"
        if work_type == "refactor":
            size = "large"
        out = start_feature_loop(
            feature_number=issue_n,
            feature_title=title,
            risk=risk if risk in ("low", "medium", "high") else "medium",
            size=size,
            labels=labels or None,
            risk_tolerance=risk_tol,
            needs_media_approval=False,
            budget_remaining=budget_remaining,
            use_live_budget=budget_remaining is None,
            budget_base_dir=budget_base_dir,
            base_dir=feature_loop_base_dir,
            record_ledger=record_ledger,
            dispatch_id=dispatch_id,
        )
        run = out.get("run") or {}
        return {
            "ok": bool(out.get("ok")),
            "loop_kind": "feature",
            "run_id": run.get("id"),
            "stage": run.get("stage"),
            "blocked": bool(out.get("blocked")),
            "error": out.get("error"),
            "budget_remaining": out.get("budget_remaining"),
            "result": out,
        }

    if work_type in ("bugfix", "bug"):
        from .bug_loop import start_bug_loop

        out = start_bug_loop(
            bug_number=issue_n,
            bug_title=title,
            risk=risk if risk in ("low", "medium", "high") else "medium",
            labels=labels or None,
            risk_tolerance=risk_tol,
            budget_remaining=budget_remaining,
            use_live_budget=budget_remaining is None,
            budget_base_dir=budget_base_dir,
            base_dir=bug_loop_base_dir,
            record_ledger=record_ledger,
            dispatch_id=dispatch_id,
        )
        run = out.get("run") or {}
        return {
            "ok": bool(out.get("ok", True)),
            "loop_kind": "bug",
            "run_id": run.get("id"),
            "stage": run.get("stage"),
            "blocked": bool(out.get("blocked")),
            "error": out.get("error"),
            "budget_remaining": out.get("budget_remaining"),
            "result": out,
        }

    if work_type in ("design", "research"):
        from .design_research_approval import propose_artifact

        packet = asg.get("packet") if isinstance(asg.get("packet"), dict) else {}
        summary = str(
            asg.get("summary")
            or packet.get("summary")
            or packet.get("prompt_segment")
            or f"PM-proposed {work_type} for approval: {title}"
        )[:2000]
        content_path = str(
            asg.get("content_path") or packet.get("content_path") or ""
        )
        content_excerpt = str(
            asg.get("content_excerpt") or packet.get("content_excerpt") or ""
        )[:2000]
        out = propose_artifact(
            work_type,
            title,
            summary,
            content_path=content_path,
            content_excerpt=content_excerpt,
            related_issue=issue_n,
            actor="pm",
            base_dir=artifact_base_dir,
            budget_remaining=budget_remaining,
            use_live_budget=budget_remaining is None,
            dispatch_id=dispatch_id,
        )
        if out.get("blocked") or out.get("reason") == "budget":
            return {
                "ok": False,
                "loop_kind": "artifact",
                "run_id": out.get("id"),
                "stage": "blocked",
                "blocked": True,
                "error": out.get("error") or out.get("reason") or "budget",
                "budget_remaining": out.get("budget_remaining"),
                "result": out,
            }
        if record_ledger:
            _ledger_pm(
                "pm_dispatch_artifact",
                "proposed",
                f"PM proposed {work_type} artifact for #{issue_n or 'n/a'}: {title[:80]}",
                cost=out.get("cost_estimate_tokens"),
                risk=risk_tol,
                impact=risk,
                metadata={
                    "proposal_id": out.get("id"),
                    "work_type": work_type,
                    "assignment_id": asg.get("assignment_id"),
                },
            )
        return {
            "ok": bool(out.get("ok", True)),
            "loop_kind": "artifact",
            "run_id": out.get("id"),
            "stage": out.get("status") or "pending",
            "blocked": False,
            "error": out.get("error"),
            "budget_remaining": out.get("budget_remaining"),
            "ask_user_question": out.get("ask_user_question"),
            "result": out,
        }

    return {
        "ok": False,
        "skipped": True,
        "reason": f"work_type={work_type} has no bug/feature/artifact mapping",
        "loop_kind": None,
    }


def assign_work(
    item: dict[str, Any],
    *,
    risk_tolerance: str = "medium",
    budget_remaining: int | None = None,
    open_checkpoint: bool = False,
    checkpoint_base_dir: Path | None = None,
) -> dict[str, Any]:
    """Create a budget-aware assignment packet for one work item."""
    work_type = classify_work_type(item)
    est = estimate_assignment_tokens(work_type)
    impact = str(item.get("impact") or "medium").lower()
    requires_cp = work_type in ("release", "checkpoint") or impact in ("high", "critical")
    agent = pick_agent(work_type, risk_tolerance)
    ts = _now()

    blocked = False
    # risk=off disables AutonomyEngine auto-delegate only — still propose packets
    # for human/agent explicit apply (AGENTS.md + #654 posture). Budget can block.
    auto_delegate = (risk_tolerance or "off").lower() not in ("off", "")
    reason_parts = [f"matched skill for {work_type} → {agent['id']}"]
    if budget_remaining is not None and est > budget_remaining:
        blocked = True
        reason_parts.append(f"blocked: est {est} > budget remaining {budget_remaining}")
    if not auto_delegate and work_type not in ("qanda", "checkpoint"):
        reason_parts.append(
            "auto-delegate disabled: risk_tolerance=off (propose only; human/explicit apply)"
        )

    work_number = item.get("number") or item.get("issue_number") or item.get("feature_number") or item.get("bug_number")
    try:
        work_number_int = int(work_number) if work_number is not None else None
    except (TypeError, ValueError):
        work_number_int = None
    assignment = Assignment(
        assignment_id=f"asg-{uuid.uuid4().hex[:10]}",
        work_id=str(item.get("id") or item.get("number") or item.get("title") or "work"),
        work_title=str(item.get("title") or item.get("next_action") or "untitled"),
        work_type=work_type,
        agent_id=agent["id"],
        agent_name=agent["name"],
        rationale="; ".join(reason_parts),
        estimated_tokens=est,
        requires_checkpoint=requires_cp,
        status="blocked" if blocked else "proposed",
        packet={
            "agent_id": agent["id"],
            "persona": agent,
            "task_summary": str(item.get("title") or item.get("next_action") or ""),
            "prompt_segment": item.get("prompt_segment")
            or f"Execute {work_type} for: {item.get('title')}. Follow TDD, quiet ops, Closes in PR body.",
            "impact": impact,
            "risk_tolerance": risk_tolerance,
            "auto_delegate": bool(auto_delegate) and not blocked,
            "number": work_number_int,
            "issue_number": work_number_int,
            "labels": list(item.get("labels") or []) or None,
            "source_item": {
                k: item[k]
                for k in item
                if k in ("id", "number", "url", "item_type", "type", "reason")
            },
        },
        created_at=ts,
        updated_at=ts,
    )
    if requires_cp and not blocked:
        assignment.status = "proposed"
        assignment.rationale += "; high-impact: surface checkpoint before execute"
        if open_checkpoint:
            try:
                from .checkpoint import create_checkpoint

                cp = create_checkpoint(
                    title=f"PM approve: {assignment.work_title[:80]}",
                    reason=f"High-impact {work_type} assignment to {agent['id']}",
                    impact=impact if impact in ("high", "critical") else "medium",
                    action_kind=f"pm_assign_{work_type}",
                    scope={
                        "assignment_id": assignment.assignment_id,
                        "agent_id": agent["id"],
                        "work_type": work_type,
                    },
                    risk_tolerance=risk_tolerance,
                    autonomy_enabled=risk_tolerance not in ("off",),
                    created_by="pm",
                    base_dir=checkpoint_base_dir,
                )
                assignment.checkpoint_id = cp.get("id")
                assignment.packet["checkpoint_id"] = cp.get("id")
                assignment.rationale += f"; checkpoint={cp.get('id')}"
            except Exception as exc:  # pragma: no cover - best effort
                assignment.rationale += f"; checkpoint_open_failed={exc}"

    out = assignment.to_dict()
    if work_number_int is not None:
        out["work_number"] = work_number_int
        out["number"] = work_number_int
    out["risk_tolerance"] = risk_tolerance
    out["ask_user_question"] = build_assignment_tui(out)
    return out


def _count_open_checkpoints(checkpoint_base_dir: Path | None = None) -> int:
    """Count pending #648 checkpoints that pause unsupervised cycles.

    Uses ``list_open_checkpoints`` (filters ``pause_autonomy``) so advisory
    shadow-gate records under risk=off do not freeze PM forever (#645/#648/#660).
    """
    try:
        from .checkpoint import list_open_checkpoints

        rows = list_open_checkpoints(base_dir=checkpoint_base_dir, limit=100)
        return len(rows)
    except Exception:
        return 0


def _ledger_pm(
    action_kind: str,
    decision: str,
    reason: str,
    *,
    cost: int | None = None,
    risk: str = "",
    impact: str = "",
    checkpoint_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    try:
        from .ledger import record_decision

        record_decision(
            action_kind=action_kind,
            decision=decision,
            reason=reason,
            sources=["pm", "#660"],
            cost_estimate_tokens=cost,
            risk_tolerance=risk,
            impact=impact,
            checkpoint_id=checkpoint_id,
            actor="pm",
            metadata=metadata or {},
        )
    except Exception:
        pass


_MISSING = object()

# Everything an external dispatch may add to a row. ``_record_dispatch`` copies only
# these, so a concurrent edit to any other field survives.
_DISPATCH_ROW_KEYS = (
    "fleet_handoff_id",
    "loop_run_id",
    "loop_kind",
    "risk_tolerance",
)
_DISPATCH_RESULT_PACKET_KEYS = (
    "fleet_handoff_id",
    "fleet_checkpoint_id",
    "loop_run_id",
    "loop_kind",
    "loop_stage",
    "loop_skip",
    "artifact_proposal_id",
    "artifact_ask_user_question",
)
_DISPATCH_ERROR_PACKET_KEYS = (
    "delegation_error",
    "fleet_block",
    "fleet_error",
    "loop_block",
    "loop_error",
)


def _json_copy(value: Any) -> Any:
    """Copy as it would read back from disk (tuples become lists, keys strings)."""
    return json.loads(json.dumps(value))


def _row_id(row: Any) -> str:
    return str(row.get("assignment_id") or "") if isinstance(row, dict) else ""


def _merge_changed_fields(
    disk: dict[str, Any], base: dict[str, Any], mine: dict[str, Any]
) -> None:
    """Apply only ``base`` → ``mine`` edits to ``disk``; disk wins a field conflict."""
    for key in {*base, *mine}:
        was, now, cur = (d.get(key, _MISSING) for d in (base, mine, disk))
        if now == was:
            continue
        if all(isinstance(v, dict) for v in (was, now, cur)):
            _merge_changed_fields(cur, was, now)
        elif cur == was:
            if now is _MISSING:
                disk.pop(key, None)
            else:
                disk[key] = now


def pm_dispatch_pending(asg: dict[str, Any]) -> bool:
    """True when dispatch intent is durable but its outcome was never recorded (#1605)."""
    if asg.get("status") != "delegated" or not asg.get("dispatch_id"):
        return False
    state = asg.get("dispatch_state")
    if state:
        return state == "pending"
    pkt = asg.get("packet") if isinstance(asg.get("packet"), dict) else {}
    return not any(
        asg.get(k) or pkt.get(k) for k in ("fleet_handoff_id", "loop_run_id")
    )


def find_dispatched_loop(
    asg: dict[str, Any],
    *,
    include_inactive: bool = True,
    feature_loop_base_dir: Path | None = None,
    bug_loop_base_dir: Path | None = None,
    artifact_base_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Loop or artifact already started for ``asg["dispatch_id"]``.

    Same shape as ``dispatch_loop_from_assignment``. Raises when the store cannot be
    read: "unknown" must never be treated as "not dispatched".
    """
    did = str(asg.get("dispatch_id") or "")
    work_type = str(asg.get("work_type") or "").lower()
    if not did:
        return None
    if work_type in ("implement", "feature", "refactor"):
        from .feature_loop import find_feature_loop_by_dispatch_id

        kind = "feature"
        run = find_feature_loop_by_dispatch_id(
            did, include_inactive=include_inactive, base_dir=feature_loop_base_dir
        )
    elif work_type in ("bugfix", "bug"):
        from .bug_loop import find_bug_loop_by_dispatch_id

        kind = "bug"
        run = find_bug_loop_by_dispatch_id(
            did, include_inactive=include_inactive, base_dir=bug_loop_base_dir
        )
    elif work_type in ("design", "research"):
        from .design_research_approval import find_proposal_by_dispatch_id

        prop = find_proposal_by_dispatch_id(did, base_dir=artifact_base_dir)
        if not prop:
            return None
        if not include_inactive and prop.get("status") in (
            "rejected",
            "reject",
            "cancelled",
        ):
            return None
        return {
            "ok": True,
            "loop_kind": "artifact",
            "run_id": prop.get("id"),
            "stage": prop.get("status") or "pending",
            "blocked": False,
            "ask_user_question": prop.get("ask_user_question"),
            "recovered": True,
        }
    else:
        return None
    if not run:
        return None
    blocked = run.get("status") == "blocked"
    return {
        "ok": not blocked,
        "loop_kind": kind,
        "run_id": run.get("id"),
        "stage": run.get("stage"),
        "blocked": blocked,
        "error": "recovered loop run is blocked" if blocked else None,
        "recovered": True,
    }


class ProjectManager:
    """Budget-aware orchestrator cycle runner with durable assignment queue."""

    def __init__(
        self,
        repo: str | None = None,
        state_dir: Path | None = None,
        checkpoint_base_dir: Path | None = None,
        fleet_base_dir: Path | None = None,
        feature_loop_base_dir: Path | None = None,
        bug_loop_base_dir: Path | None = None,
        artifact_base_dir: Path | None = None,
        budget_base_dir: Path | None = None,
        dispatch_fleet: bool = True,
        dispatch_loops: bool = True,
    ):
        self.repo = repo
        self.state_dir = state_dir
        self.checkpoint_base_dir = checkpoint_base_dir
        self.fleet_base_dir = fleet_base_dir
        self.feature_loop_base_dir = feature_loop_base_dir
        self.bug_loop_base_dir = bug_loop_base_dir
        self.artifact_base_dir = artifact_base_dir
        self.budget_base_dir = budget_base_dir
        self.dispatch_fleet = dispatch_fleet
        self.dispatch_loops = dispatch_loops
        self._txn_lock = threading.RLock()
        # Row contents as last read from or written to disk, by assignment id.
        self._baseline: dict[str, dict[str, Any]] = {}
        # The same for rows without an assignment id, paired with their row object.
        self._anonymous: list[tuple[dict[str, Any], dict[str, Any]]] = []
        self._assignments: list[dict[str, Any]] = []
        self._adopt(self._load_queue())

    def _queue_path(self) -> Path:
        return _ensure_pm_dir(self.state_dir) / QUEUE_FILE

    def _load_queue(self) -> list[dict[str, Any]]:
        path = _ensure_pm_dir(self.state_dir) / QUEUE_FILE
        if not path.exists():
            clear_save_refusal(path)
            return []
        try:
            # queue.json.lock is exclusive and not re-entrant. Load, migrate,
            # and heal the payload while holding this lock; never use a separate
            # unlocked load_strict/read followed by locked_json.
            with file_lock(path):
                data = load_strict(path)
                if isinstance(data, list):
                    data = {"updated_at": _now(), "assignments": data}
                    atomic_write_json(path, data)
                elif not isinstance(data, dict):
                    _mark_corrupt(path)
                    raise CorruptStateError(f"expected PM queue object or legacy list at {path}")
                clear_save_refusal(path)
                rows = data.get("assignments") or []
                out = [r for r in rows if isinstance(r, dict)]
                changed = isinstance(data.get("assignments"), list) is False
                for r in out:
                    if normalize_pm_assignment_row_on_load(r):
                        changed = True
                    if migrate_legacy_risk_off_blocked_assignment(r):
                        changed = True
                    if quarantine_unknown_pm_assignment_status(r):
                        changed = True
                if changed:
                    data["updated_at"] = _now()
                    data["assignments"] = out
                    atomic_write_json(path, data)
                return out
        except CorruptStateError:
            raise
        except Exception:
            return []

    def _queue_payload_adapter(self, payload: Any) -> dict[str, Any]:
        if isinstance(payload, dict):
            return payload
        if isinstance(payload, list):
            return {"updated_at": _now(), "assignments": payload}
        raise CorruptStateError("expected PM queue object or legacy list")

    def _empty_queue(self) -> dict[str, Any]:
        return {"updated_at": _now(), "assignments": []}

    def _merge_local(self, rows: list[dict[str, Any]]) -> None:
        """Fold this instance's unsaved edits into freshly read disk ``rows``.

        Rows this instance did not touch are left exactly as they are on disk. A row
        missing from disk is inserted only when it was never synced; otherwise another
        process removed it and it stays removed.
        """
        disk_counts = Counter(_row_id(r) for r in rows)
        memory_counts = Counter(_row_id(r) for r in self._assignments)
        disk = {_row_id(r): r for r in rows}
        for memory_row in self._assignments:
            if not isinstance(memory_row, dict):
                continue
            aid = _row_id(memory_row)
            mine = _json_copy(memory_row)
            if not aid:
                snapshot = self._anonymous_snapshot(memory_row)
                if snapshot is None:
                    rows.append(mine)
                elif mine != snapshot and snapshot in rows:
                    rows[rows.index(snapshot)] = mine
                continue
            if disk_counts[aid] > 1 or memory_counts[aid] > 1:
                continue  # ambiguous id: never guess which copy an edit belongs to
            base = self._baseline.get(aid)
            current = disk.get(aid)
            if base is None:
                if current is None:
                    rows.append(mine)
                continue
            if current is None or mine == base:
                continue
            if current.get("status") != base.get("status"):
                continue  # a newer transition supersedes edits made against the old one
            _merge_changed_fields(current, base, mine)

    def _anonymous_snapshot(self, row: dict[str, Any]) -> dict[str, Any] | None:
        return next((snap for obj, snap in self._anonymous if obj is row), None)

    def _adopt(
        self,
        rows: list[dict[str, Any]],
        synced: list[dict[str, Any]] | None = None,
    ) -> None:
        """Make memory match ``rows``, reusing row objects callers may already hold.

        ``synced`` is what is on disk; it differs from ``rows`` only after a refresh
        that kept unsaved edits.
        """
        synced = rows if synced is None else synced
        by_id = {_row_id(r): r for r in self._assignments if _row_id(r)}
        spare = [r for r in self._assignments if isinstance(r, dict) and not _row_id(r)]
        contents = [_json_copy(r) for r in spare]
        adopted: list[dict[str, Any]] = []
        anonymous: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for row in rows:
            fresh = _json_copy(row)
            if not _row_id(row):
                target = fresh
                if fresh in contents:
                    index = contents.index(fresh)
                    contents.pop(index)
                    target = spare.pop(index)
                snapshot = fresh if fresh in synced else self._anonymous_snapshot(target)
                if snapshot is not None:
                    anonymous.append((target, _json_copy(snapshot)))
                adopted.append(target)
                continue
            target = by_id.pop(_row_id(row), None)
            if target is None:
                target = fresh
            else:
                target.clear()
                target.update(fresh)
            adopted.append(target)
        self._assignments = adopted
        self._anonymous = anonymous
        self._baseline = {_row_id(r): _json_copy(r) for r in synced if _row_id(r)}

    @contextmanager
    def _queue_txn(self, *, write: bool = True) -> Iterator[list[dict[str, Any]]]:
        """Yield current rows under ``queue.json.lock``; persist only real changes.

        Every queue write goes through here. An exception persists nothing. The lock is
        exclusive and not re-entrant: do not nest transactions, and never make an
        external fleet/loop call inside one.
        """
        path = self._queue_path()
        with self._txn_lock:
            persist = [False]
            with locked_json(
                path,
                missing_factory=self._empty_queue,
                payload_adapter=self._queue_payload_adapter,
                persist=persist,
            ) as data:
                raw = data.get("assignments")
                rows = [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []
                on_disk = _json_copy(rows)
                self._merge_local(rows)
                yield rows
                if write and (rows != on_disk or not path.exists()):
                    persist[0] = True
                    data["assignments"] = rows
                    data["updated_at"] = _now()
            self._adopt(rows, None if write else on_disk)

    def _refresh(self) -> None:
        """Pick up other processes' changes without writing or losing local edits."""
        with self._queue_txn(write=False):
            pass

    def _save_queue(self) -> None:
        """Persist this instance's edits, merged per row with what is on disk now."""
        with self._queue_txn():
            pass

    def _memory_row(self, assignment_id: str) -> dict[str, Any] | None:
        return next((r for r in self._assignments if _row_id(r) == assignment_id), None)

    @contextmanager
    def _dispatch_lock(self, assignment_id: str) -> Iterator[bool]:
        """Hold one assignment's dispatch from intent to recorded outcome.

        Yields False when another dispatcher holds it. The OS drops the lock if its
        owner dies, so holding it while a row is still pending proves a crash.
        """
        name = quote(assignment_id, safe="")
        held = file_lock(
            _ensure_pm_dir(self.state_dir) / DISPATCH_LOCK_DIR / name, timeout_sec=0
        )
        try:
            held.__enter__()
        except TimeoutError:
            yield False
            return
        try:
            yield True
        finally:
            held.__exit__(None, None, None)

    @staticmethod
    def _set_dispatch_intent(row: dict[str, Any], surfaces: list[str]) -> None:
        """Mark a just-delegated row pending.

        A reused id means an explicit retry, which replaces blocked or cancelled work.
        That choice is saved so resuming a crashed retry makes it again.
        """
        if row.get("dispatch_id"):
            row["dispatch_lookup"] = "active"
        did = str(row.get("dispatch_id") or uuid.uuid4())
        row["dispatch_id"] = did
        row.setdefault("packet", {})["dispatch_id"] = did
        row["dispatch_state"] = "pending"
        row["dispatch_surfaces"] = surfaces

    @staticmethod
    def _surfaces(*, delegate: bool, fleet: bool, loops: bool) -> list[str]:
        flags = (("delegate", delegate), ("fleet", fleet), ("loops", loops))
        return [name for name, on in flags if on]

    def _dispatch_external(
        self,
        row: dict[str, Any],
        *,
        budget_remaining: int | None,
        resume: bool = False,
    ) -> dict[str, Any]:
        """Run one claimed dispatch on a private copy of ``row`` and record the outcome.

        A new dispatch id skips the search for existing work; a resumed or retried one
        does not. Call with the dispatch lock held and the intent persisted.
        """
        work = _json_copy(row)
        lookup = work.get("dispatch_lookup") or ("any" if resume else None)
        pkt = work.setdefault("packet", {})
        surfaces = list(work.get("dispatch_surfaces") or [])
        for key in _DISPATCH_ERROR_PACKET_KEYS:
            pkt.pop(key, None)
        work["dispatch_state"] = "complete"
        result: dict[str, Any] = {"row": work}

        def _block(key: str, error: Any) -> None:
            pm_assignment_event(work, "block", block_reason="dispatch_failed")
            work["dispatch_state"] = "failed"
            pkt[key] = error

        if "delegate" in surfaces:
            from .baseline_catalog import delegate_to_agent

            # Builds a packet only, so it goes first: a failure here means nothing
            # external exists yet and the row can safely return to proposed (#1520).
            try:
                delegate_to_agent(
                    agent_id=_catalog_agent_id_for_assignment(work),
                    task_description=_delegation_task_description(work),
                )
            except Exception as exc:
                work["status"] = "proposed"
                work["dispatch_state"] = "failed"
                pkt["delegation_error"] = str(exc)
                result["delegation_error"] = str(exc)

        if "fleet" in surfaces and work["status"] == "delegated":
            try:
                ho = self._fleet_handoff(work, budget_remaining, lookup)
            except Exception as exc:
                ho = {"ok": False, "error": str(exc)}
            handoff = ho.get("handoff") or {}
            result["fleet"] = {
                "ok": ho.get("ok"),
                "handoff_id": handoff.get("handoff_id"),
                "blocked": ho.get("blocked"),
                "error": ho.get("error"),
            }
            if ho.get("recovered"):
                result["fleet"]["recovered"] = True
            if ho.get("ok"):
                work["fleet_handoff_id"] = handoff.get("handoff_id")
                pkt["fleet_handoff_id"] = handoff.get("handoff_id")
                if ho.get("checkpoint_id"):
                    pkt["fleet_checkpoint_id"] = ho["checkpoint_id"]
                result["handoff"] = {
                    "assignment_id": work.get("assignment_id"),
                    "handoff_id": handoff.get("handoff_id"),
                    "to_agent": handoff.get("to_agent"),
                    "status": handoff.get("status"),
                    "checkpoint_id": ho.get("checkpoint_id"),
                }
            elif ho.get("blocked"):
                _block("fleet_block", ho.get("error"))
            else:
                work["dispatch_state"] = "pending"
                pkt["fleet_error"] = ho.get("error")

        if "loops" in surfaces and work["status"] == "delegated":
            work["risk_tolerance"] = work.get("risk_tolerance") or pkt.get("risk_tolerance")
            try:
                loop = self._loop_dispatch(work, budget_remaining, lookup)
            except Exception as exc:
                loop = {"ok": False, "error": str(exc)}
            result["loop"] = {
                k: loop.get(k)
                for k in ("ok", "loop_kind", "run_id", "blocked", "error", "skipped")
            }
            if loop.get("recovered"):
                result["loop"]["recovered"] = True
            if loop.get("skipped"):
                pkt["loop_skip"] = loop.get("reason")
            elif loop.get("ok") or loop.get("run_id"):
                for target in (work, pkt):
                    target["loop_run_id"] = loop.get("run_id")
                    target["loop_kind"] = loop.get("loop_kind")
                pkt["loop_stage"] = loop.get("stage")
                if loop.get("loop_kind") == "artifact":
                    pkt["artifact_proposal_id"] = loop.get("run_id")
                    if loop.get("ask_user_question"):
                        pkt["artifact_ask_user_question"] = loop["ask_user_question"]
                result["loop_dispatch"] = {
                    "assignment_id": work.get("assignment_id"),
                    "loop_kind": loop.get("loop_kind"),
                    "run_id": loop.get("run_id"),
                    "stage": loop.get("stage"),
                    "blocked": bool(loop.get("blocked")),
                }
            elif not loop.get("blocked"):
                work["dispatch_state"] = "pending"
                pkt["loop_error"] = loop.get("error")
            if loop.get("blocked"):
                _block("loop_block", loop.get("error"))

        result.update(self._record_dispatch(work))
        return result

    def _fleet_handoff(
        self, work: dict[str, Any], budget_remaining: int | None, lookup: str | None
    ) -> dict[str, Any]:
        from .fleet import find_handoff_by_dispatch_id, handoff_from_pm_assignment

        if lookup:
            existing = find_handoff_by_dispatch_id(
                str(work["dispatch_id"]),
                include_cancelled=lookup == "any",
                base_dir=self.fleet_base_dir,
            )
            if existing:
                return {
                    "ok": True,
                    "handoff": existing,
                    "checkpoint_id": existing.get("checkpoint_id"),
                    "recovered": True,
                }
        return handoff_from_pm_assignment(
            work,
            budget_remaining=budget_remaining,
            open_checkpoint=False,
            base_dir=self.fleet_base_dir,
            record_ledger=True,
        )

    def _loop_dispatch(
        self, work: dict[str, Any], budget_remaining: int | None, lookup: str | None
    ) -> dict[str, Any]:
        if lookup:
            existing = find_dispatched_loop(
                work,
                include_inactive=lookup == "any",
                feature_loop_base_dir=self.feature_loop_base_dir,
                bug_loop_base_dir=self.bug_loop_base_dir,
                artifact_base_dir=self.artifact_base_dir,
            )
            if existing:
                return existing
        return dispatch_loop_from_assignment(
            work,
            budget_remaining=budget_remaining,
            feature_loop_base_dir=self.feature_loop_base_dir,
            bug_loop_base_dir=self.bug_loop_base_dir,
            artifact_base_dir=self.artifact_base_dir,
            budget_base_dir=self.budget_base_dir,
            record_ledger=True,
        )

    def _record_dispatch(self, work: dict[str, Any]) -> dict[str, Any]:
        """Record external ids on the current row; never undo a newer status."""
        aid = _row_id(work)
        pkt = work["packet"]
        superseded: str | None = None
        with self._queue_txn() as rows:
            row, _ = resolve_pm_assignment_id(rows, aid)
            if row is None or _row_id(row) != aid:
                return {"assignment": work, "superseded": "assignment removed"}
            if row.get("dispatch_id") != work.get("dispatch_id"):
                return {"assignment": _json_copy(row), "superseded": "dispatch id changed"}
            row_pkt = row.setdefault("packet", {})
            for key in _DISPATCH_ROW_KEYS:
                if key in work:
                    row[key] = work[key]
            for key in _DISPATCH_RESULT_PACKET_KEYS:
                if key in pkt:
                    row_pkt[key] = pkt[key]
            for key in _DISPATCH_ERROR_PACKET_KEYS:
                if key in pkt:
                    row_pkt[key] = pkt[key]
                else:
                    row_pkt.pop(key, None)
            row["dispatch_state"] = work["dispatch_state"]
            if row.get("status") == "delegated":
                row["status"] = work["status"]
                if work["status"] == "blocked":
                    row_pkt["block_reason"] = "dispatch_failed"
                else:
                    row_pkt.pop("block_reason", None)
            else:
                superseded = f"status is now {row.get('status')}"
            row["updated_at"] = _now()
            if "ask_user_question" in row:
                row["ask_user_question"] = build_assignment_tui(row)
        out: dict[str, Any] = {"assignment": self._memory_row(aid)}
        if superseded:
            out["superseded"] = superseded
        return out

    def reconcile_pending_dispatches(
        self,
        *,
        dry_run: bool = True,
        dispatch_fleet: bool | None = None,
        dispatch_loops: bool | None = None,
        budget_remaining: int | None = None,
        risk_tolerance: str | None = None,
    ) -> list[dict[str, Any]]:
        """Finish dispatches whose owner died between intent and recorded outcome (#1605).

        Existing handoffs and loops are found by ``dispatch_id`` and recorded; only
        missing ones are created. With ``risk_tolerance`` off, rows nobody approved are
        held rather than resumed.
        """
        do_fleet = self.dispatch_fleet if dispatch_fleet is None else bool(dispatch_fleet)
        do_loops = self.dispatch_loops if dispatch_loops is None else bool(dispatch_loops)
        risk_off = risk_tolerance is not None and risk_tolerance.lower() in ("off", "")
        self._refresh()
        results: list[dict[str, Any]] = []
        for aid in [_row_id(r) for r in self._assignments if pm_dispatch_pending(r)]:
            if not aid:
                continue
            entry: dict[str, Any] = {
                "assignment_id": aid,
                "ok": True,
                "action": "reconcile",
                "dry_run": dry_run,
            }
            pkt = (self._memory_row(aid) or {}).get("packet") or {}
            approved = pkt.get("human_approved") or pkt.get("checkpoint_decision") == "approved"
            if risk_off and not approved:
                entry["action"] = "hold"
            elif not dry_run:
                with self._dispatch_lock(aid) as acquired:
                    if not acquired:
                        entry["action"] = "in_progress"
                    else:
                        with self._queue_txn() as rows:
                            row, _ = resolve_pm_assignment_id(rows, aid)
                            if row is None or not pm_dispatch_pending(row):
                                continue
                            row.setdefault(
                                "dispatch_surfaces",
                                self._surfaces(delegate=True, fleet=do_fleet, loops=do_loops),
                            )
                            claimed = _json_copy(row)
                        done = self._dispatch_external(
                            claimed, budget_remaining=budget_remaining, resume=True
                        )
                        self._describe_dispatch(entry, done)
            results.append(entry)
        return results

    @staticmethod
    def _describe_dispatch(entry: dict[str, Any], done: dict[str, Any]) -> None:
        """Copy a dispatch outcome onto a promotion/reconcile result entry."""
        for key in ("fleet", "loop", "superseded"):
            if key in done:
                entry[key] = done[key]
        error = done.get("delegation_error") or next(
            (
                done[key].get("error") or f"{key} dispatch failed"
                for key in ("fleet", "loop")
                if key in done and not done[key].get("ok") and not done[key].get("skipped")
            ),
            None,
        )
        if error:
            entry["ok"] = False
            entry["error"] = error

    def list_queue(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List durable queue entries; optionally filter by status."""
        rows = list(self._assignments)
        if status and status != "all":
            rows = [r for r in rows if r.get("status") == status]
        out = []
        for r in rows[:limit]:
            item = dict(r)
            if "ask_user_question" not in item:
                item["ask_user_question"] = build_assignment_tui(item)
            out.append(item)
        return out

    def promote_checkpoint_ready_assignments(
        self,
        *,
        dry_run: bool = True,
        dispatch_fleet: bool | None = None,
        dispatch_loops: bool | None = None,
        budget_remaining: int | None = None,
    ) -> list[dict[str, Any]]:
        """Promote proposed high-impact assignments after #648 checkpoint approve (#885).

        When ``run_cycle`` opens a checkpoint for high-impact work it leaves the
        assignment ``proposed``. After the human approves the checkpoint, the next
        PM cycle must promote to ``delegated`` and run fleet/loop dispatch — this
        was previously a no-op comment only.
        """
        do_fleet = self.dispatch_fleet if dispatch_fleet is None else bool(dispatch_fleet)
        do_loops = self.dispatch_loops if dispatch_loops is None else bool(dispatch_loops)
        results: list[dict[str, Any]] = []
        self._refresh()
        for asg in [_json_copy(a) for a in self._assignments]:
            aid = _row_id(asg)
            if not aid or asg.get("status") != "proposed":
                continue
            if not asg.get("requires_checkpoint"):
                continue
            cid = asg.get("checkpoint_id") or (asg.get("packet") or {}).get(
                "checkpoint_id"
            )
            if not cid:
                continue
            try:
                from .checkpoint import get_checkpoint

                cp = get_checkpoint(str(cid), base_dir=self.checkpoint_base_dir)
            except Exception as exc:
                results.append(
                    {
                        "assignment_id": asg.get("assignment_id"),
                        "ok": False,
                        "error": f"checkpoint lookup failed: {exc}",
                    }
                )
                continue
            if not cp:
                results.append(
                    {
                        "assignment_id": asg.get("assignment_id"),
                        "ok": False,
                        "error": f"checkpoint not found: {cid}",
                    }
                )
                continue
            cp_st = str(cp.get("status") or "").lower()
            if cp_st == "pending":
                results.append(
                    {
                        "assignment_id": asg.get("assignment_id"),
                        "ok": True,
                        "action": "wait",
                        "checkpoint_id": cid,
                        "checkpoint_status": cp_st,
                    }
                )
                continue
            if cp_st not in ("approved", "rejected", "cancelled"):
                # revised etc. — keep proposed
                results.append(
                    {
                        "assignment_id": asg.get("assignment_id"),
                        "ok": True,
                        "action": "hold",
                        "checkpoint_id": cid,
                        "checkpoint_status": cp_st,
                    }
                )
                continue

            event = {"approved": "dispatch_ok", "cancelled": "cancel"}.get(cp_st, "block")
            row: dict[str, Any] = {
                "assignment_id": aid,
                "ok": True,
                "action": {"dispatch_ok": "promote"}.get(event, event),
                "checkpoint_id": cid,
                "checkpoint_status": cp_st,
                "dry_run": dry_run,
            }
            results.append(row)
            if dry_run:
                continue

            def _decide(surfaces: list[str] | None = None) -> dict[str, Any] | None:
                with self._queue_txn() as rows:
                    current, err = resolve_pm_assignment_id(rows, aid)
                    if current is None or _row_id(current) != aid:
                        row.update(ok=False, error=(err or {}).get("error") or "assignment removed")
                        return None
                    if current.get("status") != "proposed":
                        row.update(
                            ok=False,
                            error=f"cannot {row['action']} from {current.get('status')!r}",
                        )
                        return None
                    pm_assignment_event(
                        current,
                        event,
                        block_reason="checkpoint_rejected" if event == "block" else None,
                    )
                    current.setdefault("packet", {})["checkpoint_decision"] = cp_st
                    if surfaces is not None:
                        self._set_dispatch_intent(current, surfaces)
                    return _json_copy(current)

            if event != "dispatch_ok":
                _decide()
                continue

            with self._dispatch_lock(aid) as acquired:
                if not acquired:
                    row["action"] = "in_progress"
                    continue
                claimed = _decide(
                    self._surfaces(delegate=False, fleet=do_fleet, loops=do_loops)
                )
                if claimed is None:
                    continue
                done = self._dispatch_external(claimed, budget_remaining=budget_remaining)
            self._describe_dispatch(row, done)
            _ledger_pm(
                "pm_promote_checkpoint",
                "proceed",
                f"promoted {aid} after checkpoint {cid} approved",
                checkpoint_id=str(cid),
                metadata={"assignment_id": aid, "work_type": claimed.get("work_type")},
            )
        return results

    def approve_and_run_assignment(
        self,
        assignment_id: str,
        *,
        note: str = "",
        dispatch_fleet: bool | None = None,
        dispatch_loops: bool | None = None,
        budget_remaining: int | None = None,
    ) -> dict[str, Any]:
        """Human/agent explicit Approve & run: proposed → delegated + dispatch (#660/#889).

        Overrides ``packet.auto_delegate=false`` under risk=off — explicit consent is the
        gate, matching AGENTS.md (risk=off disables autopilot only). High-impact rows
        that still require a pending #648 checkpoint are refused until approved.
        """
        do_fleet = self.dispatch_fleet if dispatch_fleet is None else bool(dispatch_fleet)
        do_loops = self.dispatch_loops if dispatch_loops is None else bool(dispatch_loops)
        self._refresh()
        found, resolve_err = resolve_pm_assignment_id(self._assignments, assignment_id)
        if resolve_err:
            return resolve_err
        assert found is not None
        aid = _row_id(found)

        settled = self._settled_approval(found)
        if settled:
            return settled

        def _checkpoint_of(row: dict[str, Any]) -> tuple[bool, str]:
            cid = row.get("checkpoint_id") or (row.get("packet") or {}).get("checkpoint_id")
            return bool(row.get("requires_checkpoint")), str(cid or "")

        # High-impact: require approved checkpoint when one was opened. A pending
        # dispatch already passed this gate before its intent was persisted.
        gate = _checkpoint_of(found)
        if gate[0] and gate[1] and not pm_dispatch_pending(found):
            cid = gate[1]
            try:
                from .checkpoint import get_checkpoint

                cp = get_checkpoint(cid, base_dir=self.checkpoint_base_dir)
            except Exception as exc:
                return {
                    "ok": False,
                    "error": f"checkpoint lookup failed: {exc}",
                    "checkpoint_id": cid,
                }
            if not cp:
                return {
                    "ok": False,
                    "error": f"checkpoint not found: {cid}",
                    "checkpoint_id": cid,
                }
            cp_st = str(cp.get("status") or "").lower()
            if cp_st == "pending":
                return {
                    "ok": False,
                    "error": "checkpoint still pending; decide first",
                    "checkpoint_id": cid,
                    "checkpoint_status": cp_st,
                    "resume_hint": f"gh plate checkpoint decide {cid} --decision approve",
                }
            if cp_st in ("rejected", "cancelled"):
                return {
                    "ok": False,
                    "error": f"checkpoint {cp_st}; cannot approve & run",
                    "checkpoint_id": cid,
                    "checkpoint_status": cp_st,
                }

        if budget_remaining is None:
            try:
                st = self.get_status()
                budget_remaining = st.budget_remaining_tokens
            except Exception:
                budget_remaining = None

        with self._dispatch_lock(aid) as acquired:
            if not acquired:
                return {
                    "ok": True,
                    "action": "already_delegated",
                    "in_progress": True,
                    "assignment": found,
                    "note": "another process is dispatching this assignment now",
                }
            surfaces = self._surfaces(delegate=True, fleet=do_fleet, loops=do_loops)
            with self._queue_txn() as rows:
                row, resolve_err = resolve_pm_assignment_id(rows, aid)
                if resolve_err:
                    return resolve_err
                assert row is not None
                settled = self._settled_approval(row)
                if settled:
                    return settled
                action = "approve_run"
                if pm_dispatch_pending(row):
                    action = "reconciled"
                    row.setdefault("dispatch_surfaces", surfaces)
                else:
                    if _checkpoint_of(row) != gate:
                        return {
                            "ok": False,
                            "error": "checkpoint requirement changed; approve again",
                            "assignment_id": aid,
                        }
                    try:
                        pm_assignment_event(row, "dispatch_ok")
                    except IllegalTransition as exc:
                        return pm_assignment_transition_error(row, "dispatch_ok", exc)
                    self._set_dispatch_intent(row, surfaces)
                pkt = row.setdefault("packet", {})
                pkt["auto_delegate"] = True
                pkt["human_approved"] = True
                pkt["approved_at"] = _now()
                if note:
                    pkt["approval_note"] = note
                claimed = _json_copy(row)
            done = self._dispatch_external(
                claimed,
                budget_remaining=budget_remaining,
                resume=action == "reconciled",
            )

        found = done["assignment"]
        out: dict[str, Any] = {
            "ok": True,
            "action": action,
            "assignment_id": aid,
            "assignment": found,
            "dispatch_id": claimed["dispatch_id"],
        }
        for key in ("fleet", "loop", "superseded"):
            if key in done:
                out[key] = done[key]
        if done.get("delegation_error"):
            out["ok"] = False
            out["error"] = f"delegation failed: {done['delegation_error']}"
        elif (done.get("fleet") or {}).get("blocked"):
            out["ok"] = False
            out["error"] = done["fleet"].get("error") or "fleet handoff blocked"
        _ledger_pm(
            "pm_approve_run",
            "proceed" if found.get("status") == "delegated" else "block",
            note or f"explicit approve & run {aid} → {found.get('status')}",
            metadata={
                "assignment_id": aid,
                "work_type": found.get("work_type"),
                "status": found.get("status"),
            },
        )
        return out

    @staticmethod
    def _settled_approval(row: dict[str, Any]) -> dict[str, Any] | None:
        """Answer for a row that must not be dispatched again, else None."""
        cur = str(row.get("status") or "")
        if cur in ("done", "cancelled"):
            return {
                "ok": False,
                "error": f"assignment already terminal: {cur}",
                "assignment": _json_copy(row),
            }
        if cur != "delegated" or pm_dispatch_pending(row):
            return None
        out = {
            "ok": True,
            "action": "already_delegated",
            "assignment": _json_copy(row),
            "note": "already delegated; tick loops / complete when done",
        }
        if row.get("dispatch_id"):
            out["dispatch_id"] = row["dispatch_id"]
            out["note"] = "dispatch already recorded; external work is not dispatched twice"
        return out

    def complete_assignment(
        self,
        assignment_id: str,
        *,
        status: str = "done",
        note: str = "",
        dispatch_fleet: bool | None = None,
        dispatch_loops: bool | None = None,
    ) -> dict[str, Any]:
        """Mark an assignment done/cancelled, or Approve & run via status=run|approve."""
        st = (status or "done").lower().strip()
        # Explicit human Approve & run (TUI option + plate_pm_complete status=run)
        if st in PM_APPROVE_RUN_ALIASES:
            return self.approve_and_run_assignment(
                assignment_id,
                note=note,
                dispatch_fleet=dispatch_fleet,
                dispatch_loops=dispatch_loops,
            )
        event = PM_COMPLETE_STATUS_TO_EVENT.get(st)
        if event is None:
            return {
                "ok": False,
                "error": f"unknown completion status {st!r}; allowed: "
                f"{', '.join(sorted(PM_COMPLETE_STATUS_TO_EVENT))} "
                f"or approve aliases {', '.join(sorted(PM_APPROVE_RUN_ALIASES))}",
                "allowed_statuses": sorted(PM_COMPLETE_STATUS_TO_EVENT.keys()),
            }
        aid = ""
        outcome: dict[str, Any]
        with self._queue_txn() as rows:
            found, resolve_err = resolve_pm_assignment_id(rows, assignment_id)
            if resolve_err:
                return resolve_err
            assert found is not None
            try:
                pm_assignment_event(found, event)
            except IllegalTransition as exc:
                return pm_assignment_transition_error(found, event, exc)
            if note:
                found.setdefault("packet", {})["completion_note"] = note
            aid = _row_id(found)
        outcome = {"ok": True, "assignment": self._memory_row(aid)}
        _ledger_pm(
            "pm_complete_assignment",
            st,
            note or f"assignment {aid} → {st}",
            metadata={
                "assignment_id": aid,
                "work_id": outcome["assignment"].get("work_id"),
            },
        )
        return outcome

    def tick_delegated_loops(
        self,
        *,
        dry_run: bool = True,
        fetch_gates: bool = False,
        limit: int = 10,
        complete_when_done: bool = True,
    ) -> list[dict[str, Any]]:
        """Refresh #638/#639 loop and #632 artifact state for delegated PM assignments (#660 deepen).

        - Syncs ``loop_stage`` / packet from durable feature/bug loop runs
        - Syncs artifact proposal status (pending/approved/revise/reject)
        - On babysit + fetch_gates + not dry_run: may advance when gates clean
        - When loop reaches ``done`` or artifact is terminal, marks assignment done
        Does not invent git/PR work; agents still execute stage packets.
        """
        results: list[dict[str, Any]] = []
        changed = False
        n = 0
        self._refresh()
        for asg in list(self._assignments):
            if n >= limit:
                break
            if asg.get("status") not in ("delegated", "blocked"):
                continue
            rid = asg.get("loop_run_id") or (asg.get("packet") or {}).get("loop_run_id")
            kind = str(
                asg.get("loop_kind") or (asg.get("packet") or {}).get("loop_kind") or ""
            ).lower()
            if not rid or kind not in ("feature", "bug", "artifact"):
                continue

            n += 1  # limit caps tick attempts (errors and illegal transitions count too)

            # #632 artifact proposals: sync decide status; complete on terminal outcomes
            if kind == "artifact":
                try:
                    from .design_research_approval import get_proposal

                    prop = get_proposal(str(rid), base_dir=self.artifact_base_dir)
                except Exception as exc:
                    results.append(
                        {
                            "assignment_id": asg.get("assignment_id"),
                            "loop_run_id": rid,
                            "loop_kind": kind,
                            "ok": False,
                            "error": str(exc),
                        }
                    )
                    continue
                if not prop:
                    results.append(
                        {
                            "assignment_id": asg.get("assignment_id"),
                            "loop_run_id": rid,
                            "loop_kind": kind,
                            "ok": False,
                            "error": f"artifact proposal not found: {rid}",
                        }
                    )
                    continue
                stage = str(prop.get("status") or "pending")
                asg["loop_stage"] = stage
                asg.setdefault("packet", {})["loop_stage"] = stage
                asg.setdefault("packet", {})["loop_status"] = stage
                asg.setdefault("packet", {})["artifact_proposal_id"] = prop.get("id") or rid
                if prop.get("ask_user_question"):
                    asg.setdefault("packet", {})["artifact_ask_user_question"] = prop[
                        "ask_user_question"
                    ]
                completed = False
                terminal = stage in ("approved", "rejected", "reject", "cancelled")
                if complete_when_done and terminal:
                    event = "complete" if stage == "approved" else "cancel"
                    try:
                        pm_assignment_event(asg, event)
                    except IllegalTransition as exc:
                        results.append(
                            {
                                "assignment_id": asg.get("assignment_id"),
                                "loop_run_id": rid,
                                "loop_kind": kind,
                                "ok": False,
                                "illegal_transition": True,
                                "event": event,
                                "error": str(exc),
                                "stage": stage,
                                "dry_run": dry_run,
                            }
                        )
                        continue
                    asg.setdefault("packet", {})["completion_note"] = (
                        f"artifact {rid} → {stage}"
                    )
                    completed = True
                    changed = True
                else:
                    asg["updated_at"] = _now()
                    changed = True
                results.append(
                    {
                        "assignment_id": asg.get("assignment_id"),
                        "loop_run_id": rid,
                        "loop_kind": kind,
                        "ok": True,
                        "stage": stage,
                        "run_status": stage,
                        "completed_assignment": completed,
                        "advanced": False,
                        "dry_run": dry_run,
                    }
                )
                continue

            tick: dict[str, Any]
            try:
                if kind == "feature":
                    from .feature_loop import run_feature_loop_tick

                    tick = run_feature_loop_tick(
                        str(rid),
                        dry_run=dry_run,
                        base_dir=self.feature_loop_base_dir,
                        fetch_gates=fetch_gates,
                        repo=self.repo,
                    )
                else:
                    from .bug_loop import run_bug_loop_tick

                    tick = run_bug_loop_tick(
                        str(rid),
                        dry_run=dry_run,
                        base_dir=self.bug_loop_base_dir,
                        fetch_gates=fetch_gates,
                        repo=self.repo,
                    )
            except Exception as exc:
                results.append(
                    {
                        "assignment_id": asg.get("assignment_id"),
                        "loop_run_id": rid,
                        "loop_kind": kind,
                        "ok": False,
                        "error": str(exc),
                    }
                )
                continue

            run = tick.get("run") or {}
            stage = run.get("stage")
            run_status = run.get("status")
            asg["loop_stage"] = stage
            asg.setdefault("packet", {})["loop_stage"] = stage
            asg.setdefault("packet", {})["loop_status"] = run_status
            if tick.get("packet"):
                asg.setdefault("packet", {})["loop_packet"] = {
                    k: tick["packet"].get(k)
                    for k in ("stage", "steps", "gates", "checkpoint_id", "prompt")
                    if k in (tick.get("packet") or {})
                }
            completed = False
            if complete_when_done and (
                run_status == "done" or stage == "done"
            ):
                try:
                    pm_assignment_event(asg, "complete")
                except IllegalTransition as exc:
                    results.append(
                        {
                            "assignment_id": asg.get("assignment_id"),
                            "loop_run_id": rid,
                            "loop_kind": kind,
                            "ok": False,
                            "illegal_transition": True,
                            "event": "complete",
                            "error": str(exc),
                            "stage": stage,
                            "run_status": run_status,
                            "dry_run": dry_run,
                        }
                    )
                    continue
                asg.setdefault("packet", {})["completion_note"] = (
                    f"loop {kind} {rid} reached done"
                )
                completed = True
                changed = True
            elif tick.get("advance") and (tick.get("advance") or {}).get("advanced"):
                changed = True
                asg["updated_at"] = _now()
            else:
                # always persist stage sync
                asg["updated_at"] = _now()
                changed = True

            row = {
                "assignment_id": asg.get("assignment_id"),
                "loop_run_id": rid,
                "loop_kind": kind,
                "ok": bool(tick.get("ok", True)),
                "stage": stage,
                "run_status": run_status,
                "completed_assignment": completed,
                "advanced": bool((tick.get("advance") or {}).get("advanced")),
                "dry_run": dry_run,
            }
            if tick.get("error"):
                row["error"] = tick.get("error")
            results.append(row)

        if changed:
            self._save_queue()
        for row in results:
            if not row.get("completed_assignment"):
                continue
            saved = self._memory_row(str(row.get("assignment_id") or "")) or {}
            if saved.get("status") not in ("done", "cancelled"):
                row["completed_assignment"] = False
                row["superseded"] = True
        return results

    def get_status(self) -> PMStatus:
        auto: dict[str, Any] = {}
        # Prefer local .plate only when repo is unset to avoid offline/network hangs in tests.
        try:
            from .plate_config import load_plate_config

            conf = load_plate_config()
            acfg = (conf.to_dict() if hasattr(conf, "to_dict") else {}).get("autonomy") or {}
            auto = {
                "enabled": bool(acfg.get("enabled", False)),
                "risk_tolerance": str(acfg.get("risk_tolerance") or "off"),
                "budget_remaining_tokens": (acfg.get("token_budget") or {}).get("daily"),
                "burn_rate": 0.0,
                "autopilot_score": 0,
                "open_human_checkpoints": [],
            }
        except Exception:
            auto = {"enabled": False, "risk_tolerance": "off", "open_human_checkpoints": []}
        if self.repo:
            try:
                from .autonomy import get_autonomy_status

                live = get_autonomy_status(self.repo) or {}
                auto.update(live)
            except Exception:
                pass
        # Prefer durable #648 pending count; fall back to autonomy strings
        open_cp_count = _count_open_checkpoints(self.checkpoint_base_dir)
        if open_cp_count == 0:
            open_cp_count = len(list(auto.get("open_human_checkpoints") or []))

        by_status = {"proposed": 0, "delegated": 0, "blocked": 0, "done": 0, "cancelled": 0}
        for a in self._assignments:
            s = str(a.get("status") or "")
            if s in by_status:
                by_status[s] += 1

        last_cycle = None
        try:
            lc = _ensure_pm_dir(self.state_dir) / LAST_CYCLE_FILE
            if lc.exists():
                data = json.loads(lc.read_text(encoding="utf-8"))
                last_cycle = data.get("timestamp")
        except Exception:
            pass

        remaining = auto.get("budget_remaining_tokens")
        pressure = "ok"
        would_pause = False
        spent_durable: int | None = None
        # Durable spend first (no network) so PM honors #634 rails offline.
        # Must use get_budget_snapshot (UTC day rollover) — raw load_budget_spend
        # keeps prior-day counters and falsely reports critical pressure (#660/#634).
        # Honor budget_base_dir so isolated/test runs do not read operator spend.
        try:
            from .autonomy import get_budget_snapshot

            snap = get_budget_snapshot(base_dir=self.budget_base_dir) or {}
            try:
                spent_durable = int(snap.get("spent_today") or 0)
            except (TypeError, ValueError):
                spent_durable = 0
            try:
                daily = int(snap.get("daily_limit") or 50000)
            except (TypeError, ValueError):
                daily = 50000
            try:
                per_cycle = int(snap.get("per_cycle_limit") or 8000)
            except (TypeError, ValueError):
                per_cycle = 8000
            if snap.get("remaining_tokens") is not None:
                remaining = int(snap.get("remaining_tokens") or 0)
            elif remaining is None:
                remaining = max(0, daily - spent_durable)
            # Prefer snapshot pressure when present (matches AutonomyEngine rails)
            snap_pressure = str(snap.get("budget_pressure") or "").lower()
            if snap_pressure in ("ok", "elevated", "critical", "exhausted"):
                pressure = snap_pressure
            else:
                rem_i = int(remaining or 0)
                if rem_i <= 0:
                    pressure = "exhausted"
                    would_pause = True
                elif rem_i <= per_cycle:
                    pressure = "critical"
                    would_pause = True
                elif rem_i <= int(daily * 0.25):
                    pressure = "elevated"
            would_pause = bool(snap.get("would_pause") or would_pause)
            try:
                burn = float(snap.get("burn_rate") or 0.0)
            except (TypeError, ValueError):
                burn = (
                    round(min(100.0, (spent_durable / float(daily)) * 100.0), 1)
                    if daily
                    else 0.0
                )
            if burn >= 80 and pressure == "ok":
                pressure = "critical"
            auto["burn_rate"] = burn
        except Exception:
            pass
        # Full cost dashboard only when repo is set (may hit GitHub harvest)
        if self.repo:
            try:
                from .costs import get_cost_dashboard

                dash = get_cost_dashboard(
                    repo=self.repo,
                    autonomy_status={
                        "enabled": bool(auto.get("enabled", False)),
                        "risk_tolerance": str(auto.get("risk_tolerance") or "off"),
                        "budget_remaining_tokens": remaining,
                        "burn_rate": auto.get("burn_rate") or 0.0,
                        "autopilot_score": auto.get("autopilot_score") or 0,
                        "open_human_checkpoints": auto.get("open_human_checkpoints")
                        or [],
                    },
                    budget_base_dir=self.budget_base_dir,
                )
                b = dash.get("budget") or {}
                if b.get("remaining_tokens") is not None:
                    remaining = b.get("remaining_tokens")
                pressure = str(b.get("budget_pressure") or pressure)
                would_pause = bool(b.get("would_pause_next_cycle") or would_pause)
                if b.get("spent_today_durable") is not None:
                    spent_durable = int(b.get("spent_today_durable") or 0)
                if b.get("burn_rate_pct") is not None:
                    auto["burn_rate"] = float(b.get("burn_rate_pct") or 0.0)
            except Exception:
                pass

        return PMStatus(
            enabled=bool(auto.get("enabled", False)),
            risk_tolerance=str(auto.get("risk_tolerance") or "off"),
            budget_remaining_tokens=remaining if remaining is None else int(remaining),
            burn_rate=float(auto.get("burn_rate") or 0.0),
            autopilot_score=int(auto.get("autopilot_score") or 0),
            team_size=len(TEAM),
            open_assignments=by_status["proposed"] + by_status["delegated"],
            open_checkpoints=open_cp_count,
            last_cycle=last_cycle or _now(),
            # Active only — cancelled/done must not keep what_next on pm forever
            queue_size=count_active_queue(self._assignments),
            proposed=by_status["proposed"],
            delegated=by_status["delegated"],
            blocked=by_status["blocked"],
            done=by_status["done"],
            budget_pressure=pressure,
            would_pause_next_cycle=would_pause,
            spent_today_durable=spent_durable,
        )

    def collect_work(self, *, limit: int = 10) -> list[dict[str, Any]]:
        """Gather work candidates from what_next + feed (best-effort)."""
        items: list[dict[str, Any]] = []
        # Avoid importing mcp_server (heavy) and network feed when no repo.
        if not self.repo:
            items.append(
                {
                    "id": "what_next-local",
                    "title": "Inspect plate_health and open Epics",
                    "type": "process",
                    "impact": "medium",
                }
            )
            return items[:limit]
        # Always harvest ready Feature/Bug/Documentation candidates directly.
        # what_next may prioritize pm_propose_run / pm_tick / checkpoints and omit
        # ready_issues even when implementable issues exist (#660/#895/#654).
        issue_nums: set[int] = set()
        try:
            from .what_next import fetch_ready_issue_candidates

            fetched = fetch_ready_issue_candidates(self.repo, limit=limit) or []
            ready_from_fetch = _ready_issue_candidates_from_what_next(
                {"ready_issues": fetched}
            )
            for row in ready_from_fetch:
                try:
                    issue_nums.add(int(row.get("number")))
                except (TypeError, ValueError):
                    pass
            items.extend(ready_from_fetch)
        except Exception:
            pass

        try:
            from .what_next import get_what_next

            wn = get_what_next(self.repo, "pm")
            impact = (
                "high"
                if wn.get("priority") in ("budget_gate", "open_pr", "ready_issue")
                else "medium"
            )
            # Merge any what_next-attached ready rows not already fetched
            ready_rows = _ready_issue_candidates_from_what_next(
                wn if isinstance(wn, dict) else {}
            )
            for row in ready_rows:
                try:
                    n = int(row.get("number"))
                except (TypeError, ValueError):
                    continue
                if n in issue_nums:
                    continue
                issue_nums.add(n)
                items.append(row)
            # Process blob only when we have no concrete issue candidates
            if not issue_nums:
                row: dict[str, Any] = {
                    "id": "what_next",
                    "title": wn.get("next_action"),
                    "type": "process",
                    "prompt_segment": wn.get("prompt_segment"),
                    "impact": impact,
                    "reason": wn.get("rationale") or "what_next",
                    "priority": wn.get("priority"),
                    "state_snapshot": wn.get("state_snapshot"),
                }
                if wn.get("issue_number") is not None:
                    row["issue_number"] = wn.get("issue_number")
                if wn.get("pr_number") is not None:
                    row["pr_number"] = wn.get("pr_number")
                if wn.get("ready_issues"):
                    row["ready_issues"] = wn.get("ready_issues")
                items.append(row)
        except Exception:
            if not issue_nums:
                items.append(
                    {
                        "id": "what_next-fallback",
                        "title": "Inspect plate_health and open Epics",
                        "type": "process",
                        "impact": "medium",
                    }
                )
        try:
            from .feed import get_user_feed

            feed = get_user_feed(
                repo=self.repo,
                limit=limit,
                include_process=False,
                include_autonomy=True,
            )
            for it in feed.get("items") or []:
                items.append(it)
        except Exception:
            pass
        return items[:limit]

    def _existing_work_ids(self) -> set[str]:
        active = {"proposed", "delegated", "blocked"}
        return {
            str(a.get("work_id"))
            for a in self._assignments
            if a.get("status") in active and a.get("work_id")
        }

    def _insert_assignment(self, asg: dict[str, Any]) -> bool:
        """Add a new row unless another process already has this work active."""
        wid = str(asg.get("work_id") or "")
        with self._queue_txn() as rows:
            if wid and any(
                str(r.get("work_id") or "") == wid and r.get("status") in ACTIVE_QUEUE_STATUSES
                for r in rows
            ):
                return False
            rows.append(_json_copy(asg))
        return True

    def _cancel_orphan_checkpoint(self, asg: dict[str, Any]) -> None:
        """A pending checkpoint pauses every cycle, so do not leave one without a row."""
        if not asg.get("checkpoint_id"):
            return
        from .checkpoint import decide_checkpoint

        decide_checkpoint(
            str(asg["checkpoint_id"]),
            "cancel",
            decided_by="pm",
            note="assignment was not queued",
            base_dir=self.checkpoint_base_dir,
        )

    def run_cycle(
        self,
        *,
        dry_run: bool = True,
        max_assignments: int = 5,
        dispatch_fleet: bool | None = None,
        dispatch_loops: bool | None = None,
        tick_loops: bool = True,
        fetch_loop_gates: bool = False,
    ) -> dict[str, Any]:
        """One PM orchestration cycle; merges new assignments into durable queue.

        When dry_run is False and dispatch_fleet is True (default), delegated
        assignments also open a #644 fleet handoff via handoff_from_pm_assignment.
        When dry_run is False and dispatch_loops is True (default), implement/bugfix
        assignments also start durable #639/#638 feature/bug loops (budget-aware).
        When tick_loops is True (default), syncs existing loop stages onto delegated
        queue rows and completes assignments whose loops reached done.
        """
        ts = _now()
        self._refresh()
        status = self.get_status()
        do_fleet = self.dispatch_fleet if dispatch_fleet is None else bool(dispatch_fleet)
        do_loops = self.dispatch_loops if dispatch_loops is None else bool(dispatch_loops)
        work = self.collect_work(limit=max(max_assignments * 2, 5))
        # #643: pause items labeled driver:human (human owns; no auto-delegate)
        human_paused: list[dict[str, Any]] = []
        try:
            from .collab import filter_work_for_driver

            split = filter_work_for_driver(work, skip_human_driver=True)
            human_paused = list(split.get("paused_human_driver") or [])
            work = list(split.get("assignable") or work)
        except Exception:
            human_paused = []
        new_assignments: list[dict[str, Any]] = []
        blocked: list[str] = []
        fleet_handoffs: list[dict[str, Any]] = []
        loop_dispatches: list[dict[str, Any]] = []

        if status.open_checkpoints > 0:
            report = {
                "status": "paused",
                "reason": "open human checkpoints",
                "pause_kind": "checkpoints",
                "assignments": [],
                "blocked": ["checkpoints"],
                "pm_status": status.to_dict(),
                "timestamp": ts,
                "dry_run": dry_run,
                "queue_size": count_active_queue(self._assignments),
                "marker": f"{MARKER_BEGIN}\n{json.dumps({'status': 'paused', 'ts': ts})}\n{MARKER_END}",
            }
            _ledger_pm(
                "pm_cycle",
                "pause",
                "open human checkpoints",
                risk=status.risk_tolerance,
                metadata={"open_checkpoints": status.open_checkpoints},
            )
            try:
                d = _ensure_pm_dir(self.state_dir)
                (d / LAST_CYCLE_FILE).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            except Exception:
                pass
            return report

        # #660/#634 harden: pause PM when durable budget cannot fund a cycle.
        # risk_tolerance=off / enabled=false only disables AutonomyEngine autopilot —
        # surface rails (what_next, costs feed, live loops) still apply (#785/#787).
        if (
            status.budget_pressure in ("critical", "exhausted")
            or status.would_pause_next_cycle
            or (
                status.budget_remaining_tokens is not None
                and int(status.budget_remaining_tokens) <= 0
            )
        ):
            report = {
                "status": "paused",
                "reason": (
                    f"budget_pressure={status.budget_pressure} "
                    f"remaining={status.budget_remaining_tokens} "
                    f"would_pause={status.would_pause_next_cycle} "
                    f"risk={status.risk_tolerance} enabled={status.enabled}"
                ),
                "pause_kind": "budget",
                "assignments": [],
                "blocked": ["budget"],
                "pm_status": status.to_dict(),
                "timestamp": ts,
                "dry_run": dry_run,
                "queue_size": count_active_queue(self._assignments),
                "marker": f"{MARKER_BEGIN}\n{json.dumps({'status': 'paused', 'kind': 'budget', 'ts': ts})}\n{MARKER_END}",
            }
            _ledger_pm(
                "pm_cycle",
                "pause",
                report["reason"],
                risk=status.risk_tolerance,
                metadata={
                    "budget_pressure": status.budget_pressure,
                    "remaining": status.budget_remaining_tokens,
                },
            )
            try:
                d = _ensure_pm_dir(self.state_dir)
                (d / LAST_CYCLE_FILE).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            except Exception:
                pass
            return report

        budget = status.budget_remaining_tokens
        # #1605: finish crashed dispatches first, so their work is not reassigned.
        reconciled = self.reconcile_pending_dispatches(
            dry_run=dry_run,
            dispatch_fleet=do_fleet,
            dispatch_loops=do_loops,
            budget_remaining=budget,
            risk_tolerance=str(status.risk_tolerance or "off"),
        )
        # #885: after open-checkpoint + budget gates clear, promote proposed
        # high-impact assignments whose #648 checkpoints are approved.
        promotions = self.promote_checkpoint_ready_assignments(
            dry_run=dry_run,
            dispatch_fleet=do_fleet,
            dispatch_loops=do_loops,
            budget_remaining=budget,
        )
        seen = self._existing_work_ids()
        risk_off = str(status.risk_tolerance or "off").lower() in ("off", "")
        for item in work:
            if len(new_assignments) >= max_assignments:
                break
            wid = str(item.get("id") or item.get("number") or item.get("title") or "")
            if wid and wid in seen:
                continue
            asg = assign_work(
                item,
                risk_tolerance=status.risk_tolerance,
                budget_remaining=budget,
                open_checkpoint=not dry_run,
                checkpoint_base_dir=self.checkpoint_base_dir,
            )
            aid = asg["assignment_id"]
            is_blocked = asg["status"] == "blocked"
            auto_dispatch = False
            if not is_blocked and not dry_run:
                needs_cp = bool(asg.get("requires_checkpoint") and asg.get("checkpoint_id"))
                # risk=off: propose only (no autopilot delegate). Checkpoint path also
                # stays proposed until approve. Matches AGENTS.md: off disables engine
                # autopilot, not human/agent explicit Feature/Bug work (#654/#660).
                if risk_off:
                    asg["packet"]["auto_delegate"] = False
                auto_dispatch = not (
                    needs_cp or risk_off or asg["packet"].get("auto_delegate") is False
                )
            if auto_dispatch:
                pm_assignment_event(asg, "dispatch_ok")
                self._set_dispatch_intent(
                    asg, self._surfaces(delegate=True, fleet=do_fleet, loops=do_loops)
                )
            asg["ask_user_question"] = build_assignment_tui(asg)

            # The lock covers insertion too, or another cycle could mistake this
            # in-flight dispatch for a crashed one.
            with self._dispatch_lock(aid) if auto_dispatch else nullcontext():
                try:
                    inserted = self._insert_assignment(asg)
                except BaseException:
                    self._cancel_orphan_checkpoint(asg)
                    raise
                seen.add(str(asg.get("work_id") or ""))
                if not inserted:
                    self._cancel_orphan_checkpoint(asg)
                    continue
                new_assignments.append(asg)
                if is_blocked:
                    blocked.append(aid)
                    continue
                if budget is not None:
                    budget = max(0, int(budget) - int(asg["estimated_tokens"]))
                if not auto_dispatch:
                    continue
                done = self._dispatch_external(asg, budget_remaining=budget)
                if done["row"]["status"] == "blocked":
                    blocked.append(aid)
                if "handoff" in done:
                    fleet_handoffs.append(done["handoff"])
                if "loop_dispatch" in done:
                    loop_dispatches.append(done["loop_dispatch"])

        self._save_queue()

        # #660 deepen: tick existing delegated loops (stage sync + complete-on-done)
        loop_ticks: list[dict[str, Any]] = []
        if tick_loops:
            loop_ticks = self.tick_delegated_loops(
                dry_run=dry_run,
                fetch_gates=bool(fetch_loop_gates and not dry_run),
                limit=max(max_assignments * 2, 10),
                complete_when_done=True,
            )
        new_assignments = [self._memory_row(_row_id(a)) or a for a in new_assignments]

        try:
            d = _ensure_pm_dir(self.state_dir)
            (d / LAST_CYCLE_FILE).write_text(
                json.dumps(
                    {
                        "timestamp": ts,
                        "assignments": new_assignments,
                        "blocked": blocked,
                        "fleet_handoffs": fleet_handoffs,
                        "loop_dispatches": loop_dispatches,
                        "loop_ticks": loop_ticks,
                        "pm_status": status.to_dict(),
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
        except Exception:
            pass

        report = {
            "status": "completed",
            "assignments": new_assignments,
            "blocked": blocked,
            "fleet_handoffs": fleet_handoffs,
            "loop_dispatches": loop_dispatches,
            "loop_ticks": loop_ticks,
            "promotions": promotions,
            "reconciled": reconciled,
            "human_paused": [
                {
                    "id": x.get("id") or x.get("number"),
                    "title": x.get("title"),
                    "driver": "human",
                }
                for x in human_paused
            ],
            "pm_status": self.get_status().to_dict(),
            "work_considered": len(work) + len(human_paused),
            "timestamp": ts,
            "dry_run": dry_run,
            "dispatch_fleet": do_fleet and not dry_run,
            "dispatch_loops": do_loops and not dry_run,
            "tick_loops": bool(tick_loops),
            "queue_size": count_active_queue(self._assignments),
            "marker": f"{MARKER_BEGIN}\n{json.dumps({'status': 'completed', 'n': len(new_assignments), 'fleet': len(fleet_handoffs), 'loops': len(loop_dispatches), 'ticks': len(loop_ticks), 'promotions': len(promotions), 'ts': ts})}\n{MARKER_END}",
        }
        _ledger_pm(
            "pm_cycle",
            "proceed" if not dry_run else "shadow",
            f"cycle completed n={len(new_assignments)} blocked={len(blocked)} fleet={len(fleet_handoffs)} loops={len(loop_dispatches)} ticks={len(loop_ticks)} promotions={len(promotions)}",
            cost=sum(int(a.get("estimated_tokens") or 0) for a in new_assignments),
            risk=status.risk_tolerance,
            metadata={
                "dry_run": dry_run,
                "n": len(new_assignments),
                "n_fleet": len(fleet_handoffs),
                "n_loop_ticks": len(loop_ticks),
                "n_promotions": len(promotions),
            },
        )
        return report

    def run_loop(
        self,
        *,
        max_cycles: int = 3,
        dry_run: bool = True,
        max_assignments: int = 5,
        stop_on_pause: bool = True,
        dispatch_fleet: bool | None = None,
        dispatch_loops: bool | None = None,
    ) -> dict[str, Any]:
        """Multi-cycle orchestrator loop with budget/checkpoint stop conditions."""
        cycles: list[dict[str, Any]] = []
        stopped_reason = "max_cycles"
        for i in range(max(1, max_cycles)):
            rep = self.run_cycle(
                dry_run=dry_run,
                max_assignments=max_assignments,
                dispatch_fleet=dispatch_fleet,
                dispatch_loops=dispatch_loops,
            )
            cycles.append(
                {
                    "cycle": i + 1,
                    "status": rep.get("status"),
                    "n_assignments": len(rep.get("assignments") or []),
                    "blocked": len(rep.get("blocked") or []),
                    "n_fleet": len(rep.get("fleet_handoffs") or []),
                    "n_loops": len(rep.get("loop_dispatches") or []),
                    "queue_size": rep.get("queue_size"),
                }
            )
            if rep.get("status") == "paused" and stop_on_pause:
                kind = str(rep.get("pause_kind") or "checkpoints")
                stopped_reason = (
                    "paused_budget" if kind == "budget" else "paused_checkpoints"
                )
                break
            st = rep.get("pm_status") or {}
            rem = st.get("budget_remaining_tokens")
            if rem is not None and int(rem) <= 0:
                stopped_reason = "budget_exhausted"
                break
            if str(st.get("budget_pressure") or "") in ("critical", "exhausted"):
                stopped_reason = "budget_pressure"
                break
            # no new work
            if not (rep.get("assignments") or []) and not (rep.get("blocked") or []):
                if i > 0:
                    stopped_reason = "idle"
                    break
        out = {
            "status": "completed",
            "cycles": cycles,
            "n_cycles": len(cycles),
            "stopped_reason": stopped_reason,
            "pm_status": self.get_status().to_dict(),
            "queue": self.list_queue(status="all", limit=20),
            "dry_run": dry_run,
            "marker": f"{MARKER_BEGIN}\n{json.dumps({'status': 'loop', 'n': len(cycles), 'stop': stopped_reason})}\n{MARKER_END}",
        }
        _ledger_pm(
            "pm_loop",
            "proceed" if not dry_run else "shadow",
            f"loop stopped={stopped_reason} cycles={len(cycles)}",
            risk=str((out["pm_status"] or {}).get("risk_tolerance") or ""),
            metadata={"stopped_reason": stopped_reason, "n_cycles": len(cycles)},
        )
        return out


def get_pm_status(repo: str | None = None, state_dir: Path | None = None) -> dict[str, Any]:
    return ProjectManager(repo=repo, state_dir=state_dir).get_status().to_dict()


def run_pm_cycle(
    repo: str | None = None,
    dry_run: bool = True,
    max_assignments: int = 5,
    state_dir: Path | None = None,
    dispatch_fleet: bool = True,
    dispatch_loops: bool = True,
    tick_loops: bool = True,
    fetch_loop_gates: bool = False,
    fleet_base_dir: Path | None = None,
    feature_loop_base_dir: Path | None = None,
    bug_loop_base_dir: Path | None = None,
) -> dict[str, Any]:
    return ProjectManager(
        repo=repo,
        state_dir=state_dir,
        fleet_base_dir=fleet_base_dir,
        feature_loop_base_dir=feature_loop_base_dir,
        bug_loop_base_dir=bug_loop_base_dir,
        dispatch_fleet=dispatch_fleet,
        dispatch_loops=dispatch_loops,
    ).run_cycle(
        dry_run=dry_run,
        max_assignments=max_assignments,
        dispatch_fleet=dispatch_fleet,
        dispatch_loops=dispatch_loops,
        tick_loops=tick_loops,
        fetch_loop_gates=fetch_loop_gates,
    )


def tick_pm_loops(
    repo: str | None = None,
    *,
    dry_run: bool = True,
    fetch_gates: bool = False,
    limit: int = 20,
    complete_when_done: bool = True,
    state_dir: Path | None = None,
    feature_loop_base_dir: Path | None = None,
    bug_loop_base_dir: Path | None = None,
) -> dict[str, Any]:
    """Dedicated surface: tick delegated #638/#639 loops without a full PM assign cycle.

    Useful for host loops that only need stage sync / estimate_cost advance / babysit
    gates / complete-on-done after work was already delegated.
    """
    pm = ProjectManager(
        repo=repo,
        state_dir=state_dir,
        feature_loop_base_dir=feature_loop_base_dir,
        bug_loop_base_dir=bug_loop_base_dir,
        dispatch_fleet=False,
        dispatch_loops=False,
    )
    ticks = pm.tick_delegated_loops(
        dry_run=dry_run,
        fetch_gates=fetch_gates,
        limit=limit,
        complete_when_done=complete_when_done,
    )
    completed = sum(1 for t in ticks if t.get("completed_assignment"))
    advanced = sum(1 for t in ticks if t.get("advanced"))
    return {
        "ok": True,
        "dry_run": dry_run,
        "loop_ticks": ticks,
        "n_ticks": len(ticks),
        "n_advanced": advanced,
        "n_completed": completed,
        "queue_size": count_active_queue(pm._assignments),
        "pm_status": pm.get_status().to_dict(),
        "marker": (
            f"{MARKER_BEGIN}\n"
            f'{json.dumps({"status": "tick_loops", "n": len(ticks), "advanced": advanced, "completed": completed})}\n'
            f"{MARKER_END}"
        ),
    }


def run_pm_loop(
    repo: str | None = None,
    dry_run: bool = True,
    max_cycles: int = 3,
    max_assignments: int = 5,
    state_dir: Path | None = None,
    dispatch_fleet: bool = True,
    dispatch_loops: bool = True,
    fleet_base_dir: Path | None = None,
    feature_loop_base_dir: Path | None = None,
    bug_loop_base_dir: Path | None = None,
) -> dict[str, Any]:
    return ProjectManager(
        repo=repo,
        state_dir=state_dir,
        fleet_base_dir=fleet_base_dir,
        feature_loop_base_dir=feature_loop_base_dir,
        bug_loop_base_dir=bug_loop_base_dir,
        dispatch_fleet=dispatch_fleet,
        dispatch_loops=dispatch_loops,
    ).run_loop(
        max_cycles=max_cycles,
        dry_run=dry_run,
        max_assignments=max_assignments,
        dispatch_fleet=dispatch_fleet,
    )


def list_pm_queue(
    repo: str | None = None,
    status: str | None = None,
    limit: int = 50,
    state_dir: Path | None = None,
) -> list[dict[str, Any]]:
    return ProjectManager(repo=repo, state_dir=state_dir).list_queue(status=status, limit=limit)


def complete_pm_assignment(
    assignment_id: str,
    *,
    status: str = "done",
    note: str = "",
    state_dir: Path | None = None,
    repo: str | None = None,
    dispatch_fleet: bool | None = None,
    dispatch_loops: bool | None = None,
) -> dict[str, Any]:
    """Complete or Approve & run (status=run|approve) a PM assignment (#660)."""
    return ProjectManager(repo=repo, state_dir=state_dir).complete_assignment(
        assignment_id,
        status=status,
        note=note,
        dispatch_fleet=dispatch_fleet,
        dispatch_loops=dispatch_loops,
    )


def pm_feed_items(
    *,
    state_dir: Path | None = None,
    repo: str | None = None,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Feed rows for open PM assignments + pause gates (#660)."""
    pm = ProjectManager(repo=repo, state_dir=state_dir)
    items: list[dict[str, Any]] = []
    st = pm.get_status()
    if st.open_checkpoints > 0:
        items.append(
            {
                "id": "pm-pause-checkpoints",
                "item_type": "pm_gate",
                "title": f"PM paused: {st.open_checkpoints} open checkpoint(s)",
                "rank": 8,
                "impact": "high",
                "status": "paused",
                "reason": "Open human checkpoints block PM assign/delegate",
                "prompt_segment": (
                    "Resolve open checkpoints (plate_checkpoint_decide) before "
                    "plate_pm_run_cycle --apply."
                ),
                "ask_user_question": {
                    "question": "PM is paused on open checkpoints — next step?",
                    "options": [
                        {
                            "id": "list_checkpoints",
                            "label": "List open checkpoints",
                            "description": "gh plate checkpoint --list / plate_checkpoint_list",
                        },
                        {
                            "id": "status",
                            "label": "PM status",
                            "description": "gh plate pm --status",
                        },
                    ],
                },
                "source": "pm",
            }
        )
    if st.enabled and st.risk_tolerance not in ("off", "") and (
        st.budget_pressure in ("critical", "exhausted") or st.would_pause_next_cycle
    ):
        items.append(
            {
                "id": "pm-pause-budget",
                "item_type": "pm_gate",
                "title": (
                    f"PM budget gate: pressure={st.budget_pressure} "
                    f"remaining={st.budget_remaining_tokens}"
                ),
                "rank": 7,
                "impact": "critical" if st.budget_pressure == "exhausted" else "high",
                "status": "paused",
                "reason": "Budget rails block unsupervised PM cycles (#634/#660)",
                "prompt_segment": (
                    "Raise .plate token_budget / cost_ceiling or wait for UTC day reset; "
                    "gh plate costs --dashboard."
                ),
                "ask_user_question": {
                    "question": "PM budget pressure high — next step?",
                    "options": [
                        {
                            "id": "dashboard",
                            "label": "Open cost dashboard",
                            "description": "gh plate costs --dashboard",
                        },
                        {
                            "id": "raise_budget",
                            "label": "Raise token_budget in .plate",
                            "description": "Human edits autonomy.token_budget",
                        },
                        {
                            "id": "pause",
                            "label": "Keep autonomy off / pause",
                            "description": "No unsupervised PM cycles",
                        },
                    ],
                },
                "source": "pm",
            }
        )
    for st_name in ("blocked", "proposed", "delegated"):
        for row in pm.list_queue(status=st_name, limit=limit):
            aid = str(row.get("assignment_id") or "")
            items.append(
                {
                    "id": aid,
                    "item_type": "pm_assignment",
                    "title": row.get("work_title") or aid,
                    "rank": 9 if st_name == "blocked" else 17,
                    "impact": "high" if st_name == "blocked" else "medium",
                    "status": st_name,
                    "agent_id": row.get("agent_id"),
                    "work_type": row.get("work_type"),
                    "reason": row.get("rationale") or f"PM assignment {st_name}",
                    "prompt_segment": (
                        f"PM [{st_name}] {row.get('work_title')}: "
                        f"persona={row.get('agent_id')}; "
                        f"plate_pm_complete {aid} when done."
                    ),
                    "ask_user_question": row.get("ask_user_question")
                    or build_assignment_tui(row),
                    "source": "pm_queue",
                    "assignment_id": aid,
                }
            )
    items.sort(key=lambda x: (int(x.get("rank") or 99), str(x.get("title") or "")))
    return items[: max(1, limit)]

"""PM queue concurrency, crash recovery, and dispatch idempotency (#1605)."""

from __future__ import annotations

import json
import multiprocessing
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from plate_core import fleet as fleet_module
from plate_core.checkpoint import create_checkpoint, decide_checkpoint, list_checkpoints
from plate_core.pm import PMStatus, ProjectManager
from plate_core.state_store import CorruptStateError

CRASH_EXIT = 17
TRIALS = 5
WORK = {"id": "issue-42", "number": 42, "title": "Add widget", "type": "feature"}
REAL_HANDOFF = fleet_module.handoff_from_pm_assignment


def _row(aid: str, status: str = "proposed", **extra) -> dict:
    return {
        "assignment_id": aid,
        "status": status,
        "work_id": extra.pop("work_id", f"work-{aid}"),
        "work_title": f"Work {aid}",
        "work_type": extra.pop("work_type", "implement"),
        "agent_id": "dev-cautious",
        "estimated_tokens": 10,
        "packet": extra.pop("packet", {"prompt_segment": "do it"}),
        **extra,
    }


def _status(**extra) -> PMStatus:
    values = {
        "enabled": True,
        "risk_tolerance": "medium",
        "budget_remaining_tokens": 10_000_000,
        "open_checkpoints": 0,
        **extra,
    }
    return PMStatus(**{k: v for k, v in values.items() if k in PMStatus.__dataclass_fields__})


def _manager(root: Path, **extra) -> ProjectManager:
    return ProjectManager(
        repo=None,
        state_dir=root / "pm",
        checkpoint_base_dir=root / "checkpoints",
        fleet_base_dir=root / "fleet",
        feature_loop_base_dir=root / "feature",
        bug_loop_base_dir=root / "bug",
        artifact_base_dir=root / "artifacts",
        budget_base_dir=root / "budget",
        **extra,
    )


def _queue(root: Path) -> dict[str, dict]:
    data = json.loads((root / "pm" / "queue.json").read_text(encoding="utf-8"))
    return {r.get("assignment_id"): r for r in data["assignments"]}


def _write_queue(root: Path, rows: list[dict]) -> None:
    (root / "pm").mkdir(parents=True, exist_ok=True)
    (root / "pm" / "queue.json").write_text(
        json.dumps({"assignments": rows}), encoding="utf-8"
    )


def _handoffs(root: Path) -> list[dict]:
    path = root / "fleet" / "handoffs.json"
    return json.loads(path.read_text(encoding="utf-8"))["handoffs"] if path.exists() else []


def _loops(root: Path) -> list[dict]:
    from plate_core.feature_loop import _load

    return _load(root / "feature")["runs"]


def _run_cycle(pm: ProjectManager, work: list[dict] | None = None, **extra) -> dict:
    with patch.object(pm, "get_status", return_value=_status()), patch.object(
        pm, "collect_work", return_value=[dict(w) for w in (work or [])]
    ):
        return pm.run_cycle(dry_run=False, **extra)


def _child(root: str, action: str, arg: str, barrier, results) -> None:
    os.chdir(root)
    base = Path(root)
    pm = _manager(base)
    if barrier is not None:
        barrier.wait(30)
    if action == "complete":
        out = pm.complete_assignment(arg)
        results.put(out.get("ok"))
    elif action == "approve":
        out = pm.approve_and_run_assignment(arg, budget_remaining=10_000_000)
        results.put(out.get("action"))
    elif action == "cycle":
        results.put(len(_run_cycle(pm, [WORK], tick_loops=False)["assignments"]))
    elif action == "crash_after_handoff":

        def _handoff_then_die(*args, **kwargs):
            REAL_HANDOFF(*args, **kwargs)
            os._exit(CRASH_EXIT)

        fleet_module.handoff_from_pm_assignment = _handoff_then_die
        if arg:
            pm.approve_and_run_assignment(arg, budget_remaining=10_000_000)
        else:
            _run_cycle(pm, [WORK])
    elif action == "crash_before_handoff":
        fleet_module.handoff_from_pm_assignment = lambda *a, **k: os._exit(CRASH_EXIT)
        pm.approve_and_run_assignment(arg, budget_remaining=10_000_000)


def _run_children(root: Path, jobs: list[tuple[str, str]]) -> tuple[list, list[int]]:
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(len(jobs)) if len(jobs) > 1 else None
    results = ctx.Queue()
    procs = [
        ctx.Process(target=_child, args=(str(root), action, arg, barrier, results))
        for action, arg in jobs
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
    codes = [p.exitcode for p in procs]
    out = [results.get(timeout=10) for code in codes if code == 0]
    return out, codes


class _PmCase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        ledger = patch("plate_core.pm._ledger_pm")
        ledger.start()
        self.addCleanup(ledger.stop)

    def _checkpointed(self, aid: str, decision: str) -> dict:
        base = self.root / "checkpoints"
        cp = create_checkpoint(
            title=aid, reason="r", impact="high", action_kind="pm_assign", base_dir=base
        )
        decide_checkpoint(cp["id"], decision, base_dir=base)
        return _row(aid, requires_checkpoint=True, checkpoint_id=cp["id"])


class TestPromotion(_PmCase):
    def test_every_approved_row_is_promoted_once(self):
        _write_queue(
            self.root, [self._checkpointed(f"asg-{n}", "approve") for n in "abc"]
        )
        out = _manager(self.root).promote_checkpoint_ready_assignments(
            dry_run=False, budget_remaining=10**7
        )
        self.assertEqual([r["action"] for r in out], ["promote"] * 3)
        self.assertEqual({r["status"] for r in _queue(self.root).values()}, {"delegated"})
        self.assertEqual(
            {r["fleet_handoff_id"] for r in _queue(self.root).values()},
            {h["handoff_id"] for h in _handoffs(self.root)},
        )
        _manager(self.root).promote_checkpoint_ready_assignments(
            dry_run=False, budget_remaining=10**7
        )
        self.assertEqual(len(_handoffs(self.root)), 3)

    def test_decision_survives_a_later_unrelated_row(self):
        for decision, expected in (
            ("approve", "delegated"),
            ("reject", "blocked"),
            ("cancel", "cancelled"),
        ):
            with self.subTest(decision=decision):
                _write_queue(self.root, [self._checkpointed("asg-a", decision), _row("asg-z")])
                pm = _manager(self.root)
                pm.promote_checkpoint_ready_assignments(
            dry_run=False, budget_remaining=10**7
        )
                self.assertEqual(_queue(self.root)["asg-a"]["status"], expected)
                self.assertEqual(pm.list_queue()[0]["status"], expected)
                self.assertEqual(_queue(self.root)["asg-z"]["status"], "proposed")

    def test_blocked_handoff_blocks_the_promoted_row(self):
        _write_queue(self.root, [self._checkpointed("asg-a", "approve")])
        with patch(
            "plate_core.fleet.handoff_from_pm_assignment",
            return_value={"ok": False, "blocked": True, "error": "budget"},
        ):
            out = _manager(self.root).promote_checkpoint_ready_assignments(dry_run=False)
        self.assertFalse(out[0]["ok"])
        self.assertEqual(_queue(self.root)["asg-a"]["status"], "blocked")


class TestSaveMerges(_PmCase):
    def test_stale_save_keeps_concurrent_completion_and_own_edit(self):
        _write_queue(self.root, [_row("asg-a"), _row("asg-b")])
        stale = _manager(self.root)
        _manager(self.root).complete_assignment("asg-a")
        stale._assignments[1]["packet"]["note"] = "mine"
        stale._save_queue()
        rows = _queue(self.root)
        self.assertEqual(rows["asg-a"]["status"], "done")
        self.assertEqual(rows["asg-b"]["packet"]["note"], "mine")

    def test_edits_to_different_fields_of_one_row_both_survive(self):
        _write_queue(self.root, [_row("asg-a")])
        one, two = _manager(self.root), _manager(self.root)
        one._assignments[0]["packet"]["one"] = 1
        two._assignments[0]["packet"]["two"] = 2
        one._save_queue()
        two._save_queue()
        packet = _queue(self.root)["asg-a"]["packet"]
        self.assertEqual((packet["one"], packet["two"]), (1, 2))

    def test_removed_row_is_not_revived(self):
        for name, act in (
            ("save", lambda pm: pm._save_queue()),
            ("complete", lambda pm: pm.complete_assignment("asg-b")),
            ("approve", lambda pm: pm.approve_and_run_assignment("asg-b", budget_remaining=10**7)),
        ):
            with self.subTest(name):
                _write_queue(self.root, [_row("asg-a"), _row("asg-b")])
                pm = _manager(self.root)
                _write_queue(self.root, [_row("asg-b")])
                act(pm)
                self.assertEqual(list(_queue(self.root)), ["asg-b"])

    def test_rows_without_an_id_are_kept(self):
        anonymous = {"status": "proposed", "work_title": "no id"}
        _write_queue(self.root, [anonymous, _row("asg-a")])
        pm = _manager(self.root)
        pm._assignments[0]["note"] = "edited"
        pm._save_queue()
        pm._save_queue()
        pm.complete_assignment("asg-a")
        rows = json.loads((self.root / "pm" / "queue.json").read_text())["assignments"]
        self.assertEqual(
            [r for r in rows if not r.get("assignment_id")], [{**anonymous, "note": "edited"}]
        )

    def test_prefix_completion_updates_the_row_callers_hold(self):
        _write_queue(self.root, [_row("asg-prefix-1"), _row("asg-other-2")])
        pm = _manager(self.root)
        held = pm._assignments[0]
        _write_queue(
            self.root, [_row("asg-prefix-1"), _row("asg-other-2"), _row("asg-added-3")]
        )
        self.assertTrue(pm.complete_assignment("asg-prefix")["ok"])
        self.assertEqual(len(pm.list_queue()), 3)
        self.assertEqual(held["status"], "done")
        self.assertIs(pm._assignments[0], held)

    def test_row_added_by_another_process_can_be_approved(self):
        _write_queue(self.root, [])
        pm = _manager(self.root)
        _write_queue(self.root, [_row("asg-new")])
        out = pm.approve_and_run_assignment("asg-new", budget_remaining=10**7)
        self.assertEqual(out["action"], "approve_run")

    def test_tick_does_not_undo_concurrent_completion(self):
        _write_queue(self.root, [_row("asg-a"), _row("asg-b")])
        pm = _manager(self.root)
        pm.approve_and_run_assignment("asg-a", budget_remaining=10**7)

        def _complete_then_tick(*args, **kwargs):
            _manager(self.root).complete_assignment("asg-a", status="cancelled")
            _manager(self.root).complete_assignment("asg-b")
            return {"ok": True, "run": {"stage": "implement", "status": "active"}}

        with patch("plate_core.feature_loop.run_feature_loop_tick", _complete_then_tick):
            pm.tick_delegated_loops(dry_run=False)
        rows = _queue(self.root)
        self.assertEqual(rows["asg-a"]["status"], "cancelled")
        self.assertEqual(rows["asg-b"]["status"], "done")

    def test_tick_save_error_is_raised(self):
        _write_queue(self.root, [_row("asg-a")])
        pm = _manager(self.root)
        pm.approve_and_run_assignment("asg-a", budget_remaining=10**7)
        with patch.object(pm, "_save_queue", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                pm.tick_delegated_loops(dry_run=True)

    def test_run_cycle_keeps_concurrent_completion(self):
        _write_queue(self.root, [_row("asg-a")])
        pm = _manager(self.root)

        def _collect(**kwargs):
            _manager(self.root).complete_assignment("asg-a")
            return [dict(WORK)]

        with patch.object(pm, "get_status", return_value=_status()), patch.object(
            pm, "collect_work", side_effect=_collect
        ):
            pm.run_cycle(dry_run=False)
        self.assertEqual(_queue(self.root)["asg-a"]["status"], "done")

    def test_wrong_shape_queue_refuses_later_writes(self):
        pm = _manager(self.root)
        path = self.root / "pm" / "queue.json"
        path.write_text('"not a queue"', encoding="utf-8")
        with self.assertRaises(CorruptStateError):
            pm._save_queue()
        path.unlink()
        with self.assertRaises(CorruptStateError):
            pm._save_queue()
        path.write_text(json.dumps({"assignments": [_row("asg-a")]}), encoding="utf-8")
        self.assertTrue(_manager(self.root).complete_assignment("asg-a")["ok"])


class TestDispatchRecovery(_PmCase):
    def test_crash_after_dispatch_does_not_redispatch(self):
        first = _manager(self.root)
        with patch.object(first, "_save_queue", side_effect=OSError("crash")):
            with self.assertRaises(OSError):
                _run_cycle(first, [WORK])
        self.assertEqual(len(_handoffs(self.root)), 1)
        _run_cycle(_manager(self.root), [WORK])
        self.assertEqual(len(_handoffs(self.root)), 1)
        self.assertEqual(len(_loops(self.root)), 1)

    def test_intent_is_on_disk_before_external_call(self):
        seen = []

        def _spy(assignment, **kwargs):
            seen.append(_queue(self.root)[assignment["assignment_id"]])
            return REAL_HANDOFF(assignment, **kwargs)

        with patch("plate_core.fleet.handoff_from_pm_assignment", _spy):
            _run_cycle(_manager(self.root), [WORK])
            _write_queue(self.root, [_row("asg-a")])
            _manager(self.root).approve_and_run_assignment("asg-a", budget_remaining=10**7)
        self.assertEqual([r["dispatch_state"] for r in seen], ["pending", "pending"])
        self.assertTrue(all(r["dispatch_id"] for r in seen))

    def test_unrecorded_dispatch_is_found_not_repeated(self):
        _write_queue(self.root, [_row("asg-a")])
        pm = _manager(self.root)
        with patch.object(pm, "_record_dispatch", side_effect=OSError("crash")):
            with self.assertRaises(OSError):
                pm.approve_and_run_assignment("asg-a", budget_remaining=10**7)
        self.assertEqual((len(_handoffs(self.root)), len(_loops(self.root))), (1, 1))
        out = _manager(self.root).approve_and_run_assignment("asg-a", budget_remaining=10**7)
        self.assertEqual(out["action"], "reconciled")
        self.assertEqual((len(_handoffs(self.root)), len(_loops(self.root))), (1, 1))
        row = _queue(self.root)["asg-a"]
        self.assertEqual(row["fleet_handoff_id"], _handoffs(self.root)[0]["handoff_id"])
        self.assertEqual(row["loop_run_id"], _loops(self.root)[0]["id"])
        self.assertEqual(row["dispatch_state"], "complete")

    def test_intent_without_state_or_ids_is_recovered(self):
        _write_queue(self.root, [_row("asg-a", "delegated", dispatch_id="d-1")])
        _run_cycle(_manager(self.root), tick_loops=False)
        row = _queue(self.root)["asg-a"]
        self.assertTrue(row["fleet_handoff_id"] and row["loop_run_id"])
        _run_cycle(_manager(self.root), tick_loops=False)
        self.assertEqual((len(_handoffs(self.root)), len(_loops(self.root))), (1, 1))

    def test_unreadable_loop_store_stays_pending_instead_of_redispatching(self):
        _write_queue(
            self.root,
            [_row("asg-a", "delegated", dispatch_id="d-1", dispatch_state="pending")],
        )
        with patch(
            "plate_core.pm.find_dispatched_loop", side_effect=CorruptStateError("torn")
        ), patch("plate_core.pm.dispatch_loop_from_assignment") as start:
            out = _manager(self.root).reconcile_pending_dispatches(dry_run=False)
        start.assert_not_called()
        self.assertFalse(out[0]["ok"])
        self.assertEqual(_queue(self.root)["asg-a"]["dispatch_state"], "pending")

    def test_design_dispatch_is_found_and_torn_proposals_fail_closed(self):
        _write_queue(self.root, [_row("asg-a", work_type="design")])
        pm = _manager(self.root)
        with patch.object(pm, "_record_dispatch", side_effect=OSError("crash")):
            with self.assertRaises(OSError):
                pm.approve_and_run_assignment("asg-a", budget_remaining=10**7)
        (proposal,) = (self.root / "artifacts").glob("*.json")
        content = proposal.read_text(encoding="utf-8")

        proposal.write_text(content[:20], encoding="utf-8")
        out = _manager(self.root).reconcile_pending_dispatches(dry_run=False)
        self.assertFalse(out[0]["ok"])
        self.assertEqual(_queue(self.root)["asg-a"]["dispatch_state"], "pending")

        proposal.write_text(content, encoding="utf-8")
        _manager(self.root).reconcile_pending_dispatches(dry_run=False)
        row = _queue(self.root)["asg-a"]
        self.assertEqual(row["loop_run_id"], json.loads(content)["id"])
        self.assertEqual(row["dispatch_state"], "complete")
        self.assertEqual(len(list((self.root / "artifacts").glob("*.json"))), 1)

    def test_risk_off_holds_unapproved_pending_dispatch(self):
        _write_queue(self.root, [_row("asg-a", "delegated", dispatch_id="d-1")])
        out = _manager(self.root).reconcile_pending_dispatches(
            dry_run=False, risk_tolerance="off"
        )
        self.assertEqual(out[0]["action"], "hold")
        self.assertEqual(_handoffs(self.root), [])

    def test_status_changed_during_dispatch_is_preserved(self):
        for status in ("done", "cancelled"):
            with self.subTest(status=status):
                _write_queue(self.root, [_row("asg-a")])

                def _finish_meanwhile(assignment, **kwargs):
                    _manager(self.root).complete_assignment("asg-a", status=status)
                    return REAL_HANDOFF(assignment, **kwargs)

                with patch("plate_core.fleet.handoff_from_pm_assignment", _finish_meanwhile):
                    out = _manager(self.root).approve_and_run_assignment(
                        "asg-a", budget_remaining=10**7
                    )
                row = _queue(self.root)["asg-a"]
                self.assertEqual(row["status"], status)
                self.assertTrue(row["fleet_handoff_id"])
                self.assertIn("superseded", out)

    def test_failed_delegation_can_be_retried(self):
        _write_queue(self.root, [_row("asg-a")])
        pm = _manager(self.root)
        with patch(
            "plate_core.baseline_catalog.delegate_to_agent", side_effect=RuntimeError("no agent")
        ):
            out = pm.approve_and_run_assignment("asg-a", budget_remaining=10**7)
        self.assertFalse(out["ok"])
        row = _queue(self.root)["asg-a"]
        self.assertEqual((row["status"], row["dispatch_state"]), ("proposed", "failed"))
        self.assertEqual(_handoffs(self.root), [])

        self.assertTrue(pm.approve_and_run_assignment("asg-a", budget_remaining=10**7)["ok"])
        row = _queue(self.root)["asg-a"]
        self.assertEqual((row["status"], row["dispatch_state"]), ("delegated", "complete"))
        self.assertNotIn("delegation_error", row["packet"])
        self.assertEqual((len(_handoffs(self.root)), len(_loops(self.root))), (1, 1))

    def test_interrupted_retry_does_not_adopt_the_work_it_replaces(self):
        from plate_core.feature_loop import cancel_feature_loop

        _write_queue(self.root, [_row("asg-a")])
        pm = _manager(self.root)
        pm.approve_and_run_assignment("asg-a", budget_remaining=10**7)
        old = _queue(self.root)["asg-a"]["loop_run_id"]
        cancel_feature_loop(old, base_dir=self.root / "feature")
        pm._assignments[0]["status"] = "blocked"
        pm._save_queue()
        with patch("plate_core.feature_loop.start_feature_loop", side_effect=TimeoutError):
            pm.approve_and_run_assignment("asg-a", budget_remaining=10**7)
        self.assertEqual(_queue(self.root)["asg-a"]["dispatch_state"], "pending")

        _run_cycle(_manager(self.root), tick_loops=False)
        row = _queue(self.root)["asg-a"]
        self.assertEqual(row["dispatch_state"], "complete")
        self.assertNotEqual(row["loop_run_id"], old)
        self.assertEqual((len(_handoffs(self.root)), len(_loops(self.root))), (1, 2))

    def test_work_claimed_by_another_cycle_leaves_no_checkpoint(self):
        pm = _manager(self.root)
        item = {**WORK, "impact": "high"}
        real = pm._insert_assignment

        def _lose_race(asg):
            _write_queue(self.root, [_row("asg-winner", work_id=asg["work_id"])])
            return real(asg)

        with patch.object(pm, "_insert_assignment", _lose_race):
            out = _run_cycle(pm, [item])
        self.assertEqual(out["assignments"], [])
        self.assertEqual(list(_queue(self.root)), ["asg-winner"])
        checkpoints = list_checkpoints(status=None, base_dir=self.root / "checkpoints")
        self.assertEqual([c["status"] for c in checkpoints], ["cancelled"])


class TestAcrossProcesses(_PmCase):
    def _fresh_root(self, name: str) -> Path:
        root = self.root / name
        root.mkdir()
        return root

    def test_concurrent_completions_all_survive(self):
        ids = [f"asg-{n}" for n in range(4)]
        for trial in range(TRIALS):
            root = self._fresh_root(str(trial))
            _write_queue(root, [_row(a) for a in ids])
            out, codes = _run_children(root, [("complete", a) for a in ids])
            self.assertEqual((out, codes), ([True] * 4, [0] * 4))
            self.assertEqual({r["status"] for r in _queue(root).values()}, {"done"})

    def test_concurrent_approvals_dispatch_once(self):
        for trial in range(TRIALS):
            root = self._fresh_root(str(trial))
            _write_queue(root, [_row("asg-a")])
            out, codes = _run_children(root, [("approve", "asg-a")] * 3)
            self.assertEqual(codes, [0] * 3)
            self.assertEqual(sorted(out), ["already_delegated"] * 2 + ["approve_run"])
            self.assertEqual((len(_handoffs(root)), len(_loops(root))), (1, 1))

    def test_concurrent_cycles_assign_work_once(self):
        for trial in range(TRIALS):
            root = self._fresh_root(str(trial))
            out, codes = _run_children(root, [("cycle", "")] * 3)
            self.assertEqual((sorted(out), codes), ([0, 0, 1], [0] * 3))
            self.assertEqual(len(_queue(root)), 1)
            self.assertEqual((len(_handoffs(root)), len(_loops(root))), (1, 1))

    def test_killed_process_is_recovered_without_duplicate(self):
        for name, action, arg, before in (
            ("approve-after", "crash_after_handoff", "asg-a", 1),
            ("approve-before", "crash_before_handoff", "asg-a", 0),
            ("cycle-after", "crash_after_handoff", "", 1),
        ):
            with self.subTest(name):
                root = self._fresh_root(name)
                _write_queue(root, [_row("asg-a")] if arg else [])
                _, codes = _run_children(root, [(action, arg)])
                self.assertEqual(codes, [CRASH_EXIT])
                self.assertEqual(len(_handoffs(root)), before)
                for _ in range(2):
                    _run_cycle(_manager(root), [] if arg else [WORK], tick_loops=False)
                (row,) = _queue(root).values()
                self.assertEqual((len(_handoffs(root)), len(_loops(root))), (1, 1))
                self.assertEqual(row["fleet_handoff_id"], _handoffs(root)[0]["handoff_id"])
                self.assertEqual(row["dispatch_state"], "complete")


if __name__ == "__main__":
    unittest.main()

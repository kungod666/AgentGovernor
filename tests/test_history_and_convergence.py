"""Tests for WAL history compaction, crash recovery, and monotonic convergence."""

from pathlib import Path
import json
import os
import shlex
import shutil
import subprocess
import sys
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import history as hist


def py_cmd(code: str) -> str:
    args = [sys.executable, "-c", code]
    return subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)


PASS = py_cmd("print('OK')")
FAIL = py_cmd("raise SystemExit(1)")


class HistoryAndConvergenceTests(unittest.TestCase):
    def setUp(self):
        self.workspace = ROOT / f"gov-hist-test-{uuid.uuid4().hex}"
        self.workspace.mkdir()
        self.addCleanup(shutil.rmtree, self.workspace)
        self.state_dir = self.workspace / ".agents" / "task_state"
        self.flag = self.workspace / "flag.txt"
        self.flag.write_text("A", encoding="utf-8")

    def cli(self, *args, ok=True, raw=False):
        cmd = [sys.executable, str(ROOT / "governor.py"), "--workspace", str(self.workspace), *args]
        res = subprocess.run(cmd, capture_output=True, encoding="utf-8", timeout=30)
        if ok:
            self.assertEqual(res.returncode, 0, res.stderr)
            return res.stdout if raw else json.loads(res.stdout)
        self.assertNotEqual(res.returncode, 0, res.stdout)
        return res.stderr

    def read_state(self):
        return json.loads((self.state_dir / "state.json").read_text(encoding="utf-8"))

    def plan_approve(self, summary="方案"):
        p = self.cli("set-plan", "--summary", summary, "--decision", f"决策-{summary}")
        return self.cli("plan-review", "--plan-version", str(p["plan_version"]), "--verdict", "approve")

    def exec_and_verify(self, *claimed):
        st = self.read_state()
        args = [
            "record-exec",
            "--plan-version", str(st["plan"]["version"]),
            "--previous-execution-id", str(st["execution"]["execution_id"]),
            "--summary", "实现",
            "--file", "flag.txt",
        ]
        for cid in claimed:
            args.extend(["--claimed-fixed", cid])
        rec = self.cli(*args)
        return self.cli("verify", "--execution-id", str(rec["execution_id"]))

    def test_oscillating_commands_do_not_reset_stagnation(self):
        cmd_a = py_cmd("from pathlib import Path; raise SystemExit(0 if Path('flag.txt').read_text() == 'A' else 1)")
        cmd_b = py_cmd("from pathlib import Path; raise SystemExit(0 if Path('flag.txt').read_text() == 'B' else 1)")
        self.cli("init", "--title", "振荡测试", "--request", "修复AB", "--verify-cmd", cmd_a, "--verify-cmd", cmd_b)
        self.plan_approve("初版")

        # Round 1: A passes (baseline).
        self.exec_and_verify()
        r1 = self.cli("review", "--execution-id", "1", "--verdict", "reject")
        self.assertEqual((r1["stagnant_rounds"], r1["phase"]), (0, "IMPLEMENTING"))

        # Round 2: B passes for the FIRST time -> real monotonic progress!
        self.flag.write_text("B", encoding="utf-8")
        self.exec_and_verify()
        r2 = self.cli("review", "--execution-id", "2", "--verdict", "reject")
        self.assertEqual((r2["stagnant_rounds"], r2["phase"]), (0, "IMPLEMENTING"))

        # Round 3: Oscillate back to A (already seen passing) -> stagnant 1!
        self.flag.write_text("A", encoding="utf-8")
        self.exec_and_verify()
        r3 = self.cli("review", "--execution-id", "3", "--verdict", "reject")
        self.assertEqual((r3["stagnant_rounds"], r3["phase"]), (1, "IMPLEMENTING"))

        # Round 4: Oscillate back to B (already seen passing) -> stagnant 2 -> REPLANNING!
        self.flag.write_text("B", encoding="utf-8")
        self.exec_and_verify()
        r4 = self.cli("review", "--execution-id", "4", "--verdict", "reject")
        self.assertEqual((r4["stagnant_rounds"], r4["phase"]), (0, "REPLANNING"))

    def test_reopen_same_issue_oscillation_does_not_reset_stagnation(self):
        self.cli("init", "--title", "重开振荡", "--request", "需求", "--verify-cmd", FAIL)
        self.plan_approve()
        self.exec_and_verify()
        self.cli("review", "--execution-id", "1", "--verdict", "reject", "--issue", "核心缺陷")

        # Round 2: Resolve ISS-001 for the first time -> genuine progress.
        self.exec_and_verify("ISS-001")
        r2 = self.cli("review", "--execution-id", "2", "--verdict", "reject", "--resolve", "ISS-001")
        self.assertEqual(r2["stagnant_rounds"], 0)

        # Round 3: Reopen ISS-001 -> stagnant 1.
        self.exec_and_verify()
        r3 = self.cli("review", "--execution-id", "3", "--verdict", "reject", "--reopen", "ISS-001")
        self.assertEqual(r3["stagnant_rounds"], 1)

        # Round 4: Resolve the SAME ISS-001 again -> NOT first-time resolution -> stagnant 2 -> REPLANNING!
        self.exec_and_verify("ISS-001")
        r4 = self.cli("review", "--execution-id", "4", "--verdict", "reject", "--resolve", "ISS-001")
        self.assertEqual(r4["phase"], "REPLANNING")

    def test_compaction_non_colliding_ids_and_reopen_from_cold_archive(self):
        self.cli("init", "--title", "归档测试", "--request", "需求", "--verify-cmd", PASS, "--max-rounds", "10", "--max-dispatches", "30")
        self.plan_approve("方案1")
        self.exec_and_verify()
        # Open 10 substantive issues in round 1.
        args = ["review", "--execution-id", "1", "--verdict", "reject"]
        for i in range(1, 11):
            args.extend(["--issue", f"缺陷-{i}"])
        self.cli(*args)

        # Resolve all 10 issues across execution 2, but keep 1 new issue open so we stay in IMPLEMENTING.
        self.exec_and_verify(*[f"ISS-{i:03d}" for i in range(1, 11)])
        resolve_args = ["review", "--execution-id", "2", "--verdict", "reject", "--issue", "遗留缺陷-11"]
        for i in range(1, 11):
            resolve_args.extend(["--resolve", f"ISS-{i:03d}"])
        self.cli(*resolve_args)

        state = self.read_state()
        # Auto-compaction keeps at most 8 closed issues in hot state; ISS-001 & ISS-002 should be archived!
        hot_ids = {issue["id"] for issue in state["issues"]}
        self.assertNotIn("ISS-001", hot_ids)
        self.assertNotIn("ISS-002", hot_ids)
        self.assertIn("ISS-011", hot_ids)
        self.assertEqual(state["next_issue_seq"], 12)

        # Verify next new issue gets ISS-012 (never collides) AND reopening archived ISS-001 works!
        self.exec_and_verify("ISS-011")
        self.cli("review", "--execution-id", "3", "--verdict", "reject", "--reopen", "ISS-001", "--issue", "新缺陷-12")
        state_after = self.read_state()
        by_id = {issue["id"]: issue for issue in state_after["issues"]}
        self.assertIn("ISS-001", by_id)
        self.assertEqual(by_id["ISS-001"]["status"], "open")
        self.assertIn("ISS-012", by_id)

        # History query finds archived issue entries cleanly.
        records = self.cli("history", "--event", "archive:issue", "--issue-id", "ISS-001")
        self.assertGreaterEqual(len(records), 1)

    def test_wal_crash_recovery_truncates_uncommitted_tail(self):
        self.cli("init", "--title", "崩溃恢复", "--request", "需求", "--verify-cmd", PASS)
        st = self.read_state()
        committed_seq = st["history_seq"]
        hpath = self.state_dir / hist.HISTORY_FILE
        # Simulate crash: uncommitted seq + corrupted trailing line.
        with hpath.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"run_id": st["run_id"], "seq": committed_seq + 1, "event": "crashed"}) + "\n")
            fh.write("{corrupted json\n")

        self.cli("set-plan", "--summary", "恢复后方案")
        records = self.cli("history", "--limit", "50")
        events = [r["event"] for r in records]
        self.assertNotIn("crashed", events)
        self.assertIn("set-plan", events)
        self.assertEqual([r["seq"] for r in records], list(range(1, len(records) + 1)))

    def test_superseded_plan_archived_and_max_dispatches_stop_reason(self):
        self.cli("init", "--title", "派单上限", "--request", "需求", "--verify-cmd", FAIL, "--max-dispatches", "3")
        p1 = self.cli("set-plan", "--summary", "方案一", "--decision", "架构A")  # dispatch 1
        self.cli("plan-review", "--plan-version", str(p1["plan_version"]), "--verdict", "veto", "--reason", "不合适")
        p2 = self.cli("set-plan", "--summary", "方案二", "--decision", "架构B")  # dispatch 2
        self.cli("plan-review", "--plan-version", str(p2["plan_version"]), "--verdict", "approve", "--resolve", "ISS-001")
        self.exec_and_verify()  # dispatch 3
        r = self.cli("review", "--execution-id", "1", "--verdict", "reject")
        self.assertEqual(r["phase"], "ESCALATED_HUMAN_OR_CLAUDE")
        self.assertEqual(r["stop_reason"], "max_dispatches_reached")

        st = self.read_state()
        self.assertEqual(len(st["compacted_context"]["plan_history"]), 1)
        self.assertIn("方案一", st["compacted_context"]["plan_history"][0])
        archived_plans = self.cli("history", "--event", "archive:plan")
        self.assertEqual(len(archived_plans), 1)
        self.assertEqual(archived_plans[0]["payload"]["summary"], "方案一")


if __name__ == "__main__":
    unittest.main()

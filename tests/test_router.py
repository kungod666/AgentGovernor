"""Unit tests for static-analysis + runtime-evidence Sol/Astra router."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import router


class RouterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = ROOT / f"gov-router-test-{uuid.uuid4().hex}"
        self.tmp.mkdir()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.ws = self.tmp / "repo"
        self.ws.mkdir()
        self.now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        self.now_ts = self.now.timestamp()

    def base_state(self, *, request="普通任务", review_round=0, stagnant=0, vetoes=0, failed=False, open_issues=0):
        evidence = [{"passed": not failed}] if failed else []
        issues = [
            {"id": f"ISS-{i:03d}", "severity": "substantive", "status": "open", "target": "code"}
            for i in range(1, open_issues + 1)
        ]
        return {
            "review_round": review_round,
            "stagnant_rounds": stagnant,
            "goal": {"raw_request": request, "verify_commands": ["pytest"]},
            "plan": {"version": 1, "summary": "方案", "veto_count": vetoes},
            "execution": {"changed_files": []},
            "evidence": evidence,
            "issues": issues,
        }

    def test_prose_keywords_do_not_trigger_false_positive_escalation(self):
        # Mentioning "登录/权限/安全/并发" in prose for a simple tested file MUST stay L1_SIMPLE (Sol medium)!
        (self.ws / "ui_text.py").write_text("LABEL = '请先登录并检查安全权限'\n", encoding="utf-8")
        (self.ws / "test_ui_text.py").write_text("import ui_text\nassert ui_text.LABEL\n", encoding="utf-8")
        d = router.decide_route(
            self.base_state(request="修改登录按钮的安全权限提示文案"),
            workspace=self.ws,
            target_files=["ui_text.py"],
            force_quota_pct=85.0,
            now_ts=self.now_ts,
        )
        self.assertEqual(d["static_score"], 0)
        self.assertEqual(d["escalation_level"], 0)
        self.assertEqual(d["tier"], "L1_SIMPLE")
        self.assertEqual(d["implementer"], {"model": "gpt-6.2-sol", "effort": "medium"})
        self.assertTrue(d["static_metrics"]["has_matching_tests"])

    def test_objective_ast_complexity_blast_radius_and_missing_tests_promote_astra(self):
        # High cyclomatic complexity (>= 18 -> +2), imported by 3 callers (+1), no test file (+1) => static_score 4 -> Astra high!
        branches = "\n".join(f"    if x == {i}: return {i}" for i in range(19))
        (self.ws / "core_engine.py").write_text(f"def dispatch(x):\n{branches}\n    return -1\n", encoding="utf-8")
        for idx in range(3):
            (self.ws / f"caller_{idx}.py").write_text("import core_engine\n", encoding="utf-8")

        d = router.decide_route(
            self.base_state(request="优化分发逻辑"),
            workspace=self.ws,
            target_files=["core_engine.py"],
            force_quota_pct=85.0,
            now_ts=self.now_ts,
        )
        self.assertGreaterEqual(d["static_metrics"]["max_cyclomatic"], 18)
        self.assertEqual(d["static_metrics"]["blast_radius_files"], 3)
        self.assertFalse(d["static_metrics"]["has_matching_tests"])
        self.assertGreaterEqual(d["static_score"], 4)
        self.assertEqual(d["tier"], "L4_CRITICAL")
        self.assertEqual(d["implementer"], {"model": "gpt-6.3-astra", "effort": "high"})

    def test_runtime_evidence_adaptive_escalation_ladder(self):
        # Simple file starts on Sol medium; real failures adaptively escalate Sol high -> Astra high -> Astra xhigh!
        (self.ws / "helper.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.ws / "test_helper.py").write_text("import helper\n", encoding="utf-8")

        e0 = router.decide_route(self.base_state(), workspace=self.ws, target_files=["helper.py"], force_quota_pct=85.0, now_ts=self.now_ts)
        self.assertEqual(e0["implementer"], {"model": "gpt-6.2-sol", "effort": "medium"})

        e1 = router.decide_route(self.base_state(failed=True, open_issues=1), workspace=self.ws, target_files=["helper.py"], force_quota_pct=85.0, now_ts=self.now_ts)
        self.assertEqual(e1["escalation_level"], 1)
        self.assertEqual(e1["implementer"], {"model": "gpt-6.2-sol", "effort": "high"})

        e2 = router.decide_route(self.base_state(review_round=2, stagnant=1, failed=True), workspace=self.ws, target_files=["helper.py"], force_quota_pct=85.0, now_ts=self.now_ts)
        self.assertEqual(e2["escalation_level"], 2)
        self.assertEqual(e2["implementer"], {"model": "gpt-6.3-astra", "effort": "high"})

        e3 = router.decide_route(self.base_state(review_round=3, failed=True), workspace=self.ws, target_files=["helper.py"], force_quota_pct=85.0, now_ts=self.now_ts)
        self.assertEqual(e3["escalation_level"], 3)
        self.assertEqual(e3["implementer"], {"model": "gpt-6.3-astra", "effort": "xhigh"})

    def test_quota_boundaries_override_escalation(self):
        low = router.decide_route(
            self.base_state(review_round=3, failed=True),
            risk_tags=["concurrency"],
            force_quota_pct=25.0,
            now_ts=self.now_ts,
        )
        self.assertEqual(low["quota"]["status"], "low")
        self.assertTrue(low["degraded"])
        self.assertFalse(low["allow_parallel_worktree"])
        self.assertEqual(low["implementer"], {"model": "gpt-6.2-sol", "effort": "low"})

        crit = router.decide_route(self.base_state(), force_quota_pct=15.0, now_ts=self.now_ts)
        self.assertEqual(crit["quota"]["status"], "critical")
        self.assertFalse(crit["allow_codex"])
        self.assertEqual(crit["implementer"]["model"], "gemini-hub-fallback")

    def test_stale_quotas_json_rejected_and_falls_back_to_fresh_rollout(self):
        qfile = self.tmp / "quotas.json"
        qfile.write_text(json.dumps({
            "executor": {
                "remaining_pct": 16.0,
                "synced_at": (self.now - timedelta(days=14)).isoformat().replace("+00:00", "Z"),
                "resets_at": (self.now - timedelta(days=13)).isoformat().replace("+00:00", "Z"),
            }
        }), encoding="utf-8")

        sdir = self.tmp / "sessions"
        sdir.mkdir()
        rollout = sdir / "rollout-fresh.jsonl"
        rollout.write_text(json.dumps({
            "timestamp": (self.now - timedelta(minutes=2)).isoformat().replace("+00:00", "Z"),
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "rate_limits": {
                    "primary": {"used_percent": 20.0, "window_minutes": 300, "resets_at": (self.now + timedelta(hours=4)).timestamp()},
                    "secondary": {"used_percent": 45.0, "window_minutes": 10080, "resets_at": (self.now + timedelta(days=5)).timestamp()},
                },
            },
        }) + "\n", encoding="utf-8")

        decision = router.decide_route(
            self.base_state(),
            quotas_path=qfile,
            codex_sessions_dir=sdir,
            now_ts=self.now_ts,
        )
        self.assertEqual(decision["quota"]["source"], "codex_rollout")
        self.assertEqual(decision["quota"]["remaining_pct"], 55.0)
        self.assertEqual(decision["quota"]["status"], "healthy")

    def test_governor_route_cli_with_target_file_persists_static_metrics(self):
        branches = "\n".join(f"    if x == {i}: return {i}" for i in range(12))
        (self.ws / "worker.py").write_text(f"def run(x):\n{branches}\n    return 0\n", encoding="utf-8")
        cmd = [sys.executable, str(ROOT / "governor.py"), "--workspace", str(self.ws)]
        subprocess.run([*cmd, "init", "--title", "静态路由", "--request", "修复 worker", "--verify-cmd", "echo ok"], check=True, capture_output=True)
        res = subprocess.run(
            [*cmd, "route", "--target-file", "worker.py", "--risk-tag", "concurrency", "--quota-pct", "80"],
            check=True, capture_output=True, encoding="utf-8",
        )
        out = json.loads(res.stdout)
        self.assertGreaterEqual(out["routing"]["static_metrics"]["max_cyclomatic"], 12)
        self.assertFalse(out["routing"]["static_metrics"]["has_matching_tests"])
        self.assertEqual(out["routing"]["implementer"]["model"], "gpt-6.3-astra")


if __name__ == "__main__":
    unittest.main()

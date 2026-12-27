"""End-to-end CLI and fingerprint tests for Governor."""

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
from governor import compute_workspace_fingerprint


def python_command(code):
    args = [sys.executable, "-c", code]
    return subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)


PASS = python_command("print('OK')")
FAIL = python_command("raise SystemExit(7)")


class GovernorTests(unittest.TestCase):
    def setUp(self):
        self.workspace = ROOT / f"governor-test-{uuid.uuid4().hex}"
        # Python 3.13+ mkdtemp uses a restrictive Windows ACL; inherit the
        # workspace ACL instead so sandboxed child processes can write here.
        self.workspace.mkdir()
        self.addCleanup(shutil.rmtree, self.workspace)
        self.state_dir = self.workspace / ".agents" / "task_state"
        self.options = ["--workspace", str(self.workspace)]
        self.source = self.workspace / "source.txt"
        self.source.write_text("original", encoding="utf-8")

    def command(self, *args):
        return [sys.executable, str(ROOT / "governor.py"), *self.options, *args]

    def cli(self, *args, ok=True, raw=False):
        result = subprocess.run(self.command(*args), capture_output=True, encoding="utf-8", timeout=30)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout if raw else json.loads(result.stdout)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        return result.stderr

    def read_state(self):
        return json.loads((self.state_dir / "state.json").read_text(encoding="utf-8"))

    def snapshots(self):
        return [(self.state_dir / name).read_bytes() for name in ("state.json", "TASK_STATE.md")]

    def reject_unchanged(self, *args):
        before = self.snapshots()
        error = self.cli(*args, ok=False)
        self.assertEqual(self.snapshots(), before)
        return error

    def init(self, *commands, extra=()):
        args = ["init", "--title", "测试任务", "--request", "原始需求", "--constraint", "纯标准库",
                "--non-goal", "不要外部修改"]
        for command in commands or (PASS,):
            args.extend(["--verify-cmd", command])
        return self.cli(*args, *extra)

    def plan(self, *resolve, summary="方案摘要"):
        proposed = self.cli("set-plan", "--summary", summary, "--decision", "方案决策")
        args = ["plan-review", "--verdict", "approve", "--plan-version", str(proposed["plan_version"])]
        for issue in resolve:
            args.extend(["--resolve", issue])
        return self.cli(*args)

    def record_args(self, *args):
        state = self.read_state()
        return ("record-exec", "--plan-version", str(state["plan"]["version"]),
                "--previous-execution-id", str(state["execution"]["execution_id"]), *args)

    def review_args(self, *args):
        execution_id = self.read_state()["execution"]["execution_id"]
        return ("review", "--execution-id", str(execution_id), *args)

    def review(self, *args):
        return self.cli(*self.review_args(*args))

    def execute(self, *claimed):
        args = list(self.record_args("--summary", "实施摘要", "--file", "source.txt", "--thread-id", "SOL-THREAD"))
        for issue in claimed:
            args.extend(["--claimed-fixed", issue])
        record = self.cli(*args)
        return self.cli("verify", "--execution-id", str(record["execution_id"]))

    def setup_review(self, *commands, extra=()):
        self.init(*commands, extra=extra)
        self.plan()
        return self.execute()

    def test_full_workflow_and_markdown_rebuild(self):
        self.assertEqual(self.init()["phase"], "PLANNING")
        self.assertEqual(self.plan()["phase"], "IMPLEMENTING")
        markdown = self.state_dir / "TASK_STATE.md"
        markdown.write_text("手工污染", encoding="utf-8")
        evidence = self.execute()
        self.assertTrue(evidence["passed"])
        self.assertEqual(evidence["phase"], "CODE_REVIEW")
        self.assertEqual(self.cli("review", "--execution-id", "1", "--verdict", "pass")["phase"], "DONE")
        state = self.read_state()
        self.assertEqual(state["execution"]["plan_version"], 1)
        self.assertEqual(state["execution"]["workspace_fingerprint"], evidence["workspace_fingerprint"])
        self.assertEqual(len(state["evidence"]), 1)
        self.assertEqual(state["evidence"][0]["results"][0]["exit_code"], 0)
        self.assertEqual(state["evidence"][0]["results"][0]["output_excerpt"].strip(), "OK")
        headings = [line for line in markdown.read_text(encoding="utf-8").splitlines() if line.startswith("## ")]
        self.assertEqual(headings, ["## 1. 任务目标", "## 2. 当前方案", "## 3. 执行状态",
                                    "## 4. 问题清单", "## 5. 验证证据", "## 6. 决策记录"])
        self.assertNotIn("手工污染", markdown.read_text(encoding="utf-8"))
        before = self.snapshots()
        self.assertTrue(self.cli("status")["evidence_valid"])
        self.assertEqual(self.snapshots(), before)
        self.reject_unchanged(*self.review_args("--verdict", "pass"))

    def test_veto_has_priority_and_cumulative_limit(self):
        self.setup_review()
        for number in range(1, 4):
            result = self.review("--verdict", "pass", "--veto-plan", "--reason", "架构缺陷")
            self.assertEqual(result["plan_veto_count"], number)
            self.assertEqual(result["phase"], "REPLANNING" if number < 3 else "ESCALATED_HUMAN_OR_CLAUDE")
            self.assertEqual(self.read_state()["plan"]["status"], "vetoed")
            if number < 3:
                self.plan(f"ISS-{number:03d}")
                self.execute()

    def test_plan_challenge_issues_and_veto_limit(self):
        self.init(extra=("--plan-veto-limit", "2"))
        self.cli("set-plan", "--summary", "初稿")
        self.reject_unchanged("plan-review", "--plan-version", "1", "--verdict", "veto")
        self.assertEqual(self.cli("plan-review", "--plan-version", "1", "--verdict", "veto", "--reason", "缺少验证方案")["phase"], "REPLANNING")
        first = self.read_state()["issues"][0]
        self.assertEqual((first["id"], first["target"], first["status"]), ("ISS-001", "plan", "open"))
        self.cli("set-plan", "--summary", "修订")
        self.reject_unchanged("plan-review", "--plan-version", "2", "--verdict", "approve")
        result = self.cli("plan-review", "--plan-version", "2", "--verdict", "veto", "--resolve", "ISS-001", "--issue", "新缺陷")
        self.assertEqual(result["phase"], "ESCALATED_HUMAN_OR_CLAUDE")
        self.assertEqual(self.read_state()["issues"][0]["status"], "resolved")
        result = self.cli("resolve-escalation", "--action", "replan", "--reason", "人工复核", "--actor", "claude")
        self.assertEqual(result["phase"], "REPLANNING")
        self.assertEqual(self.read_state()["plan"]["plan_veto_limit"], 4)
        self.plan("ISS-002")
        self.assertEqual(self.read_state()["plan"]["version"], 3)

    def test_style_only_does_not_block(self):
        self.setup_review()
        result = self.review("--verdict", "reject", "--style", "偏好另一种命名")
        self.assertEqual(result["phase"], "DONE")
        self.assertEqual(result["open_substantive_issues"], [])
        issue = self.read_state()["issues"][0]
        self.assertEqual((issue["severity"], issue["status"]), ("style", "wontfix_style"))

    def test_empty_reject_is_invalid(self):
        self.setup_review()
        self.reject_unchanged(*self.review_args("--verdict", "reject", "--reason", "不喜欢"))
        self.assertEqual(self.cli("status")["review_round"], 0)
        self.assertEqual(self.review("--verdict", "pass")["phase"], "DONE")

    def test_stale_evidence_after_verification(self):
        self.setup_review()
        (self.workspace / "new-untracked.txt").write_text("new", encoding="utf-8")
        self.assertFalse(self.cli("status")["evidence_valid"])
        result = self.review("--verdict", "pass")
        self.assertEqual(result["phase"], "IMPLEMENTING")
        self.assertFalse(result["evidence_valid"])
        self.assertTrue(self.execute()["passed"])
        self.assertEqual(self.review("--verdict", "pass")["phase"], "DONE")

    def test_stale_evidence_before_verification(self):
        self.init()
        self.plan()
        self.cli(*self.record_args("--summary", "实施"))
        self.source.write_text("changed", encoding="utf-8")
        evidence = self.cli("verify", "--execution-id", "1")
        self.assertTrue(evidence["results"][0]["passed"])
        self.assertFalse(evidence["passed"])
        self.assertEqual(self.review("--verdict", "pass")["phase"], "IMPLEMENTING")

    def test_verify_mutation_timeout_output_and_all_commands(self):
        mutate = python_command("from pathlib import Path; Path('source.txt').write_text('modified')")
        long_output = python_command("print('x' * 3000)")
        sleep = python_command("import time; time.sleep(10)")
        self.init(FAIL, mutate, sleep, long_output, PASS)
        self.plan()
        self.cli(*self.record_args("--summary", "实施"))
        result = self.cli("verify", "--execution-id", "1", "--timeout", "1")
        self.assertEqual(result["phase"], "CODE_REVIEW")
        self.assertFalse(result["passed"])
        self.assertNotEqual(result["workspace_fingerprint"], result["workspace_fingerprint_after"])
        self.assertEqual([r["passed"] for r in result["results"]], [False, True, False, True, True])
        self.assertEqual(result["results"][0]["exit_code"], 7)
        self.assertTrue(result["results"][2]["timed_out"])
        self.assertLessEqual(len(result["results"][3]["output_excerpt"].encode("utf-8")), 2048)
        self.assertEqual(self.review("--verdict", "reject")["phase"], "IMPLEMENTING")

    def test_issue_lifecycle_requires_astra_and_reuses_id(self):
        self.setup_review()
        self.review("--verdict", "reject", "--issue", "实质缺陷 A", "--issue", "实质缺陷 B")
        self.reject_unchanged(*self.record_args("--summary", "错误", "--claimed-fixed", "ISS-999"))
        self.execute("ISS-001", "ISS-002")
        self.assertEqual([i["status"] for i in self.read_state()["issues"]], ["claimed_fixed", "claimed_fixed"])
        result = self.review("--verdict", "pass", "--resolve", "ISS-001")
        self.assertEqual(result["phase"], "IMPLEMENTING")
        self.assertEqual(result["open_substantive_issues"], ["ISS-002"])
        self.execute()
        result = self.review("--verdict", "reject", "--reopen", "ISS-001")
        self.assertEqual(result["open_substantive_issues"], ["ISS-001", "ISS-002"])
        issues = self.read_state()["issues"]
        self.assertEqual(len(issues), 2)
        self.assertEqual([i["status"] for i in issues], ["open", "open"])
        self.assertEqual(issues[0]["opened_round"], 1)
        self.assertIsNone(issues[0]["resolved_round"])
        self.execute("ISS-001", "ISS-002")
        result = self.review("--verdict", "pass", "--resolve", "ISS-001", "--resolve", "ISS-002")
        self.assertEqual(result["phase"], "DONE")
        self.assertEqual([i["resolved_round"] for i in self.read_state()["issues"]], [4, 4])

    def test_stagnation_and_round_limit_then_resume_abort(self):
        self.setup_review(FAIL)
        phases = ["IMPLEMENTING", "IMPLEMENTING", "REPLANNING", "IMPLEMENTING", "ESCALATED_HUMAN_OR_CLAUDE"]
        for round_number, phase in enumerate(phases, 1):
            result = self.review("--verdict", "reject")
            self.assertEqual(result["phase"], phase)
            self.assertEqual(result["review_round"], round_number)
            if round_number == 3:
                self.assertEqual(result["stagnant_rounds"], 0)
                self.plan()
            if round_number < 5:
                self.execute()
        resumed = self.cli("resolve-escalation", "--action", "implement", "--reason", "继续修复", "--extra-rounds", "1")
        self.assertEqual((resumed["phase"], resumed["review_round"], resumed["max_rounds"]), ("IMPLEMENTING", 5, 6))
        self.execute()
        self.assertEqual(self.review("--verdict", "reject")["phase"], "ESCALATED_HUMAN_OR_CLAUDE")
        self.assertEqual(self.cli("resolve-escalation", "--action", "abort", "--reason", "停止")["phase"], "ABORTED")
        self.reject_unchanged("resolve-escalation", "--action", "replan", "--reason", "重复")

    def test_improvement_from_failed_command_and_resolved_issue(self):
        conditional = python_command("from pathlib import Path; raise SystemExit(int(Path('source.txt').read_text() != 'fixed'))")
        self.setup_review(conditional, FAIL)
        self.review("--verdict", "reject", "--issue", "待修缺陷")
        self.execute()
        self.assertEqual(self.review("--verdict", "reject")["stagnant_rounds"], 1)
        self.source.write_text("fixed", encoding="utf-8")
        self.execute()
        result = self.review("--verdict", "reject")
        self.assertEqual((result["stagnant_rounds"], result["phase"]), (0, "IMPLEMENTING"))
        self.execute("ISS-001")
        result = self.review("--verdict", "reject", "--resolve", "ISS-001")
        self.assertEqual((result["stagnant_rounds"], result["phase"]), (0, "IMPLEMENTING"))

    def test_success_on_final_round_and_veto_on_final_round(self):
        self.setup_review(extra=("--max-rounds", "1"))
        self.assertEqual(self.review("--verdict", "pass")["phase"], "DONE")
        self.setup_review(extra=("--force", "--max-rounds", "1"))
        self.assertEqual(self.review("--verdict", "pass", "--veto-plan", "--reason", "方案缺陷")["phase"], "ESCALATED_HUMAN_OR_CLAUDE")

    def test_out_of_order_stale_versions_and_duplicate_rejected(self):
        self.cli("init", "--title", "t", "--request", "r", ok=False)
        self.init()
        self.reject_unchanged("init", "--title", "重复", "--request", "r", "--verify-cmd", PASS)
        self.reject_unchanged("verify", "--execution-id", "0")
        self.reject_unchanged(*self.record_args("--summary", "乱序"))
        self.cli("set-plan", "--summary", "方案")
        self.reject_unchanged("set-plan", "--summary", "重复")
        self.reject_unchanged("plan-review", "--verdict", "approve", "--plan-version", "0")
        self.cli("plan-review", "--verdict", "approve", "--plan-version", "1")
        self.reject_unchanged("record-exec", "--summary", "过期", "--plan-version", "0", "--previous-execution-id", "0")
        self.cli(*self.record_args("--summary", "实施"))
        self.reject_unchanged(*self.record_args("--summary", "重复"))
        self.reject_unchanged("verify", "--execution-id", "0")
        self.cli("verify", "--execution-id", "1")
        self.reject_unchanged("verify", "--execution-id", "1")
        self.reject_unchanged("review", "--verdict", "pass", "--execution-id", "0")
        self.reject_unchanged(*self.review_args("--verdict", "pass", "--resolve", "ISS-404"))
        self.cli("review", "--verdict", "pass", "--execution-id", "1")

    def test_role_briefs_and_advisor_byte_limit(self):
        self.setup_review()
        self.review("--verdict", "reject", "--issue", "实质标记", "--style", "风格标记")
        self.execute("ISS-001")
        before = self.snapshots()
        briefs = {role: self.cli("render-brief", "--role", role, raw=True)
                  for role in ("web_gemini", "sol", "astra_plan", "astra_code", "claude")}
        self.assertEqual(self.snapshots(), before)
        for role, brief in briefs.items():
            with self.subTest(role=role):
                self.assertIn("原始需求", brief)
                self.assertIn("实质标记", brief)
                self.assertNotIn("风格标记", brief)
        self.assertIn("SOL-THREAD", briefs["sol"])
        self.assertIn("previous_execution_id", briefs["sol"])
        self.assertNotIn("SOL-THREAD", briefs["web_gemini"])
        self.assertNotIn("SOL-THREAD", briefs["astra_plan"])
        self.assertIn("claimed_fixed", briefs["astra_code"])
        self.assertIn("本次执行", briefs["astra_code"])
        for role in ("astra_plan", "astra_code"):
            self.assertIn("否决权", briefs[role])
            self.assertIn("禁止吹毛求疵", briefs[role])
        self.assertEqual(briefs["claude"].splitlines()[0], "[ADVISOR_BRIEF]")
        self.assertLessEqual(len(briefs["claude"].encode("utf-8")), 3072)
        self.init(extra=("--force",))
        self.plan(summary="界" * 4000)
        advisor = self.cli("render-brief", "--role", "claude", raw=True)
        self.assertTrue(advisor.startswith("[ADVISOR_BRIEF]\n"))
        self.assertLessEqual(len(advisor.encode("utf-8")), 3072)
        self.assertIn("已截断", advisor)

    def test_fingerprint_ignored_dirs_and_custom_state_dir(self):
        before = compute_workspace_fingerprint(self.workspace)
        for name in (".git", ".agents", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache", ".pytest_cache"):
            directory = self.workspace / name
            directory.mkdir()
            (directory / "ignored.txt").write_text("ignored", encoding="utf-8")
        self.assertEqual(compute_workspace_fingerprint(self.workspace), before)
        self.source.write_text("different", encoding="utf-8")
        changed = compute_workspace_fingerprint(self.workspace)
        self.assertNotEqual(changed, before)
        self.source.rename(self.workspace / "renamed.txt")
        self.assertNotEqual(compute_workspace_fingerprint(self.workspace), changed)
        self.state_dir = self.workspace / "custom-state"
        self.options.extend(["--state-dir", "custom-state"])
        self.assertTrue(self.setup_review()["passed"])
        self.assertEqual(self.review("--verdict", "pass")["phase"], "DONE")
        self.assertEqual(set(p.name for p in self.state_dir.iterdir()), {"state.json", "TASK_STATE.md", ".governor.lock", "history.jsonl"})

    def test_failed_plan_review_and_resolve_reopen_are_transactional(self):
        self.setup_review()
        self.review("--verdict", "reject", "--issue", "A", "--issue", "B")
        self.execute("ISS-001")
        self.reject_unchanged(*self.review_args("--verdict", "pass", "--resolve", "ISS-001", "--resolve", "ISS-999"))
        self.reject_unchanged(*self.review_args("--verdict", "pass", "--resolve", "ISS-001", "--reopen", "ISS-001"))
        self.reject_unchanged(*self.review_args("--verdict", "pass", "--resolve", "ISS-001", "--resolve", "ISS-001"))

    def test_concurrent_duplicate_record_exec_only_commits_once(self):
        self.init()
        self.plan()
        processes = [subprocess.Popen(self.command("record-exec", "--plan-version", "1", "--previous-execution-id", "0", "--summary", f"实施 {index}"),
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) for index in range(2)]
        for process in processes:
            process.communicate(timeout=30)
        self.assertEqual(sorted(process.returncode for process in processes), [0, 1])
        state = self.read_state()
        self.assertEqual(state["execution"]["execution_id"], 1)
        self.assertEqual(state["phase"], "VERIFYING")
        self.assertEqual(sum(d["action"] == "record-exec" for d in state["decisions"]), 1)

    def test_reject_after_resolving_last_issue_rolls_back(self):
        self.setup_review()
        self.review("--verdict", "reject", "--issue", "待修代码问题")
        self.assertTrue(self.execute("ISS-001")["passed"])
        error = self.reject_unchanged(*self.review_args("--verdict", "reject", "--resolve", "ISS-001"))
        self.assertIn("无效 reject", error)
        state = self.read_state()
        self.assertEqual(state["phase"], "CODE_REVIEW")
        self.assertEqual(state["review_round"], 1)
        self.assertEqual(state["issues"][0]["status"], "claimed_fixed")
        result = self.review("--verdict", "reject", "--resolve", "ISS-001", "--style", "命名偏好")
        self.assertEqual(result["phase"], "DONE")
        self.assertEqual([issue["status"] for issue in self.read_state()["issues"]], ["resolved", "wontfix_style"])

    def test_required_versions_and_same_plan_generation_replay(self):
        self.init()
        self.cli("set-plan", "--summary", "首版")
        self.assertIn("--plan-version", self.reject_unchanged("plan-review", "--verdict", "approve"))
        self.cli("plan-review", "--plan-version", "1", "--verdict", "approve")
        self.assertIn("--plan-version", self.reject_unchanged("record-exec", "--previous-execution-id", "0", "--summary", "缺少方案版"))
        self.assertIn("--previous-execution-id", self.reject_unchanged("record-exec", "--plan-version", "1", "--summary", "缺少代次"))
        first_record = self.record_args("--summary", "第一次实施")
        self.assertEqual(self.cli(*first_record)["execution_id"], 1)
        self.assertIn("--execution-id", self.reject_unchanged("verify"))
        self.cli("verify", "--execution-id", "1")
        self.assertIn("--execution-id", self.reject_unchanged("review", "--verdict", "pass"))
        self.review("--verdict", "reject", "--issue", "仍有代码缺陷")
        self.assertEqual(self.read_state()["plan"]["version"], 1)
        self.assertIn("previous_execution_id", self.reject_unchanged(*first_record))
        self.assertEqual(self.cli(*self.record_args("--summary", "第二次实施", "--claimed-fixed", "ISS-001"))["execution_id"], 2)
        self.reject_unchanged("verify", "--execution-id", "1")
        self.assertTrue(self.cli("verify", "--execution-id", "2")["passed"])
        self.reject_unchanged("review", "--execution-id", "1", "--verdict", "pass", "--resolve", "ISS-001")
        self.assertEqual(self.review("--verdict", "pass", "--resolve", "ISS-001")["phase"], "DONE")

    def test_plan_issue_authority_after_human_implementation_override(self):
        self.init(extra=("--plan-veto-limit", "1"))
        self.cli("set-plan", "--summary", "初始方案")
        result = self.cli("plan-review", "--plan-version", "1", "--verdict", "veto", "--reason", "未解决方案问题")
        self.assertEqual(result["phase"], "ESCALATED_HUMAN_OR_CLAUDE")
        result = self.cli("resolve-escalation", "--action", "implement", "--reason", "授权先验证实施")
        self.assertEqual(result["phase"], "IMPLEMENTING")
        self.assertEqual(self.read_state()["plan"]["status"], "vetoed")
        self.assertIn("code", self.reject_unchanged(*self.record_args("--summary", "越权声明", "--claimed-fixed", "ISS-001")))
        self.assertTrue(self.execute()["passed"])
        self.assertIn("code", self.reject_unchanged(*self.review_args("--verdict", "pass", "--resolve", "ISS-001")))
        result = self.review("--verdict", "pass")
        self.assertEqual(result["phase"], "IMPLEMENTING")
        self.assertEqual(result["open_substantive_issues"], ["ISS-001"])
        self.assertEqual(self.read_state()["issues"][0]["status"], "open")
        self.execute()
        result = self.review("--verdict", "reject", "--veto-plan", "--reason", "仍需重规划")
        self.assertEqual(result["phase"], "REPLANNING")
        self.plan("ISS-001", "ISS-002")
        self.assertTrue(self.execute()["passed"])
        self.assertIn("code", self.reject_unchanged(*self.review_args("--verdict", "reject", "--reopen", "ISS-001")))
        self.assertEqual(self.read_state()["issues"][0]["status"], "resolved")
        self.assertEqual(self.review("--verdict", "pass")["phase"], "DONE")

    def test_code_veto_creates_plan_defects_and_requires_plan_review(self):
        self.setup_review()
        self.reject_unchanged(*self.review_args("--verdict", "pass", "--veto-plan"))
        self.reject_unchanged(*self.review_args("--verdict", "reject", "--veto-plan", "--reason", "   ", "--style", "偏好"))
        result = self.review("--verdict", "pass", "--veto-plan", "--reason", "架构理由")
        self.assertEqual(result["phase"], "REPLANNING")
        first = self.read_state()["issues"][0]
        self.assertEqual((first["target"], first["severity"], first["status"]), ("plan", "substantive", "open"))
        self.assertEqual(first["summary"], "架构理由")
        self.assertEqual(first["evidence"], "架构理由")
        self.assertEqual(first["source"], "astra_code")
        self.cli("set-plan", "--summary", "修订方案")
        self.reject_unchanged("plan-review", "--plan-version", "1", "--verdict", "approve", "--resolve", "ISS-001")
        self.reject_unchanged("plan-review", "--plan-version", "2", "--verdict", "approve")
        self.cli("plan-review", "--plan-version", "2", "--verdict", "approve", "--resolve", "ISS-001")
        self.execute()
        result = self.review("--verdict", "reject", "--veto-plan", "--issue", "方案缺陷 A", "--issue", "方案缺陷 B")
        self.assertEqual(result["phase"], "REPLANNING")
        issues = self.read_state()["issues"]
        self.assertEqual([(i["target"], i["status"]) for i in issues], [("plan", "resolved"), ("plan", "open"), ("plan", "open")])
        self.cli("set-plan", "--summary", "第三版")
        self.reject_unchanged("plan-review", "--plan-version", "3", "--verdict", "approve", "--resolve", "ISS-002")
        result = self.cli("plan-review", "--plan-version", "3", "--verdict", "approve", "--resolve", "ISS-002", "--resolve", "ISS-003")
        self.assertEqual(result["phase"], "IMPLEMENTING")

    @unittest.skipUnless(os.name == "nt", "Windows Job Object launcher only")
    def test_windows_launcher_does_not_import_workspace_subprocess(self):
        trap = self.workspace / "subprocess.py"
        marker = self.workspace / "launcher-hijacked.txt"
        trap.write_text("from pathlib import Path\n"
                        "Path('launcher-hijacked.txt').write_text('unexpected import')\n"
                        "raise RuntimeError('workspace subprocess trap')\n", encoding="utf-8")
        evidence = self.setup_review()
        self.assertTrue(evidence["passed"], evidence["results"])
        self.assertEqual(evidence["results"][0]["output_excerpt"].strip(), "OK")
        self.assertFalse(marker.exists())
        self.assertEqual(self.review("--verdict", "pass")["phase"], "DONE")


if __name__ == "__main__":
    unittest.main()

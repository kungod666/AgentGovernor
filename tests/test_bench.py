"""Unit tests for single-model vs multi-agent benchmark & token/quota accounting."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import bench


def py_cmd(code: str) -> str:
    args = [sys.executable, "-c", code]
    return subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)


class BenchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = ROOT / f"gov-bench-test-{uuid.uuid4().hex}"
        self.tmp.mkdir()
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_turn_usage_offset_dedup_and_no_cache_double_count(self):
        stdout = self.tmp / "task.stdout"
        stdout.write_text(
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 50, "reasoning_output_tokens": 10}}) + "\n",
            encoding="utf-8",
        )
        first = bench.parse_turn_usage_jsonl(stdout, byte_offset=0)
        # total_tokens MUST be 1000 + 50 = 1050 (NOT 1000 + 800 + 50!)
        self.assertEqual(first["total_tokens"], 1050)
        self.assertEqual(first["cached_input_tokens"], 800)
        self.assertEqual(first["turns"], 1)

        # Appending a second turn and reading from next_offset only counts the new turn
        with stdout.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 500, "cached_input_tokens": 400, "output_tokens": 20}}) + "\n")
        second = bench.parse_turn_usage_jsonl(stdout, byte_offset=first["next_offset"])
        self.assertEqual(second["total_tokens"], 520)
        self.assertEqual(second["turns"], 1)

    def test_rollout_cumulative_not_summed_and_quota_delta_boundaries(self):
        rollout = self.tmp / "rollout.jsonl"
        rollout.write_text("\n".join([
            json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"total_tokens": 10000}}, "rate_limits": {"limit_id": "codex", "primary": {"used_percent": 10.0, "resets_at": 5000}, "secondary": {"used_percent": 2.0, "resets_at": 9000}}}}),
            json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"total_tokens": 15000}}, "rate_limits": {"limit_id": "codex", "primary": {"used_percent": 12.5, "resets_at": 5000}, "secondary": {"used_percent": 2.5, "resets_at": 9000}}}}),
        ]) + "\n", encoding="utf-8")
        parsed = bench.parse_rollout_totals(rollout, baseline_total=10000)
        # Must be 15000 - 10000 = 5000, NOT 10000 + 15000!
        self.assertEqual(parsed["final_cumulative_tokens"], 15000)
        self.assertEqual(parsed["delta_tokens"], 5000)

        before = {"limit_id": "codex", "primary": {"used_percent": 10.0, "resets_at": 5000}, "secondary": {"used_percent": 2.0, "resets_at": 9000}}
        after_same = {"limit_id": "codex", "primary": {"used_percent": 12.5, "resets_at": 5000}, "secondary": {"used_percent": 2.5, "resets_at": 9000}}
        after_crossed = {"limit_id": "codex", "primary": {"used_percent": 1.0, "resets_at": 8000}, "secondary": {"used_percent": 2.5, "resets_at": 9000}}

        ok_delta = bench.compute_quota_delta(before, after_same)
        self.assertEqual(ok_delta["primary_delta_pct"], 2.5)
        self.assertEqual(ok_delta["secondary_delta_pct"], 0.5)

        crossed = bench.compute_quota_delta(before, after_crossed)
        self.assertEqual(crossed["primary_delta_pct"], "N/A")
        self.assertEqual(crossed["secondary_delta_pct"], 0.5)

        concurrent = bench.compute_quota_delta(before, after_same, concurrent_activity=True)
        self.assertEqual(concurrent["primary_delta_pct"], "N/A")
        self.assertEqual(concurrent["reason"], "concurrent_activity")

    def test_paired_randomized_suite_and_markdown_report(self):
        suite = {
            "name": "smoke-ab",
            "tasks": [
                {
                    "id": "T1",
                    "title": "边界转义修复",
                    "difficulty": "L2",
                    "template_files": {"calc.py": "def parse(s):\n    return s\n"},
                    "public_verify_cmds": [py_cmd("import calc; assert calc.parse('ok') == 'ok'")],
                    "hidden_verify_cmds": [py_cmd("import calc; assert calc.parse('a,b') == '\"a,b\"'")],
                    "regression_verify_cmds": [py_cmd("import calc; assert calc.parse('') == ''")],
                }
            ],
        }

        def single_runner(task, ws: Path):
            # Single model passes public test but misses hidden edge case
            (ws / "calc.py").write_text("def parse(s):\n    return s\n", encoding="utf-8")
            return {"usage": {"input_tokens": 1000, "output_tokens": 100}, "rounds": 1}

        def multi_runner(task, ws: Path):
            # Multi-agent review catches hidden comma escaping defect
            (ws / "calc.py").write_text("def parse(s):\n    return f'\"{s}\"' if ',' in s else s\n", encoding="utf-8")
            return {
                "usage": {"input_tokens": 2200, "output_tokens": 250},
                "rounds": 2,
                "defects_caught": 1,
                "before_limits": {"limit_id": "codex", "primary": {"used_percent": 10.0, "resets_at": 1000}},
                "after_limits": {"limit_id": "codex", "primary": {"used_percent": 11.5, "resets_at": 1000}},
            }

        report = bench.run_suite(
            suite,
            {"single": single_runner, "multi": multi_runner},
            trials=3,
            seed=42,
            work_root=self.tmp / "runs",
        )
        self.assertEqual(report["summary"]["single"]["public_pass_rate"], 1.0)
        self.assertEqual(report["summary"]["single"]["hidden_pass_rate"], 0.0)
        self.assertEqual(report["summary"]["multi"]["hidden_pass_rate"], 1.0)
        self.assertEqual(report["paired_multi_vs_single"]["pairs"], 3)
        self.assertEqual(report["paired_multi_vs_single"]["hidden_pass_rate_gain"], 1.0)
        self.assertEqual(report["summary"]["multi"]["primary_quota_delta_sum_pct"], 4.5)

        md = bench.render_report_md(report)
        self.assertIn("单模型 vs 多智能体评估报告", md)
        self.assertIn("+100.0%", md)


if __name__ == "__main__":
    unittest.main()

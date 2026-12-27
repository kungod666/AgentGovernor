"""Single-model vs multi-agent paired benchmark and evaluation harness (stdlib only)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import random
import shutil
import statistics
import sys
import tempfile
import time
from typing import Any, Callable

import governor as gov


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_turn_usage_jsonl(path: Path, byte_offset: int = 0) -> dict[str, Any]:
    """Sum unique turn.completed usage from byte_offset without double-counting cached input tokens."""
    totals = {
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_output_tokens": 0,
        "total_tokens": 0,
        "turns": 0,
        "next_offset": byte_offset,
    }
    if not path.is_file():
        return totals
    with path.open("rb") as fh:
        fh.seek(max(0, int(byte_offset)))
        raw = fh.read()
        totals["next_offset"] = fh.tell()
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("type") == "turn.completed" and isinstance(ev.get("usage"), dict):
            u = ev["usage"]
            inp = int(u.get("input_tokens") or 0)
            cached = int(u.get("cached_input_tokens") or 0)
            out = int(u.get("output_tokens") or 0)
            reas = int(u.get("reasoning_output_tokens") or 0)
            totals["input_tokens"] += inp
            totals["cached_input_tokens"] += cached
            totals["output_tokens"] += out
            totals["reasoning_output_tokens"] += reas
            # cached_input_tokens is a subset of input_tokens; never double-add it.
            totals["total_tokens"] += inp + out
            totals["turns"] += 1
    return totals


def parse_rollout_totals(path: Path, baseline_total: int = 0) -> dict[str, Any]:
    """Extract final cumulative total_token_usage (minus baseline) and latest rate_limits from Codex rollout."""
    last_total: int | None = None
    last_limits: dict[str, Any] | None = None
    if path.is_file():
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if ev.get("type") == "event_msg" and isinstance(ev.get("payload"), dict):
                payload = ev["payload"]
                if payload.get("type") == "token_count":
                    info = payload.get("info")
                    if isinstance(info, dict) and isinstance(info.get("total_token_usage"), dict):
                        val = info["total_token_usage"].get("total_tokens")
                        if isinstance(val, int):
                            last_total = val
                    if isinstance(payload.get("rate_limits"), dict):
                        last_limits = payload["rate_limits"]
    delta_tokens = max(0, last_total - baseline_total) if last_total is not None else None
    return {
        "final_cumulative_tokens": last_total,
        "delta_tokens": delta_tokens,
        "rate_limits": last_limits,
    }


def compute_quota_delta(
    before_limits: dict[str, Any] | None,
    after_limits: dict[str, Any] | None,
    *,
    concurrent_activity: bool = False,
) -> dict[str, Any]:
    """Compute same-window used_percent deltas; report N/A whenever cross-window, concurrent, or missing."""
    out: dict[str, Any] = {"primary_delta_pct": "N/A", "secondary_delta_pct": "N/A", "reason": None}
    if concurrent_activity:
        out["reason"] = "concurrent_activity"
        return out
    if not isinstance(before_limits, dict) or not isinstance(after_limits, dict):
        out["reason"] = "missing_sample"
        return out
    if before_limits.get("limit_id") != after_limits.get("limit_id"):
        out["reason"] = "limit_id_mismatch"
        return out

    reasons: list[str] = []
    for key in ("primary", "secondary"):
        b = before_limits.get(key)
        a = after_limits.get(key)
        if not isinstance(b, dict) or not isinstance(a, dict):
            reasons.append(f"{key}:missing")
            continue
        if b.get("resets_at") != a.get("resets_at"):
            reasons.append(f"{key}:window_crossed")
            continue
        b_used = b.get("used_percent")
        a_used = a.get("used_percent")
        if isinstance(b_used, (int, float)) and isinstance(a_used, (int, float)):
            out[f"{key}_delta_pct"] = round(float(a_used) - float(b_used), 2)
        else:
            reasons.append(f"{key}:invalid")
    if reasons:
        out["reason"] = "; ".join(reasons)
    return out


def _prepare_workspace(root: Path, template_files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in template_files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return root


def _eval_commands(commands: list[str], workspace: Path, state_dir: Path, timeout: int) -> tuple[bool, int, list[dict[str, Any]]]:
    if not commands:
        return True, 0, []
    results = [gov.run_command(cmd, workspace, state_dir, timeout) for cmd in commands]
    passed_all = all(r["passed"] for r in results)
    failed_count = sum(1 for r in results if not r["passed"])
    return passed_all, failed_count, results


def run_suite(
    suite: dict[str, Any],
    runners: dict[str, Callable[[dict[str, Any], Path], dict[str, Any]]],
    *,
    trials: int = 3,
    seed: int = 42,
    timeout_sec: int = 60,
    work_root: Path | None = None,
) -> dict[str, Any]:
    """Execute paired randomized A/B trials on identical workspace snapshots."""
    rng = random.Random(seed)
    tasks = list(suite.get("tasks", []))
    modes = list(runners.keys())
    runs: list[dict[str, Any]] = []

    base_dir = Path(work_root) if work_root else Path(tempfile.mkdtemp(prefix="gov-bench-"))
    cleanup_base = work_root is None
    try:
        base_dir.mkdir(parents=True, exist_ok=True)
        for task in tasks:
            tid = str(task["id"])
            for trial in range(1, trials + 1):
                order = list(modes)
                rng.shuffle(order)
                for mode in order:
                    run_ws = base_dir / f"{tid}-t{trial}-{mode}"
                    if run_ws.exists():
                        shutil.rmtree(run_ws)
                    _prepare_workspace(run_ws, task.get("template_files", {}))
                    sdir = run_ws / ".agents" / "task_state"
                    sdir.mkdir(parents=True, exist_ok=True)

                    t0 = time.perf_counter()
                    timed_out = False
                    runner_error: str | None = None
                    meta: dict[str, Any] = {}
                    try:
                        meta = runners[mode](task, run_ws) or {}
                    except TimeoutError:
                        timed_out = True
                        runner_error = "runner_timeout"
                    except Exception as exc:  # noqa: BLE001
                        runner_error = str(exc)
                    elapsed = round(time.perf_counter() - t0, 4)

                    pub_ok, _, pub_res = _eval_commands(task.get("public_verify_cmds", []), run_ws, sdir, timeout_sec)
                    hid_ok, _, hid_res = _eval_commands(task.get("hidden_verify_cmds", []), run_ws, sdir, timeout_sec)
                    _, reg_fail_count, reg_res = _eval_commands(task.get("regression_verify_cmds", []), run_ws, sdir, timeout_sec)

                    if timed_out or runner_error:
                        pub_ok = False
                        hid_ok = False

                    usage = meta.get("usage") or {}
                    inp = int(usage.get("input_tokens") or 0)
                    cached = int(usage.get("cached_input_tokens") or 0)
                    out = int(usage.get("output_tokens") or 0)
                    reas = int(usage.get("reasoning_output_tokens") or 0)
                    total_tok = int(usage.get("total_tokens") or (inp + out))

                    quota_delta = meta.get("quota_delta") or compute_quota_delta(
                        meta.get("before_limits"),
                        meta.get("after_limits"),
                        concurrent_activity=bool(meta.get("concurrent_activity", False)),
                    )

                    runs.append({
                        "task_id": tid,
                        "title": task.get("title", tid),
                        "difficulty": task.get("difficulty", "unknown"),
                        "trial": trial,
                        "mode": mode,
                        "execution_order": order,
                        "duration_sec": elapsed,
                        "timed_out": timed_out,
                        "error": runner_error,
                        "public_pass": pub_ok,
                        "hidden_pass": hid_ok,
                        "regressions": reg_fail_count,
                        "defects_caught": int(meta.get("defects_caught") or 0),
                        "rounds": int(meta.get("rounds") or 1),
                        "tokens": {
                            "input_tokens": inp,
                            "cached_input_tokens": cached,
                            "output_tokens": out,
                            "reasoning_output_tokens": reas,
                            "total_tokens": total_tok,
                        },
                        "quota_delta": quota_delta,
                        "verify_details": {"public": pub_res, "hidden": hid_res, "regression": reg_res},
                    })
    finally:
        if cleanup_base and base_dir.exists():
            shutil.rmtree(base_dir, ignore_errors=True)

    return aggregate_results(runs, suite_name=suite.get("name", "default"), trials=trials, seed=seed)


def aggregate_results(
    runs: list[dict[str, Any]],
    *,
    suite_name: str = "default",
    trials: int = 1,
    seed: int = 42,
) -> dict[str, Any]:
    """Aggregate quality, latency, token, and paired comparison metrics."""
    by_mode: dict[str, list[dict[str, Any]]] = {}
    for row in runs:
        by_mode.setdefault(row["mode"], []).append(row)

    summary: dict[str, dict[str, Any]] = {}
    for mode, items in sorted(by_mode.items()):
        n = len(items)
        durations = [float(i["duration_sec"]) for i in items]
        tokens = [int(i["tokens"]["total_tokens"]) for i in items]
        p_deltas = [i["quota_delta"]["primary_delta_pct"] for i in items if isinstance(i["quota_delta"].get("primary_delta_pct"), (int, float))]
        summary[mode] = {
            "runs": n,
            "public_pass_rate": round(sum(1 for i in items if i["public_pass"]) / n, 4) if n else 0.0,
            "hidden_pass_rate": round(sum(1 for i in items if i["hidden_pass"]) / n, 4) if n else 0.0,
            "total_regressions": sum(int(i["regressions"]) for i in items),
            "avg_defects_caught": round(sum(int(i["defects_caught"]) for i in items) / n, 2) if n else 0.0,
            "median_duration_sec": round(statistics.median(durations), 4) if durations else 0.0,
            "total_tokens": sum(tokens),
            "median_tokens": int(round(statistics.median(tokens))) if tokens else 0,
            "primary_quota_delta_sum_pct": round(sum(p_deltas), 2) if p_deltas else "N/A",
        }

    paired: dict[str, Any] = {}
    if "single" in by_mode and "multi" in by_mode:
        idx_single = {(r["task_id"], r["trial"]): r for r in by_mode["single"]}
        idx_multi = {(r["task_id"], r["trial"]): r for r in by_mode["multi"]}
        common = sorted(set(idx_single) & set(idx_multi))
        dur_diffs = [idx_multi[k]["duration_sec"] - idx_single[k]["duration_sec"] for k in common]
        tok_diffs = [idx_multi[k]["tokens"]["total_tokens"] - idx_single[k]["tokens"]["total_tokens"] for k in common]
        paired = {
            "pairs": len(common),
            "hidden_pass_rate_gain": round(summary["multi"]["hidden_pass_rate"] - summary["single"]["hidden_pass_rate"], 4),
            "regression_delta": summary["multi"]["total_regressions"] - summary["single"]["total_regressions"],
            "paired_duration_delta_median_sec": round(statistics.median(dur_diffs), 4) if dur_diffs else 0.0,
            "paired_token_delta_median": int(round(statistics.median(tok_diffs))) if tok_diffs else 0,
        }

    return {
        "generated_at": _now(),
        "suite_name": suite_name,
        "trials": trials,
        "seed": seed,
        "summary": summary,
        "paired_multi_vs_single": paired,
        "runs": runs,
    }


def render_report_md(report: dict[str, Any]) -> str:
    lines = [
        f"# 单模型 vs 多智能体评估报告（{report.get('suite_name', 'default')}）",
        "",
        f"- 生成时间：`{report.get('generated_at')}` | Trials：`{report.get('trials')}` | Seed：`{report.get('seed')}`",
        "",
        "## 1. 模式总览对比",
        "",
        "| 模式 | 样本数 | 公开测试通过率 | 隐藏测试通过率 | 引入回归数 | 平均拦截缺陷 | 耗时中位数(s) | Token 总量 | 5h 额度差(%) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for mode, s in report.get("summary", {}).items():
        lines.append(
            f"| `{mode}` | {s['runs']} | {s['public_pass_rate']*100:.1f}% | {s['hidden_pass_rate']*100:.1f}% | "
            f"{s['total_regressions']} | {s['avg_defects_caught']} | {s['median_duration_sec']} | "
            f"{s['total_tokens']} | {s['primary_quota_delta_sum_pct']} |"
        )
    paired = report.get("paired_multi_vs_single") or {}
    if paired:
        lines.extend([
            "",
            "## 2. 配对差值（Multi − Single）",
            "",
            f"- 配对样本数：**{paired['pairs']}**",
            f"- 隐藏测试通过率增益：**{paired['hidden_pass_rate_gain']*100:+.1f}%**",
            f"- 回归数量变化：**{paired['regression_delta']:+d}**",
            f"- 耗时配对差中位数：**{paired['paired_duration_delta_median_sec']:+.4f}s**",
            f"- Token 配对差中位数：**{paired['paired_token_delta_median']:+d}**",
        ])
    lines.extend([
        "",
        "> 额度说明：5h/周 `used_percent` 为账户级观测，仅在独占账号、同 `limit_id` 且未跨重置窗口时计算百分点差；跨窗、并发或缺失样本统一标 `N/A`。",
    ])
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="单模型 vs 多智能体评估与日志核对工具")
    sub = parser.add_subparsers(dest="command", required=True)

    rep = sub.add_parser("report", help="基于已有 runs JSON 生成汇总统计与 Markdown 报告")
    rep.add_argument("--input", required=True, type=Path)
    rep.add_argument("--out-md", type=Path, default=None)
    rep.add_argument("--out-json", type=Path, default=None)

    tok = sub.add_parser("tokens", help="按偏移去重解析 Codex stdout JSONL 的精确 Token 消耗")
    tok.add_argument("--stdout", required=True, type=Path)
    tok.add_argument("--offset", type=int, default=0)

    args = parser.parse_args(argv)
    if args.command == "tokens":
        print(json.dumps(parse_turn_usage_jsonl(args.stdout, args.offset), ensure_ascii=False, indent=2))
        return 0

    raw = json.loads(args.input.read_text(encoding="utf-8"))
    runs = raw["runs"] if isinstance(raw, dict) and "runs" in raw else raw
    report = aggregate_results(
        runs,
        suite_name=raw.get("suite_name", args.input.stem) if isinstance(raw, dict) else args.input.stem,
        trials=int(raw.get("trials", 1)) if isinstance(raw, dict) else 1,
        seed=int(raw.get("seed", 42)) if isinstance(raw, dict) else 42,
    )
    md = render_report_md(report)
    if args.out_json:
        args.out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.out_md:
        args.out_md.write_text(md, encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

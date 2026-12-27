"""Objective static-analysis + runtime-evidence Sol/Astra task router (stdlib only)."""

from __future__ import annotations

import argparse
import ast
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any

def _default_quotas_path() -> Path:
    env_path = os.environ.get("TRIBODY_QUOTAS_PATH")
    if env_path:
        return Path(env_path).expanduser()
    return Path(__file__).resolve().parent.parent / "TriBody-Agents" / "data" / "quotas.json"


DEFAULT_QUOTAS_PATH = _default_quotas_path()
IGNORED_DIRS = {
    ".git", ".agents", "__pycache__", "node_modules", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".nox", "dist", "build",
}
CODE_EXTS = {".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".c", ".cc", ".cpp", ".h", ".cs", ".ps1"}
HIGH_RISK_TAGS = {
    "migration", "security", "auth", "permissions", "concurrency",
    "state_machine", "algorithm", "schema", "database", "payment",
}
GENERIC_BRANCH_RE = re.compile(r"\b(if|elif|else\s+if|for|while|case|catch|except|switch)\b|&&|\|\||\?")
JS_IMPORT_RE = re.compile(r"""(?:from\s+['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\))""")


def _now_utc(now_ts: float | None = None) -> datetime:
    if now_ts is not None:
        return datetime.fromtimestamp(now_ts, tz=timezone.utc)
    return datetime.now(timezone.utc)


def _parse_iso(stamp: str | None) -> datetime | None:
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None


def _resolve_sessions_dir(explicit: str | Path | None = None) -> Path | None:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    codex_home = os.environ.get("CODEX_HOME")
    if codex_home:
        candidates.append(Path(codex_home).expanduser() / "sessions")
    candidates.append(Path.home() / ".codex" / "sessions")
    for path in candidates:
        if path.is_dir():
            return path
    return None


def _read_rollout_quota(sessions_dir: Path | None, now: datetime, stale_after_sec: int = 600) -> dict[str, Any] | None:
    if not sessions_dir or not sessions_dir.is_dir():
        return None
    files: list[tuple[float, Path]] = []
    for path in sessions_dir.rglob("*.jsonl"):
        try:
            files.append((path.stat().st_mtime, path))
        except OSError:
            continue
    files.sort(reverse=True)
    for _, path in files[:6]:
        latest_limits = None
        latest_ts = None
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for raw in lines:
            raw = raw.strip()
            if not raw:
                continue
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if ev.get("type") == "event_msg" and isinstance(ev.get("payload"), dict):
                payload = ev["payload"]
                if payload.get("type") == "token_count" and isinstance(payload.get("rate_limits"), dict):
                    latest_limits = payload["rate_limits"]
                    latest_ts = _parse_iso(ev.get("timestamp"))
        if latest_limits:
            windows = []
            for key in ("primary", "secondary"):
                win = latest_limits.get(key)
                if isinstance(win, dict) and isinstance(win.get("used_percent"), (int, float)):
                    rem = round(max(0.0, min(100.0, 100.0 - float(win["used_percent"]))), 1)
                    resets = win.get("resets_at")
                    reset_dt = (
                        datetime.fromtimestamp(float(resets), tz=timezone.utc)
                        if isinstance(resets, (int, float))
                        else _parse_iso(resets)
                    )
                    windows.append((rem, reset_dt))
            if not windows:
                continue
            rem, reset_dt = min(windows, key=lambda item: item[0])
            age = (now - latest_ts).total_seconds() if latest_ts else None
            expired = reset_dt is not None and reset_dt <= now
            stale = expired or (age is not None and age > stale_after_sec)
            return {
                "source": "codex_rollout",
                "remaining_pct": None if stale else rem,
                "observed_pct": rem,
                "resets_at": reset_dt.isoformat().replace("+00:00", "Z") if reset_dt else None,
                "age_seconds": round(age, 1) if age is not None else None,
                "stale_reason": "window_expired" if expired else ("stale_event" if stale else None),
            }
    return None


def read_executor_quota(
    quotas_path: str | Path | None = None,
    codex_sessions_dir: str | Path | None = None,
    *,
    force_quota_pct: float | None = None,
    now_ts: float | None = None,
    stale_after_sec: int = 600,
) -> dict[str, Any]:
    """Read executor quota with strict freshness and reset-window validation."""
    now = _now_utc(now_ts)
    if force_quota_pct is not None:
        pct = round(max(0.0, min(100.0, float(force_quota_pct))), 1)
        return {
            "source": "override",
            "remaining_pct": pct,
            "observed_pct": pct,
            "resets_at": None,
            "age_seconds": 0.0,
            "stale_reason": None,
        }

    stale_detail: dict[str, Any] | None = None
    qpath = Path(quotas_path) if quotas_path else DEFAULT_QUOTAS_PATH
    if qpath.is_file():
        try:
            data = json.loads(qpath.read_text(encoding="utf-8"))
            entry = data.get("executor") if isinstance(data, dict) else None
            if isinstance(entry, dict) and isinstance(entry.get("remaining_pct"), (int, float)):
                rem = round(float(entry["remaining_pct"]), 1)
                synced_dt = _parse_iso(entry.get("synced_at"))
                reset_dt = _parse_iso(entry.get("resets_at"))
                age = (now - synced_dt).total_seconds() if synced_dt else None
                expired = reset_dt is not None and reset_dt <= now
                stale = expired or age is None or age > stale_after_sec
                info = {
                    "source": "tribody_quotas",
                    "remaining_pct": None if stale else rem,
                    "observed_pct": rem,
                    "resets_at": entry.get("resets_at"),
                    "age_seconds": round(age, 1) if age is not None else None,
                    "stale_reason": "window_expired" if expired else ("stale_cache" if stale else None),
                }
                if not stale:
                    return info
                stale_detail = info
        except (OSError, ValueError):
            pass

    rollout = _read_rollout_quota(_resolve_sessions_dir(codex_sessions_dir), now, stale_after_sec=stale_after_sec)
    if rollout and rollout["remaining_pct"] is not None:
        return rollout
    if rollout is not None:
        return rollout
    if stale_detail is not None:
        return stale_detail
    return {
        "source": "unavailable",
        "remaining_pct": None,
        "observed_pct": None,
        "resets_at": None,
        "age_seconds": None,
        "stale_reason": "missing",
    }


def _py_cyclomatic_metrics(source: str) -> tuple[int, int]:
    """Return (max_cyclomatic_complexity, max_function_lines) for Python source."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return (1, 0)

    def func_complexity(node: ast.AST) -> int:
        cc = 1
        for child in ast.walk(node):
            if isinstance(child, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.ExceptHandler, ast.Assert, ast.IfExp)):
                cc += 1
            elif isinstance(child, ast.BoolOp):
                cc += max(0, len(child.values) - 1)
            elif isinstance(child, ast.comprehension):
                cc += len(child.ifs)
            elif hasattr(ast, "match_case") and isinstance(child, ast.match_case):
                cc += 1
        return cc

    max_cc = 1
    max_lines = 0
    found_func = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found_func = True
            max_cc = max(max_cc, func_complexity(node))
            start = getattr(node, "lineno", 0)
            end = getattr(node, "end_lineno", start)
            max_lines = max(max_lines, max(0, end - start + 1))
    if not found_func:
        max_cc = func_complexity(tree)
    return (max_cc, max_lines)


def _iter_workspace_code_files(workspace: Path, limit: int = 2000) -> list[Path]:
    found: list[Path] = []
    for root, dirs, files in os.walk(workspace, followlinks=False):
        dirs[:] = [d for d in dirs if d.lower() not in IGNORED_DIRS]
        for name in files:
            p = Path(root) / name
            if p.suffix.lower() in CODE_EXTS:
                found.append(p)
                if len(found) >= limit:
                    return found
    return found


def _module_candidates(workspace: Path, file_path: Path) -> set[str]:
    rel = file_path.relative_to(workspace).with_suffix("")
    dotted = ".".join(rel.parts)
    cands = {rel.stem, dotted}
    if rel.stem == "__init__" and len(rel.parts) > 1:
        cands.add(".".join(rel.parts[:-1]))
        cands.add(rel.parts[-2])
    return {c for c in cands if c and c != "__init__"}


def _imported_names(path: Path) -> set[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    names: set[str] = set()
    if path.suffix.lower() == ".py":
        try:
            tree = ast.parse(text)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        names.add(alias.name)
                        names.add(alias.name.split(".")[-1])
                elif isinstance(node, ast.ImportFrom):
                    if node.module:
                        names.add(node.module)
                        names.add(node.module.split(".")[-1])
                    for alias in node.names:
                        names.add(alias.name)
        except SyntaxError:
            pass
    elif path.suffix.lower() in {".js", ".jsx", ".ts", ".tsx"}:
        for m in JS_IMPORT_RE.finditer(text):
            spec = m.group(1) or m.group(2) or ""
            stem = Path(spec).stem
            if stem:
                names.add(stem)
    return names


def _is_test_file(path: Path) -> bool:
    name = path.name.lower()
    parts = {p.lower() for p in path.parts}
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or ".test." in name
        or ".spec." in name
        or "tests" in parts
        or "__tests__" in parts
    )


def _git_recent_commits(workspace: Path, rel_paths: list[str]) -> int:
    if not rel_paths or not (workspace / ".git").exists():
        return 0
    try:
        proc = subprocess.run(
            ["git", "log", "-n", "50", "--format=%H", "--", *rel_paths],
            cwd=workspace,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
        )
        if proc.returncode != 0:
            return 0
        return len([line for line in proc.stdout.splitlines() if line.strip()])
    except (OSError, subprocess.SubprocessError):
        return 0


def analyze_workspace_targets(workspace: str | Path | None, target_files: list[str] | tuple[str, ...]) -> dict[str, Any]:
    """Measure objective static code complexity, blast radius, test safety net, and git churn."""
    empty = {
        "analyzed_files": 0,
        "code_files": 0,
        "total_loc": 0,
        "max_cyclomatic": 0,
        "max_function_lines": 0,
        "blast_radius_files": 0,
        "has_matching_tests": None,
        "git_recent_commits": 0,
    }
    if not workspace or not target_files:
        return empty
    ws = Path(workspace).resolve()
    if not ws.is_dir():
        return empty

    resolved_targets: list[Path] = []
    seen: set[Path] = set()
    for raw in target_files:
        p = Path(raw)
        full = p.resolve() if p.is_absolute() else (ws / p).resolve()
        if full.is_file() and ws in full.parents and full not in seen:
            seen.add(full)
            resolved_targets.append(full)
    if not resolved_targets:
        return empty

    total_loc = 0
    max_cc = 0
    max_fn_lines = 0
    code_targets: list[Path] = []
    target_modules: set[str] = set()
    for path in resolved_targets:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        non_empty = sum(1 for ln in text.splitlines() if ln.strip())
        total_loc += non_empty
        if path.suffix.lower() in CODE_EXTS and not _is_test_file(path):
            code_targets.append(path)
            target_modules |= _module_candidates(ws, path)
            if path.suffix.lower() == ".py":
                cc, fn_lines = _py_cyclomatic_metrics(text)
            else:
                cc = 1 + len(GENERIC_BRANCH_RE.findall(text))
                fn_lines = non_empty
            max_cc = max(max_cc, cc)
            max_fn_lines = max(max_fn_lines, fn_lines)

    blast_radius = 0
    matched_tests = False
    if code_targets:
        all_code = _iter_workspace_code_files(ws)
        target_set = set(resolved_targets)
        for other in all_code:
            if other in target_set:
                continue
            imports = _imported_names(other)
            if imports & target_modules:
                if _is_test_file(other):
                    matched_tests = True
                else:
                    blast_radius += 1
            elif _is_test_file(other):
                # Filename convention match (e.g. test_foo.py for foo.py)
                other_stem = other.stem.lower()
                if any(mod.lower() in other_stem for mod in target_modules):
                    matched_tests = True

    rel_paths = [p.relative_to(ws).as_posix() for p in resolved_targets]
    churn = _git_recent_commits(ws, rel_paths)
    return {
        "analyzed_files": len(resolved_targets),
        "code_files": len(code_targets),
        "total_loc": total_loc,
        "max_cyclomatic": max_cc,
        "max_function_lines": max_fn_lines,
        "blast_radius_files": blast_radius,
        "has_matching_tests": matched_tests if code_targets else None,
        "git_recent_commits": churn,
    }


def score_difficulty(
    state: dict[str, Any],
    *,
    workspace: str | Path | None = None,
    target_files: list[str] | tuple[str, ...] = (),
    planned_files: int = 0,
    risk_tags: list[str] | tuple[str, ...] = (),
    unknown_scope: bool = False,
) -> dict[str, Any]:
    """Compute objective static difficulty score + runtime evidence escalation level."""
    plan = state.get("plan", {})
    execution = state.get("execution", {})
    evidence = state.get("evidence", [])
    latest_ev = evidence[-1] if evidence else None

    effective_targets = list(target_files) if target_files else list(execution.get("changed_files", []))
    static = analyze_workspace_targets(workspace, effective_targets)

    static_score = 0
    factors: list[dict[str, Any]] = []

    # 1. Objective AST / branch complexity (no fuzzy prose keyword guessing!)
    if static["max_cyclomatic"] >= 18:
        static_score += 2
        factors.append({"factor": "extreme_cyclomatic_complexity", "points": 2, "detail": f"cc={static['max_cyclomatic']}"})
    elif static["max_cyclomatic"] >= 10 or static["max_function_lines"] >= 80 or static["total_loc"] >= 350:
        static_score += 1
        factors.append({
            "factor": "high_code_complexity",
            "points": 1,
            "detail": f"cc={static['max_cyclomatic']}, max_fn={static['max_function_lines']}, loc={static['total_loc']}",
        })

    # 2. Objective dependency blast radius (reverse import fan-in)
    if static["blast_radius_files"] >= 8:
        static_score += 2
        factors.append({"factor": "wide_blast_radius", "points": 2, "detail": f"imported_by={static['blast_radius_files']}"})
    elif static["blast_radius_files"] >= 3:
        static_score += 1
        factors.append({"factor": "moderate_blast_radius", "points": 1, "detail": f"imported_by={static['blast_radius_files']}"})

    # 3. Objective missing test safety net for targeted code files
    if static["code_files"] > 0 and static["has_matching_tests"] is False:
        static_score += 1
        factors.append({"factor": "missing_test_safety_net", "points": 1, "detail": "no matching test file found"})

    # 4. Objective git churn hotspot
    if static["git_recent_commits"] >= 10:
        static_score += 1
        factors.append({"factor": "git_churn_hotspot", "points": 1, "detail": f"{static['git_recent_commits']} recent commits"})

    # 5. Structural multi-file coordination
    file_count = max(int(planned_files or 0), len(effective_targets))
    if file_count >= 4:
        static_score += 1
        factors.append({"factor": "multi_file_coordination", "points": 1, "detail": f"{file_count} files"})

    # 6. Explicit human/planner-declared domain risk tags (never auto-guessed from prose)
    normalized_tags = {str(t).strip().lower() for t in risk_tags if str(t).strip()}
    matched_tags = sorted(normalized_tags & HIGH_RISK_TAGS)
    if matched_tags:
        static_score += 2
        factors.append({"factor": "declared_high_risk_tag", "points": 2, "detail": ", ".join(matched_tags)})

    if unknown_scope:
        static_score += 2
        factors.append({"factor": "unknown_scope", "points": 2, "detail": "target scope unknown"})

    # Layer B: Runtime Evidence Escalation (100% objective execution feedback!)
    review_round = int(state.get("review_round", 0))
    stagnant = int(state.get("stagnant_rounds", 0))
    vetoes = int(plan.get("veto_count", 0))
    prev_failed = bool(latest_ev and not latest_ev.get("passed"))
    open_substantive = [
        i for i in state.get("issues", [])
        if i.get("severity") == "substantive" and i.get("status") in ("open", "claimed_fixed")
    ]

    escalation_level = 0
    escalation_reasons: list[str] = []
    if review_round >= 3 or vetoes >= 2:
        escalation_level = 3
        escalation_reasons.append(f"round={review_round}, vetoes={vetoes}")
    elif stagnant >= 1 or vetoes >= 1 or (review_round >= 2 and (prev_failed or open_substantive)):
        escalation_level = 2
        escalation_reasons.append(f"stagnant={stagnant}, vetoes={vetoes}, round={review_round}")
    elif prev_failed or open_substantive:
        escalation_level = 1
        escalation_reasons.append(f"prev_failed={prev_failed}, open_issues={len(open_substantive)}")

    effective_score = static_score + escalation_level
    if effective_score <= 1 and escalation_level == 0:
        tier = "L1_SIMPLE"
    elif effective_score == 2 or (static_score <= 1 and escalation_level == 1):
        tier = "L2_STANDARD"
    elif effective_score == 3:
        tier = "L3_COMPLEX"
    else:
        tier = "L4_CRITICAL"

    return {
        "score": effective_score,
        "static_score": static_score,
        "escalation_level": escalation_level,
        "escalation_reasons": escalation_reasons,
        "tier": tier,
        "factors": factors,
        "static_metrics": static,
    }


def decide_route(
    state: dict[str, Any],
    *,
    workspace: str | Path | None = None,
    target_files: list[str] | tuple[str, ...] = (),
    planned_files: int = 0,
    risk_tags: list[str] | tuple[str, ...] = (),
    unknown_scope: bool = False,
    quotas_path: str | Path | None = None,
    codex_sessions_dir: str | Path | None = None,
    force_quota_pct: float | None = None,
    now_ts: float | None = None,
    stale_after_sec: int = 600,
) -> dict[str, Any]:
    """Start lean from objective static metrics, escalate adaptively on real failure evidence, and guard quotas."""
    diff = score_difficulty(
        state,
        workspace=workspace,
        target_files=target_files,
        planned_files=planned_files,
        risk_tags=risk_tags,
        unknown_scope=unknown_scope,
    )
    quota = read_executor_quota(
        quotas_path=quotas_path,
        codex_sessions_dir=codex_sessions_dir,
        force_quota_pct=force_quota_pct,
        now_ts=now_ts,
        stale_after_sec=stale_after_sec,
    )

    static_score = diff["static_score"]
    esc = diff["escalation_level"]

    # Layer A: Conservative cold-start tier from static metrics
    if static_score <= 1:
        implementer = {"model": "gpt-6.2-sol", "effort": "medium"}
        reviewer = {"model": "gpt-6.3-astra", "effort": "medium"}
    elif static_score <= 3:
        implementer = {"model": "gpt-6.2-sol", "effort": "high"}
        reviewer = {"model": "gpt-6.3-astra", "effort": "high"}
    else:
        implementer = {"model": "gpt-6.3-astra", "effort": "high"}
        reviewer = {"model": "gpt-6.3-astra", "effort": "high"}

    # Layer B: Runtime evidence adaptive escalation (only upgrades, never downgrades)
    if esc == 1:
        if implementer["model"] == "gpt-6.2-sol":
            implementer["effort"] = "high"
        reviewer["effort"] = "high"
    elif esc == 2:
        implementer = {"model": "gpt-6.3-astra", "effort": "high"}
        reviewer = {"model": "gpt-6.3-astra", "effort": "high"}
    elif esc >= 3:
        implementer = {"model": "gpt-6.3-astra", "effort": "xhigh"}
        reviewer = {"model": "gpt-6.3-astra", "effort": "high"}

    # Layer C: Quota freshness & safety guardrail overlay
    rem = quota["remaining_pct"]
    allow_codex = True
    allow_parallel = True
    degraded = False

    if rem is None:
        quota_status = "stale_or_unknown"
        quota_action = "conservative_throttle"
        degraded = True
        allow_parallel = False
        implementer = {"model": "gpt-6.2-sol", "effort": "medium"}
        reviewer = {"model": "gpt-6.3-astra", "effort": "medium"}
    elif rem <= 15.0:
        quota_status = "critical"
        quota_action = "pause_codex_fallback_gemini"
        degraded = True
        allow_codex = False
        allow_parallel = False
        implementer = {"model": "gemini-hub-fallback", "effort": "direct"}
        reviewer = {"model": "gemini-hub-fallback", "effort": "direct"}
    elif rem <= 30.0:
        quota_status = "low"
        quota_action = "throttle_low_effort"
        degraded = True
        allow_parallel = False
        implementer = {"model": "gpt-6.2-sol", "effort": "low"}
        reviewer = {"model": "gpt-6.3-astra", "effort": "medium"}
    else:
        quota_status = "healthy"
        quota_action = "normal"

    return {
        "score": diff["score"],
        "static_score": static_score,
        "escalation_level": esc,
        "escalation_reasons": diff["escalation_reasons"],
        "tier": diff["tier"],
        "factors": diff["factors"],
        "static_metrics": diff["static_metrics"],
        "implementer": implementer,
        "reviewer": reviewer,
        "allow_codex": allow_codex,
        "allow_parallel_worktree": allow_parallel,
        "degraded": degraded,
        "quota": {**quota, "status": quota_status, "action": quota_action},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="基于静态代码指标与运行证据自动调度 Sol / Astra")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--target-file", action="append", default=[], help="目标改动文件相对路径（可重复）")
    parser.add_argument("--planned-files", type=int, default=0)
    parser.add_argument("--risk-tag", action="append", default=[])
    parser.add_argument("--unknown-scope", action="store_true")
    parser.add_argument("--quotas-file", default=None)
    parser.add_argument("--codex-sessions-dir", default=None)
    parser.add_argument("--quota-pct", type=float, default=None)
    args = parser.parse_args(argv)

    ws = Path(args.workspace).resolve()
    sdir = (ws / (Path(args.state_dir) if args.state_dir else Path(".agents/task_state"))).resolve()
    spath = sdir / "state.json"
    state = json.loads(spath.read_text(encoding="utf-8")) if spath.is_file() else {"goal": {}, "plan": {}, "execution": {}, "evidence": [], "issues": []}
    result = decide_route(
        state,
        workspace=ws,
        target_files=args.target_file,
        planned_files=args.planned_files,
        risk_tags=args.risk_tag,
        unknown_scope=args.unknown_scope,
        quotas_path=args.quotas_file,
        codex_sessions_dir=args.codex_sessions_dir,
        force_quota_pct=args.quota_pct,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

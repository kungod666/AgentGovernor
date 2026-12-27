"""WAL history archive and automatic hot-state compaction for AgentGovernor."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import time
import uuid

HISTORY_FILE = "history.jsonl"
KEY_ACTIONS = {"init", "set-plan", "plan-review:veto", "review:veto-plan", "route"}
ACTIVE_STATUSES = {"open", "claimed_fixed"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write_text(path: Path, content: str) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".governor-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(20):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 19:
                    raise
                time.sleep(0.05)
    finally:
        Path(temporary).unlink(missing_ok=True)


def default_compacted_context() -> dict:
    return {
        "plan_history": [],
        "key_decisions": [],
        "archived_issue_summaries": [],
        "evidence_summaries": [],
        "compacted_count": 0,
    }


def is_key_decision(entry: dict) -> bool:
    action = str(entry.get("action", ""))
    return action in KEY_ACTIONS or action.startswith("resolve-escalation:")


def ensure_state_extensions(state: dict) -> dict:
    """Upgrade legacy state snapshots in-place with history & monotonic fields."""
    state.setdefault("run_id", uuid.uuid4().hex[:12])
    state.setdefault("history_seq", 0)
    if "next_issue_seq" not in state:
        max_num = 0
        for issue in state.get("issues", []):
            raw_id = str(issue.get("id", ""))
            if raw_id.startswith("ISS-") and raw_id[4:].isdigit():
                max_num = max(max_num, int(raw_id[4:]))
        state["next_issue_seq"] = max(max_num + 1, len(state.get("issues", [])) + 1)
    state.setdefault("dispatch_count", 0)
    state.setdefault("max_dispatches", 12)
    state.setdefault("stop_reason", None)
    state.setdefault("ever_passed_commands", list(state.get("previous_passed_commands", [])))
    if "ever_resolved_issue_ids" not in state:
        state["ever_resolved_issue_ids"] = sorted(
            {
                issue["id"]
                for issue in state.get("issues", [])
                if issue.get("severity") == "substantive" and issue.get("status") == "resolved"
            }
        )
    ctx = state.setdefault("compacted_context", default_compacted_context())
    for key, default_val in default_compacted_context().items():
        ctx.setdefault(key, default_val if not isinstance(default_val, list) else [])
    state.setdefault("routing", None)
    return state


def history_path(state_dir: Path) -> Path:
    return Path(state_dir) / HISTORY_FILE


def append_history(
    state_dir: Path,
    state: dict,
    event: str,
    actor: str,
    payload: dict | None = None,
) -> dict:
    """Append one durable WAL record to history.jsonl with fsync before state commit."""
    ensure_state_extensions(state)
    state["history_seq"] += 1
    record = {
        "run_id": state["run_id"],
        "seq": state["history_seq"],
        "at": _now(),
        "event": event,
        "actor": actor,
        "phase": state.get("phase"),
        "round": state.get("review_round", 0),
        "plan_version": state.get("plan", {}).get("version", 0),
        "execution_id": state.get("execution", {}).get("execution_id", 0),
        "payload": payload or {},
    }
    path = history_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    with path.open("ab") as stream:
        stream.write(line)
        stream.flush()
        os.fsync(stream.fileno())
    return record


def reset_history_for_run(state_dir: Path) -> None:
    path = history_path(state_dir)
    if path.exists():
        path.unlink()


def recover_history(state_dir: Path, state: dict) -> int:
    """Truncate uncommitted trailing WAL entries beyond committed state.history_seq."""
    ensure_state_extensions(state)
    path = history_path(state_dir)
    if not path.is_file():
        return 0
    committed_seq = int(state.get("history_seq", 0))
    run_id = state.get("run_id")
    raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    kept: list[str] = []
    dropped = 0
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except ValueError:
            dropped += 1
            continue
        if not isinstance(item, dict):
            dropped += 1
            continue
        if item.get("run_id") == run_id and int(item.get("seq", 0)) > committed_seq:
            dropped += 1
            continue
        kept.append(json.dumps(item, ensure_ascii=False, separators=(",", ":")))
    if dropped > 0:
        _atomic_write_text(path, ("\n".join(kept) + "\n") if kept else "")
    return dropped


def record_key_decision(state: dict, entry: dict) -> None:
    ensure_state_extensions(state)
    if not is_key_decision(entry):
        return
    key_list = state["compacted_context"]["key_decisions"]
    signature = (entry.get("at"), entry.get("round"), entry.get("actor"), entry.get("action"), entry.get("reason"))
    for existing in key_list:
        if (
            existing.get("at"),
            existing.get("round"),
            existing.get("actor"),
            existing.get("action"),
            existing.get("reason"),
        ) == signature:
            return
    key_list.append(dict(entry))
    if len(key_list) > 20:
        del key_list[:-20]


def archive_superseded_plan(state_dir: Path, state: dict) -> bool:
    """Archive the current plan before overwriting it with a newer version."""
    ensure_state_extensions(state)
    plan = state.get("plan", {})
    if plan.get("version", 0) <= 0 or not plan.get("summary"):
        return False
    snapshot = dict(plan)
    append_history(state_dir, state, "archive:plan", "governor", snapshot)
    summary_line = f"v{plan['version']} ({plan.get('status', 'unknown')}): {plan['summary'][:120]}"
    plan_hist = state["compacted_context"]["plan_history"]
    plan_hist.append(summary_line)
    if len(plan_hist) > 8:
        del plan_hist[:-8]
    state["compacted_context"]["compacted_count"] += 1
    return True


def compact_state(
    state: dict,
    state_dir: Path,
    *,
    max_hot_closed_issues: int = 8,
    max_hot_evidence: int = 3,
    max_hot_decisions: int = 12,
) -> int:
    """Archive excess closed issues, old evidence, and routine decisions into history.jsonl."""
    ensure_state_extensions(state)
    archived = 0
    ctx = state["compacted_context"]

    # 1. Preserve all key decisions before trimming hot decisions.
    for entry in state.get("decisions", []):
        record_key_decision(state, entry)

    decisions = state.get("decisions", [])
    if len(decisions) > max_hot_decisions:
        overflow = decisions[:-max_hot_decisions]
        state["decisions"] = decisions[-max_hot_decisions:]
        for entry in overflow:
            append_history(state_dir, state, "archive:decision", "governor", entry)
            archived += 1

    # 2. Archive old closed/style issues while keeping ALL active issues in hot state.
    issues = state.get("issues", [])
    closed_indices = [
        idx for idx, issue in enumerate(issues)
        if issue.get("status") not in ACTIVE_STATUSES
    ]
    if len(closed_indices) > max_hot_closed_issues:
        to_archive_count = len(closed_indices) - max_hot_closed_issues
        archive_idx_set = set(closed_indices[:to_archive_count])
        remaining: list[dict] = []
        for idx, issue in enumerate(issues):
            if idx in archive_idx_set:
                append_history(state_dir, state, "archive:issue", "governor", issue)
                ctx["archived_issue_summaries"].append(
                    f"{issue['id']} ({issue['target']}/{issue['severity']}/{issue['status']}): {issue['summary'][:100]}"
                )
                archived += 1
            else:
                remaining.append(issue)
        state["issues"] = remaining
        if len(ctx["archived_issue_summaries"]) > 30:
            del ctx["archived_issue_summaries"][:-30]

    # 3. Archive old evidence entries while keeping latest max_hot_evidence intact.
    evidence_list = state.get("evidence", [])
    if len(evidence_list) > max_hot_evidence:
        overflow_ev = evidence_list[:-max_hot_evidence]
        state["evidence"] = evidence_list[-max_hot_evidence:]
        for ev in overflow_ev:
            append_history(state_dir, state, "archive:evidence", "governor", ev)
            results = ev.get("results", [])
            pass_cnt = sum(1 for r in results if r.get("passed"))
            ctx["evidence_summaries"].append(
                f"exec#{ev.get('execution_id')} (v{ev.get('plan_version')}): passed={ev.get('passed')} ({pass_cnt}/{len(results)})"
            )
            archived += 1
        if len(ctx["evidence_summaries"]) > 20:
            del ctx["evidence_summaries"][:-20]

    if archived:
        ctx["compacted_count"] += archived
    return archived


def find_archived_issue(state_dir: Path, issue_id: str, run_id: str | None = None) -> dict | None:
    """Reload a previously archived issue from history.jsonl by its stable ID."""
    path = history_path(state_dir)
    if not path.is_file():
        return None
    found: dict | None = None
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(item, dict) or item.get("event") != "archive:issue":
            continue
        if run_id is not None and item.get("run_id") != run_id:
            continue
        payload = item.get("payload")
        if isinstance(payload, dict) and payload.get("id") == issue_id:
            found = dict(payload)
    return found


def query_history(
    state_dir: Path,
    *,
    event: str | None = None,
    issue_id: str | None = None,
    since_seq: int | None = None,
    limit: int = 50,
    run_id: str | None = None,
) -> list[dict]:
    """Read and filter records from history.jsonl."""
    path = history_path(state_dir)
    if not path.is_file():
        return []
    rows: list[dict] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        if run_id is not None and item.get("run_id") != run_id:
            continue
        if since_seq is not None and int(item.get("seq", 0)) <= since_seq:
            continue
        if event and not str(item.get("event", "")).startswith(event):
            continue
        if issue_id:
            payload = item.get("payload", {})
            blob = json.dumps(payload, ensure_ascii=False)
            if issue_id not in blob:
                continue
        rows.append(item)
    if limit > 0:
        return rows[-limit:]
    return rows

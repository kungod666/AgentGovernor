"""Zero-intrusion Governor -> TriBody live monitoring bridge (Python stdlib)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time
from typing import Any
import urllib.error
import urllib.request

import governor as gov
import history as hist

DEFAULT_API = "http://127.0.0.1:8765"
BRIDGE_STATE_FILE = "bridge_state.json"

PHASE_MAP: dict[str, dict[str, Any]] = {
    "PLANNING": {"stage": "plan", "status": "in_progress", "owner": "hub", "progress": 20},
    "REPLANNING": {"stage": "plan", "status": "in_progress", "owner": "hub", "progress": 30},
    "PLAN_CHALLENGE": {"stage": "plan", "status": "review", "owner": "executor", "progress": 35},
    "IMPLEMENTING": {"stage": "execute", "status": "in_progress", "owner": "executor", "progress": 55},
    "VERIFYING": {"stage": "review", "status": "in_progress", "owner": "hub", "progress": 75},
    "CODE_REVIEW": {"stage": "review", "status": "review", "owner": "executor", "progress": 85},
    "DONE": {"stage": "done", "status": "done", "owner": "hub", "progress": 100, "receipt_verified": True},
    "ESCALATED_HUMAN_OR_CLAUDE": {"stage": "review", "status": "blocked", "owner": "advisor", "progress": 88, "receipt_verified": False},
    "ABORTED": {"stage": "review", "status": "blocked", "owner": "hub", "progress": 0, "receipt_verified": False},
}


def _post_json(api_url: str, path: str, payload: dict[str, Any], timeout: float = 3.0) -> dict[str, Any]:
    req = urllib.request.Request(
        f"{api_url.rstrip('/')}{path}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _get_json(api_url: str, path: str, timeout: float = 3.0) -> dict[str, Any]:
    with urllib.request.urlopen(f"{api_url.rstrip('/')}{path}", timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _build_notes(state: dict[str, Any]) -> str:
    hist.ensure_state_extensions(state)
    open_ids = [i["id"] for i in gov.active_issues(state)]
    parts = [
        f"Phase: {state['phase']}",
        f"Plan v{state['plan']['version']} ({state['plan']['status']})",
        f"Round {state['review_round']}/{state['max_rounds']}",
        f"Stagnant {state['stagnant_rounds']}/2",
        f"Vetoes {state['plan']['veto_count']}/{state['plan']['plan_veto_limit']}",
        f"Dispatches {state['dispatch_count']}/{state['max_dispatches']}",
    ]
    if open_ids:
        parts.append(f"Open: {','.join(open_ids)}")
    routing = state.get("routing")
    if isinstance(routing, dict):
        impl = routing.get("implementer", {})
        rev = routing.get("reviewer", {})
        parts.append(f"Route {routing.get('tier')}: {impl.get('model')}/{impl.get('effort')} -> {rev.get('model')}/{rev.get('effort')}")
    if state.get("stop_reason"):
        parts.append(f"Stop: {state['stop_reason']}")
    return " | ".join(parts)


def _satellite_for_phase(state: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """Return (session_id, role, label) for active phases, or (None, None, None) for terminal phases."""
    phase = state["phase"]
    tag = str(state["run_id"])[:6]
    if phase in ("DONE", "ABORTED"):
        return (None, None, None)
    if phase in ("PLANNING", "REPLANNING"):
        return (f"GOV-HUB-{tag}", "hub", f"web_gemini {phase.lower()} v{state['plan']['version'] + 1}")
    if phase == "PLAN_CHALLENGE":
        return (f"GOV-ASTRA-PLAN-{tag}", "executor", f"Astra 6.3 方案质疑 v{state['plan']['version']}")
    if phase == "IMPLEMENTING":
        routing = state.get("routing") or {}
        impl_model = routing.get("implementer", {}).get("model", "gpt-6.2-sol")
        prefix = "GOV-ASTRA-IMPL" if "astra" in str(impl_model) else "GOV-SOL"
        return (f"{prefix}-{tag}", "executor", f"{impl_model} 实施 #{state['execution']['execution_id'] + 1}")
    if phase == "VERIFYING":
        return (f"GOV-VERIFY-{tag}", "hub", f"Governor 客观验证 #{state['execution']['execution_id']}")
    if phase == "CODE_REVIEW":
        return (f"GOV-ASTRA-REV-{tag}", "executor", f"Astra 6.3 代码审稿 R{state['review_round'] + 1}")
    if phase == "ESCALATED_HUMAN_OR_CLAUDE":
        return (f"GOV-CLAUDE-{tag}", "advisor", f"熔断待介入 ({state.get('stop_reason') or 'escalated'})")
    return (None, None, None)


def _dispatch_for_phase(state: dict[str, Any]) -> dict[str, Any] | None:
    phase = state["phase"]
    title = state["goal"]["title"][:48]
    if phase == "PLAN_CHALLENGE":
        return {"source": "hub", "target": "executor", "kind": "dispatch", "status": "active",
                "summary": f"[Astra 方案质疑] {title} (v{state['plan']['version']})"}
    if phase == "IMPLEMENTING":
        routing = state.get("routing") or {}
        impl_model = routing.get("implementer", {}).get("model", "gpt-6.2-sol")
        return {"source": "hub", "target": "executor", "kind": "dispatch", "status": "active",
                "summary": f"[{impl_model} 派单] {title} (R{state['review_round']})"}
    if phase == "CODE_REVIEW":
        return {"source": "hub", "target": "executor", "kind": "dispatch", "status": "active",
                "summary": f"[Astra 代码审稿] {title} (exec#{state['execution']['execution_id']})"}
    if phase == "REPLANNING":
        return {"source": "executor", "target": "hub", "kind": "receipt", "status": "active",
                "summary": f"[打回重规划] {title} (vetoes={state['plan']['veto_count']}, R{state['review_round']})"}
    if phase == "DONE":
        return {"source": "executor", "target": "hub", "kind": "receipt", "status": "verified",
                "summary": f"[收敛完成] {title} ({state.get('stop_reason') or 'done'})"}
    if phase == "ESCALATED_HUMAN_OR_CLAUDE":
        return {"source": "hub", "target": "advisor", "kind": "consult", "status": "active",
                "summary": f"[熔断升级] {title} ({state.get('stop_reason') or 'escalated'})"}
    return None


def _load_bridge_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"runs": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("runs"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"runs": {}}


def sync_once(
    workspace: str | Path = ".",
    *,
    state_dir: str | Path | None = None,
    api_url: str = DEFAULT_API,
) -> dict[str, Any]:
    """Reconcile Governor state.json into TriBody HTTP API idempotently by run_id/seq."""
    governor = gov.Governor(workspace, state_dir)
    if not governor.state_path.is_file():
        return {"ok": True, "synced": False, "reason": "no_governor_state"}

    state = governor.load()
    run_id = state["run_id"]
    seq = int(state["history_seq"])
    phase = state["phase"]

    bpath = governor.state_dir / BRIDGE_STATE_FILE
    bstate = _load_bridge_state(bpath)
    run_rec = bstate["runs"].get(run_id, {
        "tribody_task_id": None,
        "last_seq": -1,
        "last_phase": None,
        "active_session": None,
        "escalation_decision_sent": False,
    })

    if run_rec["last_seq"] == seq and run_rec["last_phase"] == phase and run_rec["tribody_task_id"]:
        return {"ok": True, "synced": False, "online": True, "run_id": run_id, "seq": seq, "tribody_task_id": run_rec["tribody_task_id"]}

    try:
        health = _get_json(api_url, "/api/health")
        if not health.get("ok"):
            return {"ok": False, "synced": False, "online": False, "error": "unhealthy"}

        mapping = PHASE_MAP.get(phase, PHASE_MAP["IMPLEMENTING"])
        notes = _build_notes(state)
        project = governor.workspace.name or "governor"
        title = f"[Gov] {state['goal']['title']}"

        task_id = run_rec.get("tribody_task_id")
        if not task_id:
            created = _post_json(api_url, "/api/tasks", {
                "title": title,
                "owner": mapping["owner"],
                "project": project,
                "notes": notes,
                "track": "track2",
                "status": mapping["status"],
                "stage": mapping["stage"],
                "progress": mapping["progress"],
            })
            task_id = (created.get("task") or created)["task_id"]
            run_rec["tribody_task_id"] = task_id
            # Persist created task_id immediately so mid-sync retries never create duplicates.
            bstate["runs"][run_id] = run_rec
            gov.atomic_write(bpath, gov.json_text(bstate) + "\n")
        else:
            update_payload: dict[str, Any] = {
                "task_id": task_id,
                "owner": mapping["owner"],
                "status": mapping["status"],
                "stage": mapping["stage"],
                "progress": mapping["progress"],
                "notes": notes,
                "rework_count": state["review_round"],
            }
            if "receipt_verified" in mapping:
                update_payload["receipt_verified"] = mapping["receipt_verified"]
            _post_json(api_url, "/api/tasks/update", update_payload)

        # Revoke previous satellite cleanly before activating new phase satellite.
        next_sid, next_role, next_label = _satellite_for_phase(state)
        prev_active = run_rec.get("active_session")
        if isinstance(prev_active, dict) and prev_active.get("session_id") and prev_active["session_id"] != next_sid:
            _post_json(api_url, "/api/sessions", {
                "session_id": prev_active["session_id"],
                "role": prev_active["role"],
                "label": prev_active["label"],
                "status": "done",
                "task_id": task_id,
            })
            run_rec["active_session"] = None

        if next_sid and next_role and next_label:
            _post_json(api_url, "/api/sessions", {
                "session_id": next_sid,
                "role": next_role,
                "label": next_label,
                "status": "running",
                "task_id": task_id,
            })
            run_rec["active_session"] = {"session_id": next_sid, "role": next_role, "label": next_label}

        if phase != run_rec.get("last_phase"):
            disp = _dispatch_for_phase(state)
            if disp:
                _post_json(api_url, "/api/dispatches", {**disp, "task_id": task_id})

        if phase == "ESCALATED_HUMAN_OR_CLAUDE" and not run_rec.get("escalation_decision_sent"):
            _post_json(api_url, "/api/decisions", {
                "question": f"[Governor 熔断] {state['goal']['title']} ({state.get('stop_reason')})，请选择下一步：",
                "options": ["replan (交 web_gemini 重规划)", "implement (放行继续实施)", "abort (止损终止)"],
                "recommended": "replan (交 web_gemini 重规划)",
                "task_id": task_id,
            })
            run_rec["escalation_decision_sent"] = True
        elif phase != "ESCALATED_HUMAN_OR_CLAUDE":
            run_rec["escalation_decision_sent"] = False

        run_rec["last_seq"] = seq
        run_rec["last_phase"] = phase
        bstate["runs"][run_id] = run_rec
        gov.atomic_write(bpath, gov.json_text(bstate) + "\n")
        return {
            "ok": True,
            "synced": True,
            "online": True,
            "run_id": run_id,
            "seq": seq,
            "phase": phase,
            "tribody_task_id": task_id,
        }
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"ok": False, "synced": False, "online": False, "error": str(exc)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="零侵入 Governor -> TriBody 实时监控桥")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="同步一次并输出 JSON（默认）")
    mode.add_argument("--watch", action="store_true", help="循环监听并实时同步")
    parser.add_argument("--interval", type=float, default=1.0, help="轮询间隔秒数（默认 1.0）")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--api-url", default=DEFAULT_API)
    args = parser.parse_args(argv)

    try:
        while True:
            res = sync_once(args.workspace, state_dir=args.state_dir, api_url=args.api_url)
            if not args.watch or res.get("synced") or not res.get("ok"):
                print(json.dumps(res, ensure_ascii=False), flush=True)
            if not args.watch:
                return 0 if res.get("ok") else 1
            time.sleep(max(0.2, args.interval))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

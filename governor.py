#!/usr/bin/env python3
"""File-backed task governance for a multi-agent workflow (Python 3.10+)."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import hashlib
import json
import locale
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid

import history as hist


IGNORED_DIRS = {
    ".git", ".agents", "__pycache__", "node_modules", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".nox",
}
STATE_FILES = {"state.json", "TASK_STATE.md", ".governor.lock", hist.HISTORY_FILE, "bridge_state.json"}
ACTIVE = {"open", "claimed_fixed"}
NEXT_ACTION = {
    "PLANNING": "web_gemini: set-plan",
    "REPLANNING": "web_gemini: set-plan",
    "PLAN_CHALLENGE": "Astra: plan-review",
    "IMPLEMENTING": "Sol: record-exec",
    "VERIFYING": "Governor: verify",
    "CODE_REVIEW": "Astra: review",
    "ESCALATED_HUMAN_OR_CLAUDE": "human/Claude: resolve-escalation",
    "DONE": "任务已完成",
    "ABORTED": "任务已终止",
}


class GovernorError(Exception):
    """Invalid transition or invalid task input."""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2)


def digest_json(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def truncate_utf8(text, limit):
    return text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def compute_workspace_fingerprint(workspace, state_dir=None):
    """Hash sorted relative file paths and file contents, including untracked files.

    The optional state directory identifies generated Governor files to exclude.
    Directory symlinks are not traversed.
    """
    workspace = Path(workspace).resolve()
    state_dir = Path(state_dir).resolve() if state_dir is not None else workspace / ".agents" / "task_state"
    if not workspace.is_dir():
        raise GovernorError(f"工作区不存在或不是目录: {workspace}")

    def raise_walk_error(error):
        raise error

    entries = []
    for root, dirs, files in os.walk(workspace, onerror=raise_walk_error, followlinks=False):
        directory = Path(root)
        dirs[:] = [name for name in dirs if name.lower() not in IGNORED_DIRS
                   and not (getattr((directory / name).lstat(), "st_file_attributes", 0)
                            & stat.FILE_ATTRIBUTE_REPARSE_POINT)]
        for name in files:
            if directory == state_dir and (name in STATE_FILES or name.startswith(".governor-")):
                continue
            path = directory / name
            relative = path.relative_to(workspace).as_posix()
            hasher = hashlib.sha256()
            if path.is_symlink():
                hasher.update(b"symlink\0" + os.fsencode(os.readlink(path)))
                if path.is_file():
                    with path.open("rb") as stream:
                        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                            hasher.update(chunk)
            elif path.is_file():
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        hasher.update(chunk)
            else:
                continue
            entries.append((relative, hasher.hexdigest()))
    return digest_json(sorted(entries))


@contextmanager
def file_lock(path):
    """Lock a persistent file, independent of the atomically replaced state file."""
    with path.open("a+b", buffering=0) as stream:
        if os.name == "nt":
            import msvcrt

            if stream.seek(0, os.SEEK_END) == 0:
                stream.write(b"\0")
            while True:
                stream.seek(0)
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) and getattr(error, "winerror", None) != 33:
                        raise
                    time.sleep(0.05)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def atomic_write(path, content):
    """Stage and flush a sibling file before replacing the destination."""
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


def require(condition, message):
    if not condition:
        raise GovernorError(message)


def required_text(value, name):
    require(isinstance(value, str) and bool(value.strip()), f"{name} 不能为空")
    return value.strip()


def check_positive(value, name):
    require(isinstance(value, int) and value >= 1, f"{name} 必须是正整数")


def active_issues(state, target=None):
    return [issue for issue in state["issues"]
            if issue["severity"] == "substantive" and issue["status"] in ACTIVE
            and (target is None or issue["target"] == target)]


def add_issue(state, summary, source, target, severity, reason, round_number):
    hist.ensure_state_extensions(state)
    summary = required_text(summary, "问题摘要")
    seq = int(state["next_issue_seq"])
    state["next_issue_seq"] = seq + 1
    issue = {
        "id": f"ISS-{seq:03d}",
        "severity": severity, "target": target,
        "status": "open" if severity == "substantive" else "wontfix_style",
        "source": source, "summary": summary, "evidence": reason or "",
        "opened_round": round_number,
        "resolved_round": None if severity == "substantive" else round_number,
    }
    state["issues"].append(issue)
    return issue


def transition_issues(state, ids, allowed_statuses, new_status, round_number, target=None, state_dir=None):
    require(len(set(ids)) == len(ids), "同一问题 ID 不得重复提交")
    by_id = {issue["id"]: issue for issue in state["issues"]}
    reloaded = []
    changed = []
    for issue_id in ids:
        issue = by_id.get(issue_id)
        if issue is None and new_status == "open" and state_dir is not None:
            archived = hist.find_archived_issue(state_dir, issue_id, run_id=state.get("run_id"))
            if archived is not None:
                reloaded.append(archived)
                by_id[issue_id] = archived
                issue = archived
        require(issue is not None, f"未知问题: {issue_id}")
        require(issue["severity"] == "substantive" and issue["status"] in allowed_statuses,
                f"问题 {issue_id} 当前状态不可转为 {new_status}")
        require(target is None or issue["target"] == target, f"问题 {issue_id} 不是 {target} 类问题")
        changed.append(issue)
    # Apply mutations only after every ID in this batch passes validation.
    for archived in reloaded:
        state["issues"].append(archived)
    for issue in changed:
        issue["status"] = new_status
        issue["resolved_round"] = round_number if new_status == "resolved" else None
    return changed


def decide(state, actor, action, reason):
    entry = {"at": now(), "round": state["review_round"],
             "actor": actor, "action": action, "reason": reason}
    state["decisions"].append(entry)
    hist.record_key_decision(state, entry)
    return entry


def latest_evidence(state):
    return state["evidence"][-1] if state["evidence"] else None


def evidence_bound(state, fingerprint):
    evidence = latest_evidence(state)
    execution = state["execution"]
    return bool(evidence and fingerprint
                and state["plan"]["version"] == execution["plan_version"] == evidence["plan_version"]
                and execution["execution_id"] == evidence["execution_id"]
                and fingerprint == execution["workspace_fingerprint"] == evidence["workspace_fingerprint"]
                and fingerprint == evidence["workspace_fingerprint_after"]
                and digest_json(state["goal"]["verify_commands"]) == evidence["commands_fingerprint"])


def evidence_valid(state, fingerprint):
    return evidence_bound(state, fingerprint) and latest_evidence(state)["passed"]


def passed_commands(state, fingerprint):
    if not evidence_bound(state, fingerprint):
        return set()
    results = latest_evidence(state)["results"]
    return {result["command"] for result in results if result["passed"]} - {
        result["command"] for result in results if not result["passed"]}


def status_summary(state, fingerprint):
    hist.ensure_state_extensions(state)
    return {
        "run_id": state["run_id"],
        "history_seq": state["history_seq"],
        "phase": state["phase"],
        "plan_version": state["plan"]["version"],
        "execution_id": state["execution"]["execution_id"],
        "review_round": state["review_round"],
        "max_rounds": state["max_rounds"],
        "stagnant_rounds": state["stagnant_rounds"],
        "plan_veto_count": state["plan"]["veto_count"],
        "dispatch_count": state["dispatch_count"],
        "max_dispatches": state["max_dispatches"],
        "stop_reason": state["stop_reason"],
        "open_substantive_issues": [issue["id"] for issue in active_issues(state)],
        "evidence_valid": evidence_valid(state, fingerprint),
        "routing": state.get("routing"),
        "next_action": NEXT_ACTION[state["phase"]],
    }


@contextmanager
def windows_process(command, workspace, output):
    """Attach a gated shell launcher to a Windows Job before it can spawn children."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateJobObject.restype = wintypes.BOOL
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL

    class BasicLimits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_size_t),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_size_t), ("SchedulingClass", ctypes.c_size_t)]

    # Keep exact Win32 JOBOBJECT_BASIC_LIMIT_INFORMATION field widths (DWORD for ActiveProcessLimit/PriorityClass/SchedulingClass)
    class BasicLimitsExact(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BasicLimitsExact), ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    launcher = ("import subprocess, sys; "
                "sys.exit(subprocess.call(sys.argv[1], shell=True, stdin=subprocess.DEVNULL) "
                "if sys.stdin.buffer.read(1) == b'x' else 1)")
    try:
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        with subprocess.Popen([sys.executable, "-I", "-S", "-c", launcher, command], cwd=workspace,
                              stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT) as process:
            try:
                if not kernel.AssignProcessToJobObject(job, int(process._handle)):
                    raise ctypes.WinError(ctypes.get_last_error())
                process.stdin.write(b"x")
                process.stdin.close()
                yield process
            finally:
                kernel.TerminateJobObject(job, 1)
                if process.poll() is None:
                    process.kill()
                process.wait()
    finally:
        kernel.CloseHandle(job)


@contextmanager
def verification_process(command, workspace, output):
    if os.name == "nt":
        with windows_process(command, workspace, output) as process:
            yield process
    else:
        with subprocess.Popen(command, shell=True, cwd=workspace, stdout=output,
                              stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                              start_new_session=True) as process:
            try:
                yield process
            finally:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()


def run_command(command, workspace, state_dir, timeout):
    timed_out = False
    exit_code = None
    with tempfile.TemporaryFile(prefix=".governor-", dir=state_dir) as output:
        try:
            with verification_process(command, workspace, output) as process:
                try:
                    process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
            exit_code = process.returncode
        except OSError as error:
            output.write(str(error).encode("utf-8", errors="replace"))
        output.seek(0)
        data = output.read(2048)
        try:
            decoded = data.decode("utf-8")
        except UnicodeDecodeError:
            decoded = data.decode(locale.getpreferredencoding(False), errors="replace")
        excerpt = truncate_utf8(decoded, 2048)
    return {"command": command, "exit_code": exit_code, "passed": exit_code == 0 and not timed_out,
            "timed_out": timed_out, "output_excerpt": excerpt}


class Governor:
    def __init__(self, workspace=".", state_dir=None):
        self.workspace = Path(workspace).resolve()
        directory = Path(state_dir) if state_dir is not None else Path(".agents/task_state")
        self.state_dir = (self.workspace / directory).resolve()
        self.state_path = self.state_dir / "state.json"

    def fingerprint(self):
        return compute_workspace_fingerprint(self.workspace, self.state_dir)

    def load(self):
        require(self.state_path.is_file(), "任务尚未初始化，请先执行 init")
        return hist.ensure_state_extensions(json.loads(self.state_path.read_text(encoding="utf-8")))

    def save(self, state):
        markdown = render_state(state)
        atomic_write(self.state_path, json_text(state) + "\n")
        atomic_write(self.state_dir / "TASK_STATE.md", markdown)

    def execute(self, args):
        require(self.workspace.is_dir(), f"工作区不存在或不是目录: {self.workspace}")
        if args.command == "init":
            self.state_dir.mkdir(parents=True, exist_ok=True)
        else:
            require(self.state_path.is_file(), "任务尚未初始化，请先执行 init")
        with file_lock(self.state_dir / ".governor.lock"):
            if args.command == "init":
                require(args.force or not self.state_path.exists(), "任务已存在，覆盖须使用 --force")
                state = self.init(args)
                hist.reset_history_for_run(self.state_dir)
                event_info = ("init", "human", {"title": state["goal"]["title"], "max_rounds": state["max_rounds"]})
                superseded_plan = None
            else:
                state = self.load()
                if args.command == "status":
                    return status_summary(state, self.fingerprint() if state["evidence"] else None)
                if args.command == "render-brief":
                    return render_brief(state, args.role, self.fingerprint() if state["evidence"] else None)
                if args.command == "history":
                    return hist.query_history(
                        self.state_dir,
                        event=args.event,
                        issue_id=args.issue_id,
                        since_seq=args.since_seq,
                        limit=args.limit,
                        run_id=None if args.all_runs else state.get("run_id"),
                    )
                hist.recover_history(self.state_dir, state)
                if args.command == "compact":
                    archived = hist.compact_state(
                        state,
                        self.state_dir,
                        max_hot_closed_issues=args.max_closed_issues,
                        max_hot_evidence=args.max_evidence,
                        max_hot_decisions=args.max_decisions,
                    )
                    hist.append_history(self.state_dir, state, "compact", "governor", {"archived": archived})
                    self.save(state)
                    return {"archived": archived, "history_seq": state["history_seq"], "compacted_context": state["compacted_context"]}
                superseded_plan = None
                if args.command == "set-plan" and state["plan"]["version"] > 0 and state["plan"]["summary"]:
                    superseded_plan = dict(state["plan"])
                handler = getattr(self, args.command.replace("-", "_"))
                event_info = handler(state, args)

            if args.command == "verify":
                result = {**latest_evidence(state), "phase": state["phase"]}
            else:
                result = status_summary(state, self.fingerprint() if state["evidence"] else None)
                if state["phase"] == "DONE" and not result["evidence_valid"]:
                    self.unfinished_review(state)
                    state["decisions"][-1]["reason"] += f"；最终指纹变化 → {state['phase']}"
                    result = status_summary(state, None)

            if superseded_plan is not None:
                # Archive superseded plan before committing the new plan version.
                snap_holder = dict(state, plan=superseded_plan)
                hist.archive_superseded_plan(self.state_dir, snap_holder)
                state["history_seq"] = snap_holder["history_seq"]
            hist.compact_state(state, self.state_dir)
            if event_info is not None:
                ev_name, ev_actor, ev_payload = event_info
                hist.append_history(self.state_dir, state, ev_name, ev_actor, ev_payload)
            if args.command != "verify":
                result["history_seq"] = state["history_seq"]
                result["stop_reason"] = state["stop_reason"]
            self.save(state)
            return result

    @staticmethod
    def phase(state, *allowed):
        require(state["phase"] in allowed, f"当前阶段 {state['phase']} 不允许此命令（要求 {', '.join(allowed)}）")

    @staticmethod
    def version(actual, submitted, name):
        require(submitted is not None, f"必须提交 {name}")
        require(submitted == actual, f"{name} 已过期: 当前 {actual}，提交 {submitted}")

    @staticmethod
    def init(args):
        check_positive(args.max_rounds, "--max-rounds")
        check_positive(args.plan_veto_limit, "--plan-veto-limit")
        check_positive(args.max_dispatches, "--max-dispatches")
        state = {
            "run_id": uuid.uuid4().hex[:12],
            "history_seq": 0,
            "next_issue_seq": 1,
            "phase": "PLANNING",
            "review_round": 0,
            "max_rounds": args.max_rounds,
            "stagnant_rounds": 0,
            "dispatch_count": 0,
            "max_dispatches": args.max_dispatches,
            "stop_reason": None,
            "previous_passed_commands": [],
            "ever_passed_commands": [],
            "ever_resolved_issue_ids": [],
            "compacted_context": hist.default_compacted_context(),
            "routing": None,
            "goal": {"title": required_text(args.title, "--title"),
                     "raw_request": required_text(args.request, "--request"),
                     "constraints": args.constraint, "non_goals": args.non_goal,
                     "verify_commands": [required_text(command, "--verify-cmd") for command in args.verify_cmd]},
            "plan": {"version": 0, "summary": "", "decisions": [], "status": "pending",
                     "veto_count": 0, "plan_veto_limit": args.plan_veto_limit},
            "execution": {"execution_id": 0, "plan_version": 0, "summary": "", "changed_files": [],
                          "sol_thread_id": None, "workspace_fingerprint": None, "updated_at": None},
            "issues": [], "evidence": [], "decisions": [],
        }
        require(state["goal"]["verify_commands"], "至少需要一条验收命令")
        decide(state, "human", "init", "初始化任务")
        return state

    def set_plan(self, state, args):
        self.phase(state, "PLANNING", "REPLANNING")
        summary = Path(args.summary_file).read_text(encoding="utf-8-sig") if args.summary_file else args.summary
        plan = state["plan"]
        plan.update(version=plan["version"] + 1, summary=required_text(summary, "方案摘要"),
                    decisions=args.decision, status="in_review")
        state["dispatch_count"] += 1
        state["stop_reason"] = None
        state["phase"] = "PLAN_CHALLENGE"
        decide(state, args.actor, "set-plan", f"提交方案 v{plan['version']} 供 Astra 质疑")
        return ("set-plan", args.actor, {"plan_version": plan["version"], "decisions": list(args.decision)})

    def plan_review(self, state, args):
        self.phase(state, "PLAN_CHALLENGE")
        plan = state["plan"]
        self.version(plan["version"], args.plan_version, "plan_version")
        transition_issues(state, args.resolve, ACTIVE, "resolved", state["review_round"], target="plan")
        created_ids = []
        for summary in args.issue:
            created_ids.append(add_issue(state, summary, "astra_plan", "plan", "substantive", args.reason, state["review_round"])["id"])
        if args.verdict == "approve":
            require(not active_issues(state, "plan"), "仍有未关闭的实质方案问题")
            plan["status"] = "approved"
            state["phase"] = "IMPLEMENTING"
        else:
            if not args.issue:
                reason = required_text(args.reason, "否决必须提供实质方案问题或 --reason")
                created_ids.append(add_issue(state, reason, "astra_plan", "plan", "substantive", reason, state["review_round"])["id"])
            self.veto_plan(state)
        decide(state, "astra_plan", f"plan-review:{args.verdict}", args.reason or f"方案 {plan['status']}")
        return (f"plan-review:{args.verdict}", "astra_plan",
                {"plan_version": plan["version"], "resolved": list(args.resolve), "created": created_ids, "phase": state["phase"]})

    @staticmethod
    def veto_plan(state):
        plan = state["plan"]
        plan["veto_count"] += 1
        plan["status"] = "vetoed"
        if plan["veto_count"] >= plan["plan_veto_limit"]:
            state["phase"] = "ESCALATED_HUMAN_OR_CLAUDE"
            state["stop_reason"] = "plan_veto_limit_reached"
        elif state["review_round"] >= state["max_rounds"]:
            state["phase"] = "ESCALATED_HUMAN_OR_CLAUDE"
            state["stop_reason"] = "max_rounds_reached"
        elif state["dispatch_count"] >= state["max_dispatches"]:
            state["phase"] = "ESCALATED_HUMAN_OR_CLAUDE"
            state["stop_reason"] = "max_dispatches_reached"
        else:
            state["stagnant_rounds"] = 0
            state["phase"] = "REPLANNING"

    def record_exec(self, state, args):
        self.phase(state, "IMPLEMENTING")
        self.version(state["plan"]["version"], args.plan_version, "plan_version")
        execution = state["execution"]
        self.version(execution["execution_id"], args.previous_execution_id, "previous_execution_id")
        transition_issues(state, args.claimed_fixed, {"open"}, "claimed_fixed", state["review_round"], target="code")
        execution.update(execution_id=execution["execution_id"] + 1, plan_version=state["plan"]["version"],
                         summary=required_text(args.summary, "--summary"), changed_files=args.file,
                         sol_thread_id=args.thread_id, workspace_fingerprint=self.fingerprint(), updated_at=now())
        state["dispatch_count"] += 1
        state["phase"] = "VERIFYING"
        decide(state, "sol", "record-exec", execution["summary"])
        return ("record-exec", "sol",
                {"execution_id": execution["execution_id"], "files": list(args.file), "claimed_fixed": list(args.claimed_fixed)})

    def verify(self, state, args):
        self.phase(state, "VERIFYING")
        self.version(state["execution"]["execution_id"], args.execution_id, "execution_id")
        check_positive(args.timeout, "--timeout")
        commands = state["goal"]["verify_commands"]
        before = self.fingerprint()
        results = [run_command(command, self.workspace, self.state_dir, args.timeout) for command in commands]
        after = self.fingerprint()
        execution = state["execution"]
        passed = all(result["passed"] for result in results) and before == after == execution["workspace_fingerprint"]
        state["evidence"].append({"plan_version": state["plan"]["version"],
                                  "execution_id": execution["execution_id"],
                                  "workspace_fingerprint": before, "workspace_fingerprint_after": after,
                                  "commands_fingerprint": digest_json(commands), "passed": passed,
                                  "results": results, "recorded_at": now()})
        state["phase"] = "CODE_REVIEW"
        reason = "全部验收通过，工作树一致" if passed else "验收失败或工作树指纹不一致"
        decide(state, "governor", "verify", reason)
        return ("verify", "governor", {"execution_id": execution["execution_id"], "passed": passed})

    def review(self, state, args):
        self.phase(state, "CODE_REVIEW")
        self.version(state["execution"]["execution_id"], args.execution_id, "execution_id")
        require(not set(args.resolve).intersection(args.reopen), "同一问题不得同时关闭和重开")
        fingerprint = self.fingerprint()
        valid = evidence_valid(state, fingerprint)

        round_number = state["review_round"] + 1
        resolved = transition_issues(state, args.resolve, ACTIVE, "resolved", round_number, target="code")
        transition_issues(state, args.reopen, {"resolved"}, "open", round_number, target="code", state_dir=self.state_dir)
        issue_target = "plan" if args.veto_plan else "code"
        created_ids = []
        for summary in args.issue:
            created_ids.append(add_issue(state, summary, "astra_code", issue_target, "substantive", args.reason, round_number)["id"])
        if args.veto_plan and not args.issue:
            reason = required_text(args.reason, "否决必须提供实质方案问题或 --reason")
            created_ids.append(add_issue(state, reason, "astra_code", "plan", "substantive", reason, round_number)["id"])
        for summary in args.style:
            add_issue(state, summary, "astra_code", "code", "style", args.reason, round_number)
        require(args.verdict != "reject" or args.veto_plan or active_issues(state) or args.style or not valid,
                "无效 reject：合并后验收通过且无实质问题或风格意见")
        if args.verdict != "pass" or not valid or args.veto_plan:
            for issue in active_issues(state, "code"):
                if issue["status"] == "claimed_fixed":
                    issue["status"] = "open"

        state["review_round"] = round_number
        current_passed = passed_commands(state, fingerprint)
        ever_passed = set(state["ever_passed_commands"])
        ever_resolved = set(state["ever_resolved_issue_ids"])
        newly_resolved = [issue["id"] for issue in resolved if issue["id"] not in ever_resolved]
        newly_passed = current_passed - ever_passed
        if round_number == 1 or newly_resolved or newly_passed:
            state["stagnant_rounds"] = 0
        else:
            state["stagnant_rounds"] += 1
        state["previous_passed_commands"] = sorted(current_passed)
        state["ever_passed_commands"] = sorted(ever_passed | current_passed)
        state["ever_resolved_issue_ids"] = sorted(ever_resolved | {issue["id"] for issue in resolved})

        if args.veto_plan:
            self.veto_plan(state)
        elif not active_issues(state) and valid:
            if evidence_valid(state, self.fingerprint()):
                state["phase"] = "DONE"
                state["stop_reason"] = "style_only_pass" if (args.style and not args.issue) else "verified_pass"
            else:
                self.unfinished_review(state)
        else:
            self.unfinished_review(state)
        action = "review:veto-plan" if args.veto_plan else f"review:{args.verdict}"
        decide(state, "astra_code", action, f"{args.reason or '本轮审查'} → {state['phase']}")
        return (action, "astra_code", {
            "round": round_number, "resolved": list(args.resolve), "reopened": list(args.reopen),
            "created": created_ids, "phase": state["phase"], "stop_reason": state["stop_reason"],
        })

    @staticmethod
    def unfinished_review(state):
        if state["review_round"] >= state["max_rounds"]:
            state["phase"] = "ESCALATED_HUMAN_OR_CLAUDE"
            state["stop_reason"] = "max_rounds_reached"
        elif state["dispatch_count"] >= state["max_dispatches"]:
            state["phase"] = "ESCALATED_HUMAN_OR_CLAUDE"
            state["stop_reason"] = "max_dispatches_reached"
        elif state["stagnant_rounds"] >= 2:
            state["stagnant_rounds"] = 0
            state["phase"] = "REPLANNING"
            state["stop_reason"] = None
        else:
            state["phase"] = "IMPLEMENTING"
            state["stop_reason"] = None

    def resolve_escalation(self, state, args):
        self.phase(state, "ESCALATED_HUMAN_OR_CLAUDE")
        reason = required_text(args.reason, "--reason")
        check_positive(args.extra_rounds, "--extra-rounds")
        if args.action == "abort":
            state["phase"] = "ABORTED"
            state["stop_reason"] = "human_aborted"
        else:
            state["max_rounds"] = max(state["max_rounds"], state["review_round"]) + args.extra_rounds
            if state["dispatch_count"] >= state["max_dispatches"]:
                state["max_dispatches"] = state["dispatch_count"] + args.extra_rounds * 2
            plan = state["plan"]
            if plan["veto_count"] >= plan["plan_veto_limit"]:
                plan["plan_veto_limit"] = plan["veto_count"] + args.extra_rounds
            state["stagnant_rounds"] = 0
            state["stop_reason"] = None
            if args.action == "replan":
                state["phase"] = "REPLANNING"
            else:
                plan["status"] = "vetoed" if active_issues(state, "plan") else "approved"
                state["phase"] = "IMPLEMENTING"
        decide(state, args.actor, f"resolve-escalation:{args.action}", reason)
        return (f"resolve-escalation:{args.action}", args.actor, {"reason": reason, "phase": state["phase"]})

    def route(self, state, args):
        import router as route_mod

        decision = route_mod.decide_route(
            state,
            workspace=self.workspace,
            target_files=args.target_file,
            planned_files=args.planned_files,
            risk_tags=args.risk_tag,
            unknown_scope=args.unknown_scope,
            quotas_path=args.quotas_file,
            codex_sessions_dir=args.codex_sessions_dir,
            force_quota_pct=args.quota_pct,
        )
        state["routing"] = decision
        decide(
            state,
            "router",
            "route",
            f"static={decision['static_score']} esc={decision['escalation_level']} tier={decision['tier']} "
            f"impl={decision['implementer']['model']}/{decision['implementer']['effort']} "
            f"rev={decision['reviewer']['model']}/{decision['reviewer']['effort']} "
            f"quota={decision['quota']['status']}",
        )
        return ("route", "router", decision)


def field(label, value):
    if value is None or value == "":
        value = "（暂无）"
    elif isinstance(value, (list, dict)):
        value = json.dumps(value, ensure_ascii=False)
    elif isinstance(value, bool):
        value = str(value).lower()
    else:
        value = str(value)
    return f"- **{label}**  " + value.replace("\n", "\n  ")


def fields(record, keys=None):
    return [field(key, record[key]) for key in (keys if keys is not None else record)]


def issue_lines(issues):
    return [field(f"{issue['id']} ({issue['target']}/{issue['severity']}/{issue['status']})", issue["summary"])
            + ("\n  证据  " + issue["evidence"].replace("\n", "\n  ") if issue["evidence"] else "")
            for issue in issues] or ["- （无）"]


def render_state(state):
    """Render every public module and preserved compacted summaries."""
    hist.ensure_state_extensions(state)
    ctx = state["compacted_context"]
    lines = ["# TASK_STATE", "", "## 1. 任务目标", *fields(state["goal"]), "",
             "## 2. 当前方案", *fields(state["plan"])]
    if ctx["plan_history"]:
        lines.extend(["", "### 历史方案归档摘要", *[f"- {item}" for item in ctx["plan_history"]]])
    lines.extend(["", "## 3. 执行状态",
                  *fields(state, ("run_id", "phase", "review_round", "max_rounds", "stagnant_rounds",
                                  "dispatch_count", "max_dispatches", "stop_reason", "previous_passed_commands")),
                  *fields(state["execution"])])
    if state.get("routing"):
        lines.append(field("routing", state["routing"]))
    lines.extend(["", "## 4. 问题清单"])
    for issue in state["issues"]:
        lines.extend([f"### {issue['id']}", *fields(issue), ""])
    if not state["issues"]:
        lines.append("- （无）")
    if ctx["archived_issue_summaries"]:
        lines.extend(["", "### 已归档问题摘要", *[f"- {item}" for item in ctx["archived_issue_summaries"][-10:]]])
    lines.extend(["", "## 5. 验证证据"])
    for index, evidence in enumerate(state["evidence"], 1):
        lines.extend([f"### 验证 {index}", *fields(evidence, [key for key in evidence if key != "results"])])
        for result in evidence["results"]:
            lines.extend(["", *fields(result)])
    if not state["evidence"]:
        lines.append("- （无）")
    if ctx["evidence_summaries"]:
        lines.extend(["", "### 已归档验证摘要", *[f"- {item}" for item in ctx["evidence_summaries"][-10:]]])
    lines.extend(["", "## 6. 决策记录"])
    if ctx["key_decisions"]:
        lines.append("### 关键决策保留")
        for decision in ctx["key_decisions"]:
            lines.append(field(f"R{decision.get('round', 0)} {decision['actor']} / {decision['action']}", decision["reason"]))
    for decision in state["decisions"]:
        lines.extend(["", *fields(decision)])
    return "\n".join(lines) + "\n"


def brief_evidence(state, fingerprint, failures_only=False):
    evidence = latest_evidence(state)
    if not evidence:
        return ["- （尚无验证证据）"]
    lines = [field("证据绑定有效", evidence_bound(state, fingerprint)), field("全部验收通过", evidence_valid(state, fingerprint))]
    for result in evidence["results"]:
        if not failures_only or not result["passed"]:
            lines.append(field("命令", result["command"]))
            lines.append(field("结果", f"passed={result['passed']}, exit_code={result['exit_code']}, timed_out={result['timed_out']}"))
            if not result["passed"]:
                lines.append(field("输出摘录", result["output_excerpt"]))
    return lines


def bounded_section(title, lines, limit):
    content = f"\n## {title}\n" + "\n".join(lines) + "\n"
    if len(content.encode("utf-8")) <= limit:
        return content
    suffix = "\n…（已截断）\n"
    return truncate_utf8(content, limit - len(suffix.encode("utf-8"))) + suffix


def advisor_brief(state, fingerprint):
    """Reserve space for every category before clipping lengthy user content."""
    hist.ensure_state_extensions(state)
    goal, plan = state["goal"], state["plan"]
    header = ["[ADVISOR_BRIEF]", "# Claude 介入简报", *fields(state, ("phase", "review_round", "max_rounds", "stagnant_rounds")),
              *fields(plan, ("version", "status", "veto_count", "plan_veto_limit")), "- 评估实质缺陷并给出介入建议。"]
    key_decs = state["compacted_context"]["key_decisions"][-3:] or state["decisions"][-3:]
    decisions = [field(f"{entry['actor']} / {entry['action']}", entry["reason"]) for entry in key_decs]
    content = "\n".join(header) + "\n"
    content += bounded_section("任务目标", fields(goal), 500)
    content += bounded_section("当前方案", fields(plan, ("summary", "decisions")), 550)
    content += bounded_section("未关闭实质问题", issue_lines(active_issues(state)), 650)
    content += bounded_section("最近失败验收", brief_evidence(state, fingerprint, failures_only=True), 500)
    content += bounded_section("最近决策", decisions, 400)
    if len(content.encode("utf-8")) > 3072:
        suffix = "\n…（已截断）\n"
        content = truncate_utf8(content, 3072 - len(suffix.encode("utf-8"))) + suffix
    return content


def render_brief(state, role, fingerprint):
    hist.ensure_state_extensions(state)
    if role == "claude":
        return advisor_brief(state, fingerprint)
    goal, plan, execution = state["goal"], state["plan"], state["execution"]
    ctx = state["compacted_context"]
    lines = [f"# {role} 任务简报", *fields(state, ("phase", "review_round", "max_rounds")),
             "", "## 任务目标", *fields(goal)]
    lines.extend(["", "## 当前方案", *fields(plan, ("version", "status", "summary", "decisions"))])
    pending = active_issues(state)
    if role in ("astra_plan", "astra_code"):
        lines.extend(["", "## Astra 审查规则", "- Astra 拥有整体方案否决权；发现方案级实质缺陷时可否决并触发重规划。",
                      "- 禁止吹毛求疵；仅风格偏好不阻断收敛。实质问题须有具体依据。"])
    if role == "astra_plan":
        lines.extend(["", "## 待审实质问题", *issue_lines(pending)])
        for decision in reversed(ctx["key_decisions"] + state["decisions"]):
            if decision["action"] in ("plan-review:veto", "review:veto-plan"):
                lines.append(field("最近方案否决原因", decision["reason"]))
                break
    elif role == "sol":
        lines.extend(["", "## 待修实质问题", *issue_lines(pending), "", "## 最近失败验收",
                      *brief_evidence(state, fingerprint, failures_only=True),
                      field("sol_thread_id", execution["sol_thread_id"]),
                      field("previous_execution_id", execution["execution_id"]),
                      "- Sol 仅可声明 code 类问题 claimed_fixed，由 Astra 代码审查确认关闭；plan 类问题交方案审查。"])
    elif role == "astra_code":
        lines.extend(["", "## 本次执行", *fields(execution), "", "## 实质问题（含可重开的已关闭条目）",
                      *issue_lines([issue for issue in state["issues"] if issue["severity"] == "substantive"]),
                      "", "## 最近验证证据", *brief_evidence(state, fingerprint),
                      "- 逐项明确 resolve；复发 code 类问题使用原 ID reopen。plan 类问题仅由方案审查关闭。",
                      "- 否决方案时必须提交实质方案问题或 reason；本轮 issue 记为 plan 类问题。"])
    else:
        lines.extend(["", "## 收敛状态", *fields(state, ("stagnant_rounds", "dispatch_count", "max_dispatches", "stop_reason")),
                      *fields(plan, ("veto_count", "plan_veto_limit")), "", "## 未关闭实质问题", *issue_lines(pending),
                      "", "## 最近失败验收", *brief_evidence(state, fingerprint, failures_only=True)])
        if ctx["plan_history"]:
            lines.extend(["", "## 历史方案摘要", *[f"- {item}" for item in ctx["plan_history"][-4:]]])
        lines.append("")
        lines.append("## 关键与最近决策")
        merged_decisions = ctx["key_decisions"][-4:] + state["decisions"][-3:]
        seen = set()
        for decision in merged_decisions:
            sig = (decision.get("at"), decision.get("action"), decision.get("reason"))
            if sig not in seen:
                seen.add(sig)
                lines.append(field(f"{decision['actor']} / {decision['action']}", decision["reason"]))
    return "\n".join(lines) + "\n"


def build_parser():
    parser = argparse.ArgumentParser(description="多智能体任务治理与收敛状态机")

    def location_options(target, defaults):
        target.add_argument("--workspace", default="." if defaults else argparse.SUPPRESS, help="工作区路径")
        target.add_argument("--state-dir", default=None if defaults else argparse.SUPPRESS, help="状态目录（相对工作区或绝对路径）")

    location_options(parser, True)
    commands = parser.add_subparsers(dest="command", required=True)

    def sub(name, help_text):
        command = commands.add_parser(name, help=help_text)
        location_options(command, False)
        return command

    init = sub("init", "初始化任务")
    init.add_argument("--title", required=True)
    init.add_argument("--request", required=True)
    init.add_argument("--constraint", action="append", default=[])
    init.add_argument("--non-goal", action="append", default=[])
    init.add_argument("--verify-cmd", action="append", required=True)
    init.add_argument("--max-rounds", type=int, default=5)
    init.add_argument("--plan-veto-limit", type=int, default=3)
    init.add_argument("--max-dispatches", type=int, default=12)
    init.add_argument("--force", action="store_true")

    plan = sub("set-plan", "提交方案供 Astra 审查")
    summary = plan.add_mutually_exclusive_group(required=True)
    summary.add_argument("--summary")
    summary.add_argument("--summary-file")
    plan.add_argument("--decision", action="append", default=[])
    plan.add_argument("--actor", default="web_gemini")

    plan_review = sub("plan-review", "Astra 批准或否决方案")
    plan_review.add_argument("--plan-version", type=int, required=True)
    plan_review.add_argument("--verdict", required=True, choices=("approve", "veto"))
    plan_review.add_argument("--resolve", action="append", default=[])
    plan_review.add_argument("--issue", action="append", default=[])
    plan_review.add_argument("--reason", default="")

    execution = sub("record-exec", "Sol 提交实施记录")
    execution.add_argument("--plan-version", type=int, required=True)
    execution.add_argument("--previous-execution-id", type=int, required=True,
                           help="开始实施时已记录的 execution_id（首次为 0）")
    execution.add_argument("--summary", required=True)
    execution.add_argument("--file", action="append", default=[])
    execution.add_argument("--thread-id")
    execution.add_argument("--claimed-fixed", action="append", default=[])

    verify = sub("verify", "执行验收命令")
    verify.add_argument("--execution-id", type=int, required=True)
    verify.add_argument("--timeout", type=int, default=120)

    review = sub("review", "Astra 审查代码与裁决收敛")
    review.add_argument("--execution-id", type=int, required=True)
    review.add_argument("--verdict", required=True, choices=("pass", "reject"))
    review.add_argument("--veto-plan", action="store_true")
    for option in ("issue", "style", "resolve", "reopen"):
        review.add_argument(f"--{option}", action="append", default=[])
    review.add_argument("--reason", default="")

    escalation = sub("resolve-escalation", "人工或 Claude 裁决升级任务")
    escalation.add_argument("--action", choices=("replan", "implement", "abort"), required=True)
    escalation.add_argument("--extra-rounds", type=int, default=2)
    escalation.add_argument("--actor", default="human")
    escalation.add_argument("--reason", required=True)

    route = sub("route", "按静态指标、运行证据与实时额度自动分配 Sol 和 Astra")
    route.add_argument("--target-file", action="append", default=[], help="目标改动文件路径（用于 AST 复杂度、爆炸半径与单测探测）")
    route.add_argument("--planned-files", type=int, default=0, help="预计改动文件数")
    route.add_argument("--risk-tag", action="append", default=[], help="高风险标签（如 migration/security/concurrency/state_machine/algorithm）")
    route.add_argument("--unknown-scope", action="store_true", help="范围尚不明确时按高风险处理")
    route.add_argument("--quotas-file", default=None, help="TriBody quotas.json 路径")
    route.add_argument("--codex-sessions-dir", default=None, help="Codex sessions 目录（兜底直读最新 rate_limits）")
    route.add_argument("--quota-pct", type=float, default=None, help="显式覆盖可用额度百分比（测试或手动覆盖用）")

    compact = sub("compact", "手动压缩热状态并归档历史交互")
    compact.add_argument("--max-closed-issues", type=int, default=8)
    compact.add_argument("--max-evidence", type=int, default=3)
    compact.add_argument("--max-decisions", type=int, default=12)

    query = sub("history", "按序查询冷归档 history.jsonl")
    query.add_argument("--event", default=None)
    query.add_argument("--issue-id", default=None)
    query.add_argument("--since-seq", type=int, default=None)
    query.add_argument("--limit", type=int, default=50)
    query.add_argument("--all-runs", action="store_true")

    brief = sub("render-brief", "导出角色专属简报")
    brief.add_argument("--role", required=True, choices=("web_gemini", "sol", "astra_plan", "astra_code", "claude"))
    sub("status", "查看状态摘要")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        result = Governor(args.workspace, args.state_dir).execute(args)
    except (GovernorError, OSError, ValueError) as error:
        print(f"governor: {error}", file=sys.stderr)
        return 1
    sys.stdout.write(result if isinstance(result, str) else json_text(result) + "\n")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", newline="\n")
    raise SystemExit(main())

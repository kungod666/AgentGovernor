#!/usr/bin/env python3
"""Mirror codex-swarm tasks and Antigravity/Codex quotas into a local TriBody server."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import heapq
import http.client
import json
import math
import os
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TASKS = Path(tempfile.gettempdir()) / "codex-swarm" / "tasks"
DEFAULT_SESSIONS = Path.home() / ".codex" / "sessions"
DEFAULT_API = "http://127.0.0.1:8765"
TERMINAL = {"completed", "failed", "cancelled"}
UTC = dt.timezone.utc


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return default


def resolve_tasks_dir(explicit=None):
    directory = explicit or os.environ.get("CODEX_SWARM_TASK_DIR")
    if not directory:
        try:
            config = read_json(Path.home() / ".gemini/config/mcp_config.json", {})
            directory = config["mcpServers"]["codex-swarm"]["env"]["CODEX_SWARM_TASK_DIR"]
            if not isinstance(directory, str):
                directory = None
        except (KeyError, TypeError, OSError, ValueError):
            pass
    return Path(directory or DEFAULT_TASKS).expanduser()


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    f = tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False,
                                    mode="w", encoding="utf-8")
    tmp = Path(f.name)
    try:
        with f:
            json.dump(value, f, ensure_ascii=False)
            f.write("\n")
        for attempt in range(10):
            try:
                tmp.replace(path)
                return
            except PermissionError:  # A Windows reader may briefly hold the destination.
                if attempt == 9:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def writer_lock(data_dir):
    """Serialize concurrent watch/once writers. Closing also releases a crashed writer's lock."""
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / ".swarm-bridge.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def timestamp(value):
    if value is None:
        return None
    try:
        return dt.datetime.fromtimestamp(float(value), UTC)
    except (ValueError, TypeError, OverflowError, OSError):
        try:
            stamp = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return stamp.astimezone(UTC) if stamp.tzinfo else stamp.replace(tzinfo=UTC)
        except (ValueError, OverflowError):
            return None


def resolve_agy_bin(explicit=None):
    if explicit:
        return str(Path(explicit).expanduser())
    command = shutil.which("agy")
    if command:
        return command
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidate = Path(local) / "agy/bin/agy.exe"
        if candidate.is_file():
            return str(candidate)
    raise FileNotFoundError("agy not found. Set --agy-bin to its executable.")


def resolve_sessions_dir(explicit=None):
    if explicit:
        return Path(explicit).expanduser()
    if os.environ.get("CODEX_HOME"):
        return Path(os.environ["CODEX_HOME"]).expanduser() / "sessions"
    return DEFAULT_SESSIONS if DEFAULT_SESSIONS.is_dir() else Path.home() / ".codex/sessions"


def quota_row(role, source, primary, weekly=None, plan=None):
    """Window values are (remaining percentage, UTC reset). Prefer 5h on ties."""
    pct, reset = primary
    label = f"5h {round(pct)}%"
    if weekly is not None:
        label += f" · 周 {round(weekly[0])}%"
        if weekly[0] < pct:
            pct, reset = weekly
    if isinstance(plan, str) and plan.strip():
        label += f" ({plan.strip().title()})"
    return dict(role=role, source=source, remaining_pct=pct, resets_at=reset, window_label=label)


def is_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def parse_agy_usage(payload):
    groups = payload["command"]["data"]["groups"]
    windows = {"hub": {}, "advisor": {}}
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
            continue
        name = str(group.get("name", "")).casefold()
        for bucket in group["buckets"]:
            if not isinstance(bucket, dict):
                continue
            key = str(bucket.get("id", "")).casefold()
            if key.startswith("gemini-") or "gemini" in name:
                role = "hub"
            elif key.startswith("3p-") or "claude" in name:
                role = "advisor"
            else:
                continue
            window = bucket.get("window")
            fraction = bucket.get("remaining_fraction")
            reset = bucket.get("reset_time")
            if (window in ("5h", "weekly") and is_number(fraction) and 0 <= fraction <= 1
                    and isinstance(reset, str) and timestamp(reset) is not None):
                windows[role][window] = (round(fraction * 100, 1), reset)
    return [quota_row(role, "agy usage", pair["5h"], pair["weekly"])
            for role, pair in windows.items() if "5h" in pair and "weekly" in pair]


def agy_quotas(agy_bin):
    result = subprocess.run(
        [resolve_agy_bin(agy_bin), "usage", "--json"], stdin=subprocess.DEVNULL,
        capture_output=True, check=True, timeout=25,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    payload = json.loads(result.stdout)
    if not isinstance(payload, dict) or payload.get("status", "SUCCESS") != "SUCCESS":
        raise ValueError("agy usage returned an unsuccessful response")
    rows = parse_agy_usage(payload)
    if not rows:
        raise ValueError("No valid agy usage windows")
    return rows


def codex_window(window):
    if not isinstance(window, dict):
        return None
    used, reset = window.get("used_percent"), window.get("resets_at")
    if not is_number(used) or not is_number(reset):
        return None
    stamp = timestamp(reset)
    if stamp is None:
        return None
    return (round(max(0.0, min(100.0, 100.0 - used)), 1),
            stamp.isoformat().replace("+00:00", "Z"))


def parse_codex_quota(row):
    if not isinstance(row, dict) or row.get("type") != "event_msg":
        return None
    payload = row.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "token_count":
        return None
    limits = payload.get("rate_limits")
    if not isinstance(limits, dict):
        return None
    primary = codex_window(limits.get("primary"))
    weekly = codex_window(limits.get("secondary"))
    if primary is None or (limits.get("secondary") is not None and weekly is None):
        return None
    return quota_row("executor", "codex rollout", primary, weekly, limits.get("plan_type"))


def latest_rollout_quota(path):
    # Read backwards in blocks. Only decode candidate token events, never export
    # session text or retain large unrelated lines spanning multiple blocks.
    with path.open("rb") as stream:
        offset = stream.seek(0, os.SEEK_END)
        tail = b""
        while offset:
            size = min(offset, 65536)
            offset -= size
            stream.seek(offset)
            lines = (stream.read(size) + tail).split(b"\n")
            if offset:
                tail = lines.pop(0)[:65536]
            for line in reversed(lines):
                if b'"rate_limits"' not in line or b'"token_count"' not in line:
                    continue
                try:
                    quota = parse_codex_quota(json.loads(line))
                except (ValueError, RecursionError, OverflowError):
                    continue
                if quota:
                    return quota
    return None


def codex_quota(sessions_dir):
    def candidates():
        for path in resolve_sessions_dir(sessions_dir).rglob("*.jsonl"):
            try:
                yield path.stat().st_mtime_ns, path
            except OSError:
                continue

    # Rank by metadata only. A busy or malformed new log need not mask the
    # previous session, and an empty account must not trigger a full log replay.
    for _, path in heapq.nlargest(32, candidates()):
        try:
            row = latest_rollout_quota(path)
        except OSError:
            continue
        if row:
            return row
    raise ValueError("No recent Codex token_count with valid rate_limits")


def record_sample(history, row, now):
    sample = dict(at=now, remaining_pct=row["remaining_pct"], resets_at=row["resets_at"])
    rate = None
    # At short polling intervals, look back through consecutive decreases until
    # the baseline spans a minute. A flat reading or reset starts a new baseline.
    newer = sample
    for previous in reversed(history):
        if (previous["resets_at"] != sample["resets_at"]
                or previous["remaining_pct"] <= newer["remaining_pct"]
                or previous["at"] >= newer["at"]):
            break
        elapsed = now - previous["at"]
        if elapsed >= 60:
            rate = round((previous["remaining_pct"] - sample["remaining_pct"]) / (elapsed / 3600), 2)
            break
        newer = previous
    history.append(sample)
    del history[:-10]
    return rate


def json_lines(path):
    try:
        with path.open("rb") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(row, dict):
                    yield row
    except FileNotFoundError:
        return


def count_tokens(path):
    total = 0
    for row in json_lines(path):
        usage = row.get("usage")
        if row.get("type") == "turn.completed" and isinstance(usage, dict):
            for key in ("input_tokens", "output_tokens"):
                value = usage.get(key)
                if type(value) is int and value > 0:
                    total += value
    return total


def file_stamp(path):
    try:
        stat = path.stat()
        return [stat.st_mtime_ns, stat.st_size]
    except FileNotFoundError:
        return None


def task_fields(sid, meta):
    project = PureWindowsPath(str(meta.get("cwd") or "")).name or "codex-swarm"
    label = f"{meta.get('model') or 'codex-swarm'} · {project} [{sid}]"
    return dict(type="task", title=label, notes=f"codex-swarm:{sid}", owner="executor",
                project=project, track="track2", stage="execute", status="in_progress", progress=35)


def session(sid, label, status):
    return dict(type="session", session_id=f"SWARM-{sid}", role="executor", label=label, status=status)


def dispatch(label):
    return dict(type="dispatch", source="hub", target="executor", kind="dispatch",
                status="active", summary=f"Dispatch {label}")


def final_events(label, status, seconds, tokens):
    done = status == "completed"
    return [
        dict(type="task", status="done" if done else "blocked", stage="done" if done else "review",
             progress=100 if done else 80, receipt_verified=done),
        dict(type="dispatch", source="executor", target="hub", kind="receipt",
             status="active" if done else "failed",
             summary=f"{label} {status} · {seconds} · {tokens} tokens"),
    ]


class Bridge:
    """Keep one write-ahead batch so retries can reconcile even a lost POST response."""

    def __init__(self, data_dir, api_url):
        self.data = data_dir
        self.inbox = data_dir / "inbox"
        self.path = data_dir / "swarm-bridge-state.json"
        self.state = read_json(self.path, {"tasks": {}})
        self.tasks = self.state["tasks"]
        self.api = api_url.rstrip("/")
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.offline = False
        self.stats = dict(scanned=0, skipped=0, synced=0, queued=0)

    def request(self, endpoint, payload=None):
        if self.offline:
            return None
        body = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(self.api + "/api/" + endpoint, data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            with self.http.open(req, timeout=3) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                raise
        except (OSError, http.client.HTTPException, ValueError):
            pass
        self.offline = True
        return None

    def find_task(self, sid):
        return next((t for t in read_json(self.data / "tasks.json", [])
                     if t.get("notes") == f"codex-swarm:{sid}"), None)

    def inbox_path(self, name):
        if Path(name).name != name or not name.startswith("swarm-") or not name.endswith(".json"):
            raise ValueError("Invalid inbox filename in swarm bridge state")
        return self.inbox / name

    def token_event(self, day, delta):
        # The API overwrites all three columns. Include any earlier, unconsumed
        # absolute writes for this date as well as pre-existing non-swarm usage.
        series = read_json(self.data / "tokens.json", {}).get("series", [])
        row = next((r for r in series if r["date"] == day), {})
        executor = row.get("executor", 0)
        for entry in self.tasks.values():
            if entry.get("day") == day and entry.get("queued"):
                executor = max(executor, entry["target"])
        return dict(type="tokens", date=day, hub=row.get("hub", 0),
                    advisor=row.get("advisor", 0), executor=executor + delta)

    def remaining(self, sid, entry, events):
        """Check durable effects after interruption, including unbounded dispatch history."""
        task = self.find_task(sid)
        if task:
            entry["tribody_task_id"] = task["task_id"]
        summaries = {e["summary"] for e in events if e["type"] == "dispatch"}
        sent = {(r.get("kind"), r.get("summary")) for r in json_lines(self.data / "dispatches.jsonl")
                if r.get("summary") in summaries}
        result = []
        for event in events:
            if event["type"] == "task" and task:
                if "title" in event or all(task.get(k) == v for k, v in event.items() if k != "type"):
                    continue
            if event["type"] == "dispatch" and (event["kind"], event["summary"]) in sent:
                continue
            result.append(event)
        return result

    def deliver(self, recovering=False):
        batch = self.state["pending"]
        sid, entry, events = batch["id"], batch["entry"], batch["events"]
        path = self.inbox_path(batch["file"])
        if batch.get("supersedes"):
            # The journal already contains the replacement. Publish it with a
            # fresh timestamp so the collector applies daily totals in order.
            previous = self.inbox_path(batch["supersedes"])
            previous.unlink(missing_ok=True)
            recovering = True
        if recovering:
            events = self.remaining(sid, entry, events)
            if "inbox_events" in batch and read_json(path, None) == batch["inbox_events"]:
                events = []
                entry["queued"] = path.name
        for index, event in enumerate(events):
            kind = event["type"]
            payload = {k: v for k, v in event.items() if k != "type"}
            creating = kind == "task" and "title" in event
            if kind != "tokens" and not creating:
                payload["task_id"] = entry["tribody_task_id"]
            endpoint = {"task": "tasks" if creating else "tasks/update",
                        "dispatch": "dispatches", "session": "sessions", "tokens": "tokens"}[kind]
            reply = self.request(endpoint, payload)
            if reply is None:
                rest = self.remaining(sid, entry, events[index:])
                self.enqueue(path, entry, rest)
                break
            if creating:
                entry["tribody_task_id"] = reply["task"]["task_id"]
        self.tasks[sid] = entry
        del self.state["pending"]
        atomic_json(self.path, self.state)
        self.stats["synced"] += 1

    def enqueue(self, path, entry, events):
        # InboxCollector only assigns an ID on consumption. Collapse creation
        # and completion into one task, then bind the session on the next poll.
        items = []
        for event in events:
            kind = event["type"]
            if kind == "task" and not entry["tribody_task_id"]:
                previous = next((item for item in items if item["type"] == "task"), None)
                if previous:
                    previous.update(event)
                    continue
            item = dict(event)
            if kind != "tokens":
                item["task_id"] = entry["tribody_task_id"]
            items.append(item)
        if items:
            entry["queued"] = path.name
            self.state["pending"]["inbox_events"] = items
            atomic_json(self.path, self.state)
            atomic_json(path, items)
            self.stats["queued"] += 1

    def submit(self, sid, entry, events, supersedes=None):
        suffix = hashlib.sha256(sid.encode()).hexdigest()[:16]
        filename = f"swarm-{time.time_ns()}-{suffix}.json"
        self.state["pending"] = dict(id=sid, entry=entry, events=events, file=filename,
                                     supersedes=supersedes)
        atomic_json(self.path, self.state)
        self.deliver()

    def reconcile(self):
        if "pending" in self.state:
            self.deliver(recovering=True)
        queued = [(sid, e) for sid, e in self.tasks.items() if e.get("queued")]
        if not queued:
            return
        if any(self.inbox_path(e["queued"]).exists() for _, e in queued):
            self.request("state?demo=0")  # Let the server drain older writes before new POSTs.
        changed = False
        for sid, old in queued:
            if self.inbox_path(old["queued"]).exists():
                self.offline = True
                continue
            entry = dict(old)
            del entry["queued"]
            if entry["tribody_task_id"]:
                self.tasks[sid] = entry
                changed = True
                continue
            task = self.find_task(sid)
            if not task:
                raise ValueError(f"Inbox task missing for {sid}")
            entry["tribody_task_id"] = task["task_id"]
            running = entry["status"] == "running"
            events = [session(sid, task["title"], "running" if running else "done")]
            if not running:
                events.append(dict(type="task", receipt_verified=entry["status"] == "completed"))
            self.submit(sid, entry, events)
        if changed:
            atomic_json(self.path, self.state)

    def sync_task(self, path, meta):
        sid = str(meta.get("task_id") or path.stem).strip()
        status = meta.get("status", "running")
        if not sid or status not in ("running", *TERMINAL):
            self.stats["skipped"] += 1
            return
        old = self.tasks.get(sid, {})
        stdout = path.with_suffix(".stdout")
        finished = status in TERMINAL
        stamp = file_stamp(stdout) if finished else None
        if old.get("status") in TERMINAL and (not finished or stamp == old.get("stdout")):
            return
        if old and not finished:
            return

        task = task_fields(sid, meta)
        label = task["title"]
        entry = dict(status=status, tribody_task_id=old.get("tribody_task_id"))
        events = []
        # Carry forward a still-unconsumed running batch, retaining its dispatch.
        replace = old.get("queued") if old.get("status") == "running" else None
        if not old or replace:
            if not entry["tribody_task_id"]:
                events.append(task)
            events.extend([session(sid, label, "running"), dispatch(label)])
        if finished:
            start = timestamp(meta.get("started_at"))
            end = timestamp(meta.get("completed_at"))
            day = old.get("day") or (end or start or dt.datetime.now(UTC)).date().isoformat()
            seconds = f"{max(0, (end - start).total_seconds()):.1f}s" if start and end else "duration unknown"
            usage = count_tokens(stdout)
            # A final stdout line may arrive after the terminal .meta rewrite.
            if old.get("status") in TERMINAL and usage <= old["tokens"]:
                old["stdout"] = stamp
                atomic_json(self.path, self.state)
                return
            tokens = self.token_event(day, usage - old.get("tokens", 0))
            entry.update(day=day, tokens=usage, target=tokens["executor"], stdout=stamp)
            events.append(tokens)
            if old.get("status") not in TERMINAL:
                events.append(session(sid, label, "done"))
                events.extend(final_events(label, status, seconds, usage))
        self.submit(sid, entry, events, replace)


def sync_once(tasks_dir, data_dir, api_url=DEFAULT_API):
    with writer_lock(Path(data_dir)):
        bridge = Bridge(Path(data_dir), api_url)
        bridge.reconcile()
        for path in sorted(Path(tasks_dir).glob("*.meta")):
            bridge.stats["scanned"] += 1
            try:
                meta = read_json(path, None)
            except (OSError, ValueError):
                meta = None
            if isinstance(meta, dict) and meta:
                bridge.sync_task(path, meta)
            else:
                bridge.stats["skipped"] += 1
        return bridge.stats


def quota_error(source, exc):
    print(json.dumps({"quota_error": source, "error": str(exc)}), file=sys.stderr, flush=True)


def sync_quotas(data_dir, api_url=DEFAULT_API, agy_bin=None, codex_sessions_dir=None, *, now=None):
    """Return the number of roles delivered over HTTP or durably queued."""
    rows = []
    errors = {}

    def source_error(source, exc):
        # The Windows launcher hides stderr. Keep a compact diagnostic without
        # persisting command output, account details, or paths from exceptions.
        quota_error(source, exc)
        errors[source] = {"error": type(exc).__name__}
        if isinstance(exc, subprocess.CalledProcessError):
            errors[source]["exit_code"] = exc.returncode

    try:
        rows.append(codex_quota(codex_sessions_dir))
    except (OSError, ValueError) as exc:
        source_error("codex rollout", exc)
    try:
        rows.extend(agy_quotas(agy_bin))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, OverflowError, RecursionError) as exc:
        source_error("agy usage", exc)

    # Never hold the shared task writer lock during an external command, log
    # scan or network call. Reload state inside the lock to retain task updates.
    data_dir = Path(data_dir)
    with writer_lock(data_dir):
        bridge = Bridge(data_dir, api_url)
        histories = bridge.state.setdefault("quota_history", {})
        at = time.time() if now is None else now
        bridge.state["quota_errors"] = {key: dict(error, at=at) for key, error in errors.items()}
        for row in rows:
            history = histories.setdefault(row["role"], [])
            row["burn_rate_pct_per_h"] = record_sample(history, row, at)
        atomic_json(bridge.path, bridge.state)

    # Drain old snapshots before posting fresh values. While disconnected, keep
    # only the latest measurement per role rather than accumulating stale files.
    if rows and any(bridge.inbox.glob("swarm-quota-*.json")):
        bridge.request("state?demo=0")
    synced = 0
    for row in rows:
        try:
            if bridge.request("quotas", row) is None:
                path = bridge.inbox / f"swarm-quota-{row['role']}.json"
                atomic_json(path, {"type": "quota", **row})
            synced += 1
        except (OSError, ValueError) as exc:
            quota_error(row["role"], exc)
    return synced


def watch_quotas(stop, interval, *args):
    while not stop.is_set():
        deadline = time.monotonic() + interval
        try:
            sync_quotas(*args)
        except Exception as exc:
            # A bad sample must not permanently terminate the background worker.
            quota_error("watch", exc)
        stop.wait(max(0, deadline - time.monotonic()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="sync once and print JSON (default)")
    mode.add_argument("--watch", action="store_true", help="poll until interrupted")
    parser.add_argument("--interval", type=float, default=2.0, help="poll interval in seconds (default 2)")
    parser.add_argument("--tasks-dir", type=Path, help="override CODEX_SWARM_TASK_DIR and Gemini config")
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data", help="same data directory as TriBody")
    parser.add_argument("--api-url", default=DEFAULT_API, help=f"TriBody base URL (default {DEFAULT_API})")
    parser.add_argument("--quota-interval", type=float, default=180.0,
                        help="seconds between quota samples (default 180, 0 disables quotas)")
    parser.add_argument("--agy-bin", type=Path, help="path to the Antigravity agy executable")
    parser.add_argument("--codex-sessions-dir", type=Path, help="override CODEX_HOME/sessions")
    args = parser.parse_args()
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("--interval must be positive and finite")
    if not math.isfinite(args.quota_interval) or args.quota_interval < 0:
        parser.error("--quota-interval must be non-negative and finite")
    tasks_dir = resolve_tasks_dir(args.tasks_dir)
    data_dir = args.data_dir.expanduser()
    quota_args = (data_dir, args.api_url, args.agy_bin, args.codex_sessions_dir)
    stop = threading.Event()
    try:
        if args.watch and args.quota_interval:
            threading.Thread(target=watch_quotas, args=(stop, args.quota_interval, *quota_args),
                             name="swarm-quotas", daemon=True).start()
        while True:
            try:
                summary = sync_once(tasks_dir, data_dir, args.api_url)
                if not args.watch:
                    summary["quotas_synced"] = sync_quotas(*quota_args) if args.quota_interval else 0
                if not args.watch or summary["synced"]:
                    print(json.dumps(summary), flush=True)
            except (OSError, ValueError) as exc:
                print(json.dumps({"error": str(exc)}), file=sys.stderr, flush=True)
                if not args.watch:
                    return 1
            if not args.watch:
                return 0
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0
    finally:
        stop.set()


if __name__ == "__main__":
    sys.exit(main())

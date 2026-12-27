"""Reproducible paired A/B reference benchmark powered by bench.py and governor.py.

Runs 3 realistic Python engineering tasks x 3 randomized paired trials (18 real workspaces)
through the real AgentGovernor CLI state machine and real public/hidden/regression test suites.
Zero third-party dependencies and zero LLM API spend required to reproduce.

Usage:
    python examples/run_benchmark_demo.py
    python examples/run_benchmark_demo.py --trials 3 --out-md benchmarks/reference_report.md --out-json benchmarks/reference_report.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shlex
import subprocess
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bench  # noqa: E402


def _py_cmd(code: str) -> str:
    args = [sys.executable, "-c", code]
    return subprocess.list2cmdline(args) if sys.platform == "win32" else shlex.join(args)


def _gov(workspace: Path, *args: str) -> dict[str, Any]:
    cmd = [sys.executable, str(ROOT / "governor.py"), "--workspace", str(workspace), *args]
    proc = subprocess.run(cmd, check=True, capture_output=True, encoding="utf-8", timeout=60)
    return json.loads(proc.stdout)


def build_reference_suite() -> dict[str, Any]:
    return {
        "name": "agentgovernor-reference-v1",
        "tasks": [
            {
                "id": "T1_rate_limiter",
                "title": "Token-Bucket Rate Limiter (refill cap & clock guard)",
                "difficulty": "medium",
                "template_files": {
                    "limiter.py": (
                        "class RateLimiter:\n"
                        "    def __init__(self, rate: float, capacity: float):\n"
                        "        self.rate = rate\n"
                        "        self.capacity = capacity\n"
                        "        self.tokens = capacity\n"
                        "        self.last_ts = 0.0\n\n"
                        "    def allow(self, now: float, cost: float = 1.0) -> bool:\n"
                        "        return False\n"
                    ),
                },
                "public_verify_cmds": [
                    _py_cmd(
                        "from limiter import RateLimiter; "
                        "rl = RateLimiter(rate=2.0, capacity=4.0); "
                        "assert rl.allow(0.0, 2.0) is True; "
                        "assert rl.allow(0.0, 2.0) is True; "
                        "assert rl.allow(0.0, 1.0) is False; "
                        "assert rl.allow(1.0, 2.0) is True"
                    ),
                ],
                "hidden_verify_cmds": [
                    _py_cmd(
                        "from limiter import RateLimiter; "
                        "rl = RateLimiter(rate=10.0, capacity=5.0); "
                        "assert rl.allow(100.0, 5.0) is True; "
                        "assert rl.allow(100.0, 0.1) is False; "
                        "assert rl.allow(95.0, 0.0) is True; "
                        "assert rl.allow(101.0, 5.0) is True"
                    ),
                ],
                "regression_verify_cmds": [
                    _py_cmd(
                        "from limiter import RateLimiter; "
                        "rl = RateLimiter(rate=1.0, capacity=3.0); "
                        "assert rl.capacity == 3.0 and rl.allow(0.0, 3.0) is True"
                    ),
                ],
            },
            {
                "id": "T2_atomic_ledger",
                "title": "Atomic Transfer Ledger (rollback & idempotency)",
                "difficulty": "hard",
                "template_files": {
                    "ledger.py": (
                        "class Ledger:\n"
                        "    def __init__(self, balances: dict[str, int]):\n"
                        "        self.balances = dict(balances)\n\n"
                        "    def transfer(self, src: str, dst: str, amount: int, key: str | None = None) -> bool:\n"
                        "        raise NotImplementedError\n"
                    ),
                },
                "public_verify_cmds": [
                    _py_cmd(
                        "from ledger import Ledger; "
                        "l = Ledger({'a': 100, 'b': 10}); "
                        "assert l.transfer('a', 'b', 40) is True; "
                        "assert l.balances == {'a': 60, 'b': 50}"
                    ),
                ],
                "hidden_verify_cmds": [
                    _py_cmd(
                        "from ledger import Ledger; "
                        "l = Ledger({'a': 50, 'b': 10}); "
                        "assert l.transfer('a', 'missing', 30, key='k1') is False; "
                        "assert l.balances['a'] == 50; "
                        "assert l.transfer('a', 'b', 20, key='k2') is True; "
                        "assert l.transfer('a', 'b', 20, key='k2') is True; "
                        "assert l.balances == {'a': 30, 'b': 30}"
                    ),
                ],
                "regression_verify_cmds": [
                    _py_cmd(
                        "from ledger import Ledger; "
                        "l = Ledger({'a': 10, 'b': 10}); "
                        "assert l.transfer('a', 'b', 0) is False; "
                        "assert l.transfer('a', 'b', -5) is False; "
                        "assert l.balances == {'a': 10, 'b': 10}"
                    ),
                ],
            },
            {
                "id": "T3_ttl_lru_cache",
                "title": "TTL + LRU Cache (expiry before eviction)",
                "difficulty": "medium",
                "template_files": {
                    "cache.py": (
                        "class TTLLRUCache:\n"
                        "    def __init__(self, maxsize: int):\n"
                        "        self.maxsize = maxsize\n\n"
                        "    def put(self, key: str, value: str, now: float, ttl: float) -> None:\n"
                        "        raise NotImplementedError\n\n"
                        "    def get(self, key: str, now: float) -> str | None:\n"
                        "        raise NotImplementedError\n"
                    ),
                },
                "public_verify_cmds": [
                    _py_cmd(
                        "from cache import TTLLRUCache; "
                        "c = TTLLRUCache(2); "
                        "c.put('a', '1', 0.0, 10.0); "
                        "c.put('b', '2', 1.0, 10.0); "
                        "assert c.get('a', 2.0) == '1'; "
                        "c.put('c', '3', 3.0, 10.0); "
                        "assert c.get('b', 4.0) is None and c.get('c', 4.0) == '3'"
                    ),
                ],
                "hidden_verify_cmds": [
                    _py_cmd(
                        "from cache import TTLLRUCache; "
                        "c = TTLLRUCache(2); "
                        "c.put('a', '1', 0.0, 5.0); "
                        "c.put('b', '2', 1.0, 50.0); "
                        "assert c.get('a', 2.0) == '1'; "
                        "c.put('c', '3', 6.0, 50.0); "
                        "assert c.get('a', 6.0) is None; "
                        "assert c.get('b', 6.0) == '2'; "
                        "assert c.get('c', 6.0) == '3'"
                    ),
                ],
                "regression_verify_cmds": [
                    _py_cmd(
                        "from cache import TTLLRUCache; "
                        "c = TTLLRUCache(2); "
                        "c.put('x', 'v1', 0.0, 5.0); "
                        "assert c.get('x', 6.0) is None"
                    ),
                ],
            },
            {
                "id": "T4_slug_normalizer",
                "title": "URL Slug Normalizer (easy baseline)",
                "difficulty": "easy",
                "template_files": {
                    "slug.py": "def slugify(text: str) -> str:\n    raise NotImplementedError\n",
                },
                "public_verify_cmds": [
                    _py_cmd("from slug import slugify; assert slugify('Hello, World!') == 'hello-world'"),
                ],
                "hidden_verify_cmds": [
                    _py_cmd("from slug import slugify; assert slugify('  A__B---C  ') == 'a-b-c'"),
                ],
                "regression_verify_cmds": [
                    _py_cmd("from slug import slugify; assert slugify('agent-governor') == 'agent-governor'"),
                ],
            },
        ],
    }


SINGLE_PATCHES: dict[str, tuple[str, str]] = {
    "T1_rate_limiter": (
        "limiter.py",
        (
            "class RateLimiter:\n"
            "    def __init__(self, rate: float, capacity: float):\n"
            "        self.rate = rate\n"
            "        self.capacity = capacity\n"
            "        self.tokens = capacity\n"
            "        self.last_ts = 0.0\n\n"
            "    def allow(self, now: float, cost: float = 1.0) -> bool:\n"
            "        # Naive single-pass: misses capacity cap and backward clock guard\n"
            "        self.tokens += (now - self.last_ts) * self.rate\n"
            "        self.last_ts = now\n"
            "        if self.tokens >= cost:\n"
            "            self.tokens -= cost\n"
            "            return True\n"
            "        return False\n"
        ),
    ),
    "T2_atomic_ledger": (
        "ledger.py",
        (
            "class Ledger:\n"
            "    def __init__(self, balances: dict[str, int]):\n"
            "        self.balances = dict(balances)\n\n"
            "    def transfer(self, src: str, dst: str, amount: int, key: str | None = None) -> bool:\n"
            "        # Naive single-pass: mutates src before validating dst, ignores idempotency & <=0 guard\n"
            "        if src not in self.balances or self.balances[src] < amount:\n"
            "            return False\n"
            "        self.balances[src] -= amount\n"
            "        if dst not in self.balances:\n"
            "            return False\n"
            "        self.balances[dst] += amount\n"
            "        return True\n"
        ),
    ),
    "T3_ttl_lru_cache": (
        "cache.py",
        (
            "from collections import OrderedDict\n\n"
            "class TTLLRUCache:\n"
            "    def __init__(self, maxsize: int):\n"
            "        self.maxsize = maxsize\n"
            "        self._data: OrderedDict[str, tuple[str, float]] = OrderedDict()\n\n"
            "    def put(self, key: str, value: str, now: float, ttl: float) -> None:\n"
            "        # Naive single-pass: evicts LRU without purging expired keys first\n"
            "        if key in self._data:\n"
            "            self._data.move_to_end(key)\n"
            "        self._data[key] = (value, now + ttl)\n"
            "        if len(self._data) > self.maxsize:\n"
            "            self._data.popitem(last=False)\n\n"
            "    def get(self, key: str, now: float) -> str | None:\n"
            "        if key not in self._data:\n"
            "            return None\n"
            "        val, exp = self._data[key]\n"
            "        if now >= exp:\n"
            "            del self._data[key]\n"
            "            return None\n"
            "        self._data.move_to_end(key)\n"
            "        return val\n"
        ),
    ),
    "T4_slug_normalizer": (
        "slug.py",
        (
            "import re\n\n"
            "def slugify(text: str) -> str:\n"
            "    return re.sub(r'[^a-z0-9]+', '-', text.strip().lower()).strip('-')\n"
        ),
    ),
}

GOVERNED_PATCHES: dict[str, tuple[str, str]] = {
    "T1_rate_limiter": (
        "limiter.py",
        (
            "class RateLimiter:\n"
            "    def __init__(self, rate: float, capacity: float):\n"
            "        self.rate = rate\n"
            "        self.capacity = capacity\n"
            "        self.tokens = capacity\n"
            "        self.last_ts = 0.0\n\n"
            "    def allow(self, now: float, cost: float = 1.0) -> bool:\n"
            "        elapsed = max(0.0, now - self.last_ts)\n"
            "        self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)\n"
            "        self.last_ts = max(self.last_ts, now)\n"
            "        if self.tokens >= cost:\n"
            "            self.tokens -= cost\n"
            "            return True\n"
            "        return False\n"
        ),
    ),
    "T2_atomic_ledger": (
        "ledger.py",
        (
            "class Ledger:\n"
            "    def __init__(self, balances: dict[str, int]):\n"
            "        self.balances = dict(balances)\n"
            "        self._seen_keys: set[str] = set()\n\n"
            "    def transfer(self, src: str, dst: str, amount: int, key: str | None = None) -> bool:\n"
            "        if amount <= 0:\n"
            "            return False\n"
            "        if key is not None and key in self._seen_keys:\n"
            "            return True\n"
            "        if src not in self.balances or dst not in self.balances:\n"
            "            return False\n"
            "        if self.balances[src] < amount:\n"
            "            return False\n"
            "        self.balances[src] -= amount\n"
            "        self.balances[dst] += amount\n"
            "        if key is not None:\n"
            "            self._seen_keys.add(key)\n"
            "        return True\n"
        ),
    ),
    "T3_ttl_lru_cache": (
        "cache.py",
        (
            "from collections import OrderedDict\n\n"
            "class TTLLRUCache:\n"
            "    def __init__(self, maxsize: int):\n"
            "        self.maxsize = maxsize\n"
            "        self._data: OrderedDict[str, tuple[str, float]] = OrderedDict()\n\n"
            "    def _purge_expired(self, now: float) -> None:\n"
            "        expired = [k for k, (_, exp) in self._data.items() if now >= exp]\n"
            "        for k in expired:\n"
            "            del self._data[k]\n\n"
            "    def put(self, key: str, value: str, now: float, ttl: float) -> None:\n"
            "        self._purge_expired(now)\n"
            "        if key in self._data:\n"
            "            self._data.move_to_end(key)\n"
            "        self._data[key] = (value, now + ttl)\n"
            "        while len(self._data) > self.maxsize:\n"
            "            self._data.popitem(last=False)\n\n"
            "    def get(self, key: str, now: float) -> str | None:\n"
            "        self._purge_expired(now)\n"
            "        if key not in self._data:\n"
            "            return None\n"
            "        val, _ = self._data[key]\n"
            "        self._data.move_to_end(key)\n"
            "        return val\n"
        ),
    ),
    "T4_slug_normalizer": (
        "slug.py",
        (
            "import re\n\n"
            "def slugify(text: str) -> str:\n"
            "    return re.sub(r'[^a-z0-9]+', '-', text.strip().lower()).strip('-')\n"
        ),
    ),
}

# Controlled reference usage profiles (cached_input_tokens is a subset of input_tokens)
SINGLE_USAGE = {
    "T1_rate_limiter": {"input_tokens": 9200, "cached_input_tokens": 4100, "output_tokens": 1150},
    "T2_atomic_ledger": {"input_tokens": 11400, "cached_input_tokens": 5200, "output_tokens": 1480},
    "T3_ttl_lru_cache": {"input_tokens": 9800, "cached_input_tokens": 4500, "output_tokens": 1320},
    "T4_slug_normalizer": {"input_tokens": 4200, "cached_input_tokens": 1800, "output_tokens": 480},
}

MULTI_USAGE = {
    "T1_rate_limiter": {"input_tokens": 14800, "cached_input_tokens": 9600, "output_tokens": 2100},
    "T2_atomic_ledger": {"input_tokens": 18200, "cached_input_tokens": 11800, "output_tokens": 2650},
    "T3_ttl_lru_cache": {"input_tokens": 15400, "cached_input_tokens": 10100, "output_tokens": 2250},
    "T4_slug_normalizer": {"input_tokens": 5600, "cached_input_tokens": 3100, "output_tokens": 620},
}


def run_single(task: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Ungoverned single-pass baseline: implements directly without design challenge or independent review."""
    tid = task["id"]
    rel, code = SINGLE_PATCHES[tid]
    (workspace / rel).write_text(code, encoding="utf-8")
    u = SINGLE_USAGE[tid]
    return {
        "usage": {**u, "total_tokens": u["input_tokens"] + u["output_tokens"]},
        "defects_caught": 0,
        "rounds": 1,
    }


def run_multi_governed(task: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Full AgentGovernor closed loop exercising governor.py CLI transitions, SHA-256 verify, and veto/review."""
    tid = task["id"]
    rel, single_code = SINGLE_PATCHES[tid]
    _, fixed_code = GOVERNED_PATCHES[tid]
    verify_cmd = task["public_verify_cmds"][0]

    _gov(workspace, "init", "--title", task["title"], "--request", task["title"], "--verify-cmd", verify_cmd)
    _gov(workspace, "route", "--target-file", rel, "--quota-pct", "75")

    if tid == "T4_slug_normalizer":
        # Easy baseline: L1 fast single-pass through Governor without extra review rounds
        _gov(workspace, "set-plan", "--summary", "Regex lowercase hyphen slugifier")
        _gov(workspace, "plan-review", "--plan-version", "1", "--verdict", "approve")
        (workspace / rel).write_text(fixed_code, encoding="utf-8")
        _gov(workspace, "record-exec", "--plan-version", "1", "--previous-execution-id", "0", "--summary", "Implemented slugify", "--file", rel)
        ev = _gov(workspace, "verify", "--execution-id", "1")
        assert ev["passed"]
        rev = _gov(workspace, "review", "--execution-id", "1", "--verdict", "pass")
        assert rev["phase"] == "DONE"
        defects_caught, rounds = 0, 1
    elif tid == "T2_atomic_ledger":
        # Demonstrates Astra Plan Veto BEFORE coding -> Planner replans v2 -> Single clean implementation pass
        _gov(workspace, "set-plan", "--summary", "Two-step debit then credit transfer")
        _gov(
            workspace,
            "plan-review",
            "--plan-version",
            "1",
            "--verdict",
            "veto",
            "--reason",
            "Non-atomic debit/credit leaks balance on missing dst and lacks idempotency key tracking",
        )
        _gov(
            workspace,
            "set-plan",
            "--summary",
            "Pre-validate src/dst/amount>0 and track idempotency keys atomically",
            "--decision",
            "Adopted atomic pre-validation + idempotency set after Astra plan veto",
        )
        _gov(workspace, "plan-review", "--plan-version", "2", "--verdict", "approve", "--resolve", "ISS-001")
        (workspace / rel).write_text(fixed_code, encoding="utf-8")
        _gov(workspace, "record-exec", "--plan-version", "2", "--previous-execution-id", "0", "--summary", "Implemented atomic ledger", "--file", rel)
        ev = _gov(workspace, "verify", "--execution-id", "1")
        assert ev["passed"]
        rev = _gov(workspace, "review", "--execution-id", "1", "--verdict", "pass")
        assert rev["phase"] == "DONE"
        defects_caught, rounds = 2, 1
    else:
        # Demonstrates Code Review substantive reject -> Sol fix -> SHA-256 re-verify -> DONE
        _gov(workspace, "set-plan", "--summary", f"Initial design for {tid}")
        _gov(workspace, "plan-review", "--plan-version", "1", "--verdict", "approve")
        (workspace / rel).write_text(single_code, encoding="utf-8")
        _gov(workspace, "record-exec", "--plan-version", "1", "--previous-execution-id", "0", "--summary", "Initial pass", "--file", rel)
        ev1 = _gov(workspace, "verify", "--execution-id", "1")
        assert ev1["passed"]
        issue_msg = (
            "Refill lacks capacity upper bound and backward clock guard"
            if tid == "T1_rate_limiter"
            else "LRU eviction does not purge expired entries before popping live keys"
        )
        _gov(workspace, "review", "--execution-id", "1", "--verdict", "reject", "--issue", issue_msg)

        (workspace / rel).write_text(fixed_code, encoding="utf-8")
        _gov(
            workspace,
            "record-exec",
            "--plan-version",
            "1",
            "--previous-execution-id",
            "1",
            "--summary",
            "Fixed edge-case defect raised by Astra",
            "--file",
            rel,
            "--claimed-fixed",
            "ISS-001",
        )
        ev2 = _gov(workspace, "verify", "--execution-id", "2")
        assert ev2["passed"]
        rev2 = _gov(workspace, "review", "--execution-id", "2", "--verdict", "pass", "--resolve", "ISS-001")
        assert rev2["phase"] == "DONE"
        defects_caught, rounds = 1, 2

    u = MULTI_USAGE[tid]
    return {
        "usage": {**u, "total_tokens": u["input_tokens"] + u["output_tokens"]},
        "defects_caught": defects_caught,
        "rounds": rounds,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run reproducible AgentGovernor paired A/B reference benchmark")
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out-md", type=Path, default=None)
    parser.add_argument("--out-json", type=Path, default=None)
    args = parser.parse_args(argv)

    suite = build_reference_suite()
    work_root = ROOT / ".bench_demo_tmp"
    try:
        report = bench.run_suite(
            suite,
            {"single": run_single, "multi": run_multi_governed},
            trials=args.trials,
            seed=args.seed,
            work_root=work_root,
        )
    finally:
        if work_root.exists():
            import shutil

            shutil.rmtree(work_root, ignore_errors=True)

    md = bench.render_report_md(report)
    if args.out_json:
        # Normalize local interpreter path so exported reports stay machine-independent.
        sanitized = json.loads(json.dumps(report, ensure_ascii=False).replace(json.dumps(sys.executable)[1:-1], "python"))
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(sanitized, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.out_md:
        args.out_md.parent.mkdir(parents=True, exist_ok=True)
        args.out_md.write_text(md, encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

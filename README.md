<div align="center">

# AgentGovernor

**A Zero-Dependency Python Control Plane for Heterogeneous Multi-Agent Workflows**

*Stop multi-agent ping-pong loops, rubber-stamp reviews, stale test claims, and runaway token burn.*

[![CI](https://github.com/kungod666/AgentGovernor/actions/workflows/ci.yml/badge.svg)](https://github.com/kungod666/AgentGovernor/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Dependencies: Zero](https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-22c55e)](#)
[![Tests: 38](https://img.shields.io/badge/tests-38%20passing-10b981)](#running-tests)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](./LICENSE)

**English** | **[简体中文](./README_CN.md)**

</div>

---

<p align="center">
  <img src="./docs/assets/architecture-hero.svg" alt="AgentGovernor Heterogeneous Multi-Agent Architecture" width="100%" />
</p>

## Why AgentGovernor?

Most multi-agent setups are just **prompt chains with extra steps**: the planner hallucinates a flawed design, the coder faithfully implements the bug, the reviewer nitpicks variable names for 12 rounds, or an agent edits a file *after* running tests and claims "all green".

**AgentGovernor** replaces prompt-only coordination with a **deterministic, script-enforced governance state machine** built on **100% Python standard library** (zero third-party runtime dependencies, cross-platform Windows & POSIX):

- **Real Plan Veto Power (`--veto-plan`)** — Independent read-only reviewers can reject the *architecture itself* before a single line of code is written (or even after green tests), forcing structured replanning instead of polishing a broken design.
- **6 Hard Convergence Brakes** — Style-only comments never block shipping; empty rejections are refused; **strict monotonic progress** stops "fix A, break B" oscillation; automatic escalation locks the loop at 5 review rounds, 3 vetoes, or 12 dispatches.
- **Anti-Stale SHA-256 Verification** — The governor runs verification commands itself inside isolated subprocesses (Windows Job Objects / POSIX process groups) and binds the pass result to a workspace SHA-256 fingerprint. Touch one byte afterward and the evidence is automatically invalidated.
- **Context Compaction with WAL Safety** — No dumping full chat histories between models. Each role gets a minimal sliced brief (`render-brief --role ...`), while cold history is safely archived to `history.jsonl` with `fsync` + crash-tail recovery and non-colliding issue IDs (`ISS-001`, `ISS-002`, ...).
- **Objective AST + Churn Dynamic Routing** — Instead of guessing task difficulty from prompt buzzwords, `router.py` measures Python `ast` cyclomatic complexity, reverse-import blast radius, test coverage safety net, git churn, runtime failure evidence, and live quota freshness.

### How It Compares

| Capability | Prompt-Only Multi-Agent | Heavy Agent Frameworks | **AgentGovernor** |
|---|:---:|:---:|:---:|
| Runtime dependencies | None | Heavy SDKs / graphs | **Zero (Python 3.10+ stdlib only)** |
| Reviewer can **veto the overall plan** | Soft suggestion | Custom glue | **Hard-enforced (`REPLANNING` + `target=plan`)** |
| Anti-oscillation ("fix A, break B") | Loops until broke | Manual counters | **Strict monotonic progress tracking** |
| Proof tests match current workspace | Trust model output | Optional | **SHA-256 worktree fingerprint binding** |
| Context isolation & WAL compaction | Full chat dump | Memory plugins | **Role-sliced briefs + `history.jsonl` WAL** |
| Objective code-metric routing | Static model | Manual rules | **AST + blast radius + churn + quota freshness** |
| Built-in paired A/B evaluation (`bench.py`) | None | Separate tools | **Built-in randomized paired harness** |

---

## Real Closed-Loop Demo (`PLAN_CHALLENGE → VETO → REPLAN → VERIFY → DONE`)

Below is an actual captured run of `governor.py` governing an atomic ledger task where **Astra vetoes a non-atomic v1 plan before coding**, forcing a clean v2 replan and single-pass SHA-256 verified delivery:

<p align="center">
  <img src="./docs/assets/workflow-demo.svg" alt="AgentGovernor Real Closed-Loop Terminal Walkthrough" width="100%" />
</p>

---

## Reproducible Paired Benchmark (`bench.py`)

Tired of unverified benchmark charts? AgentGovernor ships a **1-command reproducible paired A/B harness** ([`examples/run_benchmark_demo.py`](./examples/run_benchmark_demo.py)) powered directly by [`bench.py`](./bench.py) and [`governor.py`](./governor.py).

Across **4 realistic Python engineering tasks × 3 randomized paired trials = 24 real workspace runs** (`seed=42`, full output in [`benchmarks/reference_report.md`](./benchmarks/reference_report.md)):

| Mode | Runs | Public Test Pass | Hidden Edge-Case Pass | Regressions | Avg Defects Caught | Median Loop Time | Total Tokens (Profile) | 5h Quota Delta |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `single` *(ungoverned single-pass)* | 12 | 100.0% | 25.0% | 3 | 0.00 | 0.0006 s | 117,090 | `N/A` |
| **`multi` *(AgentGovernor loop)*** | **12** | **100.0%** | **100.0%** | **0** | **1.00** | **3.4203 s** | **184,860** | `N/A` |
| **Paired Delta (`Multi − Single`)** | **12 pairs** | `0.0%` | **+75.0%** | **-3** | **+1.00** | `+3.4197 s` | `+6,540` *(median/run)* | `N/A` |

> **Transparency note**: This reference suite runs the **real `governor.py` CLI state machine** and **real `unittest` public/hidden/regression verifiers** on 24 isolated workspaces with deterministic reference agent patches & token profiles — so anyone can verify the exact table in ~1 minute with **zero API cost**:
> ```bash
> python examples/run_benchmark_demo.py --trials 3 --seed 42
> ```
> To benchmark live Codex / Claude / Gemini models, pass your own runner callbacks to `bench.run_suite(...)` or parse real Codex `turn.completed.usage` JSONL logs via `python bench.py tokens --stdout <task.stdout>` (deduplicated by byte offset, never double-counting `cached_input_tokens`, and honestly reporting `N/A` whenever account quota windows cross or overlap).

---

## Five Core Pillars

| Pillar | Module | What It Solves |
|---|---|---|
| **1. Convergence Engine** | [`governor.py`](./governor.py) | Deterministic 6-module task state (`state.json` + rebuilt `TASK_STATE.md`), plan veto priority, strict monotonic stagnation detection, SHA-256 workspace verification, Windows Job Object / POSIX group isolation, hard round/veto/dispatch caps. |
| **2. Context & WAL History** | [`history.py`](./history.py) | Cross-process file-locked WAL archive (`history.jsonl` + `fsync` + crash tail recovery), automatic hot-state compaction preserving `key_decisions`, monotonic `next_issue_seq`, and cold-archive `--reopen` resurrection by original ID. |
| **3. Objective Dynamic Router** | [`router.py`](./router.py) | Static code metrics (Python `ast` cyclomatic complexity & function size, reverse-import blast radius, matching test detection, `git log` churn) + runtime failure/stagnation escalation (`Sol medium → Sol high → Astra high → Astra xhigh`) + quota freshness checks. |
| **4. Paired Evaluation Harness** | [`bench.py`](./bench.py) | Randomized paired A/B evaluation on identical workspace snapshots, public/hidden/regression scoring, byte-offset deduplicated token accounting, rollout delta verification, and Markdown/JSON report generation. |
| **5. Zero-Intrusion Telemetry** | [`bridge.py`](./bridge.py)<br>[`integrations/tribody/`](./integrations/tribody/) | Optional idempotent HTTP bridge to [TriBody-Agents](https://github.com/AFangTeam/TriBody-Agents) (3D orbit visualization, distinct Sol/Astra/Claude satellites, offline reconnect safety, escalation decision cards). |

> Deep dive into state transitions, threat model, and design trade-offs: **[docs/ARCHITECTURE.md](./docs/ARCHITECTURE.md)**.

---

## Quick Start

Requires **Python 3.10+** — no `pip install` needed.

### 1. Run a Governed Multi-Agent Loop

```bash
# 1. Initialize task state with machine-verifiable acceptance commands
python governor.py --workspace ./my-project init \
  --title "Implement atomic ledger" \
  --request "Support rollback on invalid destination and idempotency keys" \
  --constraint "Python stdlib only" \
  --non-goal "Do not modify billing APIs" \
  --verify-cmd "python -m unittest discover -s tests -v"

# 2. Compute objective difficulty (AST complexity + blast radius + tests + git churn)
python governor.py --workspace ./my-project route --target-file ledger.py --risk-tag state_machine

# 3. Planner creates plan -> Reviewer challenges (approve or veto!)
python governor.py --workspace ./my-project render-brief --role web_gemini
python governor.py --workspace ./my-project set-plan --summary "Atomic pre-validation + idempotency set" --decision "Validate before mutating balances"
python governor.py --workspace ./my-project render-brief --role astra_plan
python governor.py --workspace ./my-project plan-review --plan-version 1 --verdict approve

# 4. Implementer executes -> Governor verifies with SHA-256 binding -> Reviewer signs off
python governor.py --workspace ./my-project render-brief --role sol
python governor.py --workspace ./my-project record-exec --plan-version 1 --previous-execution-id 0 --summary "Implemented atomic transfer" --file ledger.py
python governor.py --workspace ./my-project verify --execution-id 1 --timeout 120
python governor.py --workspace ./my-project render-brief --role astra_code
python governor.py --workspace ./my-project review --execution-id 1 --verdict pass

# Inspect live state, cold archive, or manually trigger compaction
python governor.py --workspace ./my-project status
python governor.py --workspace ./my-project history --limit 30
python governor.py --workspace ./my-project compact
```

### 2. Optional: Live Monitoring with TriBody-Agents

```bash
python bridge.py --workspace ./my-project --watch --interval 1.0 --api-url http://127.0.0.1:8765
```

### 3. Drop-In Agent Rules & MCP Templates

Ready-to-customize sanitized templates are included in:
- [`templates/AGENTS.template.md`](./templates/AGENTS.template.md) — Multi-agent collaboration & escalation rules for Antigravity / Codex / Gemini Web / Claude
- [`templates/mcp_config.example.json`](./templates/mcp_config.example.json) — Sanitized MCP server configuration example

---

## Repository Structure

```text
AgentGovernor/
├── governor.py                        # Core CLI & hard-constrained convergence state machine
├── history.py                         # WAL cold archive & automatic hot-state compaction
├── router.py                          # AST + blast-radius + churn + quota-aware dynamic router
├── bridge.py                          # Zero-intrusion Governor -> TriBody live telemetry bridge
├── bench.py                           # Paired A/B single-model vs multi-agent benchmark harness
├── examples/
│   └── run_benchmark_demo.py          # 1-command reproducible 24-run reference benchmark
├── benchmarks/
│   ├── reference_report.md            # Generated Markdown paired comparison report
│   └── reference_report.json          # Machine-readable benchmark output
├── docs/
│   ├── ARCHITECTURE.md                # Full design rationale & state machine deep dive
│   └── assets/                        # Vector architecture hero & real terminal demo SVGs
├── templates/
│   ├── AGENTS.template.md             # Sanitized global/workspace multi-agent rules template
│   └── mcp_config.example.json        # Sanitized MCP configuration template
├── integrations/
│   └── tribody/                       # Optional TriBody-Agents bridge & Windows launcher scripts
└── tests/                             # 38 stdlib unit & regression tests (CI-verified)
```

---

## Running Tests

```bash
python -m unittest discover -s tests -v
```

Covers convergence invariants, SHA-256 anti-stale verification, Windows Job Object / POSIX process isolation, WAL crash-tail recovery, monotonic anti-oscillation, AST static routing & runtime escalation, idempotent TriBody bridge sync, and deduplicated benchmark accounting (**38 unit tests**, tested in CI on Ubuntu & Windows).

---

## Acknowledgments & Ecosystem

- Async parallel Codex MCP execution backend: [TKasperczyk/codex-mcp-swarm](https://github.com/TKasperczyk/codex-mcp-swarm)
- Optional live dashboard & 3D orbit monitor: [AFangTeam/TriBody-Agents](https://github.com/AFangTeam/TriBody-Agents)

## License

[MIT](./LICENSE) — if AgentGovernor saves you from one multi-agent infinite loop, consider giving it a ⭐!

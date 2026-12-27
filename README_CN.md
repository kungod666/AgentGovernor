<div align="center">

# AgentGovernor

**纯 Python 3.10+ 标准库实现的异构多智能体强约束治理平台**

*终结多模型协作中的“死循环返工、互相吹捧走过场、陈旧测试造假、上下文爆炸与无底洞烧额度”。*

[![CI](https://github.com/kungod666/AgentGovernor/actions/workflows/ci.yml/badge.svg)](https://github.com/kungod666/AgentGovernor/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![零第三方依赖](https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-22c55e)](#)
[![38 项测试通过](https://img.shields.io/badge/tests-38%20passing-10b981)](#运行测试)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](./LICENSE)

**[English](./README.md)** | **简体中文**

</div>

---

<p align="center">
  <img src="./docs/assets/architecture-hero.svg" alt="AgentGovernor 异构多智能体治理架构" width="100%" />
</p>

## 为什么做 AgentGovernor？

绝大多数多智能体工作流本质上只是**加长版 Prompt 传话链**：规划者拍脑袋给出有缺陷的设计，执行者忠实地把坑写成代码，审稿人为了履行职责连续 10 轮挑命名风格，或者模型改完文件后口头宣称“测试已绿”。

**AgentGovernor** 用**零第三方依赖的确定性 Python 状态机**给多模型协作装上硬刹车与工程护栏（原生兼容 Windows / Linux / macOS）：

- **真正的整体方案否决权（`--veto-plan`）**：独立只读审稿者（如 Astra）不仅能抓代码 Bug，还能在**写代码前**或**即使测试全绿后**直接否决整体设计，强制退回 `REPLANNING` 重规划，杜绝“正确地实现错误设计”。
- **6 道硬收敛刹车**：仅风格/偏好建议（`--style`）自动记 `wontfix_style` 不阻断；空 `reject` 直接报错拦截；**严格单调进展判定**彻底杜绝“修 A 坏 B”振荡返工；默认超过 5 轮审查 / 3 次方案否决 / 12 次派单自动熔断并升级人工或稀缺顾问（Claude）。
- **防伪造 SHA-256 客观验证**：`verify` 由状态机在隔离进程树（Windows Job Object / POSIX 进程组）中亲跑验收命令，并将结果与当前工作树 SHA-256 指纹强绑定；测试后改动哪怕一个字节，证据自动失效。
- **角色上下文切片 + WAL 冷归档**：禁止把完整聊天记录塞给所有模型。每次派单通过 `render-brief --role ...` 仅投喂该角色最小必要切片，历史数据先写 `history.jsonl`（带 `fsync` 与崩溃截尾恢复）再自动压缩热状态，关键决策永久保留且缺陷编号单调不重号。
- **AST 静态指标 + 事中证据动态调度**：告别脆弱的文本关键词猜难度，基于目标代码 Python `ast` 圈复杂度、被 `import` 爆炸半径、测试安全网探测、git 变更热点与实时额度新鲜度自动选档，并在事中出现失败/停滞时自动升档。

### 对比一览

| 核心能力 | 纯 Prompt 多智能体 | 重型 Agent 框架 | **AgentGovernor** |
|---|:---:|:---:|:---:|
| 运行时依赖 | 无 | 重型 SDK / 依赖树 | **零依赖（仅 Python 3.10+ 标准库）** |
| 审稿人**直接否决整体方案** | 软建议 | 需手写胶水 | **状态机硬约束（`REPLANNING` + `target=plan`）** |
| 防“修 A 坏 B”循环振荡 | 烧到停为止 | 手动计数 | **严格单调进展追踪** |
| 客观测试与当前代码一致 | 依赖模型口头声称 | 可选 | **SHA-256 工作树指纹强绑定** |
| 上下文隔离与崩溃安全归档 | 传全量对话 | 外挂记忆插件 | **按角色最小切片 + `history.jsonl` WAL** |
| 代码级动态路由调度 | 固定模型 | 手写静态规则 | **AST 复杂度 + 爆炸半径 + Churn + 额度新鲜度** |
| 内置单/多模型配对基准（`bench.py`） | 无 | 需另搭框架 | **内置随机化配对对照评测器** |

---

## 真实闭环演示（`PLAN_CHALLENGE → VETO → REPLAN → VERIFY → DONE`）

下图来自 `governor.py` 真实运行记录：面对原子转账账本任务，**Astra 在编码前直接否决了非原子 v1 方案（建单 `ISS-001` 退回重规划）**，规划者改出预校验+幂等键 v2 方案，执行后经 SHA-256 客观验证一次通过：

<p align="center">
  <img src="./docs/assets/workflow-demo.svg" alt="AgentGovernor 真实闭环终端演示" width="100%" />
</p>

---

## 可一键复现的配对对比基准（`bench.py`）

仓库内置了由 [`bench.py`](./bench.py) 和 [`governor.py`](./governor.py) 真实驱动的 **1 命令可复现配对基准**（[`examples/run_benchmark_demo.py`](./examples/run_benchmark_demo.py)），在 **4 个真实 Python 工程任务 × 3 轮随机顺序配对对照 = 24 个隔离工作区** 上实测结果如下（完整报告见 [`benchmarks/reference_report.md`](./benchmarks/reference_report.md)）：

| 模式 | 样本数 | 公开测试通过率 | 隐藏边界测试通过率 | 引入回归数 | 平均拦截缺陷 | 耗时中位数 | Token 总量（参考档） | 5h 额度差 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `single` *（无治理单轮直出）* | 12 | 100.0% | 25.0% | 3 | 0.00 | 0.0006 s | 117,090 | `N/A` |
| **`multi` *（AgentGovernor 闭环）*** | **12** | **100.0%** | **100.0%** | **0** | **1.00** | **3.4203 s** | **184,860** | `N/A` |
| **配对差值（`Multi − Single`）** | **12 对** | `0.0%` | **+75.0%** | **-3** | **+1.00** | `+3.4197 s` | `+6,540` *（单次中位数）* | `N/A` |

> **透明说明**：上述参考基准在本地真实运行了 24 个工作区的 **`governor.py` 完整 CLI 状态机** 与 **真实公开/隐藏/回归 `unittest` 校验**，搭配确定性参考补丁与 Token 画像，因此任何人都可以零 API 费用在 1 分钟内 100% 复现完全一致的报表：
> ```bash
> python examples/run_benchmark_demo.py --trials 3 --seed 42
> ```
> 若需对线上真实 Codex / Claude / Gemini 模型跑实测对比，只需向 `bench.run_suite(...)` 传入你的实时 runner 回调，或通过 `python bench.py tokens --stdout <task.stdout>` 按字节偏移去重统计真实 `turn.completed.usage`（不重复累加 `cached_input_tokens`，跨重置窗或并发活动时诚实标注 `N/A`）。

---

## 五大核心模块

| 机制 | 模块文件 | 核心能力 |
|---|---|---|
| **1. 收敛状态机** | [`governor.py`](./governor.py) | 6 模块公共状态（`state.json` + 自动重建 `TASK_STATE.md`）、`--veto-plan` 最高优先、严格单调防振荡、SHA-256 工作树指纹防伪、Windows Job Object 进程隔离、5 轮/3 否决/12 派单硬熔断。 |
| **2. 上下文与 WAL** | [`history.py`](./history.py) | 跨进程独占锁写冷归档 `history.jsonl`（`fsync` + 崩溃截尾恢复）、自动热状态压缩并永久保留 `key_decisions`、单调递增 `next_issue_seq` 不重号、复发 `--reopen` 从冷归档按原 ID 回载。 |
| **3. 客观动态调度** | [`router.py`](./router.py) | Python `ast` 圈复杂度与函数长度 + 被 import 爆炸半径 + 测试安全网 + git churn 静态定起跑档，结合事中失败/停滞证据自动升档（`Sol medium → Sol high → Astra high → Astra xhigh`）与额度新鲜度校验。 |
| **4. 配对对照评估** | [`bench.py`](./bench.py) | 同工作区快照 + 固定随机种子配对跑 `single` vs `multi`，输出公开/隐藏/回归通过率、配对耗时差、去重 Token 统计与 Markdown/JSON 报告。 |
| **5. 零侵入可视化监控** | [`bridge.py`](./bridge.py)<br>[`integrations/tribody/`](./integrations/tribody/) | 可选对接 [TriBody-Agents](https://github.com/AFangTeam/TriBody-Agents) 本地 HTTP API，按 `run_id/seq` 幂等推送阶段、Sol/Astra/Claude 独立星盘卫星与熔断决策卡，断网重连不丢不重。 |

> 完整设计思想、状态流转图与工程权衡见 **[docs/ARCHITECTURE.md](./docs/ARCHITECTURE.md)**。

---

## 快速开始

仅需 **Python 3.10+**，无需 `pip install` 任何依赖。

### 1. 标准治理闭环

```bash
# 初始化任务与客观验收命令
python governor.py --workspace ./my-project init \
  --title "实现原子账本" \
  --request "支持目标账户不存在时原子回滚与幂等键去重" \
  --constraint "仅使用 Python 标准库" \
  --non-goal "不改账单模块" \
  --verify-cmd "python -m unittest discover -s tests -v"

# 客观难度评估与 Sol/Astra 自动分配（基于目标文件 AST 与爆炸半径）
python governor.py --workspace ./my-project route --target-file ledger.py --risk-tag state_machine

# 规划 -> Astra 前置方案质疑 -> Sol 实施 -> SHA-256 客观验证 -> Astra 独立审稿
python governor.py --workspace ./my-project render-brief --role web_gemini
python governor.py --workspace ./my-project set-plan --summary "预校验 + 幂等键原子转账" --decision "先校验全部前置条件再扣款"
python governor.py --workspace ./my-project render-brief --role astra_plan
python governor.py --workspace ./my-project plan-review --plan-version 1 --verdict approve

python governor.py --workspace ./my-project render-brief --role sol
python governor.py --workspace ./my-project record-exec --plan-version 1 --previous-execution-id 0 --summary "实现原子转账" --file ledger.py
python governor.py --workspace ./my-project verify --execution-id 1 --timeout 120
python governor.py --workspace ./my-project render-brief --role astra_code
python governor.py --workspace ./my-project review --execution-id 1 --verdict pass

# 查看状态 / 查询冷归档 / 手动压缩热状态
python governor.py --workspace ./my-project status
python governor.py --workspace ./my-project history --limit 30
python governor.py --workspace ./my-project compact
```

### 2. 实时监控联动（可选，对接 TriBody-Agents）

```bash
python bridge.py --workspace ./my-project --watch --interval 1.0 --api-url http://127.0.0.1:8765
```

### 3. 开箱即用的脱敏模板

- [`templates/AGENTS.template.md`](./templates/AGENTS.template.md) — 全局/项目级多智能体协作与降级规则模板
- [`templates/mcp_config.example.json`](./templates/mcp_config.example.json) — 脱敏 MCP 配置示例

---

## 运行测试

```bash
python -m unittest discover -s tests -v
```

覆盖收敛状态机、工作树 SHA-256 防伪、Windows Job Object 隔离、WAL 崩溃截尾恢复、严格单调防振荡、AST 静态路由与事中升档、TriBody 幂等桥接及配对基准统计共 **38 项自动化测试**（Ubuntu 与 Windows 双平台 CI 持续验证）。

---

## 致谢与生态集成

- 异步并行 Codex MCP 执行底座：[TKasperczyk/codex-mcp-swarm](https://github.com/TKasperczyk/codex-mcp-swarm)
- 网页监工台与 3D 星盘前端：[AFangTeam/TriBody-Agents](https://github.com/AFangTeam/TriBody-Agents)

## License

[MIT](./LICENSE) — 如果 AgentGovernor 帮你避开过哪怕一次多智能体死循环，欢迎点一颗 ⭐！

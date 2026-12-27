# AgentGovernor

**纯 Python 3.10+ 标准库实现的异构多智能体强约束治理平台**（零第三方运行时依赖，原生支持 Windows / POSIX）。

将多模型协作从松散的“单向传话链”升级为具备 **结构化上下文隔离、自动历史压缩、双向方案否决权、单调收敛防振荡、静态+事中自适应调度、配对对照评估与零侵入可视化监控** 的工程协作网络。

> 完整架构设计与权衡详解见 [docs/ARCHITECTURE.md](./docs/ARCHITECTURE.md)。

---

## 核心架构一览

```mermaid
flowchart LR
    U["用户"] --> O["本地调度胶水\nAntigravity / Gemini"]
    O --> P["Planner\nweb_gemini"]
    O --> E["Implementer\nCodex gpt-6.2-sol"]
    O --> R["Reviewer & Challenger\nCodex gpt-6.3-astra (read-only)"]
    O -. "审美 / >5轮熔断" .-> A["Advisor\nClaude Opus 5.5 (agy)"]
    O <--> G["AgentGovernor\ngovernor · history · router · bench"]
    G --> M["bridge.py\nTriBody 监工台 & 3D 星盘"]
```

---

## 五大核心机制与模块清单

| 机制 | 模块文件 | 核心能力 |
|---|---|---|
| **1. 上下文管理** | [`history.py`](./history.py) | 跨进程独占锁内先写 WAL 冷归档 `history.jsonl`（`fsync` + 崩溃截尾恢复），自动压缩旧方案、超限已闭缺陷、旧测试日志与常规决策，永久保留关键决策；持久化递增 `next_issue_seq` 不重号，复发 `--reopen` 自动从冷归档按原 ID 回载；`render-brief` 按角色切分最小上下文。 |
| **2. 收敛机制** | [`governor.py`](./governor.py) | 6 道硬刹车：Astra 整体方案否决（`--veto-plan`）最高优先；仅风格建议（`--style`）自动记 `wontfix_style` 不阻断；空 `reject` 报错拦截；严格单调进展防“修 A 坏 B”振荡（连续 2 轮停滞交 `web_gemini` 重规划且总轮次不清零）；默认 5 轮审查 / 3 次否决 / 12 次派单强制锁死 `ESCALATED_HUMAN_OR_CLAUDE`；`verify` 亲自跑测试并绑定工作树 SHA-256 指纹防陈旧证据。 |
| **3. 任务调度** | [`router.py`](./router.py) | 摒弃粗糙文本关键词猜难，改用 **目标文件静态度量**（Python `ast` 圈复杂度与函数长度、被 import 依赖爆炸半径、测试安全网探测、git 变更热点）定省流起跑档 + **事中失败/缺陷/停滞证据自适应升档**（`Sol medium → Sol high → Astra high → Astra xhigh`）+ **实时额度新鲜度校验**（拒用过期 `quotas.json`，自动回查 Codex `rollout-*.jsonl`）。 |
| **4. 评估系统** | [`bench.py`](./bench.py) | 同工作区快照副本 + 固定随机种子交叉对照跑 `single` vs `multi`，统计公开/隐藏/回归测试通过率、`perf_counter` 配对耗时差、按字节偏移去重 `turn.completed.usage`（不重复累加 `cached_input_tokens`）、rollout 末值减基线核对，以及仅限同 `limit_id` 同重置窗口的 `used_percent` 差值（跨窗/并发/缺样诚实标 `N/A`），自动输出 Markdown + JSON 对比报告。 |
| **5. 可视化监控** | [`bridge.py`](./bridge.py)<br>[`integrations/tribody/`](./integrations/tribody/) | 零侵入对接 [TriBody-Agents](https://github.com/AFangTeam/TriBody-Agents) 本地 HTTP API，按 `run_id/seq` 幂等推送阶段、轮次、停滞计数、路由分配、Sol/Astra 独立 3D 星盘卫星与熔断决策卡，断网重连不丢不重；附 `swarm_bridge.py` 实现 `codex-swarm` 任务与三角色真实额度自动同步。 |

---

## 目录结构

```text
AgentGovernor/
├── governor.py                  # 主 CLI 与强约束收敛状态机
├── history.py                   # WAL 归档与热状态自动压缩
├── router.py                    # 静态代码指标 + 事中证据自适应调度器
├── bridge.py                    # Governor -> TriBody 零侵入实时监控桥
├── bench.py                     # 单模型 vs 多智能体配对对照评测框架
├── docs/
│   └── ARCHITECTURE.md          # 架构设计、状态机流转与核心权衡详解
├── templates/
│   ├── AGENTS.template.md       # 脱敏后的全局/项目级多智能体规则模板
│   └── mcp_config.example.json  # 脱敏后的 MCP 配置示例
├── integrations/
│   └── tribody/                 # TriBody-Agents 遥测桥与一键启动适配脚本
└── tests/                       # 38 项纯标准库单元测试与回归套件
```

---

## 快速开始

### 1. 标准治理闭环

```powershell
# 初始化任务与客观验收命令
python governor.py --workspace <项目目录> init `
  --title "实现核心功能" `
  --request "原始需求描述" `
  --constraint "仅使用标准库" `
  --non-goal "不改无关模块" `
  --verify-cmd "python -m unittest discover -s tests -v"

# 客观难度评估与 Sol/Astra 自动分配（按目标文件算静态复杂度与爆炸半径）
python governor.py --workspace <项目目录> route --target-file app.py

# 规划 -> Astra 前置方案质疑 -> Sol 实施 -> 客观验证 -> Astra 独立审稿
python governor.py --workspace <项目目录> render-brief --role web_gemini
python governor.py --workspace <项目目录> set-plan --summary "方案与步骤" --decision "架构决策"
python governor.py --workspace <项目目录> render-brief --role astra_plan
python governor.py --workspace <项目目录> plan-review --plan-version 1 --verdict approve

python governor.py --workspace <项目目录> render-brief --role sol
python governor.py --workspace <项目目录> record-exec --plan-version 1 --previous-execution-id 0 --summary "改动摘要" --file app.py --thread-id sol-123
python governor.py --workspace <项目目录> verify --execution-id 1 --timeout 120
python governor.py --workspace <项目目录> render-brief --role astra_code
python governor.py --workspace <项目目录> review --execution-id 1 --verdict pass

# 查看状态 / 查询冷归档 / 手动压缩热状态
python governor.py --workspace <项目目录> status
python governor.py --workspace <项目目录> history --limit 30
python governor.py --workspace <项目目录> compact
```

### 2. 实时监控联动（可选，对接 TriBody-Agents）

```powershell
python bridge.py --workspace <项目目录> --watch --interval 1.0 --api-url http://127.0.0.1:8765
```

### 3. 单模型 vs 多智能体评估报告

```powershell
python bench.py tokens --stdout <task.stdout>
python bench.py report --input runs.json --out-md eval_report.md --out-json eval_report.json
```

### 4. 配置为全局协作规范

参考 [`templates/AGENTS.template.md`](./templates/AGENTS.template.md) 和 [`templates/mcp_config.example.json`](./templates/mcp_config.example.json)，将占位路径替换为你本机路径后即可直接接入 Antigravity / Codex / Gemini Web。

---

## 运行测试

要求 Python 3.10+，无需安装任何第三方包：

```powershell
python -m unittest discover -s tests -v
```

涵盖状态机收敛、工作树指纹防伪、Windows Job Object 进程树隔离、WAL 崩溃截尾恢复、防振荡单调进展、AST 静态路由与事中自适应升档、TriBody 断网重连幂等桥接以及配对评测统计等 **38 项自动化测试**。

---

## 致谢与生态集成

- 异步并行 Codex MCP 执行底座：[TKasperczyk/codex-mcp-swarm](https://github.com/TKasperczyk/codex-mcp-swarm)
- 网页监工台与 3D 星盘前端：[AFangTeam/TriBody-Agents](https://github.com/AFangTeam/TriBody-Agents)

## License

[MIT](./LICENSE)

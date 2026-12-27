# 异构多智能体治理架构与设计思路（Architecture）

## 1. 设计背景：为什么不能只靠“多开几个模型聊天”？

常见的多智能体尝试往往退化为**单向指挥链**或**失控返工循环**：
- **单向盲从**：主模型定方案、子模型照单写码，若顶层设计本身有误，子模型只是在“正确地执行一个错误的设计”；
- **上下文爆炸与认知污染**：让多个模型共享完整聊天记录，不仅 Token 成本飙升，还会让审稿模型受前序对话锚定效应影响而“顺着说好话”；
- **审稿吹毛求疵与修 A 坏 B 振荡**：缺乏硬边界时，审稿人会反复挑风格/命名毛病，或者执行模型在两个测试之间来回振荡，无限消耗额度；
- **口头验收失真**：依赖模型自述“测试已通过”，却忽略了陈旧测试结果或测试后又修改了代码。

**AgentGovernor** 将协作制度下沉为一套**零第三方依赖的确定性 Python 状态机与外围工具链**，实现 **「角色解耦 + 双向制衡 + 状态外置 + 客观验证 + 实时可观测」**。

---

## 2. 四层解耦全景架构

```mermaid
flowchart TB
    User["用户（提需求 / 关键节点拍板）"] --> Hub["第 1 层：本地调度胶水（Antigravity / Gemini）\nTrack 0 小改动直办 · Track 1 日志压缩 · 精准指路 · 验收汇报"]

    subgraph Models["第 2 层：异构多模型执行网络"]
        WebG["web_gemini (Planner)\n整体规划与重规划"]
        Sol["Codex gpt-6.2-sol (Implementer)\n主力编码、修复与 Worktree 并行"]
        Astra["Codex gpt-6.3-astra (Reviewer & Challenger)\n只读代码审稿 + 整体方案否决权"]
        Claude["Claude Opus 5.5 (Aesthetic & Escalation Advisor)\n审美定调 / 超 5 轮熔断兜底"]
    end

    subgraph Gov["第 3 层：脚本化治理内核（AgentGovernor，纯标准库）"]
        G["governor.py\n收敛状态机 & 工作树 SHA-256 防伪"]
        H["history.py\nWAL 归档 & 热状态自动压缩"]
        R["router.py\n静态代码度量 + 事中证据自适应调度"]
        B["bench.py\n单模型 vs 多智能体配对对照评估"]
    end

    subgraph Obs["第 4 层：零侵入可视化监控（TriBody-Agents）"]
        Br["bridge.py & swarm_bridge.py\n幂等 HTTP 同步 + 真实双窗口额度"]
        UI["网页监工台 / 3D 星盘 / 平板只读监工"]
    end

    Hub --> Gov
    Hub --> Models
    G <--> H
    G <--> R
    G --> Br --> UI
```

---

## 3. 五大核心机制的设计权衡

### 3.1 上下文管理：`history.py`（外置 6 模块公共状态 + 冷热分离压缩）

不让多个模型共享完整聊天历史，而是将单一事实源外置到 `<workspace>/.agents/task_state/state.json`（并自动全量重建可读的 `TASK_STATE.md`），严格分为 6 个结构化模块：

1. **任务目标（`goal`）**：原始需求、约束条件、`Non-goals`、客观验收命令集合；
2. **当前方案（`plan`）**：架构决策、`plan_version`、审批/否决状态与否决计数；
3. **执行状态（`execution`）**：`execution_id`、改动文件、Sol `thread_id`、工作树指纹；
4. **问题清单（`issues`）**：带稳定单调 ID（`ISS-001`）的缺陷记录，强制区分 `severity (substantive | style)` 与 `target (code | plan)`；
5. **验证证据（`evidence`）**：由 Governor 亲跑的客观测试输出、退出码与前后指纹；
6. **决策记录（`decisions`）**：每次接受/拒绝/否决/路由/升级的审计原因。

**自动压缩与防重号机制**：
- 每次写入都在跨进程独占锁内先向 `history.jsonl` 追加 WAL 记录并 `fsync`，再原子替换 `state.json`；若进程异常中断，下次加载按快照 `history_seq` 自动截尾恢复。
- 旧方案、超限已关闭缺陷、历史测试记录和常规决策自动归档至 `history.jsonl`；热状态永远保留**关键决策（`compacted_context.key_decisions`）+ 活跃缺陷 + 最新证据**。
- 使用持久化递增计数器 `next_issue_seq` 杜绝归档后问题 ID 重号；缺陷复发执行 `--reopen` 时自动从 `history.jsonl` 按原 ID 回载。
- 每个角色通过 `render-brief --role <web_gemini|sol|astra_plan|astra_code|claude>` 仅获取最小必要切片（`claude` 强制 `[ADVISOR_BRIEF]` 首行并严格截断在 `3072` 字节以内）。

---

### 3.2 收敛机制：`governor.py`（6 道硬刹车 + 方案否决最高优先）

```mermaid
stateDiagram-v2
    [*] --> PLANNING : init
    PLANNING --> PLAN_CHALLENGE : set-plan (web_gemini)
    PLAN_CHALLENGE --> IMPLEMENTING : plan-review approve
    PLAN_CHALLENGE --> REPLANNING : plan-review veto (<3)
    PLAN_CHALLENGE --> ESCALATED_HUMAN_OR_CLAUDE : veto >= 3
    REPLANNING --> PLAN_CHALLENGE : set-plan
    IMPLEMENTING --> VERIFYING : record-exec (Sol)
    VERIFYING --> CODE_REVIEW : verify (SHA-256 bound)
    CODE_REVIEW --> REPLANNING : --veto-plan 或 连续2轮无单调进展
    CODE_REVIEW --> DONE : 无实质问题 + 指纹匹配 + 验收全绿
    CODE_REVIEW --> IMPLEMENTING : 存在实质缺陷
    CODE_REVIEW --> ESCALATED_HUMAN_OR_CLAUDE : 第5轮未过 / 否决>=3 / 派单>=12
    ESCALATED_HUMAN_OR_CLAUDE --> REPLANNING : resolve-escalation replan
    ESCALATED_HUMAN_OR_CLAUDE --> IMPLEMENTING : resolve-escalation implement
    ESCALATED_HUMAN_OR_CLAUDE --> ABORTED : resolve-escalation abort
```

关键防失控设计：
1. **方案否决最高优先**：合并本轮审查结果后，若 Astra 提交 `--veto-plan`，即使代码与测试全绿也**绝不 `DONE`**，自动创建 `target="plan"` 实质问题打回 `REPLANNING`，且后续 `plan-review` 必须显式关闭所有方案问题才能放行。
2. **仅风格意见不阻断**：`--style` 自动记为 `wontfix_style`，满足客观验收即 `DONE`；合并后无实质问题且无风格意见的空 `reject` 直接报错拒绝写入。
3. **防振荡单调进展**：仅“历史首次通过某条失败验收命令（`ever_passed_commands`）”或“历史首次关闭某个实质缺陷 ID（`ever_resolved_issue_ids`）”才重置 `stagnant_rounds`；修 A 坏 B 或反复开关同一问题无法骗过停滞检测。
4. **累计轮次永不清零**：连续 2 轮停滞触发 `REPLANNING` 只重置停滞计数，**不重置累计 `review_round`**；达到 `max_rounds=5`、`plan_veto_limit=3` 或 `max_dispatches=12` 强制锁死并写入 `stop_reason`。
5. **证据防陈旧与版本防重放**：`verify` 亲自执行命令并绑定 `plan_version + execution_id + 工作树前后 SHA-256 指纹 + 命令集合指纹`；四条关键写命令强制携带版本代次（含 `record-exec --previous-execution-id`）；Windows 启动器以 `python -I -S` + Job Object 隔离导入路径并确保超时彻底杀掉整个进程树。

---

### 3.3 任务调度：`router.py`（静态代码度量 + 事中证据升档 + 额度新鲜度）

避免粗糙的“文本关键词猜难度”带来的误报与漏报，采用**三层漏斗**：
1. **客观静态起跑线（保守省流）**：对目标文件实测 Python `ast` 圈复杂度与函数长度、被其他非测试源码 import 的**依赖爆炸半径（fan-in）**、是否存在对应测试安全网、`git log` 变更热点以及显式声明的高风险标签，给出保守起跑档位（默认 `Sol medium` 起步，仅极高静态风险才直接起 `Astra high`）。
2. **事中运行证据自适应升档（最客观的难度信号）**：一旦运行中出现客观困难证据，自动逐级升级：
   - 出现测试失败或未关闭实质缺陷 → 升至 `Sol high`；
   - 出现停滞、方案被否决或第 2 轮仍未收敛 → 自动升至 **`Astra 6.3 high`**；
   - 第 3 轮或累计 2 次否决 → 升至 **`Astra 6.3 xhigh`**。
3. **额度新鲜度与安全护栏**：读取 `quotas.json` 时强校验 `synced_at` 与 `resets_at`，过期缓存直接拒用并回查最新 Codex `rollout-*.jsonl`；余量 `15%–30%` 限流降档并关闭并行 worktree，`<= 15%` 触发暂停 Codex、由中枢接管降级。

---

### 3.4 对比评估：`bench.py`（用数据校准多智能体是否划算）

- **同快照隔离对照**：对同一份初始工作区模板，以固定随机种子交叉运行 `single`（单模型基线）与 `multi`（多智能体闭环）各 `N` 次，消除缓存和时段波动偏差。
- **三维度硬指标**：
  - **质量**：公开测试通过率、隐藏测试通过率、回归引入数、审稿拦截缺陷数；
  - **耗时**：`perf_counter` 配对差中位数（超时计失败）；
  - **消耗**：按字节偏移去重累加 `turn.completed.usage`（`cached_input_tokens` 不重复计入总数），与 rollout 末值减基线核对；账户级 `used_percent` 仅在同 `limit_id` 同 `resets_at` 且无并发污染时计算差值，其余诚实标 `N/A`。

---

### 3.5 可视化监控：`bridge.py` & `integrations/tribody/`（零侵入实时大盘）

不修改任何上游 `TriBody-Agents` 或 `codex-mcp-swarm` 源码，全部通过独立桥接进程对接标准 HTTP API：
- `bridge.py` 按 `run_id / history_seq` 幂等同步 Governor 阶段、轮次、停滞计数、路由分配与熔断决策卡，并用独立会话卫星 ID（`GOV-SOL-*`、`GOV-ASTRA-PLAN-*`、`GOV-ASTRA-REV-*`、`GOV-CLAUDE-*`）在 3D 星盘上清晰区分角色，阶段切换时立刻撤销旧卫星防残影。
- `integrations/tribody/swarm_bridge.py` 额外提供 `codex-swarm` 任务监听与三角色双窗口真实额度自动同步。

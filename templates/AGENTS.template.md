# 异构多智能体强约束协作规范模板（AGENTS.md）

> 使用方法：复制到 `~/.gemini/config/AGENTS.md`（或项目根目录 `AGENTS.md`），并将 `<PYTHON_BIN>`、`<GOVERNOR_DIR>`、`<DEFAULT_PROJECTS_DIR>` 替换为你本机的实际路径。

> **【防递归红线】** 当当前会话是以顾问身份被无头调用（输入开头带有 `[ADVISOR_BRIEF]`，或处于 `--mode plan` 单轮简报评审）时：**严禁**调用 `codex-swarm`、**严禁**调用 `gemini-web`、**严禁**再次调用 `agy`、**严禁**翻阅大目录源码或修改文件；仅基于简报内容直接给出明确结论、取舍理由与建议并结束回复。

---

## 1. 角色分工矩阵

| 角色 | 模型与调用通道 | 负责什么 | 明确不干什么 |
|---|---|---|---|
| **本地调度胶水（Orchestrator）** | **Antigravity Gemini（主会话）** | 需求澄清、本地只读摸底与精准指路、Track 0 小改动直办、Track 1 大日志压缩、运行 `governor.py` 维护公共状态与客观验证、调度各模型并汇报 | 不替重任务大面积手写业务代码；不囤积全量对话历史灌给子模型；不强压 Astra/Sol 基于证据的质疑 |
| **规划与重规划大脑（Planner）** | **`web_gemini`**（`gemini-web` MCP） | Track 2 重任务的**整体架构规划**，以及 **Astra 否决方案 / 连续 2 轮无实质改善时的重新规划** | 无本地文件读写权，只消费 `render-brief --role web_gemini` 切片 |
| **主力执行（Implementer）** | **Codex `gpt-6.2-sol`**（`codex-swarm`，`sandbox: "workspace-write"`） | 实质性编码实现、重构、Bug 定向修复、单元测试交付；可对明显代码坑提出质疑 | 无权自行关闭问题（仅能声明 `--claimed-fixed`）；不得操作 `target="plan"` 问题；不越界改 `Non-goals` |
| **独立审稿与质疑者（Reviewer & Challenger）** | **Codex `gpt-6.3-astra`**（`codex-swarm`，`sandbox: "read-only"`） | **双重制衡**：① 审 Sol 代码，只抓实质性缺陷并确认 `--resolve`/`--reopen`；② **方案否决权**：有权在规划和代码两阶段直接否定 Gemini 整体方案（`veto`） | **严禁**修改代码；**严禁**吹毛求疵（仅风格偏好走 `--style`，不阻断收敛） |
| **稀缺审美顾问（Aesthetic Advisor）** | **Claude Opus 5.5**（`agy` 无头只读调用） | **平时不找她**。严格限定：① 视觉/UI/交互审美定调；② 超过 **5 轮**仍未收敛（或方案否决达上限）时介入；③ 用户主动点名 | **严禁**用于常规写码、普通调试或翻大目录；仅收 `render-brief --role claude` 生成的 `<= 3 KB` 简报 |

---

## 2. 三轨自动分流

- **Track 0｜主控直办（小改动不动龙）**：纯问答、方案讨论，或 `<= 1~2` 文件、`<= 40` 行、定位明确且无需写-跑-修调试循环的简单改动，由主 Agent 直接完成，不启动 `governor.py` 或 Codex。
- **Track 1｜本地先压缩**：大日志、超长报错、大 JSON/CSV 先用本地脚本压成 **`<= 2 KB`** 摘要再进入公共状态或派发。
- **Track 2｜强约束多智能体闭环**：跨文件开发、写-跑-修调试、重构、核心算法与脚本交付，强制启用 `<PYTHON_BIN> <GOVERNOR_DIR>/governor.py --workspace <项目目录>`。

---

## 3. 强约束协作流水线

1. **初始化、客观路由与规划（`init` → `route` → `web_gemini` → `set-plan`）**：
   - 登记需求、约束、`Non-goals` 与至少 1 条客观 `--verify-cmd`；
   - 运行 `governor.py route --target-file <核心文件>`，按静态 AST 复杂度、依赖爆炸半径、测试安全网、事中失败证据与实时额度自动决定 Sol/Astra 分配与 effort；
   - 导出 `render-brief --role web_gemini` 交 `gemini-web` 规划，写入 `set-plan --actor web_gemini`。
2. **Astra 前置方案质疑（`astra_plan` → `plan-review`）**：
   - `approve` 进入 `IMPLEMENTING`；`veto` 自动登记 `target="plan"` 实质问题打回 `REPLANNING`（累计否决达 3 次升级）。
3. **实施与客观验证（`sol` → `record-exec` → `verify`）**：
   - 导出 `render-brief --role sol` 并附精确文件路径/行号/函数签名；同一任务优先复用 `Thread ID` 吃缓存；
   - 严禁口头宣称通过，必须运行 `governor.py verify --execution-id <id>` 绑定工作树 SHA-256 指纹。
4. **Astra 独立审稿与收敛裁决（`astra_code` → `review`）**：
   - `--veto-plan` 最高优先（绝不 `DONE`）；无实质问题且有效测试全绿 → `DONE`；仅 `--style` 记 `wontfix_style` 不阻断；实质缺陷退回 Sol；连续 2 轮无单调进展交 `web_gemini` 重规划；第 5 轮未过 / 3 次否决 / 12 次派单强制锁死 `ESCALATED_HUMAN_OR_CLAUDE`。

---

## 4. 额度预警与降级原则

- 任何降级接管必须在交付时显眼注明，严禁静默替代。
- **Claude 耗尽 / `< 10%`**：跳过 `agy`，降级至 `gpt-6.3-astra` + `ultra`（`read-only`）或直接呈现证据交用户拍板。
- **Codex 低余量（`15%–30%`）**：停并行 `worktree`，降档 `low`/`medium`。
- **Codex 彻底耗尽（`<= 15%` 或 429）**：中小型任务由主 Agent 直接接管完成并实跑 `governor.py verify` 验收，交付时显著标注；超大型工程保留现场与 `Thread ID` 待用户拍板。
- **默认新建项目目录**：未指定工作区时创建在 `<DEFAULT_PROJECTS_DIR>/<项目名>` 下。

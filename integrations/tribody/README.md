# TriBody-Agents 零侵入适配脚本

本目录提供与开源项目 [AFangTeam/TriBody-Agents](https://github.com/AFangTeam/TriBody-Agents) 及 [TKasperczyk/codex-mcp-swarm](https://github.com/TKasperczyk/codex-mcp-swarm) 对接的独立桥接脚本（不包含任何 TriBody 上游源码）。

## 包含文件

- `swarm_bridge.py`：监听 `codex-mcp-swarm` 任务目录（`CODEX_SWARM_TASK_DIR` 或 `~/.gemini/config/mcp_config.json`），实时将任务状态、3D 星盘卫星、光流、Token 消耗以及三角色真实官方额度（`agy usage --json` + Codex `rollout-*.jsonl` `rate_limits`）幂等同步到 TriBody 本地 HTTP API（离线自动降级写入 `data/inbox/`）。
- `start-all.ps1`：Windows PowerShell 5.1+ 一键启动脚本，同时拉起 `tribody serve` 与 `scripts/swarm_bridge.py --watch`（支持 `-Open`、`-Target orbit|cockpit|widget`、`-Lan -ReadOnlyLan`），退出时自动清理两个子进程。

## 使用方法

1. 克隆并初始化上游仓库 `AFangTeam/TriBody-Agents`；
2. 将本目录下的 `swarm_bridge.py` 和 `start-all.ps1` 复制到 `<TriBody-Agents>/scripts/` 下；
3. 按需设置环境变量 `CODEX_HOME`、`CODEX_SWARM_TASK_DIR`、`TRIBODY_PYTHON`，然后运行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "<TriBody-Agents>/scripts/start-all.ps1" -Open -Target orbit
```

若需要同步 `AgentGovernor` 的状态机阶段（`PLAN_CHALLENGE / IMPLEMENTING / CODE_REVIEW / REPLANNING / ESCALATED`）与独立 Sol/Astra 卫星，可在目标项目旁并行运行仓库根目录的 `bridge.py`：

```powershell
python bridge.py --workspace <项目目录> --watch --api-url http://127.0.0.1:8765
```

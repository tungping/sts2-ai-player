# 状态交接与缺陷跟踪（Handover）

- **当前基线**：对齐《杀戮尖塔 2》`v0.113.1` 与 `sts2_auto` `v2.7.0`。
- **活跃阻断 / 非熔断 Bug**：**暂无**（全仓审计 `FIX-01` ~ `FIX-16` 及二轮 P0/P1 回归修复均已完成并通过测试与合规门禁；`STS2_MCP.dll` 已重新构建并部署，请确保已重启游戏客户端以加载最新模组）。
- **已知待完善机制（非阻塞功能扩展）**：
  - `FOOL`（愚者）剩余 4 项单卡精细模拟：`DISLIKE_YOU`、`EXPLOSIVE_ARROWS`、`HARMONIC_SHIELD`、`LULLABY`（当前在 `smart` 模式下遇到会通过 `COMBAT_TURN_PLAN` 交由 Agent 协同处理）。

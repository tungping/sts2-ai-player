# AGENTS.md

## 1. 游戏机制与词条范围约束（Game Scope & Terminology Integrity）

- **严格限定《杀戮尖塔 2》（Slay the Spire 2）原生范围**：
  在分析脚本、推演战斗、评估卡牌/遗物/事件以及撰写项目文档（包括但不限于交接文档、代码注释、测试用例、对局复盘报告等）时，**必须参考本地游戏模组百科接口（`http://127.0.0.1:15526/api/v1/wiki`）或在线二代权威 Wiki/数据库（如 `slaythespire2.net`、`sts2.huijiwiki.com`）**，逐一核实确认所有卡牌、遗物、药水、敌人意图、机制词条（如附魔 Enchantment、星能 Star、仆从 Osty、墓地/掩埋等）均属于二代游戏的 Scope。
- **严禁一代词条混入（Strict Separation from STS1）**：
  绝对禁止将《杀戮尖塔 1》（Slay the Spire 1）特有但二代已移除或未确认存在的卡牌（如 Limit Break、Corruption、Demon Form、Cleave 等）、遗物（如 Sundial、Orange Pellets、Clockwork Souvenir 等）或机制作为分析事实、推演论据或项目配置混入分析、代码及项目文件中。所有假设或机制推导必须严格基于二代真实数据源校验。

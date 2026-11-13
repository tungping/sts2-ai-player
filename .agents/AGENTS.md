# AGENTS.md

## 1. 游戏机制与词条范围约束（Game Scope & Terminology Integrity）

- **严格限定《杀戮尖塔 2》（Slay the Spire 2）原生范围**：
  在分析脚本、推演战斗、评估卡牌/遗物/事件以及撰写项目文档（包括但不限于交接文档、代码注释、测试用例、对局复盘报告等）时，**必须参考本地游戏模组百科接口（`http://127.0.0.1:15526/api/v1/wiki`）或在线二代权威 Wiki/数据库（如 `slaythespire2.net`、`sts2.huijiwiki.com`、`spire-codex.com`）**，逐一核实确认所有卡牌、遗物、药水、敌人意图、机制词条（如附魔 Enchantment、星能 Star、仆从 Osty、墓地/掩埋等）均属于二代游戏的 Scope。
- **严禁一代词条混入（Strict Separation from STS1）**：
  绝对禁止将《杀戮尖塔 1》（Slay the Spire 1）特有但二代已移除或未确认存在的卡牌（如 Limit Break、Cleave 等）、遗物（如 Sundial、Orange Pellets、Clockwork Souvenir 等）或机制作为分析事实、推演论据或项目配置混入分析、代码及项目文件中。所有假设或机制推导必须严格基于二代真实数据源校验。
- **严禁凭空臆测与生造不存在的内容（No Guesswork or Fabrication）**：
  绝对禁止根据卡牌、遗物或事件词条的字面意思主观臆测其实际机制与数值，也严禁生造、虚构游戏中不存在的词条、数值、效果或分支。**所有机制的真实效果（如数值、结算时机、交互规则、升级变化等）必须以本地游戏模组百科接口或权威 Wiki 的实际说明与实机真值为准**。
- **确保当前版本机制与词条完整覆盖（Full Coverage of Current Game Version）**：
  AI 必须确保项目脚本与策略模型完整覆盖电脑上当前安装运行的《杀戮尖塔 2》版本中的所有卡牌、遗物、药水、敌人意图、事件分支与原生机制词条，杜绝遗漏二代当前版本已存在的核心机制，并保持与游戏最新版本的持续对齐。

---

## 2. AI 游玩规则（AI Playing Rules）

- **复盘与运行日志必须包含游戏版本与模型版本**：
  每次游玩《杀戮尖塔 2》并生成对局复盘（**通关局与战败局均需记录**）时，脚手架必须在 `STS2 Recap/recap_batch_<N>.md` 与运行日志（`logs/log_batch_<N>.log`）中准确写入对应的游戏版本（`- **游戏版本**：...`，例如 `v0.113.0`），且必须由**当前实际执行对局的 AI 模型自己如实声明真实模型名称与版本**（例如 `Claude Sonnet 4.6`、`Gemini 3.1 Pro` 等），写入 `- **模型版本**：...` 字段；严禁省略、胡编或沿用历史默认值。
  - **推荐做法**：开局启动巡航或首次 `inject` 时即通过 `--model "<实际模型版本>"` 或载荷字段 `"model": "<实际模型版本>"` 声明并持久化（以覆盖**通关局**不经二次挂起直接落盘的场景）；战败触发 `LOSS_RECAP_SUMMARY` 时同步在 `{"model": "<实际模型版本>", "reflection": "..."}` 中显式填写。游戏版本由脚手架自动通过游戏运行数据（`build_id`）无缝提取与对齐。
- **开新局默认随机选角 + 最高进阶（除非用户另有指定）**：
  除非用户在当次对话中明确指定了具体职业或指定使用较低进阶，否则 AI 开新局时**一律默认选择随机角色（`RANDOM_CHARACTER`）并在当前角色/档案已解锁的最高进阶（Max Ascension）游玩**；若冷启动未指定运行参数或触发 `RUN_SETUP_PROMPT`，需严格按 `/api/v1/profile` 与 `unlocked_capabilities` 只向用户展示当前存档已解锁的玩法模式、角色（包含 `v0.113.0` 原生角色 `FOOL`）与进阶。
  - 注意：`STS2_MCP` 与 `autoplay.py`（`--ascension MAX|<N>`）现已支持在单人选人界面直接同步设置进阶等级；由于 `/api/v1/profile` 中 `RANDOM_CHARACTER` 的 `max_ascension` 字段可能返回 `0`，请以开局确定具体职业后该职业对应的 `max_ascension_by_character[character]` 为准。仅当开局实测 `run.ascension` 低于该角色 `max_ascension` 时，才需第一时间告知并提醒用户在游戏内切回最高进阶。

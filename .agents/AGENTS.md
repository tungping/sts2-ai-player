# AGENTS.md

## 1. 游戏机制与词条范围约束（Game Scope & Terminology Integrity）

- **严格限定《杀戮尖塔 2》（Slay the Spire 2）原生范围**：
  在分析脚本、推演战斗、评估卡牌/遗物/事件以及撰写项目文档（包括但不限于交接文档、代码注释、测试用例、对局复盘报告等）时，**必须参考本地游戏模组百科接口（`http://127.0.0.1:15526/api/v1/wiki`）或在线二代权威 Wiki/数据库（如 `slaythespire2.net`、`sts2.huijiwiki.com`、`spire-codex.com`）**；**当游戏未启动导致本地端口不可用时，优先直接核查本机安装客户端的 `sts2.dll` 与 `Slay the Spire 2.pck`（离线一级真值）**，逐一核实确认所有卡牌、遗物、药水、敌人意图、机制词条（如附魔 Enchantment、星能 Star、仆从 Osty、墓地/掩埋等）均属于二代游戏的 Scope。
- **严禁一代词条混入（Strict Separation from STS1）**：
  绝对禁止将《杀戮尖塔 1》（Slay the Spire 1）特有但二代已移除或未确认存在的卡牌（如 Limit Break、Cleave 等）、遗物（如 Sundial、Orange Pellets、Clockwork Souvenir 等）或机制作为分析事实、推演论据或项目配置混入分析、代码及项目文件中。所有假设或机制推导必须严格基于二代真实数据源校验。
- **严禁凭空臆测与生造不存在的内容（No Guesswork or Fabrication）**：
  绝对禁止根据卡牌、遗物或事件词条的字面意思主观臆测其实际机制与数值，也严禁生造、虚构游戏中不存在的词条、数值、效果或分支。**所有机制的真实效果（如数值、结算时机、交互规则、升级变化等）必须以本地游戏模组百科接口、本机客户端 `sts2.dll` / `Slay the Spire 2.pck` 或权威 Wiki 的实际说明与实机真值为准**。
- **确保当前版本机制与词条完整覆盖（Full Coverage of Current Game Version）**：
  AI 必须确保项目脚本与策略模型完整覆盖电脑上当前安装运行的《杀戮尖塔 2》版本中的所有卡牌、遗物、药水、敌人意图、事件分支与原生机制词条，杜绝遗漏二代当前版本已存在的核心机制，并保持与游戏最新版本的持续对齐。
- **游戏版本（`build_id`）变更自动警报与 Wiki 核查**：
  开局或读取游戏状态时，若检测到运行数据中的 `build_id` 与上次已验证基线版本不一致（`sts2_auto/core/monster_engine.py` 维护 `VERIFIED_MODEL_BUILD_ID` 并在 `upcoming_pool_profile.model_warnings` 中自动输出版本漂移或未建档精英/Boss 告警），必须第一时间告知用户游戏已更新，并优先通过 `http://127.0.0.1:15526/api/v1/wiki` 与 `sts2.dll` 核查本局涉及的新增或改动词条、遭遇与怪物机制后，再推进高风险决策或参数调整。

---

## 2. AI 游玩规则（AI Playing Rules）

- **复盘与运行日志必须包含游戏版本与模型版本**：
  每次游玩《杀戮尖塔 2》并生成对局复盘（**通关局与战败局均需记录**）时，脚手架必须在 `STS2 Recap/recap_batch_<N>.md` 与运行日志（`logs/log_batch_<N>.log`）中准确写入对应的游戏版本（`- **游戏版本**：...`，例如 `v0.115.0`），且必须由**当前实际执行对局的 AI 模型自己如实声明真实模型名称与版本**（例如 `Claude Sonnet 4.6`、`Gemini 3.1 Pro` 等），写入 `- **模型版本**：...` 字段；严禁省略、胡编或沿用历史默认值。
  - **推荐做法**：开局启动巡航或首次 `inject` 时即通过 `--model "<实际模型版本>"` 或载荷字段 `"model": "<实际模型版本>"` 声明并持久化（以覆盖**通关局**不经二次挂起直接落盘的场景）；战败触发 `LOSS_RECAP_SUMMARY` 时同步在 `{"model": "<实际模型版本>", "reflection": "..."}` 中显式填写。游戏版本由脚手架自动通过游戏运行数据（`build_id`）无缝提取与对齐。
- **开新局默认随机选角 + 最高进阶（除非用户另有指定）**：
  除非用户在当次对话中明确指定了具体职业或指定使用较低进阶，否则 AI 开新局时**一律默认选择随机角色（`RANDOM_CHARACTER`）并在当前角色/档案已解锁的最高进阶（Max Ascension）游玩**；若冷启动未指定运行参数或触发 `RUN_SETUP_PROMPT`，需严格按 `/api/v1/profile` 与 `unlocked_capabilities` 只向用户展示当前存档已解锁的玩法模式、角色（包含自 `v0.113.0` 引入的原生角色 `FOOL`，当前基线 `v0.115.0`）与进阶。
  - 注意：`STS2_MCP` 与 `autoplay.py`（`--ascension MAX|<N>`）现已支持在单人选人界面直接同步设置进阶等级；由于 `/api/v1/profile` 中 `RANDOM_CHARACTER` 的 `max_ascension` 字段可能返回 `0`，请以开局确定具体职业后该职业对应的 `max_ascension_by_character[character]` 为准。仅当开局实测 `run.ascension` 低于该角色 `max_ascension` 时，才需第一时间告知并提醒用户在游戏内切回最高进阶。
- **实机运行异常与 Bug 交接闭环（Runtime Anomaly Circuit Breaker & Handover Lifecycle）**：
  1. **阻塞性异常立即熔断**：在运行游戏或巡航脚本过程中，只要遇到**无限循环（重复同一状态或无效动作连续 $\ge 30$ 次）**、**数据读取出错**、或**游戏/脚本卡死**，必须**立即暂停运行**，按以下 **4 要素最小模版**写入交接文档 `handover.md`，并**第一时间通知用户处理**（严禁强行重试吞掉异常或带病继续推进）：
     - **环境指纹**：游戏版本（`build_id`）、角色、进阶等级、种子（Seed）；
     - **现场定位**：幕 / 层 / 界面类型（`screen_type`）；
     - **异常现场**：关键接口返回原文、连续重复的最后几步动作或报错堆栈；
     - **日志指针**：对应的 `logs/log_batch_<N>.log` 末尾关键行号区间。
  2. **非熔断性脚本/模组 Bug 边跑边记、跑完反馈**：若实机游玩过程中发现**未导致卡死或阻塞的脚本或 `STS2_MCP` 模组 Bug**（例如算牌器排序/伤害格挡估算偏差、伪斩杀误判、非必要重挂起中断、接口字段缺失或事件/商店解析瑕疵等），可先继续完成本局，但**必须同样按上述 4 要素模版记入 `handover.md`**（标注 `[非熔断]` 及现象与预期），并在**本局跑完后向用户明确汇总反馈**。
  3. **修复后测试审查通过即清理并提交**：后续接手修复 `handover.md` 中记录的 Bug 时，在**修复完成并通过单元测试/实机验证及代码审查**后，必须**同步清理 `handover.md` 中对应的已解决 Bug 记录**，并连同修复代码与测试一起执行 **`git commit` 提交**。

---

## 3. 工程开发、模组部署与回归门禁（Engineering, Mod Deployment & Regression Gates）

- **`STS2_MCP` C# 模组改动后的构建-部署-重启告知闭环**：
  1. 凡修改 `mod/STS2_MCP/` 下的 C# 源码或清单，必须执行 `./scripts/deploy_mod.sh` 完成编译与部署；
  2. 部署完成后必须**明确提醒用户重启《杀戮尖塔 2》客户端**（游戏运行期间不会热加载新 DLL）；在确认游戏已重启生效前，**禁止继续实机跑局或将旧接口报错误判为修复失败**。
- **怪物意图与遭遇分布建模的只读零透视原则（Read-Only Anti-Cheat Boundary）**：
  1. `STS2_MCP`（`mod/STS2_MCP/McpMod.MonsterModel.cs`）仅允许暴露当前幕的公开遭遇池定义（`AllWeakEncounters` / `AllRegularEncounters` / `AllEliteEncounters` / `AllBossEncounters`）、`MapPointHistory` 中已访问房间的历史遭遇，以及敌方当前的 `MoveStateMachine` / `StateLog` 只读状态机拓扑；
  2. **严禁**读取 `ActModel._rooms` 中预先生成但尚未到达的房间队列，或调用 `Rng` 偷看未揭晓的随机结果。
- **功能改动完成后同步更新所有相关文档门禁（Mandatory Post-Change Documentation Sync）**：
  1. 每次完成功能改动、接口/Schema 变更、协议调整或流程规范更新后，交付或提交前**必须主动检查并同步更新所有受影响的文档**，包括但不限于：
     - 项目规则：`.agents/AGENTS.md`
     - Agent 技能规范：`.agents/skills/*/SKILL.md`
     - 仓库说明与架构文档：`README.md`（及其他相关设计文档）
     - 本地交接文档：`handover.md`（如适用；保持 `.gitignore` 忽略且不纳入 Git 提交）
  2. 文档更新完成后，必须重跑 `python3 tests/sts1_compliance.py` 与 `python3 -m unittest discover -s tests`，确保词条 100% 合规且全量测试通过。
- **回归单测与提交卫生门禁**：
  1. 凡修复实机 Bug 或修改 `sts2_auto/` / `autoplay.py` 核心逻辑，必须新增对应回归单测并跑通全量测试 `python3 -m unittest discover -s tests`；
  2. 单元测试必须严格隔离，严禁向真实 `logs/`、`STS2 Recap/` 或 `.session_cache.json` 写入测试数据；
  3. 执行 `git commit` 前必须检查 `git status`，严禁将实机临时状态（如 `.session_cache.json`、未纳入复盘的调试日志）夹带进代码提交。
- **无头评测与验证局数分层门禁（Headless Evaluation Sample-Size Tiers）**：
  按本机 7 workers（约 `0.30s/局`）耗时与 A10 波动（历史锚点 `σ ≈ 7.5` 层）执行全 6 职业（`IRONCLAD`/`SILENT`/`DEFECT`/`REGENT`/`NECROBINDER`/`FOOL`）两段式验证：
  1. **冒烟 / 防崩验证**：`60` 局（6 职业 × `10` 局，约 `25s`），仅查崩溃、死循环与报错，**严禁**用于判强弱；
  2. **大改动快筛底线**：`300` 局 A10（6 职业 × `50` 局，约 `1.6 min`），仅用于淘汰明显大跌或识别 `|Δ| ≥ 0.4–0.5` 层的大改动；低于 `300` 局禁止做优劣判断；
  3. **日常迭代快筛甜点**：**`600` 局 A10**（6 职业 × `100` 局，约 `2.8 min`），作为平时 A/B 初筛、淘汰与防单职业大幅回退的优选规模；
  4. **单职业定向改动**：直接跑受影响的单个职业 **`200–400` 局**（推荐 `dev 200 + blind 200`，约 `1–2 min`），效用优于全职业平摊；
  5. **合入 `main` 硬门禁**：最低 **`1,000` 局 A10**（至少含 **`500` 局未触碰盲测**）；对于 `|Δ| ≈ 0.05–0.15` 层的精细改动，终验须跑满 **`1,000` dev + `1,000` 盲测**；若关注 Act 2 突破率或通关率，建议额外搭配 **`250` 局 A0**（`diag_a0_greedy`，约 `1.5 min`）提高后期指标信噪比。

# Slay the Spire 2 AI Autoplayer (`sts2_auto` v2.7.0)

《杀戮尖塔 2》（Slay the Spire 2）“底层快速计算 + 外部 Agent 高阶决策”混合驱动自动化爬塔系统，支持 **进阶（Ascension）动态调节** 与全 6 角色（`IRONCLAD`、`SILENT`、`DEFECT`、`REGENT`、`NECROBINDER`、`FOOL`，按当前存档实时解锁状态过滤）。

- **本地执行引擎**：毫秒级原子词条剥离、实时抽/弃牌堆超几何过牌期望、能量/星能双约束束搜索（Beam Search）与背包斩杀求解、DAG 寻路、局外情报汇总与多步弹窗执行器；并内置零 RNG 透视的 STS2 原生怪物下回合意图分布（`next_turn_forecast`）与无放回抽袋分幕遭遇分布模型（`upcoming_pool_profile`）。
- **断点协程 CLI（Autopilot & Yield）**：确定性战斗与单行道本地极速推演，高维构筑/残余机制自动以纯 JSON 报文挂起，供外部 AI Agent 按 `.agents/skills/sts2-climb/SKILL.md` 注入标量与战略指令后无缝续跑。
- **零外部 LLM API 调用**：`sts2_auto` 与 `autoplay.py` 本体不发起任何外部大模型网络请求，仅在本地无第三方依赖运行。

---

## 1. 环境依赖与前置条件

1. **Python 环境**：Python 3.9+（仅使用标准库，零第三方依赖）。
2. **游戏与模组**：
   - 启动《杀戮尖塔 2》（macOS Steam 版，当前支持基线 `v0.115.0`），并加载 **STS2 MCP Mod**（`STS2_MCP.dll`）。
   - 游戏启动后会在本地监听单人模式、档案与百科 REST API：
     - 状态与指令接口：`http://127.0.0.1:15526/api/v1/singleplayer`
     - 存档与解锁档案接口：`http://127.0.0.1:15526/api/v1/profile`
     - 实时卡牌/遗物百科接口：`http://127.0.0.1:15526/api/v1/wiki`
     - 全量静态目录只读导出接口：`http://127.0.0.1:15526/api/v1/catalog`（枚举 `ModelDb` 全量卡牌基/升、遗物、药水、附魔与各幕遭遇池）

---

## 2. 运行方式

### 2.1 断点协程 CLI 模式（推荐：Agent / 人类协作）

所有子命令仅向 `stdout` 输出结构化 JSON 报文，运行日志自动写入 `stderr` 与 `./logs/`。

```bash
# 0. 交互式启动（不传 --mode 时自动触发 RUN_SETUP_PROMPT，按当前存档已解锁范围让用户单选运行模式、游戏内模式、角色、进阶）
python3 autoplay.py step --model "<your-model-version>"
#    也可显式加 --ask-setup 强制触发启动单选配置提问
python3 autoplay.py step --ask-setup --model "<your-model-version>"

# 1. 直接指定模式启动巡航：自动快进确定性战斗与单行道，在首个需裁决节点（含跨幕 ACT_TRANSITION 与战败复盘 LOSS_RECAP_SUMMARY）挂起输出 JSON；加 --no-act-yield 可跳过跨幕断点
python3 autoplay.py step --mode coach --max-steps 100 --model "<your-model-version>"
# 指定游戏内玩法与战斗接管粒度：--game-mode (standard/daily/custom 等已解锁模式) | --combat-mode smart | full_ai | heuristic
python3 autoplay.py step --mode coach --combat-mode smart --game-mode standard --ascension MAX --max-steps 100 --model "<your-model-version>"

# 2. 若游戏停留在主菜单且无存档，默认按随机角色（RANDOM_CHARACTER）+ 最高进阶启程（可用 --character 指定职业）
python3 autoplay.py step --mode coach --auto-start --character RANDOM_CHARACTER --model "<your-model-version>"

# 3. 注入 Agent 决策或战斗 JIT 标量，并默认继续推进至下一个挂起节点或结算
python3 autoplay.py inject --payload '{"decision": "pick", "index": 0}' --continue --mode coach

# 4. 仅写入缓存而不推进（--no-continue）
python3 autoplay.py inject --payload '{"card_scalars": {"SPIRIT_OF_ASH": {"utility_delta": 8.0, "context_sensitive": false}}}' --no-continue

# 5. 只读查询当前游戏状态、对局 Seed、层数与 SessionCache 统计
python3 autoplay.py status

# 6. 只战斗模式（用户负责所有局外决策，AI 与脚本仅负责战斗）
#    6a. AI + 脚本协作战斗（局外仅战后自动拾金币，其余全部留给玩家手动操作）
python3 autoplay.py step --mode combat_only --combat-mode smart --model "<your-model-version>"
python3 autoplay.py step --mode combat_only --wait-ooc -1 --model "<your-model-version>"
#    6b. 终端常驻自动战斗守护（局外静默等玩家进战，进战后脚本自动打完并停在奖励页面）
python3 autoplay.py watch --model "<your-model-version>"

# 7. 仅局外模式（ooc_only：用户只负责战斗，AI 与脚本负责全部局外决策）
#    7a. AI + 脚本协作局外（进战挂起 USER_IN_COMBAT 或加 --wait-combat -1 等玩家打完）
python3 autoplay.py step --mode ooc_only --model "<your-model-version>"
python3 autoplay.py step --mode ooc_only --wait-combat -1 --model "<your-model-version>"
#    7b. 终端常驻只管局外守护（进战零操作等玩家打完，回到 rewards 自动走完战利品/选牌/买东西/路线直到下一场战斗）
python3 autoplay.py watch-ooc --model "<your-model-version>"
```

#### 五档运行模式（`--mode`）

- `coach`（默认）：日常战斗标量与常规选牌直接推进；遇到先古遗物、高自残/重塑牌库事件、`Tinker Time` 或预算 $\ge 200$ 金币的商店时，在报文 `escalation_hint.should_consider_asking_user` 标为 `true` 提示向玩家请示。
- `full_auto`：`escalation_hint.should_consider_asking_user` 恒为 `false`，全程全自动推演。
- `co_pilot`：所有局外构筑节点均标为 `true`，全程与玩家协同拍板（仍通过 CLI 注入代点）。
- `combat_only`：用户直接在游戏内负责全部局外决策（地图、战后选牌/遗物/药水、`proceed`、营火、商店、事件、主菜单与结算退出）；脚本与 AI **仅负责战斗与战斗内弹窗**（`rewards` 仅自动拾取纯金币，局外静默无冗余建议）。也可直接运行 `python3 autoplay.py watch` 作为纯终端常驻自动战斗伴侣。
- `ooc_only`：与 `combat_only` 相反，用户直接在游戏内负责全部战斗（脚本在战斗与战斗内弹窗零操作，挂起 `USER_IN_COMBAT` 或 `--wait-combat -1` 等待）；AI 与脚本**接管所有局外决策**（战利品、抓牌、地图、商店、营火、事件、遗物）。也可直接运行 `python3 autoplay.py watch-ooc` 作为终端常驻局外守护伴侣。

#### 游戏内模式与存档解锁校验

- **玩法模式（`--game-mode`）**：支持 `standard`、`daily`、`custom`、`blitz`、`dread`，但启动提示仅列出当前游戏存档（`/api/v1/profile` / 菜单状态）**已解锁**的模式；未解锁模式与未全部解锁角色时的 `RANDOM_CHARACTER` 均不会出现在提示选项中。
- **AI 战斗接管模式（`--combat-mode`，持久化于 `.session_cache.json`）**：

- `smart`（默认）：普通无损原子小怪回合本地算牌器极速快进；面对 `Elite/Boss`、预计掉血超标、残血 `<= 40%`、残余/消耗技能牌、`Thorns`/`Slumber`/分裂怪，或 `next_turn_forecast` 预测下回合致死爆发（`next_turn_lethal_threat`）时，自动携 `combat_advisor` 挂起 `COMBAT_TURN_PLAN`。
- `full_ai`：所有战斗的每个可行动阶段一律挂起 `COMBAT_TURN_PLAN`。
- `heuristic`：战斗全程由本地算牌器自动推进（零战斗挂起）。

### 2.2 传统全自动连续模式（兼容入口）

```bash
# 默认连续自动运行 1 局
python3 -u autoplay.py

# 指定连续自动运行 N 局（例如连续跑 10 局）
python3 -u autoplay.py 10
```

- 若主菜单存在 `"continue"` 存档，脚本自动接管续局；否则自动进入单人标准模式随机职业启程。
- 每局结束自动生成客观复盘到 `./STS2 Recap/recap_batch_<N>.md`，并每 10 局对 `./strategy_params.json` 中的少量宏观风控基线执行批次级校准。
- 每局日志（`./logs/log_batch_<N>.log`）与复盘（`./STS2 Recap/recap_batch_<N>.md`）均会自动记录本局的 **游戏版本、模型版本、运行模式（`--mode`）、游戏内模式（玩法 + 战斗模式）与进阶等级（`ascension`）**。

---

## 3. 目录结构

```text
.
├── autoplay.py                              # 断点协程 CLI (step/inject/status/watch/watch-ooc) 与连续运行顶层入口
├── .agents/
│   ├── AGENTS.md                            # 严格二代机制范围、实机异常与 Bug 交接闭环规范
│   └── skills/sts2-climb/SKILL.md           # Agent 爬塔协程、JIT 标量量纲锚点、分幕瘦身与战败复盘规范
├── mod/
│   └── STS2_MCP/                            # C# 游戏模组源码（HTTP 服务器、状态构建含卡牌 pool/is_colorless、只读怪物意图/遭遇池暴露与动作执行；含 McpMod.MonsterModel.cs）
├── sts2_auto/                               # 模块化核心引擎包 (v2.7.0, 对齐游戏 v0.115.0)
│   ├── __init__.py
│   ├── config.py                            # 全局路径配置与 STS2 基础常量
│   ├── state.py                             # API/Wiki 通信、run_history 状态追踪、日志与战报输出
│   ├── adaptive.py                          # 宏观风控基线、批次级自校准与精算提示（零微观偏置表）
│   ├── cards.py / combat.py / navigation.py / events.py  # 核心门面导出
│   ├── profiles/                            # 6 角色静态与机制档案（Ironclad/Silent/Defect/Regent/Necrobinder/Fool）
│   ├── params/                              # 分职业宏观参数与共享经验基线
│   ├── data/                                # STS2 原生闭合机制因果 Schema、全 6 职业机制表（含 144+ 遗物与 `FOOL`）、6 职业分位数风险闸门、6 职业 67 维战斗价值（含 `FOOL`）、Set-Attention 联动与 R13 人类先验选牌排序器权重包（v0.115.0）
│   └── core/
│       ├── semantic_sieve.py                # 原子正则 Span 剥离器与 Wiki 升级骨架差分
│       ├── session_cache.py                 # .session_cache.json（Seed 绑定双轨标量、瞬时决策与 run_state）
│       ├── context_compiler.py              # 局外情报汇总（卡组画像、升级对比、DAG 路线、商店清单）
│       ├── combat_engine.py                 # 实时牌堆超几何期望、JIT 序列钩子、Beam Search 与 5 大战术
│       ├── combat_value.py                  # 纯标准库零依赖 67 维通用战斗叶节点价值模型 V_theta(s)（目标等价去重 + 长线门控重排）
│       ├── turn_planner.py                  # smart 门控、COMBAT_TURN_PLAN 报文与安全步进执行器
│       ├── draft_engine.py                  # 卡牌/附魔/药水基础估值与流派画像辅助
│       ├── event_engine.py                  # 奖励/选牌/多选早停/先古与事件执行器
│       ├── route_shop_engine.py             # 地图单行快进/分叉挂起、营火与 shop_plan 队列执行器
│       ├── monster_engine.py                # 怪物下回合意图预测、无放回抽袋遭遇分布、12 精英/12 Boss 画像与版本漂移告警
│       ├── feature_encoder.py               # 线上/线下统一 89 维确定性特征编码器（支持 CardBase ⊕ Enchantment 与遭遇画像对齐）
│       ├── risk_gate.py                     # 纯标准库零依赖 P50/P90 分位数风险闸门推理器（覆盖卡选/营火/商店买牌·买遗物·删牌反事实与软降级）
│       ├── synergy_head.py                  # 纯标准库零依赖 59 维实体 Token Set-Attention 联动与上尾潜力模型（三层解耦「战未来」层）
│       ├── draft_ranker.py                  # 纯标准库零依赖 6 职业（含 FOOL）人类先验 Listwise 选牌排序器（支持 Act/Floor 分段 alpha 调度）
│       └── telemetry_logger.py              # 结构化 JSONL 战斗、逐回合快照与局外决策遥测采集器（单测严格隔离）
├── notebooks/
│   ├── colab_train_risk_gate.ipynb          # Phase 4 Google Colab AI Pro 分位数风险闸门离线训练 Notebook（含 Drive 落盘与自动 runtime.unassign()）
│   └── colab_train_combat_value.ipynb       # Refine 1B Google Colab AI Pro 战斗叶节点价值模型 V_theta(s) 训练 Notebook
├── scripts/
│   ├── deploy_mod.sh                        # STS2_MCP C# 模组编译与原子部署脚本
│   ├── export_catalog.py                    # 从 /api/v1/catalog 导出当前版本全量 ModelDb 静态真值
│   ├── compile_mechanisms.py                # STS2 离线词条因果 JSON 编译器（支持残余批次导出与精编合并）
│   ├── build_silent_curated_patch.py        # Silent v0.115.0 非原子卡牌机制精编补丁生成器
│   ├── validate_mechanisms.py               # 机制表确定性防幻觉校验器（Schema/元数据/sieve/STS1 合规）
│   ├── headless_sampler.py                  # 本地/云端无头自博弈多进程采样器（支持 .NET 9/10 仅 Runtime 宿主、常驻 worker 进程复用 --recycle-every 与 --risk-gate / --combat-value / --synergy-head / --draft-ranker / --record-turns）
│   ├── convert_spire_codex.py               # Spire Codex v0.115.0 公开单人导出流清洗转换器（严格剔除联机/弃局/自定义/Mod，99.95% 精确牌组重构）
│   ├── build_draft_ranker_dataset.py        # 6 职业（含 FOOL）按种子分组 80/10/10 Listwise 选牌数据集打包器
│   ├── colab_train_draft_ranker.py          # Colab GPU PyTorch 选牌排序器训练器（A10/胜局加权、纯 Python JSON 导出）
│   ├── pack_cloud_runtime.py                # 最小私有云端运行时打包/校验器（产出 ~5 MB .local/export/sts2_cloud_runtime_*.tar.gz，含纯 IL PE 架构自动对齐与 .NET 10 Harmony 适配，绝不进 Git）
│   ├── cloud_sample.sh                      # 通用 Linux 云端一键采样入口（6 职业含 Fool、透传 --draft-ranker/--recycle-every、解包私有运行时、自动对齐 x64/ARM64 纯 IL 头、无 sudo 安装 .NET 10 Runtime + Harmony 2.4.3 并打包纯遥测 .tar.gz）
│   ├── build_dataset.py                     # 按种子分组 80/10/10 风险闸门数据集构建与 Colab 无二进制 .tar.gz 打包器
│   ├── build_combat_value_dataset.py        # 按种子分组 80/10/10 逐回合战斗价值数据集构建与打包器
│   ├── build_synergy_dataset.py             # 5 职业长程轨迹与 59 维去重实体 Token 数据集构建与打包器
│   ├── colab_train_risk_gate.py             # LightGBM P50/P90/Lethal 训练、A10 Conformal 校准（支持 `--cqr-alpha`）与扁平 JSON 树导出器
│   ├── colab_train_combat_value.py          # LightGBM 剩余战损/致死率 V_theta(s) 训练与扁平 JSON 树导出器
│   ├── colab_train_synergy_head.py          # Colab GPU 两阶段去混淆 Set-Attention + PMA 上尾联动模型 PyTorch 训练与 JSON 导出器
│   ├── colab_train_r26_batch.py             # R26 全 6 职业 RG + CV + Synergy R6 + Syn v6 单会话 Colab T4 批量训练编排器
│   └── colab_train_r2_batch.py              # 基于 google-colab-cli 的历史多职业云端批量训练编排脚本
├── tests/                                   # 离线全链路回归测试套件（656 项全量通过，严格隔离）
│   ├── sts1_compliance.py                   # 全仓（含 `scripts/`）STS1 词条静态合规快速扫描器
│   ├── test_fix15_blind_spots.py            # FIX-15：核心盲区覆盖（契约/漂移/损坏缓存/守护容错）
│   ├── test_audit_fixes.py / test_audit_step3.py / test_audit_step4.py / test_audit_recent_fixes.py # 核心审查回归套件
│   ├── test_m1_sieve_and_macro.py ~ test_m10_ooc_only_and_setup.py     # 里程碑 M1~M10 回归套件
│   ├── test_monster_intent_and_pool_model.py # 怪物意图状态机与分幕遭遇抽袋后验分布回归套件
│   ├── test_act2_act3_live_bugfixes.py      # Act 2-3 v0.115.0 实机 10 项 Bug 回归（Intangible/Tainted/Afterimage/Sly/Hex/Sandpit/ID）
│   ├── test_ironclad_live_bugfixes.py       # Ironclad v0.115.0 实机 Bug 回归（Fight Me!/Evil Eye/Dominate/Tender/Thrash/Expect a Fight+/Bloodletting+/Armaments+/Burning Pact+）
│   ├── test_handover_regent_fixes.py        # Regent v0.115.0 实机 7 项 Bug 回归（Ravenous/Crash Landing Debris & Forge/Shriek+Kusarigama/The Gambit/Parry+Sovereign Blade/Bombardment & Beat Down & Pyramid/Heirloom Hammer+is_colorless）
│   ├── test_handover_silent_fixes.py        # Silent A10 v0.115.0 实机 17 项 Bug 回归（The Hunt Harvest/Swift Power/Constrict EOT/Abundance+/Dex+Toric Toughness/Minion & Illusion & Weak/Fan of Knives+/0E re-yield/Burst+/Backflip/Sandpit/Wish/Ice Cream/Survivor/Nightmare/Wither draw risk）
│   ├── test_v0114_and_potion_fixes.py       # v0.114.0/v0.115.0 战斗算牌、毒杀防溢出、遗物/事件与药水门禁回归
│   └── test_v28_bugfixes.py / test_v29_bugfixes.py / test_v210_bugfixes.py
├── handover.md                              # 本地现场定位与 Bug 交接记录（.gitignore 忽略）
├── strategy_params.json                     # 运行时宏观参数（.gitignore 忽略）
├── .session_cache.json                      # 运行时断点缓存（.gitignore 忽略）
├── logs/                                    # 运行日志目录（.gitignore 忽略）
└── STS2 Recap/                              # 对局复盘目录（.gitignore 忽略）
```

---

## 4. 核心机制与单测门禁

- **原子词条消去 + JIT 残余定量**：`semantic_sieve` 精确剥离原子伤害/格挡/多图标能量与星能/`Channel N`/`X times`/`Replay K` 并拆分 `"this turn"` 临时增益（`temp_strength`/`temp_dexterity`/`temp_focus`，其中 `temp_strength` 权重 `4.5`）且在局外同步提取 `turn_cost_delta`（供 `draft_engine` 动态折算 `Borrowed Time` 等增费卡并阻断缺能加分双计）；`draft_engine` 协同集合采用精确卡牌 ID（杜绝 `COLD_SNAP`/`PAGESTORM`/`THUNDERCLAP` 等子串跨职业误匹配），且 `Ironclad`/`Defect` 残差与协同门控排除 `"this turn"` 与 `"lose ... focus"`；未知残余效果按需挂起交由 Agent 按 `SKILL.md` 标量锚点定量后写入 `SessionCache`。
- **战斗药水与单卡斩杀守卫**：`_decide_combat_potions` 限制非致死单回合最多 1 瓶、收紧弱/普通房 `is_emergency`（防低血绕过 `allow_proactive_potions=False` 与 S 级锁）、将 `POTION-ASSISTED LETHAL` 纳入房型/主动用药门控与 `SLIPPERY` 伤害截断（并修正 `BLESSING_OF_THE_FORGE`/`POWER_POTION` 评级至 `76`），且 `_max_playable_hand_block` 接入 `get_remaining_card_play_limit` 3D DP（修复 `RINGING_POWER`/`SLOTH_POWER` 等限牌回合低估未挡伤害、压制救命药水）；`solve_lethal_knapsack` 单卡斩杀在尚有其他活敌时优先省下星耗与 Vulnerable/Weak 牌。
- **完整二代原生战斗与构筑支持**：区分 `Poison`（敌回合初）与 `Doom`（敌回合末与阈值处决），精准建模 `Vantom`/`Inklets` 的 `SLIPPERY`（先扣格挡再限伤 1 点/层，且覆盖 Orb/Poison/EOT 防误判斩杀）、`Bygone Effigy` 的 `SLOW`（每牌 +10% 攻伤与出牌排序/0 费技能斩杀）、延迟/反伤技能牌（`The Bomb`/`God Byrd`/`Flame Barrier` 区分 0 即时伤害与束搜索延迟/反伤效用），支持 Regent `Stars` 跨回合蓄力、Necrobinder `Osty` 护盾承伤与资产保留、`Sly` 弃牌免费触发、`Glass`/`Dark` 充能球、多包卡选、`Driftwood` 重随、`Pael's Wing` 献祭、`Tinker Time` 自定义 `Mad Science` 及各类附魔交互。
- **只读零透视怪物意图与遭遇分布建模**：`McpMod.MonsterModel.cs` 基于 `MoveStateMachine`、`StateLog`、各幕公开遭遇池与 `MapPointHistory` 已访问历史暴露下回合招式概率分布与剩余遭遇先验，严禁偷看未揭晓房间队列；Python 侧据此提供战中跨回合击杀/防守修正与道中弱/强池及剩余精英后验画像，并在 `build_id` 变更时自动告警。
- **离线分位数风险闸门（5 职业双轨接入，含商店全场景反事实）**：`risk_gate.py` 以纯 Python 标准库加载 Colab 离线训练的 LightGBM 扁平 JSON 树（现已覆盖 `IRONCLAD`、`SILENT`、`DEFECT`、`REGENT`、`NECROBINDER` 全部 5 职业 `v0.115.0`，单次推理 `0.18~0.22 ms`，A10 测试集致死 AUROC `0.947~0.980`、Conformal P90 违约率 `5.6%~11.9%`），并在版本、特征 Schema 漂移或未建档职业（`FOOL`）时自动软降级。主轨经 `context_compiler.safe_advisory` 向外部 Coach / `ooc_only` Agent 暴露分房型 P50/P90 战损与卡选/营火/商店买牌·买遗物·删牌反事实风险；副轨经 `STS2_RISK_GATE_ENABLED=1` 或 `risk_gate_enabled` 为本地巡航提供精英一票否决、营火反事实 Rest/Smith 门控、选牌与商店（买牌/遗物因果环匹配/提前删打击）风险修正。
- **离线 Set-Attention 联动与上尾潜力模型（三层解耦「战未来」层）**：`synergy_head.py` 以纯 Python 标准库（结合 `math.sumprod` C 加速）加载在 Colab GPU 上基于 5 职业 4,500 局（42,016 轨迹）两阶段去混淆训练的 `32.8k` 参数 **Decomposed Set-Attention + PMA** 权重（`synergy_head_v0.115.0.json`，`303 KB`，PyTorch 数值误差 `< 3e-5`，单态推理 `~2.7 ms`）。输入完全采用 58 维纯属性机制多重集 Token（含副本计数与卡组稀释度，零离散 ID 死记），且 ContextBaseline 与卡组/遗物分支严格正交冻结，输出纯构筑上尾增量 `delta_upside_p80` / `delta_next_act_prob` / `delta_upside_score`（测试集 `79,266` 组同幕同层对配对一致率 `0.5961`，跨幕突破 AUROC `0.7997 -> 0.8098`）。仅在 Layer-1 风险闸门放行安全池内介入（绝不为超红线贪牌加分），且在 `event_engine.py` 为薄牌库（`<= 16` 张）保留牌间排序同时防止 Layer-3 单方面将 Layer-1 相对风险未恶化（`delta_p90_loss <= 1.2` 且 `delta_lethal_prob <= 0.02`）的达标卡压入 `SKIP`。结合 `SLIPPERY`/`SLOW`/延迟技能修复后，在 5 职业共 295 组未见 A10 同种子配对盲测中，总均层由 `RG+CV 19.06`（A1 通关 `103`）-> 初始 `OldSyn 19.19`（`105`）-> **`19.48`（`+0.42` vs `RG+CV` `37W/16L`、`+0.29` vs `OldSyn` `24W/10L`，A1 通关 `108`，P80 `24 -> 26`）**，其中 Defect 均层 `23.69`（`+1.12`、`11W/2L`）、Regent `18.59`（`+0.71`、P80 `20 -> 22`）、Necrobinder `17.42`（`+0.30`）、Ironclad 较旧版 `+0.47`（`9W/2L`）。
- **离线战斗叶节点价值模型 $V_\theta(s)$（6 职业 67 维通用架构，含 `FOOL`）**：`combat_value.py` 以纯 Python 标准库加载 67 维零泄漏回合起点特征（含 `Stars`、`Orbs/Frost/Dark`、`Osty HP`、`Doom` 与各职业持久化能力；R26 已修正 `_DEBUFF_POWER_IDS` 移出误计正 buff 的 `RINGING`/`NO_BLOCK`/`TANGLED`/`SURROUNDED`/`SHRINK`/`DOOM` 等并对齐 `BLOCK_NEXT_TURN`/`ENERGY_NEXT_TURN`/`CLARITY` 及 post-hit `Blur`/`Osty` 投影）训练的 LightGBM 扁平 JSON 树（默认权重仍为 R17/R20 `v0.115.0` 纯 A10，单次推理 `< 0.15 ms`；5 经典职业训练行扩增至 `37.5k–48.5k` 行 / `1,200` A10 种子，新增 `FOOL` `23,166` 行 / `800` A10 种子、all MAE `4.331` / Boss MAE `4.447` / 致死 AUROC `0.9762`；须待扩充后的大样本数据重训并过门禁后再替换）。经 `STS2_COMBAT_VALUE_ENABLED=1` 或 `combat_value_enabled` 在 `beam_search_best_turn_action` 末层执行 Bellman 重排（1 回合必斩硬护栏永不跳过、目标分配等价类去重防 `max_enemy_hp` 混淆、长线战局门控 `horizon_min_hp=90`）。未见 A10 配对验收全 5 经典职业早期即单调正向；R17 `CV v2`（叠加 Stage 1 Act 2+ 重复牌动态惩罚）进一步刷新 **`eval_r11_blind` 盲测（`20.635 → 20.889`）、`2,000` 局 A10（`20.839 → 20.909`）、`A0`（`30.880 → 31.052`）及 `FOOL` 400 局 A10（`19.282 → 19.495`）** 新高。
- **云端无头采样 + 本地评估微调 + Colab 训练三段式闭环（已实测 Linux x64 100% 一致）**：
  - 本地打包最小私有运行时（仅含 `sts2.dll` 等必要托管 DLL、本地化文本与 `catalog`，绝不进 Git）：`python3 scripts/pack_cloud_runtime.py`（产出 ~5.05 MB `.local/export/sts2_cloud_runtime_v0.115.0.tar.gz`）；
  - 在任意 Linux x64 云端环境（如 Gemini 云端或 Colab CPU）拉取仓库并上传该私有包后一键采样或跑配对 A/B：`./scripts/cloud_sample.sh --bundle /path/to/sts2_cloud_runtime_v0.115.0.tar.gz --characters ALL --runs 100 --ascension 10 --risk-gate --combat-value --synergy-head`（加 `--explore-rate 0.0 --no-telemetry --no-macro` 即为轻量云端 A/B 评估模式；多职业/多套件本机批跑亦支持 `scripts/headless_sampler.py --batch-json <tasks.json> --workers 7`，在单一持久 worker 池内跨职业轮询调度避免重复冷启动；自动将 Apple Silicon 纯 IL `sts2.dll` 的 PE 架构头对齐至宿主 `x64`、无 `sudo` 安装 `.NET 10 Runtime` + `Lib.Harmony 2.4.3` 规避容器 cgroup v2 段错误，并输出仅含 `.jsonl` 与汇总的纯遥测 `.tar.gz`）。已在 Colab `Linux x86_64`（2 vCPU）完成 5 职业 10 局同种子验收：**`10/10` 完成、全部 `84/84` 场 `combat_outcome` 与本机 macOS 逐场 `0` 偏差（93.0s）**。
- **离线人类先验选牌排序器（6 职业含 `FOOL`，R13）**：`draft_ranker.py` 以纯 Python 标准库加载在 Colab T4 GPU 上基于 Spire Codex `v0.115.0` 纯单人 `32,413` 局（`427,911` 条 3 选 1 决策，牌组重构精确率 `99.95%`）训练的 Listwise 选牌排序器（`draft_ranker_v0.115.0.json`，`1.0 MB`，Held-out top-1 `52.66%` / A10 胜局 **`59.77%`**，默认关闭由 `STS2_DRAFT_RANKER_ENABLED=1` 或 `--draft-ranker` 启用）。配合 `STS2_DRAFT_RANKER_SCHEDULE`（默认 `1:0-8=0,1:9-99=3,2:0-99=8,3:0-99=8`）与 `Defect` 融合版 `Risk Gate v2`（另新增实机可用 `FOOL` `risk_gate_v0.115.0_fool.json`，A10 测试致死 AUROC `0.9318`），在 **`2,000` 局 A10（`r5+r6` 1,000 dev + `eval_r11_blind` 1,000 盲测）** 上相对 `0bf0419` 基线取得 **`20.486 → 20.646 (+0.160)`、`A1: 887 → 907 (+20)`、`A2: 8 → 16 (2.00×)`**（其中 dev `20.605 → 20.795`, `A2: 3→11`；盲测 `20.367 → 20.497`, `A1: 429→441` 4/5 职业齐涨）；`Sts2Headless` 现已注册 `"fool"`（含 Arrows/Melodies 导出），故 `FOOL` 权重同时服务无头评估与实机 `autoplay.py`。经 R14 五波战斗尸检修复（`WELL_LAID_PLANS` 二代语义与 `Sly` 弃牌可见性、`CONQUEROR`/`Forge` 与 `BEGONE` 变形检查、`NO_ESCAPE` 递推与 `KIN_FOLLOWER` 易伤优先级、`SHADOWMELD` 格挡翻倍隔离与 `UP_MY_SLEEVE`/`BLADE_OF_INK` Shiv 建模、以及 `_is_unconditional_instant_energy_card` 精确回能过滤）后，同一 **`2,000` 局 A10** 进一步提升至 **`20.785`（`A1=928, A2=20`）**（dev 首破 21 层达 **`21.001, A1=480, A2=12`**，5/5 职业齐涨；盲测 **`20.568, A1=448, A2=8`**，4/5 职业涨，其中 Silent `+0.225`）。R15 补齐 Silent `LEADING_STRIKE` / `STORM_OF_STEEL`（Silent 400 局 A10 **`20.560 → 20.795 (+0.235, A1 +3)`**）并修复 Ironclad `STOMP` 与 `_is_finisher_card` 碰撞后，同一 **`2,000` 局 A10**（含 3 个未改职业沿用 R14 实测）达 **`20.824`（`A1=930, A2=18`）**（dev **`21.041, A1=481, A2=12`**；盲测 **`20.606, A1=449, A2=6`**；`A0` **`30.823`**）。同时 `convert_spire_codex.py` / `build_draft_ranker_dataset.py` / `colab_train_draft_ranker.py` 已支持 4 未改角色跨版本扩展（`v0.113.0–v0.114.0`）、`event_reward`/`ancient_reward` 与 `shop_buy`（屏蔽 SKIP，无色决策增至 `151k+`），`synergy_head.py` 新增默认 `1.0` 的 `upside_scale` / `STS2_SYNERGY_SCALE` 缩放通道；实测 **DR v2**（纯 `v0.115.0` 战斗测试 NLL `1.0881 → 1.0513`、Top-1 `52.66% → 54.64%`、A0 **`30.976, A2=51, W=2`**）在 A10 上微跌（`2,000` 局 `20.832 → 20.775`），**Syn v3**（6 职业 `32,411` 局人类轨迹，AUROC 相对基线 `+0.0437`）在 `dev_a10` 上逊于 on-policy **R6**（`20.657` vs `21.040`，关闭 Synergy 更降至 `20.575`），故默认权重仍保留 **R6 + R13**。R16（`2cf0887`）在 `combat_engine.py` 动态追踪同回合打出的 `FEEL_NO_PAIN`/`DARK_EMBRACE`（含 Shiv 消耗触发）、开放第 2+ 张联动过牌折减 EV 并将严格零危害无限循环奖励提至 **`+60`**，同一 **`2,000` 局 A10** 刷新项目新高 **`20.839`（`A1=934, A2=17`）**（dev **`21.043, 482/11`**；盲测 **`20.635, 452/6`**；`A0` **`30.880, 223/48, W=1`**）；同时新增默认关闭的先古遗物排序器 `ancient_ranker.py`（`ancient_ranker_v0.115.0.json`，`643.7 KB`，8 位先古 6 职业留出 3 选 1 准确率 **`59.27%`**，经 `STS2_ANCIENT_RANKER_ENABLED=1` 启用；`α=25` 在 `dev_a10` Defect 达 `25.110, A2=10` 但因 Neow `GOLDEN_PEARL` 过权重使总分降至 `20.941` 故默认关闭）；纯 `v0.115.0` 无旧版/无 `shop_buy` 的 **DR-v115-cbev** 将 A0 推至 **`30.923 (223/50, W=3)`** 且 Silent A10 **`21.018 (+0.190)`**、`APOTHEOSIS` `+0.88 → +3.17`，但 `2,000` 局 A10 为 `20.814`（Defect `-0.317`）仍低于 R13 **`20.839`**；移除 26 张硬扣分与放宽 2 张重复牌惩罚（Item D）使 `A2` 由 `11 → 14` 但 `A1` 由 `482 → 471`，已按门禁回滚。R17（Stage 1 `c0e6643` + Stage 2）实现 Act 2+ 动态第 2 张重复牌惩罚（Act 1 与第 3+ 张保持严格，2,000 局 A10 `20.839 → 20.850`, `A1=934` 零回落, `A2: 17 → 21`），在 `Sts2Headless` 与 `headless_sampler.py` 补齐 `FOOL`（含 `arrows` / `total_arrows` / `melodies_this_turn` / `melodies_played_this_turn` 导出）并采集 `3,991/4,000` 局 6 职业同策略数据后，单次 Colab T4 训练 `6×` 纯 A10 `CV v2` 与 `1×` 6 职业 `Syn v4`：500 局快筛发现 `Syn v4` 因 `A10=85%/A0=15%` 与 `Stage 1` 截断导致 `base` 欠校准、弱 `L2=0.008` 且未设 `--target-syn-std` 致 `syn` 方差放大 `5.7×`（`21.092 → 20.720`, Fool `19.855 → 19.380`）故淘汰并保留 **R6**；全量合入 **6 职业 `CV v2`**（无筛选偏差）后，**`eval_r11_blind`（1,000 盲测）达 `20.889`（`+0.245, A1: 452 → 468, A2=9`，4/5 职业涨 `+0.215 ~ +0.620`）、`2,000` 局 A10 刷新项目新高 `20.909`（`A1=943, A2=15`；dev `20.929`）、`diag_a0_greedy` 刷新新高 `31.052`（`A2=53, W=1`），新增 `FOOL` 400 局 A10 `19.282 → 19.495 (+0.213, A1: 106 → 111)`**。R18 按四波推进并严格依据 `v0.115.0` 目录原文与两段式门禁去粗取精：(1) **Wave 1 `FOOL`**：补齐 5 张 `STRIKE_FOOL` 起始套牌、`SADNESS` 入 `STATUS_AND_CURSE_IDS` 与无 payoff 塞牌扣分、修复 `HEAVY_SHOT` Aim 倍率（`2 → 3/4`）及**将 `"Aim affects this card 3 times."` 误判为 `hits=3/4` 的重大战斗 bug**、补 `REPEAT_SHOT` / `BOUNCE` / `CHO_KI` 回退、`HOBBLING_SHOT`/`NAIL` 共享 debuff 与 `CHO_LIMBS` 双倍格挡解析，并在 `draft_engine.py` 接入 `stretch`、Arrow 饱和曲线、`BLOSSOM_SHOT`/`WREST`/`RHYTHM_STRIKE` 与旋律协同（`FOOL` 400 局 A10 **`19.495 → 20.098 (+0.602, A1: 111 → 141, A2: 0 → 1)`** 突破 20 层）；(2) **Wave 2 `NECROBINDER`/`REGENT`**：保留 `NECRO_MINION` 核心 `+20`（宽泛降分实测 `-0.313` 已回滚），仅精准收紧 `SIC_EM`/`SPUR`（Necro 400 局 **`18.448 → 18.622, +4 A1`**）；修复 Regent 产星计数（含 `SHINING_STRIKE=2`、消除 `SOLAR_STRIKE` 叠加过抓）、`PATTER` 豁免纯防 `-10`、`PARTICLE_WALL` 回手估值及 `combat_engine.py` 中 `SOVEREIGN_BLADE+`（1 费）/`SOLAR_STRIKE+`/`ALIGNMENT+`/`TURBO+`/`ADRENALINE+`/`FORGOTTEN_RITUAL+`/`NEUROSURGE+` 兜底；(3) **Wave 3 `DEFECT`/`IRONCLAD`/`SILENT`**：`semantic_sieve` 与 `draft_engine` 打通 `SHATTER`/`QUADCAST`/`DUALCAST`/`MULTI_CAST+` 与 `orb_slots`（状态牌扣分实测拖累 Defect `-0.325` 已回滚）、`SIGNAL_BOOST` 改按 `powers>=2`、`EXPECT_A_FIGHT` 剔除能量图标误匹配（保护 `DEMESNE` 得能图标）并升至 `attacks>=7`、`NOXIOUS_FUMES` 补回合初 AoE 毒估值与升级加权（Silent **`21.150 → 21.180, A2: 3 → 5`**）；(4) **Wave 4 `Syn v5`**：`scripts/colab_train_synergy_head.py` 新增向后兼容的 `--stage1-max-per-run`、`--ch-asc-balance-power`、`--calib-p80-bias`、`--syn-l2`、`mean_abs_syn1` 与 `gate_check`，在 Colab T4 复用 `syn_v4_6char.tar.gz` 跑通 3 组校准实验（`v5a/v5c` `cov80` 达 `0.792–0.840`, `ASC0=0.797`, `ASC10=0.811`, `mean|syn1|` 降至 `1.10–1.18`, `P80_pb=1.686–1.692` 优于 R6），但快筛 `v5a`（`20.696`/Fool `19.933`）与 `v5b`（`20.708`/Fool `19.918`）均负于 **R6**（`20.918`/Fool `20.095`），诊断系观测 `V(deck+c)-V(deck)` 混杂所致，已淘汰并保留 **R6**。R18 全量门禁 `2,649/2,650`（仅 A0 Silent 1 局 F41 超时）：**`eval_r11_blind`（1,000 盲测）刷新新高 `20.928 (A1=471, A2=7)`**、**6 职业 `2,400` A10 由 `20.673 → 20.741 (+0.068, A1: 1,054 → 1,076, A2: 15 → 17)`**、经典 `2,000` A10 `20.870 (935/16)`（`2,000/2,000` 零超时，dev `20.812`）、`diag_a0_greedy` `30.779 (215/53, W=1)`。R19 Part 1 按“零重训诊断 + 纯战斗/机制真值修复”推进：(1) **Phase 1 `R6` 零均值快筛（已淘汰回滚）**：离线分解证伪 `deck_size_log` 混杂假设（仅占 `-0.001 ~ -0.004`，主因系卡牌 token 特征伪负相关），在线 `eval_r5_greedy 500` 得 `20.680`（`-0.238`），立即回滚；(2) **Wave 2A `FOOL` 纯战斗引擎**：`combat_engine.py` 修复 `WAH_BLAST` 条件双段（仅 `CHO`/`KI` 旋律）、`NAIL` 需 Impaled 门控、`HARMONIC_SHIELD` 旋律格挡段数、`CHO_KI` 回合内 `stretch_spent` 回收、`SERRATED_ARROWS`/`HONING`/`QUIETUS`/`DISLIKE_YOU` 倍率与顺序消耗（含背包斩杀与 Beam）、`KI_REST`（`4/5`）与 `YAH+`（`0E`, `+1`），并对齐 `test_m8_live_bugfixes.py` 中 `Yah!+` `v0.115.0` 词条（`FOOL` 400 局 A10 盲测 **`20.098 → 20.638 (+0.540, A1: 141 → 155, A2=1)`**，较 R17 累计 **`+1.143`**）；(3) **Wave 2B Act 2 Boss 三巨头**：本地 `.local/.../RunSimulator.cs`（已重建 Release DLL）与 `headless_sampler.py` 打通 `SURROUNDED.facing` 对齐实时 MCP，`event_engine.py` 合并 `KNOWLEDGE_DEMON` 选诅咒丢失的 `max_energy`/`status`/`powers`，`monster_engine.py` 补 `SANDPIT`，`combat_engine.py` 补 `FRANTIC_ESCAPE` `sandpit==2` 非斩杀保命加分与 `retain_hand` 保留；(4) **Wave 2C Defect 正则与去重**：`semantic_sieve.py` 与 `draft_engine.py` 修 `MULTI_CAST+`/`TEMPEST+` 的 `X+1` 正则，去重 `CAPACITOR` 叠加（`+25 → +8`）（Defect 399 局 A10 **`24.203 → 24.444 (+0.241, A1: 288 → 290, A2: 6 → 8)`**）。R19 Part 1 全量门禁 `2,648/2,650`（仅 `silent_a0_0007` 与 `eval_unseen_r6_defect_a10_0083` 2 局 A3 F41 瞬时超时）：**`eval_r11_blind`（1,000 盲测）刷新历史新高 `20.980 (A1=473, A2=9)`**、**`eval_r5_greedy`（500）达 `20.974 (238/3)`**、**经典 `1,999` A10 刷新新高 `20.915 (937/17)`**、**6 职业 `2,399` A10 刷新新高 `20.869 (1,092/18)`**（`+0.128` vs R18），`diag_a0_greedy` `30.679 (215/51, W=1)`。R19 Part 2 重构 **`Syn v6` 上下文动作优势头（`sts2_auto/core/advantage_head.py` + `scripts/build_syn_v6_dataset.py` + `scripts/colab_train_syn_v6.py`）**：彻底抛弃 `V(deck+c)-V(deck)` 观测差分，基于 `r17_pool` + `r13_pool`（`7,998` 局 / `74,222` 条 `card_reward`，含 `11,248` 条无偏探索样本）在 Colab T4 训练两阶段残差 `Q_adv(s, c) - Q_adv(s, SKIP)`（零泄漏，PyTorch/Python 对齐 **`1.14e-6`**）。优选 **`v6c_ew3_awr015`**（`advantage_head_v0.115.0.json`, `564 KB`）全部 6 职业留出无偏探索相关 `test r_exp` 全正（整体 **`+0.1829`**，`FOOL +0.2562`）；F03 体检彻底纠正 `Syn v5` 伪负偏置（`OFFERING +2.38`, `GLACIER +2.31`, `DEEP_STRETCH +0.19`）。线上严格验证：全量替换经典 5 职业（`1,500` 局 `r5+r11`）为 `20.775` vs `R6 20.978`（`-0.203`，主要受 `Defect -0.587` 拖累）故经典保留 **`R6`**；而在 `R6` 零覆盖的 **`FOOL`** 上（合计 `800` 局：原 `400` 盲测 **`20.638 → 20.695, +0.058`** + 全新未触碰 `400` 局 **`20.385 → 20.473, +0.087, +5 A1`**，合计 **`20.511 → 20.584, +0.072, +6 A1`**）稳定胜出，故已接入 `event_engine.py` 在 `--synergy-head` 启用且 `character == FOOL` 时自动回退 `advantage_head`（`Regent` `400` 局亦达 `19.902 → 20.100, +0.198, +10 A1, +1 A2`，保持默认不替换 `R6`，可按 `STS2_ADV_HEAD_ENABLED=1 STS2_ADV_CHARS=...` 显式开启）。R20 按“确定性 Bug 隔离修复 + 静音限速同策略纯 A10 采样 + 逐职业独立 A/B 门禁”推进：(1) **`REGENT` 盲测确认**：全新 `400` 局 `eval_r20_regent_oos_a10` 上纯 `R6 19.53 (153/2)` vs 纯 `v6c 19.31 (145/1)`（与 R19 合并 `800` 局持平 `19.716` vs `19.705`），维持经典默认 `R6`、`FOOL` 回退 `v6c`；`STS2_ADV_MIN_FLOOR=9` 实测 `FOOL` `20.390` vs `20.500`（`-0.110`）确认 `v6c` 在 Act 1 前期有正收益故不加该默认门控（仅保留可选环境变量）；(2) **Wave 1A `FOOL` 确定性修复（`5d7f554`）**：修复 `WHISTLING_ARROWS` 假阳性误判为射击牌（战斗与选牌）、`HIDDEN_ROOTS` 误即时加 Stretch（保留 `BOUNCE`）、补 `TIMBER` 击杀溅射 `30(35)` AoE 与 `LOCKED_IN` `Shoot` tutor，隔离 5 个猜测性抓牌加分后 `FOOL 800` 局由 `20.584 (311/1)` 升至 `20.620 (313/2)`（比混加分版高 `+0.085`）；(3) **Wave 1B `IC/NB/RG/Sieve` 确定性修复（`2e690a7`）**：恢复 `cost >= 3` 自减费/免费/0 费豁免正则并给 Act 1 `tempo_atks` 加速补 `c_cost <= 2` 守卫（`IRONCLAD 400` 局 **`20.435 → 20.635, +0.200, +3 A1, +2 A2`**；`REGENT +0.053`）、修 `NECRO_MASTERY` 误判自残、`FRIENDSHIP` 扣力量、`CORRUPTION` 0 费技能、`ORBIT`/`AUTOMATION` 条件回能、`DEATHBRINGER` 联动虚弱及 Forge/Ethereal 悬停词泄漏；(4) **Post-R20 纯 A10 采样与单职业独立选优**：采 `r20_pool` `4,799/4,800` 局（`Fool 1,600` + `IC/SI/RG/NB` 各 `800`，`exp=0.12`, `--record-turns`），在 Colab 单 VM（`120.7s`）训练 6× `CV v3` 与 6× `RG v2` 后逐职业独立 `400` 局 A/B（`--workers 2` 全程 `~62°C` 零风扇噪音），仅采纳 3 个净胜模型：**`SILENT` `RG v2`**（`15,014` 行，`offset_all +0.95→+1.24`, `exc 0.130→0.093`, `21.258→21.488`）、**`NECROBINDER` `CV v3`**（`64,946` 行，`boss_mae 6.900→6.536`, `18.622→18.758`）与 **`FOOL` `CV v3 merged`**（`72,990` 行，3.15× 数据量，`oos 20.520→20.575`）；其余 `RG v2`（因 CQR 偏置骤降 `-0.51~-1.05` 欠保守，如 `IC -0.700`）与 `CV v3` 均按门禁淘汰。R20 **`3,049/3,050` 全量合入门禁**（仅已知 `eval_unseen_r6_defect_a10_0083` A3 F41 超时）**全面刷新历史新高**：**经典 `1,999` A10 首破 21 层达 `21.047 (941/21)`**（`+0.132` vs R19；`r5 21.130`、`r6 21.076`、`r11_blind 20.991 (472/11)`）、**`FOOL b1+b2` `400` 盲测 `20.957 (165/1)`**（`+0.262, +9 A1, +1 A2`；`b1=21.350`；`800` 局合计 **`20.766 (318/2)`**）、**6 职业 `2,399` A10 首破 21 层达 `21.032 (1,106/22)`**（`+0.163, +14 A1, +4 A2`）、**`diag_a0_greedy` `250` 局 `31.256 (220/57, W=3)`**（`+0.577, +2` 胜）。R21 按“Risk Gate 全验证集 CQR 重校准 + `Syn v6d` 扩数据重训检验 + `sts2.dll` IL 溯源与缺陷修复”三线推进：(1) **Priority 1 `RG v2` full-val `α=0.92` 零重训重校准**：`NECROBINDER`（升级至 `13,126` 行，`val=1,654`，`test_exc_after=0.0857`；单变量 `18.758 → 18.818, +8 A1, +2 A2`）与 `SILENT`（`15,014` 行，`val=1,869`，`offset_all 1.245 → 1.693`, `elite 0.750 → 2.818`, `test_exc_after=0.0837`；单变量 `21.488 → 21.555, +1 A1`）合入默认权重，其余 3 职业（`IC 20.035` / `RG 19.795` / `FOOL 800 20.620`）均按门禁淘汰；(2) **Priority 2 `Syn v6d`**：`scripts/build_syn_v6_dataset.py` 新增 `--include-r20` 构建 `12,797` 局数据集（`FOOL=22,886`）并在 Colab T4 训练 3 臂；`FOOL 800` 三臂（`20.663 / 20.666 / 20.709`）均略逊 R19 `v6c`（`20.766`），`NECROBINDER 400`（`18.558`）低于 `R6`（`18.758`），`REGENT` 新盲测 `400`（`19.235`）低于 `R6`（`19.520`），故全部保留 **经典 `R6` + `FOOL v6c`**；(3) **Priority 3 根因与机制修复（`ed2a634` + `Sts2Headless`）**：修复 `draft_engine.py` 悬停词 `"Replay"` 误匹配（消除 `SWORD_SAGE`/`TRANSFIGURE`/`HIDDEN_GEM` 虚高 `+73.0` 与 `replay_mult=2`）、`SWORD_SAGE` 零锻造守卫、`VOID_FORM` 终结回合降权（`+48→+22`），修复 `combat_engine.py` `SIC_EM` 三连缺陷（召 `4` 非 `5`、按目标追踪并同步更新 `osty_hp`/`max_hp`/`alive`）与移除 `MELANCHOLY` 死代码，新增经 `sts2.dll` IL 实证的 `EXPLOSIVE_ARROWS` 无条件 AoE（`8/11`），并在本地 `.local/.../RunSimulator.cs` 补丁 `SoulNexus.AfterDeath` 空引用保护彻底消除历史遗留 `eval_unseen_r6_defect_a10_0083`（`A3 F41` 超时 → `A3 F46` 正常结算）。R21 **`3,050/3,050` 全量合入门禁（`4P2E` 模式，`err=0` 零报错！）全线刷新历史新高**：**经典 `2,000` A10 达 `21.126 (957/25)`**（`+0.079, +16 A1, +4 A2`；`r5 21.152`、`r6 21.198`、**`r11_blind` 首破 21 层达 `21.077 (484/13)`**；5 职业全部正增长：`Defect 24.485`、`Silent 21.555`、`Ironclad 20.695`、`Regent 20.012` 首破 20 层、`Necrobinder 18.883` **`+0.125, +12 A1, +2 A2`**）、**`FOOL b1+b2` `400` 盲测 `20.988 (165/2)`**（`b1=21.370`；`800` 局 **`20.788 (318/3)`**）、**6 职业 `2,400` A10 达 `21.103 (1,122/27)`**（`+0.071, +16 A1, +5 A2`）、**`diag_a0_greedy` `250` 局 `31.640 (225/59, W=4)`**（`+0.384, +5 A1, +2 A2, +1 W`；`Ironclad 1W / Silent 2W / Defect 1W`）。R22 针对 R21 遗留的两项系统性瓶颈完成定位与修复：(1) **Risk Gate 归因与原生集成（`risk_gate.py` `BlendedTreeEnsemble`）**：实测 `rg_*_test.csv` 确认 `FOOL` 原模型低估战损约一半（`elite p50=15.58` vs 真实 `24.39`）误打误撞更激进，而 `a92` 准确度更高（`auroc 0.9318 → 0.9707`）但在当前路线/营火多闸门下过严（`FOOL blend50 20.695`、`IC blend50 20.657/+6 A1` 均保留原模型）；**`REGENT` `50/50` 集成**（`risk_gate_v0.115.0_regent.json`, `1.1.0-blend50`, `2.2 MB`, `test_a10 brier 0.0440` 优于双单模）在 **`800` 局 A10 双盲**（`r5+r6+r11 20.012 → 20.230, +0.218, +3 A1, +1 A2`；全新 `eval_r20_regent_oos_a10 19.520 → 19.535, +0.015, +2 A1`）与 **`A0 50` 局**（`29.980 → 30.600, +0.620, +1 A1`）全部正增长并正式上线；(2) **`Syn v6` 训练器 Bug 修复与 `v6e` 检验（`colab_train_syn_v6.py`）**：定位并修复 `r20_pool` 引入 `pol=2`（占训练集 `35.5%`）却被 `pol_oh(2)` 静默折叠进 `pol=1` 的严重残差污染 Bug，新增动态 `num_pols`、`huber_exp`/`corr_exp` 早停、`a0_boost`、`T_max=eff_epochs` 与按 `val pred_std` 标定 `adv_scale`；Colab T4 训练 `v6e`（对齐误差 `8.21e-7 ~ 1.79e-6`）在 `FOOL 800`（`20.742, +1 A2`）略逊 `v6c`（`20.788`），`R6 + 0.6*v6eb` 首次在 `REGENT 400`（`+0.053`）与 `NECROBINDER 400`（`+0.012`）赢过纯 `R6`，但在 `REGENT OOS 400`（`19.520` vs `19.535`）持平微负，故默认仍保留 **经典 `R6` + `FOOL v6c`**。仅更新 `REGENT` 权重（其余 5 职业与 R21 逐位一致）后，项目总计（投影）：**经典 `2,000` A10 `21.169 (960/26)`**（`r11_blind 21.153, 488/13`）、**6 职业 `2,400` A10 `21.139 (1,125/28)`**、**`diag_a0_greedy` `250` 局 `31.764 (226/59, W=4)`**。R23 按“先 1（IL 实证机制修复）后 2（`Syn v6f` 峰值收敛验证）”完成两阶段推进：(1) **Phase 1 确定性修复（`6f0d13a`，零 C# 模组改动）**：修复 `semantic_sieve.py` / `combat_engine.py` / `draft_engine.py` 中 `CALL_OF_THE_VOID`/`SCULPTING_STRIKE` 的 `Ethereal` 悬停词泄漏，阻止 `in_combat=True` 的 7 张延迟 Power 误触发即时 `creates_random_card`（消除虚假 `+34.0` RNG 奖励、解除 Stage 1A-1 阻塞与 `turn_planner.py` 无谓重规划）；移除 `get_enemy_thorns` 对 `REFLECT` 的误判并补齐 `REGENT` `REFLECT` 反伤、`ORBIT` 每 4 费回能排序、`PARTICLE_WALL` 回手重复施放；删除 `sts2.dll` 不存在的 `CHO_KI` `stretch_spent` 伪退还累加器并补齐 `FOOL` `KI_VERSE` 叠加 `+1` 重放（含攻击/格挡倍率）、`CHO_CHORUS` 左至右免费自动打手中 `Wah`/`Ki` 及 `WAH_SYMPHONY` 未解析回退。R23 Phase 1 **`3,050/3,050` 全量合入门禁（`4P2E` 模式，`err=0`）再次全面刷新历史新高**：**经典 `2,000` A10 `21.184 (961/26)`**（`eval_unseen_r6 21.410 (241/8)`、`eval_r11_blind 21.162 (488/13)`；`Defect 24.515`、`Silent 21.555`、`Ironclad 20.707`、`Regent 20.227`、`Necrobinder 18.915`）、**`FOOL b1+b2` `400` 盲测首破 21 层达 `21.040 (166/2)`**（`800` 局 **`20.845 (321/3), +0.057, +3 A1`**）、**6 职业 `2,400` A10 `21.160 (1,127/28)`**、**`diag_a0_greedy` `250` 局 `31.736 (226/59, W=4)`**；(2) **Phase 2 `Syn v6f`（`colab_train_syn_v6.py --preset v6f`, `lr=1e-3, max_ep_adv=5~6`）**：Colab T4 产出 `pol_oh(3)` 最优离线臂 **`v6fc`**（`ep=5, r_all=+0.1658, r_exp=+0.1607, 6 职业全正, parity=1.38e-6`）；但 `2,800` 局线上 A/B 中 `v6fc_fool_800`（`20.793, 318/4`）与 `v6fa_fool_800`（`20.769, 319/4`）均以微弱 `A1` 差距逊于 R19 `v6c`（`20.845, 321/3`，`v6f` 令 `A2: 3→4`），`R6 + 0.6*v6fc` 在 `REGENT OOS 400`（`19.510` vs `19.527`）与 `NECROBINDER 400`（`18.907` vs `18.915`）略低于纯 `R6`，故严格按门禁保留 **经典 `R6` + `FOOL v6c`**。R24 针对 **Regent 印无色牌流（Create / Colorless Engine）** 完成 `sts2.dll` IL 全量 718 卡审计与两步隔离验证（零 C# 模组改动）：(1) **Wave A / A2 确定性 Bug 修复（`2b2d13c` + `451e83b`）**：修复 `draft_engine.py` `create_enablers` 漏算（补齐 `BUNDLE_OF_JOY`/`JACK_OF_ALL_TRADES`/`JACKPOT`/`DISCOVERY`/`SPLASH`/`CRASH_LANDING` 等）与假阳性（移除 `ARSENAL`/`PILLAR_OF_CREATION`/`ROCKET_PUNCH`/`SMOKESTACK`/`TRASH_TO_TREASURE`/`ALL_IS_WELL` 6 个纯 Payoff、`BLADE_SYMPHONY` `creator=null` 与抽牌检索卡，12 张 `Forge` 卡合并封顶 `1`），排除 `ASCENDERS_BANE` 等不可打/诅咒状态牌出 `zero_cost_cards`；将 `semantic_sieve.py` `RANDOM_GENERATION_PATTERNS` 锚定到真实生成动词（消除 `DRAIN_POWER`/`BEAT_DOWN`/`CATASTROPHE` 等全部假阳性）并拆分 `playable_create_enablers` 服务于 `AfterCardPlayed` 触发的 `PALE_BLUE_DOT`/`PANACHE` 门控；Wave A2 全 6 职业 + Regent OOS **`2,800/2,800` 局 `err=0`**：`REGENT 400` `20.227 → 20.310 (+0.083, +5 A1)`、`REGENT OOS 400` `19.527 → 19.625 (+0.098, +3 A1)`、`NECRO` `18.915 → 18.960`（彻底修复 Wave A1 `DRAIN_POWER` 误判导致的 `-0.223` 回退）、`SILENT` `21.555 → 21.608`、`IRONCLAD` `20.707 → 20.760`、`DEFECT` `24.422 (27W/27L)`、`FOOL` `20.935 (8W/12L)`；(2) **Wave B 最小 IL 协同修复（遵循 A10 遥测实证，零盲加无条件分）**：不动 `QUASAR`/`JACK_OF_ALL_TRADES`/`DISCOVERY`/`PALE_BLUE_DOT`/`HEIRLOOM_HAMMER`/`BUNDLE_OF_JOY` 无条件分值，排除多人卡 `LARGESSE`（`AnyAlly`），新增按 IL 触发权重计数的 `create_triggers`（`BUNDLE_OF_JOY` `3/4`、`JACKPOT`/`CRASH_LANDING` `3`、`SPECTRUM_SHIFT` `2`、`JACK_OF_ALL_TRADES+` `2`，其余 `1`、`Forge` 封顶 `1`）解锁 `ARSENAL`/`PILLAR_OF_CREATION`/`SUPERMASSIVE` 并补充持 Payoff 时的反向产牌协同分 `min(28, 10 × trigger_weight)`。精简 `REGENT` 双盲确认零报错：`(r5+r6+r11)` `400` 局 **`20.310 → 20.343 (167/4)`**（`3W/1L`, `+0.033`）、`OOS 400` **`19.625 → 19.633 (159/2)`**（`2W/1L`, `+0.007`）；**`REGENT 800` 合计较 R23 `46W/27L (+0.110 ± 0.091, t=+1.21, +10 A1, +1 A2)`**；项目投影（Wave A2 5 职业 + Wave B `REGENT`）：**经典 `2,000` A10 `21.218 (971/24)`**（`r5 21.062`、`r6 21.410`、**`r11_blind 21.201 (489/15)`**）、**6 职业 `2,400` A10 `21.171 (1,131/26)`**。R25 基于 6 路并行只读审计报告（`.local/audits/r25_parallel_audit_20261227.md`）按四波隔离验证并落盘（零 C# 模组改动、零 Colab）：(1) **Wave 1（`1e24a24`，战斗/CV/sieve/turn_planner）**：修复 `combat_value.py` `AFTER_IMAGE`/`AFTERIMAGE` 双计、`DISMANTLE`/`SPITE` 条件多段假斩杀与 `DARKNESS+` `hits=1`、`applies_vulnerable`/`weak` 过宽（剔除 `COLOSSUS`/`BULLY`/`CRUELTY`/`VICIOUS`/`BRAND`/`BULK_UP`/`TRACKING`/`DOUBT`/`DEBILITATE` 等）、`ESCAPE_PLAN` 无条件格挡、`_is_sly_card` 对 `HAND_TRICK`/`MASTER_PLANNER` 悬停词泄露、`_kw_exh_self` 与 `semantic_sieve.py` 5 类悬停词误报（**全 718 卡误报 `32 → 0`**，保留 `ECHO_FORM`/`FAKE_EX` 无描述关键词兼容）、`solve_lethal_knapsack` 9 处 `max_cards_to_play`/`battle` 透传、`_hits_needed_to_kill_single_enemy` `SLIPPERY+Block` 顺序、药水 Artifact/Vulnerable 精确值与 `INTANGIBLE`、`new_atk_cost_delta` 潜在 `NameError`，以及 `turn_planner.py` `HEAVY_SHOT` `hits=1` 与 4 张 Shiv 牌计数（`1,000` 局合计 `45W/36L, +3 A1`；`IRONCLAD 400` **`20.760 → 20.832, +6 A1, 41W/28L`**）；(2) **Wave 2（`be483ab`，单职业机制修复）**：修复 `RESONANCE`（战斗 `+1/+2 Str` + 永久 AoE `-1 Str`，同步修 `BRAND`）、`SEEKING_EDGE` `Forge 7/11` 与 `FENCING_MANUAL` 解锁（遥测证伪并按门禁回滚 `CONQUEROR`/`SUMMON_FORTH` 去 `-60` 门禁：`RG 400` `20.255 → 20.282`）；剔除 `NEUROSURGE` 自挂厄运进攻分并补 `-18.0` 风险扣分（抓率 `89%`, `all_remΔ=-1.32`）、修复 `SHARED_FATE`/`FRIENDSHIP` 自减力量与 `_RE_STR_LOSS`、`SYNCHRONIZE`/`HOTFIX`/`HYPERBEAM` Focus、`_armaments_upgrade_preview`（`TRUE_GRIT +2`/`BLOOD_WALL +4`）及 `ironclad.py`/`silent.py` 文本过滤 Bug（`w2bc_500`: `Δ=+0.016±0.038`，`IRONCLAD r11[0:100]` 较 R24 累计 **`21.000 → 21.630, +0.630, +9 A1`**）；(3) **Wave 3A（`d186ce0`，宏观与商店纠偏）**：排除 `ASCENDERS_BANE`/`Eternal`/`Quest` 于 `risk_gate.py` 删牌与营火锻造样本、纠偏 `VAKUU` 颠倒的 `DISTINGUISHED_CAPE`/`SERE_TALON`（同步 `test_gate3.py`）、下调默认商店遗物分 `72 → 64` 并将 `MEMBERSHIP_CARD`/`THE_COURIER` 提至 `92`、补齐 `SOZU` 禁买药水；三臂单因素定位证实放开 `SKIP veto=True` 时 `R6` 钳制（`P1-01`）会导致 `DEFECT` 暴跌 `-0.870 (11W/21L)`，立即回滚后 `w3ac_600` 达 **`Δ=+0.017±0.048 (6W/4L)`**（`DEFECT 24.960, +1 A2`、`REGENT +0.200`）；（4）**Wave 4（`P0-02` 采样泄露修复）**：`state.py` `get_current_deck` 返回浅拷贝消除别名，`headless_sampler.py` 写 pre-pick `deck`（标 `deck_is_pre_pick=True`）并在 `game_over` 向 `combat_outcome` 写入 `run_won`，`build_syn_v6_dataset.py` 对旧无标记启发式行自动剥离末位 post-pick 卡。R26（分支 `feat/r26-foundation-and-clean-retrain`）完成底座特征/编译器一次性修复、高证据单变量规则 A/B、干净 6 职业采样重训检验与用户确认规则/Live MCP 修复：(1) **Phase 1 底座与卫生清理（`3aacd8a`）**：导出只读公开分幕遭遇池 `sts2_auto/data/act_encounter_pools_v0.115.0.json`（4 幕，零未来房间透视），修复 `P0-01`（`risk_gate.py` `_normalize_pool_targets` 兼容 `next_normal_candidates`/`next_elite_candidates`/`act_boss`/`normal_phase` 并保持 0/1 二值树分布，同步补齐 `headless_sampler.py` 与 `monster_engine.resolve_risk_gate_pool_profile`）与 `P2-07`（`is_boss_ahead_by_floor` 消除 `floor=34 % 17` 漂移、跨幕清空 `next_node_is_boss`/`next_node_forced_elite`）；修复 `semantic_sieve.py` / `mechanism_schema.json`（新增 `ON_ENERGY_SPENT`）/ `compile_mechanisms.py`（补 `temp_*`、`BORROWED_TIME`、`STRANGLE`/`RAGE`、12 张 `osty deals` 前置、`HIGH_FIVE`、`ALL enemies lose` 保护、`NEUROSURGE` `SELF` Doom、`CALCIFY` `PASSIVE_AURA`、`ORBIT`/`AUTOMATION`/`PANACHE`/`CACOPHONY`/`THE_SEALED_THRONE`/`SPINNER+`/`BIASED_COGNITION`/`WRAITH_FORM`/`TORIC_TOUGHNESS` 等周期规则、`BLESSED_ANTLER` 3 Dazed 及 42 张多人卡 `meta.is_multiplayer`、`BLADE_SYMPHONY` `MULTIPLAYER_ALLY`）并全量重编译验证 6 份 `mechanisms_v0.115.0_*.json`（`validate_mechanisms.py` 全过、悬停词/Replay 泄漏 `0`）；`feature_encoder.py` 与 `synergy_head.py` 防护 `SELF` Doom 与负 `Dex`/`Focus` 误计并补 5 类遗物触发；`combat_value.py` 修正 `P1-18` 过期 power ID、补 10 项缺失 debuff 与 post-hit `Blur`/`Osty`/EOT 投影；清理 `scripts/headless_sampler.py` 11 个与 `sts2_auto/` 10 个死/STS1 ID（`FLEX` 改为 `gain \d+ strength this turn` 正则），`tests/sts1_compliance.py` 纳入 `scripts/` 扫描并修复一批 `P2-14` 过期测试 fixture；(2) **Phase 2 单变量规则 A/B（`2bca815`）**：7 组 200 局配对筛查（`err=0`，全部臂携带一致 `sts2_auto/params/*.json`）仅合入 `DEBILITATE` 2× Vuln/Weak 真实模拟（`NECROBINDER 200`: **`+0.055 ± 0.046, 2W/0L/198T`**），拒绝/回滚 `REGENT GLOW`（`-0.305`）、`FOOL ENCORE`（`-0.105`）、`fool_params.json` 回退（`-0.820, A1 -10`）、`*=0.68` 调整（`-0.045`）、`BURNING_BLOOD`/`MOTB` 续航（`-0.020`），`WRAITH_FORM`/残余升级差值（`0W/0L/200T`）暂缓；(3) **Phase 3 干净 6 职业采样、Colab 重训与 2×2 归因**：采 `.local/telemetry/r26_pool/` **`3,600/3,600` 局 `err=0`**（`500 A10 + 100 A0` × 6 职业含 `DEFECT`，`37,549` 场 `100%` `run_won`、`176,088` 回合快照、`35,433` 选牌 `100%` `deck_is_pre_pick=True`、`95.4%` `upcoming_pool_profile`），新增 `--cqr-alpha`、`--r26-pool` 与 `scripts/colab_train_r26_batch.py` 并在单次 Colab T4 会话（`278.7s`, 完成后即刻停止）完成全套训练。离线与 `600` 局同种子（`r26fin`）2×2 拆解证实：新 `R6`（3,000 局）/ `v6f`（3,600 局）未过离线门禁，新 `RG`（`~5k` 行/职业，远低于原 `13k–26k`）致 `fin_rg_only_600 vs fin_code_only_600` **`-0.272 ± 0.238`（`DEFECT -1.000`, `IC -0.880`；`FOOL` 新 RG 离线 AUROC 跃至 `0.9732`）**，新 `CV`（`~20–26k` 回合/职业，低于原 `37–73k`）致 **`-0.098 ± 0.139`**，而 **R26 代码（`2bca815`）+ 现有默认权重** 为 **`21.177 → 21.152 (-0.025 ± 0.248, 130W/122L, A1 284=284, A2 7→8)`**。按“只合入净正收益权重”纪律，默认 `sts2_auto/data/` **全部保留既有权重**（未覆盖任何模型文件）；新训练包存档于 `.local/telemetry/r26_models/` 供后续扩充至 `~10k–12k` 局重训使用；(4) **Wave 4 确认修复（`P1-11`/`P1-15`/`P1-06`/`P0-03`）**：依用户确认的 STS2 底层规则，`combat_engine.py` 让全部 Osty 攻击跳过玩家侧 `Strength`/`Vigor`/`Weak`（且不消耗 `Vigor`，但保留 `Lethality` 生效与消耗及 `test_13_lethality_prefers_heavy_attack_before_fetch`），`FIEND_FIRE` 基于已烘焙 `m_hit` 修正 `new_vigor_used` 扣减与 `pen_nib_baked_in` 守卫，`draft_engine.py` 以 42 张 `_MULTIPLAYER_CARD_IDS`（与 6 份机制表 `meta.is_multiplayer` 精确一致）与 `"an ally"`/`"allies"`/`"random ally"`/`"teammate"` 全面隔离单人评估/锻造/附魔/创建协同，`mod/STS2_MCP/McpMod.StateBuilder.cs` 新增上报 `cards_played_this_turn` 并已通过 `./scripts/deploy_mod.sh` 编译部署（需重启游戏客户端生效）。**R26 合入门禁（`f69f3c3 → 41a906d`，`1,000` 局 A10 全 6 职业 `500 dev + 500` 盲测，`err=0`）**：`TOTAL_1000` **`21.114 → 21.309 (+0.195 ± 0.182, t=+1.07, 226W/192L, A1 459→454, A2 15=15)`**（`BLIND_500` **`21.076 → 21.654, +0.578 ± 0.253, t=+2.29, 125W/78L, A1 219→234, A2 9→10`**），已快进合入本地 `main`。**R27 合并池重训 `RG + CV`（`r13+r17+r20+r26` 去重零重复，`16,400` 局重编）**：基于修复后底座与 6 份新机制表产出 `29.68 MB` `.local/export/r27_bundle.tar.gz`（`RG` `23.5k–30.8k` 场/职业、`CV` 纯 A10 `84k–123k` 回合/职业，`bad_dropped=0`），单次 Colab T4 会话训练 **`215.8s`**（完成后即刻关停验证空会话）；离线 `RG` 6/6 Brier 下降、5/6 AUROC 上升（`FOOL AUROC 0.9318 → 0.9753`, `MAE 7.44 → 5.53`）。`DEV_500` 配对筛查中 **`R27_CV_ONLY` 持平微负（`-0.004 ± 0.137, A2 5→3`）**暂缓保留原权重，**`R27_RG_ONLY` 达 `+0.272 ± 0.224 (98W/78L, A1 +6, A2 +1)`**；继而在严格未触碰 `BLIND_500` 终验全 6 职业（`TOTAL_1000 21.309 → 21.418, +0.109 ± 0.167, A1 454→456, A2 15→19`）。仅 **`FOOL`（`DEV +0.293 / BLD +1.390 / TOT +0.841 ± 0.445, A1 56→64`）** 与 **`NECROBINDER`（`DEV +0.500 / BLD +0.463 / TOT +0.482 ± 0.266, A1 53→62, A2 0→1`）** 在双切分与离线指标均一致正向，故仅上线 `risk_gate_v0.115.0_fool.json` 与 `risk_gate_v0.115.0_necrobinder.json`（保留 `IC/SI/DE/RE` 原 `RG` 与全部 6 职业原 `CV`）；投影 **`TOTAL_1000` 达 `21.526`（`+0.217 ± 0.085, t=+2.54` vs `41a906d`；`+0.412 ± 0.187, t=+2.20` vs `f69f3c3`，`A1 459→471, A2 15→16`）**。**R28 干净 `7,199` 局 `Syn` 重训检验（`r26_pool 3,600 + cloud_runs 3,599`，`100% deck_is_pre_pick=True`，Colab T4 `764.6s` 后即停）**：`R28 Synergy R6`（`5,999` 局 / `62,088` 状态）`PairConc=0.5895` 未过 5 项离线门禁；`R28 syn6_v6/v6c_ew3_awr015`（`7,195` 局 / `70,212` 条 `pre_pick` 选牌，`r_all=+0.1475, r_exp=+0.1405`）在 `600` 局线上配对 A/B（`FO/DE/NE` 各 `200`，`err=0`）中整体 **`21.965 → 21.928 (-0.037 ± 0.075, t=-0.49, 19W/20L/561T)`**（`DE 25.590→25.640, A2 9→10`、`NE 19.115→19.125, 1W/0L`、`FO 21.190→21.020, 8W/10L`），按门禁保留既有 `R6 + R19 v6c` 默认权重（`R28` 产物存档 `.local/telemetry/r28_models/`）。
- **离线单元测试与合规门禁运行**：

```bash
python3 tests/sts1_compliance.py
python3 -m unittest discover -s tests
```

全套回归测试严格离线隔离（通过 `tempfile` 临时缓存，无真实 API 网络请求与阻塞 `sleep`），运行总耗时 `< 1s` 且不污染工作区文件。

---

## 5. 开源协议与致谢（License & Acknowledgements）

- **本项目协议**：本仓库原创代码（`autoplay.py`、`sts2_auto/`、`scripts/`、`tests/` 及相关文档）采用 [MIT License](./LICENSE) 开源。
- **第三方致谢**：[`mod/STS2_MCP/`](./mod/STS2_MCP/) 目录下的游戏模组基于 **Yikun Ji (Kunologist / kunology)** 开源的 [STS2MCP](https://github.com/Gennadiyev/STS2MCP) 二次修改与适配（包含商店/状态接口加固、macOS 路径支持等），保留并沿用其原始 [MIT License](./mod/STS2_MCP/LICENSE)（`Copyright 2026 Yikun Ji (Kunologist)`）。
- **免责声明**：本项目为社区爱好者与 AI 研究辅助工具，与《杀戮尖塔 2》（Slay the Spire 2）开发商 Mega Crit 无官方关联。

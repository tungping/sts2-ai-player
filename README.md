# Slay the Spire 2 AI Autoplayer (`sts2_auto` v2.7.0)

《杀戮尖塔 2》（Slay the Spire 2）“底层快速计算 + 外部 Agent 高阶决策”混合驱动自动化爬塔系统，支持 **进阶（Ascension）动态调节** 与全 6 角色（`IRONCLAD`、`SILENT`、`DEFECT`、`REGENT`、`NECROBINDER`、`FOOL`，按当前存档实时解锁状态过滤）。

- **本地执行引擎**：毫秒级原子词条剥离、实时抽/弃牌堆超几何过牌期望、能量/星能双约束束搜索（Beam Search）与背包斩杀求解、DAG 寻路、局外情报汇总与多步弹窗执行器；并内置零 RNG 透视的 STS2 原生怪物下回合意图分布（`next_turn_forecast`）与无放回抽袋分幕遭遇分布模型（`upcoming_pool_profile`）。
- **断点协程 CLI（Autopilot & Yield）**：确定性战斗与单行道本地极速推演，高维构筑/残余机制自动以纯 JSON 报文挂起，供外部 AI Agent 按 `.agents/skills/sts2-climb/SKILL.md` 注入标量与战略指令后无缝续跑。
- **零外部 LLM API 调用**：`sts2_auto` 与 `autoplay.py` 本体不发起任何外部大模型网络请求，仅在本地无第三方依赖运行。
- **默认开启与可选 ML 边界**：战斗成对重排器 **`crn_reranker`（R30 `r30_et_tau18`：R29 v4 四分量全房型排卡 `eb_only=False` + R30 v5 双模型 `EndTurn` 门控仅 `elite`/`boss` 介入 `end_turn_gate.eb_only=True`）默认开启**（设 `STS2_CRN_RERANKER_ENABLED=0` 可切回纯 Beam）。其余 6 个离线 ML 辅助头（`risk_gate` / `combat_value` / `synergy_head` / `advantage_head` / `draft_ranker` / `ancient_ranker`）在 Python 代码中默认 `False`（`strategy_params.json` 不含 ML 开关键）；当前仓库 `sts2_auto/data/` 仅保留 `crn_reranker` 与 `combat_value` 权重，其余 5 套非战斗 ML 权重已移出仓库并自动软降级。其中 `ancient_ranker` R16 存在拾取后 `gold`/`hp_pct` 特征泄漏、`R6` 商店删牌倾向误删 Power，默认严禁接入实机决策。

---

## 1. 环境依赖与前置条件

1. **Python 环境**：Python 3.9+（核心引擎仅使用标准库，零硬依赖）。可选安装 `numpy`（或在项目根目录创建带 `numpy` 的 `.venv`）可将全房型默认 R30 神经网络重排器提速约 `~10×`（`~1.3s → ~0.13s/步`，普通怪约 `~40ms/步`）；当当前 `python3` 缺少 `numpy` 且存在 `.venv` 时，`autoplay.py` 会在进入战斗 CLI 时自动切换至 `.venv` 运行（设 `STS2_NO_VENV_REEXEC=1` 可关闭）。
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

- `coach`（默认）：日常战斗标量与常规选牌直接推进；战后 `rewards` 界面按「**先遗物 → 再金币 → 有空位自动拾取药水**」顺序自动拾取（遇 `Sozu` 自动跳过；药水栏满位或持 `Belt Buckle` 且 0 药水时挂起 `potion_replacement` 交 Coach 决定替换/跳过）；遇到先古遗物、高自残/重塑牌库事件、`Tinker Time` 或预算 $\ge 200$ 金币的商店时，在报文 `escalation_hint.should_consider_asking_user` 标为 `true` 提示向玩家请示。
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
│   └── STS2_MCP/                            # C# 游戏模组源码（HTTP 服务器、状态构建含卡牌 `pool`/`is_colorless`/`stats`/`damage_by_target`/`props`、遗物 `used_up`、敌人 `index`/`is_minion`、只读怪物意图/遭遇池暴露与动作执行；含 `McpMod.MonsterModel.cs`；回退版本 `v0.115.0`）
├── sts2_auto/                               # 模块化核心引擎包 (v2.7.0, 对齐游戏 v0.115.0)
│   ├── __init__.py
│   ├── config.py                            # 全局路径配置与 STS2 基础常量
│   ├── state.py                             # API/Wiki 通信、run_history 状态追踪、日志与战报输出
│   ├── adaptive.py                          # 宏观风控基线、批次级自校准与精算提示（零微观偏置表）
│   ├── cards.py / combat.py / navigation.py / events.py  # 核心门面导出
│   ├── profiles/                            # 6 角色静态与机制档案（Ironclad/Silent/Defect/Regent/Necrobinder/Fool）
│   ├── params/                              # 分职业宏观参数与共享经验基线
│   ├── data/                                # STS2 原生闭合机制因果 Schema、全 6 职业机制表（含 144+ 遗物与 `FOOL`）、遭遇池及 6 职业 67 维战斗价值权重包（v0.115.0；非战斗 ML 权重已移至废纸篓）
│   └── core/
│       ├── semantic_sieve.py                # 原子正则 Span 剥离器与 Wiki 升级骨架差分
│       ├── session_cache.py                 # .session_cache.json（Seed 绑定双轨标量、瞬时决策与 run_state）
│       ├── context_compiler.py              # 局外情报汇总（卡组画像、升级对比、DAG 路线、商店清单）
│       ├── combat_engine.py                 # 实时牌堆超几何期望、JIT 序列钩子、Beam Search 与 5 大战术
│       ├── potion_engine.py                 # STS2 v0.115.0 ΔBeam 战斗药水引擎、统一跨层保留价与药水-遗物联动（STS2_POTION_DBEAM_V1=1）
│       ├── combat_value.py                  # 纯标准库 67 维通用战斗叶节点价值模型 V_theta(s)（默认关闭）
│       ├── crn_reranker.py                  # 成对 CRN 重排器加载与推理（ridge_v1/gbdt_v1/twohead_gbdt_v1/set_attn_v1..v5/blend_v1；支持 `end_turn_gate`；R30 v5 默认开启）
│       ├── crn_set_attn.py                  # Set-Attention 成对两头重排器（v1..v5 特征编码，v5 原生支持 `EndTurn`、可选 numpy BLAS 加速）
│       ├── turn_planner.py                  # smart 门控、COMBAT_TURN_PLAN 报文与安全步进执行器
│       ├── draft_engine.py                  # 卡牌/附魔/药水基础估值与流派画像辅助
│       ├── event_engine.py                  # 奖励/选牌/多选早停/先古与事件执行器
│       ├── route_shop_engine.py             # 地图单行快进/分叉挂起、营火与 shop_plan 队列执行器
│       ├── monster_engine.py                # 怪物下回合意图预测、无放回抽袋遭遇分布、12 精英/12 Boss 画像与版本漂移告警
│       ├── feature_encoder.py               # 线上/线下统一 89 维确定性特征编码器（CardBase ⊕ Enchantment 与遭遇画像）
│       ├── risk_gate.py                     # 可选 P50/P90 风险闸门推理器（权重已移出仓库，缺权重自动软降级）
│       ├── synergy_head.py                  # 可选 59 维实体 Token Set-Attention 上尾潜力头（权重已移出仓库）
│       ├── advantage_head.py                # 可选上下文动作优势头推理器（权重已移出仓库）
│       ├── draft_ranker.py                  # 可选人类先验 Listwise 选牌排序器（权重已移出仓库）
│       ├── ancient_ranker.py                # 可选先古遗物排序器（权重已移出仓库，默认禁用）
│       └── telemetry_logger.py              # 结构化 JSONL 战斗、逐回合快照与局外决策遥测采集器（单测严格隔离）
├── scripts/
│   ├── combat_bench.py                      # Act 1–3 均衡纯战斗空降基准构建与评测器（复用 Spire Codex 逐层重构与 Sts2Headless `set_player` + `enter_room`，支持 `--exclude-bench` 按 `run_hash`/`scenario_id` 严格去重叠、保留/校验 `MAD_SCIENCE` `props` 及纯 Elite+Boss 建池，零触碰局外 ML）
│   ├── fork_rollout.py                      # Sts2Headless Linux `fork(2)` + 公平重洗牌 `CombatResampler` 客户端与自检器（AF_UNIX 多子进程并发 CRN rollout，复用 `SpireHost.Search` 方案，默认设 `DOTNET_gcConcurrent=0`/`DOTNET_gcServer=0` 规避后台 GC `fork` 死锁，并透传 Harmony/CoreCLR 补丁失败告警）
│   ├── fork_exit.py                         # 基于 `fork_serve` 的 ExIt Top-K Beam 前瞻求解器（`eval`）与去删失 CRN 战斗标签采集器（`labels`；导出完整顺序无关 `obs_state` 与 `A4` 回合起点 `*.turn_starts.jsonl` sidecar，支持 `--max-forks-per-round`、`--a4-value`/`--a4-max-rounds`、`--halving-keep`、`--parent-crn-path`（保持候选锚定 Beam #0），仅在 CLI `main()` 设置纯启发式 env 防导入泄漏，支持 `--workers` 多进程按 `(character, room_type)` 交错去混叠分片、每职业一次 JIT 预热去重、`slim_state` 描述去重、`--fast-greedy` C# 进程内快速子 rollout（`w=3 b=4` 实测 `15.6 ms/fi` 提速 `1.53×`）、`--warmup-jit`（`--fast-greedy` 下默认开启）、超时 `/proc/<pid>/wchan` 诊断及 `.done` 断点续跑；`exec_batch` 默认关闭仅 `--enable-batch` 可选开启）
│   ├── train_crn_reranker.py                # 纯标准库轻量线性成对 CRN 重排器训练与 5 折 GroupKFold 验证器（R17 基线；自动剔除 `truncated/error/aborted`）
│   ├── train_crn_gbdt.py                    # R18 纯 JSON 成对 GBDT CRN 重排器训练器（`crn_pairwise_gbdt_v1`；复用 `crn_reranker.py` 共享特征与折内平滑 `card_id` 目标编码，运行时零第三方依赖）
│   ├── train_crn_twohead.py                 # 成对双头 GBDT CRN 重排器训练器（`crn_pairwise_twohead_gbdt_v1`，支持 `obs_v3`、Huber/L2 目标、`--label-weights`/`--eval-label-idx` 多源加权联训及 `.gz` 标签流直读）
│   ├── train_crn_set_attn.py                # 轻量 Set-Attention 成对重排器 PyTorch GPU 训练与导出脚本（支持 `--schema-ver {1,2,3,4,5}`、`--boss-weight`、缓存签名校验及 PyTorch↔stdlib 数值对齐）
│   ├── colab_train_crn_set_attn.ipynb       # Colab GPU 消融/训练 Notebook（已对齐 `--schema-ver 4 --top-k 10 --tau 0.05`）
│   ├── train_a4_trunc_value.py              # 可选 A4 截断值函数训练器
│   ├── headless_auditor.py                  # 无头战斗/药水/弃牌异常自动巡检器（`CombatAuditTracker`）
│   ├── deploy_mod.sh                        # STS2_MCP C# 模组编译与原子部署脚本
│   ├── export_catalog.py                    # 从 /api/v1/catalog 导出当前版本全量 ModelDb 静态真值
│   ├── compile_mechanisms.py                # STS2 离线词条因果 JSON 编译器（支持残余批次导出与精编合并）
│   ├── build_silent_curated_patch.py        # Silent v0.115.0 非原子卡牌机制精编补丁生成器
│   ├── validate_mechanisms.py               # 机制表确定性防幻觉校验器（Schema/元数据/sieve/STS1 合规）
│   ├── headless_sampler.py                  # 本地/云端无头自博弈多进程采样器（支持 .NET 9/10 仅 Runtime 宿主、常驻 worker 进程复用 --recycle-every 与 --combat-value / --record-turns）
│   ├── convert_spire_codex.py               # Spire Codex v0.115.0 公开单人导出流清洗转换器（被 `combat_bench.py` 复用）
│   ├── pack_cloud_runtime.py                # 最小私有云端运行时打包/校验器（产出 ~5 MB .local/export/sts2_cloud_runtime_*.tar.gz，含纯 IL PE 架构自动对齐与 .NET 10 Harmony 适配，绝不进 Git）
│   ├── cloud_sample.sh                      # 通用 Linux 云端一键采样入口（6 职业含 Fool、解包私有运行时、自动对齐 x64/ARM64 纯 IL 头、无 sudo 安装 .NET 10 Runtime + Harmony 2.4.3）
│   ├── build_combat_value_dataset.py        # 按种子分组 80/10/10 逐回合战斗价值数据集构建与打包器
│   └── colab_train_combat_value.py          # LightGBM 剩余战损/致死率 V_theta(s) 训练与扁平 JSON 树导出器
├── docs/
│   └── experiments.md                       # 历史实验与消融归档日志（自 README 拆出，原文保留）
├── tests/                                   # 离线全链路回归测试套件（813 项；5 项因归档非战斗 ML 权重跳过，严格隔离）
│   ├── sts1_compliance.py                   # STS1 词条静态合规扫描器（扫描 autoplay.py/README.md/sts2_auto/scripts/tests/mod/.agents/skills 的 .py/.cs/.md/.json/.sh/.ipynb）
│   ├── test_fix15_blind_spots.py            # FIX-15：核心盲区覆盖（契约/漂移/损坏缓存/守护容错）
│   ├── test_audit_fixes.py / test_audit_step3.py / test_audit_step4.py / test_audit_recent_fixes.py # 核心审查回归套件
│   ├── test_m1_sieve_and_macro.py ~ test_m10_ooc_only_and_setup.py     # 里程碑 M1~M10 回归套件
│   ├── test_monster_intent_and_pool_model.py # 怪物意图状态机与分幕遭遇抽袋后验分布回归套件
│   ├── test_act2_act3_live_bugfixes.py      # Act 2-3 v0.115.0 实机 10 项 Bug 回归（Intangible/Tainted/Afterimage/Sly/Hex/Sandpit/ID）
│   ├── test_ironclad_live_bugfixes.py       # Ironclad v0.115.0 实机 Bug 回归（Fight Me!/Evil Eye/Dominate/Tender/Thrash/Expect a Fight+/Bloodletting+/Armaments+/Burning Pact+）
│   ├── test_handover_regent_fixes.py        # Regent v0.115.0 实机 7 项 Bug 回归（Ravenous/Crash Landing Debris & Forge/Shriek+Kusarigama/The Gambit/Parry+Sovereign Blade/Bombardment & Beat Down & Pyramid/Heirloom Hammer+is_colorless）
│   ├── test_handover_silent_fixes.py        # Silent A10 v0.115.0 实机 17 项 Bug 回归（The Hunt Harvest/Swift Power/Constrict EOT/Abundance+/Dex+Toric Toughness/Minion & Illusion & Weak/Fan of Knives+/0E re-yield/Burst+/Backflip/Sandpit/Wish/Ice Cream/Survivor/Nightmare/Wither draw risk）
│   ├── test_v0114_and_potion_fixes.py       # v0.114.0/v0.115.0 战斗算牌、毒杀防溢出、遗物/事件与药水门禁回归
│   ├── test_relic_hooks_v1.py / test_potion_dbeam_v1.py / test_p0_mechanics_v1.py / test_live_bugfixes_and_phase3.py # Phase 1a–1c、实机 Bug 修复、Coach 奖励拾取与 Phase 3a/3b 回归
│   └── test_v28_bugfixes.py / test_v29_bugfixes.py / test_v210_bugfixes.py
├── handover.md                              # 本地现场定位与 Bug 交接记录（.gitignore 忽略）
├── strategy_params.json                     # 运行时宏观参数（.gitignore 忽略）
├── .session_cache.json                      # 运行时断点缓存（.gitignore 忽略）
├── logs/                                    # 运行日志目录（.gitignore 忽略）
└── STS2 Recap/                              # 对局复盘目录（.gitignore 忽略）
```

---

## 4. 核心机制与单测门禁

- **原子词条消去 + JIT 残余定量**：`semantic_sieve` 精确剥离原子伤害/格挡/多图标能量与星能/`Channel N`/`X times`/`Replay K` 并拆分 `"this turn"` 临时增益（`temp_strength`/`temp_dexterity`/`temp_focus`，其中 `temp_strength` 权重 `4.5`）且在局外同步提取 `turn_cost_delta`（供 `draft_engine` 动态折算 `Borrowed Time` 等增费卡并阻断缺能加分双计）；`draft_engine` 协同集合采用精确卡牌 ID（杜绝 `COLD_SNAP`/`PAGESTORM`/`THUNDERCLAP` 等子串跨职业误匹配），且 `Ironclad`/`Defect` 残差与协同门控排除 `"this turn"` 与 `"lose ... focus"`；未知残余效果按需挂起交由 Agent 按 `.agents/skills/sts2-climb/SKILL.md` 标量锚点定量后写入 `SessionCache`。
- **战斗药水（ΔBeam + 统一跨层保留价）与单卡斩杀守卫**：`sts2_auto/core/potion_engine.py`（`STS2_POTION_DBEAM_V1=1` 默认开启；设 `0` 可回退旧启发式）将回合级克隆态 `ΔBeam`（注入 Turn-0 `_sim_str_delta`/`_sim_dex_delta`/`_sim_focus_delta`/`_sim_aim_delta` 并在 `combat_engine.py` 补齐 `DUPLICATION`/`GIGANTIFICATION` 束搜索钩子）、多回合缩放与统一 HP 等价跨层保留价合一，原生建模二代药水-遗物联动（`REPTILE_TRINKET` / `BELT_BUCKLE` / `DELICATE_FROND` / `WHITE_BEAST_STATUE` / `PETRIFIED_TOAD` / `SOZU`）、多目标精准优选、`Fortifier` 先叠甲等待护栏及 `SLIPPERY` 截断；`_decide_combat_potions` 仍保留非致死单回合最多 1 瓶、S 级锁与 `_max_playable_hand_block` 3D DP 限牌守卫。经 GCP `648` 场真实药水快照（`324 dev + 324` 盲测，R30，`errors=0`）验证达 **`548/648 (84.57%, 20.99 HP)`**（较旧启发式 `542/648` **`+6w [13W/7L], ΔHP=-0.835, t=-2.39, Δpot=-0.028`** 严格帕累托支配，盲测 `+3w, -1.296 HP, t=-2.56`），并在 **`1,200` 局 A10 全程爬塔（`600 dev + 600` 未触碰盲测，`n=1,192` 配对）** 取得 **`20.674 → 21.289 (+0.616 ± 0.162, t=+3.80, 287W/218L)`**、Act 1 通关 **`510 → 570 (+60)`**、全 6 职业齐涨且 `POTION_RED_LINE` 异常由 `11 → 2 (-81.8%)`（盲测归 `0`）。`solve_lethal_knapsack` 单卡斩杀在尚有其他活敌时优先省下星耗与 Vulnerable/Weak 牌。
- **完整二代原生战斗与构筑支持**：区分 `Poison`（敌回合初）与 `Doom`（敌回合末与阈值处决），精准建模 `Vantom`/`Inklets` 的 `SLIPPERY`（先扣格挡再限伤 1 点/层，且覆盖 Orb/Poison/EOT 防误判斩杀）、`Bygone Effigy` 的 `SLOW`（每牌 +10% 攻伤与出牌排序/0 费技能斩杀）、延迟/反伤技能牌（`The Bomb`/`God Byrd`/`Flame Barrier` 区分 0 即时伤害与束搜索延迟/反伤效用），支持 Regent `Stars` 跨回合蓄力、Necrobinder `Osty` 护盾承伤与资产保留、`Sly` 弃牌免费触发、`Glass`/`Dark` 充能球、多包卡选、`Driftwood` 重随、`Pael's Wing` 献祭、`Tinker Time` 自定义 `Mad Science` 及各类附魔交互。
- **只读零透视怪物意图与遭遇分布建模**：`McpMod.MonsterModel.cs` 基于 `MoveStateMachine`、`StateLog`、各幕公开遭遇池与 `MapPointHistory` 已访问历史暴露下回合招式概率分布与剩余遭遇先验，严禁偷看未揭晓房间队列；Python 侧据此提供战中跨回合击杀/防守修正与道中弱/强池及剩余精英后验画像，并在 `build_id` 变更时自动告警。
- **离线分位数风险闸门（5 职业双轨接入，含商店全场景反事实）**：`risk_gate.py` 以纯 Python 标准库加载 Colab 离线训练的 LightGBM 扁平 JSON 树（现已覆盖 `IRONCLAD`、`SILENT`、`DEFECT`、`REGENT`、`NECROBINDER` 全部 5 职业 `v0.115.0`，单次推理 `0.18~0.22 ms`，A10 测试集致死 AUROC `0.947~0.980`、Conformal P90 违约率 `5.6%~11.9%`），并在版本、特征 Schema 漂移或未建档职业（`FOOL`）时自动软降级。主轨经 `context_compiler.safe_advisory` 向外部 Coach / `ooc_only` Agent 暴露分房型 P50/P90 战损与卡选/营火/商店买牌·买遗物·删牌反事实风险；副轨经 `STS2_RISK_GATE_ENABLED=1` 或 `risk_gate_enabled` 为本地巡航提供精英一票否决、营火反事实 Rest/Smith 门控、选牌与商店（买牌/遗物因果环匹配/提前删打击）风险修正。
- **离线 Set-Attention 联动与上尾潜力模型（三层解耦「战未来」层）**：`synergy_head.py` 以纯 Python 标准库（结合 `math.sumprod` C 加速）加载在 Colab GPU 上基于 5 职业 4,500 局（42,016 轨迹）两阶段去混淆训练的 `32.8k` 参数 **Decomposed Set-Attention + PMA** 权重（`synergy_head_v0.115.0.json`，`303 KB`，PyTorch 数值误差 `< 3e-5`，单态推理 `~2.7 ms`）。输入完全采用 59 维纯属性机制多重集 Token（含副本计数与卡组稀释度，零离散 ID 死记），且 ContextBaseline 与卡组/遗物分支严格正交冻结，输出纯构筑上尾增量 `delta_upside_p80` / `delta_next_act_prob` / `delta_upside_score`（测试集 `79,266` 组同幕同层对配对一致率 `0.5961`，跨幕突破 AUROC `0.7997 -> 0.8098`）。仅在 Layer-1 风险闸门放行安全池内介入（绝不为超红线贪牌加分），且在 `event_engine.py` 为薄牌库（`<= 16` 张）保留牌间排序同时防止 Layer-3 单方面将 Layer-1 相对风险未恶化（`delta_p90_loss <= 1.2` 且 `delta_lethal_prob <= 0.02`）的达标卡压入 `SKIP`。结合 `SLIPPERY`/`SLOW`/延迟技能修复后，在 5 职业共 295 组未见 A10 同种子配对盲测中，总均层由 `RG+CV 19.06`（A1 通关 `103`）-> 初始 `OldSyn 19.19`（`105`）-> **`19.48`（`+0.42` vs `RG+CV` `37W/16L`、`+0.29` vs `OldSyn` `24W/10L`，A1 通关 `108`，P80 `24 -> 26`）**，其中 Defect 均层 `23.69`（`+1.12`、`11W/2L`）、Regent `18.59`（`+0.71`、P80 `20 -> 22`）、Necrobinder `17.42`（`+0.30`）、Ironclad 较旧版 `+0.47`（`9W/2L`）。
- **离线战斗叶节点价值模型 $V_\theta(s)$（6 职业 67 维通用架构，含 `FOOL`）**：`combat_value.py` 以纯 Python 标准库加载 67 维零泄漏回合起点特征（含 `Stars`、`Orbs/Frost/Dark`、`Osty HP`、`Doom` 与各职业持久化能力；R26 已修正 `_DEBUFF_POWER_IDS` 移出误计正 buff 的 `RINGING`/`NO_BLOCK`/`TANGLED`/`SURROUNDED`/`SHRINK`/`DOOM` 等并对齐 `BLOCK_NEXT_TURN`/`ENERGY_NEXT_TURN`/`CLARITY` 及 post-hit `Blur`/`Osty` 投影）训练的 LightGBM 扁平 JSON 树（默认权重仍为 R17/R20 `v0.115.0` 纯 A10，单次推理 `< 0.15 ms`；5 经典职业训练行扩增至 `37.5k–48.5k` 行 / `1,200` A10 种子，新增 `FOOL` `23,166` 行 / `800` A10 种子、all MAE `4.331` / Boss MAE `4.447` / 致死 AUROC `0.9762`；须待扩充后的大样本数据重训并过门禁后再替换）。经 `STS2_COMBAT_VALUE_ENABLED=1` 或 `combat_value_enabled` 在 `beam_search_best_turn_action` 末层执行 Bellman 重排（1 回合必斩硬护栏永不跳过、目标分配等价类去重防 `max_enemy_hp` 混淆、长线战局门控 `horizon_min_hp=90`）。未见 A10 配对验收全 5 经典职业早期即单调正向；R17 `CV v2`（叠加 Stage 1 Act 2+ 重复牌动态惩罚）进一步刷新 **`eval_r11_blind` 盲测（`20.635 → 20.889`）、`2,000` 局 A10（`20.839 → 20.909`）、`A0`（`30.880 → 31.052`）及 `FOOL` 400 局 A10（`19.282 → 19.495`）** 新高。
- **云端无头采样 + 本地评估微调 + Colab 训练三段式闭环（已实测 Linux x64 100% 一致）**：
  - 本地打包最小私有运行时（仅含 `sts2.dll` 等必要托管 DLL、本地化文本与 `catalog`，绝不进 Git）：`python3 scripts/pack_cloud_runtime.py`（产出 ~5.05 MB `.local/export/sts2_cloud_runtime_v0.115.0.tar.gz`）；
  - 在任意 Linux x64 云端环境（如 Gemini 云端或 Colab CPU）拉取仓库并上传该私有包后一键采样或跑配对 A/B：`./scripts/cloud_sample.sh --bundle /path/to/sts2_cloud_runtime_v0.115.0.tar.gz --characters ALL --runs 100 --ascension 10 --risk-gate --combat-value --synergy-head`（加 `--explore-rate 0.0 --no-telemetry --no-macro` 即为轻量云端 A/B 评估模式；多职业/多套件本机批跑亦支持 `scripts/headless_sampler.py --batch-json <tasks.json> --workers 7`，在单一持久 worker 池内跨职业轮询调度避免重复冷启动；自动将 Apple Silicon 纯 IL `sts2.dll` 的 PE 架构头对齐至宿主 `x64`、无 `sudo` 安装 `.NET 10 Runtime` + `Lib.Harmony 2.4.3` 规避容器 cgroup v2 段错误，并输出仅含 `.jsonl` 与汇总的纯遥测 `.tar.gz`）。已在 Colab `Linux x86_64`（2 vCPU）完成 5 职业 10 局同种子验收：**`10/10` 完成、全部 `84/84` 场 `combat_outcome` 与本机 macOS 逐场 `0` 偏差（93.0s）**。
- **现役权重与实验归档（`sts2_auto/data/` 实际盘点）**：

| 模块 | 默认状态 | 权重文件状态 | 备注 |
| --- | :---: | :---: | --- |
| `crn_reranker`（R30 `r30_et_tau18`：全房型排卡 + E/B `EndTurn` 门控） | **开启** | 在库（`crn_reranker_v0.115.0.json.gz`，`29.20 MB` / `27.84 MiB`，无损解压 `80.12 MB`） | 排卡复用 `R29 v4` 四分量（`eb_only=False` 全房型启用）；门控叠加 `v5 d96_L4 (0.4) + v5 d128_L4 (0.6)`（`zero_beam=True, mode="score", tau=1.8, end_turn_gate.eb_only=True, top_k=10`）；配手术式多怪 Knapsack 延后（`STS2_DEFER_PARTIAL_KNAPSACK=1`）、多阶段复活护栏（`STS2_PREEMPT_RESPAWN_GUARD=1`）、STS2 `v0.115.0` 全量选牌对齐（`STS2_CARD_SELECT_V2=1`）、精筛 13 枚确定性遗物联动钩子（`STS2_RELIC_HOOKS_V1=1`）、Phase 1c P0 机制与 Phase 3a/3b 附魔/局外遗物（`STS2_PHASE3_MECH_V1=1`），冻结 `1,080` OOS **`797/1,080 (73.80%, 27.66)`** / `379` 盲测 **`311/379 (82.06%, 22.87)`** / `1,459` 唯一 **`1,108/1,459 (75.94%, 26.42)`**（普通怪 **`524/524 = 100.0%`**，纯净 `n=1,052` 对 `SpireNet v2.2` 收窄至 **`-14w [-1.33 pp]`**），`648` 真实药水快照 **`550/648 (84.88%, 20.93)`**；gz SHA-256 `bd6b5c13...f1c1` / JSON SHA-256 `f237b92e...e2ae` |
| `combat_value`（6 职业 67 维） | 关闭 | 在库（`combat_value_v0.115.0_*.json`） | 仅 `STS2_COMBAT_VALUE_ENABLED=1` 启用 |
| `risk_gate` / `synergy_head` / `advantage_head` / `draft_ranker` / `ancient_ranker` | 关闭 | 已移出仓库 | 缺失时自动软降级省略对应字段 |

  - **`schema v4`（`crn_pairwise_set_attn_v4`）状态**：已作为排卡主干保留（`CTX=98, HAND=92, PILE=77, ENEMY=47, ACT=42`）。
  - **`schema v5`（`crn_pairwise_set_attn_v5` + `end_turn_gate`）状态**：已完成 Colab `L4` 全 `25` 分片 `3` 种子训练（`371,475` `S1+ET` 行、`18,008` `EndTurn` top-1 行）与冻结 `1,459` 仲裁并晋升为默认；随后开启全房型排卡（`eb_only=False` + `end_turn_gate.eb_only=True`），叠加手术式多怪 Knapsack 延后（`STS2_DEFER_PARTIAL_KNAPSACK=1`）、多阶段复活/分裂防伪斩杀护栏与 STS2 `v0.115.0` 全量选牌对齐，使 `1,459` 场战绩由 `1,079 (73.95%, 28.07)` 跃升至 **`1,105 (75.74%, 26.71)`（`+26w, t=-5.46`）**，全 `524` 场普通怪达成 **`100.0%` 零败绩**，与 `SpireNet v2.2` 纯净差距收窄至 **`-16w (-1.52 pp)`**。
  - **实机对齐与安全护栏（`b202fd2` / `4225720` 及审计修复）**：`combat_engine.py` 透传 `is_upgraded` 至 CRN 候选、常驻 `SLOW`/`HARVEST`/`ARTIFACT`/`CONQUEROR → SOVEREIGN_BLADE`（全 `plan_steps` 检查）护栏、补齐 `Luminesce` 净正回能/造牌入手/目标状态/`Thorns`/AoE 等待、修复 `SlowPower` `DisplayAmount=0` 与收紧普通战 `Snecko Oil`/`Stable Serum` 门控；`crn_set_attn.py` 对 `v2`–`v4` 启用 `[-50, 50]` 防爆限幅、`SLOW` 存在性判定与 `calculateddamage`/`calculatedblock == 0` 显式判空。
  - **常用环境变量参考**：

| 分类 | 变量 | 默认 | 说明 |
| --- | --- | :---: | --- |
| CRN 重排 | `STS2_CRN_RERANKER_ENABLED` / `STS2_CRN_RERANKER_PATH` / `STS2_CRN_RERANKER_ELITE_BOSS_ONLY` / `STS2_CRN_FA_ROLLOUT` | `1` / 默认 `.json.gz` / `0` / `0` | 开关默认 R30 v5、指定权重、强制仅限 E/B、可选 rollout |
| 战斗护栏与选牌 | `STS2_DEFER_PARTIAL_KNAPSACK` / `STS2_PREEMPT_RESPAWN_GUARD` / `STS2_CARD_SELECT_V2` / `STS2_RELIC_HOOKS_V1` / `STS2_POTION_DBEAM_V1` / `STS2_P0_MECHANICS_V1` / `STS2_PHASE3_MECH_V1` | `1` / `1` / `1` / `1` / `1` / `1` / `1` | 手术式多怪 Knapsack 延后（`0`/`1`/`2`）、复活/分裂防伪终结抢占、STS2 `v0.115.0` 全量上下文选牌、13 枚确定性遗物-卡牌联动钩子、ΔBeam 战斗药水与跨层保留价引擎、Phase 1c P0 机制/永久成长、Phase 3a/3b 附魔（`Adroit`/`Sown`/`Momentum`/`Swift`）与局外遗物建模 |
| Beam 实验开关 | `STS2_BEAM_ENRAGE_SCALING` / `STS2_BEAM_WITHERING_PRESENCE` / `STS2_BEAM_VITAL_SPARK_PENALTY` / `STS2_R30_SAFETY_GUARD_V1` | `0` / `0` / `0` / `0` | 默认关闭；用于 A/B 验证 Boss/精英反过牌惩罚及可选 R30 护栏（`STS2_R30_SAFETY_GUARD_V1` 在 `1,459` 战回退 `-3w`，已按门禁关闭） |
| 可选 ML 头 | `STS2_COMBAT_VALUE_ENABLED`（及 `BLEND_WEIGHT`/`DEATH_WEIGHT`/`UNBLK_WEIGHT`/`HORIZON_MIN_HP`/`ROOM_SCOPE`）、`STS2_RISK_GATE_ENABLED`、`STS2_SYNERGY_HEAD_ENABLED`/`STS2_SYNERGY_SCALE`、`STS2_ADV_HEAD_ENABLED`/`STS2_ADV_CHARS`/`STS2_ADV_MIN_FLOOR`/`STS2_ADV_MODEL_PATH`/`STS2_ADV_SCALE`、`STS2_DRAFT_RANKER_ENABLED`/`STS2_DRAFT_RANKER_SCHEDULE`/`STS2_DRAFT_RANKER_ALPHA`、`STS2_ANCIENT_RANKER_ENABLED`/`STS2_ANCIENT_RANKER_ALPHA` | 均关闭 | 仅外部挂载对应权重时生效 |
| 运行与测试 | `STS2_AI_MODEL`、`STS2_GAME_VERSION`、`STS2_STEAM_PATH`、`STS2_SESSION_CACHE_PATH`、`STS2_TELEMETRY_ENABLED`/`DIR`、`STS2_LOG_WRITE_FILES`、`STS2_DOTNET_BIN`、`STS2_STRATEGY_PARAMS_PATH`/`STS2_PARAMS_DIR`/`STS2_SHARED_KNOWLEDGE_PATH`/`STS2_TEST_ISOLATION` | 自动探测 | 模型/版本覆盖与测试路径隔离 |

  - 完整历史实验记录（`R13`–`R30` 消融与基准数据）已归档至 [`docs/experiments.md`](./docs/experiments.md)。
- **离线单元测试与合规门禁运行**：

```bash
python3 tests/sts1_compliance.py
python3 -m unittest discover -s tests
```

全套回归测试严格离线隔离（通过 `tempfile` 临时缓存，无真实 API 网络请求与阻塞 `sleep`），运行总耗时约 `~13s`（813 项）且不污染工作区文件。

---

## 5. 开源协议与致谢（License & Acknowledgements）

- **本项目协议**：本仓库原创代码（`autoplay.py`、`sts2_auto/`、`scripts/`、`tests/` 及相关文档）采用 [MIT License](./LICENSE) 开源。
- **第三方致谢**：[`mod/STS2_MCP/`](./mod/STS2_MCP/) 目录下的游戏模组基于 **Yikun Ji (Kunologist / kunology)** 开源的 [STS2MCP](https://github.com/Gennadiyev/STS2MCP) 二次修改与适配（包含商店/状态接口加固、macOS 路径支持等），保留并沿用其原始 [MIT License](./mod/STS2_MCP/LICENSE)（`Copyright 2026 Yikun Ji (Kunologist)`）。
- **免责声明**：本项目为社区爱好者与 AI 研究辅助工具，与《杀戮尖塔 2》（Slay the Spire 2）开发商 Mega Crit 无官方关联。

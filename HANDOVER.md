# Slay the Spire 2 AI 自动化策略复盘与交接分析报告

> **文档性质**：项目核心技术交接文档（基于第 1\~5 批次实战遥测、参数自适应演化轨迹、全量运行日志与源码交叉核验，涵盖打牌/拿牌/升级/商店/事件与附魔两阶段前瞻建模/手牌净化/多段与X费/吃升级卡/子句原语条件解析/沙盒试打选牌/实机状态差分自学习/五大进阶方向及**按职业拆分脚本与独立参数池架构**全维度诊断与代码级重构方案）。
>
> **范围合规声明**：本文档严格遵循 `.agents/AGENTS.md` 规范，所有卡牌、遗物、事件、附魔、敌人意图与机制推导均严格对照《杀戮尖塔 2》（Slay the Spire 2，[slaythespire2.net](https://slaythespire2.net/)、[spire-codex.com](https://spire-codex.com/)）原生词条及本地模组百科接口（`http://127.0.0.1:15526/api/v1/wiki`），已彻底肃清一切一代独有词条。
>
> **核心结论**：通过多批次迭代，AI 平均推进层数已从第 1 批次的 9.2 层提升至第 4 批次的 **18.1 层**（第 1 幕 Boss 抵达率达 **80%**），但集中暴露出 **`Beckon` 等自残状态牌强行置顶耗费自杀且忽略弃牌/消耗净化联动**、**五职业共用同一套参数与绝对血量阈值导致死灵术士（初始仅 66 最大生命，进阶 10 开局 52/66 HP；经扣上限事件跌破 50 Max HP 后更甚）在 `navigation.py:292-298` 因硬编码 `hp <= 30` / `hp < 50` / `hp <= 48` 且缺失满血校验导致高血比甚至满血进营火被迫睡觉无法锻造**、**`Borrowed Time` 漏算“本回合卡牌费用 +1”导致开局乱打把 0 费/1 费牌全部卡死**、**`Bone Shards` 未模拟杀死奥斯蒂（`Osty dies`）导致先打献祭牌再空打奥斯蒂攻击牌的序列崩坏**、**`Radiate` 等条件生效卡因静态跳过 `(Hits 0 times)` 而无法识别同回合先产星再爆发的连招**、**Knapsack 斩杀求解器充能球队列未动态推进导致“伪斩杀”**、**事件技能卡 `Entrench` 翻倍甲被兜底逻辑误算为固定 +5/+8 格挡**、**升级评估将单卡裸抓分与边际升级收益混为一谈（如《武装 Armaments》仅算 30.25 分）**、**事件与附魔两阶段脱节（如《木雕 Wood Carvings》永远不选 `Slither` 且附魔选卡不看附魔类型）** 以及 **商店比价死锁与进店连买撑爆牌库**。

## 1. 批次训练演进与参数自更新轨迹概览

系统连续运行了 **Batch 1 \~ Batch 4 共 40 局**（及 Batch 5 补充验证局）无人值守进阶 10（Ascension 10）全随机职业实操攻略，并在每批次（10 局）完成时触发 `sts2_auto/adaptive.py` 的宏观参数自动演进。

### 1.1 四批次对局宏观数据与选卡/商店行为统计

| 批次编号 | 总局数 | 平均推进层数 | 第 1 幕 Boss 达成率 | 进入第 2 幕局数 | 战后选卡 / 跳卡次数 (跳卡率) | 场均重大战损 | 综合适应度 (Fitness) | 主导死因分布 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Batch 1** | 10 | 9.2 层 | 0.0% (0/10) | 0 局 | 69 选 / 7 跳 (9.2%) | 36.1 点 | **4.87** | 道中普通怪磨损 (9/10)、事件自残 (1/10) |
| **Batch 2** | 10 | 13.1 层 | 30.0% (3/10) | 1 局 (止步 F23) | 56 选 / 8 跳 (12.5%) | 35.4 点 | **11.25** | 道中强敌猝死 (7/10)、第 1 幕 Boss 战败 (2/10) |
| **Batch 3** | 10 | 12.6 层 | 40.0% (4/10) | 3 局 (2 局至 F33 Boss) | 72 选 / 7 跳 (8.9%) | 45.5 点 | **10.34** | 第 1 幕 Boss 战败 (4/10)、道中大战损磨损 (3/10) |
| **Batch 4** | 10 | **18.1 层** | **80.0% (8/10)** | 2 局 (1 局至 F33 Boss) | 73 选 / 6 跳 (7.6%) | 72.3 点 | **15.82** (新高) | **第 1 幕 Boss 阵亡 (6/10)**、第 2 幕强敌/Boss (2/10) |

### 1.2 参数自更新轨迹与实际成效评估

系统依据单局 `.run` 遥测计算批次综合适应度 $\text{Fitness} = \text{Floor}_{\text{avg}} + 8.0 \times \text{Rate}_{\text{Boss}} - 0.12 \times \text{Dmg}_{\text{major}}$，完成了 3 轮宏观参数演进：

1. **Batch 2 结算**：适应度由 4.87 跃升至 11.25，确立历史最优快照（`best_batch_snapshot`），保持基础休养血线 `rest_hp_threshold = 0.51`，跳卡门槛基线 `[54, 62, 70, 76]`。
2. **Batch 3 结算**：适应度微调至 10.34（道中战损升至 45.5 点，未触发 2.2 分退步回滚线），自动将第 1 幕营火休养血线 `rest_hp_threshold` 上调至 `0.54`，第 2 幕休养血线 `act2_rest_hp_threshold` 上调至 `0.64`。
3. **Batch 4 结算**：平均层数升至 18.1 层，8/10 局打入第 1 幕 Boss 战，适应度达 15.82。同时自动将 `rest_hp_threshold` 上调至 `0.57`、`act1_tempo_weight` 上调至 `1.33`、`card_skip_thresholds` 上调至 `[56, 64, 72, 78]`、`duplicate_penalty_scale` 上调至 `1.08`。

## 2. 拿牌策略（Card Drafting）与特殊牌型评估深度剖析

### 2.1 动态加分项膨胀与商店扫货共同导致“跳卡率仅 9.4%”与牌库臃肿

* **客观数据还原**：40 局实战中，AI 在战后奖励中共选牌 **270 次**，主动跳过 **28 次**（整体跳卡率 **9.4%**），同时在商店额外购入卡牌 **73 张**。
* **底层代码根因**：`config.py` 静态均分 **69.6 分**，叠加升级（`+15`）、附魔（`+14~55`）、流派协同（`+15~35`）、遗物协同与前期提权后，战后最高分常年落在 **80 \~ 125 分**，导致 `[56, 64, 72, 78]` 的静态跳卡线失去拦截力；加上商店不限购连买，直接撑爆牌库。

### 2.2 “重复抓牌惩罚”在低跳卡门槛下的逆向杂交效应

* 当跳卡阈值未能有效拦截 65\~75 分的次优卡时，对主体系核心卡施加过重的重复惩罚并不会促使 AI 选择“跳过（Skip）”，而是**将原本排在第 2、第 3 位的跨体系平庸卡顶上第 1 位抓入牌库**（如 Batch 4 第 7 局小刀流因重复惩罚改抓单卡 `Haze`）。

### 2.3 免维护、抗版本更新的“子句拆解 + 12 状态原语映射”条件卡建模方案

将建模粒度从“卡牌 ID 级”下沉到**“单句切分（Sentence Splitting） + 12 个游戏底层状态原语（State Primitives）”**：

| 条件卡类别与句法模板 | 底层状态原语（共 12 个固定原语） | 二代典型代表卡牌（全部核验自 `slaythespire2.net`） | 抓牌期达成率 $P(\text{cond})$ 映射源 | 战斗期 `SimState` 实时解锁条件 |
| :--- | :--- | :--- | :--- | :--- |
| **Ⅰ. 牌堆与召唤物硬限制**<br>`"can only be played if ..."`<br>`"if osty is alive"` | 1. `draw_pile == 0`<br>2. `exhaust_pile >= K`<br>3. `osty_alive == True`<br>4. `hand_all_attacks` | 静默猎手《华丽收场 Grand Finale》；铁甲战士《契约终结 Pact's End》；事件卡《交锋 Clash》；死灵术士《骨片飞溅 Bone Shards》《献祭 Sacrifice》及全体奥斯蒂攻击牌 | 控抽源/牌库厚度、消耗源 `exhaust_synergy`、召唤源 `osty_summons`、攻击牌占比 | `len(draw_pile) - sim_draw == 0`、`exhaust_pile + sim_exh >= 3`、`sim["osty_alive"] == True` |
| **Ⅱ. 回合/整场动态计数乘区**<br>`"for each ... this turn"`<br>`"for each ... you have / this combat"` | 5. `stars_gained_this_turn`<br>6. `orbs_cnt / unique_orbs`<br>7. `enemy.doom / enemy.poison`<br>8. `attacks_played / hp_loss_cnt` | 摄政王《辐射 Radiate》；故障机器人《弹幕 Barrage》《同调 Synchronize》《双重释放 Dualcast》《碎裂 Shatter》；死灵术士《时限已到 Time's Up》《末日审判 End of Days》《灵魂风暴 Soul Storm》；静默猎手《终结技 Finisher》《海市蜃楼 Mirage》；铁甲战士《撕裂 Tear Asunder》 | 非初始产星源 `non_starter_star_gen`、产球源、厄运/毒源、0费攻击/自伤频次 | `initial_hits + sim["stars_gained_this_turn"]`、`len(sim_orbs)`、`enemy["doom"]`、`enemy["poison"]` |
| **Ⅲ. 回合动作/目标状态触发**<br>`"if you have [action] this turn"`<br>`"if the enemy has [status] / if you have [orb]"` | 9. `exhausted_this_turn`<br>10. `lost_hp_this_turn` / `discarded`<br>11. `enemy.vuln > 0`<br>12. `enemy.poison > 0` / `has_frost_orb` | 铁甲战士《邪眼 Evil Eye》《遗忘仪式 Forgotten Ritual》《拆解 Dismantle》《怨恨 Spite》；静默猎手《泡泡 Bubble Bubble》；故障机器人《冰雹风暴 Hailstorm》 | 主动消耗密度、自伤源 `self_damage_sources`、易伤覆盖率、毒源 `poison_enablers`、冰球源 | `sim["exhausted_this_turn"]`、`sim["hp_lost_this_turn"]`、`enemy["vuln"] > 0`、`enemy["poison"] > 0` |

* **抓牌期**：$S_{\text{card}}(c) = \sum V_{\text{uncond}} + \sum P(\text{cond}_s \mid \text{Deck}) V_{\text{cond}} - (1 - P(\text{cond})) \times \text{BrickPenalty}$（如《辐射 Radiate》在 `non_starter_star_gen == 0` 时扣 `-30` 分跳过，$\ge 2$ 时升至 `95~115` 分）。
* **战斗期**：修复 `combat.py:499-501 & 1197-1198` 对 `"(hits 0 times)"` 的静态一刀切屏蔽，通过 `sim["stars_gained_this_turn"]` 动态解锁 **`Venerate (+2 星) -> Glow (+1 星) -> Radiate (3 段 AOE)`** 连招。

### 2.4 彻底摆脱版本更新之苦：针对《预借时间 Borrowed Time》等独特机制卡的“无 ID 状态突变 + 沙盒试打选牌 + 实机差分自学习”三层免维护架构

针对死灵术士《预借时间（Borrowed Time）》（[Spire Codex: Borrowed Time](https://spire-codex.com/cards/borrowed_time)：1 费 *"Gain 4(6) [Energy]. Cards cost an additional 1 [Energy] this turn."*）等改变本回合底层法则的独特核心卡：

1. **第一层（打法免维护）：将改变规则的通用英文子句映射为 `SimState` 物理法则（不绑死卡牌 ID）**：
   * 识别 `"cards cost an additional (\d+).*this turn"` $\to$ `sim["turn_cost_delta"] += k`（后续非 X 费手牌实时费用 `+k`，若场上有《死亡之舞 Danse Macabre》且实时费用 $\ge 2$ 自动加甲），使 Beam Search 100% 自动先打光 0 费牌并将能量花到剩 1 费时再开 `Borrowed Time`；
   * 识别 `"cannot draw additional cards"` / `"all cards in your hand are free to play this turn"`（如《子弹时间 Bullet Time》《战斗专注 Battle Trance》）$\to$ 置 `sim["no_draw"] = True`；
   * 识别 `"exhaust (?:all .* in )?your hand"`（如《重振精神 Second Wind》《恶魔之火 Fiend Fire》）$\to$ 立即从 `sim["remaining"]` 移除被消耗手牌。
2. **第二层（抓法免维护）：用“2 毫秒微缩手牌沙盒试打（Micro-Hand Rollout Drafting）”替代人工协同表**：
   $$\Delta V_{\text{rollout}}(c \mid \text{Deck}) = \mathbb{E}_{H \sim \text{Deck}}\Big[\text{BeamSearchScore}\big(H \cup \{c\}\big) - \text{BeamSearchScore}(H)\Big]$$
   在选牌界面直接抽 5 组随机 5 张手牌调用 `beam_search` 试打，无需硬编码即可自动发现“第 2 张 `Borrowed Time` 会锁死手牌（$\Delta V \approx 0$ 跳过）”以及“`Borrowed Time` + `Danse Macabre` / X 费卡单回合暴涨 40 分”的跨卡化学反应。
3. **第三层（未知新机制兜底）：15 行“实机打牌前后内存状态差分观测器（Runtime State-Delta Observer）”**：
   在 `play_card_safely` 中对比出牌前后真实游戏内存状态 `state_after - state_before`，将实测出的 $(\Delta \text{Energy}, \Delta \text{HandCost}, \Delta \text{Block}, \Delta \text{OstyAlive})$ 自动写入 `strategy_params.json["observed_card_effects"][cid]`。

### 2.5 多段效果卡、X 费卡（含 `Chemical X` 置顶秒买）、吃升级卡与一代词条清理

* **多段效果卡双向寻猎**：中期无放大器时白板多段卡扣 `-18` 分；当牌组多段/小刀卡 $\ge 2$ 张时，反向对二代力量源、`Akabeko`、`Envenom`、`Cruelty`、`Kunai`/`Shuriken`/`Ornamental Fan`/`Kusarigama` 及附魔 `Sharp`/`Spiral` 赋予 **`+18 ~ +35` 分** 追猎加分。
* **X 费卡与 `Chemical X` 双向绑定**：牌组 `x_cost_cards >= 1` 且无 `Chemical X` 时，后续 X 费能量卡扣 **`-30` 分** 互斥惩罚；商店中若 `x_cost_cards >= 1`，将 `CHEMICAL_X` 置顶为 **`115` 分** 第一时间秒买（0 张时扣 `-35` 分禁买）。
* **吃升级卡（Upgrade-Hungry）折现**：结合蛋类遗物、未来 1\~3 层火堆距离与血量余量、牌组升级排队债（`UpgradeDebt`）动态折现。
* **一代独有词条清理与二代原生先古卡体系确认**：剔除 `cards.py:737` 的 `BIRD_FACED_URN`、`LIMIT_BREAK` 等真正的一代独有残留词条；特别强调：**二代对一代经典质变牌进行了机制重构与先古卡（Ancient Cards）收录**，严禁误删以下二代真实存在的原生与先古卡：
  - **铁甲战士**：`CORRUPTION`（先古卡）、`DEMON_FORM`（原生 Rare 牌）；
  - **静默猎手**：`WRAITH_FORM`（先古卡）；
  - **故障机器人**：`BIASED_COGNITION`（先古卡）；
  - **中立与遗物**：`HAND_OF_GREED`、`MUMMIFIED_HAND`、`FROZEN_EGG` 等。以上词条全部属于二代 Scope，必须保留完备评分与战术推演支持。

## 3. 打牌策略（Combat Playing）核心缺陷深度剖析

1. **`Beckon` 状态牌强行先手自杀 & 忽略“弃牌/消耗/变形”零费净化联动（`combat.py:2203`）**：拔除先手硬编码，在 Beam Search 中接入弃牌/消耗/变形消除手牌自残状态牌的排雷收益，并将 `handle_hand_select` 中自残状态牌的 `discard_priority` 提至 `-4000`。
2. **《骨片飞溅（Bone Shards）》先手自爆奥斯蒂导致后续奥斯蒂攻击牌全废（`combat.py`）**：将 `sim["block"]` 拆分为 `sim["player_block"]` 与 `sim["osty_hp"]`、`sim["osty_alive"]`；模拟打出 `Bone Shards` / `Sacrifice` 时立即置 `sim["osty_alive"] = False; sim["osty_hp"] = 0`，迫使 Beam Search 100% 先打完 `Snap`/`Unleash`/`Poke` 最后才用 `Bone Shards` 收尾。
3. **背包斩杀求解器（`solve_lethal_knapsack`）充能球队列未动态推进导致“伪斩杀”（`combat.py:722`）**：DFS 递归中传入动态 `(cur_orbs, cur_empty_slots)` 实时推进充能球队列。
4. **事件技能卡 `Entrench`（巩固）逆序出牌（`combat.py:188-189`）**：移除 `estimate_card_block` 末尾对未知含 `"block"` 卡盲目返回 `+5/+8` 的兜底，精确执行 `player_block *= 2`。
5. **Beam Search 内部缺乏《精准 Accuracy》增伤传递与残血能力牌抑制（`combat.py:1395`）**。
6. **算牌器对抽牌堆（`draw_pile`）与弃牌堆（`discard_pile`）状态失明**：接入《算盘 The Abacus》洗牌 +6 甲、《头槌 Headbutt》弃牌堆质量检查、10 张手牌上限防爆牌惩罚与《华丽收场》抽空激活。

## 4. 选卡升级策略（Card Upgrade Selection）问题深度剖析

1. **基础评分锚定错位（`base_tier * 0.55`）与单场循环频次缺失**：下调底分权重为 `base_tier * 0.22`，并为一次性 `Exhaust` 卡乘 `0.65`、为 0\~1 费非消耗攻防周转卡乘 `1.35`。
2. **词条质变语义盲区**：识别 `a card` $\to$ `all cards`（如《武装 Armaments》直接 `+65` 分）、抽牌数增加（`+28` 分/张）与随机消耗变指定消耗（《坚毅 True Grit》`+38` 分）。

## 5. 商店买牌与消费决策（Shop Decision）问题深度剖析

1. **单店循环买空现象（`navigation.py:345`）**：记录 `shop_cards_bought_on_floor`，单次进店限购 1 张非 S 级卡牌，且购卡门槛随牌库厚度动态抬升。
2. **遗物与卡牌跨维度比价死锁（`navigation.py:439`）**：移除 `best_relic_score >= best_card_score - 5` 跨量纲比较，金币够买核心遗物或 `115` 分 `Chemical X` 时优先买遗物。
3. **删牌门槛前置（`navigation.py:457`）**：只要 `len(basic_strikes) >= 2 and len(deck) >= 11`（或有可删诅咒），将删牌置于购买普通卡牌之前。

## 6. 事件选项与附魔系统（Event & Enchantment Modeling）的两阶段前瞻建模方案

1. **两阶段前瞻边际收益模型**：将事件选项中 `Enchant` / `Transform` / `Remove` 的静态加分替换为 $\max_{c \in \text{ValidPool}(\text{Deck})} \Delta V(\text{Mod}, c)$，并在 `handle_card_select` 中调用同一个 `evaluate_enchant_target_gain(c, enchant_type, deck)` 精准选牌。
2. **六大附魔族精准匹配**：
   * **`Slither`（《木雕 Wood Carvings》）**：只看原始费用 $\text{cost}(c)$——有 $\ge 3$ 费卡（$\Delta V = +85\sim 95$）或高分 2 费卡（$\Delta V = +56\sim 65$）时 100% 选 `Snake (Slither)` 并贴给最高费卡；严禁贴给 $\le 1$ 费或 X 费卡（$\Delta V = -200$）。
   * **`Sharp X` / `Swift X` / `Nimble X`（《自助书籍 Self-Help Book》）**：按牌组是否有核心能力牌（选 `Swift 2`）、多段攻击牌（选 `Sharp 2`，按段数倍增）或高频技能（选 `Nimble 2`）动态取最高收益项。
   * **`Spiral`（《螺旋漩涡 Spiraling Whirlpool》）**：`hp_pct >= 0.42` 必选 `Spiral` 并优先贴给 `Defend+`/`Defend`。
   * **`Steady`（《水淹抄写室 Waterlogged Scriptorium》） & `Perfect Fit`（《人形孔洞之野 Field of Man-Sized Holes》） & `Corrupted`（《共生体 Symbiote》） & `Soul's Power`（《被遗忘者之墓 Grave of the Forgotten》）**：按卡牌机制精准匹配目标，并在《变形树林 Morphic Grove》中计入 `"Lose ALL of your Gold"` 的金币机会成本。

## 7. 五大进阶探索方向与高阶优化建议（Next-Gen Exploration Horizons）

1. **拔除 `STAGE 1` 前置硬编码对 Beam Search 的“抢方向盘”（`combat.py:2015-2155`）**：除 0 费无副作用纯过牌卡外，将 `Battle Trance`（禁抽牌）、有费过牌/能力牌全部交还 Beam Search 统一排序。
2. **跨回合威胁前瞻（2-Turn Horizon Lookahead）**：在敌人蓄力/潜行回合（`incoming_damage == 0`）奖励能保留到下回合的 `osty_hp` 与跨回合护甲/能量，并对 `Retain` 防牌与已升级的《灵体+ Apparition+》加保留/禁打保护锁（注：二代未升级原版《灵体 Apparition》自带 `Ethereal` 虚无词条，回合结束留在手牌亦会自动消耗，无伤回合禁打仅省 1 费；升级版 `Apparition+` 移除虚无，禁打方可避免被白白 `Exhaust` 并保留在牌库循环中）。
3. **关底 Boss 靶向备战与战前药水保护锁（`navigation.py:45` & `combat.py:1978`）**：每幕第 5 层起根据 `map_data["boss"]["id"]` 定向提权克制卡（如打 `Soul Fysh` 提权弃牌/消耗净化）；在距离 Boss $\le 5$ 层的普通怪战斗中锁住评分 $\ge 68$ 的核心药水。
4. **遗物计数器（`Pen Nib` / `Nunchaku` / `Kusarigama`）精确对齐与跨战控轴**：在 `SimState` 中追踪 `pen_nib_counter`，学会用低伤小牌垫刀到 9 层、把第 10 下双倍伤害喂给最高伤大牌。
5. **多怪战“准斩杀非线性引力”集火减员**：按 $\frac{\text{Threat}(e)}{\text{RemainingEHP}(e)}$ 加权伤害分，对将高威胁怪压入下回合 1 费稳杀线（$\le 9$ HP）的分支奖励 `+18` 分。

## 8. 架构演进专题：按职业拆分策略插件与独立参数池（Per-Character Profile & Parameter Architecture）

将 5 个机制截然不同的职业（铁甲战士、静默猎手、故障机器人、死灵术士、摄政王）揉在同一套全局参数（`strategy_params.json["macro_params"]`）与同一份巨型脚本中，是当前系统出现**跨职业参数互相污染**与**硬编码阈值灾难**的根源。

### 8.1 铁证案例：五职业混用绝对血量阈值导致“死灵术士高血比强睡与扣上限后满血空睡觉”

* **机制事实（见 [Spire Codex - The Necrobinder](https://spire-codex.com/characters/necrobinder)）**：死灵术士（Necrobinder）是全游五职业中初始最大生命值最低的职业（**初始仅 66 Max HP**，进阶 10 开局仅 **52/66 HP**，依靠召唤物奥斯蒂 `Osty` 充当外部生命池；一旦经历扣生命上限事件或遗物，最大生命极易跌入 45\~60 区间）。
* **现行代码灾难（`navigation.py:292-298`）**：
  ```python
  needs_emergency_heal = (
      (hp <= 30 or hp_pct < rest_hp_thresh)
      or (act_num >= 2 and hp_pct < act2_rest_thresh)
      or (boss_ahead and (hp_pct < boss_rest_thresh or hp < 50))
      or (forced_elite_ahead and (hp <= 48 or hp_pct < elite_rest_thresh))
  )
  ```
  这段按铁甲战士（80 Max HP）体感写下的绝对血量硬编码，且在 `if needs_emergency_heal and heal_opt:` 处**缺失 `hp < max_hp` 满血校验**，在死灵术士（66 Max HP）身上造成了三重后果：
  1. **`hp <= 30` 截断低血上限职业的百分比阈值**：死灵术士 `30/66 HP` 仍有 **45.5% 血量**（而铁甲战士 `30/80` 仅为 37.5%），即便职业策略希望在安全路线压血锻造，也会被绝对值 `hp <= 30` 强制睡觉（`Rest`）；
  2. **Boss 战前营火高血比强睡与扣上限后 100% 满血空睡觉**：在每幕 Boss 前的最后一个营火（`boss_ahead == True`），66 Max HP 的死灵术士在 **49/66 HP（高达 74.2% 血量，高于 `boss_rest_thresh = 0.72`）** 时仍因 `hp < 50` 被强制选睡觉；更严重的是，若此前通过事件损失过最大生命导致 `max_hp <= 49`，由于缺失 `hp < max_hp` 保护，**哪怕满血进营火也会触发 `hp < 50` 强制空睡觉（回 0 滴血！）**，白白浪费 Boss 战前最关键的升级机会；
  3. **精英战前营火越过百分比线强睡**：同理，`forced_elite_ahead` 写死了 `hp <= 48`（对应 `48/66 = 72.7%` 血量，高于 `elite_rest_thresh = 0.72`；且当 `max_hp <= 48` 时同样导致满血空睡觉）！

### 8.2 为什么全局自适应参数（`macro_params`）混用会导致“五职业梯度互相污染”？

五个职业的底层生存逻辑与牌库尺度天然互斥，共用一套 `macro_params` 会导致批次自更新时“摁下葫芦浮起瓢”：

| 宏观参数维度 | 铁甲战士 (Ironclad)<br>80 HP + 战后回 6 血 | 静默猎手 (Silent)<br>70 HP + 高过牌/弃牌/小刀 | 故障机器人 (Defect)<br>75 HP + 充能球/集中启动 | 死灵术士 (Necrobinder)<br>66 HP + 奥斯蒂肉盾/灵魂过牌 | 摄政王 (Regent)<br>75 HP + 星能跨回合银行/锻造蓄刀 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **休养血线 `rest_hp_threshold`** | **低 (`0.42`)**：自带 `Burning Blood` 战后回血，应多敲铁少睡觉 | **中 (`0.52`)**：无自带回血，极度依赖核心卡升级提速 | **中 (`0.50`)**：极度依赖升级 `Zap+`/`Defragment+` | **按百分比 (`0.55`) + 计入召唤力**：严禁用绝对血量阈值！ | **中低 (`0.48`)**：靠高额护甲与星能爆发 |
| **战斗允许卖血 `acceptable_chip`** | **高 (`3 ~ 4` 点)**：每战白嫖 6 血，卖 4 血抢节奏等于无伤 | **极低 (`0 ~ 1` 点)**：一旦被磨血无法自愈 | **低 (`1 ~ 2` 点)**：开局铺球期可容忍微损，成型后零损 | **本体 `0 ~ 1` 点（奥斯蒂可全额卖血）** | **低 (`1 ~ 2` 点)** |
| **能力牌软上限 `power_base_soft_cap`** | **低 (`2` 张)** | **中 (`2 ~ 3` 张)** | **极高 (`4 ~ 5` 张)**：能力流/集中流核心 | **中 (`2 ~ 3` 张)** | **中 (`2 ~ 3` 张)** |
| **理想牌库厚度与跳卡线** | **精简 (`16 ~ 20` 张)** | **偏厚 (`20 ~ 25` 张)**：高频抽弃牌与 `Sly` 支撑大牌库 | **中等 (`18 ~ 22` 张)** | **精简 (`16 ~ 20` 张)**：靠 `Soul` 快速抽滤 | **中等 (`18 ~ 22` 张)**：严格控制产星/耗星牌比例 |

* **污染机制**：当 Batch 3 随到较多静默猎手和死灵术士导致道中战损偏高时，`adaptive.py` 将全局 `rest_hp_threshold` 上调到 `0.57`、把事件卖血惩罚调高——结果 Batch 4 随到铁甲战士时，80 血自带回血的铁甲战士也变得畏首畏尾，不敢在事件卖血换遗物、刚掉到 45 血就去火堆睡觉！

### 8.3 科学拆分方案：“1 个公共物理内核 + 5 个职业插件脚本 + 5 套独立自适应参数池 + 怪物机制引擎”

为了**既彻底实现职业定制化与参数隔离，又避免把通用代码复制粘贴 5 份（否则修 1 个通用 Bug 要改 5 个文件）**，最优工程架构是 **“内核共享、策略与参数按职业解耦、怪物机制穿透闭环”**：

```text
sts2_auto/
├── core/                       # 【公共物理内核：全职业共享，只写 1 份】
│   ├── combat_engine.py        # 通用 Beam Search、Knapsack、12 原语分句解析器、实机状态差分观测器
│   ├── event_engine.py         # 两阶段前瞻事件与 22 种附魔目标评估器
│   ├── route_shop_engine.py    # 地图寻路、商店预算分配与通用升级边际框架
│   └── monster_engine.py       # 怪物机制特征库、逃跑/偷牌截击、分裂/引爆卡点与跨阶段留存重估
├── profiles/                   # 【五职业专属策略插件：按职业拆分，互不干扰】
│   ├── base_profile.py         # 职业插件基类接口 (CharacterProfile)
│   ├── ironclad.py             # 战后 +6 HP 折算、自伤/消耗(Exhaust)协同、力量多段放大权重
│   ├── silent.py               # Sly 零费弃牌引擎、小刀(Shiv)/精准联动、毒(Poison)爆发门槛
│   ├── defect.py               # 充能球队列价值、集中(Focus)高软上限、0费爪击/All for One 联动
│   ├── necrobinder.py          # 66 HP 百分比休养修正、奥斯蒂(Osty)存活/献祭状态机、Borrowed Time/Doom 引擎
│   └── regent.py               # 星能(Star)产耗动态平衡比、锻造(Forge)君王之刃蓄力与保留策略
└── params/                     # 【五职业独立参数池：各自独立计算 Fitness 与回滚快照】
    ├── shared_knowledge.json   # 全职业共享的客观数据（卡牌语义签名、实机差分观测、中立事件学习值）
    ├── ironclad_params.json    # 铁甲战士专属 macro_params + best_batch_snapshot + 职业卡学习权重
    ├── silent_params.json      # 静默猎手专属 macro_params + best_batch_snapshot + 职业卡学习权重
    ├── defect_params.json      # 故障机器人专属 macro_params + best_batch_snapshot + 职业卡学习权重
    ├── necrobinder_params.json # 死灵术士专属 macro_params + best_batch_snapshot + 职业卡学习权重
    └── regent_params.json      # 摄政王专属 macro_params + best_batch_snapshot + 职业卡学习权重
```

* **这一拆分架构的三大直接收益**：
  1. **根治跨职业参数污染**：铁甲战士的 `ironclad_params.json` 只根据铁甲战士的对局遥测更新，自动收敛出低休养线（`0.42`）、高卖血容忍度（`chip=3`）；死灵术士的 `necrobinder_params.json` 彻底移除 `hp < 50` / `hp <= 30` 等绝对数值，按 66 HP 比例与奥斯蒂召唤强度独立演进。
  2. **代码极度清晰且易调试**：当你发现死灵术士打得不好时，直接打开 150 行的 `profiles/necrobinder.py` 和 `params/necrobinder_params.json` 即可，再也不用去 2500 行的 `combat.py` 大泥球里翻找哪个 `if` 分支影响了别的职业。
  3. **零重复维护成本**：所有通用机制（如附魔 `Slither`、充能球队列推进、通用子句解析、商店限购）都在 `core/` 下唯一维护，修一次全职业同时受益。

### 8.4 采样门控滚动窗口参数演化机制（Sample-Gated Rolling Window Parameter Evolution）

针对职业独立建模后的自适应参数更新机制，废除旧版“每 10 局混合对局触发一次全局粗暴演化”的落后机制，改建为**采样门控滚动窗口演化机制**：

1. **单职业独立样本缓冲区（`pending_runs[character]`）**：
   * 采用“满 10 局单职业门控触发”：各职业在 `sts2_auto/adaptive.py` 中维护独立的未演化运行记录队列。每当局结算时，根据本局角色仅压入对应职业的缓冲区（如 `necrobinder` 局只进死灵术士队列）；
   * 只有当该职业独立累积满 10 局有效对局（`len(pending_runs[char]) >= 10`）时，才触发该职业的参数演化与适应度结算 $\text{Fitness}_{\text{char}}$；
   * 彻底消除五职业轮换下“单职业仅 1~2 局样本就计算梯度”的高方差震荡和跨职业踩踏（如死灵术士战损调高导致铁甲战士畏缩）。
2. **知识解耦分层沉淀（Objective Shared Knowledge vs. Subjective Macro Params）**：
   * **客观共享知识（`shared_knowledge.json`）**：卡牌 12 原语物理语义签名、打牌前后实机状态差分观测器输出（`observed_card_effects`）、通用中立事件选择期望。此类属于《杀戮尖塔 2》底层硬规则，全职业对局均向该文件持续累加无偏观测，实现零冷启动；
   * **主观策略参数（`<character>_params.json`）**：基础休养血线 `rest_hp_threshold`、跳卡门槛 `card_skip_thresholds`、战斗卖血容忍度 `acceptable_chip`、能力牌软上限 `power_base_soft_cap` 等，完全交由各职业独立演进与快照回滚（`best_batch_snapshot`）。

### 8.5 二代原生无色卡三层分层偏置建模体系（Colorless Card 3-Tier Hierarchical Prior-Residual Model）

严格基于《杀戮尖塔 2》原生 64 张无色卡牌库（如 `Automation`, `Catastrophe`, `Coordinate`, `Dark Shackles`, `Discovery`, `Dramatic Entrance`, `Equilibrium`, `Flash of Steel`, `Finesse`, `Master of Strategy`, `Apotheosis`, `Panache`, `Mayhem`, `The Bomb`, `Mind Blast`, `Hand of Greed`, `Secret Technique`, `Hidden Gem`, `Splash` 等），建立三层分层评分模型：

1. **第一层：全局泛用先验底分（Universal Prior Base Score，跨职业共享）**：
   * 高效润滑过牌卡（如 0 费抽 1 且产微效的 `Flash of Steel`、`Finesse`）、全场质变卡（如《神化 Apotheosis》）、前期高伤打金卡（如《贪婪之手 Hand of Greed》）在全职业享有通用的高质量底分（85~120 分），确保任何职业在商店或事件遇到时均能正确估值，免除五份重复定义。
2. **第二层：二代专属机制强规则门控（Hard Rule Exclusion Gate）**：
   * 二代许多无色卡与特殊机制强相关。模型建立硬门控检查：
     * 依赖星能（`Star`）收益的卡牌 $\to$ 仅限摄政王（Regent），其余职业评估直接赋予 **`-500` 分** 绝对熔断；
     * 依赖奥斯蒂/灵魂/掩埋（`Osty` / `Soul` / `Buried`）的卡牌 $\to$ 仅限死灵术士（Necrobinder），其余职业赋予 **`-500` 分** 熔断；
     * 依赖充能球/集中（`Orb` / `Focus`）的卡牌 $\to$ 仅限故障机器人（Defect），其余职业赋予 **`-500` 分** 熔断。
3. **第三层：职业专属协同残差与偏置偏好（Class-Specific Synergy Residuals）**：
   * 静默猎手：对《暗影镣铐 Dark Shackles》（配合弃牌防守）及 0 费手牌流卡牌（`Flash of Steel` 配合高频出牌/小刀体系）赋予额外 `+15 ~ +25` 分残差提权；
   * 死灵术士：由于本体初始最大生命仅 **66 HP**（进阶 10 仅 52 HP），且易受扣上限事件降至 45~50 HP，对无色事件卡《灵体 Apparition》（扣减最大生命）的生命代价极其敏感，设置随当前 `max_hp` 的动态阶梯惩罚；反之，对纯防守或奥斯蒂协同无色卡赋予专属偏好；
   * 铁甲战士：结合高力量放大，对《贪婪之手 Hand of Greed》等高额伤害无色卡赋予更高的斩杀与滚雪球权重。

### 8.6 怪物机制深度建模与跨阶段决策闭环（Monster Modeling & Cross-Stage Closed-Loop）

在《杀戮尖塔 2》中，怪物机制建模不仅是战斗内的回合出牌优化，更会直接反向穿透到**战前选卡路线、战时集火与卡轴控制、战后奖励界面卡牌留存重估**的全生命周期闭环中。设立专门的 `core/monster_engine.py` 驱动以下二代专属怪物的定制化策略：

1. **偷窃蝗虫（Thieving Hopper - Act 2 Hive）：“借机删牌”跨阶段闭环**：
   * **机制**：第 1 回合造成 17~19 点爆发伤害，并固定从玩家抽牌堆/弃牌堆中**偷走一张未附魔罕见卡（Uncommon Card）**；战斗持续至第 5 回合逃跑。
   * **战斗推演三分枝**：
     1. 未偷前速杀（1 回合爆发斩杀，零损失）；
     2. 被偷后 5 回合内将其击杀（战胜后，战斗结算奖励界面提供被偷卡牌的取回选项）；
     3. 被偷后未能在第 5 回合前斩杀致其逃跑（卡牌永久损毁丢失）。
   * **跨阶段决策与“借机删牌”核心闭环**：
     在分支 2 中，战胜后的奖励界面**绝对不能无脑点取回（Take）**！系统必须调用 `evaluate_deck_card_retention(stolen_card, current_deck)` 对该罕见卡进行当前卡组留存重估。如果被偷走的是一张第 1 幕拿来过渡、在第 2 幕已沦为稀释牌库卡手的打手牌，AI 将**主动选择跳过（Skip）取回**——通过怪物的偷牌机制，**零金币成本实现一次价值 75~100 金币的定点精准删牌（Deck Purge）**！
2. **地精雇佣兵（Gremlin Merc - Act 1 Underdocks）：控血卡轴与眩晕全清**：
   * **机制**：两只小地精伪装（Two Gremlins in a Trenchcoat），每次攻击发动 Gimme 偷取 20 金币；生命值降为 0 时不直接死亡，而是**分裂为 Sneaky Gremlin 与 Fat Gremlin**（两只小地精进场当回合处于 **Stunned 眩晕** 状态）。
   * **战时卡轴与控血**：出牌引擎需预测分裂节点，严禁在无后续费用或手牌耗尽时打出分裂击杀；应当控血并在具有 AOE 或充裕手牌时击破本体，利用两只小地精眩晕的 1 回合窗口期迅速全清，夺回被盗金币并拿到满额战利品。
3. **活体毒雾与毒气弹（Living Fog & Gas Bomb）：拆弹 vs 斩杀 Knapsack 裁决**：
   * **机制**：Living Fog 召唤 Gas Bomb，Gas Bomb 具有固定倒计时引爆意图（归零时造成团灭级 AOE 自爆伤害）。
   * **裁决引擎**：在引爆倒计时前，Knapsack 算法动态对比“本回合能否直接斩杀 Living Fog 本体”与“拆解 Gas Bomb 所需伤害”。若无法瞬杀本体，强制将 Gas Bomb 设为第一集火目标（Focus Priority），确保在引爆前回合无伤拆弹。
4. **沉睡甲虫（Slumbering Beetle）：甲壳免伤期蓄力与觉醒爆发**：
   * **机制**：沉睡阶段具备超高甲壳减伤，数回合后苏醒发动极高伤害爆发。
   * **蓄力与控手牌**：沉睡期不盲目交大伤害牌硬打减伤甲壳，转为修整状态、保留优质防牌/力量积攒；苏醒前夕集中爆发破壳。
5. **十足虫（Decimillipede - Act 2）、迷雾巨怪（Fogmog）、食腐蛞蝓（Corpse Slugs）等二代专属怪物的意图响应与抗性建模**。
6. **关底 Boss 针对性克制**：
   * 魂鱼（`Soul Fysh`）：针对其手牌塞入恶臭/自残牌机制，前置提权弃牌与消耗净化组件；
   * 瀑布巨人（`Waterfall Giant`）：针对其多段反制与巨额单段重击，前置提权大额单段格挡与爆发输出；
   * 仪式巨兽（`Ceremonial Beast`）、拉加维林母虫（`Lagavulin Matriarch`）、幻影（`Vantom`）等。

## 9. 代码级重构路线图与执行状态（P0 \~ P2）

### P0 级（紧急救火）——【已完成并验证提交】Commit: `dae3392`

* **完成内容**：
  1. 修复 `navigation.py:292-298` 绝对血量休养与满血空睡 Bug，全面换装百分比阈值 `hp_pct < threshold` 并强制满血防空睡；
  2. 回合末自残状态牌（可打出的 `Beckon`/`Toxic` 与不可打出的 `Burn`）处理及弃牌/消耗/变形净化联动（`combat.py` + `events.py`），手牌清除优先级提至 `-4000`；
  3. 拔除 STAGE 1 前置硬编码，在 `sim` 中实装《预借时间 Borrowed Time》等回合规则突变原语（费用动态加成与能量爆发）；
  4. 修复《骨片飞溅 Bone Shards》与《献祭 Sacrifice》的奥斯蒂死亡状态转移，拆分玩家格挡与奥斯蒂肉盾血量；
  5. 实装 12 状态原语动态计数器（`stars_gained_this_turn`, `exhausted_this_turn` 等）动态解锁 `Radiate`、`Evil Eye`，并在 Knapsack 斩杀求解器中动态推进充能球队列；
  6. 修复事件卡 `Entrench` 翻倍格挡计算与 Beam Search 内部增伤传递。
* **验收结果**：
  * 编写 `tests/test_gate1.py` 共 7/7 单元测试用例，涵盖营火血比计算、状态牌排雷、奥斯蒂死亡状态机、充能球推进、巩固翻倍甲与预借时间费用突变，全部绿灯通过。
  * 提交哈希：`dae3392` (`fix(p0): combat simulation fidelity, status cleansing, and campfire percentage [Antigravity (Gemini 3.8 Flash (High))]`)。

### P1 级（架构解耦与核心质变）——【已完成并验证提交】Commit: `6b67c01`

* **完成内容**：
  1. 实装事件与附魔“两阶段前瞻边际收益模型”（`events.py` + `cards.py`），全面支持 9 种二代附魔（`SLITHER`, `SHARP`, `NIMBLE`, `SWIFT`, `SPIRAL`, `STEADY`, `CORRUPTED`, `PERFECT_FIT`, `SOULS_POWER`）前瞻评估与选项联动；
  2. 重构 `evaluate_card_upgrade` 边际收益模型，下调底分锚定权重至 0.20，定性跃升（Armaments +60, True Grit +38, Apparition +55），引入周转乘区（Exhaust 0.68, 0~1 费 1.28）；
  3. X 费卡与 `Chemical X` 双向耦合绑定（无 Chemical X 多张 X 费卡 -30 互斥，商店 Chemical X 115 分秒买）；
  4. 关底 Boss 针对性备战选牌加分（如 `Soul Fysh` 弃牌/消耗手牌净化 +14 分）与关底 5 层内普通战斗评分 $\ge 68$ 核心药水锁定；
  5. 笔尖 `Pen Nib` 10 次攻击模拟（9 次垫刀、第 10 次双倍）及攻击计数遗物（手里剑、苦无、花饰扇、锁镰、双截棍）；
  6. 商店限流单卡配额与先删 Strike 纪律。
* **验收结果**：
  * 编写 `tests/test_gate2.py` 共 7/7 单元测试用例全部通过；Gate 1 + Gate 2 累计 14/14 单元测试全部绿灯通过。
  * 提交哈希：`6b67c01` (`feat(p1): two-stage enchantment model, shop discipline, and upgrade marginal re-anchoring [Antigravity (Gemini 3.8 Flash (High))]`)。

### P2 级（现 Step 3：按职业拆分策略插件、参数演化与怪物深度建模）——【设计就绪，待执行】

1. **公共内核与五职业策略插件拆分（`sts2_auto/core/` & `sts2_auto/profiles/`）**：
   * 建立 `sts2_auto/core/` 目录，抽离 `combat_engine.py`、`event_engine.py`、`route_shop_engine.py`、`monster_engine.py`；
   * 建立 `sts2_auto/profiles/` 目录，实现 `base_profile.py` 抽象基类及铁甲战士（`ironclad.py`）、静默猎手（`silent.py`）、故障机器人（`defect.py`）、死灵术士（`necrobinder.py`）、摄政王（`regent.py`）五大策略插件。
2. **采样门控滚动窗口参数演化系统（`sts2_auto/adaptive.py` & `params/`）**：
   * 建立 `sts2_auto/params/`，分离 `shared_knowledge.json`（客观语义与实机差分）与五职业独立参数池（`ironclad_params.json` 等）；
   * 在 `adaptive.py` 中建立 `pending_runs[character]` 缓冲区，严格以单职业独立满 10 局为门控触发该职业专属的参数演化与快照归档。
3. **二代原生无色卡三层分层偏置模型落地（`core/` & `profiles/`）**：
   * 严格基于二代原生 64 张无色卡，实现全局泛用底分 + 机制强门控（$-500$ 熔断） + 职业专属残差（死灵术士扣上限敏感度惩罚、静默猎手技能周转协同等）。
4. **怪物机制深度引擎（`core/monster_engine.py`）与跨阶段闭环**：
   * 偷窃蝗虫（`Thieving Hopper`）偷牌并在奖励界面基于 `evaluate_deck_card_retention` 实现“借机删牌”闭环；
   * 地精雇佣兵（`Gremlin Merc`）偷金与分裂眩晕窗口期全清集火；
   * 活体毒雾与毒气弹（`Living Fog & Gas Bomb`）倒计时拆弹与斩杀优先级；
   * 沉睡甲虫（`Slumbering Beetle`）、十足虫（`Decimillipede`）、魂鱼（`Soul Fysh`）等专项应对。
5. **单元测试与回归套件（`tests/test_gate3.py`）**：
   * 编写 Gate 3 验证套件，覆盖五职业独立参数池隔离、采样门控演化、无色卡机制排除与职业残差、偷窃蝗虫借机删牌与怪物集火逻辑。
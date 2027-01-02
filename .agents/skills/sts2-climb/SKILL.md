---
name: sts2-climb
description: >
  Operate the Slay the Spire 2 (`sts2_auto` v2.7.0) breakpoint coroutine CLI (`autoplay.py step/inject/status`),
  compute JIT combat scalars and out-of-combat decisions, manage cross-act compaction & <=300-char defeat recaps,
  respect STS2-native mechanics, and escalate high-variance decisions to the user under Coach protocol.
---

# STS2 Climb Skill (`sts2_auto` v2.7.0)

本技能规范供 AI Agent 驱动本地《杀戮尖塔 2》（Slay the Spire 2）自动化引擎 `autoplay.py` 执行断点协程对局：确定性回合与单行道由本地 Python 快速推进，高维度构筑决策与未消解残余机制通过标准化 JSON 挂起报文交由 Agent 裁决并注回。

> **默认主线定位**：
> - **默认开启**：战斗成对重排器 `crn_reranker`（**R30 v5 六分量混融：R29 v4 全房型排卡 `eb_only=False` + v5 `EndTurn` 门控 `tau=1.8` 仅 E/B 介入 `end_turn_gate.eb_only=True`**，`sts2_auto/data/crn_reranker_v0.115.0.json.gz`，`29.20 MB`，加载器同时兼容 `.json`/`.json.gz`，设 `STS2_CRN_RERANKER_ENABLED=0` 可切回纯 Beam）。默认同步启用手术式多怪 Knapsack 延后（`STS2_DEFER_PARTIAL_KNAPSACK=1`）、复活/分裂防伪斩杀护栏（`STS2_PREEMPT_RESPAWN_GUARD=1`）与 STS2 `v0.115.0` 上下文选牌。
> - **默认关闭**：其余 6 个离线 ML 辅助头（`risk_gate` / `combat_value` / `synergy_head` / `advantage_head` / `draft_ranker` / `ancient_ranker`）在 Python 代码中默认 `False`（`strategy_params.json` 不写 ML 开关键）；其中 `combat_value` 6 职业权重在库但默认关闭，其余 5 套非战斗 ML 权重已移出仓库并自动软降级。`ancient_ranker` R16（拾取后 `gold`/`hp_pct` 泄漏）与 `R6` 商店删牌建议默认禁用。

---

## 1. CLI 协程调用闭环（Coroutine Loop）

运行目录：项目根目录（需游戏已启动并开启本地 MCP 接口 `http://127.0.0.1:15526/api/v1/singleplayer`）。
所有 `step / inject / status` 子命令仅向 `stdout` 输出纯 JSON 报文，运行日志统一输出至 `stderr`。

### 1.1 常用命令

```bash
# 0. 交互式启动（不传 --mode 或加 --ask-setup 时触发 RUN_SETUP_PROMPT，须用单选提问向用户确认：运行模式、游戏内模式、角色、进阶，且只列出当前存档已解锁选项）
python3 autoplay.py step --model "<实际模型版本>"
python3 autoplay.py step --ask-setup --model "<实际模型版本>"

# 1. 直接指定模式推进直到遇到需要 Agent 裁决的挂起节点（建议开局即传 --model 声明实际模型版本，覆盖通关与战败双场景；可加 --no-act-yield 跳过跨幕断点）
python3 autoplay.py step --mode coach --max-steps 100 --model "<实际模型版本>"
#    --combat-mode 控制战斗接管粒度: smart (默认) | full_ai | heuristic（持久化于 .session_cache.json）
python3 autoplay.py step --mode coach --combat-mode smart --game-mode standard --ascension MAX --max-steps 100 --model "<实际模型版本>"
#    --game-mode 支持: standard | daily | custom | blitz | dread（需当前存档已解锁）
# 2. 若在主菜单无存档开局：除非用户指定职业与低进阶，一律默认 RANDOM_CHARACTER + 最高进阶
#    可选职业: RANDOM_CHARACTER (默认) | IRONCLAD | SILENT | DEFECT | REGENT | NECROBINDER | FOOL
python3 autoplay.py step --mode coach --auto-start --character RANDOM_CHARACTER --model "<实际模型版本>"

# 3. 注入决策或战斗标量，并默认继续自动快进到下一个挂起节点
python3 autoplay.py inject --payload '{"decision": "pick", "index": 0}' --continue --mode coach

# 4. 仅注入标量/决策，不自动继续推进
python3 autoplay.py inject --payload '{"decision": "hold"}' --no-continue

# 5. 只读查看当前对局摘要（加 --handoff 仅输出极简跨幕交接胶囊，适合新子代理/压缩后恢复）
python3 autoplay.py status
python3 autoplay.py status --handoff

# 6. 只战斗模式（用户手动操作局外，AI/脚本仅负责战斗）
#    方式 A（AI 协程配合战斗）：局外仅在 rewards 自动拾取金币，其余全部挂起 USER_OUT_OF_COMBAT 等用户手动进战（可加 --wait-ooc -1 轮询等进战）
python3 autoplay.py step --mode combat_only --combat-mode smart --model "<实际模型版本>"
python3 autoplay.py step --mode combat_only --wait-ooc -1 --model "<实际模型版本>"
#    方式 B（终端常驻自动战斗守护）：局外静默只读+战后仅拾金币，一旦用户点进战斗自动打完并停在奖励页
python3 autoplay.py watch --model "<实际模型版本>"

# 7. 只管局外模式（ooc_only：用户只负责战斗，AI/脚本仅负责局外决策）
python3 autoplay.py step --mode ooc_only --model "<实际模型版本>"
python3 autoplay.py step --mode ooc_only --wait-combat -1 --model "<实际模型版本>"
python3 autoplay.py watch-ooc --model "<实际模型版本>"

# 8. 安全退出游戏（自动处理主菜单二次确认弹窗并干净退出至桌面）
python3 autoplay.py quit
#    也可在挂起为 menu 时通过 inject 注入退出决策
python3 autoplay.py inject --payload '{"decision": "quit"}'
```

### 1.2 返回状态（`status` 字段）

- `YIELD_FOR_AGENT`：引擎已在决策点安全挂起；读取 `yield_type`、`screen_type`、`escalation_hint`、`state_context` 与 `required_response_schema`，决策后调用 `inject`。
- `RUN_COMPLETE`：到达 `game_over` 结算界面（含 `victory`、`final_hp` 与 `game_over_actions`），`.session_cache.json` 的 `run_state` 与战斗瞬时槽已自动清理；非 `--mode combat_only` 模式下已在复盘写入完成后自动按阶段推进结算页返回主菜单（`continue` → 结算/徽章保存 → 每日 `leaderboard` → `main_menu`，若有新解锁 Epoch 则直接安全返回主菜单不自动误入 Timeline）。
- `MAX_STEPS_REACHED`：达到 `--max-steps` 上限，可继续调用 `step`。
- `ERROR`：本地游戏接口不可达或 `--payload` JSON 非法（进程退出码 `1`）。

### 1.3 跨进程状态持久化保证

- `.session_cache.json` 自动同步绑定 `run_seed` 的持久化结构（顶层键：`static_scalars`、`context_scalars`、`transient_combat_decisions`、`last_yield`、`run_state`）：
  - `static_scalars` / `context_scalars`：静态与上下文敏感的战斗残余牌/敌方状态标量；
  - `transient_combat_decisions` / `last_yield`：瞬时战斗弹窗与药水决议、最近一次挂起上下文；
  - `run_state`（`PERSISTENT_RUN_STATE_KEYS`）：包含 `character`、`start_time`、`seed`、`act`、`floor`、`picked_cards`、`tracked_deck`、`tracked_relics`、`events`、`ancient_choice`、`act_boss`、`act_bosses`、`act_encounter_model`、`upcoming_pool_profile`、`route_context`、`next_node_is_boss`、`next_node_forced_elite`、`skipped_card_on_floor`、`skipped_card_rewards_floor`、`skipped_card_rewards_count`、`current_pack_rerolled`、`rerolled_pack_sigs`、`sacrificed_pack_sigs`、`skipped_potion_on_floor`、`skipped_special_card_floor`、`shop_cards_bought_on_floor`、`pending_enchant_type`、`pending_combat_free_select`、`harvest_stall_turns`、`last_enemy`、`death_cause`、`decision_journal`、`combat_entry_snapshot`、`shop_session_summary`、`act_digests`、`last_acknowledged_act`、`loss_recap_pending`、`last_alive_hp`、`model_version`、`game_version`、`ascension`、`autonomy_mode`、`combat_mode`、`game_mode`、`setup_confirmed`、`target_ascension`、`target_game_mode`、`target_character`、`seen_architect`，以及内部光标/轮次防抖键（`_journal_digest_cursor`、`_pending_map_transition`、`_last_seen_map_act`、`_turn_plan_acted_round`、`_harvest_last_stall_round`、`_harvest_prev_round`、`_harvest_encounter_sig`、`_potion_held_rounds`、`_fruit_juice_failed_floor`、`_frond_ooc_failed_floor`）。
  - `run_state` 同步持久化 `combat_mode`（`heuristic` / `smart` / `full_ai`），跨冷进程调用不带 `--combat-mode` 的 `inject` 时自动沿用。
- 每次新 `seed` 或 `GAME_OVER` 时自动清空旧局残留，Agent 无需跨 CLI 调用手动重传卡组或跳牌计数。

---

## 2. `yield_type` 挂起协议与 Inject Schema 严格对齐表

下列枚举与字段名称必须与 `autoplay.py:build_required_response_schema` 完全一致：

### 2.0 `COMBAT_TURN_PLAN`（单回合序列规划与安全步进协议，`smart` / `full_ai` 默认主协议）

在 `--combat-mode smart`（默认）或 `full_ai` 下，战斗微操不再频繁挂起 `COMBAT_JIT_PRICING` 或独立 `POTION_STOP_LOSS`，而是统一整合并以 `COMBAT_TURN_PLAN` 交由 Agent 做整回合推演：

- **三档战斗模式门控（`--combat-mode`）**：
  - `smart`（默认）：普通无损原子回合由本地算牌器极速快进；仅当命中以下任一条件时挂起 `COMBAT_TURN_PLAN`：
    1. `state_type in ("elite", "boss")`；
    2. 普通战预计掉血 `est_unblocked > acceptable_chip` 或玩家血量危急 `hp / max_hp <= 0.40`；
    3. 可打出（`can_play == true`）手牌含非纯原子残余牌（`not is_pure_atomic`）或含 `Exhaust` 战术技能牌；
    4. 存活敌人携带反制机制（`Thorns`/`Spikes`、`Slumber`/`Sleep`、分裂/共生体如 `DECIMILLIPEDE`/`REATTACH`/`LIFE_LINK` 或未知敌方状态）；
    5. 敌人 `next_turn_forecast` 预测下回合最大爆发 $\ge$ 当前 HP 且血量 $\le 65\%$（`next_turn_lethal_threat`，且本回合尚无确定必斩）。
  - `full_ai`：所有战斗的每个可行动阶段均挂起 `COMBAT_TURN_PLAN`。
  - `heuristic`：全战斗由本地算牌器无挂起极速推进（局外构筑节点仍按 `--mode` 挂起）。
- **`state_context` 核心字段**：
  - `round`、`combat_mode`、`trigger_reasons`、`interrupt_reason`（若有）、`guardrail_warning`（若有）
  - `player`（含 `hp`, `max_hp`, `block`, `effective_block`, `energy`, `stars`, `orbs`, `osty`, `statuses`, `relics`, `potions`）
  - `enemies`（存活敌人 `id`, `entity_id`, `name`, `hp`, `max_hp`, `block`, `intents`, `statuses`, `thorns`, 可选只读零透视 `next_turn_forecast` 含 `expected_damage` / `max_damage` / `attack_prob` / `moves` / `conditional_alternatives`）
  - `hand`（实时手牌：`index`, `card_id`, `name`, `type`, `cost`, `star_cost`, `can_play`, `upgraded`, `enchantment`, `target_type`, `description`）
  - `pile_summary`（`draw_pile` / `discard_pile` / `exhaust_pile` 摘要与计数）
  - **`combat_advisor`**：含 `has_guaranteed_lethal`、`lethal_sequence`、`recommended_sequence`、`est_unblocked`、`acceptable_chip`、`incoming_damage`、`effective_block`、`warnings`（Thorns 反伤、手牌回合末伤害、Slumber 沉睡、分裂/共生、收割锁提示）；当启用 `combat_value_enabled` 且当前职业存在已校验 67 维叶节点价值权重包（现已覆盖 `IRONCLAD` / `SILENT` / `DEFECT` / `REGENT` / `NECROBINDER` / `FOOL` 全部 6 职业 `v0.115.0`）时，在长线战斗（Boss/Elite 或总敌血 $\ge 90$）中自动经 `combat_value.rerank_beam_leaves` 对非必斩叶节点做跨回合 Bellman 重排（1 回合必斩硬护栏永不跳过）。
- **合法 `inject` 载荷**：
  ```json
  {"accept_advisor": true}
  ```
  或自定义多步序列（支持 `use_potion`、`play_card`、`end_turn`）：
  ```json
  {
    "plan": [
      {"action": "use_potion", "slot": 0, "target_id": "<optional enemy_id>"},
      {"action": "play_card", "card_id": "DAGGER_SPRAY", "upgraded": false, "enchantment": "VIGOROUS", "target_id": "<optional enemy_id>"},
      {"action": "end_turn", "force": false}
    ]
  }
  ```
- **安全步进执行器（`CombatSequenceExecutor`）四大约束**：
  1. **动态重解析**：出牌严禁依赖静态 `card_index`，按 `card_id` + `upgraded` + `enchantment` + 实时费用动态匹配实时 `can_play` 手牌并取最新 `index`；单目标 `AnyEnemy` 自动校验 `target_id` 存活。
  2. **新信息/弹窗/突变即时中断重挂起**：遇到抽牌（`draw_pile` 变动或手牌出现预期外新卡，确定性 `Cloak and Dagger` / `Blade Dance` / `Hidden Daggers` / `Fan of Knives` 衍生 `SHIV` 除外）、随机造牌、子交互弹窗（`hand_select` / `card_select` / 战斗内 `card_reward`）、敌人分裂/召唤或目标提前死亡时，立即清空剩余队列并重挂起 `COMBAT_TURN_PLAN`（`combat_advisor` 会自动补齐未溢出 10 张手牌上限的衍生 `SHIV` 步骤，并内置 `VITAL_SPARK` 技能 `Tainted` 增伤、`SANDPIT=1` 必打 `Frantic Escape` 及 `MINION_POWER` 本体清场斩杀判断）。
  3. **硬护栏防呆**：即将打出致死自损/致死 `Thorns` 牌前前置硬拦截；`end_turn`（`force: false`）若存在 100% 确定无自残全场必斩则拦截一次告警（加 `"force": true` 放行）。
  4. **合法停手直放行**：无必斩时即便仍有剩余能量或 0 费牌（如面对 `Spiny Toad` 荆棘留 `Backstab`/`Shiv` 或控 `Slumber`），`{"action": "end_turn"}` 直接放行。

---

### 2.1 `COMBAT_JIT_PRICING`（战斗残余文本 / 未知敌方状态标量定价）

当手牌经过 `semantic_sieve` 剥离原子伤害/格挡/费用/抽牌后仍有未消解残余子句，或敌人携带未登记的状态机制时触发。

Inject 载荷结构（支持 `card_scalars`、`enemy_statuses` 或单卡直写）：

```json
{
  "card_scalars": {
    "CARD_ID": {
      "dmg_delta": 0.0,
      "blk_delta": 0.0,
      "energy_delta": 0.0,
      "star_delta": 0.0,
      "self_hp_loss": 0.0,
      "utility_delta": 8.0,
      "post_card_cost_delta": 0.0,
      "post_card_dmg_proc": 0.0,
      "post_attack_blk_proc": 0.0,
      "post_lock_draw": 0.0,
      "blk_per_rem_non_atk": 0.0,
      "dmg_per_rem_card": 0.0,
      "consumes_rem_hand": 0.0,
      "context_sensitive": false,
      "residual_text": "<可选原文摘录>"
    }
  },
  "enemy_statuses": {
    "STATUS_CACHE_KEY": {
      "target_priority_delta": 0.0,
      "per_skill_enrage_dmg": 0.0,
      "per_unblocked_hit_penalty": 0.0,
      "avoid_kill_until_clear": 0.0,
      "context_sensitive": false
    }
  }
}
```

#### 允许的 13 个卡牌标量键（`COMBAT_JIT_SCALAR_KEYS`）

| 键名 | 含义 | 填写说明 |
| :--- | :--- | :--- |
| `dmg_delta` | 额外伤害修正 | 对目标（或全体，视卡描述）补充的非原子伤害值 |
| `blk_delta` | 额外格挡修正 | 残余文本提供的期望格挡值 |
| `energy_delta` | 额外净回费 | 残余文本触发的期望能量变化（负数为耗能惩罚） |
| `star_delta` | 额外净星能变化 | 摄政王 `Stars` 期望净增减 |
| `self_hp_loss` | 额外自损血量 | 残余负面掉血（正值表示失血点数） |
| `utility_delta` | 长线价值分 | 严格遵循第 3 节量纲锚点表 `[-35, +40]` |
| `post_card_cost_delta` | 出牌后后续手牌改费 | 如“本回合后续某类牌减费/加费”的触发钩子 |
| `post_card_dmg_proc` | 出牌后每次出牌追伤 | 如打出后本回合“每打 1 张牌对敌造成 X 伤” |
| `post_attack_blk_proc` | 出牌后每次攻击叠甲 | 如打出后本回合“每打 1 张攻击牌获得 X 格挡” |
| `post_lock_draw` | 出牌后禁抽牌锁 | 如“本回合无法再抽牌”置为 `1.0` |
| `blk_per_rem_non_atk` | 手牌斜率：按剩余非攻击牌数叠甲 | 如按打牌瞬间手牌中其余非攻击牌张数每张 +X 格挡 |
| `dmg_per_rem_card` | 手牌斜率：按剩余手牌数打伤 | 如按打牌瞬间其余手牌张数每张 +X 伤害 |
| `consumes_rem_hand` | 消耗全部剩余手牌标志 | 打出后会烧光/丢光其余手牌则置 `1.0`，阻止误放序列首位 |

外加可选布尔控制字段 `context_sensitive`（详见第 3.3 节）与 `residual_text`。

#### 允许的 4 个敌方状态标量键（`ENEMY_JIT_SCALAR_KEYS`）

| 键名 | 含义 |
| :--- | :--- |
| `target_priority_delta` | 集火优先级修正（正值优先击杀，如高成长/召唤者） |
| `per_skill_enrage_dmg` | 我方每打 1 张技能牌使敌人额外增加的攻击/反伤期望 |
| `per_unblocked_hit_penalty` | 我方每击中 1 段触发的反伤/荆棘/棘刺惩罚 |
| `avoid_kill_until_clear` | 暂缓击杀标志（`1.0` 表示应优先处理其余条件再击杀该目标） |

---

### 2.2 其他战斗挂起类型

| `yield_type` | 触发场景 | 合法 `inject` 载荷示例 |
| :--- | :--- | :--- |
| `POTION_STOP_LOSS` | 精英/Boss 首回合、高未格挡战损、满药水槽掉血或差 $\le 20$ 伤强杀 | `{"decision": "use", "slot": 0, "target": "<optional enemy_id>"}` 或 `{"decision": "hold"}`（`hold` 自动锁定整个当前回合，跨能量消耗不重复打断） |
| `COMBAT_GENERATED_CARD_CHOICE` | 战斗内印牌/发现三选一及抽牌堆任意检索（如 `Wish` / 药水或卡牌生成的 `in_combat` 选择框） | `{"decision": "pick", "index": 0}` 或 `{"decision": "skip"}` |
| `COMBAT_CARD_SELECT_DECISION` | 战斗内选牌弹窗（如非平凡弃牌堆捞牌 / 消耗选牌） | `{"indices": [0]}` / `{"target_card_ids": ["CARD_ID"]}` / `{"decision": "confirm"}` |
| `COMBAT_HAND_SELECT_DECISION` | 战斗内手牌多选/高价值单选竞权（如 $\ge 2$ 张非基础功能牌竞争保留/放牌堆顶或 `Nightmare`/`Nightmare+` 复制选牌） | `{"indices": [0]}` / `{"target_card_ids": ["CARD_ID"]}` / `{"decision": "confirm"}` |
| `ACT_TRANSITION` | 同局跨越幕数进入新幕（`cur_act > last_acknowledged_act`，未加 `--no-act-yield`） | `{"decision": "ack", "act_note": "<可选一句话幕间策略备忘>"}` 或 `{"decision": "continue"}` |
| `LOSS_RECAP_SUMMARY` | 战败进入 `game_over (hp == 0)` 等待 AI 总结因果复盘（通关局绝不触发） | `{"model": "<实际模型版本>", "reflection": "<不超过 300 字的单行因果结论>"}` 或 `{"decision": "skip", "model": "<实际模型版本>"}` |
| `USER_OUT_OF_COMBAT` | `--mode combat_only` 下处于局外界面（仅 `rewards` 自动拾金币，不点选牌/proceed/地图/商店/事件/菜单） | 用户直接在游戏客户端完成局外操作后重新运行 `step --mode combat_only`，或注入 `{"decision": "resume"}` |
| `RUN_SETUP_PROMPT` | 启动配置挂起（不带 `--mode` 的冷启动或 `--ask-setup`），要求 AI 以单选提问向用户确认运行模式、游戏内模式、角色与进阶（**仅列出当前存档已解锁项**） | `{"run_mode": "coach\|full_auto\|co_pilot\|combat_only\|ooc_only", "game_mode": "standard", "combat_mode": "smart", "character": "<已解锁角色>", "ascension": "MAX", "model": "<实际模型版本>"}` |
| `USER_IN_COMBAT` | `--mode ooc_only` 下处于战斗或战斗内弹窗（脚本零战斗操作，等玩家手动打完） | 玩家打完战斗后重新运行 `step --mode ooc_only`，或注入 `{"decision": "resume"}` |

### 2.3 `OUT_OF_COMBAT_DECISION`（全 14 类局外、弹窗与菜单屏幕）

| `screen_type` | `state_context` 核心字段 | 合法 `inject` 载荷格式 |
| :--- | :--- | :--- |
| `rewards` | 仅当 Coach 模式下药水栏已满（或持 `Belt Buckle` 且 0 药水）且场上存在药水掉落时挂起（`decision_focus: "potion_replacement"`）；遗物、金币与空位药水均由脚本严格按「**先遗物 → 再金币 → 空位药水**」自动拾取 | `{"action": "replace_potion", "discard_slot": 0, "index": 0}` / `{"action": "skip_potion"}` |
| `card_reward` | `cards`, `can_skip`, `can_reroll`, `can_sacrifice`, `deck_profile`, `route_context`（含 `upcoming_pool_profile`）, `actuarial_advisory` | `{"decision": "pick", "index": 0}` / `{"decision": "skip"}` / `{"decision": "reroll"}` / `{"decision": "sacrifice"}` |
| `shop` | `shop_manifest`（金库、全商品与价格、前方路线/`upcoming_pool_profile` 与精算提示） | `{"shop_plan": [{"action": "use_potion", "slot": 0}, {"action": "buy_relic", "index": 0}, {"action": "remove_card", "index": 8, "target_card_id": "CLUMSY"}, {"action": "buy_potion", "index": 5, "replace_slot": 0}, {"action": "leave_shop"}]}` |
| `fake_merchant` | 特供商品列表与价格 | `{"index": 0}` / `{"action": "use_potion", "slot": 0}` / `{"decision": "leave_shop"}` |
| `rest_site` | 营火选项、`upgrade_candidates`、`deck_profile`、`route_context`（含 `upcoming_pool_profile`）, `actuarial_advisory` | `{"decision": "rest"}` / `{"decision": "smith", "target_card_id": "CARD_ID"}` / `{"decision": "cook", "target_card_ids": ["CARD_A", "CARD_B"]}` / `{"decision": "dig\|lift\|kindle\|clone\|hatch\|evolve\|restore\|proceed"}` / `{"option_index": 0}` |
| `map` | `boss`, `upcoming_pool_profile`（本幕弱/强池阶段与剩余精英条件概率）, `route_outlook`（各分支 `option_idx`、`elites_min`/`shops`/`rest_sites` 与飞靴消耗） | `{"node_index": 0}`（对应 `route_outlook[*].option_idx`，`required_response_schema.options` 会列出所有可选 `node_index`） |
| `event` | `event_id`, `title`, `description`, `options`, `deck_profile`, `route_context`（含 `upcoming_pool_profile`）, `actuarial_advisory` | `{"option_index": 0, "target_card_ids": ["<可选后续多选卡牌 ID>"]}` |
| `bundle_select` | 卡包选项列表、`deck_profile` | `{"bundle_index": 0}` |
| `card_select` | `prompt`, `screen_mode`, `target_count`, `is_up_to`, 候选牌池 | `{"target_card_ids": ["CARD_ID"]}` / `{"indices": [0]}` / `{"indices": []}`（早停跳过）/ `{"decision": "confirm"}` |
| `hand_select` | `prompt`, `min_select`, `max_select`, 候选手牌池 | `{"indices": [0]}` / `{"indices": []}` / `{"decision": "confirm"}` |
| `relic_select` | 遗物候选列表、`deck_profile` | `{"relic_index": 0}` 或 `{"decision": "skip"}` |
| `crystal_sphere` | `clickable_cells`, `grid_width`, `grid_height`, `can_proceed` | `{"action": "crystal_sphere_click_cell", "x": 2, "y": 2}` 或 `{"action": "crystal_sphere_proceed"}` |
| `popup` | 通用确认弹窗（如放弃/退出二次确认） | `{"decision": "yes"}` / `{"decision": "no"}` |
| `menu` | `options`（如 `start_new_run`, `continue`, `quit`），含 `default_rules` | `{"decision": "start_run", "character": "RANDOM_CHARACTER \| IRONCLAD \| SILENT \| DEFECT \| REGENT \| NECROBINDER \| FOOL", "game_mode": "standard", "ascension": "MAX", "model": "<实际模型版本>"}` 或 `{"decision": "continue", "model": "<实际模型版本>"}` 或 `{"decision": "quit"}` |

> **商店购物篮说明**：`shop_plan` 支持在单次 `inject` 中串联遗物、卡牌、药水（含 `replace_slot` 替换）、`remove_card`（自动完成后续 `card_select` 勾选并确认）与 `leave_shop`，脚本本地按队列逐步执行并跳过因预算不足或售罄失效的步骤。
>
> **分位数风险闸门与 Set-Attention 联动上限头（`actuarial_advisory.risk_gate`，可选实验能力）**：非战斗 ML 权重包（`risk_gate` / `synergy_head` / `draft_ranker` / `ancient_ranker` / `advantage_head`）当前未随仓库保留，默认软降级省略对应字段；仅当外部显式挂载兼容的 `v0.115.0` 权重并开启开关时，`actuarial_advisory.risk_gate` 才会附带：
> 1. **Layer-1 分位数风险闸门**：`room_risks`（普通/精英/Boss 的 P50、Conformal 校准 P90 掉血与致死概率）及全场景反事实风险（卡选、营火、商店买牌/买遗物/删牌）。
> 2. **Layer-2 Set-Attention 联动上限头（`synergy_head`）**：在安全池内为候选补充 `delta_upside_p80`、`delta_next_act_prob`、`delta_upside_score` 与 `play_for_future_top_pick`。
>
> 宏观决策遵循三层解耦「**先过 P90 安全红线、再在安全池内按构筑上限拍板**」原则；若 `crisis_mode == true`（全员超红线），优先选 `min_p90_risk_option` 或立即回血/避精英保命。版本漂移或缺失对应权重包时自动软降级省略。

---

### 2.4 `ACT_TRANSITION` 与 `LOSS_RECAP_SUMMARY` 专项 Schema 说明

- **`ACT_TRANSITION`**（`screen_type: "act_transition"`）：
  - `state_context` 携带：`from_act`、`to_act`、`act_digest`（`act`, `end_hp`, `max_hp`, `gold`, `deck_size`, `key_cards`, `highlights`）、完整 `act_digests`、`decision_journal`、`deck_profile` 与 `compaction_recommended: true`；
  - `inject` 响应后脚本将 `last_acknowledged_act` 更新为 `to_act`（并将 `act_note` 记入上一幕 `act_digest.agent_note`），跨进程同幕不再重复触发；**从第 2/3 幕中途接管存档时会自动初始化为当前幕数，绝不误触发**。
- **`LOSS_RECAP_SUMMARY`**（`screen_type: "game_over"`，仅战败触发）：
  - `state_context` 携带：《败局因果案卷》含 `act`、`floor`、`character`、`seed`、`killer`、`death_cause`、`ancient_choice`、`picked_cards`、`act_digests`、`decision_journal`、`deck_profile`、`model_version`、`max_reflection_chars: 300`；
  - `inject` 提交 `{"model": "<实际模型版本>", "reflection": "..."}` 后，脚本会折叠空白换行并硬截断至 $\le 300$ 字，将 `- **游戏版本**：...`、`- **模型版本**：...` 与 `- **AI 复盘结论**：...` 写入 `recap_batch_<N>.md` 并清理本局缓存；随后（非 `--mode combat_only` 模式下）自动按阶段点击离开 `game_over` 返回主菜单；**通关局也会写入 `- **游戏版本**：...` 与 `- **模型版本**：...`，随后自动返回主菜单并直接返回 `RUN_COMPLETE`，绝不写入任何战败复盘字段**（`--mode combat_only` 保持局外零操作边界，不自动点击离开结算页）。

---

## 3. 战斗标量与算子系数硬性量纲锚点（Reference Anchors）

为确保 AI 注入的标量与本地 Beam Search（`score = net_hp_gain * 100 + lethal + ...`）尺度严格匹配，所有 `COMBAT_JIT_PRICING` 数值必须遵守以下量纲规范：

### 3.1 `utility_delta` 标准范围与锚点：`[-35, +40]`

Beam Search 的 `utility_delta` 直接按同量级加入策略期望分；切勿填写 `100` 或 `1000` 这类会淹没生死线（`unblocked_dmg` 权重约 `100/HP`）的数值。

| 机制原型 | 推荐 `utility_delta` | 备注 |
| :--- | :---: | :--- |
| 抽 1 张牌（额外过牌收益） | **`+8.0`** | 已被原子 `atomic.draw` 捕获的纯抽牌勿重复加分；仅对条件触发或残余抽牌填写 |
| 本场永久 `+1 力量` / `+1 敏捷`（或等效持久战力） | **`+9.0`** | 按剩余战斗回合折现，多段卡组/持久战可上浮至 `+12` |
| 定向 `Exhaust` 消耗 1 张废牌 / `Status` / `Curse` | **`+6.0`** | 净化牌库循环、提升后续回合抽牌质量 |
| 优质长线能力 / 残余正面引擎启动 | `+14.0 ~ +28.0` | 上限 `+40.0` 仅用于极高持久战价值且无副作用的核心启动效果 |
| 往牌堆塞入 1 张废牌 / `Status` 或显著后续负面副作用 | `-8.0 ~ -18.0` | 自损血可直接填 `self_hp_loss > 0`；污染循环负面下限 `-35.0` |

### 3.2 顺序钩子与手牌斜率（Order Hooks & Hand Slopes）

- **先后手顺序敏感效果**：凡是“先打本牌、后打其他牌收益递增”的卡牌（如使后续指定类别牌减费、后续每张牌追伤、后续每次攻击叠甲），必须填写 `post_card_cost_delta`、`post_card_dmg_proc` 或 `post_attack_blk_proc`，使 Beam Search 自动将其排在序列前置位。
- **反序清手牌敏感效果**：凡是“依赖手牌剩余数量结算”或“会清空剩余手牌”的卡牌，必须填写 `blk_per_rem_non_atk`、`dmg_per_rem_card` 或 `consumes_rem_hand: 1.0`，使 Beam Search 自动先打完有用手牌再结算。
- **禁抽锁**：类似打出后封锁本回合后续抽牌的效果，置 `post_lock_draw: 1.0`，确保抽牌动作排在其前面。

### 3.3 `context_sensitive` 缓存粒度控制

- **`context_sensitive: false`**（静态通用效果，如固定条件增益或固定负面）：写入静态标量缓存，同 `seed` 下整个对局复用，不再重复挂起。
- **`context_sensitive: true`**（强依赖当前战局状态）：绑定 `"{card_id}::{text_hash}::{state_bucket}"`（其中 `state_bucket` 为 6 维战斗状态分桶，**不含 `round_num`**；仅 `POTION_STOP_LOSS` 注入的 `"hold"` 会按整回合 `str(round_num)` 锁定），避免在无关战局分桶中误命中过期数值。

---

## 4. 《杀戮尖塔 2》（STS2）核心机制真值备忘

严格区分二代实机机制（仅包含 STS2 原生机制与当前版本实装规则）：

1. **`Poison` vs `Doom` 结算时机**：
   - **`Poison`** 在敌方回合**开始时、敌人出手之前**结算且无视格挡，可用于当回合抢先斩杀免伤；
   - **普通 `Doom`**：仅在敌方回合**结束时、敌人攻击之后**触发处决判定（因此若敌人 `unblocked > 0`，`Doom` 无法替你挡掉本回合敌人的攻击；仅少数直接按阈值立即结算的效果如 `End of Days` 除外）。
2. **`Stars`（星能 — Regent）**：
   - 星能在回合结束时**跨回合保留**，不会随回合清零；若牌堆尚有高费星能大招而当前回合无致死威胁，应保留 `Stars` 而非用低效星能牌挥霍。
3. **`Osty`（骨宠 — Necrobinder）**：
   - 存活的 `Osty`（总护盾池 = `osty.hp + osty.block`）在敌人攻击时**优先替本体承伤**；除非本回合确定斩杀，勿随意用自爆骨宠的技能白白牺牲高血量 `Osty`（Beam Search 回合末按 `osty_hp * 1.2` 计提资产留存分）。
4. **`Sly` 机制与战斗手牌弹窗**：
   - 带有 `Sly` 的牌在被弃置时可免费打出效果；战斗内遇到 `Discard` 弃牌弹窗时应优先弃置 `Sly` 牌。
5. **充能球（Orbs — Defect）与 `Evoke`**：
   - 支持 `Lightning`、`Frost`、`Dark`（注意读取真实蓄力值 `evoke_val`）、`Plasma` 与 **`Glass`**（玻璃球）；满槽强行 `Channel` 会触发最前方充能球的 `Evoke`，需谨慎防误挤高蓄力 `Dark` 球。
6. **核心附魔（Enchantments）真值**：
   - **`Instinct`**（如 `Tri-Boomerang` 事件）：使被附魔攻击牌的伤害翻倍；优先投喂高单张基础伤害或多段攻击牌；
   - **`Goopy`**（`Pael's Claw`）：使 `Defend` 获得 `Exhaust` 并跨战斗永久每次打出成长 `+1 Block`；若高耗竭但缺常规防牌须警惕后续防守崩盘；
   - **`Spiral`**（`Spiraling Whirlpool`）：赋予 `Strike` 或 `Defend` **`Replay 1`**（整张牌结算 2 次，即 `replay_mult = 2`）；
   - **`Slither`**：抽到时费用在 `0~3` 间随机，严禁给 `0~1` 费牌附魔，优先 `3` 费大牌；
   - **`Souls_Power`**（`Grave of the Forgotten`）：移除非能力牌的 `Exhaust`。
7. **`Tinker Time` 事件与自定义牌 `Mad Science` 选项真名**：
   - **第一步基底类型**：攻击 `Weapon` / 技能 `Protector` / 能力 `Gadget`；
   - **第二步词条 Rider**：
     - 攻击系：`Violence`（额外多打 2 次 / 共 3 段）、`Sapping`（附带 `Weak` 与 `Vulnerable`）、`Choking`（本回合每打牌敌人失 6 HP）；
     - 技能系：`Wisdom`（`Draw 3`）、`Energized`（回 `2 Energy`）、`Chaos`（随机印牌）；
     - 能力系：`Expertise`（加 `Strength` 与 `Dexterity`）、`Curious`（`Powers` 费用 `-1`）、`Improvement`（回合末随机升级 1 张手牌）。
8. **选卡早停护栏（`up to K` / `any number`）**：
   - 在变形/融合/附魔/删牌等多选界面，选完 `target_card_ids` 满足 `can_confirm == true` 时立即停止并发送 `{"decision": "confirm"}`（若无可选项需跳过则传 `{"indices": []}`）。
9. **The Fool（愚者，自 `v0.113.0` 引入、当前基线 `v0.115.0`）核心机制**：
   - **`Arrow`（箭矢）与 `Aim`（瞄准）**：箭矢牌消耗可用的 `arrows` 弹药（`Quiver` / `Nock` / `Lullaby` 等补充弹药）；`Aim` 层数会强化下一张打出的箭矢牌伤害；
   - **`Impaled`（穿刺）**：敌人身上的 `Impaled` 在受到来自 `Shot` / `Arrow` 的命中时触发增伤或翻倍联动，且受到敌人被命中 3 次后脱落（`Dislodged`）；
   - **`Melody`（旋律：`Wah` / `Cho` / `Ki`）**：通过 `Wah`、`Cho`、`Ki` 牌激活与切换音律状态，触发对应音律共鸣（如 `Harmonic Shield`、`Melodic Shot`、`Steady Cadence`、`Wah Cho` / `Cho Ki` 等）；
   - **`Bound` 约束与战中抽牌堆选卡**：携带 `Bound` 关键词的牌存在同回合出牌顺序/条件约束；同名牌同时存在时 `play_card` 默认优先未带 `Bound` 的副本，并支持通过 `"bound"` / `"hand_index"` 精确指定目标手牌；`Ki Chant` 等检视抽牌堆顶选卡效果会触发战斗内 `card_select` 子交互重挂起。
10. **`BURROWED`（掘地潜行，如 Act 2 `Tunneler`）**：
   - 敌人格挡在回合初不衰减，但**击破其全部格挡（含伤害恰好将格挡归零）立即触发眩晕**并取消本回合攻击；高伤回合优先寻找破盾眩晕线路，而非盲目全防吃伤。
11. **`Delicate Frond` 药水槽管理与 `Fruit Juice` 饮用规则**：
   - 持有 `Delicate Frond` 时，优先保留高价值保命或大额减伤药水（如 `Fairy in a Bottle`、`Ambergris`、`Ghost in a Jar`），勿为腾空药水槽而随意饮用或丢弃；`Fruit Juice` 在二代仍占据药水槽，拾取后应在局外安全时段第一时间饮用以永久增加最大生命值并释放药水槽。
12. **原生遭遇池抽袋（GrabBag）与下回合意图分布模型**：
   - **分幕弱怪场次与无放回抽袋**：`Overgrowth` / `Underdocks` 前 `3` 场普通战为弱怪池，`Hive` / `Glory` 前 `2` 场为弱怪池，`Blitz` 模式固定为 `1` 场；弱怪、强怪与每幕 `3` 名精英均采用无放回抽袋 + `EncounterTag` 相邻避重（因此打过 `2` 名不同精英后，第 `3` 名精英可 `100%` 确定，直到抽空重洗）。
   - **`next_turn_forecast` 条件分支**：含 `conditional_alternatives` 的敌人代表其下回合招式依赖血量阶段、苏醒或队友存活变化，需结合本回合出牌后果一并评估。
   - **版本更新对策**：若 `upcoming_pool_profile.model_warnings` 提示 `build_id` 漂移或存在未建档新遭遇，应先核查 `sts2.dll` 与 `/api/v1/wiki` 再调整构筑优先级。

---

## 5. 人类主教练请示规范（Coach Escalation Protocol）

本引擎支持五档运行模式（`--mode`）：

- **`full_auto`**：`escalation_hint.should_consider_asking_user` 恒为 `false`，Agent 全权裁决不打断用户。
- **`coach`**（默认推荐）：日常战斗标量与普通选牌/小商店由 Agent 直接注入推进；仅当命中以下高方差局面时，`escalation_hint.should_consider_asking_user == true`：
  1. **先古遗物选择（Ancient Relic Choice）**；
  2. **高风险/重度改写卡组事件**（单次掉血 $\ge 15$、扣百分比/半血、变形/全牌升级/融合/删牌，或 `Pael's Claw` / `Tanx's Claws` / `The Gambit` / `Amalgamator` / `Sea Glass` / `Touch of Orobas`）；
  3. **`Tinker Time` 自定义造卡**；
  4. **高预算商店**（`gold >= 200`）；
  5. **多牌卡组重塑选牌弹窗**（`transform/combine/fuse` 且目标数 $\ge 2$ 或 `is_up_to`）。
- **`co_pilot`**：所有局外构筑节点一律置 `should_consider_asking_user: true`，由用户亲自把关流派。
- **`combat_only`**（仅战斗模式）：用户直接在游戏客户端负责所有局外操作（主菜单、地图路径、战后选牌/遗物/药水/离开按钮、营火、商店、事件、宝箱与结算回主菜单）；脚本**仅在战后 `rewards` 自动拾取纯金币**，其余局外界面零操作、静默不插嘴建议（`USER_OUT_OF_COMBAT`），仅接管战斗回合与战斗内弹窗（`hand_select` / 战斗内 `card_reward` / 战斗内 `card_select`）。另有独立常驻命令 `python3 autoplay.py watch` 可在后台持续自动打完每场战斗。
- **`ooc_only`**（仅局外模式，与 `combat_only` 相反）：用户直接在游戏客户端手打所有战斗（包括 `monster`/`elite`/`boss`、`hand_select`、战斗内 `card_reward`/`card_select`），脚本零战斗操作并挂起 `USER_IN_COMBAT`（或 `--wait-combat -1` 轮询等待）；AI 与脚本接管全部局外构筑与路线决策（或用 `python3 autoplay.py watch-ooc` 常驻自动托管局外）。

### 5.0 启动单选提问与存档解锁门禁（`RUN_SETUP_PROMPT`）

- 收到 `yield_type == "RUN_SETUP_PROMPT"`（或 `menu` 的 `unlocked_capabilities`）时，AI **必须通过单选表单/单选提问**让用户依次选择：**1) 运行模式（`run_mode`）**、**2) 游戏内模式（玩法 `game_mode` + 战斗 `combat_mode`）**、**3) 角色（`character`）**、**4) 进阶（`ascension`）**。
- **严格按当前存档解锁状态过滤**：只能列出 `unlocked_capabilities` 中的已解锁玩法模式、已解锁角色与已解锁进阶上限；未解锁的玩法模式或未满足全角色解锁条件时的 `RANDOM_CHARACTER` **严禁出现在单选提示中**。

### 5.1 触发提问门槛与“3 秒决策简报”模板

当 `escalation_hint.should_consider_asking_user == true`（且两套备选方案预期收益差距 $< 10\%$ 或将永久锁定当前职业流派方向）时，Agent **应暂停 `inject` 并向用户输出精简的 3 秒决策简报**：

```markdown
**[Coach 请示 | F<floor> <screen_type>]** <一针见血的触发原因>
- **当前局势**：HP `<hp>/<max_hp>` | 金币 `<gold>` | 路线风险 `<route_outlook / actuarial_advisory>`
- **方案 A（推荐）**：`<具体选项/购物篮>` — 收益：`<核心联动/数值提升>`；代价：`<掉血/花钱/负协同>`
- **方案 B（稳妥备选）**：`<备选方案>` — 收益：`<容错/保留金币>`
请回复选 **A** / **B**（或直接指定索引），收到后我将立即 `inject` 并继续巡航。
```

---

## 6. 分幕上下文管理规范（Subagent-per-Act / Context Compaction）

每幕跨层交互可能产生十余次挂起与推演细节。为防止长对话上下文膨胀导致注意力稀释，遵循以下分幕收口流转：

1. **幕间瘦身触发点**：收到 `yield_type == "ACT_TRANSITION"` 时，主 Agent 读取 `act_digest`（上幕结余 HP/金币/卡组核心组件与关键战损/博弈高光 `decision_journal`），结合新幕挑战（例如第 2 幕多怪 AoE 压力 vs 第 3 幕 Boss 终局爆发需求）凝练一句 **30~60 字幕间策略备忘**作为 `act_note`。
2. **跨平台交接胶囊与子代理接力（Subagent-per-Act）**：
   - 注入 `python3 autoplay.py inject --payload '{"decision": "ack", "act_note": "..."}' --no-continue` 后，脚本会生成精简 `handoff_summary` 并更新运行时文件 `.sts2_act_handoff.md`（`.gitignore` 忽略，幕间自动生成；也可随时执行 `python3 autoplay.py status --handoff` 获取）；
   - 如当前宿主支持子代理（omp / Claude Code / Codex / Antigravity），推荐主对话只做跨幕总控，直接把 `handoff_summary`（或 `.sts2_act_handoff.md`）交给一个全新子代理接管下一幕，做到每幕上下文零残留；
   - 若在单会话内继续，建议同步触发宿主压缩（如 `/compact` 或 `new_context`），压缩后执行 `python3 autoplay.py status --handoff` 即可零损失恢复全局构筑锚点。
---

## 7. 游玩铁律与复盘写作规范（Playing Rules & Recap Standard）

1. **开新局默认规则（优先尊重用户单选配置；无指定且已全解锁时默认随机角色 + 最高进阶）**：
   - 启动配置优先采纳用户在 `RUN_SETUP_PROMPT` 中选定的运行模式、游戏内模式、角色与进阶；若未指定且当前存档已解锁 `RANDOM_CHARACTER`，则默认 `RANDOM_CHARACTER` + 当前最高已解锁进阶（现已支持通过 `STS2_MCP` 直接在选人界面同步设置单人进阶；注意 `/api/v1/profile` 中 `RANDOM_CHARACTER` 的 `max_ascension` 可能显示为 `0`，开局后应按实际抽中职业的 `max_ascension_by_character` 核对）。
2. **复盘与日志必须记录运行模式、游戏内模式、进阶、游戏版本与模型版本**：
   - 脚手架自动将 `- **运行模式**：...`、`- **游戏内模式**：...`、`- **进阶**：...`、`- **游戏版本**：...` 与 `- **模型版本**：...` 写入 `logs/log_batch_<N>.log` 与 `recap_batch_<N>.md`（通关局与战败局均记录）；必须由当前实际运行模型如实声明模型版本。
3. **版本变更核查与实机 Bug 交接闭环**：
   - 开局或读取状态时若发现 `build_id` 与基线版本不一致，第一时间提示用户游戏已更新，并先通过 `/api/v1/wiki` 核查变动词条；
   - 跑游戏期间若发现**无限循环（重复状态/无效动作连续 $\ge 30$ 次）**、**数据读取出错**或**游戏/脚本卡死**，**立即暂停**并按 4 要素模版（**环境指纹 / 现场定位 / 异常现场 / 日志指针**）写入 `handover.md` 后通知用户处理；
   - 若在实跑中发现**非熔断性的脚本或 Mod Bug**（如算牌器估值/排序错误、伪斩杀误判、误中断、接口字段缺失等未阻断对局推进的问题），同样按上述 4 要素模版（注明 `[非熔断]`）记入 `handover.md`，并在**本局跑完后向用户汇总反馈**；
   - 后续修复交接文档中的 Bug 且测试、审查均通过后，**清理 `handover.md` 对应记录并执行 `git commit` 提交**（若改过 `mod/STS2_MCP/`，须先跑 `./scripts/deploy_mod.sh` 并提醒用户重启游戏）。
4. **战败 300 字因果复盘三段式硬结构**：
   收到 `yield_type == "LOSS_RECAP_SUMMARY"` 时，Agent 必须基于《败局因果案卷》中的 `killer`、`act_digests`、`decision_journal` 与 `deck_profile` 撰写一针见血的**单行纯文本因果总结**（`<= 300` 字符，严禁换行与空洞套话，严禁混入任何一代非原生词条）：
   - **直接死因**：点明第几幕第几层被何名敌人（或负面机制）击杀及当时残血局面；
   - **关键败笔**：追溯 `decision_journal` 与 `act_digests` 中的决定性失误（例如道中重度战损留药未喝、低血营火贪敲未回血、过度抓低效进攻牌导致防御曲线断裂，或古神/事件高风险代价未对冲）；
   - **可落地的改进对策**：给出下一局面对类似局面时具体可执行的构筑或资源门槛调整建议。
5. **示例风格**（不超过 300 字）：
   `F16 Boss Vantom -18HP 斩杀致败。根因是 F5 精英 Byrdonis 满手牌强贪未喝 Skill Potion 白丢 22HP 导致后续节奏崩盘，且 F4 半血营火贪敲未回血、牌库过牌与格挡密度不足。下次精英高伤回合直接止损用牌/药水保血，并优先补防与稳定过牌。`

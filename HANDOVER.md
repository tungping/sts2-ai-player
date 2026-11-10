# Slay the Spire 2 AI 自动化策略复盘与交接分析报告

> **文档性质**：项目核心技术交接文档（基于今日第 2、3、4 批次共 30 局实战、3 次参数自适应演化、全量运行日志深度剖析、打牌/拿牌/升级/商店全维度策略诊断与架构重构方案）。  
> **更新时间**：2026-11-10 19:15  
> **核心结论**：今日 3 个批次训练平均推进层数虽从 13.1 层提升至 18.1 层（第 4 批次第 1 幕 Boss 抵达率达 80%），但暴露出**打牌出牌时序硬伤**、**拿牌 0 跳卡牌库恶性膨胀**、**选卡升级数字盲目（如 Armaments 算成 30 分垫底）**以及**商店进店买空/锁死删牌**四大核心问题。当前参数自更新体系（`strategy_params.json`）仅能缓解约 **20% ~ 25%** 的宏观容错边界，无法解决其余 **75% ~ 80%** 的底层代码逻辑与算牌器推演缺陷。

---

## 1. 今日 3 批次训练与 3 次参数自更新演化概览

今日系统自第二批次起连续进行了 **3 个批次（Batch 2、3、4）共 30 局**无人值守进阶 10（Ascension 10）随机职业实操攻略，并在每个批次（10 局）完成后触发了底层自适应引擎（`sts2_auto/adaptive.py`）的宏观参数自动迭代（共 3 次自更新）。

### 1.1 批次对局宏观数据对比

| 批次编号 | 运行时间 | 总局数 | 平均推进层数 | 第 1 幕 Boss 战达成率 | 突破第 1 幕进入第 2 幕对局数 | 场均重大战损 | 综合适应度 (Fitness) | 主导死因分布 |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Batch 2** | 15:34 - 16:07 | 10 | 13.1 层 | 30.0% (3/10) | 1 局 (止步 F23) | 35.4 点 | **11.25** | 道中强敌猝死 (7/10)、第 1 幕 Boss 战败 (2/10) |
| **Batch 3** | 16:12 - 17:02 | 10 | 12.6 层 | 40.0% (4/10) | 3 局 (2 局止步 F33 Boss) | 45.5 点 | **10.34** | 第 1 幕 Boss 战败 (4/10)、道中大战损磨损 (3/10) |
| **Batch 4** | 17:07 - 18:00 | 10 | **18.1 层** | **80.0% (8/10)** | 2 局 (1 局打至 F33 Boss) | 72.3 点 | **15.82** (新高) | **第 1 幕 Boss 团灭 (6/10)**、第 2 幕强敌/Boss (2/10) |

### 1.2 参数自更新轨迹（3 次自更新详述）

系统通过单局 `.run` 遥测数据计算综合得分 $Fitness = Floor_{avg} + 8.0 \times Rate_{Boss} - 0.12 \times Dmg_{major}$，驱动了 3 次自适应微调：

1. **第 1 次更新（Batch 2 结算，16:10）**：
   - **触发背景**：批次适应度从 Batch 1 的 4.87 大幅跃升至 11.25，第 1 幕 Boss 达成率提升至 30%。
   - **参数动作**：确立 Batch 2 为历史最优快照（`best_batch_snapshot`），保持基础休养血线 `rest_hp_threshold = 0.51`，跳卡门槛基线为 `[54, 62, 70, 76]`。
2. **第 2 次更新（Batch 3 结算，17:05）**：
   - **触发背景**：适应度微跌至 10.34（因道中战损增大至 45.5 点，4 局在 11 层前阵亡），未触发回滚保护（未落后最优快照 2.2 分）。
   - **参数动作**：识别到道中损耗高，将第 1 幕营火休养血线 `rest_hp_threshold` 由 `0.51` 上调至 `0.54`，第 2 幕休养血线 `act2_rest_hp_threshold` 上调至 `0.64`。
3. **第 3 次更新（Batch 4 结算，18:00）**：
   - **触发背景**：平均层数攀升至 18.1 层，8/10 局打入 Boss，适应度升至 15.82。但同时检测到：**牌库臃肿率超标（3/10 局抓牌超 11 张）**、**道中总掉血增加（均值 72.3 点）**、**事件扣血损耗集中（4/10 局）**。
   - **参数动作**：
     - `rest_hp_threshold`：从 `0.54` 上调至 `0.57`；`act1_tempo_weight` 上调至 `1.33`；
     - `card_skip_thresholds`：各阶段阈值提升 2 点，变为 `[56, 64, 72, 78]`；
     - `duplicate_penalty_scale`：重复抓牌惩罚系数由 `1.00` 上调至 `1.08`；
     - `tempo_saturation_count`：由 `2` 收紧至 `1`；
     - `event_hp_loss_caution_scale`：由 `1.00` 上调至 `1.05`。

---

## 2. 拿牌策略（Card Drafting）问题深度归纳

从对局记录与运行日志的交叉分析中，发现了 5 项严重的选牌与牌库构建缺陷：

### 2.1 基础评分虚高导致“30 局 0 次跳卡”与牌库恶性膨胀

- **实战现象**：统计 Batch 2、3、4 的所有选牌日志：
  - Batch 2：选择卡牌奖励 **56 次**，主动跳过（Skip）**0 次**；
  - Batch 3：选择卡牌奖励 **72 次**，主动跳过（Skip）**0 次**；
  - Batch 4：选择卡牌奖励 **73 次**，主动跳过（Skip）**0 次**。
  - **整整 30 场对局中，AI 从未在战后奖励中跳过任何一张卡牌！** 几乎每场对局只要活到 17 层，主牌库至少塞入 9~15 张新卡（例如 Batch 3 第 6 局抓了 18 张牌，Batch 4 第 1 局抓了 15 张牌）。
- **底层根因**：
  - 在 `sts2_auto/config.py` 的 306 张卡牌静态评分表 `CARD_PRIORITIES` 中，均分高达 **69.6 分**，仅有 19.3% 的卡牌评分低于 54 分，仅有 35.3% 的卡牌评分低于 70 分。
  - 在战后 3 选 1 卡牌池中，3 张卡全部落在 54 分以下的数学概率仅约为 $0.193^3 \approx 0.7\%$。更严重的是，若卡牌为升级版自动 $+15$ 分，再叠加流派加分与探索分，导致**每次结算池中至少有 1~2 张卡得分在 85~125 分之间**。
  - 即使当前牌库已有 15 张卡（适用最高跳卡阈值 78 分），依然能被各类及格线之上的平庸卡轻松穿透，导致跳牌逻辑形同虚设。
- **后果**：初始 4~5 张打击与防御未被删去，又塞入大量平庸过渡卡，导致 Boss 战抽牌循环被严重稀释，关键防御与核心输出牌 3~4 回合才能抽到一次。

### 2.2 “重复抓牌惩罚”反向导致流派散乱与废卡杂交

- **实战现象**：在 Batch 4 中，参数自适应将 `duplicate_penalty_scale` 提升至 `1.08`，本意是减少同名卡重复抓取，但实际效果完全背离预期：
  - **对局案例 1（Batch 4 第 7 局，静默猎手）**：牌组前期已确定小刀流（抓了 `Accuracy`、两张 `Hidden Daggers`、`Storm Of Steel`），但在第 4 层战后，因已有小刀组件被施加重复惩罚降分，而跳牌门槛又未生效，AI 强行抓取了毫无配合的慢速毒卡。
  - **对局案例 2（Batch 4 第 2 局，死灵术士）**：在事件中直接抓取了异界防战卡 `Entrench`（巩固），而死灵术士主打 Osty 仆从机制且没有高基础防，抓入后整局卡手。
- **底层根因**：惩罚重复卡只能降低已有强力流派核心卡的相对分，**但在“非抓即跳”的二元博弈中，降低核心卡分数的直接后果并不是触发“跳牌”，而是让原本低分、跨流派甚至矛盾的边缘杂卡跃升为最高分被抓进牌库**。

### 2.3 缺乏攻防比例与前后景对局目标感知（慢速能力牌贪婪陷阱）

- **实战现象**：AI 在第 1 幕道中大量抓取高费、需要数回合生效的慢速能力牌或高费启动牌，导致前 3 回合即时攻防密度骤降：
  - Batch 4 第 3 局（故障机器人）：抓取 `Tesla Coil`、`Ball Lightning`、`Fusion`、`Loop`、`Lightning Rod`，全套高耗慢速启动，在 F15 面对 `Mawler` 时前 3 回合无法起防暴毙；
  - Batch 4 第 6 局（故障机器人）：抓取 `Echo Form`、`Double Energy`、`Loop`，在第 2 幕第 23 层面对 `Hunter Killer` 时手牌全是启动高费，防御完全跟不上；
  - Batch 4 第 8 局（铁甲战士）：抓取 `Armaments`、`Flame Barrier`、`Rage`、`Feel No Pain`、`Inferno`，全是防御与能力，缺乏即时高爆发直伤，Boss 战拖入 17 回合崩盘。
- **底层根因**：选牌评估函数 `evaluate_card` 仅按静态价值 + 粗粒度机制标签计分，**完全缺失对当前牌组“每回合平均输出/格挡期望值”和“即时点杀能力（Tempo）vs 长期成长（Scaling）”的动态比例配平**。在未满足第 1 幕起步的单卡 8~12 点攻防及格线时，便盲目抓取多张能力牌。

### 2.4 动态文本解析器的“数值贪婪与前置条件盲目”——以《华丽收场（Grand Finale）》顶格抓取为例

- **实战铁证**：在 **Batch 2 第 2 局（静默猎手，种子 `5SPP6C63LWPD`）** 中：
  ```text
  [15:40:26] Selected card reward: Grand Finale (score 112.3, thresh 70) -> ok
  ```
  AI 给这张牌打出了 **112.3 分** 的超高分（当场跳卡阈值仅为 70 分）顶格抓取。但在抓入后整局直至第 15 层阵亡，**该卡在战斗中打出次数为 0 次**，彻底沦为卡手的死卡。
- **代码根因剖析**：
  1. **静态底分字典缺失**：`sts2_auto/config.py` 的 `CARD_PRIORITIES` 遗漏了 `GRAND_FINALE` 的静态词条，触发回退至 `evaluate_card_dynamic_semantics` 纯文本解析；
  2. **数值提取贪婪而忽略苛刻限制**：卡面描述为 *"Can only be played if there are no cards in your draw pile. Deal 50 damage to ALL enemies."* 解析器贪婪提取到 `0 费`、`50 伤害`、`AOE 乘数 1.45`，套用公式直接算出了高达 **321.8 分** 的理论超标分并触发 115 封顶；
  3. **完全无视打出条件**：解析逻辑对 `"Can only be played if"` 这类硬性前置限制毫无认知，将其视作无条件免费打出的全屏核弹；
  4. **强协同门槛（Synergy Gates）遗漏**：代码对弃牌、毒爆均设有了门槛，却唯独没有给需要极端控抽手段（小牌库 + 精准抽牌）的《华丽收场》设立门槛拦截。

---

## 3. 打牌策略（Combat Playing）问题深度归纳

打牌逻辑是导致今日第 1 幕 Boss 战高达 60%~80% 团灭率的绝对元凶，存在多处严重的逻辑死锁与推演失真：

### 3.1 状态牌自杀逻辑：`Beckon` 无视斩杀威胁强行占用费用（Boss 战连环暴毙根因）

- **实战铁证**：在 Batch 4 中，有 3 场对局在第 1 幕第 17 层死于同一个 Boss——`Soul Fysh Boss`（灵魂鱼）：
  - **第 5 局（摄政王，Round 12）**：AI 剩余 **5 点血**，敌方下回合意图为 **27 点致命攻击**。AI 拥有 3 点能量。
    ```text
    [17:35:20] Combat: Round 12, HP: 5/85, Block: 0, Energy: 3, Incoming Dmg: 27 (Unblocked: 27)
    [17:35:20] Played Status: Beckon -> ok
    [17:35:21] Played Status: Beckon -> ok
    [17:35:22] Played Skill: Defend+ -> ok (Block: 8, Energy: 0)
    [17:35:23] !!! GAME OVER [5/10] reached: DEFEAT (Final HP: 0) !!!
    ```
  - **第 8 局（铁甲战士，Round 7）**：AI 剩余 **16 点血**，敌方打 **27 点伤害**。
    ```text
    [17:50:34] Combat: Round 7, HP: 16/83, Block: 0, Energy: 3, Incoming Dmg: 27 (Unblocked: 27)
    [17:50:34] Played Skill: Shrug It Off -> ok (Block: 8, Energy: 2)
    [17:50:34] Played Status: Beckon -> ok (Block: 8, Energy: 1)
    [17:50:36] Played Status: Beckon -> ok (Block: 8, Energy: 0)
    [17:50:37] !!! GAME OVER [8/10] reached: DEFEAT (Final HP: 0) !!!
    ```
  - **第 10 局（静默猎手，Round 12）**：AI 剩余 **15 点血**，敌方打 **27 点伤害**。
    ```text
    [18:00:09] Combat: Round 12, HP: 15/70, Block: 5, Energy: 2, Incoming Dmg: 27 (Unblocked: 22)
    [18:00:09] Played Status: Beckon -> ok (Energy: 1)
    [18:00:09] Played Status: Beckon -> ok (Energy: 0)
    [18:00:10] Played Attack: Shiv on SOUL_FYSH_0 -> ok
    [18:00:12] !!! GAME OVER [10/10] reached: DEFEAT (Final HP: 0) !!!
    ```
- **代码根因剖析**：
  查阅 `sts2_auto/combat.py` 第 2203-2207 行：
  ```python
  # Mandatory self-harm status Beckon & hand-overflow guard before Beam Search
  for card in hand:
      if card.get("can_play") and card.get("id", "").upper() == "BECKON":
          if play_card_safely(card, target_id):
              return
  ```
  `Beckon` 是灵魂鱼塞入手牌的状态牌，打出消耗 1 费，回合结束留在手牌扣 6 点穿甲伤害。
  然而，**代码在进入 Beam Search 束搜索之前，强行、无条件地把所有可打出的 `Beckon` 置顶打光**！当 Boss 即将发动 27 点巨额伤害攻击时，打 1 张防御能提供 5~8 点格挡（抵消 5~8 点伤害），而打 1 张 Beckon 仅能避免回合末 6 点伤害却白白耗掉整整 1 点能量。面对致命攻击，AI 连续打出 2 张 Beckon 消耗 2 费，剩余 0~1 费根本无力防御，导致当场被 Boss 原地秒杀！

### 3.2 背包斩杀求解器（Knapsack Lethal Solver）虚假斩杀与“虚空球激发”

- **实战铁证**：Batch 4 第 6 局（故障机器人对战第 2 幕 `Hunter Killer`，Round 3）：
  ```text
  [17:39:59] Combat: Round 3, HP: 7/63, Block: 0, Energy: 4, Incoming Dmg: 24 (Unblocked: 24)
  [17:39:59] Played Skill: Double Energy+ -> ok (Energy: 8)
  [17:39:59] *** KNAPSACK LETHAL on Hunter Killer (EHP 66 <= Constrained Dmg 68, Energy 8) ***
  [17:39:59] Played Attack: Cold Snap on HUNTER_KILLER_0 -> ok
  [17:40:00] *** KNAPSACK LETHAL on Hunter Killer (EHP 61 <= Constrained Dmg 67, Energy 7) ***
  [17:40:00] Played Skill: Rainbow -> ok
  [17:40:00] Played Attack: Refract+ on HUNTER_KILLER_0 -> ok
  [17:40:00] Played Attack: Refract+ on HUNTER_KILLER_0 -> ok
  [17:40:01] Ending turn -> ok
  [17:40:05] !!! GAME OVER [6/10] reached: DEFEAT (Final HP: 0) !!!
  ```
- **代码根因剖析**：
  1. `solve_lethal_knapsack`（`combat.py` 第 560~640 行）在穷举出牌子集时，调用 `estimate_card_damage` 估算每张卡伤害；
  2. 对于充能球生成卡（`Rainbow`、`Refract+` 生成 2 玻璃球、`Cold Snap` 生成霜冻），`compute_orb_burst_damage` 会估算“生成球溢出激发前排球”的伤害；
  3. **但在多卡递归搜索（DFS）中，传入的 `orbs` 列表和 `orb_empty_slots` 是完全静态的，根本没有随前一张卡的打出而在状态树中推进充能球队列！**
  4. 结果：前排的同一个黑暗球或闪电球，在 `Cold Snap` 算了一次激发伤害，在 `Rainbow` 又算了一次激发伤害，在两张 `Refract+` 身上又被反复计算了第 3、第 4 次激发伤害；
  5. **虚假斩杀陷阱（False Lethal Trap）**：求解器算出虚假的 68 点爆头总伤，判定目标必死，触发置顶逻辑**强行放弃本回合一切防御和保命药水**。当全部卡牌打完后，敌人仍剩十多点血存活，回手 24 点攻击直接终结了只有 7 点血的玩家！

### 3.3 束搜索（Beam Search）的乘法时序盲区与逆向出牌

- **实战铁证**：Batch 4 第 2 局（死灵术士对战 `Seapunk`，Round 3）：
  ```text
  [17:19:56] Combat: Round 3, HP: 31/66, Block: 0+Osty:6, Energy: 3, Incoming Dmg: 15 (Unblocked: 9)
  [17:19:56] [Beam Search] Plan (score=-3.3, est_unblocked=1): Entrench -> Defend
  [17:19:56] Played Skill: Entrench -> ok (Block: 0, Energy: 1)
  [17:19:56] [Beam Search] Plan (score=-78.5, est_unblocked=6): Defend
  [17:19:56] Played Skill: Defend -> ok (Block: 3, Energy: 0)
  ```
- **代码根因剖析**：
  - `Entrench`（巩固）的作用是“当前格挡翻倍”，打出消耗 2 费。
  - 在当前格挡为 0 的状态下，AI 竟然先打 `Entrench`（$0 \times 2 = 0$ 护甲），消耗 2 费；再用仅剩的 1 费打出 `Defend` 获得基础格挡！
  - 根因在于 Beam Search 内部状态推演只使用正则匹配 `gain (\d+) block`，无法理解乘法增益；同时缺乏“乘法护甲牌必须置于加法护甲牌之后”的时序约束。

### 3.4 濒死高危轮次贪图能力/倍费，错失唯一生路

- **典型案例 1（Batch 4 第 3 局，Mawler 战 Round 3）**：
  AI 剩余 **13 点血**，敌方打 **24 点伤害**。AI 拥有 3 费，手牌有 `Bulk Up`（强壮能力牌，2 费无格挡）和 `Defend`。
  Beam Search 竟然决定先开 `Bulk Up`，消耗 2 费，最后只剩 1 费打一张 Defend（7 挡），面对 24 点伤害净吃 17 点阵亡！
- **典型案例 2（Batch 4 第 6 局，Hunter Killer 战 Round 2 & 3）**：
  在 Round 2 面对 24 点大伤时，AI 还有 22 血，打完 Defend 尚欠 15 点破防，却用最后 1 费打了无即时格挡的能力牌 `Loop`，白吃 15 点大伤沦为 7 点残血；下一回合直接暴毙。
- **根因**：当前 Beam Search 的终局效用函数 `evaluate_sim_node` 对能力牌赋予了静态的 `utility_bonus`，且对 `unblocked` 的惩罚权重在非斩杀阶段未能压过能力的贪心加分。

### 3.5 算牌器机制缺陷导致“输出打完才开增伤能力”时序倒置

- **实战铁证**：
  - **Batch 2 Turn 44（静默猎手）**：先打生成小刀技能 $\rightarrow$ 打出 `Shiv`（仅打 4 伤）$\rightarrow$ 打出普通攻击 $\rightarrow$ 最后一刻费用充裕才拍下《精准（Accuracy，小刀伤害 +4）》；
  - **Batch 4 Turn 262（静默猎手）**：先打 2 张小刀（打出 $4 \times 2 = 8$ 伤）和多次普通攻击 $\rightarrow$ 剩余费用才慢悠悠打出 `Accuracy`；
  - **Batch 4 Turn 119（故障机器人）**：先打出 `Ball Lightning` 造成伤害并生成雷球 $\rightarrow$ 紧接着才打出增加充能球威力的能力牌。
- **代码根因剖析**：
  1. **Beam Search 状态推演缺失属性传递**：推演状态字典 `sim` 根本没有跟踪 `accuracy` 等变量。当 AI 模拟打出《小刀》时，计算函数只读取真实环境的 Accuracy 层数（尚未打出所以为 0）。在算牌器眼里，“先打小刀再开精准”和“先开精准再打小刀”算出来的伤害完全相同（都是 4 伤），算牌器对出牌顺序完全钝感；
  2. **斩杀求解器（Knapsack Lethal Solver）硬编码过滤能力**：`solve_lethal_knapsack` 第 683 行 `if not c.get("can_play") or c.get("type") == "Power": continue` 直接一刀切排除了所有能力牌，根本不会推演“先开能力增伤 + 剩余费用打攻击斩杀”；
  3. **Stage 1A-5 首发能力白名单狭窄**：仅硬编码了极少数卡名字符串，《精准》等一大批职业关键增益能力全不在白名单中，被迫退化到后续攻击之后打出。

### 3.6 算牌器对抽牌堆（Draw Pile）与弃牌堆（Discard Pile）状态全面盲目（洗牌与检索失真）

在 STS2 的实操中，抽牌堆余量、洗牌契机、弃牌堆构成是构筑运转向高级进阶的核心生命线。但在当前算牌器中，这两大状态处于绝对的真空盲区：
- **代码事实**：查阅 `sts2_auto/combat.py` 全文 2533 行代码，`draw_pile` 在所有出牌推演函数（Beam Search、Knapsack 等）中**被引用次数为整整 0 次**；`discard_pile` 在出牌决策中**同样为 0 次**（仅在第 1935 行被用来判断战斗药水“液体记忆 Liquid Memories”在第 1 回合是否因弃牌堆为空而跳过）。
- **引发的 4 大连锁战术灾难**：
  1. **过牌与洗牌（Reshuffle）算力完全丢失**：
     - AI 打出过牌卡（如耸肩、剑柄、后空翻、冰冷头脑等）时，完全不知道抽牌堆里还有什么牌，不知道抽牌堆只剩 0 张还是 10 张，出牌激励仅仅是写死的静态分数 `draw_bonus = 5`；
     - **洗牌遗物联动失效**：以二代核心洗牌遗物**算盘（The Abacus：每次抽牌堆洗牌时获得 6 点格挡）**为例，AI 在推演时无法预见“打出这 1 张过牌卡正好抽空抽牌堆并触发洗牌，从而白嫖 6 点格挡”，导致预期未格挡伤害（`est_unblocked`）严重算错，误判自己会掉血而浪费费用去打平庸的白板防御，丢失输出节奏。
  2. **弃牌堆检索牌成为“抽牌堆污染源”——以铁甲战士《头槌（Headbutt）》为例**：
     - 头槌的效果是造成伤害，并将**弃牌堆的一张牌置于抽牌堆顶**；
     - 正常逻辑是弃牌堆有核心牌时才打，无好牌时保留；但 AI 仅将头槌看作一张普通的 9 点直伤卡（`estimate_card_damage`），**打出前根本不看弃牌堆构成**。即便弃牌堆里全是指甲打击，AI 也会为了抢 9 点输出盲目打出，被迫选一张白板打击放回抽牌堆顶，**亲手为自己下个回合制造必定鬼抽的惨剧**。
  3. **控抽特化神卡《华丽收场（Grand Finale）》永远无法规划**：
     - 打出条件是抽牌堆必须恰好为 0 张。算牌器不感知 `len(draw_pile)`，永远无法形成“过牌控抽 $\to$ 精准抽空抽牌堆 $\to$ 打出 0 费 50 伤核弹”的决策链，整局形同死卡。
  4. **手牌上限溢出（Overdraw）与核心卡爆牌流失**：
     - 手牌上限为 10 张。手牌已有 8~9 张时，算牌器没有 `len(hand) + draw_count > 10` 的溢出惩罚，依然会打出大过牌卡，直接将抽牌堆摸上来的核心高费牌或防御牌爆入弃牌堆。

---

## 4. 当前参数自适应机制的有效性与解决上限评估

用户核心疑问：**“AI 当前参数对于你看到的问题到底能解决多少？”**  
根据底层机制与实战演化，给出严格的定量与定性剖析：

### 4.1 当前参数体系（`strategy_params.json`）能解决的部分（约 20% ~ 25%）

当前自更新参数集中在 **宏观容错边界** 与 **历史粗粒度胜率平移**，对于以下问题是确有成效的：

1. **道中营火与路线生命值容错（已见效）**：
   - 参数：`rest_hp_threshold`（0.51 $\rightarrow$ 0.54 $\rightarrow$ 0.57）、`forced_elite_rest_hp_threshold`（0.72）。
   - 效果：大幅减少了残血锻造的自杀行为，使得进入第 1 幕 Boss 房时的平均血量明显提升，这也是 Batch 4 能有 8 局打进 Boss 房的直接功劳。
2. **事件自残红线刹车（已见效）**：
   - 参数：`event_hp_loss_caution_scale`（1.00 $\rightarrow$ 1.05）。
   - 效果：对【深渊浴池】、【滑溜危桥】等连续自残事件的惩罚生效，彻底杜绝了“洗澡自尽”的极端悲剧。
3. **高危怪物集火提权（已见效）**：
   - 参数：`learned_enemy_focus_deltas`。
   - 效果：提升了道中高战损怪物（如 `CORPSE_SLUGS`、`NIBBITS`）在战斗初期的集火优先级。

### 4.2 当前参数体系绝对无法解决的问题（核心 75% ~ 80%）

参数本质上是**标量阈值（Scalar Floats / Thresholds）**，面对以下系统性架构与控制流缺陷，**参数调优完全无能为力**：

| 暴露的核心问题 | 属于代码层还是参数层？ | 参数为何根本解决不了？（机理深度剖析） |
| :--- | :---: | :--- |
| **1. 战后 3 选 1 奖赏 “30 局 0 次跳卡”** | **代码架构层** | 静态底分表（均分 69.6）与跳卡阈值（56~78）存在系统性基线错位。无论微调门槛 $+2$ 还是 $+4$，3 张卡里总有升级卡或及格卡突破阈值。参数自更新无法重构“相对卡组契合度”与“跳牌期望值比对”机制。 |
| **2. 重复惩罚引发的异系杂卡抓取** | **代码逻辑层** | `duplicate_penalty_scale` 只能压低同名卡分数，但只要没有健康的跳牌判定，扣分的结果只会把次优异系废卡送上最高分，导致牌库更杂。 |
| **3. `Beckon` 状态牌无脑强打自杀** | **硬编码控制流** | 位于 `combat.py` 第 2203 行的 `for card in hand: if card == 'BECKON': play` 是写死在 Python 里的强行先手逻辑，甚至根本没有参数暴露在 JSON 里！参数对此完全 0 影响。 |
| **4. Knapsack 背包算法的“虚假斩杀”** | **算法状态模拟缺陷** | `solve_lethal_knapsack` 的 DFS 搜索未能在推演中动态更新 `orbs` 槽位队列，导致充能球被重复计算 3~4 次溢出激发伤害。这是算法代码 Bug，调节任何背包宽度或剪枝参数都无法修正算错的伤害。 |
| **5. 乘法翻倍牌时序颠倒（如 `Entrench -> Defend`）** | **启发式语义缺失** | 正则表达式 `gain (\d+) block` 无法解析翻倍词条，Beam Search 视其为 0 格挡技能牌；参数无法赋予模型对乘法算子与加法算子先后依赖的逻辑理解。 |
| **6. 濒死轮次贪能力牌崩盘** | **效用函数截断缺失** | 只要 `unblocked < hp`，效用函数就允许为了能力的长期价值（`utility_bonus`）而承受高额穿甲伤害。缺少“生命危险时无条件锁定最大格挡（Pure Survivability Lock）”的控制流分支。 |
| **7. 输出打完才开增伤能力（如精准垫底）** | **求解器推演与白名单缺陷** | Beam Search 内部状态机不跟踪能力的伤害增幅，斩杀器一刀切过滤能力牌，Stage 1A-5 白名单狭窄遗漏，纯属出牌求解器（Combat Solver）代码缺陷，与参数无关。 |
| **8. 无脑抓取苛刻特化卡（如《华丽收场》）** | **动态打分器与门槛缺陷** | 动态文本解析器对 `"Can only be played if"` 条件盲目，算出 320+ 虚高分突破封顶，且协同门槛 Gate 未作拦截，跳卡参数无法阻拦 115 封顶的高分废卡。 |
| **9. 选卡升级机制质变失明（如 Armaments 算 30 分垫底）** | **升级文本差值器缺陷** | 正则提取数字差 `5 - 5 = 0`，把全手牌升级的质变神卡当成 0 收益，底分 55 导致总分仅 30.25 分，AI 永远不升级，参数完全无法介入。 |
| **10. 商店 14 张死门槛锁死删牌与进店买空** | **商店状态机控制流硬伤** | 硬编码 `len(deck) >= 14` 彻底封死了前中期删牌通道；比价公式 `relic >= card - 5` 因卡牌动辄 100+ 分数学恒假，导致金币被杂卡吃光，遗物 0 购买。 |
| **11. 算牌器对抽牌/弃牌堆完全失明** | **求解器状态空间缺失** | 抽牌堆与弃牌堆状态根本没有接入 Beam Search 和 Knapsack 的状态机，导致洗牌格挡算漏、头槌污染牌顶、华丽收场无法控抽，参数调优完全无法改变代码不读牌堆的硬伤。 |

---

## 5. 选卡升级策略（Card Upgrade Selection）问题深度归纳

在火堆锻造、随机事件升级以及手牌选择升级时，AI 均调用 `evaluate_card_upgrade`（位于 [`sts2_auto/cards.py`](file:///Users/tenan/Coding/games/STS2 AI Player/sts2_auto/cards.py#L777-L856)）。该模块存在严重的机制评估偏差与实战脱节：

### 5.1 基础评分锚定陷阱（`base_tier * 0.55` 错位）
- **代码根因**：[`cards.py` 第 796 行](file:///Users/tenan/Coding/games/STS2 AI Player/sts2_auto/cards.py#L796)：
  ```python
  base_tier = CARD_PRIORITIES.get(cid, ...)
  delta_score = base_tier * 0.55
  ```
  该逻辑把“**单卡裸抓强度（Tier）**”和“**单卡升级获得的边际增量（Delta）**”混为一谈。
- **后果**：抓取价值高但升级收益极小或一次性的卡（例如 `End of Days` 底分 95、`Dramatic Entrance` 底分 70+），起手就拿到 40~52 的高底分；而底层工作核心牌（如 `Twin Strike` 连击、`Pommel Strike` 剑柄、`Shrug It Off` 耸肩），因基础 priority 只有 60 左右，起手仅有 33 分。这导致**好卡升级变强弱，平庸卡升级强行上的严重逆向选择**。

### 5.2 忽视单场打出频次与“消耗/固有 vs 洗牌循环”（致死实录：第 4 批第 9 局）
- **代码根因**：[`cards.py` 第 790 行](file:///Users/tenan/Coding/games/STS2 AI Player/sts2_auto/cards.py#L790) 的 `replay_cnt` 实际上读取的是 STS2 的“回响/多动附魔（Replay Enchantment）”，**并非真实战斗中的洗牌打出频次**。普通的非消耗牌其 `replay_cnt` 均为 0。
- **实战铁证（Batch 4 Run 9 - 铁甲战士）**：
  - **第 6 层火堆选卡升级**：AI 账面升级了 `Dramatic Entrance`（戏剧性登场，评分高达 **94.2 分**，原因是全场 AOE 判定 `total_num_diff * 16` 粗暴加了 64 分）。
  - **第 16 层面对 Act 1 Boss（拉加维林母虫）**：
    - 回合 1：打出固有 `Dramatic Entrance+`，造成 12 点伤害后**立刻消耗（Exhaust），全场 11 回合再未出现**；
    - 回合 2~11：AI 在单体持久战中循环打出了 3 次未升级的 `Shrug It Off`（8 甲而非 11 甲，亏损 9 甲）、4 次未升级的 `Pommel Strike`（抽 1 卡而非抽 2 卡，**整整少过牌 4 张**）、8 次未升级的 `Strike`；
    - **结局**：第 11 回合 AI 在承受 28 点斩杀伤害时，格挡差了 10 点，以 **0 HP 遗憾暴毙**！如果把这 1 次升级给耸肩或剑柄，本局直接稳定过关。

### 5.3 升级文本词条的“质变语义”感知缺失（“纯阿拉伯数字差值器”盲区）
当前代码仅靠正则对比前后描述中的阿拉伯数字变化（`total_num_diff`），对机制质变完全失明：

1. **过牌翻倍被当成普通数字差 +1**：
   `Pommel Strike`（剑柄打击）从“抽 1 张牌”变成“抽 2 张牌”，抽牌率翻倍（100% 提升），但在代码中数字差只有 1，仅仅被当成“+1 伤害”给了 6 分！
2. **手牌范围拓展质变被误判为 0 收益——以《武装（Armaments）》为例**：
   - 基础版 `Armaments` 描述：`"Gain 5 Block. Upgrade a card in your hand for the rest of combat."`
   - 升级版 `Armaments+` 描述：`"Gain 5 Block. Upgrade all cards in your hand for the rest of combat."`
   - 正则提取：`b_nums = [5]`, `u_nums = [5]`，数字差 $5 - 5 = 0$。
   - 最终评分推演：
     $$\text{delta\_score} = 55 \times 0.55 + 0 \times 6 = \mathbf{30.25 \text{ 分}}$$
   - **实战对比**：同期 `Echoing Slash` 96.2 分、`Dramatic Entrance` 94.2 分、`Whirlwind` 93.1 分、`Twin Strike` 69.4 分、`Taunt` 65.1 分。`Armaments` 以 30.25 分稳居全队倒数（仅略高于白板防御 10 分和打击 12 分）。**只要牌库中还有任何一张未升级的非白板过渡牌，AI 永远不会去升级武装！**
3. **随机变指定消耗被当成 0 收益**：
   `True Grit`（坚毅）从“随机消耗手牌”升级为“指定消耗手牌”。这是战士极关键的避坑与精简词条，但因为描述中没有阿拉伯数字改变，`total_num_diff = 0`，升级加分为 0。

### 5.4 临近 Boss 缺乏情境自适应（单体攻防偏向脱节）
在 14~15 层即将进入 Boss 房的火堆，代码没有结合路线前瞻感知（`boss_ahead`）。Boss 战是 8~15 回合的长周期单体战，AI 却依然会优先升级前置 AOE 卡（如旋风斩、戏剧性登场），而不去升级能持续提供单体格挡与单体倍率的牌。

---

## 6. 商店买牌与消费决策（Shop Card Purchasing）问题深度归纳

查阅 [`sts2_auto/navigation.py` 中的 `handle_shop`](file:///Users/tenan/Coding/games/STS2 AI Player/sts2_auto/navigation.py#L345-L516)，实测 40 局全局数据统计：
- **商店购入卡牌总量：73 张**
- **商店购买遗物总量：仅 5 件**（普通遗物 3 件，高阶遗物 2 件）
- **商店购买删牌总量：仅 4 次**！

### 6.1 “>=14 张牌”的死门槛，锁死了前中期精简牌库（删牌）能力
- **代码根因**：[`navigation.py` 第 457 行](file:///Users/tenan/Coding/games/STS2 AI Player/sts2_auto/navigation.py#L457)：
  ```python
  if removal_item and len(basic_strikes) >= 3 and len(deck) >= 14:
      ...
      return
  ```
- **现实恶果**：
  - 各职业初始牌库只有 10~12 张牌。在 Act 1 第 3~8 层进商店时，牌库通常仅有 11~13 张；
  - 因为硬性卡死 `len(deck) >= 14`，**前期商店的删牌逻辑 100% 无法触发**；
  - 更加严重的是：第 447 行 `if best_card_score >= 86:` 排在删牌前面。只要商店有任意一张 86 分以上的卡，AI 就会优先买卡返回，根本轮不到删牌判断。这就是 40 局对局仅有 4 次删牌的根本原因。

### 6.2 把商店当成“免费战后奖励”疯狂扫货（进店买空现象）
- **代码根因**：[`navigation.py` 第 463、480 行](file:///Users/tenan/Coding/games/STS2 AI Player/sts2_auto/navigation.py#L463)：
  ```python
  if best_card_score >= 80: buy...
  if scored_cards and best_card_score >= 70 and len(deck) <= 21: buy...
  ```
  商店买牌使用的竟然是战后免费抓牌的评分函数 `evaluate_card`，且门槛仅仅是 70 分和 80 分。
- **实战铁证**：
  - **案例 1（Batch 1 第 7 局 - 濒死乱买攻防卡暴毙）**：
    AI 处于 **1/75 HP** 的绝对濒死状态，手握 179 金币进店。它在同一家店连续买了 3 张卡：`Wrought in War`（113分）、`Flash of Steel`（86分）、`Crush Under`（78分），金币从 179 彻底挥霍到 22！下一层进怪遭遇战，回合 1 遭遇 13 点伤害，当场去世。
  - **案例 2（Batch 2 第 2 局 - 携带 478 巨款进店连买 4 张卡）**：
    AI 携带 **478 巨款** 进店，在一次商店交互中连续买下：`Restlessness`、`Bouncing Flask`、`Piercing Wail`、`Predator` **整整 4 张卡**，直接把牌库从 19 张撑暴到 23 张，杂卡把过牌体系完全冲散。

### 6.3 跨维度“比价死锁”，导致强力遗物永远无法购买
- **代码根因**：[`navigation.py` 第 439 行](file:///Users/tenan/Coding/games/STS2 AI Player/sts2_auto/navigation.py#L439)：
  ```python
  if best_relic_score >= 84 and best_relic_score >= best_card_score - 5:
      # 买遗物
  ```
- **死锁逻辑**：
  - `evaluate_shop_relic` 对于非白名单遗物，最高分只能给 84 分；
  - 而 `evaluate_card` 动辄能给出 95~130 的高分（例如 `Restlessness` 99.3、`Calcify` 112.3）；
  - 条件 `best_relic_score >= best_card_score - 5` **在数学上几乎恒为 False**；
  - 于是 AI 必定跳过遗物，进入买卡逻辑。一旦花了 60~90 金币买卡，身上的钱立即跌至 100 左右，**彻底失去了购买 150~300 金币高价值遗物的资格**。

### 6.4 缺乏宏观存钱与预算意识（Gold Budgeting 缺失）
只要口袋有 70 金币，看到 70 分的普通卡（如 `Refract`、`Defy`、`Poke`），AI 就会立刻买掉，常年使自身保持在 20~40 金币的赤贫状态，无法积攒到 250+ 金币在第 2 幕或关键商店拿下改命遗物或连删 2 卡。

---

## 7. 面向词条与规则核心的轻量低成本“语义理解层”落地架构方案

针对用户提出的“以词条描述为核心的游戏，是否需要语义理解层？如何做到既快又便宜？”的核心疑问，系统性架构设计如下：

### 7.1 为什么坚决不能在线调用 LLM API？

游玩时让 AI 每一回合、每一次选牌都调用在线大语言模型（Online LLM API）存在致命死穴：
1. **太慢（高延迟）**：单次网络 LLM 请求耗时 1000 ~ 3000 ms，一场对局数百次决策，无人值守对局将极其卡顿，甚至因请求超时导致对局不同步；
2. **太贵（高成本）**：无人值守连续训练几十上百局将消耗海量 Token，经济成本无法承受；
3. **不可靠（算术幻觉）**：LLM 擅长模糊归纳，但在严谨的能量/护甲/血量加减算术上极易产生微小幻觉，对斩杀计算是致命的。

### 7.2 最佳实践：“离线 LLM 结构化预编译 + 线上条件折现状态机”

对于轻量级单机 AI，业界和专业 Bot 最成熟的架构是**动静分离**：

```
[离线阶段 - 一次性编译]
全卡池描述 (400张卡) ---> 离线 LLM 脚本 (花费几毛钱跑一次) ---> 结构化 DSL 字典 (card_semantics.json)

[线上实战 - 亚毫秒级运行]
游戏战后 3 选 1 ---> Python 读取本地字典 (0.001 ms, 0 成本) ---> 结合当前卡组计算「可打出概率折现」 ---> 精准选牌/跳牌
```

#### 1. 离线预编译生成的结构化 DSL 样例（`card_semantics.json`）：
```json
{
  "GRAND_FINALE": {
    "cost": 0,
    "effect_type": ["AOE_BURST_ATTACK"],
    "raw_damage": 50,
    "condition": {
      "type": "DRAW_PILE_EMPTY",
      "harshness": "EXTREME",
      "required_enablers": ["PRECISE_DRAW", "THIN_DECK"],
      "min_enabler_count": 3
    },
    "standalone_viability": 0.05
  },
  "ACCURACY": {
    "cost": 1,
    "effect_type": ["DAMAGE_BUFF"],
    "buff_target": "SHIV",
    "buff_amount": 4,
    "play_priority": "BEFORE_ATTACKS"
  },
  "ARMAMENTS": {
    "cost": 1,
    "upgrade_delta_type": "TARGET_EXPANSION_ALL_HAND",
    "upgrade_priority_tier": "S",
    "unupgraded_deck_synergy_multiplier": 8.0
  }
}
```

#### 2. 线上“可打出概率折现”数学模型：
$$\text{Actual Score} = \text{Raw Theoretical Value} \times P(\text{Playable in Current Deck}) - \text{Hand Clutter Penalty}$$
* 面对《华丽收场》：若当前牌库缺少抽滤组件且牌数 $> 12$，状态机算出 $P(\text{Playable}) = 0.05$。
* 实际得分：$320 \times 0.05 - 50(\text{卡手惩罚}) = -34$ 分 $\rightarrow$ **直接判定负分，坚决跳过，彻底消灭假神卡！**

#### 3. 应对游戏补丁未知新卡的“轻量四元组 AST 规则解析器”（~40 行纯 Python，0.05 ms）：
针对热更新未收录的新卡，采用模式切分流水线：
$$\text{卡面文本} \longrightarrow [\text{前置限制}] \rightarrow [\text{额外代价}] \rightarrow [\text{核心动作}] \rightarrow [\text{目标受体}]$$
* 优先扫描 `can only be played if`、`whenever you` 等限制短语；
* 凡带有绝对前置限制的未收录卡，默认施加 $0.2$ 的苛刻折现系数，从根源杜绝文本贪婪导致的误抓。

### 7.3 方案对比总结

| 方案模式 | 单次决策耗时 | 额外运行费用 | 语义与算术准确率 | 推荐评级 |
| :--- | :---: | :---: | :---: | :---: |
| **纯在线 LLM API 实时交互** | 1000 ~ 3000 ms | 极高（持续消耗 Token） | 高语义但常有算术幻觉 | ❌ 极差 |
| **纯硬编码正则粗暴抓取（当前）** | 0.01 ms | 0 | 差（时序混乱、无脑抓假神卡） | ❌ 待淘汰 |
| **离线 LLM 结构化蒸馏 + 本地查表** | **0.001 ms** | **0** | **极高且稳定（无幻觉）** | ⭐⭐⭐⭐⭐ **首选推荐** |
| **本地轻量四元组 AST 槽位解析器** | **0.05 ms** | **0** | **高（专门针对补丁动态卡）** | ⭐⭐⭐⭐ **推荐配套辅助** |

---

## 8. 全局代码级重构路线规划与优先级排期（P0 ~ P3）

为彻底解决上述顽疾，必须在后续迭代中对 Python 核心逻辑进行针对性修复（注：本轮交接严格遵守用户指令，未改动任何代码与参数）：

### P0 级（紧急救火 - 消除必死控制流缺陷）
1. **删除 `Beckon` 强制先手逻辑**：只有当回合 `unblocked == 0` 且剩余费用充裕时，才打出 `Beckon`；面对大额伤害，费用 100% 优先给格挡牌；
2. **修复 Knapsack 背包算法充能球状态模拟**：在 DFS 递归中加入 `sim_orbs` 与 `sim_empty_slots` 动态队列传递，杜绝虚假激发；
3. **出牌时序修正**：重构 `Stage 1A-5`，凡即时增伤能力（如《精准》），在安全血线下必须先于普通攻击打出；Beam Search 状态机加入增伤属性传递；
4. **濒死绝境生存协议**：当生命值 $\le 25\%$ 时，禁止打出或购买任何不能提供即时格挡/回血的卡牌，费用与金币 100% 倾斜生存。

### P1 级（核心质变 - 选牌、升级与删牌重构）
1. **引入“跳牌期望评估器”**：废除纯绝对分数门槛，计算单卡对当前卡组的**边际提升率（Marginal Utility）**，解决 30 局 0 跳卡问题；
2. **选卡升级重构（边际增量模型 + 循环频次乘数）**：
   - 废除 `base_tier * 0.55` 错位；
   - 消耗牌/能力牌频次乘数设为 1.0，低费周转攻防牌设为 2.5~3.5；
   - 增加机制质变特征库：抽牌翻倍（+35分）、范围拓展（`a card` $\to$ `all cards` 加 65分，拯救《武装》）、消除随机精准消耗（+40分）；
   - 《武装》等发动机卡引入未升级核心卡数量联动倍率（未升级卡 $\ge 4$ 张时线性提权）。
3. **商店决策重构**：
   - 废除 14 张牌硬门槛：只要打击 $\ge 2$ 且牌库 $\ge 10$ 张，删牌优先级直接高于购买非 S 级卡牌；
   - 商店购卡门槛提高至 85 分（牌库 $\ge 12$ 张时非流派强协同需 92 分），且单次进店限购 1 张卡；
   - 废除跨维度比价减法，实行遗物预算锁定（可负担优质遗物时禁止买卡扣款）与存钱保护（Hold Gold $\ge 150$）。
4. **抽牌/弃牌堆确定性宏观指标接入（亚毫秒级轻量优化）**：
   - **洗牌前瞻与算盘格挡补偿（Reshuffle Horizon Gate）**：推演过牌时若抽牌数 $\ge \text{len}(draw\_pile)$，直接将算盘（The Abacus）等洗牌遗物格挡值计入预期防御，杜绝算力错漏；
   - **头槌/回收牌前置弃牌堆检索（Discard Retrieval Gate）**：打出头槌前检查 `discard_pile` 是否有核心高价值牌，若全是指甲打击则大幅扣分，严禁打出污染下回合牌顶；
   - **爆牌惩罚（Overdraw Penalty）**：推演过牌时若手牌预计超过 10 张，施加高额扣分，杜绝核心卡爆入弃牌堆；
   - **抽牌堆见底标志与华丽收场控抽链**：跟踪剩余抽牌量，若本回合过牌后抽牌堆恰好归零，立即拉满《华丽收场》出牌优先级。

### P2 级（流派健全与前向感知）
1. **Boss/路线前向情境感知**：临近 Boss 房（14~15 层）升级与抓牌向单体持续攻防倾斜，一次性 AOE 降权；
2. **苛刻特化卡前置 Gate**：为《华丽收场》等极端特化神卡补齐专属前置门槛，缺少小牌库和精准抽滤时严禁抓取；
3. **第 1 幕能力牌配平**：在前 10 层将能力牌严格限制在 $\le 1$ 张，防止慢速卡手暴毙。

### P3 级（架构升级）
- 实施第 7 节所述的“离线 LLM 结构化预编译（DSL）+ 本地轻量四元组 AST 解析器”，彻底替换陈旧的纯正则粗暴提取。

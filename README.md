# Slay the Spire 2 AI Autoplayer (`sts2_auto`)

《杀戮尖塔 2》（Slay the Spire 2）全流程无人值守自动化 AI 决策系统，支持 **进阶 10（Ascension 10）** 与 **全随机职业**（铁甲战士 Ironclad、静默猎手 Silent、故障机器人 Defect、摄政王 Regent、死灵术士 Necrobinder）。

---

## 1. 环境依赖与前置条件

1. **Python 环境**：Python 3.9+（仅使用标准库，零第三方依赖）。
2. **游戏与模组**：
   - 启动《杀戮尖塔 2》（macOS Steam 版），并加载 **STS2 MCP Mod**（`STS2_MCP.dll`）。
   - 游戏启动后会在本地监听单人模式与百科 REST API：
     - 状态与指令接口：`http://127.0.0.1:15526/api/v1/singleplayer`
     - 实时卡牌/遗物百科接口：`http://127.0.0.1:15526/api/v1/wiki`

---

## 2. 运行方法

确保游戏已启动并处于主菜单或对局中，在项目根目录下执行：

```bash
# 默认连续自动运行 1 局
python3 -u autoplay.py

# 指定连续自动运行 N 局（例如连续跑 10 局）
python3 -u autoplay.py 10
```

- **自动开局与续局**：若主菜单存在未完成存档，脚本会自动点击 `Continue` 接管对局；否则自动进入单人标准模式、选择进阶 10 与随机职业启程。
- **日志与对局记录自动归档（每 10 局一个批次，均已排除在 Git 之外）**：
  - **运行日志**：自动写入 `./logs/log_batch_<N>.log`
  - **战败对局记录**：每局战败后自动从本地 `.run` 存档提取客观基本信息（开始时间、职业、种子、止步层数、战败原因、开局遗物、抓牌记录、事件选择、道中大战损），追加写入 `./STS2 Losses Recap/recap_batch_<N>.md`
  - **在线自适应参数**：每局结束时自动更新 `./strategy_params.json`（同样已排除在 Git 之外）

---

## 3. 目录结构

```text
.
├── autoplay.py              # 自动化对局顶层入口与状态机主循环
├── sts2_auto/               # 模块化 AI 决策核心包
│   ├── __init__.py
│   ├── config.py            # 全局常量、路径配置与 2 代全卡池基准评分表
│   ├── state.py             # 状态追踪、无代理直连 API/Wiki 通信、分批日志与对局记录生成
│   ├── adaptive.py          # 跨维度机制协同引擎（遗物↔卡牌↔事件）、零延迟重做检测与在线 EMA+UCB 自校准
│   ├── cards.py             # 5 职业流派分析、跨职业死卡拦截、实时 Wiki 升级收益与删卡/变卡留存价值评估
│   ├── combat.py            # 单回合束搜索（Beam Search）+ 4 阶段战斗流水线、能量/星能背包斩杀求解器与药水策略
│   ├── navigation.py        # 全地图 DAG 寻路（含最少强制精英求解与飞靴次数守恒）、营火与商店性价比决策
│   └── events.py            # 事件自残动态红线、多包卡牌奖励遍历、Pael's Wing 献祭、Driftwood 重随与古神遗物评估
├── HANDOVER.md              # 详细技术架构、接口协议与迭代设计文档
├── strategy_params.json     # 运行时在线自校准参数与协同权重（.gitignore 忽略）
├── logs/                    # 运行日志目录（.gitignore 忽略）
└── STS2 Losses Recap/       # 战败对局基本信息记录目录（.gitignore 忽略）
```

---

## 4. 核心决策特性

- **战斗内单回合束搜索（Turn-level Beam Search）与精确斩杀求解**：
  - 在 `energy` 与 `stars` 双重约束下通过状态置换表束搜索（`beam_width=24, max_depth=6`）与背包斩杀求解器（`solve_lethal_knapsack`）推演最优出牌序列，精确区分 2 代 **Poison**（敌方回合初出手前结算）与 **Doom 灾厄**（敌方回合末出手后结算）、**Glass / Lightning / Dark / Frost / Plasma** 充能球激发及 **Osty** 骨宠护盾与连击机制。
- **轻量级跨维度协同发现引擎（Relic ↔ Card ↔ Event）**：
  - 实时解析持有遗物、候选卡牌与事件选项的 22 维机制标签（`poison`、`shiv`、`discard`、`exhaust`、`osty`、`doom`、`soul`、`orb`、`focus`、`star_gen`、`star_spend`、`forge`、`create_card`、`power`、`self_hp_loss` 等），在选牌、逛商店、古神选遗物与事件抉择时双向计算协同加分并拦截无配合的空头遗物，同时通过单局遥测在线学习二阶协同权重 `learned_synergy_deltas`。
- **多组卡牌奖励与特殊遗物机制完整支持**：
  - 支持同层多组卡牌奖励（如 `Colorful Philosophers`、`Prayer Wheel` 等）逐包查看评估，支持 `Driftwood`（浮木）单包免费重随与 `Pael's Wing`（帕尔之翼）计入机会成本的献祭换遗物策略。

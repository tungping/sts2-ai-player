# Slay the Spire 2 AI 自动化游玩项目交接文档

## 1. 项目概况与架构

本项目旨在构建一个能够自主攻略《杀戮尖塔 2》（Slay the Spire 2）进阶 10 难度（Ascension 10）、支持全随机职业、全流程无人值守运行与智能战损复盘的 AI 决策系统。

### 1.1 依赖环境与通信协议
- **游戏单人模式 API**：`http://127.0.0.1:15526/api/v1/singleplayer`（由 STS2 MCP 模组驱动）
- **本地存档遥测目录**：`~/Library/Application Support/SlayTheSpire2/steam/76561198323890826/modded/profile3/saves/history/`
- **开发语言与环境**：Python 3.9+、.NET 9.0（仅用于模组维护）

### 1.2 目录与文件清单
当前项目已全部集中归档于 `~/Coding/games/STS2 AI Player`：
```text
~/Coding/games/STS2 AI Player/
├── autoplay.py              # 自动化对局顶层入口与状态机主循环
├── README.md                # 项目说明与快速启动指南
├── HANDOVER.md              # 本项目技术架构与迭代交接文档
├── sts2_auto/               # 模块化 AI 决策核心包
│   ├── __init__.py
│   ├── adaptive.py          # 跨维度机制协同引擎 + 在线 EMA+UCB 自校准与 10 局批次自适应调优/回滚
│   ├── config.py            # 全局常量、路径配置与 2 代全卡池评分表
│   ├── state.py             # 状态追踪、API/Wiki 通信、按批次(10局)自动日志与基础对局记录生成
│   ├── cards.py             # 牌组流派分析、选牌打分、跨职业过滤、Wiki 升级收益与保留评估
│   ├── combat.py            # 单回合束搜索(Beam Search) + 4 阶段战斗流水线、能量/星能背包斩杀求解器与药水策略
│   ├── navigation.py        # 地图全图 DAG 寻路（含飞靴守恒与精英瓶颈规避）、营火与商店决策
│   └── events.py            # 事件动态红线、多组卡牌奖励、Pael's Wing 献祭、Driftwood 重随与古神遗物处理
├── strategy_params.json     # 在线自适应策略超参数、EMA 权重与跨维度协同表（git 忽略）
├── logs/                    # 按批次运行日志目录 log_batch_N.log（git 忽略）
└── STS2 Losses Recap/       # 战败对局基础信息记录目录 recap_batch_N.md（git 忽略）
```
---

## 2. AI Agent 游戏连接与交互全流程指南

AI 决策脚本或 Agent 客户端与游戏引擎的通信基于 **STS2 MCP Mod** 提供的内部 HTTP 服务。本节详述连接拓扑、通信协议、操作规范与防坑排查。

### 2.1 游戏模组部署与运行架构
1. **游戏安装路径（macOS）**：
   `/Volumes/Extd/SteamLibrary/steamapps/common/Slay the Spire 2/SlayTheSpire2.app`
2. **模组二进制文件位置**：
   游戏启动时会自动加载位于其内部 `mods/` 目录下的动态库：
   ```text
   SlayTheSpire2.app/Contents/MacOS/mods/
   ├── STS2_MCP.dll     # 模组核心逻辑（集成 REST API 与状态生成器）
   ├── STS2_MCP.json    # 模组元数据清单
   └── STS2_MCP.conf    # 模组配置文件
   ```
3. **模组编译与更新（如需扩展新字段）**：
   模组源码保留于 `/Users/tenan/Documents/fixing/STS2MCP`。如修改了 C# 序列化逻辑，执行以下命令重新构建并部署：
   ```bash
   cd /Users/tenan/Documents/fixing/STS2MCP
   dotnet build
   cp bin/Debug/net9.0/STS2_MCP.dll "/Volumes/Extd/SteamLibrary/steamapps/common/Slay the Spire 2/SlayTheSpire2.app/Contents/MacOS/mods/STS2_MCP.dll"
   ```

### 2.2 端口监听与服务接口
游戏正常启动后，模组会在本地监听 `15526` 端口。AI Agent 通过标准的 HTTP 请求完成“感知-决策-行动”循环：

| 接口地址 | 请求方式 | 作用说明 |
| :--- | :---: | :--- |
| `http://127.0.0.1:15526/api/v1/singleplayer` | **GET** | 获取当前游戏全局状态快照（JSON 格式） |
| `http://127.0.0.1:15526/api/v1/singleplayer` | **POST** | 向游戏引擎下发行动指令（JSON Body） |
| `http://127.0.0.1:15526/api/v1/multiplayer` | GET/POST | 多人联机房模式 API（备用接口） |

### 2.3 核心数据结构与状态感知（GET 请求）
发送 `GET http://127.0.0.1:15526/api/v1/singleplayer` 将返回游戏当前画面的全景结构，主要根字段包括：
- `state_type`：**最关键的顶层分发状态**，决定 Agent 当前应该执行何种决策：
  - `"menu"`：主菜单或选人界面（包含 `menu_screen`: `"main"`, `"character_select"` 等）
  - `"event"`：事件房或古神（Neow）相遇，附带 `event.options` 列表
  - `"monster"`, `"elite"`, `"boss"`：战斗进行中，附带 `battle` 节点
  - `"map"`：地图节点选择阶段，附带 `map.next_options`
  - `"rest_site"`：营火休息点，包含 `rest_site.options`（休养/锻造/特殊行动）
  - `"shop"`：商人商店，包含 `shop.items`（全量卡牌、遗物、药水与删卡）
  - `"card_reward"`：战后卡牌 3 选 1，包含 `card_reward.cards` 与 `can_skip`
  - `"card_select"`：卡牌网格选择（如营火锻造选卡、删卡、随机变牌等）
  - `"bundle_select"`：卡包多选一（如【卷轴匣】遗物），包含 `bundle_select.bundles`
  - `"treasure"`：宝箱房，包含宝箱遗物
  - `"game_over"`：对局结束画面（胜利或阵亡结算）
- `player`：玩家实时数据：
  - 生命与能量：`hp`, `max_hp`, `block`, `gold`, `energy`, `max_energy`, `stars`
  - 战斗手牌：`player.hand`（包含卡牌 `id`, `name`, `cost`, `can_play`, `type` 等）
  - 牌库与牌堆：`player.deck`（完整主牌库）、`draw_pile`, `discard_pile`, `exhaust_pile`
  - 遗物与药水：`relics`, `potions`, `max_potion_slots`
- `battle`：战斗专属数据：
  - `round`（当前回合）、`is_play_phase`（是否处于玩家出牌阶段，`False` 时禁止操作）
  - `enemies`：敌人列表（包含 `entity_id`, `name`, `hp`, `max_hp`, `block`, `status`, `intents` 意图）

### 2.4 行动指令下发（POST 请求）
向 API 发送 `Content-Type: application/json` 的 POST 请求，载荷通用格式为 `{"action": "<action_name>", ...参数}`：

1. **主菜单与开局**：
   - 导航进入模式：`{"action": "menu_select", "option": "singleplayer"}` -> `"standard"`
   - 选择随机职业并启程：`{"action": "menu_select", "option": "RANDOM_CHARACTER"}` -> `{"action": "menu_select", "option": "embark"}`
   - 结算返回主界面：`{"action": "menu_select", "option": "main_menu"}`
2. **战斗出牌与回合结束**：
   - 打出卡牌：`{"action": "play_card", "card_index": 0}`（单体指向牌需提供目标 `{"target": "CULTIST_0"}`）
   - 结束回合：`{"action": "end_turn"}`
   - 使用药水：`{"action": "use_potion", "slot": 0, "target": "CULTIST_0"}`
3. **地图寻路与事件推进**：
   - 选地图节点：`{"action": "choose_map_node", "index": 0}`
   - 选择事件选项：`{"action": "choose_event_option", "index": 0}`
   - 事件/战斗后统一推进：`{"action": "proceed"}`
4. **卡牌、商店与营火**：
   - 战后卡牌选择：`{"action": "select_card_reward", "card_index": 0}` 或 `{"action": "skip_card_reward"}`
   - 网格卡牌选择（如升级/删卡）：`{"action": "select_card", "index": 0}` -> `{"action": "confirm_selection"}`
   - 卡包多选（Scroll Boxes 等）：`{"action": "select_bundle", "index": 0}` -> `{"action": "confirm_bundle_selection"}`
   - 商店购买：`{"action": "shop_purchase", "index": 2}`
   - 营火决策：`{"action": "choose_rest_option", "index": 0}`（0通常为休养，1为锻造）

### 2.5 关键网络避坑：macOS 本地代理隔离（Proxy Bypass）
> [!IMPORTANT]
> macOS 环境下若开启了系统代理软件或配置了 `http_proxy` / `all_proxy` 环境变量，Python 的标准网络库（如 `urllib.request`）会自动将发往 `127.0.0.1:15526` 的内部回环流量转发至代理端口，造成连接超时（Connection Timed Out）或连接重置（Connection Reset）。
> 
> **解决方案**：在所有 AI 通信脚本最前端，强制注入无代理的 Opener：
> ```python
> import urllib.request
> # 屏蔽一切环境变量与系统代理，强制直连本机游戏 API
> opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
> urllib.request.install_opener(opener)
> ```

### 2.6 MCP 客户端（Claude / Cursor / Windsurf）标准接入方式
若未来希望直接通过 AI 编程工具对话框调用 MCP Tools 游玩，可在工具的 MCP 配置文件中添加服务器：
```json
{
  "mcpServers": {
    "sts2": {
      "command": "python3",
      "args": ["/Users/tenan/Documents/fixing/STS2MCP/mcp/server.py"],
      "env": {
        "STS2_API_URL": "http://127.0.0.1:15526/api/v1/singleplayer"
      }
    }
  }
}
```
而独立运行脚本 `autoplay.py` 则是绕过额外中间层，直接通过高速 REST API 进行毫秒级读写，适合无人值守连续测试。

---

## 3. 第一批次（10 局）全景复盘与战损总结

在进阶 10 随机职业模式下，已完整记录第 1 批次 10 局对局（归档于 `recap_batch_1.md`），战况统计如下：

| 对局 | 开始时间 | 职业 | 种子 | 止步层数 | 终局对手 / 死因 | 开局古神遗物 | 道中主要战损点 |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **1** | 08:51 | 故障机器人 (Defect) | `FHC5LFCYYWMJ` | Act 1 - F5 | Cultists (-37) | Golden Pearl | F2 Toadpoles (-14), F4 Corpse Slugs (-12) |
| **2** | 09:29 | 死灵术士 (Necrobinder) | `YMM0QBDU2P56` | Act 1 - F8 | Byrdonis (-27) | Fishing Rod | F5 Cubex Construct (-19), F6 Slimes (-15) |
| **3** | 10:08 | 静默猎手 (Silent) | `XRG3QTZ9S8DH` | Act 1 - F8 | Terror Eel (-10) | Arcane Scroll | F6 Seapunk (-27), F5 Toadpoles (-11) |
| **4** | 10:24 | 静默猎手 (Silent) | `4KN717D45WYY` | Act 1 - F6 | Cultists (-46) | Arcane Scroll | 道中无大伤，单回合爆发不足被强吃 |
| **5** | 10:33 | 摄政王 (Regent) | `CVLGMF2U5H4Q` | Act 1 - F14 | Seapunk (-33) | Cursed Pearl | F7 Haunted Ship (-28), F9 Two Tailed Rats (-27) |
| **6** | 11:18 | 摄政王 (Regent) | `TS23TN1NWUBP` | Act 1 - F9 | Skulking Colony (-27) | Precise Scissors | F2 Corpse Slugs (-15) |
| **7** | 11:37 | 铁甲战士 (Ironclad) | `XUHZN3B24N3J` | Act 1 - F15 | Byrdonis (-22) | Cursed Pearl | F12 Fogmog (-36), F14 Vine Shambler (-31) |
| **8** | 11:46 | 故障机器人 (Defect) | `2AML6RTBLSY0` | Act 1 - F11 | Phantasmal Gardeners (-29) | Lost Coffer | F5 Corpse Slugs (-23), F2 Corpse Slugs (-10) |
| **9** | 11:48 | 静默猎手 (Silent) | `1RXQNLHFJKRW` | Act 1 - F11 | Bygone Effigy (-66) | Scroll Boxes | F8 Phrog Parasite (-35), F5 Inklets (-16) |
| **10** | 12:00 | 铁甲战士 (Ironclad) | `NPZ0PYGK634Z` | Act 1 - F5 | Abyssal Baths (深渊浴池) (-34) | Lead Paperweight | F2 Corpse Slugs (-22), F4 Toadpoles (-20) |

### 3.2 第二批次（10 局）全景复盘与边跑边调总结（`recap_batch_2.md`）

在第 2 批次运行过程中，针对实战暴露的细节进行了实时热更新迭代，平均推进层数从第 1 批次的 **9.2 层** 提升至 **12.6 层**（其中 **3 局成功打进第 1 幕 Boss 房 F17**，另有 3 局推进至 F14–F15）：

| 对局 | 开始时间 | 职业 | 种子 | 止步层数 | 终局对手 / 死因 | 开局古神遗物 | 道中主要战损点 |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **1** | 13:23 | 死灵术士 (Necrobinder) | `TBL8MN5XGNS6` | Act 1 - F7 | Ruby Raiders (-24) | Phial Holster | F6 Snapping Jaxfruit (-12) |
| **2** | 13:28 | 故障机器人 (Defect) | `XGNPZ26EC01X` | Act 1 - F12 | Fossil Stalker (-10) | Kaleidoscope | F8 Corpse Slugs (-27), F2 Toadpoles (-15) |
| **3** | 13:32 | 死灵术士 (Necrobinder) | `9N66UU9LFX0C` | Act 1 - F9 | Terror Eel (-22) | Kaleidoscope | F2 Sludge Spinner (-18), F6 Fossil Stalker (-16) |
| **4** | 13:36 | 摄政王 (Regent) | `LNTF7359TWEZ` | **Act 1 - F17 (Boss)** | Vantom Boss (-37) | Phial Holster | F12 Fogmog (-22), F4 Slimes (-13) |
| **5** | 13:42 | 铁甲战士 (Ironclad) | `EZCWE5Q0BYGW` | Act 1 - F15 | Terror Eel (-39) | Kaleidoscope | F11 Corpse Slugs (-38), F8 Haunted Ship (-26) |
| **6** | 13:46 | 摄政王 (Regent) | `21TFYNQ3205Z` | Act 1 - F15 | Phrog Parasite (-82) | Kaleidoscope | F4 Shrinker Beetle (-14)，双火堆连升两卡 |
| **7** | 13:50 | 摄政王 (Regent) | `NRGCKSE0ARRL` | **Act 1 - F17 (Boss)** | Ceremonial Beast Boss (-45) | Winged Boots | F8 Overgrowth Crawlers (-29) |
| **8** | 13:54 | 故障机器人 (Defect) | `4Z7WMWSUDD6R` | **Act 1 - F17 (Boss)** | The Kin Boss (-30) | Arcane Scroll | F7 Phrog Parasite (-30), F13 Flyconid (-28) |
| **9** | 14:00 | 摄政王 (Regent) | `SPJN1DQWWDUT` | Act 1 - F8 | Terror Eel (-35) | Kaleidoscope | F3 Corpse Slugs (-12) |
| **10** | 14:02 | 死灵术士 (Necrobinder) | `9XW3F25AVT3G` | Act 1 - F14 | Sewer Clam (-7) | Winged Boots | F13 Skulking Colony (-28), F6 Two Tailed Rats (-26) |


### 3.3 第三批次（10 局）全景复盘与双地图寻路验证（`recap_batch_3.md`）

在第 3 批次中，启用全图 DAG `min_elites_to_boss` 最少强制精英求解器与第 1 幕双地图（`ACT.OVERGROWTH` 繁茂之地 vs `ACT.UNDERDOCKS` 地下船坞）差异化寻路后，**10 局中有 9 局成功实现 0 精英战损规避**（仅第 10 局因地图种子全起点 `MinElites=1` 被迫打 1 精英），**5 局打入第 1 幕尾声（其中 4 局成功打进 F17 第 1 幕 Boss 战）**：

| 对局 | 开始时间 | 第一幕地图 | 职业 | 种子 | 止步层数 | 终局对手 / 死因 | 开局古神遗物 | 道中主要战损点 |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **1** | 15:11 | OVERGROWTH | 铁甲战士 (Ironclad) | `XALHGM0GBGSJ` | Act 1 - F15 | Fogmog (-10) | Phial Holster | F11 Nibbits (-38), F5 Slimes (-33) |
| **2** | 15:16 | OVERGROWTH | 摄政王 (Regent) | `09WWLNEACX2W` | **Act 1 - F17 (Boss)** | The Kin Boss (-30) | Phial Holster | F12 Nibbits (-32), F9 Mawler (-30) |
| **3** | 15:22 | UNDERDOCKS | 铁甲战士 (Ironclad) | `4AMES9CKNBE3` | **Act 1 - F17 (Boss)** | Waterfall Giant Boss (-50) | Precise Scissors | F15 Seapunk (-30), F6 Punch Construct (-21) |
| **4** | 15:28 | UNDERDOCKS | 静默猎手 (Silent) | `293L80PJXMFZ` | Act 1 - F9 | Haunted Ship (-9) | Silver Crucible | F8 Two Tailed Rats (-30), F5 Fossil Stalker (-24) |
| **5** | 15:32 | UNDERDOCKS | 死灵术士 (Necrobinder) | `Y7CHWMBUAUG9` | Act 1 - F7 | Gremlin Merc (-16) | Lost Coffer | F6 Cultists (-26) |
| **6** | 15:35 | UNDERDOCKS | 故障机器人 (Defect) | `L1MMDF7SHF2M` | **Act 1 - F17 (Boss)** | Soul Fysh Boss (-62) | Lava Rock | F5 Punch Construct (-18), F12 Fossil Stalker (-14) |
| **7** | 15:40 | OVERGROWTH | 摄政王 (Regent) | `2LDZJ65RUDM2` | **Act 1 - F17 (Boss)** | Ceremonial Beast Boss (-39) | Phial Holster | F9 Slithering Strangler (-31), F13 Nibbits (-22) |
| **8** | 15:45 | OVERGROWTH | 摄政王 (Regent) | `5TVFZX41WFLW` | Act 1 - F7 | Slimes (-18) | Phial Holster | F5 Snapping Jaxfruit (-40) |
| **9** | 15:47 | OVERGROWTH | 铁甲战士 (Ironclad) | `LFHUXBBDY2NC` | Act 1 - F12 | Nibbits (-44) | Precise Scissors | F6 Fogmog (-33), F8 Slimes (-33) |
| **10** | 15:53 | OVERGROWTH | 静默猎手 (Silent) | `ZEYQR0UGTCDY` | Act 1 - F8 | Phrog Parasite (-55) | Precise Scissors | 全起点强制精英种子 (`MinElites=1`) |
---

## 4. 已定位的核心问题与深度剖析

### 4.1 “好卡拿了但不会打”——战斗出牌逻辑硬伤
用户直观反馈牌组抓取质量提升，但实战战斗表现依旧脆弱。经过日志逐回合排查，定位到以下底层原因：

1. **核心技能牌被压入【Step 7】（普通攻击之后）**：
   - 原脚本将耗费 $>0$ 的功能性技能牌（如《天灾 Catastrophe》(2费)、铁甲战士的《威慑 Tremble》/《嘲讽 Taunt》/《添柴 Stoke》/《战斗专注 Battle Trance》；静默猎手的《致命毒药 Deadly Poison》/《毒雾 Haze》/《加速剂 Accelerant》/《刀刃之舞 Blade Dance》等）全部排在 Step 7（所有的 Strike 之后）。
   - 实战中，回合开始的 3 点能量在 Step 3（防御）和 Step 5/6（普通攻击）被打光。当流程到达 Step 7 时，剩余能量永远为 0，高阶卡牌整局无法打出一次。
2. **伪斩杀陷阱（False Lethal Trap）**：
   - 斩杀逻辑累加了手牌中所有攻击牌的理论伤害，却**未受本回合可用总能量约束**。
   - 例如：手牌有 4 张打击（理论 24 伤），面对 20 血敌人时误判为“本回合必杀”，因而**主动放弃格挡**；实操中玩家只有 3 点能量，打完 3 张打击（18 伤）后能量耗尽，敌人以 2 点血存活并在敌方回合打出致命反杀。
3. **过牌与增益卡时序颠倒**：
   - 抽牌卡或力量/敏捷增益牌若有能量打出，也被安排在攻击牌之后，导致抽出的新卡无能量打出，且攻击未能享受到当回合增益。
4. **过量防御损失抢血节奏**：
   - 面对 6 点攻击，打出 1 张防御（5 挡）后尚差 1 点破防，代码会再打出第 2 张防御抵消这 1 点伤害，白白浪费 4 点溢出格挡和整整 1 点能量，导致剩余能量无法输出。

### 4.2 “泡澡把自己泡死”——多阶段自残事件无底线贪心
- 在第 10 局第 5 层【深渊浴池（Abyssal Baths）】事件中，AI 连续浸泡（Linger）7 次导致血量归零。
- **根因**：事件打分中遗物正收益（+35）始终高于固定扣血惩罚（-25），且未引入基于剩余 HP 的动态红线。无论血量剩余 20 还是 2 点，打分系统都认为扣血换遗物净赚 10 分。

### 4.3 商人与特殊卡包界面问题（已彻底修复）
- **商人直接跳过**：`handle_shop` 读取旧键名 `entries`，而游戏返回键名为 `items`，导致误判商店无货秒发 `proceed`。现已重构 `handle_shop`，支持完整的卡牌/遗物/药水评估与购买。
- **卡包多选卡死**：古神遗物【卷轴匣】触发 `bundle_select` 界面，因缺少专用处理器导致发 `proceed` 陷入死循环。现已实现 `handle_bundle_select`，支持卡包自动打分与确认。

---

## 5. 后续重构路线图与实施方案

### 5.1 战斗出牌引擎（Combat Pipeline）4 阶段重构（已完成）
`handle_combat` 已重构为以下 4 阶段流水线，并基于本地 1,189 局 STS2 真实历史存档校准了全部 5 职业 + 无色卡牌词条（剔除了一代旧卡名）：

1. **阶段 1：首发过牌与能量/星能启动（Draw & Energy/Star Accelerators）**
   - 优先执行 0/1 费过牌牌（如 `Acrobatics`、`Battle Trance`、`Overclock`、`Skim`、`Backflip`、`Prepared`、`Calculated Gamble`、`Stoke`）和产费/产星手段（`Turbo`、`Double Energy`、`Glow`、`Alignment`、`Convergence`、`Invoke`），扩充当回合手牌决策池。
2. **阶段 2：严谨能量与星能约束下的背包斩杀求解器（Knapsack Lethal Solver）**
   - 通过 `solve_lethal_knapsack` 精确搜索当前可用 `energy` 与 `stars` 约束下的手牌子集最高单体伤害（计入敌方格挡 `hp + block` 与多段攻击次数），并在斩杀序列中自动前置易伤卡（如先打 `Bash` / `Tremble` / `Expose` 再打 `Strike`），彻底杜绝“4 张打击但只有 3 费”的伪斩杀陷阱。
3. **阶段 3：前置减伤减益、核心能力与职业引擎技能（Buffs, Debuffs & Engine Skills）**
   - 优先打出虚弱/降力减伤卡（`Neutralize`、`Leg Sweep`、`Piercing Wail`、`Malaise`、`Taunt`、`Enfeebling Touch`）、易伤破甲卡（`Bash`、`Tremble`、`Expose`、`Uppercut`、`Debilitate`）、核心能力牌与职业引擎技能（`Catastrophe`、`Blade Dance`、`Haze`、`Accelerant`、`Glacier`、`Zap`/`Dualcast`、`Dirge`、`Putrefy` 等）。
4. **阶段 4：精细化攻防权衡（Balanced Offense & Defense）**
   - 常规血线允许承受 $\le 2$ 点微量穿甲伤害（健康血线抢血战允许 $\le 4$ 点），避免为 1~2 点残余伤害浪费整点能量打多余 `Defend`，将剩余费用转化为有效输出。

### 5.2 事件自残硬红线与多阶段防贪死锁（已完成）
- 全面覆盖 STS2 事件中的 `"Lose X HP"` 与 `"Take X damage"`（如【深渊浴池 Abyssal Baths】、【滑溜危桥 Slippery Bridge】、【巨型花朵 Colossal Flower】等）描述文本，区分 `"Gain Max HP"` 与 `"Lose Max HP"`。
- 引入防自杀硬锁（伤害 $\ge \text{HP}$ 或扣血后 $\text{HP} \le 10$ 直接惩罚 `-9999`）、多阶段重复选项递减惩罚以及动态血线红线：
$$\text{Penalty} = \begin{cases} -9999 & \text{if } \text{HP} - \text{Dmg} \le 10 \\ -300 & \text{if } \text{HP} \le 20 \text{ or } \frac{\text{HP}}{\text{MaxHP}} \le 0.35 \text{ or } \text{HP} - \text{Dmg} \le 18 \\ -80 & \text{if } \frac{\text{HP}}{\text{MaxHP}} \le 0.55 \text{ or } \text{HP} - \text{Dmg} \le 28 \\ -30 & \text{otherwise} \end{cases}$$

### 5.3 第 2 批次实战新增的 7 项专项优化（已完成）
1. **敏捷/增益牌与药水起防前置**：`Anticipate`、`Footwork`、`Rage`、`Afterimage`、`Hotfix` 及敏捷药水在 `unblocked > 0` 时前置到所有格挡牌之前打出，避免打完 `Defend` 才开敏捷。
2. **死灵术士召唤物 Osty 护盾血量感知**：将 `player.pets` 中存活 Osty 的 `hp + block` 计入 `effective_block`，避免已有高血量 Osty 护盾时过度空打防御。
3. **抢钱地精（Gremlin Merc）后排集火**：将 `FAT_GREMLIN`（+200 优先级）与 `SNEAKY_GREMLIN`（+130 优先级）置顶，优先击杀偷钱逃跑的后排胖地精。
4. **防污染抓牌跳过与跨职业专属体系过滤**：
   - 动态上调抓牌分数门槛（`58 -> 68 -> 76 -> 84`），对所有类型卡牌从第 1 张起施加重复惩罚，并将 30+ 张低胜率过渡卡压至低分段自动跳过；修复了跳卡返回奖励界面后的重复点击死循环。
   - 在 `evaluate_card` 顶部拦截万花筒/跨职业无体系支撑的专属废卡（非摄政王无产星时的 `star_cost`/`Sovereign Blade` 卡、非机器人无球位时的集中/激发卡、非死灵术士无 Osty/灵魂时的消耗卡直接判 `-500` 分）。
5. **全地图 DAG 向前探路、强制精英瓶颈规避与飞靴（Winged Boots）次数守恒（`navigation.py`）**：
   - **强制精英单轨锁死规避**：修复了前期满血时将远处 `Elite` 当作纯正收益（`+85`）导致被锁死在单向强制精英轨道上的问题；对子节点全为 `Elite` 的瓶颈节点施加 `-55` ~ `-150` 惩罚，并从前瞻分中剔除 `Boss (1000)` 距离失真；在 Boss 前（13 层及以后）非满状态时规避可选高危精英。
   - **飞靴（Winged Boots）飞行次数守恒**：比对 `current_position` 的连通 `children`，对需要消耗飞靴跨列飞行的节点施加 `-55` ~ `-85` 守恒惩罚，避免在有直连火堆/问号时白白浪费全部 3 次飞行机会。
   - **前期低金币商店绕路规避**：修复了第 3–4 层仅揣着初始 ~115 金币（买不起遗物）就强行拐进商店并锁死差路线、甚至 `<85` 金币空逛商店的问题。
   - **强制精英前营火强制休养感知**：记录 `next_node_forced_elite`，若火堆下一层必打精英且血量 `< 62%`（或 $\le 40$ 血），优先休养而非锻造。
6. **商店性价比评估（`handle_shop`）**：重构为 `高分遗物/高分卡` $\rightarrow$ `普通优质遗物/契合卡（含打折加分）` $\rightarrow$ `战斗药水` $\rightarrow$ `删牌（仅当有可删诅咒或买完好物且牌库臃肿时）`。
7. **实时 Wiki 升级收益评估器（`evaluate_card_upgrade`）、保留防呆（`evaluate_retain_target`）与战斗技能时序修复**：
   - 接入 `/api/v1/wiki` 实时比对卡牌升级前后的费用差、星耗差、去消耗/加保留词条、产星/产费图标增量与属性数值增幅，移除已有卡重复惩罚。
   - 为卡牌附加保留（Retain / Steady）时，严格剔除 `Ethereal`（虚无）、`Curse`（诅咒）、`Status`（状态）与自带 `Retain` 的卡牌（直接判 `-1000` 分）；修复了 `CHARGE!!` 变形抽牌堆时误变主力升级卡的问题。
   - 修复了摄政王 `Radiate` 在未产星（`(Hits 0 times)`）时 0 伤空打、机器人 `Synchronize` 在 0 球时空打、`Refine Blade` 0 费铸造前置、以及 `Liquid Memories` 药水在第 1 回合空弃牌堆时白白浪费的问题。


### 5.4 第 3 批次实战新增的 10 项保过第一幕与精细化协同修复（已完成）
1. **第一幕双地图（`OVERGROWTH` vs `UNDERDOCKS`）感知、动态精英评估与商店避战**：
   - 通过 `map.boss.id` 自动识别当前第 1 幕属于繁茂之地（`OVERGROWTH`）还是地下船坞（`UNDERDOCKS`），针对 `UNDERDOCKS` 问号高战损特性动态调整权重；避免开局第 1 层盲目踏入连续 4~5 场普通怪车轮战。
   - **动态精英判断**：不再一刀切屏蔽全部第 1 幕精英；当 6 层后血量 $\ge 72\%$ 且已具备一定牌组强度或持有优质战斗药水时（`ready_for_elite`），主动挑战精英获取关键遗物与高阶卡；状态不佳时则规避强制精英单轨。
   - **商店避战与药水补给**：即使金币不多（$\ge 50$ 金），在血量承压时也将商店作为 0 战损安全屋，并主动检查购买商店中的高价值药水。
2. **古神开局（Neow）高收益与变化（Transform）优先级重塑**：
   - 大幅提高高回报与即时战力选项权重（`Arcane Scroll`、`Small/Large Capsule`、`New Leaf` 变化 1 卡、`Leafy Poultice` 扣最大生命变化 1 打 1 防、`Scroll Boxes`、`Hefty Tablet` 选稀有卡），使变化卡牌（`New Leaf 124` / `Leafy Poultice 122`）严格高于单纯删牌（`Precise Scissors 88`），并大幅下调第 1 幕无助力的 `Lava Rock (20)` 与低上限的 `Phial Holster (58)`。
3. **全角色跨卡协同硬门槛与非初始攻击牌密度保障（`cards.py`）**：
   - **Sly（狡黠/弃牌触发）门槛**：仅当牌组中真正的主动弃牌源（`discard_enablers`）$\ge 3$ 张（超出初始 `Survivor` 至少 2 张）时才抓取/购买 `Reflex`、`Tactician`、`Abrasive` 等 Sly 卡，否则直接判 `-200` 分。
   - **毒系引爆门槛**：仅当牌组已有真正上毒卡（`poison_appliers >= 1`）时才抓取 `Bubble Bubble`、`Accelerant`、`Catalyst`、`Mirage`，杜绝无毒空抓。
   - **能力与印牌门槛**：`Subroutine` / `Storm` 强制要求牌组已有 $\ge 2$ 张其他能力牌；`Pillar of Creation` / `Arsenal` / `Supermassive` 强制要求牌组已有 $\ge 2$ 张造牌源（区分铸剑流 `Forge` 与印牌流）。
   - **HP 换收益卡与第 1 幕输出密度**：上调 `Hemokinesis`、`Bloodletting`、`Blood Wall`、`Breakthrough` 等卖血高收益卡评分；单独统计非初始攻击牌数量（`non_starter_attacks`），消除因初始 5 张打击/痛击导致的早期攻击牌误扣分，确保第 1 幕抓够充足输出。
4. **升级评估修复（修复 `Expect a Fight` 虚高）与弃牌防污染（保护 `Ascender's Bane`）**：
   - 修复 `evaluate_card_upgrade` 将 `"for each strength you have"` 误判为直接增加力量属性的问题，对无力量支撑的 `Expect a Fight` 施加 `-55` 升级惩罚，优先升级核心输出与减费卡。
   - 在战斗内执行 `Discard`（弃牌）时：最优先丢弃 `Sly` 卡（`-5000` 触发免费释放），而对 `Ascender's Bane` 及 `Ethereal`（虚无）诅咒/状态牌赋予 `+500` 保护分（留在手牌让其在回合末自动消耗，绝不丢入弃牌堆污染后续洗牌）。
5. **药水栏位动态替换与分层主动使用策略**：
   - 战后领奖与逛商店时，若药水栏已满但新药水评分高出已有最差药水 $\ge 12$ 分，自动调用 `discard_potion` 腾位换上好药水。
   - 战斗中若当前手牌已满足必杀（`already_lethal_all`），严禁浪费任何药水；低质/临时药水（$\le 55$ 分）或满栏药水在受到 $\ge 5$ 点穿甲伤害或怪群开局时主动使用以压低道中战损，高阶药水则留作精英/Boss 或绝境救命。
6. **最小溢出斩杀（低伤卡收残血）、`Orbit` 抢节奏、`Second Wind` 空放拦截与 `Eye with Teeth` 意图管控**：
   - `solve_lethal_knapsack` 优先选用单卡费用最低、伤害溢出最小（`dmg - target_ehp` 最小）的攻击卡收割残血目标，将高伤卡留给高血量敌人。
   - 将 `Orbit`、`Subroutine`、`Inflame`、`Furnace` 等核心引擎能力前置到 1 费过牌技能之前（Stage 1A-5），只要当回合不致死且净收益大于战损即尽早开出积累计数。
   - `Second Wind` 在手牌中没有其他非攻击牌（`other_non_atks == 0`）时严禁打出；`Fogmog` 战中的 `Eye with Teeth` 若处于非眩晕的塞状态牌意图，允许在 Stage 2 用单张 1 费低伤卡（$\le 9$ 伤）精准点破眩晕。
   - 主动打出 `Beckon`（回合末无视护甲扣 6 HP）、`Toxic` 与剩余能量下的 `Slimed` 清洁卡组；将手牌中 `Infection`、`Burn` 等回合末状态/诅咒伤害与 `DeathBlow` 意图纳入 `incoming_damage` 触发格挡。
7. **删卡/变卡全牌组留存价值评估器（`evaluate_deck_card_retention`）**：
   - **特殊卡硬保护（`+10000` 分，永不删、永不变）**：`Quest` 任务卡（`Spoils Map`、`Dowsing`、`Byrdonis Egg`、`Lantern Key`）、`Guilty`（5 场战斗后自动移除的诅咒，留待自删）、`Ascender's Bane` 及 `Eternal` 卡牌。
   - **诅咒只删不变**：变卡时（`is_transform=True`）所有诅咒卡赋 `+10000` 分严禁变化；删卡时恶意诅咒赋 `-800 ~ -900` 分优先删除。
   - **基础打击随层数与抓牌动态贬值 + 0 协同废卡优先清理**：未升级基础 `Strike` 初始留存分为 `8`（低于基础 `Defend` 的 `18`），并随层数与已抓非初始攻击牌数量递减；跨卡协同为负的死卡（如无毒时的 `Bubble Bubble`、无弃牌时的 `Reflex`）留存分降至 `-50` 最优先被删/变。
8. **主怪斩杀锁死与 2 代全战斗机制（毒、Doom、充能球、能力、遗物、药水）纳入斩杀与防御求解**：
   - **主怪斩杀置顶锁死**：只要非爪牙主怪本回合可被击杀（`lethal_main_lock`），立即锁死主怪并在检查 `Enthralled` 后直接置顶执行斩杀序列，绝不因 Stage 1 过牌/能力牌抢费或爪牙残血加分而分流伤害。
   - **毒（`PoisonPower`）vs 灾厄（`DoomPower`）时序区分**：毒在敌方回合初（出手前）无视格挡结算（计入 `Accelerant` 额外触发次数、`Outbreak` 立即触发、`Snecko Skull`），毒杀成立时敌方攻击意图归零；**Doom 在敌方回合末（出手后）结算**，因此对已满足 `HP <= Doom` 的敌人**完整保留其攻击意图并在当回合做好防御**，同时停止对其浪费多余攻击牌。
   - **故障机器人 2 代充能球（`Glass` / `Lightning` / `Dark` / `Frost` / `Plasma`）与药水/能力/遗物伤害**：全面计入玻璃球全体被动/激发、闪电球被动/激发（含 `Tesla Coil` 定向触发、`Shatter` 全球双倍激发、`Thunder` 加伤、`Gold-Plated Cables`、`Consuming Shadow` 及满槽挤出激发）、黑暗球锁最低血量激发、冰球回合末自动格挡，以及战斗攻击/上毒/易伤药水协同斩杀（`Potion-Assisted Lethal`）。
9. **对局记录与日志分离（`STS2 Losses Recap/` 与 `logs/`）**：
   - 运行日志自动按批次写入 `./logs/log_batch_N.log`。
   - 战败时 `write_loss_recap()` 自动将每局客观基本信息（开始时间、职业、种子、止步层数、战败原因、开局遗物、抓牌记录、事件选择、道中大战损）追加至 `./STS2 Losses Recap/recap_batch_N.md`（每 10 局一个文件）。

### 5.5 在线统计自校准与批次级策略进化引擎（`sts2_auto/adaptive.py` + `strategy_params.json`）（已完成）
无需训练复杂神经网络模型，在保留启发式专家系统可解释性的基础上，实现了**单局在线校准 + 10 局批次进化与自动回滚**的双层自适应闭环：

1. **核心策略超参数外部化（`strategy_params.json`）**：
   - 将散落在各模块中的硬编码阈值统一收拢至 `strategy_params.json` 的 `macro_params`：包括第 1 幕营火休养血线（`rest_hp_threshold`）、第 2 幕休养血线（`act2_rest_hp_threshold`）、Boss/强制精英前休养血线、挑战精英最低血线与牌组强度（`elite_min_hp_pct` / `elite_min_deck_power`）、按牌库厚度递增的跳牌分数门槛（`card_skip_thresholds`）、重复抓牌惩罚倍率（`duplicate_penalty_scale`）、事件扣血谨慎系数（`event_hp_loss_caution_scale`）及早期商店补牌金币阈值（`shop_hungry_gold_threshold`）。
2. **单局 `.run` 遥测驱动的 EMA + UCB 在线权重自校准（`update_from_run_telemetry`）**：
   - 每局结束（无论战败触发 `write_loss_recap` 还是胜利触发 `record_victory_telemetry`），自动解析 `.run` 存档中的逐层遥测数据（`map_point_history`）。
   - **局部战损差值 + 全局推进层数双信号更新**：结合各职业历史基准推进层数（`avg_floor`）与抓牌后 5 层内的场均战斗掉血差值（`avg_combat_dmg`），通过指数滑动平均（EMA）动态修正 `learned_card_deltas`（限幅 `[-28, +28]`）、`learned_ancient_deltas`（古神遗物，限幅 `[-22, +22]`）与 `learned_event_deltas`（事件选项，限幅 `[-30, +20]`），并叠加随采样次数衰减的 UCB 好奇心探索项。
   - **高危怪群集火自适应提权（`learned_enemy_focus_deltas`）**：对道中造成高额战损或终结对局的普通/精英怪（如 `FOGMOG`、`CORPSE_SLUGS`、`NIBBITS` 等）自动累加目标集火权重，实时反馈至 `combat.py` 的 `enemy_priority`。
3. **10 局批次（Batch）宏观参数自动调优与退步回滚（`evolve_macro_strategy_on_batch_complete`）**：
   - 每满 10 局完成一个批次时，自动计算批次综合适应度 `fitness = avg_floor + 8.0 * act1_boss_rate - 0.12 * avg_major_dmg`。
   - **守护护栏与退步回滚（Rollback）**：若当前批次适应度相较历史最优批次（`best_batch_snapshot`）回落超过 `2.2` 分，自动将 `macro_params` 回滚至历史最优快照；否则根据本批次主导败因（道中战损阵亡率、Boss 战败北率、臃肿牌库占比、事件自残占比）在安全边界 `MACRO_BOUNDS` 内自动微调休养血线、跳牌门槛与事件扣血惩罚。
   - 已通过 `python3 -m sts2_auto.adaptive` 预加载前 34 局历史复盘完成冷启动校准。


### 5.6 零延迟卡牌重做检测与战斗内单回合束搜索（Turn-level Beam Search）（已完成）
1. **零延迟卡牌重做（Rework）结构指纹检测与纯动态语义平替（`adaptive.py` + `cards.py`）**：
   - `compute_card_semantic_signature` 提取不受升级数值或力量/敏捷增益干扰的**结构化机制指纹**（`<CardType>|<sorted_mechanic_tags>`，涵盖 `dmg/aoe/blk/draw/discard/sly/energy_gen/star_gen/star_spend/forge/vuln/weak/poison/doom/channel/evoke/focus/strength/dexterity/osty/soul/retain/ethereal/self_dmg`）。
   - `check_and_handle_card_rework` 在首次见到卡牌时比对 `strategy_params.json["card_signatures"]` 与 `STATIC_EXPECTED_ROLES`。一旦游戏补丁重做了同名卡牌的核心用途（如能力牌改攻击牌、格挡牌改为自残牌），**当场零延迟标记至 `reworked_cards`、清空旧版本 `learned_card_deltas` 历史偏差，并自动切换至 `evaluate_card_dynamic_semantics` 纯动态文本语义评分 + UCB 探索**。
2. **战斗内单回合束搜索与状态置换表推演引擎（`combat.py: beam_search_best_turn_action`）**：
   - 在 `handle_combat` 中引入束宽 `beam_width=24`、最大深度 `max_depth=6` 的单回合前向状态树束搜索（配合 `state_signature` 置换表去重，峰值内存仅 ~200 KB）。
   - 统一在虚拟盘面中推演**先挂易伤再打输出**、**先开敏捷/狂怒再打防御/攻击**、**先打产星牌解锁同回合耗星牌**、**先点杀高攻怪直接归零其当回合伤害以省去多余防御**、**虚弱/降力减伤与格挡的非线性权衡**、**地精大块头（Nob）技能激怒惩罚**以及 **Osty 召唤物连招顺序**；遇到抽牌卡时采用“截断重搜（Rollout on Observation）”策略，打出抽牌卡获得新观察后立即基于最新手牌重搜。

---

## 6. 快速启动与验证方式

进入项目目录后，在游戏启动并进入主界面的前提下执行（可传入目标局数，日志会自动按每 10 局批次追加写入 `logs/log_batch_N.log`，战败对局基本信息记录在 `STS2 Losses Recap/recap_batch_N.md`）：
```bash
cd "$HOME/Coding/games/STS2 AI Player"
python3 -u autoplay.py 10
```
脚本将全自动处理主菜单导航、随机职业选择、Ascension 10 判定、全流程攻略以及复盘与日志自动分批归档。

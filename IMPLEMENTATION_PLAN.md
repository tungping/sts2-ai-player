# 《杀戮尖塔 2》AI 爬塔脚手架全仓审计修复实施计划（Audit Remediation Plan）

> **文档定位与范围**：基于 2026-11-20 全仓深度代码审计编制（覆盖 Python 引擎与 CLI 约 24.8K LOC、C# `STS2_MCP` 模组约 10.3K LOC、20 个测试文件 / 180 项单测、文档、运行日志、对局复盘及参数文件；当前《杀戮尖塔 2》基准版本为 `v0.113.1`）。
> 本文档已彻底清空旧版 `v2.7.0` M7A/M7B 实施记录，替换为 **4 个阶段 / 5 个检查点（`CP1`–`CP5`）、共 16 项修复任务（`FIX-01` ~ `FIX-16`）**。

> [!IMPORTANT]
> ⚠️ **给实施 Agent 的流转与检查点审计规范（必读）**：
> 1. **单项独立提交、按检查点（`CP1`–`CP5`）合批审计**：不再每修完 1 项就停机。同一检查点内按依赖顺序逐项实施；每完成一项修改与回归单测并确认 `python3 -m unittest discover -s tests` 100% 通过后，建议按单项做**独立 `git commit`**（保持 diff 粒度清晰、便于单点回滚），同时在下方台账将该项“当前状态”更新为 `[已完成，待本批审计]`，随后**直接推进本检查点下一项，无需停机等待**。
> 2. **共享底座与 3 条解耦主线**：
>    - **共享底座（`CP1` 前半）**：`FIX-01 → FIX-02`（先完成 Python 3.9–3.13 导入兼容、空值保护与离线测试隔离，避免后续单测继续向实盘 JSON 写入测试数据）。
>    - **Track A · 战斗引擎线（`CP2`）**：`FIX-05 → FIX-06 → FIX-07 → FIX-08`（围绕 `combat_engine.py` 束搜索 `sim` 结构，内部强串行，与局外/C# 解耦）。
>    - **Track B · 局外与 CLI 线（`CP1` 后半 + `CP4`）**：`FIX-03 → FIX-04`（随 `CP1` 收口）→ `FIX-12 → FIX-13`（`CP4`）。
>    - **Track C · C# 模组线（`CP3`）**：`FIX-09 → FIX-10 → FIX-11`（与 Python 源码零文件冲突，可随时独立推进或与 Python 主线并行；仅需在 `CP3` 收口时统一执行一次 `./scripts/deploy_mod.sh` 并提醒用户**重启一次游戏客户端**）。
>    - **汇合收口线（`CP5`）**：`FIX-14 → FIX-15 → FIX-16`（须在 `CP1`–`CP4` 合并后串行推进；`FIX-16` 巨型函数拆分与文档收口必须垫底）。
> 3. **仅在检查点收口停机集中审计（共 5 次）**：到达每个检查点收口项（**`FIX-04`**、**`FIX-08`**、**`FIX-11`**、**`FIX-13`**、**`FIX-16`**）时，汇总本批全部提交、改动文件、测试/构建结果并**立即停机等待集中审计**。其中 3 个高风险架构节点须在对应批次汇报中重点列明核对要点：
>    - **`FIX-05`**（`CP2`）：束搜索 `sim` 实时格挡 / EOT 自动格挡拆分与即时反伤/自损模型；
>    - **`FIX-10`**（`CP3`）：Python↔C# 跨层 JSON 字段与 6+ 类选单索引契约；
>    - **`FIX-16`**（`CP5`）：`combat_engine.py` 拆分子模块与对外门面导出兼容性。
>    仅当审计方审查通过并将该批各项状态更新为 `[✅ 已通过审计]`（且按 `.agents/AGENTS.md` 完成提交卫生检查）后，方可启动下一检查点（或在并行合入后推进 `CP5`）。
> 4. **阻塞上报机制**：若实施过程中发现外部阻塞、真值缺失或与本计划假设存在冲突，立即将该项状态标记为 `[阻塞，待重新规划]` 并如实说明定位与选项，严禁擅自臆测或绕过。

---

## 一、修复台账与状态流转表（Fix Status Table）

### 依赖拓扑与检查点划分

```mermaid
flowchart LR
    CP1["CP1 底座与基础修复: FIX-01 → FIX-02 → FIX-03 → FIX-04"] --> CP2["CP2 战斗引擎线: FIX-05 → FIX-06 → FIX-07 → FIX-08"]
    CP1 --> CP4["CP4 局外与CLI线: FIX-12 → FIX-13"]
    CP3["CP3 C#模组线 (可与Python并行): FIX-09 → FIX-10 → FIX-11"]
    CP2 --> CP5["CP5 合规/提速/重构收口: FIX-14 → FIX-15 → FIX-16"]
    CP4 --> CP5
    CP3 --> CP5
```

- **串行合批推荐节奏（5 个检查点）**：`CP1`（`FIX-01 → 02 → 03 → 04`，其中 `FIX-01 + FIX-02` 先完成兼容底座与离线测试隔离，止住实盘 JSON 测试污染）→ `CP2`（`FIX-05 → 06 → 07 → 08`）→ `CP3`（`FIX-09 → 10 → 11`）→ `CP4`（`FIX-12 → 13`）→ `CP5`（`FIX-14 → 15 → 16`）。
- **三线并行加速节奏**：先完成共享底座 `FIX-01 + FIX-02` 后，**战斗线（`FIX-05..08`）**、**局外/CLI 线（`FIX-03+04 → 12 → 13`）**、**C# 模组线（`FIX-09..11`）** 可在独立工作区并行推进；三线合并后串行收口 `CP5`（`FIX-14 → 15 → 16`）。

| 编号 | 优先级 | 检查点 | 所属阶段 | 修复主题与核心涉及文件 | 验收单测 / 验证方式 | 当前状态 |
| :--- | :---: | :---: | :---: | :--- | :--- | :---: |
| **`FIX-01`** | `P0` | `CP1 (1/4)` | Phase 1<br>止血与隔离 | Python 3.9–3.13 缺失 `typing` 导入、`get_profile()` 职业规范化、`FoolProfile.max_hp=77` 及空值/裸索引防崩溃<br>(`combat_engine.py`, `event_engine.py`, `profiles/__init__.py`, `profiles/fool.py`, `state.py`, `session_cache.py`, `adaptive.py`, `context_compiler.py`) | 新增回归单测 + AST Py3.9 注解扫描 + 全量单测 | `[已完成，待本批审计]` |
| **`FIX-02`** | `P0` | `CP1 (2/4)` | Phase 1<br>止血与隔离 | 测试完全离线隔离、清理实盘污染参数、运行日志补齐 `model_version` 与修复 `get_latest_run_data`<br>(`state.py`, `adaptive.py`, `config.py`, `autoplay.py`, `tests/*`, 清理运行时 JSON) | 离线 HTTP/盘 I/O 零触达断言 + 全量单测 | `[已完成，待本批审计]` |
| **`FIX-03`** | `P0` | `CP1 (3/4)` | Phase 1<br>止血与隔离 | 根治 4 类致命子串误杀与卡牌估值公式错误（`STATUS_AND_CURSE_IDS` 精确匹配、`"star"` 误杀 `"start"`、`"turn "` 误杀 `"return "`、`SLIPPERY_BRIDGE`、伤害 `max(2, hits)` 翻倍、`is_aoe`/`osty_damage`、`" ".join(leap_summary)`、附魔双算）<br>(`draft_engine.py`, `context_compiler.py`, `event_engine.py`, `route_shop_engine.py`, `profiles/regent.py`) | 新增回归单测 + 全量单测 | `[已完成，待本批审计]` |
| **`FIX-04`** | `P0` | `CP1 (4/4 收口)` | Phase 1<br>止血与隔离 | 注入路由防劫持、跨进程缓存持久化、原子写盘与跨幕交接修复<br>(`autoplay.py`, `session_cache.py`, `adaptive.py`, `state.py`) | 新增回归单测 + 全量单测 | `[已完成，待本批审计]` |
| **`FIX-05`** | `P0` | `CP2 (1/4 · 架构重点)` | Phase 2<br>战斗引擎精度 | 束搜索拆分实时格挡与 EOT 自动格挡、即时结算 Thorns/Galvanic 及 `Orichalcum`/`Entrench`/自损剪枝修复<br>(`combat_engine.py`) | 新增回归单测 + 全量单测 | `[已完成，待本批审计]` |
| **`FIX-06`** | `P0` | `CP2 (2/4)` | Phase 2<br>战斗引擎精度 | Defect 充能球 `eot_dmg` 动态刷新、Poison/Doom 与己方 EOT 结算时序、复活 Boss 守卫与 `solve_lethal_knapsack` 修复<br>(`combat_engine.py`) | 新增回归单测 + 全量单测 | `[待实施]` |
| **`FIX-07`** | `P0/P1` | `CP2 (3/4)` | Phase 2<br>战斗引擎精度 | 多怪束搜索打尸体/AoE/触发伤修正、单卡公式精度（`Song Path`/`Violent Chord`、`Maul`、`Second Wind`/`Fiend Fire`、`Flex`、`Body Slam`/`Time's Up`、`Shiv`/易伤/`Intangible`/`Rage`/`Malaise+`/负属性）与主动药水护栏<br>(`combat_engine.py`) | 新增回归单测 + 全量单测 | `[待实施]` |
| **`FIX-08`** | `P0/P1` | `CP2 (4/4 收口)` | Phase 2<br>战斗引擎精度 | `CombatSequenceExecutor`（透传愚者资源与 `facing`、多怪击杀保计划、护栏与中断）、`semantic_sieve.py`（括号双算/极性反转/词边界/`Stretch`/`Evoke`）与 `monster_engine.py`（`entity_id`、原生 `ENRAGE`+`ARTIFACT` 替换一代 `G-Nob`、空格 Boss 名）<br>(`turn_planner.py`, `semantic_sieve.py`, `monster_engine.py`, `combat_engine.py`) | 新增回归单测 + 全量单测 | `[待实施]` |
| **`FIX-09`** | `P0/P1` | `CP3 (1/3)` | Phase 3<br>C# 模组加固 | C# `STS2_MCP` HTTP 安全（收紧 CORS、保护删档接口、限体/类型校验）、主线程超时与退场清理、单人主线程联机权威守卫、Compendium 线程安全与 Wiki 防卡顿<br>(`McpMod.cs`, `McpMod.Profile.cs`, `McpMod.Actions.cs`, `McpMod.Compendium.cs`, `McpMod.Wiki.cs`, `McpMod.Helpers.cs`) | `./scripts/deploy_mod.sh` 或 `dotnet build` 编译通过 | `[待实施]` |
| **`FIX-10`** | `P0/P1` | `CP3 (2/3 · 架构重点)` | Phase 3<br>C# 模组加固 | C# `STS2_MCP` 状态与动作契约对齐（补 `run.seed`/`build_id`/`character_id`、牌堆补 `id`/`type`/`is_upgraded`/`enchantment`、`card_select` 补数量上限、修 `"Otsy"` 与 `BuildPowersState` 异常丢状态、修 `ExecuteSkipCardReward` 静默点 Skip、6 类选单索引对齐、`ResolveTarget`、`ExecuteProceed`、Enchant 预览与排序容差）<br>(`McpMod.StateBuilder.cs`, `McpMod.Actions.cs`, `McpMod.Helpers.cs`) | 编译通过 + 跨层 JSON 契约核对 | `[待实施]` |
| **`FIX-11`** | `P0/P1/P2` | `CP3 (3/3 收口)` | Phase 3<br>C# 模组加固 | C# 联机商店死循环与状态对齐、`SettingsUI` 防悬空节点崩溃、菜单检测顺序与 `Formatting.cs` 修复、部署脚本与 `.csproj` 加固<br>(`McpMod.MultiplayerState.cs`, `McpMod.MultiplayerActions.cs`, `McpMod.SettingsUI.cs`, `McpMod.Formatting.cs`, `McpMod.StateBuilder.cs`, `McpMod.Actions.cs`, `scripts/deploy_mod.sh`, `STS2_MCP.csproj`) | `./scripts/deploy_mod.sh` 编译部署 + 一次性提醒重启游戏 | `[待实施]` |
| **`FIX-12`** | `P0/P1/P2` | `CP4 (1/2)` | Phase 4<br>局外/合规/收口 | 局外流程全边界修复（未就绪商店、`shop_plan` 索引漂移与 `CARD_REMOVAL`、`Miniature Tent` 营火死循环、奖励循环内丢药水与 `SOZU`、假商低血 `Foul Potion` 与多步队列、事件 `event_name`/`body` 与 Pay Gold、选牌 `target_card_id` 优先级与 `is_up_to` 跨帧、手牌 `"put"` 与诅咒强留、先古 Act 1 劫持 `DARV`、Driftwood 复位与显式 `Skip`）<br>(`route_shop_engine.py`, `event_engine.py`, `draft_engine.py`, `context_compiler.py`) | 新增回归单测 + 全量单测 | `[待实施]` |
| **`FIX-13`** | `P1/P2` | `CP4 (2/2 收口)` | Phase 4<br>局外/合规/收口 | CLI/菜单/结算/`watch` 鲁棒性与自适应校准修正（菜单 `continue` 尊重 `yield_for_agent`/`--auto-start`、`game_over` 防吞点击、`watch`/`watch-ooc` 防双复盘、`run_continuous` 30 次熔断、CLI JSON 异常兜底与参数校验、`adaptive.py` 停止覆写单职业参数与修正三幕 Act/掉血阈值、`% 17` 幕内楼层修正、`act_boss` 跨幕清零与双 Boss）<br>(`autoplay.py`, `adaptive.py`, `state.py`, `route_shop_engine.py`, `monster_engine.py`) | 新增回归单测 + 全量单测 | `[待实施]` |
| **`FIX-14`** | `P1` | `CP5 (1/3)` | Phase 4<br>局外/合规/收口 | 全仓 STS1 遗留词条彻底清零与静态扫描器统一升级（清除一代 `G-Nob`/`A Thousand Cuts`/`Metallicize`/`Flight`/`Shackled`/`PARASITE`/`PAIN`/`ambrosia`/`cultist`/`steroid`/`fear`/`LOOTER`/`SLAVER`/`Disarm`/`Carnage`/一代怪/虚构卡；合并扫描器覆盖 `.py`/`.cs`/文档；修复空壳/假测试）<br>(`combat_engine.py`, `monster_engine.py`, `event_engine.py`, `draft_engine.py`, `adaptive.py`, `tests/*`) | 全仓零 STS1 静态门禁 + 全量单测 | `[待实施]` |
| **`FIX-15`** | `P1/P2` | `CP5 (2/3)` | Phase 4<br>局外/合规/收口 | 补齐核心盲区测试并将全量离线测试压回 `< 0.5s`（新增 `shop_plan` 漂移、损坏缓存、`watch`/`watch-ooc` 异常与复盘、CLI 错码、`handle_crystal_sphere`、跨层契约单测；优化 `SessionCache` 写盘与 `handle_map` O(N²) 牌组画像重算）<br>(`tests/*`, `session_cache.py`, `route_shop_engine.py`) | `python3 -m unittest discover -s tests` 100% 通过且耗时 `< 0.5s` | `[待实施]` |
| **`FIX-16`** | `P2/P3` | `CP5 (3/3 收口 · 架构重点)` | Phase 4<br>局外/合规/收口 | 文档一致性收口、版本同步与工程债清理（统一 `README.md`/`SKILL.md`/`handover.md`/`.gitignore`、版本号对齐 `v0.113.1`、清理死代码与未用导入、拆分 `combat_engine.py` 巨型函数并校验门面导出）<br>(`README.md`, `.agents/skills/sts2-climb/SKILL.md`, `handover.md`, `.gitignore`, `sts2_auto/*`, `autoplay.py`) | 文档契约校验 + 全量单测 + `git status` 洁净检查 | `[待实施]` |

---

## 二、实施铁律（Iron Rules）

1. **【铁律 1：按检查点合批推进、单项独立提交、收口停机待审】**
   - 同一检查点内每完成一项 `FIX-XX` 及其测试验证后，立即将台账中对应状态更新为 `[已完成，待本批审计]` 并建议独立 `git commit`，随后直接推进本批下一项；到达检查点收口项（`FIX-04`、`FIX-08`、`FIX-11`、`FIX-13`、`FIX-16`）或遇到阻塞时，立即停机等待审计方批量审查与放行。
2. **【铁律 2：严格限定《杀戮尖塔 2》（STS2）原生范围与真值】**
   - 所有卡牌、遗物、药水、敌人、事件与机制的修改必须严格以本地游戏模组百科（`http://127.0.0.1:15526/api/v1/wiki`）、本机安装客户端的 `sts2.dll` / `Slay the Spire 2.pck` 或权威 STS2 数据库为准。严禁混入一代词条，严禁主观臆测或生造效果。
3. **【铁律 3：零外部 LLM API 调用 & 纯 Python 3.9+ 标准库】**
   - 脚手架内严禁引入任何外部大模型请求或第三方 `pip` 依赖；同时所有 Python 类型注解必须在 Python 3.9–3.15 全版本下可直接导入运行。
4. **【铁律 4：C# 模组构建-部署-重启告知闭环】**
   - 在 `CP3`（`FIX-09` ~ `FIX-11`）推进期间，每修改完一项须执行 `./scripts/deploy_mod.sh`（或 `dotnet build`）校验编译通过；待 `CP3` 收口（`FIX-11` 完成）时统一执行 `./scripts/deploy_mod.sh` 部署并在汇报中**一次性明确提醒用户重启《杀戮尖塔 2》客户端**以加载新版 DLL（在确认重启生效前，严禁对未重启的实机进程进行联调验证或误判修复失败）。
5. **【铁律 5：回归单测真实有效、严格离线隔离、工作区零污染】**
   - 严禁编写自写循环/空断言伪测试；严禁在测试中触发真实 HTTP 请求或 `time.sleep`；严禁向真实 `logs/`、`STS2 Recap/`、`.session_cache.json`、`strategy_params.json`、`sts2_auto/params/*.json` 写入测试数据；最终全套测试目标耗时 `< 0.5s`。
6. **【铁律 6：提交卫生门禁】**
   - 任何提交前必须检查 `git status`，严禁将 `.session_cache.json`、临时调试日志或无关运行时文件夹带进代码提交。

---

## 三、分阶段详细修复规范与验收标准

---

### Phase 1：紧急止血、数据隔离与基础正确性（`FIX-01` ~ `FIX-04` · 检查点 `CP1`）

> [!NOTE]
> **`CP1`（底座与基础修复：`FIX-01 → FIX-02 → FIX-03 → FIX-04`）**：先以 `FIX-01`、`FIX-02` 打通 Python 3.9–3.13 兼容与离线测试隔离（避免后续单测继续向实盘 JSON 写入测试数据），再推进 `FIX-03`、`FIX-04`，全部完成后在 `FIX-04` 收口停机集中审计。

#### `FIX-01`（`CP1 · 1/4`）：Python 3.9–3.13 启动兼容性、`get_profile()` 规范化与基础空值防崩溃

- **涉及文件与定位**：
  - `sts2_auto/core/combat_engine.py:423, 508, 2289, 2341`
  - `sts2_auto/core/event_engine.py:1-41, 43, 59`
  - `sts2_auto/profiles/__init__.py:26-30`、`sts2_auto/profiles/fool.py:12`
  - `sts2_auto/state.py:487, 501, 552, 562-563, 575`
  - `sts2_auto/core/session_cache.py:59, 60, 103`
  - `sts2_auto/adaptive.py:398`
  - `sts2_auto/core/context_compiler.py:480`
- **问题根因与现状**：
  1. `combat_engine.py`（使用 `Tuple`）与 `event_engine.py`（使用 `Any`、`List`）均未从 `typing` 导入对应类型符号且未启用 `from __future__ import annotations`，在 Python 3.15（PEP 649）外的所有 Python 3.9–3.13 环境导入即报 `NameError`。
  2. `get_profile()` 直接对原始字符串做字典查表，实机下发 `"The Fool"`/`"The Ironclad"` 或中文职业名时全数回落 `_DEFAULT_PROFILE`，导致全 6 个职业画像的 `score_card_residual()` 成为死代码；且 `FoolProfile.max_hp` 误写为 `75`（实机为 `77`）。
  3. `state.py` 解析 `.run` 文件多处对 `players` / `player_stats` / `rooms` 直接 `[0]` 索引且未防 `model_id` 为 `None`；`session_cache.py` 中 `int(player.get("hp", 0))` 遇显式 `None` 抛 `TypeError`；`adaptive.py:398` 遇 `act=""` 抛 `ValueError`；`context_compiler.py:480` 遇 `state["fake_merchant"] = None` 抛 `AttributeError`。
- **具体修改要求**：
  1. 在 `combat_engine.py` 补全 `from typing import Tuple`（或 `from __future__ import annotations`），在 `event_engine.py` 补全 `from typing import Any, List`（同时确保所有 Python 源码无未定义注解引用）。
  2. 在 `sts2_auto/profiles/__init__.py:get_profile()` 中调用 `normalize_char_key(character)` 进行职业名规范化匹配（兼容 `"The Fool"` / `"CHARACTER.FOOL"` / `"愚者"` 等）；将 `sts2_auto/profiles/fool.py` 中 `FoolProfile.max_hp` 修正为 `77`。
  3. 加固所有裸索引与空值强转：`.run` 列表安全取首元素并防 `None`；`session_cache.py` 改用 `int(player.get("hp") or 0)`（`max_hp`、`energy` 同理）；`adaptive.py:398` 安全解析非整数 `raw_act`；`context_compiler.py:480` 改为 `(state.get("fake_merchant") or {}).get("shop") or {}`。
- **验收标准与状态更新提醒**：
  - 新增单测覆盖：`typing.get_type_hints()` 对相关函数无 `NameError`；AST 扫描确认所有 `.py` 文件的注解引用在 Python 3.9–3.13 下无未导入符号；`get_profile("The Fool")` 返回 `FoolProfile`（`max_hp == 77`）；空 `players`/`None` 字段调用不崩溃。
  - 全量 `python3 -m unittest discover -s tests` 通过后，将 `FIX-01` 状态更新为 `[已完成，待本批审计]`（建议独立 `git commit`），随后直接推进 `FIX-02`（优先完成测试离线隔离）。

---

#### `FIX-02`（`CP1 · 2/4`）：测试完全离线隔离、清理实盘污染参数、日志合规与 `.run` 文件解析修复

- **涉及文件与定位**：
  - `sts2_auto/state.py:137-144, 219-239, 401-439, 604-783`
  - `sts2_auto/adaptive.py:550-679`
  - `sts2_auto/config.py:9`
  - `autoplay.py:637-641, 2425-2426`
  - `tests/test_audit_step3.py:37-53, 376`、`tests/test_m5_e2e_scaffold.py:460-536`、`tests/test_m6_recap_and_compaction.py:1015-1089`、`tests/test_m8_live_bugfixes.py:1031-1058, 2034-2056, 3308`、`tests/test_v29_bugfixes.py:525`
  - 本机未跟踪运行时文件：`strategy_params.json`, `sts2_auto/params/shared_knowledge.json`, `sts2_auto/params/fool_params.json`（清理污染种子）
- **问题根因与现状**：
  1. 3 个单测（种子 `FOOL_WIN_ZERO_HP`、`ARCH_WIN_HP`、`HANDOFF_SEED`）直接触发真实 `update_from_run_telemetry`，已向实盘 `strategy_params.json`、`shared_knowledge.json`、`fool_params.json` 写入虚假记录（使愚者 Batch 1 进化包含 30% 假测试数据）。
  2. `test_audit_step3.py:37-53` 用 `side_effect=AssertionError(...)` 拦截 `urlopen`，但 `get_wiki_card` 的 `except Exception: pass` 静默吞掉 `AssertionError`，导致测试虚假通过；全套测试实际发出了 9 次真实 Wiki HTTP 请求与 50 次本机 Steam 历史目录 `os.walk`。
  3. `get_latest_run_data` 在 `target_seed == ""` 时跳过 180 秒过期检查（且因实机缺 `run.seed` 极易错配旧 `.run` 文件）；`base_dirs` 未去重嵌套目录导致文件重复入列；`config.py:9` 硬编码特定用户个人 macOS 路径与 Steam64 ID。
  4. `get_wiki_card` 遇网络超时永久将 `WIKI_CARD_CACHE[key]` 写死为 `None`，且 `cname=""` 可能误命中。
  5. 运行日志（`logs/log_batch_<N>.log`）**完全缺失 `model_version`**（违反 `AGENTS.md` §2）；且 `write_run_recap` 先写入第 10 局复盘再写日志，导致第 10 局结案与演化日志被错写进 `log_batch_<N+1>.log`；每次 `log()` 还重复全量读盘解析 `recap_batch_<N>.md`。
- **具体修改要求**：
  1. 在 `state.py` / `adaptive.py` 建立严格的测试隔离边界：当检测到运行在测试模式、传入临时 `recap_dir`、或环境变量/路径重定向生效时，绝不写入真实 `STRATEGY_PARAMS_PATH` / `SHARED_KNOWLEDGE_PATH` / `PARAMS_DIR`；为上述测试补齐临时参数路径隔离并清理本机运行时 JSON 中的 3 个测试伪种子与对应统计污染。
  2. 修复 `test_audit_step3.py:37-53` 离线门禁（直接捕获并计数 `urlopen`/`api_get`/`get_latest_run_data` 调用次数为 `0`，不依赖未被捕获的异常类型），并在那 9 处 Wiki HTTP 测试及 50 处 `get_game_version`/`write_run_recap` 测试中正确 mock `get_wiki_card` 与 `get_latest_run_data`。
  3. 修复 `get_wiki_card`：区分网络异常与 404/空结果，网络异常不写入永久 `None` 缓存；安全处理 `cid`/`cname` 空值。
  4. 修复 `get_latest_run_data`：按 `os.path.realpath` 归并根目录避免重复遍历（并兼容环境变量/跨平台常见 Steam 路径，移除硬编码私人路径）；无 `target_seed` 时也强制执行合理的过期窗口（如 180s）避免套用陈旧 `.run` 文件；有 `target_seed` 且未命中时严禁回退返回明确不匹配的其他种子 `.run` 文件。
  5. 在 `autoplay.py:637-641` 与 `state.py:778` 的日志行中显式写入 `Model: <model_version>`；在 `write_run_recap` 中先确定当前局所属 `batch_num` 并在写入第 10 局结案/进化日志后再切批次（或显式传入写入同一 `log_batch_<batch_num>.log`）；缓存活跃批次号而非每行 `log()` 都全量重读 `recap_batch_*.md`。
- **验收标准与状态更新提醒**：
  - 验证全量测试期间 `urllib.request.urlopen` 与真实 Steam 目录遍历调用次数为 `0`，且测试前后实盘 `strategy_params.json`、`sts2_auto/params/*.json`、`logs/`、`STS2 Recap/`、`git status` 均无任何改动或写入；验证日志输出包含真实 `model_version` 且第 10 局结案日志落在对应批次日志中。
  - 全量测试通过后，将 `FIX-02` 状态更新为 `[已完成，待本批审计]`（建议独立 `git commit`），随后直接推进 `FIX-03`。

---

#### `FIX-03`（`CP1 · 3/4`）：根治 4 类致命子串误杀与局外卡牌估值公式错误

- **涉及文件与定位**：
  - `sts2_auto/core/draft_engine.py:248-255, 290, 415, 474, 495-543, 565, 582-617, 1024, 1052, 1114-1123, 1198, 1287`
  - `sts2_auto/core/context_compiler.py:70`
  - `sts2_auto/core/event_engine.py:1040-1045, 1556, 1809, 2102, 2120-2121, 2319, 2357, 2404, 2434`
  - `sts2_auto/core/route_shop_engine.py:575`
  - `sts2_auto/profiles/regent.py:36`
- **问题根因与现状**：
  1. **状态/诅咒子串误杀**：`any(w in cid for w in STATUS_AND_CURSE_IDS)` 将 `"GREED"` 匹配到 `"HAND_OF_GREED"`、`"BURN"` 匹配到 `"BURNING_PACT"`、`"VOID"` 匹配到 `"VOID_FORM"` 与 `"CALL_OF_THE_VOID"`，导致这 4 张高价值卡被评为 `-1000`、不可升级、被商店优先删除、战中被优先弃置/消耗。
  2. **`"star" in desc` 误杀 `"start"`**：`draft_engine.py:499` 等处检测 `"star" in desc` 命中 `"At the start of your turn"`，导致非 Regent 职业下 `DEMON_FORM`、`BERSERK`、`BIASED_COGNITION`、`WRAITH_FORM`、`OUTMANEUVER` 等同时含 `"gain "` 与 `"start"` 的卡被硬拦截为 `-500.0`，且 `RegentProfile` 与 `analyze_deck_archetype` 同步误统计。
  3. **`"turn " in prompt` 误杀 `"return "`**：`event_engine.py` 多处用 `"turn "` 识别变形事件，结果命中 `"return to your hand"` 与 `"this turn"`，导致 `Hologram`/`Exhume`/`Liquid Memories` 等战中捞牌弹窗跳过 AI 挂起、把最差卡（Strike/诅咒）捞回手牌并错误从 `tracked_deck` 删除；`SLIPPERY_BRIDGE` (`1040-1045`) 子串匹配也把 `"Pommel Strike"` 当基础 `"Strike"`。
  4. **估值公式严重失真**：`evaluate_card_dynamic_semantics:251` 使用 `max(2, hits)` 将所有 1 段攻击卡伤害翻倍；读取不存在的 `atomic.get("aoe_damage")` 而忽略实际输出的 `is_aoe`；完全未计入 Necrobinder `osty_damage`；`evaluate_card_upgrade:1115` 对字符串 `leap_summary` 执行 `" ".join(...)` 使其拆成单字空格令质变奖励分支全灭；`draft_engine.py` 附魔加分被加了两次（`290` 与 `565`），且 `495-543` 无条件拦截使 `582-617` 协同解锁分支死代码化。
- **具体修改要求**：
  1. 提取统一精确判别 helper（如 `is_status_or_curse_id(cid)`），以精确集合/token 边界匹配替代 `any(w in cid for w in STATUS_AND_CURSE_IDS)`，全面替换 `draft_engine.py`、`context_compiler.py`、`event_engine.py`、`route_shop_engine.py` 中所有误用处（并修正 `event_engine.py:1556` 等处的同样子串风险）。
  2. 使用正则词边界 `re.search(r"\bstars?\b", desc)` 与 `"[star"` 精确检测星能词条，修复 `draft_engine.py:415, 499` 与 `regent.py:36`。
  3. 修复 `event_engine.py` 中 `"turn "` 误匹配：改用精确词组/边界（如 `r"\bturn\s+(?:a|one|\d+|all|every)\b.*\binto\b"` 或结合 `screen_type` 与 `!in_combat`），确保 `"return ..."` 与 `"this turn"` 绝不进入 `is_remove_like` / `_is_simple_purge`；`SLIPPERY_BRIDGE` 改为按名称长度降序或精确词匹配，避免 `"Strike"` 抢先命中 `"Pommel Strike"`。
  4. 修复 `evaluate_card_dynamic_semantics`：`total_dmg = dmg * (hits if not atomic.get("x_times") else 3)`；改查 `atomic.get("is_aoe")`；计入 `atomic.get("osty_damage")`；移除 `evaluate_card` 与 `evaluate_card_dynamic_semantics` 之间的重复附魔加分；使 `582-617` 的协同跨职业逻辑生效而非被 `495-543` 提前截断；修复 `evaluate_card_upgrade` 直接对 `leap_summary`（兼容 `str` 或 `list`）规范化转小写，不再 `" ".join(str)`。
- **验收标准与状态更新提醒**：
  - 回归单测覆盖：`HAND_OF_GREED`、`BURNING_PACT`、`VOID_FORM`、`CALL_OF_THE_VOID` 均不再被当成状态/诅咒且 `is_card_upgradable == True`；Ironclad 下 `DEMON_FORM`、Defect 下 `BIASED_COGNITION`、Silent 下 `WRAITH_FORM` 不得返回 `-500.0`；`"Choose a card to return to your hand"` 正常走战中捞牌评分/挂起且不修改 `tracked_deck`；1 段攻击与 2 段攻击分值区分合理、AoE 与 Osty 攻击获得正确加权；`evaluate_card_upgrade` 对质变升级正确加分。
  - 全量测试通过后，将 `FIX-03` 状态更新为 `[已完成，待本批审计]`（建议独立 `git commit`），随后直接推进 `FIX-04`。

---

#### `FIX-04`（`CP1 · 4/4 收口`）：注入路由防劫持、跨进程缓存持久化、原子写盘与跨幕交接修复

- **涉及文件与定位**：
  - `autoplay.py:101-152, 536-564, 1510, 1725-1763, 2155-2180, 2390, 2546-2550, 2795, 2960-2984`
  - `sts2_auto/core/session_cache.py:168-212, 214-297, 349-396`
  - `sts2_auto/state.py:242-292`
  - `sts2_auto/adaptive.py:127-168, 215-259, 355-358`
- **问题根因与现状**：
  1. **注入路由劫持**：`normalize_and_apply_injection` 对 `{"action": "use_potion", "slot": 0}`（`fake_merchant`/`shop` 合法 Schema）无条件匹配 `pot_dec == "use_potion"`，劫持写入 `potion::active` 并在下一帧被清理致死循环；对任意含 `card_id`/`cards` 的局外载荷（如 `{"decision": "smith", "card_id": "BASH"}`）均劫持进 `COMBAT_JIT_PRICING`。
  2. **跨进程/跨局状态污染与丢失**：`PERSISTENT_RUN_STATE_KEYS` 遗漏 `last_alive_hp`、`_turn_plan_acted_round`、`game_version`、`pending_combat_free_select`、`_fruit_juice_failed_floor`、`_frond_ooc_failed_floor`；`reset_run_history()` 未清理动态键；`clear_combat_potion_decisions(..., clear_all_combat_transient=True)` 未清理 `ooc_binding::*`、`ooc_state::*` 与 OOC 屏幕键；`step_autopilot` 首帧未将 CLI 显式参数写入缓存，在 `sync_run_history_from_state` 中反被 `_restore_if_cold_process` 覆盖；新局若拿到新 `seed`，因为旧局结束/开新局未清 `cache.run_seed`，第 2 局首帧会误触发 `reset_run_history()` 把刚设好的模式、模型版本全数抹掉。
  3. **非原子写盘与标量遮蔽**：`SessionCache._save` 与 `adaptive.py` 均直接 `open(..., "w")` 覆写，`watch` 高频写盘或中断时易截断损坏；`load_shared_knowledge` 异常返回 `{}` 会反过来清空历史校准文件；`SessionCache.set_combat_scalar` 写入 `context_sensitive=True` 时不移除同键旧静态标量，被永久遮蔽。
  4. **`ACT_TRANSITION` 丢失备忘与近期日志**：`dispatch_state:1739` 修改浅拷贝 `digest_entry` 导致 `act_note` 丢弃；`_archive_act_digest:1510` 提前推进 `_journal_digest_cursor` 使 `handoff_summary` 中 `Recent:` 恒为空；`2795` 处 `is_mock` 条件反写。
- **具体修改要求**：
  1. 在 `normalize_and_apply_injection` 中严格按上下文门控：当 `target_yield_type == "OUT_OF_COMBAT_DECISION"` 或 `target_screen in OUT_OF_COMBAT_SCREENS | {"card_select", "bundle_select", "menu"}` 时，禁止落入 `POTION_STOP_LOSS` 与 `COMBAT_JIT_PRICING` 分支（仅在 `COMBAT_JIT_PRICING` 或明确的纯 JIT 标量键/`card_scalars` 载荷时触发 JIT 路由）。
  2. 补齐 `PERSISTENT_RUN_STATE_KEYS` 缺失键；重构 `reset_run_history()`（先统一清零所有已知及动态运行键）；扩充 `SessionCache.clear_run_state()` / `clear_combat_potion_decisions()` 支持按需清理 `ooc_binding::*`、`ooc_state::*`、OOC 残留决策及重置 `run_seed`（仅在明确开新局/`GAME_OVER` 清盘时清除旧 `run_seed`，并注意保留跨局全局设置如显式传入的 `autonomy_mode`/`combat_mode`/`model_version`）。
  3. 修正 `step_autopilot` 与 `sync_run_history_from_state` 顺序：显式 CLI/配置参数优先并持久保存，冷恢复绝不覆盖当前进程显式 CLI 传参；`start_new_run` 与 `GAME_OVER` 后避免新 `seed` 触发的清理抹掉新一局已确认的 `setup_confirmed` 与模式配置。
  4. 为 `SessionCache._save` 与 `adaptive.py` 全部 JSON 保存函数实现同目录临时文件 + `os.replace` 原子写入；`load_shared_knowledge` 读取异常时保留磁盘文件不被空字典覆盖（可抛出或返回带有不可写标记的兜底对象）；`set_combat_scalar` 写入上下文标量/静态标量时清除另一轨道同 `(cid, thash)` 冲突项。
  5. 修复 `ACT_TRANSITION`：`act_note` 直接更新 `run_history["act_digests"]` 中的实际对象；在生成 `handoff_summary` 与 `recent_journal` 之后再推进 `_journal_digest_cursor`；修复 `autoplay.py:2795` `is_mock` 逻辑。
- **验收标准与状态更新提醒**：
  - 回归单测覆盖：`fake_merchant` 注入 `{"action": "use_potion", "slot": 0}` 与 `rest_site` 注入 `{"decision": "smith", "card_id": "BASH"}` 正确落入对应局外键；新旧 `seed` 切换不抹掉 `run_mode`/`combat_mode`/`model_version`；冷进程 CLI `--model`/`--game-mode` 不被旧缓存覆盖；`ACT_TRANSITION` 报文与 `handoff_summary` 同时保留 `agent_note` 与 `Recent:` 条目；`SessionCache` 损坏或上下文标量覆盖静态标量行为正确。
  - 全量测试通过后，将 `FIX-04` 状态更新为 `[已完成，待本批审计]`（建议独立 `git commit`）；至此 **`CP1`（`FIX-01` ~ `FIX-04`）收口**，汇总本批改动与测试结果并**停机等待本批集中审计**。

---

### Phase 2：战斗引擎、回合规划器与怪物/语义建模核心精度修复（`FIX-05` ~ `FIX-08` · 检查点 `CP2`）

> [!NOTE]
> **`CP2`（战斗引擎线：`FIX-05 → FIX-06 → FIX-07 → FIX-08`）**：围绕 `combat_engine.py` 束搜索 `sim` 状态链路，内部强串行且与 `CP3`/`CP4` 解耦；其中 **`FIX-05`** 为架构重点节点，全部完成后在 `FIX-08` 收口停机集中审计。

#### `FIX-05`（`CP2 · 1/4 · 架构重点`）：拆分实时格挡与回合末自动格挡、即时结算反伤/自伤与 `Orichalcum`/`Entrench` 修复

- **涉及文件与定位**：
  - `sts2_auto/core/combat_engine.py:3437, 3583-3586, 3793, 4151-4160, 4237, 4344-4362, 4578-4579, 4843-4855, 4986, 5005-5007, 5021`
- **问题根因与现状**：
  1. `init_sim["block"]` 混入了要在回合末才触发的 `eot_auto_block`（`Plating`、冰球被动、`Cloak Clasp`、`Orichalcum`），导致：（a）0 现甲 + 6 `Plating` 残血打 `Galvanic` 牌或打 `Thorns` 怪被错判成 0 战损从而回合中暴毙；（b）`[Bludgeon, Defend]` 打反伤怪先攻后防被错算 0 伤，且通过 `visited_best` 剪掉正确的先防后攻序列；（c）`Entrench` 对尚不存在的 EOT 甲翻倍；（d）冰球变化或手牌变化（`Cloak Clasp`）后 EOT 甲永不重算。
  2. `Orichalcum` 未被 `Ornamental Fan`、`Rage`、`Danse Macabre`、`Frost Evoke`、`Second Wind`、`Feel No Pain` 等途径获得的格挡取消。
  3. `4151-4160` 硬编码 `hp - loss <= 12` 剪枝，在残血局直接剪掉唯一能靠 `Hemokinesis`/`Bloodletting`/`Offering` 斩杀或凑防保命的路线。
- **具体修改要求**：
  1. 在束搜索 `sim` 节点中明确分离 `live_block`（当前实时已有的可抵挡回合中 `Thorns`/`Galvanic` 的格挡）与独立动态计算的 `eot_auto_block`（回合末结算时才并入总防）。
  2. 每次打出造成 `Thorns` 反伤或 `Galvanic` 自伤的牌时，**立即**按 `live_block` + 该牌自带前置格挡抵扣并更新剩余 `live_block` 与玩家剩余 HP（若即时掉血致死则直接判定该分支死亡/拦截，不再依赖未来的 EOT 自动格挡挽救）。
  3. 仅对 `live_block` 应用 `Entrench` 翻倍；在节点结算/状态变更时根据当前 `sim["orbs"]`、`sim["remaining"]` 手牌数（`Cloak Clasp`）、当前 `live_block == 0`（`Orichalcum`）实时计算 `eot_auto_block`，并确保任何来源的新增实时格挡（折扇/Rage/Danse/Frost Evoke/Second Wind/Feel No Pain）均正确将 `orichalcum_active` 置为 `False`。
  4. 移除硬编码 `<= 12` 的一刀切剪枝，改为基于即时存活（`rem_hp_after_self > 0`）与收益评估的合理约束。
- **验收标准与状态更新提醒**：
  - 构造并跑通回归测试：0 现甲 + 6 Plating 在 6 HP 下不再误报 `Thorns`/`Galvanic` 安全斩杀；`[Bludgeon, Defend]` 对 `Thorns` 怪优先选先 `Defend` 后 `Bludgeon`；`Entrench` 只翻倍真实 `live_block`；`Orichalcum` 与 `Ornamental Fan` 共存时不双算；14 HP 下允许使用救命 `Bloodletting`/`Offering`/`Hemokinesis`。
  - 全量测试通过后，将 `FIX-05` 状态更新为 `[已完成，待本批审计]`（建议独立 `git commit`，并整理 `sim` 实时/EOT 格挡拆分方案供 `CP2` 重点审计），随后直接推进 `FIX-06`。

---

#### `FIX-06`（`CP2 · 2/4`）：Defect 充能球 `eot_dmg` 动态重算、Poison/Doom 与己方 EOT 时序及背包求解修复

- **涉及文件与定位**：
  - `sts2_auto/core/combat_engine.py:158-185, 1538, 1708-1765, 1907, 1955-1988, 2027, 3239, 3413, 3495-3504, 3556-3580, 3883-3898, 4343-4357, 6767-6782`
- **问题根因与现状**：
  1. `init_enemies` 仅在开局算一次 `en["eot_dmg"]`，`Dualcast`/`Shatter`/`Multi-Cast` 激发完场上唯一电球后 `en["eot_dmg"]` 仍沿用初始值造成幽灵必斩；新 `Channel` 的电/玻璃球及 `Focus` 提升在束搜索中产生 0 EOT 伤害。
  2. `all_enemies_dead` 将“敌方回合初 Poison 致死”和“敌方回合末 Doom 致死”当成可直接跳过全部玩家回合末负面效果（`Beckon`/`Bad Luck`/`Regret`/`Burn`/`Disintegration`），违反 STS2 实际先结算玩家 EOT 再轮到敌方回合的规则；同时 `_compute_hand_and_player_eot_damage` 漏算可打出的 `BECKON`、`TOXIC` 及不可打出的 `REGRET`；`all_enemies_dead` 与必斩判定还漏排除 `ADAPTABLE`、`REATTACH`、`LIFE_LINK`、`STEAM_ERUPTION`。
  3. `solve_lethal_knapsack` 单卡直斩未校验 `self_loss_val >= player_hp`（残血 `Hemokinesis` 自杀）；`End of Days` 在 `dfs` 中使 `imm_doom` 永久粘滞，导致 `[End of Days, Bludgeon]` 触发溯及性伪斩杀；另有 `osty_rank` 排序遗漏 `Aim` 生成牌 / `MELODIC_SHOT` / `BORROWED_TIME`、`advance_orb_queue` 未乘 `replay_mult`、`Chemical X` 缺 `player` 参数等缺陷。
- **具体修改要求**：
  1. 在束搜索与状态评估中基于实时 `sim["orbs"]`、实时 `sim["focus"]` 与敌方实时存活状况动态重算每只存活敌人的 `eot_dmg`（兼容 Lightning/Glass 被动及 Hailstorm）。
  2. 严格对齐 STS2 结算顺序：仅当所有非复活/非分裂/非阶段转换敌人均已被**玩家当回合即时伤害/激发/处决**击杀（`hp <= 0`）时，才免除后续玩家 EOT 惩罚；若敌人靠敌方回合 `Poison` 或 `Doom` 死亡，玩家己方 EOT 伤害与状态掉血**必须完整结算**并校验玩家先活过己方 EOT；补全 `_compute_hand_and_player_eot_damage` 对 `BECKON`、`TOXIC`、`REGRET` 的计算。
  3. 在 `all_enemies_dead`、`_is_guaranteed_lethal_sim`、`build_combat_advisor` 中全面排除携带 `SURPRISE`、`STOCK`、`ADAPTABLE`、`REATTACH`、`LIFE_LINK`、`STEAM_ERUPTION` 的敌人（及已知分裂/复活状态）。
  4. 修复 `solve_lethal_knapsack`：单卡必斩强制校验 `self_loss_val < player_hp`；`End of Days` 仅在打出瞬间或最终处决判定中按当时（而非溯及此前）可立即触发的 `Doom >= ehp` 结算；补全 `osty_rank` 优先级（`Aim` 生成牌置于 0 费射击牌之前、`BORROWED_TIME` 置于需能量牌之前、收录 `MELODIC_SHOT`）、`advance_orb_queue` 按 `replay_mult` 循环并传 `player=player`。
- **验收标准与状态更新提醒**：
  - 构造并跑通回归测试：1 电球 `Dualcast` 打 19 HP 怪不再报必斩，`Zap`/`Defragment` 反映到 EOT 伤害中；5 HP 握 `Beckon` 对 20 Doom 怪不再报错必斩；Test Subject 携带 `ADAPTABLE` 不报全局必斩；2 HP `Hemokinesis` 与 `[End of Days, Bludgeon]` 打 60 HP 怪均不报错必斩。
  - 全量测试通过后，将 `FIX-06` 状态更新为 `[已完成，待本批审计]`（建议独立 `git commit`），随后直接推进 `FIX-07`。

---

#### `FIX-07`（`CP2 · 3/4`）：多怪束搜索、单卡/状态公式精度修正与主动药水护栏

- **涉及文件与定位**：
  - `sts2_auto/core/combat_engine.py:63-90, 288-294, 555-559, 616, 1197-1333, 3685-3756, 3968-3974, 4013-4020, 4170-4191, 4327-4335, 4361-4382, 4456-4655, 4996-5165, 5562-5575, 5703-6263`
- **问题根因与现状**：
  1. **多怪束搜索缺陷**：非指定目标卡击杀 0 号怪后 `t_en` 仍指向死怪导致 `Dualcast`/随机攻击打空；`advance_orb_queue` 传入回合初静态 `alive_enemies`；AoE 重算丢失 `Vigor`/`new_str`/`Pen Nib`/`INTANGIBLE`/`SLIPPERY`；单目标 `STRANGLE`/`UNSTABLE`/`SLEIGHT_OF_FLESH` 触发伤被错套到全体存活敌人。
  2. **单卡与状态建模错误**：
     - `_evaluate_tutor_candidates` 中 `Song Path` (`CHO`) 与 `Violent Chord` (`WAH`) 音律条件写反；
     - `maul_bonus` 算完未写入 `child_sim`，`Maul` 连打成长失效；
     - `Second Wind` 剪枝漏看 `unplayable_non_atk_cnt`，且 `Second Wind`/`Fiend Fire` 基础甲/伤与遍历手牌结算双算（且 `Fiend Fire` 漏算加成/反伤与二次 Replay）；
     - `Flex` 被 `"lose" not in desc_low` 屏蔽成 +0 力量；
     - `"discard" in desc_low` 把 `Turbo`/`Hologram`/`Overclock`/`Arrow Stab` 误当弃手牌净化，错误消除了 `Bad Luck`/`Beckon`；
     - `get_player_status_amount` / `get_enemy_status_amount` 用 `max(0, ...)` 截断负敏捷/负集中且用子串碰撞 `LOSE_DEXTERITY`；
     - `Body Slam` / `Time's Up` 沿用回合初静态 0 伤而非当前 `sim` 中的动态格挡/厄运；
     - `Shiv` 双算 `Accuracy`、多段 `Vulnerable` 先乘后取整、`Intangible + Vigor + Replay` 减成 0 伤、`Rage` 获 3 点即时幽灵格挡、`Slippery` 未扣层数、`Malaise+`（`X+1`）算 0、`Replay` 误翻倍一次性 `Aim`/`Stretch`/`Unmovable`/`Vambrace` 且少扣箭矢/多乘激发伤；
     - `enemy_is_attacking` 检查 `"Attack"` 恒为 `False`（STS2 为 `"SingleAttack"`/`"MultiAttack"`/`"DeathBlow"`）；`state_signature` 漏掉 Dark 球蓄力、`osty_hp`、`curl_up` 及卡面升级/附魔区分。
  3. **主动药水与回退路径风险**：`handle_combat` 危急分支喝 `Foul Potion` 无 `hp <= 12` 自杀护栏；`proactive_low_tier` 因 `or potions_full` 绕过 `pot_q <= 55` 导致满腰带首回合白烧 `Entropic Brew`/`Lucky Tonic`；Stage 1 与手牌溢出逻辑绕过荆棘/沉睡/收割锁；`hits_needed` 误算多段与 0 段技能斩杀。
- **具体修改要求**：
  1. 多怪展开时确保非指定目标卡跳过已死目标并传入实时存活列表；重算 AoE 每目标实际伤害并同步扣除所有单/群目标 `INTANGIBLE`/`SLIPPERY`（按层数消耗）；`compute_per_card_trigger_damage` 按实际受击目标分别结算 `STRANGLE`/`UNSTABLE`/`SLEIGHT_OF_FLESH`。
  2. 纠正 `Song Path` (`CHO`) 与 `Violent Chord` (`WAH`) 映射；把 `"maul_bonus": new_maul_bonus` 写入 `child_sim`；修复 `Second Wind` 剪枝与 `Second Wind`/`Fiend Fire` 去重双算并让 `Fiend Fire` 走完整攻防与死亡结算管道；允许 `Flex` 获得临时力量；改用精准手牌弃置判定（仅当确实要求从手牌弃置如 `Survivor`/`Gambling Chip`/`Dagger Throw` 等）替代泛匹配 `"discard" in desc_low`；允许 `get_player_status_amount`/`get_enemy_status_amount` 返回真实有符号整数并用精确状态 ID 匹配；使 `Body Slam` 与 `Time's Up` 动态读取 `sim["block"]` / 实时 `en["doom"]`。
  3. 校准全套伤害/格挡公式：`Shiv` 不重复加 `Accuracy`、按每段向下取整算易伤、先算 Vigor 再应用 `Intangible` 截断、移除 `Rage` 即时 `block` 返回值、补齐 `Malaise+` 的 `X+1` 解析、一次性增益只在第 1 次打出消耗并扣足 `replay_mult` 箭矢、统一使用 `_is_attack_intent` 替代 `enemy_is_attacking`、补全 `state_signature` 关键状态维。
  4. 修复药水与 Stage 1 门控：为 `Foul Potion` 增加严格的自我致死门槛（`player_hp <= 12` 禁止作为保命药使用）；修改 `proactive_low_tier` 不再让 `potions_full` 无条件越过 `pot_q <= 55` 放行 S 级药水（`pot_q >= 75` 仅在明确救命/高危 Boss/精英或满足特定策略条件时触发）；为 Stage 1 0 费加速器与手牌溢出出牌补充荆棘自杀、沉睡唤醒与收割锁校验，并在 `handle_combat` 药水使用后同步刷新 `combat_entry_snapshot`。
- **验收标准与状态更新提醒**：
  - 逐项补齐回归单测（`Dualcast` 残血切活怪、`Maul` 连打、`Second Wind+Wound`、`Fiend Fire` 不双算、`Flex+Strike`、`TURBO+Bad Luck`、负集中/负敏捷、`Impervious->Body Slam`、`Deathbringer->Time's Up`、`Shiv+Accuracy`、`Intangible+Vigor+Spiral`、`Rage` 不耗 `Vambrace`/`Orichalcum`、`Malaise+`、`Foul Potion` 低血拦截、满腰带不乱喝 `Entropic Brew` 等）。
  - 全量测试通过后，将 `FIX-07` 状态更新为 `[已完成，待本批审计]`（建议独立 `git commit`），随后直接推进 `FIX-08`。

---

#### `FIX-08`（`CP2 · 4/4 收口`）：`CombatSequenceExecutor`、`semantic_sieve.py` 与 `monster_engine.py` 核心契约与解析修复

- **涉及文件与定位**：
  - `sts2_auto/core/turn_planner.py:290-305, 397-418, 469-507, 560-685, 739-747, 810-896, 908-911, 978-988, 1087-1096`
  - `sts2_auto/core/semantic_sieve.py:15-29, 38, 229-236, 252-255, 306, 362-440, 513-536, 592-632, 661-705`
  - `sts2_auto/core/monster_engine.py:11-12, 38-133, 367-465, 585-591, 700-770`
  - `sts2_auto/core/combat_engine.py:4614-4650, 5312, 6606`
- **问题根因与现状**：
  1. **`turn_planner.py`**：
     - `build_combat_turn_plan_yield` 遗漏 `arrows`、`total_arrows`、`melodies_this_turn`、`melodies_played_this_turn`、`facing` 5 个实时状态字段；
     - 多怪战击杀 1 只敌人后 `enc_sig` 缩小即清空整套计划并返回 `None`，且同名怪因 `entity_id` 重排易错绑目标；
     - `req_cost == "X"` 触发 `ValueError`，且费用变动时不中断反而继续出高费版本；
     - `Finisher` 护栏叠加 live 描述计数与 `prev_atks` 双算段数、`Fiend Fire` 仅按 1 段算、X 费攻击忽略 `Chemical X`、`Fisticuffs` 把后置格挡误当减免、`use_potion` 无 `Foul Potion` 致死护栏、字符串 `"slot": "1"` 被拒；
     - 敌方塞牌进抽牌堆使 `draw_pile_len !=` 误触发 `NEW_CARD_INFO`、把下回合回手的 `Bounce` 当当回合回手、`Apotheosis` 把诅咒改签名触发误中断、`Hidden Daggers` 漏出 `allow_shiv_add`、失败的 `end_turn` 提前消费计划并累加 `harvest_stall_turns`。
  2. **`semantic_sieve.py`**：
     - `m_bblk` 将方/圆括号设为可选且遇多个数字加和，造成 `"Gain 5 Block. (Gain 8 Block)"` 双算为 `13`（伤害亦同）；
     - 先擦除 `"ALL enemies"` 再匹配 `lose X hp` / `gain X strength`，使 `"ALL enemies lose 10 HP."` 反转成己方自损 `10 HP`；
     - `diff_card_upgrade` 将 `Evoke` 缩成布尔且遗漏 `stretch`、反向关键字及非数字费用；
     - `CONDITIONAL_TOKENS` / `CARD_KEYWORDS_SET` 缺少词边界（`"if "` 命中 `"Motif "`、`"per "` 命中 `"Reaper "`、`"hand "` 漏匹配句末 `"hand."`），`osty_dies` 抢在条件词前运行，`\bchaos\b` 误标 Defect 充能球牌 `Chaos`，`"twice"` 跨效果误绑。
  3. **`monster_engine.py` & 原生 `ENRAGE`/`ARTIFACT`**：
     - 5 个怪物识别函数忽略 `entity_id` 且空格未转 `_`，实机恒返回 `False`；`get_boss_draft_bonus` 同样未规整空格（`"Knowledge Demon"` 返回 `0.0`）；`adjust_fog_and_gas_bombs` 原地 `+= 350` 重复叠加；
     - 用 STS1 `is_nob` 替代了二代原生 `ENRAGE`（Test Subject / Queen），且把 `ENRAGE` 与 `ARTIFACT` 都放进 `KNOWN_ENEMY_STATUS_IDS`（同时 `is_known_enemy_status` 宽泛子串匹配屏蔽未知敌方状态）；
     - 束搜索/必斩未扣除 `ARTIFACT` 对首次负面状态的格挡。
- **具体修改要求**：
  1. 在 `turn_planner.py` 透传愚者 5 个字段及 `facing`；识别预期减员（`cur_alive_ids <= prev_alive_ids` 且仅正常死亡而非分裂/切换战斗），保留并执行剩余队列（优先按稳定 `combat_id` 匹配敌人，兼容 `entity_id`）；安全解析 `current_cost`（支持 `"X"` 及费用失配中断）；修正 `Finisher`/`Fiend Fire`/`Chemical X`/`Fisticuffs` 荆棘与 `use_potion(Foul Potion)` 护栏；将 `draw_changed` 改为抽牌缩减或抽弃置换检测而非塞牌触发；区分 `Bounce` 与 `Trick Shot`、`Apotheosis` 不改写诅咒/状态升级签名；支持字符串 `slot` 与 `Hidden Daggers`；`end_turn` 成功返回后才消费队列并记账。
  2. 在 `semantic_sieve.py` 修复实时括号提取与 span 抹除双算（括号必选且仅以实算值为准，不把原型值再相加）；对 `"ALL enemies ..."` 句式保留主语语义或由伤害/减益路径处理，绝不归入 `self_hp_loss` / 己方 `strength`；在 `diff_card_upgrade` 补齐 `Evoke` 次数/目标维度、`stretch` 数值差、全部正向/反向关键字变更与非数字费用处理；全面为 `CONDITIONAL_TOKENS` 与 `CARD_KEYWORDS_SET` 增加词边界匹配并调整 `osty_dies`/`chaos`/`twice` 规则。
  3. 在 `monster_engine.py` 统一使用 `_norm()`（读 `entity_id or id or name` 并将空格/连字符规整为 `_`），修复上述 5 个怪物检测及 `get_boss_draft_bonus`；让 `adjust_fog_and_gas_bombs` 具备幂等标记不重复叠加；在 `combat_engine.py` 移除 STS1 `is_nob`，改用真实 `enemy_has_status(e, "ENRAGE")` 为玩家非攻击牌计数触发敌方加力，并在束搜索/必斩中精确建模敌方 `ARTIFACT` 抵消首段 debuff；收紧 `is_known_enemy_status` 为精确/前缀边界匹配，确保真正未知的敌方状态正常触发 JIT 或 `smart` 挂起。
- **验收标准与状态更新提醒**：
  - 回归单测覆盖：多怪击杀 1 只后剩余手牌计划继续精准执行；`current_cost: "X"`、`Bounce`、`Apotheosis+Curse`、`Finisher`、`Fisticuffs` 护栏通过；`"Gain 5 Block. (Gain 8 Block)"` 得 `8`、`"ALL enemies lose 10 HP."` 不得 `self_hp_loss`、`"Motif"` 与 Defect `"Chaos"` 不误判；`Test Subject (ENRAGE)` 与 `ARTIFACT` 敌方状态进入仿真并阻止伪必斩。
  - 全量测试通过后，将 `FIX-08` 状态更新为 `[已完成，待本批审计]`（建议独立 `git commit`）；至此 **`CP2`（`FIX-05` ~ `FIX-08`，含 `FIX-05` 架构重点）收口**，汇总本批改动与测试结果并**停机等待本批集中审计**。

---

### Phase 3：C# `STS2_MCP` 模组加固与跨层契约对齐（`FIX-09` ~ `FIX-11` · 检查点 `CP3`）

> [!NOTE]
> Phase 3 涉及 `mod/STS2_MCP/` C# 源码与部署脚本，属于可独立推进的 **`CP3`（C# 模组线）**。`FIX-09`、`FIX-10` 完成时仅需执行编译验证（`./scripts/deploy_mod.sh` 或 `dotnet build`）即可直接推进下一项；待 **`FIX-11` 收口时统一执行一次 `./scripts/deploy_mod.sh` 部署并一次性提醒用户重启《杀戮尖塔 2》客户端**（在确认客户端重启生效前，严禁对未重启的实机进程进行联调验证或误判修复失败）。

#### `FIX-09`（`CP3 · 1/3`）：C# HTTP 安全加固、主线程同步超时与并发线程安全修复

- **涉及文件与定位**：
  - `mod/STS2_MCP/McpMod.cs:81-173, 175-289, 291-483`
  - `mod/STS2_MCP/McpMod.Profile.cs:20-83, 102-106, 173-184`
  - `mod/STS2_MCP/McpMod.Actions.cs:52-99, 120, 140, 184, 244, 282, 309, 359, 452, 484, 516, 553, 592, 772, 959, 1040, 1086, 1136, 1165, 1197-1198`
  - `mod/STS2_MCP/McpMod.Compendium.cs:26-28, 270, 515, 547-566, 631-632`
  - `mod/STS2_MCP/McpMod.Wiki.cs:24-31, 228, 262`
  - `mod/STS2_MCP/McpMod.Helpers.cs:101-153, 261`
- **问题根因与现状**：
  1. `Access-Control-Allow-Origin: *` 暴露无鉴权本地删档（`POST /api/v1/profiles delete`）、`abandon_run`/`quit` 及本机文件系统路径。
  2. `GetAwaiter().GetResult()` 在 ThreadPool 上无限同步阻塞，且无 Godot 退场清理；`ProcessMainThreadQueue` 无超时取消机制。
  3. `/api/v1/singleplayer` 仅在 HTTP 线程做非同步 `IsMultiplayerRun()` 检查，未在 `RunOnMainThread` lambda 内部做权威联机守卫。
  4. POST 请求体无字节上限，`JsonElement` 多处缺 `ValueKind`/`TryGetInt32` 校验导致 HTTP 500；`HandleGetState` Markdown 回退与 `SendJson`/`SendText` 响应关闭缺少 `finally` 保护。
  5. `/api/v1/compendium` 在 HTTP 线程调用 Steamworks（`GetActiveSteamId()`）且目录枚举缺异常捕获；`/api/v1/wiki` 同步在主线程全量升级克隆卡牌造成掉帧且 `StripRichTextTags` 遇 `null` 抛 NRE。
- **具体修改要求**：
  1. 移除通配符 `Access-Control-Allow-Origin: *`（禁止跨站浏览器直接调用写操作；如保留本地工具头则仅允许显式无 Origin 或严格 localhost 校验，同时为高危删档/退局操作增加防护与开关或移除非必要路径泄漏）。
  2. `RunOnMainThread` 引入 `TaskCreationOptions.RunContinuationsAsynchronously` 与超时机制（如 8–10 秒超时返回 504/超时错误，不永久挂死线程池），并注册树退出/卸载回调停止 `_listener` 并取消未完成 `TaskCompletionSource`。
  3. 在 `ExecuteAction` 与 `BuildGameState` 入口（主线程内）补齐权威 `!IsMultiplayerRun()` 校验，彻底杜绝竞态穿透调用单人 `EndTurn`。
  4. 抽取公共安全读体与 JSON 解析校验 helper：限制 POST 请求体大小（如 `<= 1 MB`），全面用 `TryGetString` / `TryGetInt32Safe` 替代裸 `GetInt32()`/`GetString()`，类型错误返回 HTTP 400 / `Error(...)`；确保 `SendJson`/`SendText` 在 `finally` 中安全释放响应流，且将 `FormatAsMarkdown` 格式化与实际网络发送分离，避免局部写入后重发导致响应冲突。
  5. 将 `GetActiveSteamId()` 移入主线程 `BuildCompendiumSnapshot` 内，并为 `Directory.GetFiles`/`GetDirectories` 与 `ToJsonSafe` 反射加 `try/catch`；为 `StripRichTextTags` 增加 `null` 保护及 `[img=...]` 标签清理；修复 `BuildWikiCardResult` 重复调用 `SafeBuildUpgradedCardPreview` 并对 `/api/v1/wiki` 加适当缓存/上限控制与使用 `PileType.None`。
- **验收标准与状态更新提醒**：
  - 执行 `./scripts/deploy_mod.sh` 编译并部署成功；核查 C# 代码确认无 `*` CORS、有主线程超时与联机守卫、无裸 `GetInt32()` 崩溃路径。
  - 执行编译验证（`./scripts/deploy_mod.sh` 或 `dotnet build`）通过后，将 `FIX-09` 状态更新为 `[已完成，待本批审计]`（建议独立 `git commit`），随后直接推进 `FIX-10`。

---

#### `FIX-10`（`CP3 · 2/3 · 架构重点`）：C# 状态与动作跨层契约对齐、奖励安全保护与 6 类选单索引修正

- **涉及文件与定位**：
  - `mod/STS2_MCP/McpMod.StateBuilder.cs:713-776, 807-813, 1447, 1467-1472, 1655-1671, 1708-1723, 1832-1856, 1974-1995, 2120-2129, 2251, 2287-2319, 2414-2673, 2807-2899, 2979-3139`
  - `mod/STS2_MCP/McpMod.Actions.cs:57, 101-177, 222-298, 311-322, 454-472, 488, 555-617, 627-706, 780, 811-916, 1041-1147, 1243-1267`
  - `mod/STS2_MCP/McpMod.Helpers.cs:220-229, 441-615, 872-881`
- **问题根因与现状**：
  1. **核心遥测字段缺口**：单人 `run` 缺 `seed` 与 `build_id`；`player` 缺 `character_id` 且愚者 `arrows == 0` 时字段消失；`BuildPileCardList` 缺 `id`/`type`/`rarity`/`is_upgraded`/`enchantment`/`affliction`；商店卡牌缺 `is_upgraded`/`enchantment`/`affliction`；`BuildCardSelectState` 缺 `min_select`/`max_select`/`target_count`；`BuildPetsState` 拼写 `"Otsy"`；`BuildCardState` 忽略 `card.CanPlay` 返回 bool；`BuildPowersState` 因 `HoverTips` 异常静默丢弃整条状态。
  2. **高危动作错乱**：`ExecuteSkipCardReward` 在找不到 `REROLL`/`SACRIFICE` 或越界时静默点击 `altButtons[0]`（`Skip`）销毁奖励；事件/选牌奖励/选卡/手牌选/选遗物/宝箱/假商 6+ 类屏幕的 `StateBuilder` 跳过 `null` 模型才编号而 `Actions` 按未过滤原列表下标索引，导致点错项或空引用崩溃。
  3. **战斗与通用动作漏洞**：`ResolveTarget` 数字 `combat_id` 未校验 `IsAlive` 与敌方阵营；`ExecuteProceed` 不拦截非奖励弹窗遮罩且多处未判空 `ProceedButton` 与 `runState`；`ExecuteSelectCard`/`BuildCardSelectState` 对 `NDeckEnchantSelectScreen` 预览容器检查不全；`BuildTreasureState` 在 `GET` 中无保护触发 `ForceClick()`；`FindAllSortedByPosition` 用精确浮点比较 `Y` 坐标易抖动错序；`BuildMapState` 与 `ExecuteChooseMapNode` 排序缺 `.ThenBy(row)`。
- **具体修改要求**：
  1. 补齐全部跨层字段：`run` 下发 `seed` 与 `build_id`（`GET /` 一并暴露 `build_id`）；`player` 下发 `character_id` 并为愚者始终下发 `arrows`/`total_arrows`；`BuildPileCardList` 补齐 `id`/`type`/`rarity`/`is_upgraded`/`enchantment`/`affliction`；商店卡牌同步补齐；`BuildCardSelectState` 输出 `min_select`/`max_select`/`target_count`；修正 `"Otsy"` -> `"Osty"`；`can_play = canPlayResult && unplayableReason == UnplayableReason.None`；将 `HoverTips` 包入独立内层 `try/catch`，禁止丢弃主状态。
  2. 修复 `ExecuteSkipCardReward`：若传了 `option` 但未匹配到（或反射失败），或显式 `index` 越界，必须返回 `Error(...)` 绝不静默退化点击 `altButtons[0]`。
  3. 抽出统一的“已过滤有效选项列表”生成 helper，让 6+ 类选单的 `StateBuilder` 与 `Actions` 共享完全一致的过滤与下标映射，同时检查 `button.Option != null`、`IsEnabled`、`IsLiveNode`；将 `BuildTreasureState` 开箱从只读 `GET` 移出或加严格安全条件并对齐 `ProceedButton` 判空。
  4. 修复 `ResolveTarget` 数字 ID 分支校验 `creature.IsAlive && creature.Side == CombatSide.Enemy`；修复 `ExecuteProceed` 先拒绝非奖励类阻挡弹窗再执行，且判空 `runState` 与 `ProceedButton`；补齐 5 个预览容器判断（含附魔预览）与 skip/弹窗按钮的 `Visible && IsEnabled` 一致性（避免仅禁用按钮触发虚空 `popup` 拦截）；为 `FindAllSortedByPosition` 加行容差（如 `Math.Abs(a.Y - b.Y) < 12f`）并增加地图 `.ThenBy(mp => mp.Point.coord.row)` 确定性排序。
- **验收标准与状态更新提醒**：
  - 执行 `./scripts/deploy_mod.sh` 编译并部署成功；核对 JSON 字段与 Python 端预期 100% 对齐。
  - 执行编译验证（`./scripts/deploy_mod.sh` 或 `dotnet build`）通过并核对 JSON 字段与 Python 端预期 100% 对齐后，将 `FIX-10` 状态更新为 `[已完成，待本批审计]`（建议独立 `git commit`，并整理跨层契约清单供 `CP3` 重点审计），随后直接推进 `FIX-11`。

---

#### `FIX-11`（`CP3 · 3/3 收口`）：C# 联机补齐、`SettingsUI` 防悬空节点、菜单/格式化修复与部署脚本加固

- **涉及文件与定位**：
  - `mod/STS2_MCP/McpMod.MultiplayerState.cs:106-131, 196-200, 239-286`
  - `mod/STS2_MCP/McpMod.MultiplayerActions.cs:22-25, 82`
  - `mod/STS2_MCP/McpMod.SettingsUI.cs:16-164`
  - `mod/STS2_MCP/McpMod.StateBuilder.cs:94-281, 354-363, 713-776`
  - `mod/STS2_MCP/McpMod.Actions.cs:1316-1365, 1407-1655, 1845-2127`
  - `mod/STS2_MCP/McpMod.Formatting.cs:350-468, 662-689, 738-759, 982`
  - `scripts/deploy_mod.sh:6-48`、`mod/STS2_MCP/STS2_MCP.csproj:2-15`
- **问题根因与现状**：
  1. **联机漏洞**：`BuildMultiplayerGameState` 在 `GET` 中自动打开商店货架导致离开商店死循环；`NCrystalSphereScreen` 缺 `!mapIsOpen` 守卫且无 `NGameOverScreen` 分支、`BuildMultiplayerBattleState` 缺 `in_card_play`/`has_pending_revive`；联机与单人 `AnyAlly` 出牌/用药缺少多人队友目标支持与队列/存活检查。
  2. **`SettingsUI` 崩溃风险**：静态缓存 `_instantModeTickbox` / `_originalFastModeTickbox` 未校验 `GodotObject.IsInstanceValid`，切场景后可抛 `ObjectDisposedException`；`InstantModeHoverTipPatch` 与 `PrefsSave` 缺少 `try/catch` 和判空。
  3. **菜单与反射脆弱**：`StateBuilder` 与 `Actions` 菜单屏检测顺序相反（父级优先 vs 子级优先），`compendium`/`settings` 无返回操作；`NVerticalPopup` 用编译器生成字段名反射；`NGameOverScreen` 主菜单按钮未就绪即反射强制退出。
  4. **格式化与部署脚本**：`McpMod.Formatting.cs` 中 `kw is List<string>` 恒 `false` 致关键词永不渲染、提示错误动作名 `treasure_claim_relic`、裸字典下标可抛 500、树遍历无环路防护；`deploy_mod.sh` 与 `.csproj` 仅判目录存在不校验 `sts2.dll`、缺 Linux 路径、直接 `cp` 覆写运行中 DLL、`.csproj` 缺 `<Version>0.4.0</Version>`。
- **具体修改要求**：
  1. 在 `McpMod.MultiplayerState.cs` 移除 `GET` 内 `OpenInventory()` 调用，镜像单人修复补齐 `!mapIsOpen`、`NGameOverScreen`、`seed`/`build_id` 与战斗复活字段；完善 `ExecutePlayCard` / `ExecuteUsePotion` / `ExecuteDiscardPotion` / `ExecuteShopPurchase` 的合法性检查、异步失败观察及多人队友目标支持。
  2. 加固 `McpMod.SettingsUI.cs`：所有访问缓存节点处检查 `GodotObject.IsInstanceValid(...)`（必要时重新查找或安全退避），`SaveManager.Instance?.PrefsSave` 判空，`InstantModeHoverTipPatch` 包入 `try/catch`。
  3. 对齐 `BuildGameState` 与 `ExecuteMenuSelect` 的菜单屏优先顺序（具体子屏优先于父菜单），补全 `compendium`/`settings` 的 `back` 操作；改用 `YesButton`/`NoButton` 公共属性、`GetInstanceFieldValue` 基类查找与门控后的 `NGameOverScreen` 操作；完善 `Custom`/`Blitz`/`Dread` 屏幕 `Ascension` 与 `Seed` 安全设置。
  4. 修复 `McpMod.Formatting.cs`（兼容 `List<Dictionary<string, object?>>` 关键词渲染、修正 `claim_treasure_relic`、改用 `TryGetValue` 安全取值、补充愚者资源展示与 `BuildFuturePathTree` 防环保护）。
  5. 加固 `scripts/deploy_mod.sh` 与 `STS2_MCP.csproj`：校验目录中实际存在 `sts2.dll` 再选定 `GAME_DIR`、补全 Linux 默认 Steam 路径、用临时文件 + `mv` 原子替换 `STS2_MCP.dll`、并在 `.csproj` 增加 `<Version>0.4.0</Version>`。
- **验收标准与状态更新提醒**：
  - 执行 `./scripts/deploy_mod.sh` 编译并部署成功；确认无死分支/格式报错。
  - 执行 `./scripts/deploy_mod.sh` 完成编译与部署，将 `FIX-11` 状态更新为 `[已完成，待本批审计]`（建议独立 `git commit`）；至此 **`CP3`（`FIX-09` ~ `FIX-11`，含 `FIX-10` 跨层契约重点）收口**，**一次性提醒用户重启《杀戮尖塔 2》客户端**，汇总本批改动与构建结果并**停机等待本批集中审计**。

---

### Phase 4：局外边界、合规去 STS1 化、测试提速与文档/架构收口（`FIX-12` ~ `FIX-16` · 检查点 `CP4` & `CP5`）

> [!NOTE]
> **`CP4`（局外与 CLI 线：`FIX-12 → FIX-13`）**：依赖 `CP1` 底座，与 `CP2`（战斗线）和 `CP3`（C# 模组线）相互解耦，完成 `FIX-13` 后收口停机集中审计。

#### `FIX-12`（`CP4 · 1/2`）：局外引擎全边界修复（商店 / 假商 / 营火 / 奖励 / 事件 / 选牌 / 手牌 / 先古 / 药水）

- **涉及文件与定位**：
  - `sts2_auto/core/route_shop_engine.py:675-723, 876-907, 1085-1352, 1456-1612`
  - `sts2_auto/core/event_engine.py:64-134, 181-269, 345-580, 595-872, 915-998, 1202-1322, 1466-1520, 1743-2121, 2287-2584`
  - `sts2_auto/core/draft_engine.py:136, 1465-1472`
  - `sts2_auto/core/monster_engine.py:474`
  - `sts2_auto/core/context_compiler.py:108-117, 193-197, 232, 562`
- **问题根因与现状**：
  1. **商店与假商**：未就绪商店（`items == []` 且带 `shop.error`）直接离店并销毁 `shop_plan_queue`；`_resolve_shop_step_index` 传 `index` 后不回退 `want_id` 导致购买位移买错，且拒绝 `"id": "CARD_REMOVAL"` 与 `"RELIC."`/`"POTION."` 前缀；`card_cost == 0` 因 `or "1"` 算成 1 费；未判 `status == "ok"` 即扣账入库；假商无血量判断强扔 `Foul Potion` 进战并丢弃 `shop_plan[1:]`。
  2. **营火与奖励**：`Miniature Tent` 满血+无可升级牌+`can_proceed=False` 时循环发 `proceed` 卡死；`handle_rewards` 在过滤循环内就发 `discard_potion` 且缺 `SOZU` 守卫；卡包延迟 1 帧导致 `last_claimed_card_items_count` 错跳过未开卡包；`current_pack_rerolled` 未在非奖励卡包路径复位，且空/注入跳过未显式传 `"option": "Skip"`；战中印牌三选一被当成永久抓牌写入 `tracked_deck`。
  3. **事件、选牌、手牌与先古**：`handle_event` 读 `title`/`description` 导致发空事件描述、`Pay X Gold` 算成得金币、`TINKER_TIME`/`AMALGAMATOR` 查错协同键、含连字符文本误扣 Max HP 分、传锁定下标误点第 1 个未锁选项；`handle_card_select` `target_card_index` 抢在 `target_card_id` 前、单选 `is_up_to` 跨帧不能 confirm、事件升级弹窗忽略 `event_card_select`、瓶装遗物/附魔提示因含 `"hand"`/`"draw pile"` 被误判战中；`handle_hand_select` 先降序再切片、`"put"` 放牌堆顶路由成弃牌（把诅咒/灼伤置顶）、`min_select == 0` 强留诅咒、`max_select >= 2` 启发式只选 1 张；`evaluate_ancient_option` 一幕劫持 `DARV` 且固定分跳过通用描述回退；`evaluate_potion_quality` 与 `get_boss_potion_bonus` 漏读 `potion_description` 且 `"essence_of_darkness"` 大小写恒不匹配。
- **具体修改要求**：
  1. 商店/假商遇 `shop.error` 或未就绪空列表且 `not can_proceed` 时等待重试（带有限重连/超时退出），绝不直接离店及抹除 `shop_plan_queue`；`_resolve_shop_step_index` 支持在 `index` 失配（分类或 ID 不符）时回退按 `want_id` 查找、把 `"CARD_REMOVAL"` 映射为 `card_removal` 类别并剥离 `RELIC.`/`POTION.` 前缀；用 `is not None` 读取 `card_cost == 0`；成功购买后再记账；为假商 `Foul Potion` 自动投掷增加血量/战损安全评估并尊重 `yield_for_agent`，同时持久化 `shop_plan_queue` 支持多步购买。
  2. `handle_rest_site` 为 `Miniature Tent` 分支补齐 `elif rest_opt and not can_proceed:` 兜底（兼容 `"index"` 别名且成功后再写入 `rest_smith` 绑定）。
  3. `handle_rewards` 将 `discard_potion` 延后到确定即将领取该药水且检查非 `SOZU` 后执行；为 `last_claimed_card_items_count` 增加错误校验与防抖；`handle_card_reward` 显式传 `{"action": "skip_card_reward", "option": "Skip"}`，在 pick/skip/sacrifice 时复位 `current_pack_rerolled`，并严格隔离 `in_combat` 不污染 `tracked_deck`。
  4. `handle_event` 优先读 `event_name`/`body`（回退 `title`/`description`），修正金币消耗与协同键名、连字符文本判断及锁定索引拒绝；`handle_card_select` 优先匹配 `target_card_id` 再回退 `target_card_index`、修复 `is_up_to` 跨帧 confirm 与 `event_card_select` 绑定、精确识别战斗状态不误判瓶装遗物；`handle_hand_select` 先按 `[:max_select - len(selected)]` 切片再降序点击、修复 `"put"` 置顶正向排序、允许 `min_select == 0` 且无值得保留牌时直接 confirm 0 张、支持多张保留；修复 `evaluate_ancient_option` 与 `handle_relic_select`（按具体遗物描述/协同评估，不劫持 `DARV`）。
  5. `evaluate_potion_quality` 与 `get_boss_potion_bonus` 兼容读取 `potion_description` 与 `description`，修正 `"ESSENCE_OF_DARKNESS"` 大小写，修正 `Delicate Frond` / `max_potion_slots` 默认值与 `context_compiler` 升级分组键（按附魔 ID 区分）及 `is_block_card` 误判。
- **验收标准与状态更新提醒**：
  - 对上述每条局外路径均补齐离线回归单测（尤其未就绪商店、索引漂移、Tent 满血无升级、`SOZU`、假商、`event_name`/`body`、`"put"` 手牌、单选 `is_up_to` 跨帧、药水描述匹配）。
  - 全量测试通过后，将 `FIX-12` 状态更新为 `[已完成，待本批审计]`（建议独立 `git commit`），随后直接推进 `FIX-13`。

---

#### `FIX-13`（`CP4 · 2/2 收口`）：CLI / 菜单 / 结算 / `watch` 鲁棒性与自适应校准公式修正

- **涉及文件与定位**：
  - `autoplay.py:579, 801, 1344-1353, 1431-1495, 1622, 1648-1691, 2054-2123, 2360-2372, 2546-2550, 2703-3102, 3186, 3297-3352, 3421-3726, 3818-3918`
  - `sts2_auto/adaptive.py:98-161, 392-424, 516, 574-576, 698, 713, 790, 834, 937-945`
  - `sts2_auto/state.py:509`
  - `sts2_auto/core/route_shop_engine.py:56-61, 101, 117-118, 547-548`
  - `sts2_auto/core/monster_engine.py:498, 510`
- **问题根因与现状**：
  1. **菜单与 CLI 缺陷**：`dispatch_state` 在有存档时先于 `yield_for_agent` / `--auto-start` 自动点 `continue`；注入 `start_new_run` 时过滤掉了 `random_character_unlocked`；`start_new_run` 不查中间 `menu_select` 错误码；`inject --ask-setup` 被忽略；`--character` 默认值使其无法显式重切 `RANDOM_CHARACTER`；非法的 `--ascension` 与空/非法注入载荷静默吞掉；`main()` 缺顶层异常 JSON 兜底；`os.system("osascript ...")` 污染 stdout 且不可跨平台。
  2. **结算与守护循环缺陷**：`_advance_game_over_to_main_menu` 一次性布尔锁遇动画防抖吞点击即死等；`watch`/`watch-ooc` 复位后下一帧再逢 `game_over` 会误判新局并重算/写双份复盘；`run_continuous` 缺 30 次熔断与 `ShopStateSerializationError` 处理；`step_autopilot` 盲目 `stuck_counter > 25` 发 `proceed`。
  3. **自适应与三幕楼层错位**：`evolve_macro_strategy_on_batch_complete` 用全局参数反写覆盖各职业独立进化成果，且缓存读取返回可变全局引用；`adaptive.py:576` 把一幕 Boss 战败（F17）与三幕战败（F46）全记为 `act: 2`，且用全 3 幕总掉血对比 `38.0` 误罚 48 层通关局；`DEFAULT` 写入 `ironclad_params.json`；`parse_recap_markdown_runs` 误匹配正文 `"通关"`、胜局默认 33 层及双算事件伤；`state.py:509` 把诅咒计入 `picked_cards`；`% 17` 幕内楼层在二三幕严重漂移；`act_boss` 跨幕未清且忽略 A10 双 Boss，Act 2/3 地图均判为 `OVERGROWTH`。
- **具体修改要求**：
  1. 在 `dispatch_state` 中尊重 `yield_for_agent` 与显式新开局 `--auto-start`/`--character`/`--game-mode`，仅在无明确新局意图且需要自动续局时才点 `continue`；传入完整 `state` 给 `start_new_run` 并校验中间步返回值；修复 `ev_obj.get("event_id")` 提取。
  2. 修复 `_advance_game_over_to_main_menu`：基于实时 `actionable_options`/`stage` 允许安全重试并确认实际返回 `"menu"`；修复 `watch`/`watch-ooc` 在 `game_over` 阶段记住已结算签名不重复 `Run Identified` / 写复盘并清理 `.sts2_act_handoff.md`；为 `run_continuous` 补 30 次熔断与商店 500 退避，改善 `step_autopilot` 盲发 `proceed`（按屏幕判断与日志告警并在达 30 次时熔断）。
  3. 为 CLI `main()` 增加统一异常 JSON 输出（exit 1）；严格校验注入载荷结构与 `--ascension`；区分 CLI `--character` 未传（`None`）与显式 `"RANDOM_CHARACTER"`；使 `RUN_SETUP_PROMPT` 缺省进阶对齐 `"MAX"`，并清理 `osascript` 对 stdout 的影响。
  4. 修复 `adaptive.py`：停止用全局参数覆写职业独有进化参数；所有 `load_*` 返回深拷贝或不可污染副本；以真实幕数或 STS2 三幕区间（Act 1 `<=17`、Act 2 `18..33`、Act 3 `>=34`）判定 `act_val` 并按幕平均/每层掉血校准战损指标；停止把 `"DEFAULT"` 写进 `ironclad_params.json`；修复战报解析精确行匹配、`state.py:509` 过滤 `STATUS_AND_CURSE_IDS`、以及真实三幕分幕楼层（`% 17` 替换为按实际 `act` 与三幕结构判断）、跨幕清零 `act_boss` 并适配 `map.bosses` 与 Act 2/3 生态群落。
- **验收标准与状态更新提醒**：
  - 回归单测覆盖：有存档时 `--auto-start` 不误点 `continue`、`game_over` 防抖重试与 `watch` 单次复盘、`main()` 非法 JSON/网络错误返回 exit 1 且 stdout 仅合法 JSON、`adaptive` 不覆盖职业参数且三幕 `act` 与掉血校准准确。
  - 全量测试通过后，将 `FIX-13` 状态更新为 `[已完成，待本批审计]`（建议独立 `git commit`）；至此 **`CP4`（`FIX-12`、`FIX-13`）收口**，汇总本批改动与测试结果并**停机等待本批集中审计**。

---

> [!NOTE]
> **`CP5`（合规、提速与重构收口：`FIX-14 → FIX-15 → FIX-16`）**：须在 `CP1`–`CP4` 全部合并后按序串行推进；其中 **`FIX-16`** 为架构重点节点（巨型函数拆分与门面收口），全部完成后在 `FIX-16` 停机等待最终集中审计。

#### `FIX-14`（`CP5 · 1/3`）：全仓 STS1 遗留词条彻底清零与静态扫描器统一升级

- **涉及文件与定位**：
  - 生产代码：`sts2_auto/core/combat_engine.py:1461, 2551, 4593`（以及清除 `is_nob` 残余）、`sts2_auto/core/monster_engine.py:419, 720, 734, 736`、`sts2_auto/core/event_engine.py:2404`、`sts2_auto/core/draft_engine.py:1503, 1519`、`sts2_auto/adaptive.py:176-177`
  - 测试与文档：`tests/test_gate1.py`、`tests/test_gate2.py`、`tests/test_m2_combat_jit.py`、`tests/test_m7_combat_turn_plan.py`、`tests/test_m8_live_bugfixes.py`、`tests/test_m9_combat_only_mode.py`、`tests/test_v28_bugfixes.py`、`tests/test_v29_bugfixes.py`、`tests/test_v210_bugfixes.py`、`tests/test_recap.py`、`tests/test_audit_step3.py`、`tests/test_audit_step4.py`、`tests/test_m1_sieve_and_macro.py`、`tests/test_m5_e2e_scaffold.py`
- **问题根因与现状**：
  1. 现有 3 套重叠正则扫描器均剥离 `#` 注释、大小写不全、且跳过 C# 与文档，致使一代 `G-Nob`、`A Thousand Cuts`、`Metallicize`、`Flight`、`Shackled`、`PARASITE`、`PAIN`、`ambrosia`、`cultist`、`steroid`、`fear`、`LOOTER`、`SLAVER` 等 STS1 词条在生产代码中残留，且测试夹具中大量使用 `Disarm`、`Carnage`、`Slaver`、`Spiker`、`Orb Walker`、`Jaw Worm`、`nob_1`、`Louse`（非 `Louse Progenitor`）与虚构卡牌（`WAH_CLEAVE`、`DEMON_SLAYER`、`SHIELD_CHARGE`、`HEAVY_BLOW`）。
  2. 存在 5 处空壳/假测试（如 `test_audit_step4.py:test_8` 自写循环自证、`test_m5:test_4` 对 `.gitignore` 忽略目录跑 `git status`、`test_m8:test_12` 硬编码查 `log_batch_1.log`、`test_m9`/`test_m10` 未传 `recap_dir` 从未执行 `write_run_recap`、`test_gate2:test_6` 未兑现文档断言）。
- **具体修改要求**：
  1. 彻底清除生产代码中全部未在 STS2 确认存在的 STS1 卡牌/药水/遗物/敌人/能力词条（逐一对照 `sts2.dll` / `Slay the Spire 2.pck` 或权威 STS2 数据库核实，替换为真实 STS2 原生机制）。
  2. 将测试夹具中的 `Disarm`、`Carnage`、一代怪及虚构卡替换为真实 STS2 原生卡牌与怪物（例如用真实存在的 STS2 永续减力/虚弱卡替代 `Disarm` 对照组）。
  3. 合并 3 套重复扫描器为一套统一、快速、大小写严格且覆盖 `.py`、`.cs`、文档（含注释与 docstring，允许扫描器自身白名单定义文件排除自匹配）的 STS1 词条合规门禁。
  4. 修复上述 5 处空壳/失灵单测，确保每个测试均真实调用生产代码并有实质断言。
- **验收标准与状态更新提醒**：
  - 统一后的 STS1 全仓静态扫描 `0` 命中；5 处重构后的测试真实执行并全部通过。
  - 全量测试通过后，将 `FIX-14` 状态更新为 `[已完成，待本批审计]`（建议独立 `git commit`），随后直接推进 `FIX-15`。

---

#### `FIX-15`（`CP5 · 2/3`）：补齐核心盲区测试并将全量离线测试压回 `< 0.5s`

- **涉及文件与定位**：
  - `tests/*`（新增或扩充回归用例，并修复全局状态泄漏：`WIKI_CARD_CACHE`、`set_log_options`、`run_history.clear()`）
  - `sts2_auto/core/session_cache.py`、`sts2_auto/core/route_shop_engine.py`、`autoplay.py`
- **问题根因与现状**：
  1. 多项核心路径 0 自动化覆盖：多步 `shop_plan` 索引漂移、损坏/非字典 `.session_cache.json` 恢复、`watch` / `watch-ooc` 断连重连/HTTP 500/`--no-gold-loot`/`--auto-start`/`KeyboardInterrupt`、CLI `main()` 非法 JSON 与网络出错返回 exit 1、`handle_crystal_sphere`、Python↔C# JSON 契约校验、`bootstrap_from_existing_recaps`。
  2. 当前全套测试耗时 `~0.87–1.00s`，超出文档 `< 0.5s` / `< 0.6s` 目标：3 份重复全仓正则扫描耗 `~202 ms`；`SessionCache._save` 单次测试跑中高频 pretty-print 写盘 1,114 次（占 31.5% CPU）；`handle_map` 每次重复触发 O(N²) `analyze_deck_archetype`。
- **具体修改要求**：
  1. 补齐上述全部核心盲区的离线单测（含与 C# `McpMod.StateBuilder.cs` / `Actions.cs` 字段契约一致的 schema 校验测试）。
  2. 消除测试间全局状态泄漏：在测试通用基类或关键套件 `setUp`/`tearDown` 中统一重置 `run_history`（用 `reset_run_history()` 替代 `.clear()`）、清空 `WIKI_CARD_CACHE`、恢复日志选项。
  3. 性能优化将全套测试耗时压回 `< 0.5s`：统一单次全仓 STS1 扫描（在 `FIX-14` 基础上消除重复读盘）；优化 `SessionCache._save`（仅状态变更且必要时落盘或使用紧凑格式/减少冗余序列化写入）；优化 `handle_map` 避免对卡组每张牌重复调用全量 `analyze_deck_archetype()`（预先计算一次传入或缓存）。
- **验收标准与状态更新提醒**：
  - 实测 `python3 -m unittest discover -s tests` 全部通过、耗时稳定 `< 0.5s`、且新补齐盲区用例全部真实有效。
  - 全量测试通过后，将 `FIX-15` 状态更新为 `[已完成，待本批审计]`（建议独立 `git commit`），随后直接推进 `FIX-16`。

---

#### `FIX-16`（`CP5 · 3/3 收口 · 架构重点`）：文档一致性收口、版本同步与工程债清理

- **涉及文件与定位**：
  - `.gitignore`、`handover.md`、`README.md`、`.agents/skills/sts2-climb/SKILL.md`
  - `sts2_auto/__init__.py`、`sts2_auto/state.py`、`sts2_auto/combat.py`、`sts2_auto/events.py`、`sts2_auto/adaptive.py`、`sts2_auto/core/combat_engine.py`、`autoplay.py`
- **问题根因与现状**：
  1. `.gitignore:27` 忽略 `handover.md` 与 `AGENTS.md` §2 要求“修复提交时清理 `handover.md` 并 `git commit`”直接冲突；`handover.md` 自相矛盾（L3 写愚者通 A0–A6，L16 写已通 A2 解锁 A3，且把已实装的 8 张音律牌仍列为 TODO，实际仅剩 `DISLIKE_YOU`、`EXPLOSIVE_ARROWS`、`HARMONIC_SHIELD`、`LULLABY`）。
  2. `SKILL.md` 章节号 2.4 排在 2.3 之前、L302 错写 `Fruit Juice` 不占药水槽、OOC Schema 表缺失已支持动作、`PERSISTENT_RUN_STATE_KEYS` 列表过期；`README.md` 目录树、接口清单（缺 `/api/v1/profile`）、版本与测试描述已过时；`state.py` 默认版本仍为 `v0.113.0`（当前 `v0.113.1`）。
  3. 工程债：`combat_engine.py` 单文件近 7,000 行（`beam_search_best_turn_action` 2,155 行、`handle_combat` 1,324 行）；`adaptive.py` 存在死变量与 8 个废桩；`autoplay.py` 约 18 个未使用导入与 `watch`/`watch-ooc` 大段重复；门面层 `sts2_auto/combat.py:play_card_safely` 吞掉了 `api_post_fn` 参数且 `import *` 污染 `__all__`。
- **具体修改要求**：
  1. 解决 `.gitignore` 与 `AGENTS.md` 对 `handover.md` 跟踪策略的矛盾并同步更新 `handover.md`（如实反映当前 A0–A8 进度与仅剩的 4 项愚者未接细化机制，或按规范纳入跟踪管理）；同步修复 `SKILL.md` 章节号、`Fruit Juice` 实装行为、完整 CLI 参数/Schema 表与 `README.md` 目录树/端点列表/版本号说明；将 `state.py` 兜底默认游戏版本与 `sts2_auto/__init__.py` 版本按实际对齐更新（同步修正相关版本断言测试）。
  2. 清理 `autoplay.py` 未使用导入，抽取 `watch_combat_only` 与 `watch_ooc_only` 的公共守护循环骨架消除重复；清理 `adaptive.py` 死参数/废代码与 `McpMod.StateBuilder.cs` 死分支（如改动 C# 须重跑 `./scripts/deploy_mod.sh`）。
  3. 修复门面层 `sts2_auto/combat.py`（为 `play_card_safely` 透传 `api_post_fn`、显式管理 `__all__` 不泄漏标准库符号）与 `sts2_auto/events.py`（补全 `__all__`）；在不破坏现有导入与单测兼容性的前提下，将 `combat_engine.py` 中的超长巨型函数按单一职责拆分为清晰的内聚子模块/辅助函数（状态初始化、动作展开、评估打分、药水决策）。
- **验收标准与状态更新提醒**：
  - 全量 `python3 -m unittest discover -s tests` 100% 通过且耗时 `< 0.5s`；`git status` 洁净无脏文件；所有文档与代码行为一致。
  - 完成后将 `FIX-16` 状态更新为 `[已完成，待本批审计]`（建议独立 `git commit`）；至此 **`CP5`（`FIX-14` ~ `FIX-16`，含 `FIX-16` 拆分与门面重构重点）全部收口**，汇总本批改动、耗时与检查结果并**停机等待最终集中审计**。

# Slay the Spire 2 AI 自动化策略交接与 Step 3 审计终期报告

> **文档定位**：记录项目当前最新架构状态、Step 3 第三轮实施成果，以及经《杀戮尖塔 2》实机本地模组百科接口（`http://127.0.0.1:15526/api/v1/wiki`）与运行态穿透审计后的最终核验结论。

---

## 1. Step 3 审计验收最终总览

* **全套单测极速与全离线保证**：全套 38 项单测在本地离线与在线双态下均约 **`0.22s`** 运行完毕，网络请求被 `AssertionError` 严格物理切断，零超时零卡死。
* **`config.py` 全表词条真值核验**：全表 **340 个非基础卡牌 ID** 经实机 `/api/v1/wiki` 校验，**100% 精确属于二代原生卡牌**。
* **全仓 STS1 词条静态清零**：对 `sts2_auto/` 与 `tests/` 全目录扫描 19 项禁用词条，违规数为 **`0`**。
* **参数与基线无污染**：`strategy_params.json` 与 `sts2_auto/params/shared_knowledge.json` 严格对齐 74 个真实 Steam `.run` 局数据，`total_runs_calibrated == 74`，且零测试用例脏数据。

| 模块编号 | 模块内容 | 最终审计状态 | 核心实现与核验结论 |
| :--- | :--- | :--- | :--- |
| **C.1** | `Armaments` 升级边际估值与测试 Mock 化 | **已通过** | 在线/离线双态下 `Armaments` 升级分均高出 `Twin Strike` `> 30.0` 分 |
| **C.4** | `state` 跨局重置、多目标选牌守卫与 3 处接线 | **已通过** | 跨局状态重置完整；`handle_card_select` 多目标不提前退出；`Symbiote` 与 `player` 透传生效 |
| **D.1** | 统一 `status` / `statuses` 状态读取并补全 Beam 去重签名 | **已通过** | `combat_engine.py` 与 `monster_engine.py` 统一兼容 `status`/`statuses`/`powers`；`state_signature` 补入受击段数与 `gambit_played` 去重键 |
| **D.2** | 封堵无留甲体系时遇到小额伤害乱开 `THE_GAMBIT` 暴毙漏洞 | **已通过** | 识别 `BLUR` 与 `STURDY_CLAMP`；无留甲且非紧急情况禁止在首回合打出 `THE_GAMBIT` |
| **D.3** | 根除 `shared_knowledge.json` 写入反向覆盖，恢复 `74` 局真实基线 | **已通过** | 以 `shared_knowledge.json` 为唯一主读写源，单向同步至 `strategy_params.json`，消除被假测试局污染的基线 |
| **D.4** | 肃清最后 4 处漏网一代词条（`CARNAGE` / `HEAVY_BLADE` / `GLASS_KNIFE` / `CLEAVE_ALT` / `COLLECT`） | **已通过** | `draft_engine.py:1198` 与 `test_gate2.py` 全部替换为二代原生卡（`POMMEL_STRIKE`, `UPPERCUT`, `SKEWER` 等） |
| **D.5** | 重写 `test_audit_step3.py` 消除伪单测，建立端到端硬验收门禁 | **已通过** | 7 项端到端推演断言全部真实调用 `beam_search_best_turn_action`，单挑甲虫与 `THE_GAMBIT` 出牌序列验证完毕 |

---

## 2. 核心架构与关键变更点

1. **状态字段双向兼容（D.1）**：
   * `sts2_auto/core/combat_engine.py` 与 `sts2_auto/core/monster_engine.py` 中的 `get_enemy_status_amount` 和 `get_player_status_amount` 统一读取 `entity.get("status") or entity.get("statuses") or entity.get("powers") or []`，彻底修复了实机接口（单数）与历史测试（复数）字段分裂 Bug。
   * Beam Search 状态去重签名 `state_signature` 补入了甲虫扣血段数 `min(hp_hits_taken, slumber)` 与 `gambit_played`，防止状态折叠错误剪枝。

2. **THE_GAMBIT 留甲与风控收紧（D.2）**：
   * 必须在已激活留甲（`BARRICADE`, `BLUR`, `STURDY_CLAMP`）、或手牌持有保留组件（`PROLONG`, `BLUR`, `BARRICADE`, `ENTRENCH`, `BODY_SLAM`）、或遭受严重险情（`init_unblk >= 18` 或 `>= 35% HP`）时才允许打出。普通小额刮痧（如 `Seapunk 6` 伤）严格禁打，避免自挂一触即死 Debuff。

3. **自适应知识库单向闭环（D.3）**：
   * `update_from_run_telemetry` 直接操作 `shared_knowledge.json`；更新后只由 `shared` 向 `strategy_params.json` 单向镜像同步，取消了任何从 `params` 反向覆盖 `shared` 的逻辑。
   * 删除了 `load_shared_knowledge` 中对存在文件的二次反向反填，确保卡牌重做检测清理旧增量后不会被再次复活。

4. **端到端测试与全仓防护门禁（D.4 / D.5）**：
   * 全仓禁止 19 项 STS1 词条，静态扫描门禁覆盖至 `sts2_auto/` 与 `tests/`。
   * `test_audit_step3.py` 包含 7 项严苛推演，验证了单挑沉睡甲虫精确产出 `Shiv -> Shiv -> Bludgeon`、无留甲打小怪不出 `The Gambit` 等核心行为。

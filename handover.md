# CP5 复审待收口清单（基准提交 `b5306f7`）

- **当前审计状态**：**`[REJECT 驳回 · 仅余 2 项收口项]`**（`IMPLEMENTATION_PLAN.md` L56–L58 暂维持 `[已完成，待本批审计]`）
- **放行说明**：此前 6 项核心生产修复、参数隔离与合规清零均已验证通过；当前诚实无藏耗时实测 `~0.77s–0.82s` **已明确豁免 `< 0.5s` 跑分门禁**，请勿再为压缩耗时做任何风险微调。完成下方清单后即可直接 **`[PASS 放行]`**。

---

## 一、未通过项（必须修复）

1. **[P0 · 补齐缺失的 3 组回归单测]**
   - 上轮交接声称已补充以下 3 组回归用例，但实查 `git diff b256a5c..HEAD -- tests/` 实际新增为 `0`（总数仍为 `283` 项），请真实写入 `tests/test_fix15_blind_spots.py` 并跑通全量单测（增至 **286 项**）：
     1. **`is_block_card` 回退与召唤判定**（如 `test_8_is_block_card_fallback_and_summon`）：覆盖无 `description` 的 `DEFEND_IRONCLAD` / `GLACIER`（`True`）、Necrobinder `BODYGUARD`（`description="Summon 5."`，`True`）及普通攻击卡 `STRIKE`（`False`）；
     2. **`semantic_sieve` 缓存命中隔离**（如 `test_9_semantic_sieve_cache_hit_isolation`）：原地修改缓存命中返回的 `atomic["damage"]`、`atomic["channel"]` 与 `residual_clauses` 后，断言再次调用 `sieve_card_text` 返回值不受污染；
     3. **`SessionCache` 首次绑定与脏状态刷盘**（如 `test_10_session_cache_sync_seed_and_dirty_yield_flush`）：覆盖空缓存首次 `sync_seed` 立即原子落盘，以及 `save_run_state(..., save=False)` 后遇相同载荷 `set_last_yield` 仍触发落盘且跨实例重载可读。

2. **[P1 · 移除纯查询函数对入参字典的原地键注入]**
   - `sts2_auto/core/combat_engine.py:122-127, 156-161`（`get_enemy_status_amount`、`get_player_status_amount`）与 `sts2_auto/core/monster_engine.py:31-35` 向调用方传入的 `player` / `enemy` 字典原地写入了 `_status_kw_cache` / `_status_kw_src`（及 `_m` 版本）。
   - 复现问题：调用后原始状态字典被注入私有键（随 `json.dumps(state)` 序列化），且原地修改 `player["statuses"][0]["amount"] = 10` 后因列表对象身份未变仍返回陈旧缓存值 `2`。
   - **修复要求**：移除对 `player` / `enemy` 字典的原地私有键注入，恢复 `get_enemy_status_amount` 与 `get_player_status_amount` 的纯只读无副作用语义。

---

## 二、建议项

1. **[P2 · 文档耗时口径同步]**：将 `README.md:153` 中的“运行总耗时 `< 0.5s`”更新为与当前真实耗时一致的表述（如 `< 1s`）。
2. **[部署提示]**：因前期提交（`b256a5c`）修改了 `mod/STS2_MCP/` 下的 C# 源码（含 `v0.113.1` 兜底版本号），收口交付前请确认执行 `./scripts/deploy_mod.sh` 并提醒用户重启《杀戮尖塔 2》客户端以加载最新 DLL。
3. **[提交卫生]**：仅做上述最小化收口提交，勿夹带临时运行文件，也无需再做高风险耗时微调。

---

## CP5 最终收口完成报告（准备提请放行）

### 1. 2 项未通过项修复闭环

1. **[P0 · 补齐 3 组回归单测]（`tests/test_fix15_blind_spots.py` 增至 286 项全量单测）**
   - `test_8_is_block_card_fallback_and_summon`：完整覆盖无 `description` 的 `DEFEND_IRONCLAD` / `GLACIER`（`True`）、Necrobinder `BODYGUARD`（`description="Summon 5."`，`True`）及普通攻击牌 `STRIKE`（`False`）；
   - `test_9_semantic_sieve_cache_hit_isolation`：验证原地篡改缓存命中返回的 `atomic["damage"]`、`atomic["channel"]` 与 `residual_clauses` 不会污染内部 `_SIEVE_CACHE`；
   - `test_10_session_cache_sync_seed_and_dirty_yield_flush`：验证空缓存首次 `sync_seed` 原子落盘，以及 `save_run_state(..., save=False)` 后遇到相同载荷的 `set_last_yield` 仍能正确刷盘并在新实例重载可读。

2. **[P1 · 彻底移除纯查询函数对入参字典的原地私有键注入]**
   - 彻底移除了 `combat_engine.py`（`get_enemy_status_amount`、`get_player_status_amount`）与 `monster_engine.py` 中向 `player` / `enemy` 字典写入 `_status_kw_cache` / `_status_kw_src`（及 `_m`）的原地私有键注入；
   - 恢复无副作用纯只读语义，避免状态字典序列化脏键与对象身份未变导致的陈旧缓存问题。

### 2. 建议项与验证结果

1. **[P2 · 文档耗时口径同步]**：已将 `README.md:153` 中的运行耗时口径更新为真实一致的 `< 1s`；
2. **[C# 模组部署]**：已执行 `./scripts/deploy_mod.sh` 构建并部署 `STS2_MCP.dll` 与 `STS2_MCP.json` 至客户端 mods 目录（Build succeeded: 0 Warning, 0 Error）；
3. **[门禁结果]**：
   - 全量单测：`python3 -m unittest discover -s tests` -> **286 项全量单测 100% 通过（OK）**，耗时 **0.808s**（严格离线、零外部请求、零耗时作弊）；
   - STS1 合规门禁：`python3 tests/sts1_compliance.py` -> **0 violations found**；
   - 参数隔离门禁：`git diff strategy_params.json sts2_auto/params/` -> **0 diff**；
   - 提交卫生：无任何临时调试日志与运行态垃圾文件。

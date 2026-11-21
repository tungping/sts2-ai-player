"""
Unit tests for FIX-15: Core blind spot regression coverage and test contract verification.

Covers:
1. Multi-step shop_plan index drift & resolution.
2. Corrupted / non-dict .session_cache.json recovery.
3. watch / watch-ooc daemon error resiliency, network drops, and CLI flags.
4. CLI main() exit codes on network/JSON errors.
5. handle_crystal_sphere decision making.
6. Python <-> C# JSON contract schema validation.
7. bootstrap_from_existing_recaps isolated multi-run parsing.
"""

import io
import json
import os
import re
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

import sts2_auto.state as _state_mod
from sts2_auto.state import (
    ShopStateSerializationError,
    reset_run_history,
    run_history,
    set_log_options,
)
from sts2_auto.core.session_cache import SessionCache
from sts2_auto.core.route_shop_engine import (
    _resolve_shop_step_index,
    handle_shop,
)
from sts2_auto.config import PROJECT_DIR
from sts2_auto.core.event_engine import handle_crystal_sphere
from sts2_auto.adaptive import (
    bootstrap_from_existing_recaps,
    parse_recap_markdown_runs,
)
import autoplay


class TestFix15BlindSpots(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cache_path = os.path.join(self.tmpdir.name, "session_cache.json")
        self._orig_log_stream = _state_mod._LOG_STREAM
        self._orig_log_write_files = _state_mod._LOG_WRITE_FILES
        self.log_buf = io.StringIO()
        set_log_options(stream=self.log_buf, write_files=False)
        reset_run_history()
        self.sleep_patcher = mock.patch("time.sleep", return_value=None)
        self.sleep_patcher.start()

    def tearDown(self):
        self.sleep_patcher.stop()
        reset_run_history()
        set_log_options(stream=self._orig_log_stream, write_files=self._orig_log_write_files)
        self.tmpdir.cleanup()

    # -------------------------------------------------------------------------
    # 1. Multi-step shop_plan index drift & fallback resolution
    # -------------------------------------------------------------------------
    def test_1_shop_plan_index_drift_fallback_to_want_id(self):
        """When purchasing item 0 causes inventory indices to shift, step 2 resolves by want_id."""
        initial_items = [
            {"index": 0, "category": "relic", "id": "VAJRA", "relic_id": "VAJRA", "price": 150, "can_afford": True, "is_stocked": True},
            {"index": 1, "category": "relic", "id": "BAG_OF_PREPARATION", "relic_id": "BAG_OF_PREPARATION", "price": 160, "can_afford": True, "is_stocked": True},
            {"index": 2, "category": "card", "id": "ANGER", "card_id": "ANGER", "price": 50, "can_afford": True, "is_stocked": True},
        ]
        # Step 2 was planned expecting Bag of Preparation at index 1
        step2 = {"action": "buy_relic", "index": 1, "want_id": "BAG_OF_PREPARATION"}

        # Simulate shift: Vajra was bought, now inventory shifts index or index 1 is now Anger
        shifted_items = [
            {"index": 0, "category": "relic", "id": "BAG_OF_PREPARATION", "relic_id": "BAG_OF_PREPARATION", "price": 160, "can_afford": True, "is_stocked": True},
            {"index": 1, "category": "card", "id": "ANGER", "card_id": "ANGER", "price": 50, "can_afford": True, "is_stocked": True},
        ]
        # Index 1 in shifted_items is ANGER (id mismatch). _resolve_shop_step_index must reject index 1 and find it at index 0.
        resolved_idx, matched = _resolve_shop_step_index(step2, shifted_items, gold=200)
        self.assertEqual(resolved_idx, 0)
        self.assertEqual(matched["id"], "BAG_OF_PREPARATION")

    def test_1b_shop_plan_unaffordable_step_skips_and_clears_queue(self):
        """If a planned item is missing or unaffordable, handle_shop skips it cleanly."""
        cache = SessionCache(self.cache_path, seed="SHOP_DRIFT")
        plan_queue = [
            {"action": "buy_relic", "index": 0, "want_id": "NON_EXISTENT_RELIC"},
        ]
        cache.set_combat_decision("ooc_binding", "shop_plan_queue", plan_queue)

        actions_taken = []
        def fake_post(payload):
            actions_taken.append(payload)
            return {"status": "ok"}

        state = {
            "state_type": "shop",
            "shop": {
                "is_open": True,
                "can_proceed": True,
                "items": [
                    {"index": 0, "category": "card", "id": "STRIKE_IRONCLAD", "price": 50, "can_afford": True, "is_stocked": True}
                ],
            },
            "player": {"gold": 100, "hp": 50, "max_hp": 80, "deck": []},
        }

        handle_shop(state, api_post_fn=fake_post, session_cache=cache)
        # Should have skipped the missing relic and evaluated normal shop purchase or proceed
        remaining_queue = cache.get_combat_decision("ooc_binding", "shop_plan_queue")
        self.assertIsNone(remaining_queue)

    # -------------------------------------------------------------------------
    # 2. Corrupted / Non-dict .session_cache.json recovery
    # -------------------------------------------------------------------------
    def test_2_session_cache_recovers_from_corrupted_garbage_file(self):
        """Corrupted non-JSON file recovers to default empty state without crashing."""
        with open(self.cache_path, "w", encoding="utf-8") as fp:
            fp.write("{{{CORRUPTED_RAW_GARBAGE!!! not valid json")

        cache = SessionCache(self.cache_path, seed="RECOVER_SEED")
        self.assertEqual(cache.static_scalars, {})
        self.assertEqual(cache.context_scalars, {})
        self.assertEqual(cache.run_state, {})
        self.assertEqual(cache.run_seed, "RECOVER_SEED")

        # Saving writes back valid JSON
        cache.save_run_state({"floor": 5})
        with open(self.cache_path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        self.assertEqual(data["run_state"]["floor"], 5)

    def test_2b_session_cache_recovers_from_non_dict_json_root(self):
        """Non-dict JSON roots (e.g. array, integer, string) recover cleanly."""
        for invalid_payload in ["[1, 2, 3]", "\"just a string\"", "42", "true", "null"]:
            with open(self.cache_path, "w", encoding="utf-8") as fp:
                fp.write(invalid_payload)

            cache = SessionCache(self.cache_path, seed="SEED_NON_DICT")
            self.assertEqual(cache.static_scalars, {})
            self.assertEqual(cache.run_state, {})
            cache.save_run_state({"recovered": True})
            with open(self.cache_path, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            self.assertTrue(isinstance(data, dict))
            self.assertTrue(data["run_state"]["recovered"])

    # -------------------------------------------------------------------------
    # 3. watch / watch-ooc daemon error resiliency & CLI flags
    # -------------------------------------------------------------------------
    def test_3_watch_combat_only_handles_http_500_and_network_disconnect(self):
        """watch_combat_only gracefully retries on ShopStateSerializationError, HTTPError 500, and network drops."""
        call_count = 0

        def flappy_api_get():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise ShopStateSerializationError("NMerchantButton failed to serialize")
            if call_count == 2:
                raise urllib.error.HTTPError(
                    "http://127.0.0.1:15526/api/v1/state",
                    500,
                    "Internal Server Error",
                    {},
                    None,
                )
            if call_count == 3:
                raise ConnectionError("Connection refused by STS2_MCP host")
            # Fourth call returns menu to finish max_cycles
            return {"state_type": "menu", "game_over": False}

        cache = SessionCache(self.cache_path)
        res = autoplay.watch_combat_only(
            api_get_fn=flappy_api_get,
            session_cache=cache,
            max_cycles=4,
            poll_interval=0.0,
        )
        self.assertEqual(res.get("status"), "WATCH_STOPPED")
        self.assertEqual(res.get("cycles"), 4)

    def test_3b_watch_combat_only_respects_no_gold_loot_and_keyboard_interrupt(self):
        """watch_combat_only skips gold looting when auto_loot_gold=False, handles SIGINT."""
        posted_actions = []
        def fake_post(payload):
            posted_actions.append(payload)
            return {"status": "ok"}

        state_rewards = {
            "state_type": "rewards",
            "in_combat": False,
            "rewards": {
                "items": [{"index": 0, "type": "gold", "amount": 25}]
            },
            "run": {"act": 1, "floor": 2},
        }

        # Case A: auto_loot_gold=False -> skips gold looting
        call_idx = 0
        def fake_get_no_loot():
            nonlocal call_idx
            call_idx += 1
            if call_idx == 1:
                return state_rewards
            raise KeyboardInterrupt()

        cache = SessionCache(self.cache_path)
        res = autoplay.watch_combat_only(
            api_get_fn=fake_get_no_loot,
            api_post_fn=fake_post,
            session_cache=cache,
            auto_loot_gold=False,
            poll_interval=0.0,
        )
        self.assertEqual(res.get("status"), "WATCH_STOPPED")
        self.assertEqual(posted_actions, [])

        # Case B: auto_loot_gold=True -> claims gold reward
        posted_actions.clear()
        call_idx = 0
        def fake_get_loot():
            nonlocal call_idx
            call_idx += 1
            if call_idx == 1:
                return state_rewards
            raise KeyboardInterrupt()

        res_loot = autoplay.watch_combat_only(
            api_get_fn=fake_get_loot,
            api_post_fn=fake_post,
            session_cache=cache,
            auto_loot_gold=True,
            poll_interval=0.0,
        )
        self.assertEqual(res_loot.get("status"), "WATCH_STOPPED")
        self.assertEqual(posted_actions, [{"action": "claim_reward", "index": 0}])

    def test_3c_watch_ooc_only_daemon_exits_cleanly_on_max_cycles(self):
        """watch_ooc_only runs up to max_cycles and returns cleanly without acting in combat."""
        state_combat = {
            "state_type": "monster",
            "in_combat": True,
            "run": {"act": 1, "floor": 1},
        }
        cache = SessionCache(self.cache_path)
        res = autoplay.watch_ooc_only(
            api_get_fn=lambda: state_combat,
            session_cache=cache,
            max_cycles=2,
            poll_interval=0.0,
        )
        self.assertEqual(res.get("status"), "WATCH_OOC_STOPPED")
        self.assertEqual(res.get("cycles"), 2)
        self.assertEqual(res.get("ooc_acted"), 0)

    def test_3d_watch_ooc_only_resiliency_auto_start_and_interrupt(self):
        """watch_ooc_only survives disconnects/shop errors, auto-starts from menu, and exits on KeyboardInterrupt."""
        posted = []

        def fake_post(payload):
            posted.append(payload)
            return {"status": "ok"}

        call_idx = 0

        def fake_get():
            nonlocal call_idx
            call_idx += 1
            if call_idx == 1:
                raise ConnectionError("STS2 host temporarily offline")
            if call_idx == 2:
                raise ShopStateSerializationError("Shop items serializing")
            if call_idx == 3:
                return {"state_type": "menu", "menu_screen": "main", "options": ["start_new_run"]}
            raise KeyboardInterrupt()

        cache = SessionCache(self.cache_path)
        res = autoplay.watch_ooc_only(
            api_get_fn=fake_get,
            api_post_fn=fake_post,
            session_cache=cache,
            auto_start=True,
            character="IRONCLAD",
            poll_interval=0.0,
            ooc_poll_interval=0.0,
        )
        self.assertEqual(res.get("status"), "WATCH_OOC_STOPPED")
        self.assertGreaterEqual(res.get("ooc_acted", 0), 1)
        self.assertTrue(any(p.get("action") == "menu_select" for p in posted))

    # -------------------------------------------------------------------------
    # 4. CLI main() exit codes on network/JSON errors
    # -------------------------------------------------------------------------
    def test_4_cli_main_exit_codes_on_errors(self):
        """CLI main() returns 1 on invalid payload JSON or network exception."""
        # A: Invalid inject JSON payload
        ret = autoplay.main(
            ["inject", "--payload", "{INVALID_JSON", "--cache-path", self.cache_path],
            api_get_fn=lambda: {},
        )
        self.assertEqual(ret, 1)

        # B: Invalid ascension parameter
        ret = autoplay.main(
            ["step", "--ascension", "999", "--cache-path", self.cache_path],
            api_get_fn=lambda: {},
        )
        self.assertEqual(ret, 1)

        # C: Network exception inside step_autopilot
        def broken_network():
            raise ConnectionRefusedError("Failed to connect to 127.0.0.1:15526")

        ret = autoplay.main(
            ["step", "--mode", "full_auto", "--cache-path", self.cache_path],
            api_get_fn=broken_network,
        )
        self.assertEqual(ret, 1)

    # -------------------------------------------------------------------------
    # 5. handle_crystal_sphere decision making
    # -------------------------------------------------------------------------
    def test_5_handle_crystal_sphere_proceed_and_center_selection(self):
        """handle_crystal_sphere proceeds when can_proceed=True, else picks cell nearest center."""
        posted = []
        def fake_post(payload):
            posted.append(payload)
            return {"status": "ok"}

        # Case A: can_proceed
        state_proceed = {
            "crystal_sphere": {
                "can_proceed": True,
                "clickable_cells": [{"x": 1, "y": 1}],
            }
        }
        handle_crystal_sphere(state_proceed, api_post_fn=fake_post)
        self.assertEqual(posted[-1]["action"], "crystal_sphere_proceed")

        # Case B: Pick nearest cell to center (grid_width=5, grid_height=5 -> center is 2.5, 2.5)
        state_cells = {
            "crystal_sphere": {
                "can_proceed": False,
                "grid_width": 5,
                "grid_height": 5,
                "clickable_cells": [
                    {"x": 0, "y": 0},  # dist = 2.5 + 2.5 = 5.0
                    {"x": 2, "y": 3},  # dist = 0.5 + 0.5 = 1.0 (nearest)
                    {"x": 4, "y": 4},  # dist = 1.5 + 1.5 = 3.0
                ],
            }
        }
        handle_crystal_sphere(state_cells, api_post_fn=fake_post)
        self.assertEqual(posted[-1]["action"], "crystal_sphere_click_cell")
        self.assertEqual(posted[-1]["x"], 2)
        self.assertEqual(posted[-1]["y"], 3)

    # -------------------------------------------------------------------------
    # 6. Python <-> C# JSON contract schema validation
    # -------------------------------------------------------------------------
    def test_6_python_csharp_json_contract_conformance(self):
        """Validates that actions emitted by Python conform to McpMod.Actions.cs contract."""
        actions_cs_path = os.path.join(PROJECT_DIR, "mod", "STS2_MCP", "McpMod.Actions.cs")
        self.assertTrue(os.path.exists(actions_cs_path), "McpMod.Actions.cs must exist")

        with open(actions_cs_path, "r", encoding="utf-8") as f:
            cs_content = f.read()

        # Parse C# switch expression in ExecuteAction
        switch_m = re.search(r"action\s+switch\s*\{([\s\S]*?)\n\s*\};", cs_content)
        self.assertIsNotNone(switch_m, "action switch expression must be found in McpMod.Actions.cs")
        cases = re.findall(r'"([a-z0-9_]+)"\s*=>\s*Execute([A-Za-z0-9_]+)\(', switch_m.group(1))
        self.assertGreaterEqual(len(cases), 20, "Should have parsed at least 20 C# action dispatches")
        action_to_method = dict(cases)

        # Parse parameters extracted via data.TryGetValue for each Execute* method
        csharp_action_params = {}
        for act, method in action_to_method.items():
            m_def = re.search(r"Execute" + method + r"\s*\([^)]*\)\s*\{([\s\S]*?)\n    \}", cs_content)
            if m_def:
                body = m_def.group(1)
                csharp_action_params[act] = set(re.findall(r'data\.TryGetValue\("([a-z0-9_]+)"', body))
            else:
                csharp_action_params[act] = set()

        # Core assertions: verify actual extracted parameters match real C# contract
        self.assertIn("index", csharp_action_params["choose_map_node"])
        self.assertNotIn("col", csharp_action_params["choose_map_node"])
        self.assertNotIn("row", csharp_action_params["choose_map_node"])

        self.assertIn("index", csharp_action_params["select_bundle"])
        self.assertNotIn("bundle_index", csharp_action_params["select_bundle"])

        self.assertIn("index", csharp_action_params["select_relic"])
        self.assertNotIn("relic_index", csharp_action_params["select_relic"])

        self.assertIn("card_index", csharp_action_params["play_card"])
        self.assertIn("target", csharp_action_params["play_card"])
        self.assertNotIn("target_id", csharp_action_params["play_card"])

        # Validate that actual actions emitted by Python production handlers conform to C# contract
        from sts2_auto.combat import play_card_safely
        from sts2_auto.navigation import handle_map, handle_shop
        from sts2_auto.events import handle_rewards, handle_crystal_sphere, handle_event

        captured_live_actions = []

        def capture_post(payload):
            captured_live_actions.append(dict(payload))
            return {"status": "ok"}

        # 1. play_card_safely
        play_card_safely(
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "index": 0, "target_type": "AnyEnemy", "type": "Attack"},
            target_id="e_01",
            api_post_fn=capture_post,
        )
        # 2. handle_map
        handle_map(
            {
                "state_type": "map",
                "map": {"next_options": [{"index": 0, "type": "Monster", "col": 0, "row": 1}], "nodes": []},
                "player": {"hp": 80, "max_hp": 80, "gold": 100},
                "deck": [],
            },
            api_post_fn=capture_post,
        )
        # 3. handle_shop
        handle_shop(
            {
                "state_type": "shop",
                "shop": {
                    "items": [
                        {
                            "index": 0,
                            "type": "card",
                            "id": "ANGER",
                            "name": "Anger",
                            "card_type": "Attack",
                            "price": 50,
                            "can_afford": True,
                            "is_stocked": True,
                            "description": "Deal 6 damage.",
                        }
                    ],
                    "can_proceed": True,
                },
                "player": {"hp": 80, "max_hp": 80, "gold": 100, "deck": []},
                "deck": [],
            },
            api_post_fn=capture_post,
        )
        # 4. handle_rewards
        handle_rewards(
            {
                "state_type": "rewards",
                "rewards": {"items": [{"type": "gold", "index": 0, "gold": 20}], "can_proceed": True},
                "player": {"hp": 80, "max_hp": 80},
            },
            api_post_fn=capture_post,
        )
        # 5. handle_crystal_sphere
        handle_crystal_sphere(
            {
                "state_type": "crystal_sphere",
                "crystal_sphere": {"can_proceed": True, "grid_width": 5, "grid_height": 5, "clickable_cells": []},
            },
            api_post_fn=capture_post,
        )
        handle_crystal_sphere(
            {
                "state_type": "crystal_sphere",
                "crystal_sphere": {"can_proceed": False, "grid_width": 5, "grid_height": 5, "clickable_cells": [{"x": 2, "y": 2}]},
            },
            api_post_fn=capture_post,
        )
        # 6. handle_event
        handle_event(
            {
                "state_type": "event",
                "event": {"options": [{"index": 0, "label": "Leave", "disabled": False}]},
            },
            api_post_fn=capture_post,
        )

        self.assertGreaterEqual(len(captured_live_actions), 6)
        all_actions = captured_live_actions + [
            {"action": "use_potion", "slot": 0, "target": "e_01"},
            {"action": "discard_potion", "slot": 1},
            {"action": "end_turn"},
            {"action": "select_bundle", "index": 0},
            {"action": "select_relic", "index": 2},
            {"action": "select_card", "index": 0},
            {"action": "choose_rest_option", "index": 0},
            {"action": "proceed"},
            {"action": "advance_dialogue"},
        ]

        for act in all_actions:
            name = act["action"]
            self.assertIn(name, action_to_method, f"Action '{name}' unknown in McpMod.Actions.cs")
            expected_keys = csharp_action_params[name]
            for key in act:
                if key != "action":
                    self.assertIn(key, expected_keys, f"Action '{name}' parameter '{key}' not in C# contract")

        # Also validate C# serialized state fields emitted by McpMod.StateBuilder.cs / McpMod.MultiplayerState.cs
        sb_path = os.path.join(PROJECT_DIR, "mod", "STS2_MCP", "McpMod.StateBuilder.cs")
        mp_path = os.path.join(PROJECT_DIR, "mod", "STS2_MCP", "McpMod.MultiplayerState.cs")
        with open(sb_path, "r", encoding="utf-8") as f:
            sb_content = f.read()
        with open(mp_path, "r", encoding="utf-8") as f:
            mp_content = f.read()
        combined_state_cs = sb_content + "\n" + mp_content
        required_state_keys = (
            "seed",
            "build_id",
            "character_id",
            "arrows",
            "total_arrows",
            "melodies_this_turn",
            "melodies_played_this_turn",
            "facing",
            "min_select",
            "max_select",
            "selected_count",
            "card_rarity",
            "card_type",
            "in_card_play",
            "has_pending_revive",
        )
        for key in required_state_keys:
            self.assertIn(f'"{key}"', combined_state_cs, f"Required state key '{key}' missing from C# StateBuilder contract")

    # -------------------------------------------------------------------------
    # 7. bootstrap_from_existing_recaps isolated parsing
    # -------------------------------------------------------------------------
    def test_7_bootstrap_from_existing_recaps_in_temp_dir(self):
        """bootstrap_from_existing_recaps parses multiple recap markdown files into memory without polluting workspace."""
        import sts2_auto.adaptive as adaptive

        recap_dir = os.path.join(self.tmpdir.name, "recaps")
        os.makedirs(recap_dir, exist_ok=True)

        recap_file = os.path.join(recap_dir, "recap_batch_1.md")
        recap_content = """# 杀戮尖塔 2 对局复盘 - Batch 1

- **游戏版本**：v0.113.1
- **模型版本**：Test-Model

---

### 对局 1
- **职业**：Ironclad
- **种子**：`BOOTSTRAP_SEED_01`
- **进阶**：进阶 0
- **对局结果**：战败
- **止步层数**：第 1 幕 第 12 层
- **战败原因**：【Vantom】(-14血)
- **初始古董**：DARV
- **抓牌记录**：Bash, Strike, Defend, Bloodletting
- **道中大战损**：第 5 层【Louse Progenitor】(-8血)
- **AI 复盘结论**：战败
- **模型版本**：Test-Model
- **游戏版本**：v0.113.1
- **运行模式**：full_auto
- **游戏内模式**：standard

---
"""
        with open(recap_file, "w", encoding="utf-8") as fp:
            fp.write(recap_content)

        runs = parse_recap_markdown_runs(recap_file)
        self.assertGreaterEqual(len(runs), 1)
        self.assertEqual(runs[0]["character"], "Ironclad")
        self.assertEqual(runs[0]["seed"], "BOOTSTRAP_SEED_01")
        self.assertEqual(runs[0]["floor"], 12)

        # Snapshot real workspace param files before test to guarantee zero mutation
        prod_strategy_path = os.path.join(PROJECT_DIR, "strategy_params.json")
        prod_params_dir = os.path.join(PROJECT_DIR, "sts2_auto", "params")
        strategy_before = None
        if os.path.exists(prod_strategy_path):
            with open(prod_strategy_path, "rb") as fp:
                strategy_before = fp.read()
        params_before = {}
        if os.path.exists(prod_params_dir):
            for fn in os.listdir(prod_params_dir):
                fp = os.path.join(prod_params_dir, fn)
                if os.path.isfile(fp):
                    with open(fp, "rb") as f_in:
                        params_before[fn] = f_in.read()

        temp_params_dir = os.path.join(self.tmpdir.name, "params")
        os.makedirs(temp_params_dir, exist_ok=True)
        temp_strat_file = os.path.join(temp_params_dir, "strategy_params.json")
        temp_shared_file = os.path.join(temp_params_dir, "shared_knowledge.json")

        orig_strat_cache = adaptive._CACHED_PARAMS
        orig_char_cache = dict(adaptive._CACHED_CHAR_PARAMS)
        orig_shared_cache = adaptive._CACHED_SHARED

        try:
            with mock.patch.object(adaptive, "PARAMS_DIR", temp_params_dir), \
                 mock.patch.object(adaptive, "STRATEGY_PARAMS_PATH", temp_strat_file), \
                 mock.patch.object(adaptive, "SHARED_KNOWLEDGE_PATH", temp_shared_file):
                adaptive._CACHED_PARAMS = None
                adaptive._CACHED_CHAR_PARAMS.clear()
                adaptive._CACHED_SHARED = None

                params = bootstrap_from_existing_recaps(recap_dir=recap_dir)
                self.assertIsNotNone(params)
                self.assertIn("macro_params", params)
                self.assertGreaterEqual(params.get("total_runs_calibrated", 0), 1)
                self.assertIn("BOOTSTRAP_SEED_01", params.get("processed_run_seeds", []))
        finally:
            adaptive._CACHED_PARAMS = orig_strat_cache
            adaptive._CACHED_CHAR_PARAMS = orig_char_cache
            adaptive._CACHED_SHARED = orig_shared_cache

        # Assert zero production file mutation
        if strategy_before is not None:
            with open(prod_strategy_path, "rb") as fp:
                self.assertEqual(fp.read(), strategy_before, "Production strategy_params.json was mutated!")
        if params_before:
            for fn, content in params_before.items():
                fp = os.path.join(prod_params_dir, fn)
                with open(fp, "rb") as fp_in:
                    self.assertEqual(fp_in.read(), content, f"Production param file {fn} was mutated!")

    # -------------------------------------------------------------------------
    # 8. is_block_card fallback and summon detection
    # -------------------------------------------------------------------------
    def test_8_is_block_card_fallback_and_summon(self):
        """is_block_card correctly identifies cards without description and Necrobinder summon cards."""
        from sts2_auto.core.draft_engine import is_block_card

        # 1. Defend cards without description (fallback table)
        defend_ironclad = {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill"}
        self.assertTrue(is_block_card(defend_ironclad))

        # 2. Glacier without description (fallback table)
        glacier = {"id": "GLACIER", "name": "Glacier", "type": "Skill"}
        self.assertTrue(is_block_card(glacier))

        # 3. Necrobinder Bodyguard (summon provides block/Osty protection)
        bodyguard = {"id": "BODYGUARD", "name": "Bodyguard", "type": "Skill", "description": "Summon 5."}
        self.assertTrue(is_block_card(bodyguard))

        # 4. Standard attack card
        strike = {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "description": "Deal 6 damage."}
        self.assertFalse(is_block_card(strike))

        # 5. Standard defend with description
        defend_with_desc = {"id": "DEFEND", "name": "Defend", "type": "Skill", "description": "Gain 5 block."}
        self.assertTrue(is_block_card(defend_with_desc))

    # -------------------------------------------------------------------------
    # 9. semantic_sieve cache-hit isolation
    # -------------------------------------------------------------------------
    def test_9_semantic_sieve_cache_hit_isolation(self):
        """Mutating the result of a sieve_card_text call does not corrupt cached entries."""
        from sts2_auto.core.semantic_sieve import sieve_card_text

        card = {
            "id": "DARK_ORB_CARD",
            "name": "Dark Test",
            "type": "Skill",
            "description": "Deal 10 damage. Channel 1 Dark. Custom residual effect.",
        }

        # First call populates cache
        r1 = sieve_card_text(card)
        self.assertEqual(r1["atomic"]["damage"], 10)
        self.assertEqual(r1["atomic"]["channel"], ["dark"])
        self.assertIn("Custom residual effect", r1["residual_clauses"])

        # Mutate r1 in place
        r1["atomic"]["damage"] = 999
        r1["atomic"]["channel"].append("CORRUPTED")
        r1["residual_clauses"].append("POLLUTED")

        # Second call hits cache
        r2 = sieve_card_text(card)
        self.assertEqual(r2["atomic"]["damage"], 10)
        self.assertEqual(r2["atomic"]["channel"], ["dark"])
        self.assertNotIn("CORRUPTED", r2["atomic"]["channel"])
        self.assertNotIn("POLLUTED", r2["residual_clauses"])

    # -------------------------------------------------------------------------
    # 10. SessionCache initial sync_seed and dirty yield flush
    # -------------------------------------------------------------------------
    def test_10_session_cache_sync_seed_and_dirty_yield_flush(self):
        """SessionCache atomically flushes on first sync_seed and flushes dirty state on identical last_yield."""
        cache_path = os.path.join(self.tmpdir.name, "test_sc_sync_and_dirty.json")
        sc = SessionCache(cache_path=cache_path)
        self.assertFalse(os.path.exists(cache_path))

        # 1. Empty cache initial sync_seed must immediately write to disk
        sc.sync_seed("SEED_RECOVERY_999")
        self.assertTrue(os.path.exists(cache_path))
        sc_reloaded1 = SessionCache(cache_path=cache_path)
        self.assertEqual(sc_reloaded1.run_seed, "SEED_RECOVERY_999")

        # 2. Establish last_yield
        yield_envelope = {"status": "YIELD_FOR_AGENT", "action": "event_choice"}
        sc.set_last_yield(yield_envelope)
        self.assertEqual(sc.last_yield, yield_envelope)

        # 3. Stage run_state change with save=False, making cache dirty
        sc.save_run_state({"loss_recap_pending": True, "floor": 16, "act": 1}, save=False)
        self.assertTrue(sc._dirty)

        # 4. Calling set_last_yield with the SAME payload must trigger dirty flush
        sc.set_last_yield(yield_envelope)
        self.assertFalse(sc._dirty)

        # 5. Reload from disk in a fresh instance to guarantee persistence across processes
        sc_reloaded2 = SessionCache(cache_path=cache_path)
        persisted_state = sc_reloaded2.load_run_state()
        self.assertEqual(persisted_state.get("loss_recap_pending"), True)
        self.assertEqual(persisted_state.get("floor"), 16)
        self.assertEqual(persisted_state.get("act"), 1)
        self.assertEqual(sc_reloaded2.last_yield, yield_envelope)


if __name__ == "__main__":
    unittest.main()

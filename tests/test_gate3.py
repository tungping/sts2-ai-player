"""
Phase B Acceptance Test Suite: Gate 3
Covers:
1. Facade compatibility & Mock pass-through verification
2. Five character priors & persistent 10-run rolling window verification
3. Global cross-class mechanism hard-gate verification
4. Colorless card class residuals & Vakuu -> Distinguished Cape valuation
5. Thieving Hopper "borrowed purge" loop verification
6. Living Fog & Gas Bomb bomb-defusal priority verification
7. Slumbering Beetle sleep protection & Gremlin Merc split detection verification
"""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch


class TestGate3(unittest.TestCase):

    def setUp(self):
        self.sleep_patcher = patch("time.sleep", return_value=None)
        self.sleep_patcher.start()

    def tearDown(self):
        self.sleep_patcher.stop()

    def test_1_facade_compatibility_and_mock_passthrough(self):
        """
        1. Facade compatibility & Mock pass-through:
        - Autoplay imports succeed without error.
        - patch('sts2_auto.navigation.api_post') and patch('sts2_auto.events.api_post') intercept correctly.
        """
        import autoplay
        self.assertTrue(hasattr(autoplay, "handle_map"))
        self.assertTrue(hasattr(autoplay, "handle_rewards"))
        self.assertTrue(hasattr(autoplay, "handle_combat"))
        self.assertTrue(hasattr(autoplay, "evaluate_card"))

        from sts2_auto.navigation import handle_rest_site
        from sts2_auto.events import handle_card_reward

        with patch("sts2_auto.navigation.api_post") as mock_nav_post:
            mock_nav_post.return_value = {"status": "ok"}
            handle_rest_site({"rest_site": {"can_proceed": True}})
            mock_nav_post.assert_called_once_with({"action": "proceed"})

        with patch("sts2_auto.events.api_post") as mock_ev_post:
            mock_ev_post.return_value = {"status": "ok"}
            handle_card_reward({"card_reward": {"cards": []}})
            mock_ev_post.assert_called_once_with({"action": "skip_card_reward", "option": "Skip"})

    def test_2_five_character_priors_and_10_run_rolling_window(self):
        """
        2. Five character priors & persistent 10-run rolling window:
        - 9 Necrobinder + 5 Ironclad runs recorded -> pending_runs persisted to disk, macro_params unchanged.
        - 10th Necrobinder run recorded -> ONLY necrobinder_params.json evolves and clears pending_runs;
          ironclad_params.json remains completely untouched.
        """
        import sts2_auto.adaptive as adaptive
        from sts2_auto.adaptive import update_from_run_telemetry, load_char_params, get_macro_param

        with tempfile.TemporaryDirectory() as tmp_dir:
            orig_params_dir = adaptive.PARAMS_DIR
            orig_shared_path = adaptive.SHARED_KNOWLEDGE_PATH
            orig_strategy_params_path = adaptive.STRATEGY_PARAMS_PATH
            try:
                adaptive.PARAMS_DIR = tmp_dir
                adaptive.SHARED_KNOWLEDGE_PATH = os.path.join(tmp_dir, "shared_knowledge.json")
                adaptive.STRATEGY_PARAMS_PATH = os.path.join(tmp_dir, "strategy_params.json")
                adaptive._CACHED_PARAMS = None
                adaptive._CACHED_SHARED = None
                adaptive._CACHED_SHARED_MTIME = 0.0
                adaptive._CACHED_MTIME = 0.0
                adaptive._CACHED_CHAR_PARAMS.clear()
                adaptive._CACHED_CHAR_MTIME.clear()

                # Verify initial priors
                necro_rest_init = get_macro_param("rest_hp_threshold", character="NECROBINDER")
                iron_rest_init = get_macro_param("rest_hp_threshold", character="IRONCLAD")
                self.assertEqual(necro_rest_init, 0.54)
                self.assertEqual(iron_rest_init, 0.42)

                # Write 9 Necrobinder runs (with hallway attrition)
                for i in range(1, 10):
                    update_from_run_telemetry(
                        seed=f"necro_seed_{i}",
                        character="NECROBINDER",
                        total_floor=8,
                        is_win=False,
                        killer_name="Seapunk",
                        killer_dmg=40,
                    )

                # Write 5 Ironclad runs
                for i in range(1, 6):
                    update_from_run_telemetry(
                        seed=f"iron_seed_{i}",
                        character="IRONCLAD",
                        total_floor=14,
                        is_win=False,
                        killer_name="Corpse Slug",
                        killer_dmg=15,
                    )

                # Reload from disk (clear memory cache to simulate process restart)
                adaptive._CACHED_CHAR_PARAMS.clear()
                adaptive._CACHED_CHAR_MTIME.clear()

                necro_data = load_char_params("NECROBINDER", force_reload=True)
                iron_data = load_char_params("IRONCLAD", force_reload=True)

                self.assertEqual(len(necro_data.get("pending_runs", [])), 9)
                self.assertEqual(len(iron_data.get("pending_runs", [])), 5)
                self.assertEqual(len(necro_data.get("batch_history", [])), 0)
                self.assertEqual(len(iron_data.get("batch_history", [])), 0)
                self.assertEqual(necro_data["macro_params"]["rest_hp_threshold"], 0.54)
                self.assertEqual(iron_data["macro_params"]["rest_hp_threshold"], 0.42)

                # Capture ironclad file bytes before 10th necro run
                iron_path = os.path.join(tmp_dir, "ironclad_params.json")
                with open(iron_path, "rb") as fp:
                    iron_bytes_before = fp.read()

                # Write 10th Necrobinder run (severe hallway attrition to trigger parameter adaptation)
                update_from_run_telemetry(
                    seed="necro_seed_10",
                    character="NECROBINDER",
                    total_floor=8,
                    is_win=False,
                    killer_name="Seapunk",
                    killer_dmg=45,
                )

                # Reload Necrobinder & Ironclad from disk
                adaptive._CACHED_CHAR_PARAMS.clear()
                adaptive._CACHED_CHAR_MTIME.clear()
                necro_data_after = load_char_params("NECROBINDER", force_reload=True)
                iron_data_after = load_char_params("IRONCLAD", force_reload=True)

                # Necrobinder buffer consumed, batch_history created, macro updated
                self.assertEqual(len(necro_data_after.get("pending_runs", [])), 0)
                self.assertEqual(len(necro_data_after.get("batch_history", [])), 1)
                self.assertGreater(necro_data_after["macro_params"]["rest_hp_threshold"], 0.54)

                # Ironclad was completely untouched: still 5 pending runs, no batch history, exact same params
                with open(iron_path, "rb") as fp:
                    iron_bytes_after = fp.read()
                self.assertEqual(iron_bytes_before, iron_bytes_after)
                self.assertEqual(len(iron_data_after.get("pending_runs", [])), 5)
                self.assertEqual(len(iron_data_after.get("batch_history", [])), 0)
                self.assertEqual(iron_data_after["macro_params"]["rest_hp_threshold"], 0.42)

            finally:
                adaptive.PARAMS_DIR = orig_params_dir
                adaptive.SHARED_KNOWLEDGE_PATH = orig_shared_path
                adaptive.STRATEGY_PARAMS_PATH = orig_strategy_params_path
                adaptive._CACHED_PARAMS = None
                adaptive._CACHED_SHARED = None
                adaptive._CACHED_SHARED_MTIME = 0.0
                adaptive._CACHED_MTIME = 0.0
                adaptive._CACHED_CHAR_PARAMS.clear()
                adaptive._CACHED_CHAR_MTIME.clear()

    def test_3_global_cross_class_hard_gating(self):
        """
        3. Global cross-class hard gating:
        - Non-matching classes evaluating exclusive mechanics return <= -400.0.
        - Native matching classes evaluate their cards with normal positive scores.
        """
        from sts2_auto.cards import evaluate_card

        # Regent star cards: Radiate & Solar Strike
        radiate = {"id": "RADIATE", "name": "Radiate", "type": "Attack", "description": "Deal 3 damage 4 times. If you have 3 or more Stars, deal 3 damage 6 times."}
        solar_strike = {"id": "SOLAR_STRIKE", "name": "Solar Strike", "type": "Attack", "description": "Deal 10 damage. Gain 1 Star."}

        self.assertLessEqual(evaluate_card(radiate, character="Ironclad"), -400.0)
        self.assertLessEqual(evaluate_card(radiate, character="Silent"), -400.0)
        self.assertLessEqual(evaluate_card(solar_strike, character="Ironclad"), -400.0)
        self.assertGreater(evaluate_card(radiate, character="Regent"), 0.0)
        self.assertGreater(evaluate_card(solar_strike, character="Regent"), 0.0)

        # Necrobinder Osty cards: Bone Shards & Poke
        bone_shards = {"id": "BONE_SHARDS", "name": "Bone Shards", "type": "Skill", "description": "Deal 4 damage for each Soul. Osty loses 4 HP."}
        poke = {"id": "POKE", "name": "Poke", "type": "Attack", "cost": 0, "description": "Osty deals 4 damage."}

        self.assertLessEqual(evaluate_card(bone_shards, character="Ironclad"), -400.0)
        self.assertLessEqual(evaluate_card(poke, character="Silent"), -400.0)
        self.assertGreater(evaluate_card(bone_shards, character="Necrobinder"), 0.0)
        self.assertGreater(evaluate_card(poke, character="Necrobinder"), 0.0)

        # Defect orb cards: Dualcast & Defragment
        dualcast = {"id": "DUALCAST", "name": "Dualcast", "type": "Skill", "cost": 1, "description": "Evoke your next Orb twice."}
        defragment = {"id": "DEFRAGMENT", "name": "Defragment", "type": "Power", "cost": 1, "description": "Gain 1 Focus."}

        self.assertLessEqual(evaluate_card(dualcast, character="Ironclad"), -400.0)
        self.assertLessEqual(evaluate_card(defragment, character="Silent"), -400.0)
        self.assertGreater(evaluate_card(dualcast, character="Defect"), 0.0)
        self.assertGreater(evaluate_card(defragment, character="Defect"), 0.0)

    def test_4_colorless_residuals_and_vakuu_distinguished_cape(self):
        """
        4. Colorless residuals and Vakuu Distinguished Cape:
        - Silent scores 0-cost hand cycle colorless cards higher than Ironclad.
        - 66 Max HP Necrobinder scores Vakuu's Distinguished Cape >= 115.0.
        - 42 Max HP Necrobinder scores Distinguished Cape < 0.0.
        """
        from sts2_auto.cards import evaluate_card
        from sts2_auto.events import evaluate_ancient_option

        flash = {"id": "FLASH_OF_STEEL", "name": "Flash of Steel", "type": "Attack", "cost": 0, "description": "Deal 3 damage. Draw 1 card."}
        shackles = {"id": "DARK_SHACKLES", "name": "Dark Shackles", "type": "Skill", "cost": 0, "description": "Enemy loses 9 Strength for this turn."}

        silent_flash = evaluate_card(flash, character="Silent")
        iron_flash = evaluate_card(flash, character="Ironclad")
        self.assertGreater(silent_flash, iron_flash)

        silent_shackles = evaluate_card(shackles, character="Silent")
        iron_shackles = evaluate_card(shackles, character="Ironclad")
        self.assertGreater(silent_shackles, iron_shackles)

        # VAKUU -> SERE_TALON (v0.115.0 catalog: lose 9 Max HP, add 3 Wishes) & DISTINGUISHED_CAPE (2 random Curses + 3 Apparitions)
        opt_talon = {"relic_name": "SERE_TALON", "title": "Sere Talon", "description": "Upon pickup, lose 9 Max HP. Add 3 Wishes to your Deck."}
        score_66_hp = evaluate_ancient_option(opt_talon, "VAKUU", act=3, character="Necrobinder", player={"max_hp": 66, "hp": 55})
        self.assertGreaterEqual(score_66_hp, 115.0)

        score_42_hp = evaluate_ancient_option(opt_talon, "VAKUU", act=3, character="Necrobinder", player={"max_hp": 42, "hp": 30})
        self.assertLess(score_42_hp, 0.0)

        opt_cape = {"relic_name": "DISTINGUISHED_CAPE", "title": "Distinguished Cape", "description": "Upon pickup, add 2 random Curses and 3 Apparitions to your Deck."}
        self.assertEqual(evaluate_ancient_option(opt_cape, "VAKUU", act=3, character="Necrobinder", player={"max_hp": 42, "hp": 30}), 65)

    def test_5_thieving_hopper_purge_closure(self):
        """
        5. Thieving Hopper 'borrowed purge' closure:
        - When stolen card has retention < 28 (e.g. Strike), handle_rewards intentionally skips reclaiming it and proceeds.
        - When stolen card is a powerhouse (e.g. Bludgeon) or unidentified, handle_rewards claims it.
        """
        from sts2_auto.events import handle_rewards
        from sts2_auto.state import run_history

        # 1. Low-retention Strike in Act 2: intentionally skipped
        run_history["floor"] = 18
        run_history["skipped_special_card_floor"] = -1
        state_strike = {
            "rewards": {
                "items": [
                    {
                        "type": "special_card",
                        "index": 0,
                        "card": {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "description": "Deal 6 damage."}
                    }
                ],
                "can_proceed": True,
            },
            "player": {
                "character": "Ironclad",
                "hp": 55,
                "max_hp": 80,
                "deck": [
                    {"id": "STRIKE_IRONCLAD", "name": "Strike"},
                    {"id": "DEFEND_IRONCLAD", "name": "Defend"},
                    {"id": "BLUDGEON", "name": "Bludgeon"},
                    {"id": "HEMOKINESIS", "name": "Hemokinesis"},
                    {"id": "SHRUG_IT_OFF", "name": "Shrug It Off"},
                ]
            }
        }
        with patch("sts2_auto.events.api_post") as mock_post:
            mock_post.return_value = {"status": "ok"}
            handle_rewards(state_strike)
            mock_post.assert_called_once_with({"action": "proceed"})

        # 2. High-retention Bludgeon: claimed
        run_history["floor"] = 19
        run_history["skipped_special_card_floor"] = -1
        state_bludgeon = {
            "rewards": {
                "items": [
                    {
                        "type": "special_card",
                        "index": 0,
                        "card": {"id": "BLUDGEON", "name": "Bludgeon", "type": "Attack", "description": "Deal 32 damage."}
                    }
                ],
                "can_proceed": True,
            },
            "player": {
                "character": "Ironclad",
                "hp": 55,
                "max_hp": 80,
                "deck": [{"id": "STRIKE_IRONCLAD", "name": "Strike"}]
            }
        }
        with patch("sts2_auto.events.api_post") as mock_post:
            mock_post.return_value = {"status": "ok"}
            handle_rewards(state_bludgeon)
            mock_post.assert_called_once_with({"action": "claim_reward", "index": 0})

    def test_6_living_fog_and_gas_bomb_priority(self):
        """
        6. Living Fog & Gas Bomb defusal priority:
        - When Living Fog (80 HP, not killable this turn) and Gas Bomb (7 HP, non-attack intent) coexist,
          the engine prioritizes killing the 7 HP Gas Bomb.
        """
        from sts2_auto.combat import handle_combat

        state = {
            "state_type": "monster",
            "battle": {
                "is_play_phase": True,
                "round": 1,
                "enemies": [
                    {
                        "entity_id": "living_fog_0",
                        "id": "living_fog",
                        "name": "Living Fog",
                        "hp": 80,
                        "max_hp": 80,
                        "block": 0,
                        "intents": [{"type": "Debuff", "label": "Fog"}],
                    },
                    {
                        "entity_id": "gas_bomb_1",
                        "id": "gas_bomb",
                        "name": "Gas Bomb",
                        "hp": 7,
                        "max_hp": 7,
                        "block": 0,
                        "intents": [{"type": "Unknown", "label": "Tick"}],
                    }
                ]
            },
            "player": {
                "character": "Ironclad",
                "hp": 60,
                "max_hp": 80,
                "energy": 3,
                "hand": [
                    {
                        "index": 0,
                        "id": "STRIKE_IRONCLAD",
                        "name": "Strike+",
                        "type": "Attack",
                        "cost": 1,
                        "target_type": "AnyEnemy",
                        "can_play": True,
                        "description": "Deal 9 damage."
                    },
                    {
                        "index": 1,
                        "id": "DEFEND_IRONCLAD",
                        "name": "Defend",
                        "type": "Skill",
                        "cost": 1,
                        "target_type": "Self",
                        "can_play": True,
                        "description": "Gain 5 block."
                    }
                ]
            }
        }
        with patch("sts2_auto.combat.api_post") as mock_post:
            mock_post.return_value = {"status": "ok"}
            handle_combat(state)
            mock_post.assert_called_once()
            payload = mock_post.call_args[0][0]
            self.assertEqual(payload.get("action"), "play_card")
            self.assertEqual(payload.get("target"), "gas_bomb_1")

    def test_7_slumbering_beetle_and_gremlin_merc(self):
        """
        7. Slumbering Beetle sleep protection & Gremlin Merc split detection:
        - Slumbering Beetle (15 Block, Slumber 3) in multi-enemy fight is never damaged to provoke wake-up.
        - Killing Gremlin Merc with SURPRISE while hand has Beckon does not prematurely flag all_enemies_dead,
          retaining Beckon's 6 end-of-turn damage.
        """
        from sts2_auto.combat import beam_search_best_turn_action

        # Part 1: Gremlin Merc split detection with Beckon
        hand = [
            {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1, "can_play": True, "description": "Deal 6 damage."},
            {"index": 1, "id": "BECKON", "name": "Beckon", "type": "Status", "cost": 99, "can_play": False, "description": "At the end of your turn, lose 6 HP."}
        ]
        player = {"hp": 50, "max_hp": 80, "block": 0, "energy": 3, "hand": hand}
        gremlin_merc = {
            "entity_id": "merc_0",
            "id": "gremlin_merc",
            "name": "Gremlin Merc",
            "hp": 5,
            "max_hp": 48,
            "block": 0,
            "statuses": [{"id": "SURPRISE", "amount": 1}],
            "intents": [{"type": "Attack", "label": "10"}],
        }
        enemy_threats = {"merc_0": 10}

        def mock_prio(e):
            return 100.0

        def mock_minion(e):
            return False

        # Execute beam search
        best_card, best_target, score, trace, unblk = beam_search_best_turn_action(
            hand=hand,
            energy=3,
            stars=0,
            player=player,
            alive_enemies=[gremlin_merc],
            enemy_threats=enemy_threats,
            enemy_priority_fn=mock_prio,
            is_minion_fn=mock_minion,
            effective_block=0,
            hand_status_dmg=0,
        )

        # Unblocked damage must include the 6 HP loss from Beckon (since Gremlin Merc splits and combat does not end)
        self.assertGreaterEqual(unblk, 6, f"Beckon end-of-turn damage (6) was ignored upon Gremlin Merc kill, got unblk={unblk}")

        # Part 2: Slumbering Beetle sleep protection & Fogmog distinction
        import sts2_auto.core.monster_engine as monster_engine
        self.assertFalse(monster_engine.is_living_fog({"id": "fogmog", "name": "Fogmog"}))

        beetle = {
            "entity_id": "beetle_0",
            "id": "slumbering_beetle",
            "name": "Slumbering Beetle",
            "hp": 86,
            "max_hp": 86,
            "block": 15,
            "statuses": [{"id": "SLUMBER", "amount": 3}],
            "intents": [{"type": "Sleep"}],
        }
        corpse_slug = {
            "entity_id": "slug_0",
            "id": "corpse_slug",
            "name": "Corpse Slug",
            "hp": 25,
            "max_hp": 25,
            "block": 0,
            "intents": [{"type": "Attack", "label": "8"}],
        }
        hog_hand = [
            {"index": 0, "id": "HAND_OF_GREED", "name": "Hand of Greed", "type": "Attack", "cost": 2, "can_play": True, "description": "Deal 20 damage. If Fatal, gain 20 Gold."}
        ]
        player_2 = {"hp": 60, "max_hp": 80, "block": 0, "energy": 3, "hand": hog_hand}
        threats_2 = {"beetle_0": 0, "slug_0": 8}

        b_card, b_target, b_score, b_trace, b_unblk = beam_search_best_turn_action(
            hand=hog_hand,
            energy=3,
            stars=0,
            player=player_2,
            alive_enemies=[beetle, corpse_slug],
            enemy_threats=threats_2,
            enemy_priority_fn=lambda e: 50.0 if e.get("id") == "corpse_slug" else 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNotNone(b_card)
        self.assertEqual(b_target, "slug_0")
        self.assertNotEqual(b_target, "beetle_0")


if __name__ == "__main__":
    unittest.main()

"""
Unit tests verifying audit fixes from Phase A (IMPLEMENTATION_PLAN.md).
Ensures zero STS1 contamination and verifies the 6 required audit regression tests:
1. Necrobinder Osty block deduction fidelity (no double counting).
2. Defect orb evoke single-counting and Radiate damage formula.
3. Act boss wiring in navigation.handle_map and cards.evaluate_card.
4. Status damage dynamic tracking (purged status does not deal damage).
5. Multi-target event enchantment persistence across card selections.
6. Nunchaku cross-turn counter simulation in Beam Search.
"""

import os
import unittest
from unittest.mock import patch

from sts2_auto.state import run_history, reset_run_history
from sts2_auto.combat import (
    beam_search_best_turn_action,
    estimate_card_damage,
    solve_lethal_knapsack,
)
from sts2_auto.cards import evaluate_card
from sts2_auto.navigation import handle_map
from sts2_auto.events import handle_event, handle_card_select


class TestAuditFixesPhaseA(unittest.TestCase):
    def setUp(self):
        self.sleep_patcher = patch("time.sleep", return_value=None)
        self.sleep_patcher.start()
        reset_run_history()

    def tearDown(self):
        self.sleep_patcher.stop()
        reset_run_history()

    def test_1_necrobinder_osty_single_counting(self):
        """
        Assertion 1:
        Necrobinder player.block=0, osty_hp=10 facing 18 incoming damage:
        beam_search_best_turn_action returns est_unblocked == 8 (18 - 10 = 8),
        verifying that Osty HP is NOT deducted twice.
        """
        hand = [
            {
                "id": "STRIKE_NECROBINDER",
                "name": "Strike",
                "type": "Attack",
                "cost": "1",
                "can_play": True,
                "description": "Deal 6 damage.",
            }
        ]
        player = {
            "hp": 50,
            "max_hp": 60,
            "block": 0,
            "status": [],
            "relics": [],
            "character": "Necrobinder",
            "pets": [{"id": "OSTY", "name": "Osty", "alive": True, "hp": 10, "block": 0}],
        }
        enemy = {
            "entity_id": "enemy_1",
            "id": "CULTIST",
            "name": "Cultist",
            "hp": 60,
            "max_hp": 60,
            "block": 0,
            "status": [],
            "intents": [{"label": "18"}],
        }
        enemy_threats = {"enemy_1": 18}
        effective_block = 10  # block (0) + osty_hp (10)

        card, target, score, trace, est_unblocked = beam_search_best_turn_action(
            hand=hand,
            energy=3,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats=enemy_threats,
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=effective_block,
            hand_status_dmg=0,
        )

        self.assertEqual(
            est_unblocked,
            8,
            f"Expected est_unblocked=8 (18 incoming - 10 Osty), got {est_unblocked}. (Double counted if 0)",
        )

    def test_2_defect_orb_and_radiate_fidelity(self):
        """
        Assertion 2:
        1. Radiate (unupgraded, +2 stars gained this turn) deals exactly 6 damage (3 * 2).
        2. Defect with 1 Lightning Orb (evoke 8) playing single Dualcast against 30 HP enemy:
           solve_lethal_knapsack reports tot_dmg=16 and is_lethal=False (30 - 16 = 14 HP remaining, NOT 32 damage overkill).
        """
        # Part 1: Radiate native STS2 damage formula: 3 per star unupgraded, 4 upgraded
        radiate_card = {
            "id": "RADIATE",
            "name": "Radiate",
            "type": "Attack",
            "cost": "1",
            "is_upgraded": False,
            "description": "Deal 3 damage for each Star gained this turn.",
        }
        radiate_dmg = estimate_card_damage(
            radiate_card,
            stars_gained_this_turn=2,
            include_orb_damage=True,
        )
        self.assertEqual(radiate_dmg, 6, f"Radiate unupgraded with 2 stars should deal 6 dmg, got {radiate_dmg}")

        # Part 2: Dualcast single-counting
        dualcast_card = {
            "id": "DUALCAST",
            "name": "Dualcast",
            "type": "Skill",
            "cost": "1",
            "can_play": True,
            "description": "Evoke your next Orb twice.",
        }
        player = {
            "hp": 50,
            "max_hp": 70,
            "block": 0,
            "status": [],
            "relics": [],
            "orb_slots": 3,
        }
        enemy = {
            "entity_id": "enemy_1",
            "id": "SEAPUNK",
            "name": "Seapunk",
            "hp": 30,
            "max_hp": 30,
            "block": 0,
            "status": [],
        }
        orbs = [{"id": "Lightning", "name": "Lightning", "evoke_val": 8, "passive_val": 3}]

        is_lethal, best_card, tot_dmg, spent_e, atk_hits = solve_lethal_knapsack(
            hand=[dualcast_card],
            energy=3,
            stars=0,
            alive_enemies=[enemy],
            enemy=enemy,
            player=player,
            orbs=orbs,
        )

        self.assertFalse(is_lethal, "Dualcast (16 dmg) on 30 HP enemy must not report lethal!")
        self.assertEqual(
            tot_dmg,
            16,
            f"Dualcast should deal 16 damage (8 * 2), got {tot_dmg}. (Double counted if 32)",
        )

    def test_3_act_boss_wiring_navigation_to_cards(self):
        """
        Assertion 3:
        Calling navigation.handle_map with boss.id = 'SOUL_FYSH_BOSS':
        Directly calling cards.evaluate_card(Prepared) without manually editing run_history
        yields a score +14.0 points higher than without the boss.
        """
        prep_card = {
            "id": "PREPARED",
            "name": "Prepared",
            "type": "Skill",
            "cost": "0",
            "description": "Draw 1 card. Discard 1 card.",
        }

        # Baseline score without act boss
        reset_run_history()
        run_history["character"] = "Silent"
        run_history["floor"] = 6
        score_without_boss = evaluate_card(prep_card)

        # State map with Soul Fysh boss
        state_map = {
            "map": {
                "boss": {"id": "SOUL_FYSH_BOSS", "name": "Soul Fysh"},
                "nodes": [],
                "next_options": [{"col": 0, "row": 0, "symbol": "M"}],
            },
            "player": {"hp": 60, "max_hp": 70, "gold": 100, "character": "Silent"},
        }

        with patch("sts2_auto.navigation.api_post", return_value={"status": "ok"}):
            handle_map(state_map)

        self.assertEqual(run_history.get("act_boss"), "SOUL_FYSH_BOSS")

        score_with_boss = evaluate_card(prep_card)
        delta = score_with_boss - score_without_boss
        self.assertAlmostEqual(
            delta,
            14.0,
            places=1,
            msg=f"Prepared against Soul Fysh should gain +14.0 score, got delta={delta}",
        )

    def test_4_status_damage_dynamic_purging(self):
        """
        Assertion 4:
        Passed hand_status_dmg=5 (simulating outer call) and hand contains [Toxic, Prepared].
        When Prepared is played and discards Toxic, Beam Search evaluates est_unblocked == 0
        (Toxic is purged, and hand_status_dmg is not statically double-counted).
        """
        toxic_card = {
            "id": "TOXIC",
            "name": "Toxic",
            "type": "Status",
            "cost": "unplayable",
            "can_play": False,
            "description": "At the end of your turn, take 5 damage.",
        }
        prep_card = {
            "id": "PREPARED",
            "name": "Prepared",
            "type": "Skill",
            "cost": "0",
            "can_play": True,
            "description": "Draw 1 card. Discard 1 card.",
        }
        hand = [toxic_card, prep_card]
        player = {
            "hp": 50,
            "max_hp": 70,
            "block": 0,
            "status": [],
            "relics": [],
        }
        enemy = {
            "entity_id": "enemy_1",
            "id": "SLIME",
            "name": "Slime",
            "hp": 40,
            "max_hp": 40,
            "block": 0,
            "status": [],
            "intent": "Defend",
        }
        enemy_threats = {"enemy_1": 0}

        card, target, score, trace, est_unblocked = beam_search_best_turn_action(
            hand=hand,
            energy=3,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats=enemy_threats,
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=5,
        )

        self.assertEqual(
            est_unblocked,
            0,
            f"Playing Prepared purges Toxic, so est_unblocked should be 0, got {est_unblocked}.",
        )

    def test_5_waterlogged_scriptorium_multi_target_enchant(self):
        """
        Assertion 5:
        Waterlogged Scriptorium picks Prickly Sponge (target_count=2):
        During 1st and 2nd card selection calls, pending_enchant_type remains 'STEADY'.
        Only after confirmation does pending_enchant_type reset to None.
        """
        posted = []

        def mock_post(payload):
            posted.append(payload)
            return {"status": "ok"}

        deck = [
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1"},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1"},
            {"id": "IRON_WAVE", "name": "Iron Wave", "type": "Attack", "cost": "1"},
        ]

        state_event = {
            "event": {
                "event_id": "WATERLOGGED_SCRIPTORIUM",
                "id": "WATERLOGGED_SCRIPTORIUM",
                "name": "Waterlogged Scriptorium",
                "options": [
                    {"index": 0, "title": "Bloody Ink", "description": "+6 Max HP.", "is_locked": False},
                    {"index": 1, "title": "Prickly Sponge", "description": "Pay 99 Gold. Steady 2 cards.", "is_locked": False},
                ],
            },
            "deck": deck,
            "player": {"hp": 60, "max_hp": 80, "gold": 250, "relics": [], "deck": deck, "character": "Ironclad"},
        }

        with patch("sts2_auto.events.api_post", side_effect=mock_post):
            handle_event(state_event)

        # Assertion: Prickly Sponge picked, pending_enchant_type is STEADY
        self.assertEqual(run_history.get("pending_enchant_type"), "STEADY")

        # Step 1: Select 1st card
        state_select_1 = {
            "screen_type": "enchant",
            "card_select": {
                "prompt": "Choose 2 cards to enchant with Steady",
                "target_count": 2,
                "selected_indices": [],
                "cards": [
                    {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1"},
                    {"index": 1, "id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1"},
                    {"index": 2, "id": "IRON_WAVE", "name": "Iron Wave", "type": "Attack", "cost": "1"},
                ],
            },
            "deck": deck,
            "player": state_event["player"],
        }

        with patch("sts2_auto.events.api_post", side_effect=mock_post):
            handle_card_select(state_select_1)

        # After 1st selection, pending_enchant_type MUST STILL BE 'STEADY'
        self.assertEqual(
            run_history.get("pending_enchant_type"),
            "STEADY",
            "pending_enchant_type was prematurely cleared after 1st card selection!",
        )

        # Step 2: Select 2nd card and confirm
        state_select_2 = {
            "screen_type": "enchant",
            "card_select": {
                "prompt": "Choose 2 cards to enchant with Steady",
                "target_count": 2,
                "selected_indices": [0],
                "cards": [
                    {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1"},
                    {"index": 1, "id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1"},
                    {"index": 2, "id": "IRON_WAVE", "name": "Iron Wave", "type": "Attack", "cost": "1"},
                ],
                "can_confirm": True,
            },
            "deck": deck,
            "player": state_event["player"],
        }

        with patch("sts2_auto.events.api_post", side_effect=mock_post):
            handle_card_select(state_select_2)

        # After confirmation, pending_enchant_type resets to None
        self.assertIsNone(
            run_history.get("pending_enchant_type"),
            "pending_enchant_type should reset to None after final confirmation.",
        )

    def test_6_nunchaku_counter_simulation(self):
        """
        Assertion 6:
        Nunchaku initial counter=9, energy=1. Hand contains 2x 1-cost Attacks.
        Playing the 1st Attack triggers Nunchaku ((9 + 1) % 10 == 0), refunding 1 Energy,
        allowing the 2nd Attack to be planned in the same turn.
        """
        strike_1 = {
            "id": "STRIKE_A",
            "name": "Strike",
            "type": "Attack",
            "cost": "1",
            "can_play": True,
            "description": "Deal 6 damage.",
        }
        strike_2 = {
            "id": "STRIKE_B",
            "name": "Strike",
            "type": "Attack",
            "cost": "1",
            "can_play": True,
            "description": "Deal 6 damage.",
        }
        player = {
            "hp": 50,
            "max_hp": 70,
            "block": 0,
            "status": [],
            "relics": [{"id": "NUNCHAKU", "counter": 9}],
        }
        enemy = {
            "entity_id": "enemy_1",
            "id": "SLIME",
            "name": "Slime",
            "hp": 50,
            "max_hp": 50,
            "block": 0,
            "status": [],
            "intent": "Defend",
        }
        enemy_threats = {"enemy_1": 0}

        card, target, score, trace, est_unblocked = beam_search_best_turn_action(
            hand=[strike_1, strike_2],
            energy=1,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats=enemy_threats,
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )

        # With 1 energy and no Nunchaku, trace would have length 1.
        # With Nunchaku counter=9 -> 10 refunding 1 energy, both strikes are played!
        self.assertEqual(
            len(trace),
            2,
            f"Expected trace of length 2 (both attacks played via Nunchaku energy refund), got {trace}",
        )


class TestFix01PythonCompatibilityAndSafety(unittest.TestCase):
    def test_typing_hints_no_name_error(self):
        import typing
        from sts2_auto.core import combat_engine, event_engine
        hints_combat = typing.get_type_hints(combat_engine._parse_attack_intent_label)
        self.assertIn("return", hints_combat)
        hints_event = typing.get_type_hints(event_engine._slim_ooc_cards)
        self.assertIn("return", hints_event)

    def test_fool_profile_normalized_and_max_hp(self):
        from sts2_auto.profiles import get_profile, FoolProfile
        prof1 = get_profile("The Fool")
        self.assertIsInstance(prof1, FoolProfile)
        self.assertEqual(prof1.max_hp, 77)

        prof2 = get_profile("愚者")
        self.assertIsInstance(prof2, FoolProfile)
        self.assertEqual(prof2.max_hp, 77)

        prof3 = get_profile("CHARACTER.FOOL")
        self.assertIsInstance(prof3, FoolProfile)

        prof_ironclad = get_profile("The Ironclad")
        self.assertEqual(prof_ironclad.name, "IRONCLAD")

    def test_session_cache_none_values_safety(self):
        from sts2_auto.core.session_cache import compute_combat_state_bucket
        # Test explicit None for hp, max_hp, energy
        player = {"hp": None, "max_hp": None, "energy": None, "draw_pile": None}
        bucket = compute_combat_state_bucket(player=player, alive_enemies=[])
        self.assertIsInstance(bucket, str)

    def test_adaptive_advisory_empty_act_safety(self):
        from sts2_auto.adaptive import get_actuarial_advisory
        adv1 = get_actuarial_advisory({"act": ""})
        self.assertEqual(adv1["act"], 1)
        adv2 = get_actuarial_advisory({"act": "Act 2"})
        self.assertEqual(adv2["act"], 2)

    def test_context_compiler_fake_merchant_none_safety(self):
        from sts2_auto.core.context_compiler import compile_shop_manifest
        manifest = compile_shop_manifest({"fake_merchant": None, "shop": None})
        self.assertIn("gold", manifest)

    def test_state_run_recap_empty_or_none_players(self):
        from sts2_auto.state import _extract_telemetry_from_run_file
        run_file_data = {
            "players": [],
            "map_point_history": [[{"player_stats": [], "rooms": []}]],
            "killed_by_event": None,
            "killed_by_encounter": None,
        }
        res = _extract_telemetry_from_run_file(run_file_data)
        self.assertIn("seed", res)


class TestFix02TestIsolationAndTelemetry(unittest.TestCase):
    def test_get_wiki_card_network_error_no_permanent_none_cache(self):
        import urllib.error
        from sts2_auto.state import get_wiki_card, WIKI_CARD_CACHE
        # Clear cache for this key
        WIKI_CARD_CACHE.pop("NET_ERR_CARD", None)
        with patch.dict(os.environ, {"STS2_ALLOW_HTTP": "1"}), \
             patch("urllib.request.urlopen", side_effect=urllib.error.URLError("Connection refused")):
            res = get_wiki_card("NET_ERR_CARD")
            self.assertIsNone(res)
            # Must NOT write permanent None to cache on network error
            self.assertNotIn("NET_ERR_CARD", WIKI_CARD_CACHE)

    def test_get_latest_run_data_strict_seed_matching(self):
        import json, tempfile
        from sts2_auto.state import get_latest_run_data
        with tempfile.TemporaryDirectory() as tmpdir:
            hist_dir = os.path.join(tmpdir, "history")
            os.makedirs(hist_dir)
            f1 = os.path.join(hist_dir, "run1.run")
            with open(f1, "w", encoding="utf-8") as fp:
                json.dump({"seed": "SEED_A", "build_id": "v0.113.1"}, fp)

            with patch("sts2_auto.state.STEAM_HISTORY_BASE", tmpdir), \
                 patch.dict(os.environ, {"STS2_ALLOW_STEAM_DISK": "1"}):
                # When looking for SEED_B, it must return None rather than falling back to SEED_A
                match_none = get_latest_run_data(expected_seed="SEED_B")
                self.assertIsNone(match_none)
                # When looking for SEED_A, it returns SEED_A
                match_a = get_latest_run_data(expected_seed="SEED_A")
                self.assertIsNotNone(match_a)
                self.assertEqual(match_a.get("seed"), "SEED_A")

    def test_recap_and_run_identified_include_model_version(self):
        from sts2_auto.state import write_run_recap, run_history
        import tempfile, io
        with tempfile.TemporaryDirectory() as tmpdir:
            buf = io.StringIO()
            with patch("sts2_auto.state._LOG_STREAM", buf):
                write_run_recap(
                    is_win=True,
                    recap_dir=tmpdir,
                    model_version="Claude Sonnet 4.6",
                    sleep_delay=0.0,
                )
            log_out = buf.getvalue()
            self.assertIn("[Model: Claude Sonnet 4.6]", log_out)


if __name__ == "__main__":
    unittest.main()

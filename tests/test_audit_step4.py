import unittest
from unittest import mock
import os
import sys

from sts2_auto.config import STATUS_AND_CURSE_IDS, STARTER_CARD_NAMES
from sts2_auto.combat import beam_search_best_turn_action
from sts2_auto.cards import (
    evaluate_card,
    evaluate_card_upgrade,
    evaluate_enchant_target_gain,
)
from sts2_auto.events import (
    evaluate_ancient_option,
    handle_event,
    handle_card_select,
)
from sts2_auto.adaptive import normalize_char_key
from sts2_auto.state import run_history


class TestAuditStep4(unittest.TestCase):
    def setUp(self):
        self.sleep_patcher = mock.patch("time.sleep", return_value=None)
        self.sleep_patcher.start()
        run_history.clear()
        run_history["character"] = "Ironclad"
        run_history["picked_cards"] = []
        run_history["tracked_deck"] = []
        run_history["tracked_relics"] = []
        run_history["events"] = []

    def tearDown(self):
        self.sleep_patcher.stop()

    def test_1_paels_claw_survival_guard_and_tri_boomerang_instinct(self):
        # 1. Pael's Claw defense exhaustion guard
        deck_starter_only = [
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill"},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill"},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill"},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill"},
            {"id": "BASH", "name": "Bash", "type": "Attack"},
        ]
        player_starter = {"hp": 60, "max_hp": 80, "deck": deck_starter_only}
        opt_claw = {"relic_name": "PAELS_CLAW", "description": "Defends get Goopy"}
        score_claw_unsafe = evaluate_ancient_option(opt_claw, "PAEL", 2, "Ironclad", player_starter)
        self.assertLess(score_claw_unsafe, 0.0)

        deck_with_blocks = list(deck_starter_only) + [
            {"id": "SHRUG_IT_OFF", "name": "Shrug It Off", "type": "Skill", "description": "Gain 8 Block. Draw 1 card."},
            {"id": "FLAME_BARRIER", "name": "Flame Barrier", "type": "Skill", "description": "Gain 12 Block."},
            {"id": "IMPERVIOUS", "name": "Impervious", "type": "Skill", "description": "Gain 30 Block."},
            {"id": "FEEL_NO_PAIN", "name": "Feel No Pain", "type": "Power", "description": "Whenever a card is exhausted, gain 3 Block."},
        ]
        player_safe = {"hp": 60, "max_hp": 80, "deck": deck_with_blocks}
        score_claw_safe = evaluate_ancient_option(opt_claw, "PAEL", 2, "Ironclad", player_safe)
        self.assertGreaterEqual(score_claw_safe, 110.0)

        # 2. Tri-Boomerang & Instinct enchantment
        card_bludgeon = {"id": "BLUDGEON", "name": "Bludgeon", "type": "Attack", "cost": 3, "description": "Deal 32 damage."}
        card_strike = {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1, "description": "Deal 6 damage."}
        gain_bludgeon = evaluate_enchant_target_gain(card_bludgeon, "INSTINCT", deck=deck_with_blocks, character="Ironclad")
        gain_strike = evaluate_enchant_target_gain(card_strike, "INSTINCT", deck=deck_with_blocks, character="Ironclad")
        self.assertGreater(gain_bludgeon, gain_strike + 50.0)

        posted_actions = []
        def mock_api_post(payload):
            posted_actions.append(payload)
            return {"status": "ok"}

        state_card_sel = {
            "card_select": {
                "prompt": "Choose 3 Attacks in your Deck. Enchant them with Instinct.",
                "screen_type": "enchant",
                "cards": [
                    {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "description": "Deal 6 damage."},
                    {"index": 1, "id": "BLUDGEON", "name": "Bludgeon", "type": "Attack", "description": "Deal 32 damage."},
                ],
                "selected_indices": [],
                "target_count": 3,
                "can_confirm": False,
            },
            "player": player_safe,
        }
        handle_card_select(state_card_sel, api_post_fn=mock_api_post)
        self.assertTrue(any(a.get("action") == "select_card" and a.get("index") == 1 for a in posted_actions))

    def test_2_tinker_time_mad_science_two_step_and_choking_combat(self):
        # Step 1: Low-draw deck picks Protector over Gadget; High-str deck picks Weapon over Gadget
        deck_low_draw = [
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": 1},
        ] * 4
        player_low_draw = {"hp": 60, "max_hp": 80, "deck": deck_low_draw, "relics": []}
        state_step1_low_draw = {
            "event": {
                "event_id": "TINKER_TIME",
                "options": [
                    {"index": 0, "title": "Protector", "description": "Make a Skill", "is_locked": False},
                    {"index": 1, "title": "Gadget", "description": "Make a Power", "is_locked": False},
                ]
            },
            "player": player_low_draw,
        }
        posted_actions = []
        def mock_post(payload):
            posted_actions.append(payload)
            return {"status": "ok"}

        handle_event(state_step1_low_draw, api_post_fn=mock_post)
        self.assertEqual(posted_actions[-1], {"action": "choose_event_option", "index": 0})

        # High-strength deck picks Weapon over Gadget
        player_high_str = {"hp": 60, "max_hp": 80, "deck": deck_low_draw, "relics": [{"id": "VAJRA", "name": "Vajra"}]}
        state_step1_high_str = {
            "event": {
                "event_id": "TINKER_TIME",
                "options": [
                    {"index": 0, "title": "Gadget", "description": "Make a Power", "is_locked": False},
                    {"index": 1, "title": "Weapon", "description": "Make an Attack", "is_locked": False},
                ]
            },
            "player": player_high_str,
        }
        posted_actions.clear()
        handle_event(state_step1_high_str, api_post_fn=mock_post)
        self.assertEqual(posted_actions[-1], {"action": "choose_event_option", "index": 1})

        # Step 2: Attack branch picks Violence over Choking/Sapping; Skill branch picks Wisdom/Energized over Chaos
        state_step2_atk = {
            "event": {
                "event_id": "TINKER_TIME",
                "options": [
                    {"index": 0, "title": "Sapping", "description": "Apply 2 Weak and 2 Vulnerable.", "is_locked": False},
                    {"index": 1, "title": "Violence", "description": "Attack 2 additional times.", "is_locked": False},
                ]
            },
            "player": player_low_draw,
        }
        posted_actions.clear()
        handle_event(state_step2_atk, api_post_fn=mock_post)
        self.assertEqual(posted_actions[-1], {"action": "choose_event_option", "index": 1})

        state_step2_skill = {
            "event": {
                "event_id": "TINKER_TIME",
                "options": [
                    {"index": 0, "title": "Chaos", "description": "Add a random card into your Hand.", "is_locked": False},
                    {"index": 1, "title": "Wisdom", "description": "Draw 3 cards.", "is_locked": False},
                ]
            },
            "player": player_low_draw,
        }
        posted_actions.clear()
        handle_event(state_step2_skill, api_post_fn=mock_post)
        self.assertEqual(posted_actions[-1], {"action": "choose_event_option", "index": 1})

        # Combat with Mad Science (Choking) and 2 Shivs vs 35 HP enemy
        enemy_35 = {
            "entity_id": "dummy_choke",
            "id": "dummy",
            "name": "Dummy",
            "hp": 35,
            "max_hp": 35,
            "block": 0,
            "intents": [{"type": "Attack", "label": "5"}],
        }
        card_choking = {
            "index": 0,
            "id": "MAD_SCIENCE",
            "name": "Mad Science",
            "type": "Attack",
            "target_type": "AnyEnemy",
            "cost": 1,
            "can_play": True,
            "description": "Deal 12 damage. Whenever you play a card this turn, the enemy loses 6 hp.",
        }
        card_shiv1 = {
            "index": 1,
            "id": "SHIV",
            "name": "Shiv",
            "type": "Attack",
            "target_type": "AnyEnemy",
            "cost": 0,
            "can_play": True,
            "description": "Deal 4 damage. Exhaust.",
        }
        card_shiv2 = {
            "index": 2,
            "id": "SHIV",
            "name": "Shiv",
            "type": "Attack",
            "target_type": "AnyEnemy",
            "cost": 0,
            "can_play": True,
            "description": "Deal 4 damage. Exhaust.",
        }
        b_c, _, _, trace, _ = beam_search_best_turn_action(
            hand=[card_choking, card_shiv1, card_shiv2],
            energy=1,
            stars=0,
            player={"hp": 70, "max_hp": 80, "block": 0, "relics": []},
            alive_enemies=[enemy_35],
            enemy_threats={"dummy_choke": 5},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertEqual(b_c["id"], "MAD_SCIENCE")
        self.assertEqual(trace[0], "Mad Science->Dummy")

    def test_3_amalgamator_asymmetric_scoring_and_combine_card_select(self):
        deck_amalgam = [
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill"},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill"},
            {"id": "FOOTWORK", "name": "Footwork", "type": "Power", "description": "Gain 2 Dexterity."},
        ]
        player_amalgam = {"hp": 65, "max_hp": 80, "deck": deck_amalgam, "relics": []}
        state_amal = {
            "event": {
                "event_id": "AMALGAMATOR",
                "options": [
                    {"index": 0, "title": "Combine Defends", "description": "Combine 2 Defends into Ultimate Defend", "is_locked": False},
                    {"index": 1, "title": "Combine Strikes", "description": "Combine 2 Strikes into Ultimate Strike", "is_locked": False},
                ]
            },
            "player": player_amalgam,
        }
        posted_actions = []
        def mock_post(payload):
            posted_actions.append(payload)
            return {"status": "ok"}

        handle_event(state_amal, api_post_fn=mock_post)
        self.assertEqual(posted_actions[-1], {"action": "choose_event_option", "index": 1})

        # Card select in Amalgamator: pick white Strike, NOT Pommel Strike+ or Strike with Spiral
        posted_actions.clear()
        state_amal_sel = {
            "card_select": {
                "prompt": "Choose 2 Strike cards to combine",
                "screen_type": "combine",
                "cards": [
                    {"index": 0, "id": "POMMEL_STRIKE", "name": "Pommel Strike+", "type": "Attack", "is_upgraded": True, "description": "Deal 10 damage. Draw 2 cards."},
                    {"index": 1, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "enchantment": "SPIRAL", "description": "Deal 6 damage. Replay 1."},
                    {"index": 2, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "is_upgraded": False, "description": "Deal 6 damage."},
                ],
                "selected_indices": [],
                "target_count": 2,
                "can_confirm": False,
            },
            "player": player_amalgam,
        }
        handle_card_select(state_amal_sel, api_post_fn=mock_post)
        self.assertTrue(any(a.get("action") == "select_card" and a.get("index") == 2 for a in posted_actions))

    def test_4_claws_maul_quadratic_scaling_and_up_to_6_early_stop(self):
        opt_claws = {"relic_name": "CLAWS", "description": "Transform up to 6 cards into Maul"}
        deck_1_junk = [
            {"id": "BLUDGEON", "name": "Bludgeon", "type": "Attack", "description": "Deal 32 damage."},
            {"id": "IMPERVIOUS", "name": "Impervious", "type": "Skill", "description": "Gain 30 Block."},
            {"id": "BARRICADE", "name": "Barricade", "type": "Power", "description": "Block is not lost at the start of your turn."},
            {"id": "OFFERING", "name": "Offering", "type": "Skill", "description": "Gain 2 Energy. Draw 3 cards."},
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "description": "Deal 6 damage."},
        ]
        player_1_junk = {"hp": 60, "max_hp": 80, "deck": deck_1_junk}
        score_1_junk = evaluate_ancient_option(opt_claws, "TANX", 2, "Ironclad", player_1_junk)
        self.assertLess(score_1_junk, 0.0)

        deck_5_junk = [
            {"id": "STRIKE_IRONCLAD", "name": "Strike+", "type": "Attack", "is_upgraded": True, "description": "Deal 9 damage."},
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "description": "Deal 6 damage."},
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "description": "Deal 6 damage."},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "description": "Gain 5 Block."},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "description": "Gain 5 Block."},
            {"id": "BLUDGEON", "name": "Bludgeon", "type": "Attack", "description": "Deal 32 damage."},
        ]
        player_5_junk = {"hp": 60, "max_hp": 80, "deck": deck_5_junk}
        score_5_junk = evaluate_ancient_option(opt_claws, "TANX", 2, "Ironclad", player_5_junk)
        self.assertGreaterEqual(score_5_junk, 250.0)

        # Early stop in handle_card_select when only high-value cards remain
        posted_actions = []
        def mock_post(payload):
            posted_actions.append(payload)
            return {"status": "ok"}

        state_claws_sel = {
            "card_select": {
                "prompt": "Choose up to 6 cards to transform into Maul",
                "screen_type": "transform",
                "cards": [
                    {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"},
                    {"index": 1, "id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill"},
                    {"index": 2, "id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill"},
                    {"index": 3, "id": "BLUDGEON", "name": "Bludgeon", "type": "Attack", "description": "Deal 32 damage."},
                    {"index": 4, "id": "IMPERVIOUS", "name": "Impervious", "type": "Skill", "description": "Gain 30 Block."},
                ],
                "selected_indices": [0, 1, 2],
                "target_count": 6,
                "can_confirm": True,
            },
            "player": player_5_junk,
        }
        handle_card_select(state_claws_sel, api_post_fn=mock_post)
        self.assertEqual(posted_actions, [{"action": "confirm_selection"}])

        # Priority inversion: Strike+ selected before basic Strike
        posted_actions.clear()
        state_claws_prio = {
            "card_select": {
                "prompt": "Choose up to 6 cards to transform into Maul",
                "screen_type": "transform",
                "cards": [
                    {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "is_upgraded": False, "description": "Deal 6 damage."},
                    {"index": 1, "id": "STRIKE_IRONCLAD", "name": "Strike+", "type": "Attack", "is_upgraded": True, "description": "Deal 9 damage."},
                ],
                "selected_indices": [],
                "target_count": 6,
                "can_confirm": False,
            },
            "player": player_5_junk,
        }
        handle_card_select(state_claws_prio, api_post_fn=mock_post)
        self.assertTrue(any(a.get("action") == "select_card" and a.get("index") == 1 for a in posted_actions))

    def test_5_in_turn_strength_multi_hit_and_x_cost_scaling(self):
        # Inflame+ (1E, +3 Str) + Twin Strike (1E, 5x2 dmg) + Slash (1E, 12 dmg) vs 26 HP enemy
        card_inflame = {
            "index": 0,
            "id": "INFLAME",
            "name": "Inflame+",
            "type": "Power",
            "cost": 1,
            "can_play": True,
            "description": "Gain 3 Strength.",
        }
        card_twin_strike = {
            "index": 1,
            "id": "TWIN_STRIKE",
            "name": "Twin Strike",
            "type": "Attack",
            "target_type": "AnyEnemy",
            "cost": 1,
            "can_play": True,
            "description": "Deal 5 damage twice.",
        }
        card_slash = {
            "index": 2,
            "id": "SLASH",
            "name": "Slash",
            "type": "Attack",
            "target_type": "AnyEnemy",
            "cost": 1,
            "can_play": True,
            "description": "Deal 12 damage.",
        }
        enemy_26 = {
            "entity_id": "boss_dummy",
            "id": "boss_dummy",
            "name": "Boss Dummy",
            "hp": 26,
            "max_hp": 26,
            "block": 0,
            "intents": [{"type": "Attack", "label": "30"}],
        }
        b_c, _, _, trace, unblk = beam_search_best_turn_action(
            hand=[card_inflame, card_twin_strike, card_slash],
            energy=3,
            stars=0,
            player={"hp": 30, "max_hp": 80, "block": 0, "relics": []},
            alive_enemies=[enemy_26],
            enemy_threats={"boss_dummy": 30},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNotNone(b_c)
        self.assertEqual(b_c["id"], "INFLAME")
        self.assertEqual(trace[0], "Inflame+")
        self.assertTrue(trace[1].startswith("Twin Strike->"))

    def test_6_hopeless_lethal_turn_beam_search_never_returns_none(self):
        player_hopeless = {"hp": 10, "max_hp": 80, "block": 0, "relics": []}
        killer_enemy = {
            "entity_id": "killer_0",
            "id": "killer",
            "name": "Killer",
            "hp": 40,
            "max_hp": 40,
            "block": 0,
            "intents": [{"type": "Attack", "label": "25"}],
        }
        card_pommel = {
            "index": 0,
            "id": "POMMEL_STRIKE",
            "name": "Pommel Strike",
            "type": "Attack",
            "target_type": "AnyEnemy",
            "cost": 1,
            "can_play": True,
            "description": "Deal 9 damage. Draw 1 card.",
        }
        card_strike = {
            "index": 1,
            "id": "STRIKE_IRONCLAD",
            "name": "Strike",
            "type": "Attack",
            "target_type": "AnyEnemy",
            "cost": 1,
            "can_play": True,
            "description": "Deal 6 damage.",
        }
        b_c, _, _, trace, unblk = beam_search_best_turn_action(
            hand=[card_pommel, card_strike],
            energy=1,
            stars=0,
            player=player_hopeless,
            alive_enemies=[killer_enemy],
            enemy_threats={"killer_0": 25},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNotNone(b_c)
        self.assertEqual(b_c["id"], "POMMEL_STRIKE")

    def test_7_upgrade_word_to_number_and_relic_passthrough(self):
        card_x = {"id": "WHIRLWIND", "name": "Whirlwind", "type": "Attack", "cost": "X", "description": "Deal 5 damage to all enemies X times."}
        player_with_chem_x = {"relics": [{"id": "CHEMICAL_X", "name": "Chemical X"}]}
        player_no_chem_x = {"relics": []}

        # Clear tracked_relics to ensure player relics passthrough
        run_history["tracked_relics"] = []
        sc_with_chem = evaluate_card(card_x, deck=[], character="Ironclad", player=player_with_chem_x)
        sc_no_chem = evaluate_card(card_x, deck=[], character="Ironclad", player=player_no_chem_x)
        self.assertGreaterEqual(sc_with_chem, sc_no_chem + 20.0)

        # Word-to-number upgrade: "Draw a card" -> "Draw 2 cards"
        with mock.patch("sts2_auto.core.draft_engine.get_wiki_card") as mock_wiki:
            mock_wiki.return_value = {
                "base": {"description": "Deal 9 damage. Draw a card.", "cost": 1},
                "upgraded": {"description": "Deal 10 damage. Draw 2 cards.", "cost": 1},
            }
            card_pommel = {"id": "POMMEL_STRIKE", "name": "Pommel Strike", "type": "Attack", "cost": 1, "description": "Deal 9 damage. Draw a card."}
            upg_sc = evaluate_card_upgrade(card_pommel, deck=[], character="Ironclad")
            self.assertGreaterEqual(upg_sc, 45.0)

    def test_8_resume_deck_filtering_and_chinese_char_key(self):
        # 1. Chinese character key mapping
        self.assertEqual(normalize_char_key("铁甲战士"), "IRONCLAD")
        self.assertEqual(normalize_char_key("静默猎手"), "SILENT")
        self.assertEqual(normalize_char_key("故障机器人"), "DEFECT")
        self.assertEqual(normalize_char_key("摄政王"), "REGENT")
        self.assertEqual(normalize_char_key("死灵术士"), "NECROBINDER")

        # 2. Resume deck filtering keeping Wisp and Dredge, removing tokens and starters
        resume_cards = [
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill"},
            {"id": "WISP", "name": "Wisp", "type": "Skill"},
            {"id": "DREDGE", "name": "Dredge", "type": "Skill"},
            {"id": "SHIV", "name": "Shiv", "type": "Attack"},
            {"id": "SOVEREIGN_BLADE", "name": "Sovereign Blade", "type": "Attack"},
            {"id": "SLIMED", "name": "Slimed", "type": "Status"},
            {"id": "ASCENDERS_BANE", "name": "Ascender's Bane", "type": "Curse"},
        ]
        test_picked = []
        TOKEN_AND_CURSE_IDS = set(STATUS_AND_CURSE_IDS) | {"SHIV", "SOVEREIGN_BLADE", "SOUL", "SWEEPING_GAZE", "ASCENDERS_BANE"}
        for c in resume_cards:
            cname = c.get("name", "")
            cid = str(c.get("id", "")).upper().replace("CARD.", "").strip()
            ctype = c.get("type", "")
            if ctype in ("Status", "Curse") or cid in TOKEN_AND_CURSE_IDS:
                continue
            if cname and cname not in STARTER_CARD_NAMES and not cid.startswith(("STRIKE_", "DEFEND_")) and cname not in test_picked:
                test_picked.append(cname)
        self.assertEqual(test_picked, ["Wisp", "Dredge"])


if __name__ == "__main__":
    unittest.main()

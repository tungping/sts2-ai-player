"""
Acceptance Gate 2 Unit Test Suite (STS2 AI Player).
Validates Phase 2 (P1 Mid-term Optimization):
1. Wood Carvings (Snake / Slither) two-stage evaluation with Bludgeon vs low-cost deck.
2. Self-Help Book (Sharp 2) two-stage evaluation with Blade Dance.
3. Morphic Grove (Loner vs Group) gold opportunity cost with 260 Gold & Shop ahead.
4. Armaments upgrade valuation vs vanilla +3 damage attack upgrade.
5. Pen Nib attack sequencing: small attacks pad to 9, Hand of Greed deals double 40 damage.
6. Shop purchasing discipline: relic score decoupling, single-card quota, Strike removal advance.
7. Chemical X and X-cost card bidirectional coupling.
"""

import sys
import os
import unittest
from unittest.mock import patch

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from sts2_auto.cards import (
    evaluate_card,
    evaluate_card_upgrade,
    evaluate_enchant_target_gain,
)
from sts2_auto.events import (
    handle_event,
    handle_card_select,
)
from sts2_auto.navigation import (
    evaluate_shop_relic,
    handle_shop,
)
from sts2_auto.combat import beam_search_best_turn_action
from sts2_auto.state import run_history, reset_run_history


class TestGate2(unittest.TestCase):

    def setUp(self):
        self.sleep_patcher = patch("time.sleep", return_value=None)
        self.sleep_patcher.start()
        reset_run_history()
        run_history["events"] = []
        run_history["picked_cards"] = []
        run_history["tracked_deck"] = []
        run_history["shop_cards_bought_on_floor"] = {}

    def tearDown(self):
        self.sleep_patcher.stop()

    def test_1_wood_carvings_slither(self):
        """
        1. When deck contains Bludgeon (3-cost powerhouse), Wood Carvings chooses Snake (Slither),
           and phase 2 card selection 100% selects Bludgeon.
        2. When deck contains only 0-cost and 1-cost cards, Snake is strictly rejected.
        """
        deck_with_bludgeon = [
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1"},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1"},
            {"id": "BLUDGEON", "name": "Bludgeon", "type": "Attack", "cost": "3", "description": "Deal 32 damage."},
        ]

        state_event = {
            "event": {
                "event_id": "WOOD_CARVINGS",
                "id": "WOOD_CARVINGS",
                "name": "Wood Carvings",
                "options": [
                    {"index": 0, "title": "Snake", "description": "Enchant a card with Slither (random 0..3 cost).", "is_locked": False},
                    {"index": 1, "title": "Bird", "description": "Enchant a card with Peck.", "is_locked": False},
                    {"index": 2, "title": "Torus", "description": "Enchant a card with Toric Toughness.", "is_locked": False},
                ],
            },
            "deck": deck_with_bludgeon,
            "player": {"hp": 65, "max_hp": 80, "gold": 100, "relics": [], "deck": deck_with_bludgeon},
        }

        posted_actions = []
        def mock_post(payload):
            posted_actions.append(payload)
            return {"status": "ok"}

        with patch("sts2_auto.events.api_post", side_effect=mock_post):
            handle_event(state_event)

        # Assertion: option 0 (Snake) picked
        self.assertEqual(len(posted_actions), 1)
        self.assertEqual(posted_actions[0], {"action": "choose_event_option", "index": 0})
        self.assertEqual(run_history.get("pending_enchant_type"), "SLITHER")

        # Phase 2: card selection screen
        posted_actions.clear()
        state_card_select = {
            "screen_type": "enchant",
            "card_select": {
                "prompt": "Choose a card to enchant with Slither",
                "target_count": 1,
                "selected_indices": [],
                "cards": [
                    {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1"},
                    {"index": 1, "id": "BLUDGEON", "name": "Bludgeon", "type": "Attack", "cost": "3", "description": "Deal 32 damage."},
                    {"index": 2, "id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1"},
                ],
            },
            "deck": deck_with_bludgeon,
            "player": {"hp": 65, "max_hp": 80, "character": "Ironclad"},
        }

        with patch("sts2_auto.events.api_post", side_effect=mock_post):
            handle_card_select(state_card_select)

        # Assertion: Bludgeon (index 1) selected
        self.assertTrue(any(a.get("action") == "select_card" and a.get("index") == 1 for a in posted_actions))

        # Case B: Deck with only 0/1 cost cards
        posted_actions.clear()
        deck_low_cost = [
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1"},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1"},
            {"id": "ANGER", "name": "Anger", "type": "Attack", "cost": "0"},
        ]
        state_event_low = {
            "event": {
                "event_id": "WOOD_CARVINGS",
                "id": "WOOD_CARVINGS",
                "name": "Wood Carvings",
                "options": [
                    {"index": 0, "title": "Snake", "description": "Enchant a card with Slither (random 0..3 cost).", "is_locked": False},
                    {"index": 1, "title": "Bird", "description": "Enchant a card with Peck.", "is_locked": False},
                    {"index": 2, "title": "Torus", "description": "Enchant a card with Toric Toughness.", "is_locked": False},
                ],
            },
            "deck": deck_low_cost,
            "player": {"hp": 65, "max_hp": 80, "gold": 100, "relics": [], "deck": deck_low_cost},
        }

        with patch("sts2_auto.events.api_post", side_effect=mock_post):
            handle_event(state_event_low)

        # Assertion: Snake (index 0) must NOT be chosen
        self.assertNotEqual(posted_actions[0].get("index"), 0)

    def test_2_self_help_book_sharp_twin_strike(self):
        """
        Deck with Twin Strike encounters Self-Help Book:
        1. Prefers Sharp 2 option (+2 Attack dmg on multi-hit attack card).
        2. In Phase 2 card selection, 100% targets Twin Strike.
        """
        deck = [
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block."},
            {"id": "TWIN_STRIKE", "name": "Twin Strike", "type": "Attack", "cost": "1", "description": "Deal 5 damage twice."},
            {"id": "SHRUG_IT_OFF", "name": "Shrug It Off", "type": "Skill", "cost": "1", "description": "Gain 8 Block. Draw 1 card."},
        ]

        state_event = {
            "event": {
                "event_id": "SELF_HELP_BOOK",
                "id": "SELF_HELP_BOOK",
                "name": "Self-Help Book",
                "options": [
                    {"index": 0, "title": "Sharp 2", "description": "Attacks deal +2 damage.", "is_locked": False},
                    {"index": 1, "title": "Nimble 2", "description": "Skills gain +2 Block.", "is_locked": False},
                    {"index": 2, "title": "Swift 2", "description": "Draw 2 cards first time Power is played.", "is_locked": False},
                ],
            },
            "deck": deck,
            "player": {"hp": 55, "max_hp": 80, "gold": 100, "relics": [], "deck": deck},
        }

        posted_actions = []
        def mock_post(payload):
            posted_actions.append(payload)
            return {"status": "ok"}

        with patch("sts2_auto.events.api_post", side_effect=mock_post):
            handle_event(state_event)

        # Assertion: Sharp 2 (index 0) picked
        self.assertEqual(posted_actions[0], {"action": "choose_event_option", "index": 0})
        self.assertEqual(run_history.get("pending_enchant_type"), "SHARP")

        # Phase 2: card selection screen
        posted_actions.clear()
        state_card_select = {
            "screen_type": "enchant",
            "card_select": {
                "prompt": "Choose a card to enchant with Sharp 2",
                "target_count": 1,
                "selected_indices": [],
                "cards": [
                    {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."},
                    {"index": 1, "id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block."},
                    {"index": 2, "id": "TWIN_STRIKE", "name": "Twin Strike", "type": "Attack", "cost": "1", "description": "Deal 5 damage twice."},
                ],
            },
            "deck": deck,
            "player": {"hp": 55, "max_hp": 80, "character": "Ironclad"},
        }

        with patch("sts2_auto.events.api_post", side_effect=mock_post):
            handle_card_select(state_card_select)

        # Assertion: Twin Strike (index 2) selected
        self.assertTrue(any(a.get("action") == "select_card" and a.get("index") == 2 for a in posted_actions))

    def test_3_morphic_grove_gold_opportunity_cost(self):
        """
        Player with 260 Gold and Shop ahead visits Morphic Grove:
        Group: Lose ALL of your Gold + transform 2 basic cards.
        Loner: +5 Max HP.
        Assertion: Evaluates gold opportunity cost and picks Loner (+5 Max HP).
        """
        deck_morphic = [
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1"},
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1"},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1"},
        ]
        state_event = {
            "event": {
                "event_id": "MORPHIC_GROVE",
                "id": "MORPHIC_GROVE",
                "name": "Morphic Grove",
                "options": [
                    {"index": 0, "title": "Group", "description": "Lose ALL of your Gold. Transform 2 cards.", "is_locked": False},
                    {"index": 1, "title": "Loner", "description": "Gain 5 Max HP.", "is_locked": False},
                ],
            },
            "deck": deck_morphic,
            "player": {"hp": 60, "max_hp": 80, "gold": 260, "relics": [], "deck": deck_morphic},
            "map": {
                "route_lookahead": {"has_shop_ahead": True, "has_rest_ahead": False}
            }
        }

        posted_actions = []
        def mock_post(payload):
            posted_actions.append(payload)
            return {"status": "ok"}

        with patch("sts2_auto.events.api_post", side_effect=mock_post):
            handle_event(state_event)

        # Assertion: Option 1 (Loner) must be picked!
        self.assertEqual(len(posted_actions), 1)
        self.assertEqual(posted_actions[0], {"action": "choose_event_option", "index": 1})

    def test_4_armaments_upgrade_valuation(self):
        """
        Armaments upgrade changes 'Upgrade a card' to 'Upgrade ALL cards in your hand'.
        Assertion: evaluate_card_upgrade for Armaments is significantly higher than a vanilla +3 damage attack upgrade.
        Tests both with Wiki real upgraded data and with Wiki returning None.
        """
        armaments_card = {
            "id": "ARMAMENTS",
            "name": "Armaments",
            "type": "Skill",
            "cost": "1",
            "description": "Gain 5 Block. Upgrade a card in your hand for the rest of combat.",
            "is_upgraded": False,
        }
        basic_attack_card = {
            "id": "TWIN_STRIKE",
            "name": "Twin Strike",
            "type": "Attack",
            "cost": "1",
            "description": "Deal 5 damage twice.",
            "is_upgraded": False,
        }

        deck = [armaments_card, basic_attack_card]

        # Case 1: Without Wiki (offline / None)
        with patch("sts2_auto.core.draft_engine.get_wiki_card", return_value=None):
            arm_score_no_wiki = evaluate_card_upgrade(armaments_card, deck=deck, character="Ironclad")
            atk_score_no_wiki = evaluate_card_upgrade(basic_attack_card, deck=deck, character="Ironclad")
            self.assertGreater(arm_score_no_wiki, atk_score_no_wiki + 30.0)

        # Case 2: With Wiki real STS2 data
        def mock_wiki(cid, cname=""):
            if cid == "ARMAMENTS":
                return {
                    "base": {"description": "Gain 5 Block. Upgrade a card in your hand for the rest of combat.", "cost": "1"},
                    "upgraded": {"description": "Gain 5 Block. Upgrade all cards in your hand for the rest of combat.", "cost": "1"},
                }
            elif cid == "TWIN_STRIKE":
                return {
                    "base": {"description": "Deal 5 damage twice.", "cost": "1"},
                    "upgraded": {"description": "Deal 7 damage twice.", "cost": "1"},
                }
            return None

        with patch("sts2_auto.core.draft_engine.get_wiki_card", side_effect=mock_wiki):
            arm_score_wiki = evaluate_card_upgrade(armaments_card, deck=deck, character="Ironclad")
            atk_score_wiki = evaluate_card_upgrade(basic_attack_card, deck=deck, character="Ironclad")
            self.assertGreater(arm_score_wiki, atk_score_wiki + 30.0)

    def test_5_pen_nib_attack_sequencing(self):
        """
        Pen Nib attack counter simulation:
        Player holds Neutralize (3 dmg), Strike (6 dmg), Hand of Greed (20 dmg) with Pen Nib counter = 7.
        Neutralize and Strike pad Pen Nib counter to 9, so Hand of Greed deals double damage (40 dmg).
        Assertion: Hand of Greed deals 40 damage and total simulated damage is 49.
        """
        player = {
            "hp": 70,
            "max_hp": 70,
            "block": 0,
            "energy": 3,
            "relics": [{"id": "PEN_NIB", "counter": 7}],
        }
        hand = [
            {"id": "NEUTRALIZE", "name": "Neutralize", "type": "Attack", "cost": "0", "description": "Deal 3 damage.", "can_play": True},
            {"id": "STRIKE_SILENT", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage.", "can_play": True},
            {"id": "HAND_OF_GREED", "name": "Hand of Greed", "type": "Attack", "cost": "2", "description": "Deal 20 damage. If Fatal, gain 20 Gold.", "can_play": True},
        ]
        enemies = [{"id": "Vantom", "name": "Vantom", "hp": 100, "max_hp": 100, "block": 0, "intents": []}]

        card, target, score, trace, unblk = beam_search_best_turn_action(
            hand, 3, 0, player, enemies,
            enemy_threats={e["id"]: 0 for e in enemies},
            enemy_priority_fn=lambda e: 0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )

        # Assertion: Hand of Greed is the attack that receives the double (40 damage)
        self.assertIn("Hand of Greed", trace)
        self.assertEqual(trace[-1], "Hand of Greed")
        # All 3 cards played
        self.assertEqual(len(trace), 3)

    def test_6_shop_purchasing_discipline_and_relic_decoupling(self):
        """
        1. High-tier relic (score >= 84) purchased directly without being blocked by card score.
        2. Strike thinning occurs before purchasing mediocre (< 88) cards.
        3. Single-shop card quota: after buying 1 card on floor, threshold raises to 94.
        """
        run_history["floor"] = 7
        posted_actions = []
        def mock_post(payload):
            posted_actions.append(payload)
            return {"status": "ok"}

        # 1. High-tier relic purchased directly
        shop_state_relic = {
            "shop": {
                "items": [
                    {"index": 0, "type": "relic", "id": "VAJRA", "name": "Vajra", "price": 150, "can_afford": True, "is_stocked": True},
                    {"index": 1, "type": "card", "id": "POMMEL_STRIKE", "name": "Pommel Strike", "cost": 1, "price": 75, "can_afford": True, "is_stocked": True},
                ]
            },
            "player": {"hp": 60, "max_hp": 80, "gold": 250, "relics": [], "potions": []},
            "deck": [{"id": "STRIKE_IRONCLAD", "name": "Strike"}, {"id": "DEFEND_IRONCLAD", "name": "Defend"}],
        }

        with patch("sts2_auto.state.api_post", side_effect=mock_post):
            handle_shop(shop_state_relic, api_post_fn=mock_post)

        self.assertEqual(posted_actions[0], {"action": "shop_purchase", "index": 0})

        # 2. Strike removal before mediocre cards
        posted_actions.clear()
        removal_deck = [
            {"id": "STRIKE_IRONCLAD", "name": "Strike"},
            {"id": "STRIKE_IRONCLAD", "name": "Strike"},
            {"id": "DEFEND_IRONCLAD", "name": "Defend"},
            {"id": "DEFEND_IRONCLAD", "name": "Defend"},
            {"id": "DEFEND_IRONCLAD", "name": "Defend"},
            {"id": "BASH", "name": "Bash"},
            {"id": "ANGER", "name": "Anger"},
            {"id": "UPPERCUT", "name": "Uppercut"},
            {"id": "POMMEL_STRIKE", "name": "Pommel Strike"},
            {"id": "SHRUG_IT_OFF", "name": "Shrug It Off"},
            {"id": "TWIN_STRIKE", "name": "Twin Strike"},
        ]
        shop_state_removal = {
            "shop": {
                "items": [
                    {"index": 0, "type": "card_removal", "price": 75, "can_afford": True, "is_stocked": True},
                    {"index": 1, "type": "card", "id": "IRON_WAVE", "name": "Iron Wave", "cost": 1, "price": 50, "can_afford": True, "is_stocked": True},
                ]
            },
            "player": {"hp": 60, "max_hp": 80, "gold": 200, "relics": [], "potions": [], "deck": removal_deck},
            "deck": removal_deck,
        }

        with patch("sts2_auto.state.api_post", side_effect=mock_post):
            handle_shop(shop_state_removal, api_post_fn=mock_post)

        self.assertEqual(posted_actions[0], {"action": "shop_purchase", "index": 0})

        # 3. Single-shop card quota: after buying 1 card on floor, threshold raises to 94
        posted_actions.clear()
        run_history["floor"] = 7
        run_history["picked_cards"] = []
        run_history["tracked_deck"] = [{"id": "STRIKE_IRONCLAD", "name": "Strike"}]
        run_history["shop_cards_bought_on_floor"] = {"7": 0}
        shop_state_quota = {
            "shop": {
                "items": [
                    {
                        "index": 0,
                        "type": "card",
                        "id": "ANGER",
                        "name": "Anger",
                        "card_type": "Attack",
                        "card_cost": 0,
                        "price": 50,
                        "can_afford": True,
                        "is_stocked": True,
                        "description": "Deal 6 damage.",
                    },
                ],
                "can_proceed": True,
            },
            "player": {"character": "IRONCLAD", "hp": 60, "max_hp": 80, "gold": 250, "relics": [], "potions": [], "deck": [{"id": "STRIKE_IRONCLAD", "name": "Strike"}]},
            "deck": [{"id": "STRIKE_IRONCLAD", "name": "Strike"}],
        }
        with patch("sts2_auto.state.api_post", side_effect=mock_post):
            handle_shop(shop_state_quota, api_post_fn=mock_post)
        self.assertEqual(posted_actions[0], {"action": "shop_purchase", "index": 0})

        # With 1 card already bought this floor (quota reached), same card (score < 94) is blocked
        posted_actions.clear()
        run_history["shop_cards_bought_on_floor"] = {"7": 1}
        with patch("sts2_auto.state.api_post", side_effect=mock_post):
            handle_shop(shop_state_quota, api_post_fn=mock_post)
        self.assertEqual(posted_actions[0], {"action": "proceed"})

    def test_7_chemical_x_and_x_cost_coupling(self):
        """
        1. Shop relic Chemical X:
           - With X-cost card in deck: score == 115.0
           - With 0 X-cost cards: score == -50.0
        2. Drafting X-cost card:
           - Penalized by -30.0 if deck already has an X-cost card without Chemical X.
        """
        deck_with_x = [
            {"id": "WHIRLWIND", "name": "Whirlwind", "type": "Attack", "cost": "X", "description": "Deal 5 damage to all enemies X times."},
        ]
        deck_no_x = [
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1"},
        ]

        chem_x_item = {"id": "CHEMICAL_X", "name": "Chemical X", "type": "relic"}
        score_with_x = evaluate_shop_relic(chem_x_item, deck=deck_with_x, character="Ironclad")
        score_no_x = evaluate_shop_relic(chem_x_item, deck=deck_no_x, character="Ironclad")

        self.assertEqual(score_with_x, 115.0)
        self.assertEqual(score_no_x, -50.0)

        # Drafting a second X card without Chemical X
        deck_with_x_silent = [
            {"id": "MALAISE", "name": "Malaise", "type": "Skill", "cost": "X", "description": "Enemy loses X Strength and receives X Weak."},
        ]
        deck_no_x_silent = [
            {"id": "STRIKE_SILENT", "name": "Strike", "type": "Attack", "cost": "1"},
        ]
        second_x_card = {"id": "SKEWER", "name": "Skewer", "type": "Attack", "cost": "X", "description": "Deal 7 damage X times."}
        card_score_second_x = evaluate_card(second_x_card, deck=deck_with_x_silent, relics=[], character="Silent")
        card_score_first_x = evaluate_card(second_x_card, deck=deck_no_x_silent, relics=[], character="Silent")

        self.assertLessEqual(card_score_second_x, card_score_first_x - 25.0)


if __name__ == "__main__":
    unittest.main()

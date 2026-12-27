import os
import tempfile
import unittest
from unittest.mock import patch

import sts2_auto
from sts2_auto import config, cards, navigation, events
from sts2_auto.core import context_compiler, session_cache as sc_mod
from sts2_auto.state import run_history


class TestM3OutOfCombat(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._cache_path = os.path.join(self._tmp_dir.name, ".session_cache.json")
        self.cache = sc_mod.SessionCache(cache_path=self._cache_path)
        self._orig_bindings = run_history.get("pending_ooc_bindings")
        self._orig_picked = list(run_history.get("picked_cards") or [])
        self._orig_tracked = list(run_history.get("tracked_deck") or [])
        self._orig_rerolled_sigs = list(run_history.get("rerolled_pack_sigs") or [])
        self._orig_sac_sigs = list(run_history.get("sacrificed_pack_sigs") or [])
        self._orig_pack_rerolled = run_history.get("current_pack_rerolled", False)
        run_history["pending_ooc_bindings"] = {}
        run_history["picked_cards"] = []
        run_history["tracked_deck"] = []
        run_history["rerolled_pack_sigs"] = []
        run_history["sacrificed_pack_sigs"] = []
        run_history["current_pack_rerolled"] = False

    def tearDown(self):
        if self._orig_bindings is None:
            run_history.pop("pending_ooc_bindings", None)
        else:
            run_history["pending_ooc_bindings"] = self._orig_bindings
        run_history["picked_cards"] = self._orig_picked
        run_history["tracked_deck"] = self._orig_tracked
        run_history["rerolled_pack_sigs"] = self._orig_rerolled_sigs
        run_history["sacrificed_pack_sigs"] = self._orig_sac_sigs
        run_history["current_pack_rerolled"] = self._orig_pack_rerolled
        self._tmp_dir.cleanup()

    def test_1_deck_profile_and_upgrade_manifest_compilation(self):
        self.assertGreaterEqual(tuple(int(x) for x in sts2_auto.__version__.split(".")), (2, 3, 0))
        self.assertFalse(hasattr(config, "CARD_PRIORITIES"))

        deck = [
            {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."},
            {"index": 1, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."},
            {"index": 2, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage.", "enchantment": {"id": "SHARP"}},
            {"index": 3, "id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block."},
            {"index": 4, "id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block."},
            {"index": 5, "id": "BLADE_DANCE", "name": "Blade Dance", "type": "Skill", "cost": "0", "description": "Add 3 Shivs to your hand."},
            {"index": 6, "id": "BLADE_DANCE", "name": "Blade Dance+", "type": "Skill", "cost": "0", "is_upgraded": True, "description": "Add 4 Shivs to your hand."},
            {"index": 7, "id": "POMMEL_STRIKE", "name": "Pommel Strike", "type": "Attack", "cost": "1", "description": "Deal 9 damage. Draw a card."},
            {"index": 8, "id": "BLOODLETTING", "name": "Bloodletting", "type": "Skill", "cost": "0", "description": "Lose 3 HP. Gain [energy_icon.png] [energy_icon.png]."},
            {"index": 9, "id": "SPOILS_OF_BATTLE", "name": "Spoils of Battle", "type": "Skill", "cost": "1", "description": "Forge 6. Draw 2 cards."},
            {"index": 10, "id": "WHIRLWIND", "name": "Whirlwind", "type": "Attack", "cost": "X", "description": "Deal 5 damage to ALL enemies X times."},
            {"index": 11, "id": "INFLAME", "name": "Inflame", "type": "Power", "cost": "1", "description": "Gain 2 Strength."},
            {"index": 12, "id": "BASH", "name": "Bash", "type": "Attack", "cost": "2", "description": "Deal 8 damage. Apply 2 Vulnerable.", "enchantment": {"id": "SPIRAL"}},
            {"index": 13, "id": "DREDGE", "name": "Dredge", "type": "Skill", "cost": "1", "description": "Put 3 cards from your discard pile into your hand."},
            {"index": 14, "id": "APOTHEOSIS", "name": "Apotheosis", "type": "Skill", "cost": "2", "description": "Upgrade all cards in your deck for the rest of combat. Exhaust."},
        ]
        relics = [{"id": "VAJRA", "name": "Vajra"}, {"id": "CHEMICAL_X", "name": "Chemical X"}]

        profile = cards.compile_deck_profile(deck, relics=relics, character="Ironclad")
        self.assertEqual(profile["total_cards"], 15)
        self.assertEqual(profile["cost_curve"], {"0": 3, "1": 9, "2": 2, "3+": 0, "X": 1})
        self.assertAlmostEqual(profile["avg_cost"], round((0 * 3 + 1 * 9 + 2 * 2) / 14, 2), places=2)
        self.assertEqual(profile["draw_cards"], 2)
        self.assertEqual(profile["energy_cards"], 1)
        self.assertEqual(profile["forge_cards"], 1)
        self.assertEqual(profile["power_count"], 1)
        self.assertEqual(profile["unenchanted_starter_strikes"], 2)
        self.assertEqual(profile["unenchanted_starter_defends"], 2)
        self.assertIn("Blade Dance x2", profile["non_starter_cards"])
        self.assertIn("Dredge x1", profile["non_starter_cards"])
        self.assertIn("Apotheosis x1", profile["non_starter_cards"])
        self.assertEqual(profile["relic_names"], ["Vajra", "Chemical X"])

        fake_wiki = {
            "POMMEL_STRIKE": {
                "base": {"id": "POMMEL_STRIKE", "cost": "1", "description": "Deal 9 damage. Draw a card."},
                "upgraded": {"id": "POMMEL_STRIKE", "cost": "1", "description": "Deal 10 damage. Draw 2 cards."},
            },
            "INFLAME": {
                "base": {"id": "INFLAME", "cost": "1", "description": "Gain 2 Strength."},
                "upgraded": {"id": "INFLAME", "cost": "1", "description": "Gain 3 Strength."},
            },
            "BASH": {
                "base": {"id": "BASH", "cost": "2", "description": "Deal 8 damage. Apply 2 Vulnerable."},
                "upgraded": {"id": "BASH", "cost": "2", "description": "Deal 10 damage. Apply 3 Vulnerable."},
            },
            "APOTHEOSIS": {
                "base": {"id": "APOTHEOSIS", "cost": "2", "description": "Upgrade all cards in your deck for the rest of combat. Exhaust."},
                "upgraded": {"id": "APOTHEOSIS", "cost": "1", "description": "Upgrade all cards in your deck for the rest of combat. Exhaust."},
            },
        }
        with patch.object(context_compiler, "get_wiki_card", side_effect=lambda cid, cname="": fake_wiki.get(cid)):
            candidates = context_compiler.compile_upgrade_candidates(deck)

        by_id = {c["id"]: c for c in candidates}
        # Blade Dance+ is already upgraded, so excluded
        self.assertIn("POMMEL_STRIKE", by_id)
        self.assertEqual(by_id["POMMEL_STRIKE"]["atomic_diffs"].get("draw"), 1)
        self.assertEqual(by_id["POMMEL_STRIKE"]["atomic_diffs"].get("damage"), 1)
        self.assertIn("INFLAME", by_id)
        self.assertEqual(by_id["INFLAME"]["cost_diff"], 0)
        self.assertEqual(by_id["INFLAME"]["atomic_diffs"].get("strength"), 1)
        self.assertIn("BASH", by_id)
        self.assertEqual(by_id["BASH"]["replay_mult"], 2)
        self.assertIn("APOTHEOSIS", by_id)
        self.assertEqual(by_id["APOTHEOSIS"]["cost_diff"], -1)

    def test_2_shop_basket_multi_step_execution(self):
        posted = []

        def fake_api(payload):
            posted.append(payload)
            return {"status": "ok"}

        shop_items = [
            {"index": 1, "category": "card", "card_id": "POMMEL_STRIKE", "card_name": "Pommel Strike", "price": 50, "can_afford": True, "is_stocked": True, "card_description": "Deal 9 damage. Draw a card."},
            {"index": 4, "category": "relic", "relic_id": "VAJRA", "relic_name": "Vajra", "price": 150, "can_afford": True, "is_stocked": True, "description": "Start each combat with 1 Strength."},
            {"index": 6, "category": "potion", "potion_id": "FIRE_POTION", "potion_name": "Fire Potion", "price": 55, "can_afford": True, "is_stocked": True, "description": "Deal 20 damage."},
            {"index": 8, "category": "card_removal", "name": "Card Removal Service", "price": 75, "can_afford": True, "is_stocked": True},
        ]
        deck = [
            {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1"},
            {"index": 1, "id": "CLUMSY", "name": "Clumsy", "type": "Curse", "cost": ""},
        ]
        shop_state = {
            "state_type": "shop",
            "player": {
                "hp": 52, "max_hp": 80, "gold": 320, "character": "Ironclad",
                "deck": deck,
                "potions": [{"slot": 0, "id": "WEAK_POTION", "name": "Weak Potion"}],
                "max_potion_slots": 1,
                "relics": [],
            },
            "shop": {"gold": 320, "items": shop_items},
        }

        # Step 0: without decision, yields full manifest for AI coordinator
        yield_res = navigation.handle_shop(shop_state, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIsInstance(yield_res, dict)
        self.assertEqual(yield_res["status"], "YIELD_FOR_AGENT")
        self.assertEqual(yield_res["screen_type"], "shop")
        self.assertEqual(yield_res["shop_manifest"]["gold"], 320)
        self.assertEqual(len(yield_res["shop_manifest"]["inventory"]["relics"]), 1)
        self.assertEqual(posted, [])

        # Inject full multi-step basket plan
        self.cache.set_combat_decision(
            "shop_plan",
            "active",
            {
                "shop_plan": [
                    {"action": "buy_relic", "index": 4},
                    {"action": "remove_card", "index": 8, "target_card_id": "CLUMSY"},
                    {"action": "buy_potion", "index": 6, "replace_slot": 0},
                    {"action": "leave_shop"},
                ]
            },
        )

        # Tick 1: buys relic
        r1 = navigation.handle_shop(shop_state, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIsNone(r1)
        # Tick 2: purchases card removal & binds target CLUMSY
        r2 = navigation.handle_shop(shop_state, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIsNone(r2)
        # Tick 3: transitions to card_select popup -> consumes binding, removes CLUMSY without second yield!
        # Simulate empty inline deck initially -> tracked_deck tracks additions/removals
        run_history["tracked_deck"] = list(deck)
        cs_state = {
            "state_type": "card_select",
            "player": {**shop_state["player"], "deck": None},
            "card_select": {
                "screen_type": "remove",
                "prompt": "Choose a card to remove from your deck.",
                "target_count": 1,
                "can_confirm": False,
                "cards": deck,
            },
        }
        r3 = events.handle_card_select(cs_state, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIsNone(r3)
        # CLUMSY must be removed from tracked_deck
        self.assertFalse(any(c.get("id") == "CLUMSY" for c in run_history["tracked_deck"]))
        # Tick 4: buys potion (discarding slot 0 first)
        r4 = navigation.handle_shop(shop_state, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIsNone(r4)
        # Tick 5: leaves shop
        r5 = navigation.handle_shop(shop_state, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIsNone(r5)

        self.assertEqual(
            posted,
            [
                {"action": "shop_purchase", "index": 4},
                {"action": "shop_purchase", "index": 8},
                {"action": "select_card", "index": 1},
                {"action": "confirm_selection"},
                {"action": "discard_potion", "slot": 0},
                {"action": "shop_purchase", "index": 6},
                {"action": "proceed"},
            ],
        )

        # P1-5 & P0-1(buy_card): invalid/unaffordable steps are skipped, buy_card syncs telemetry, leave_shop runs cleanly
        posted.clear()
        shop_items_p2 = shop_items + [
            {"index": 9, "category": "relic", "relic_id": "PRICY_RELIC", "price": 999, "can_afford": False, "is_stocked": True},
        ]
        shop_state_p2 = {
            **shop_state,
            "shop": {"gold": 320, "items": shop_items_p2},
        }
        self.cache.set_combat_decision(
            "shop_plan",
            "active",
            {
                "shop_plan": [
                    {"action": "buy_card", "target_card_id": "NON_EXISTENT"},
                    {"action": "buy_relic", "relic_id": "PRICY_RELIC"},
                    {"action": "buy_card", "card_id": "POMMEL_STRIKE"},
                    {"action": "leave_shop"},
                ]
            },
        )
        r_buy = navigation.handle_shop(shop_state_p2, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIsNone(r_buy)
        self.assertEqual(posted[-1], {"action": "shop_purchase", "index": 1})
        self.assertIn("Pommel Strike", run_history["picked_cards"])
        self.assertTrue(any(c.get("id") == "POMMEL_STRIKE" for c in run_history["tracked_deck"]))
        r_leave = navigation.handle_shop(shop_state_p2, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIsNone(r_leave)
        self.assertEqual(posted[-1], {"action": "proceed"})
        self.assertIsNone(context_compiler.get_ooc_binding(self.cache, "shop_plan_queue"))

    def test_3_map_single_path_auto_advance_vs_fork_yield(self):
        posted = []

        def fake_api(payload):
            posted.append(payload)
            return {"status": "ok"}

        # Case A: Single connected option -> zero yield, auto-advances
        single_state = {
            "state_type": "map",
            "player": {"hp": 70, "max_hp": 80, "gold": 120, "deck": [], "relics": []},
            "map": {
                "current_position": {"col": 2, "row": 1, "type": "Monster"},
                "nodes": [
                    {"col": 2, "row": 1, "type": "Monster", "children": [[2, 2]]},
                    {"col": 2, "row": 2, "type": "Shop", "children": [[2, 3]]},
                    {"col": 2, "row": 3, "type": "Boss", "children": []},
                ],
                "next_options": [{"index": 0, "col": 2, "row": 2, "type": "Shop"}],
            },
        }
        res_single = navigation.handle_map(single_state, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIsNone(res_single)
        self.assertEqual(posted, [{"action": "choose_map_node", "index": 0}])

        # Case B: Branching DAG fork -> yields route_outlook with exact min/max elites, shops, rest_sites, next_3_floors
        posted.clear()
        fork_state = {
            "state_type": "map",
            "player": {"hp": 60, "max_hp": 80, "gold": 180, "deck": [], "relics": []},
            "map": {
                "boss": {"id": "SOUL_FYSH_BOSS"},
                "current_position": {"col": 1, "row": 1, "type": "Monster"},
                "nodes": [
                    {"col": 1, "row": 1, "type": "Monster", "children": [[0, 2], [2, 2]]},
                    # Branch 0: Monster -> sub-fork: (0,3) RestSite->Boss [0 elites] OR (1,3) Elite->Boss [1 elite]
                    {"col": 0, "row": 2, "type": "Monster", "children": [[0, 3], [1, 3]]},
                    {"col": 0, "row": 3, "type": "RestSite", "children": [[1, 4]]},
                    {"col": 1, "row": 3, "type": "Elite", "children": [[1, 4]]},
                    # Branch 1: Elite -> Shop -> RestSite -> Boss [always 1 elite]
                    {"col": 2, "row": 2, "type": "Elite", "children": [[2, 3]]},
                    {"col": 2, "row": 3, "type": "Shop", "children": [[1, 4]]},
                    {"col": 1, "row": 4, "type": "Boss", "children": []},
                ],
                "next_options": [
                    {"index": 0, "col": 0, "row": 2, "type": "Monster"},
                    {"index": 1, "col": 2, "row": 2, "type": "Elite"},
                ],
            },
        }
        res_fork = navigation.handle_map(fork_state, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIsInstance(res_fork, dict)
        self.assertEqual(res_fork["status"], "YIELD_FOR_AGENT")
        self.assertEqual(res_fork["screen_type"], "map")
        outlook = res_fork["route_outlook"]
        self.assertEqual(len(outlook), 2)
        self.assertEqual(outlook[0]["path_summary"]["elites_min"], 0)
        self.assertEqual(outlook[0]["path_summary"]["elites_max"], 1)
        self.assertEqual(outlook[0]["path_summary"]["rest_sites"], 1)
        self.assertEqual(outlook[1]["path_summary"]["elites_min"], 1)
        self.assertEqual(outlook[1]["path_summary"]["elites_max"], 1)
        self.assertEqual(outlook[1]["path_summary"]["shops"], 1)
        self.assertGreaterEqual(len(outlook[0]["next_3_floors"]), 1)

        # Case C: Inject AI branch choice 1
        self.cache.set_combat_decision("map", "active", {"node_index": 1})
        res_exec = navigation.handle_map(fork_state, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIsNone(res_exec)
        self.assertEqual(posted, [{"action": "choose_map_node", "index": 1}])

        # Case D (P1-4): Diamond DAG with 3 mutually-exclusive Shop siblings on Layer 2 -> single path max shops MUST be 1, NOT 3!
        diamond_state = {
            "state_type": "map",
            "player": {"hp": 70, "max_hp": 80, "gold": 150, "deck": [], "relics": []},
            "map": {
                "current_position": {"col": 1, "row": 0, "type": "Monster"},
                "nodes": [
                    {"col": 1, "row": 0, "type": "Monster", "children": [[0, 1], [1, 1]]},
                    {"col": 0, "row": 1, "type": "Unknown", "children": [[0, 2], [1, 2], [2, 2]]},
                    {"col": 1, "row": 1, "type": "RestSite", "children": [[2, 3]]},
                    {"col": 0, "row": 2, "type": "Shop", "children": [[1, 3]]},
                    {"col": 1, "row": 2, "type": "Shop", "children": [[1, 3]]},
                    {"col": 2, "row": 2, "type": "Shop", "children": [[1, 3]]},
                    {"col": 1, "row": 3, "type": "Boss", "children": []},
                    {"col": 2, "row": 3, "type": "Boss", "children": []},
                ],
                "next_options": [
                    {"index": 0, "col": 0, "row": 1, "type": "Unknown"},
                    {"index": 1, "col": 1, "row": 1, "type": "RestSite"},
                ],
            },
        }
        diamond_outlook = context_compiler.compile_route_outlook(diamond_state["map"])
        self.assertEqual(diamond_outlook[0]["path_summary"]["shops"], 1)
        self.assertEqual(diamond_outlook[0]["path_summary"]["shops_min"], 1)
        self.assertEqual(diamond_outlook[1]["path_summary"]["rest_sites"], 1)

    def test_4_campfire_smith_target_binding(self):
        posted = []

        def fake_api(payload):
            posted.append(payload)
            return {"status": "ok"}

        deck = [
            {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."},
            {"index": 3, "id": "POMMEL_STRIKE", "name": "Pommel Strike", "type": "Attack", "cost": "1", "description": "Deal 9 damage. Draw a card."},
            {"index": 4, "id": "BASH", "name": "Bash", "type": "Attack", "cost": "2", "description": "Deal 8 damage. Apply 2 Vulnerable."},
        ]
        rest_state = {
            "state_type": "rest_site",
            "player": {"hp": 58, "max_hp": 80, "gold": 110, "character": "Ironclad", "deck": deck, "relics": []},
            "rest_site": {
                "can_proceed": False,
                "options": [
                    {"index": 0, "id": "HEAL", "name": "Rest", "is_enabled": True},
                    {"index": 1, "id": "SMITH", "name": "Smith", "is_enabled": True},
                ],
            },
        }
        fake_wiki = {
            "POMMEL_STRIKE": {
                "base": {"id": "POMMEL_STRIKE", "cost": "1", "description": "Deal 9 damage. Draw a card."},
                "upgraded": {"id": "POMMEL_STRIKE", "cost": "1", "description": "Deal 10 damage. Draw 2 cards."},
            }
        }
        with patch.object(context_compiler, "get_wiki_card", side_effect=lambda cid, cname="": fake_wiki.get(cid)):
            y_res = navigation.handle_rest_site(rest_state, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)

        self.assertEqual(y_res["status"], "YIELD_FOR_AGENT")
        self.assertEqual(y_res["screen_type"], "rest_site")
        cands = {c["id"]: c for c in y_res["upgrade_candidates"]}
        self.assertEqual(cands["POMMEL_STRIKE"]["atomic_diffs"].get("draw"), 1)

        # Inject Smith + target_card_id binding
        self.cache.set_combat_decision("rest_site", "active", {"decision": "smith", "target_card_id": "POMMEL_STRIKE"})
        r_smith = navigation.handle_rest_site(rest_state, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIsNone(r_smith)

        # Next screen is upgrade card_select popup -> consumes binding, selects POMMEL_STRIKE (idx 3), confirms without second yield!
        upg_select_state = {
            "state_type": "card_select",
            "player": rest_state["player"],
            "card_select": {
                "screen_type": "upgrade",
                "prompt": "Choose a card to Upgrade.",
                "target_count": 1,
                "can_confirm": False,
                "cards": deck,
            },
        }
        r_cs = events.handle_card_select(upg_select_state, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIsNone(r_cs)
        self.assertEqual(
            posted,
            [
                {"action": "choose_rest_option", "index": 1},
                {"action": "select_card", "index": 3},
                {"action": "confirm_selection"},
            ],
        )

    def test_5_up_to_k_card_select_early_stop_guard(self):
        posted = []

        def fake_api(payload):
            posted.append(payload)
            return {"status": "ok"}

        pool = [
            {"index": 0, "id": "STRIKE_SILENT", "name": "Strike", "type": "Attack"},
            {"index": 1, "id": "CLUMSY", "name": "Clumsy", "type": "Curse"},
            {"index": 2, "id": "DEFEND_SILENT", "name": "Defend", "type": "Skill"},
            {"index": 3, "id": "BLADE_DANCE", "name": "Blade Dance", "type": "Skill"},
        ]
        cs_state = {
            "state_type": "card_select",
            "player": {"hp": 60, "max_hp": 70, "character": "Silent", "deck": pool, "relics": []},
            "card_select": {
                "screen_type": "remove",
                "prompt": "Choose up to 3 cards to remove.",
                "target_count": 3,
                "can_confirm": True,
                "cards": pool,
            },
        }

        # Inject only 1 target_card_id on an "up to 3" screen -> must select 1 card and confirm_selection immediately!
        self.cache.set_combat_decision("card_select", "active", {"target_card_ids": ["CLUMSY"]})
        res = events.handle_card_select(cs_state, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIsNone(res)
        self.assertEqual(
            posted,
            [
                {"action": "select_card", "index": 1},
                {"action": "confirm_selection"},
            ],
        )

        # P0-3(1): Cross-frame up-to-K where Tick 1 starts can_confirm=False and Tick 2 becomes can_confirm=True
        posted.clear()
        cs_tick1 = {
            "state_type": "card_select",
            "player": cs_state["player"],
            "card_select": {
                "screen_type": "remove",
                "prompt": "Choose up to 3 cards to remove.",
                "target_count": 3,
                "can_confirm": False,
                "selected_cards": [],
                "cards": pool,
            },
        }
        self.cache.set_combat_decision("card_select", "active", {"target_card_ids": ["CLUMSY"]})
        r_t1 = events.handle_card_select(cs_tick1, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIsNone(r_t1)
        self.assertEqual(posted, [{"action": "select_card", "index": 1}])

        cs_tick2 = {
            "state_type": "card_select",
            "player": cs_state["player"],
            "card_select": {
                "screen_type": "remove",
                "prompt": "Choose up to 3 cards to remove.",
                "target_count": 3,
                "can_confirm": True,
                "selected_cards": [{"index": 1, "id": "CLUMSY"}],
                "cards": pool,
            },
        }
        r_t2 = events.handle_card_select(cs_tick2, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIsNone(r_t2)
        self.assertEqual(
            posted,
            [
                {"action": "select_card", "index": 1},
                {"action": "confirm_selection"},
            ],
        )

        # P0-3(2): Sea Glass (screen_type="choose", can_confirm=True) selects 1 card + confirms, and [] skips cleanly
        posted.clear()
        sea_glass_state = {
            "state_type": "card_select",
            "player": cs_state["player"],
            "card_select": {
                "screen_type": "choose",
                "prompt": "Choose any number of cards to add to your deck.",
                "target_count": 5,
                "can_confirm": True,
                "cards": pool,
            },
        }
        self.cache.set_combat_decision("card_select", "active", {"target_card_ids": ["BLADE_DANCE"]})
        r_sg1 = events.handle_card_select(sea_glass_state, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIsNone(r_sg1)
        self.cache.set_combat_decision("card_select", "active", {"target_card_ids": []})
        r_sg0 = events.handle_card_select(sea_glass_state, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIsNone(r_sg0)
        self.assertEqual(
            posted,
            [
                {"action": "select_card", "index": 3},
                {"action": "confirm_selection"},
                {"action": "confirm_selection"},
            ],
        )

        # P0-1 & P0-2: Verify card_reward "card_index", telemetry sync, and Driftwood reroll lockout (can_reroll -> False)
        posted.clear()
        cr_state = {
            "state_type": "card_reward",
            "player": {
                "hp": 60, "max_hp": 70, "character": "Silent",
                "relics": [{"id": "DRIFTWOOD", "name": "Driftwood"}, {"id": "PAELS_WING", "name": "Pael's Wing"}],
            },
            "card_reward": {
                "can_skip": True,
                "can_reroll": True,
                "can_sacrifice": True,
                "alternatives": [{"id": "REROLL", "name": "Reroll"}, {"id": "SACRIFICE", "name": "Sacrifice"}],
                "cards": [
                    {"index": 0, "id": "ADRENALINE", "name": "Adrenaline", "type": "Skill", "cost": "0"},
                    {"index": 1, "id": "SLICE", "name": "Slice", "type": "Attack", "cost": "0"},
                ],
            },
        }
        cr_yield = events.handle_card_reward(cr_state, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertEqual(cr_yield["status"], "YIELD_FOR_AGENT")
        self.assertEqual(cr_yield["screen_type"], "card_reward")
        self.assertTrue(cr_yield["can_reroll"])
        self.assertTrue(cr_yield["can_sacrifice"])

        self.cache.set_combat_decision("card_reward", "active", {"decision": "reroll"})
        events.handle_card_reward(cr_state, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        # After rerolling once, new pack yield must report can_reroll == False!
        cr_pack2 = {
            **cr_state,
            "card_reward": {
                "can_skip": True,
                "can_reroll": True,
                "can_sacrifice": True,
                "cards": [
                    {"index": 0, "id": "BACKFLIP", "name": "Backflip", "type": "Skill", "cost": "1"},
                    {"index": 1, "id": "DEFLECT", "name": "Deflect", "type": "Skill", "cost": "0"},
                ],
            },
        }
        cr_yield2 = events.handle_card_reward(cr_pack2, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertFalse(cr_yield2["can_reroll"])
        self.assertTrue(cr_yield2["can_sacrifice"])

        self.cache.set_combat_decision("card_reward", "active", {"decision": "pick", "index": 0})
        events.handle_card_reward(cr_pack2, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.assertIn("Backflip", run_history["picked_cards"])
        self.assertTrue(any(c.get("id") == "BACKFLIP" for c in run_history["tracked_deck"]))

        self.cache.set_combat_decision("card_reward", "active", {"decision": "sacrifice"})
        events.handle_card_reward(cr_pack2, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)
        self.cache.set_combat_decision("card_reward", "active", {"decision": "skip"})
        events.handle_card_reward(cr_pack2, api_post_fn=fake_api, yield_for_agent=True, session_cache=self.cache)

        self.assertEqual(
            posted,
            [
                {"action": "skip_card_reward", "option": "REROLL"},
                {"action": "select_card_reward", "card_index": 0, "index": 0},
                {"action": "skip_card_reward", "option": "SACRIFICE"},
                {"action": "skip_card_reward", "option": "Skip"},
            ],
        )


if __name__ == "__main__":
    unittest.main()

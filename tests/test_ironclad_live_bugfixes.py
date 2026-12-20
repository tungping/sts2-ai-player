import tempfile
import unittest
from unittest.mock import patch

from sts2_auto.core import combat_engine, event_engine
from sts2_auto.core.session_cache import SessionCache


def _card(cid, name, ctype="Skill", cost="1", desc="", idx=0, target_type="Self", is_upgraded=False, can_play=True):
    return {
        "index": idx,
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": str(cost),
        "star_cost": 0,
        "can_play": can_play,
        "is_upgraded": is_upgraded,
        "target_type": target_type,
        "description": desc,
    }


def _enemy(eid, name, hp, max_hp=None, block=0, intents=None, statuses=None):
    return {
        "id": "1",
        "combat_id": "1",
        "entity_id": eid,
        "name": name,
        "hp": hp,
        "max_hp": max_hp if max_hp is not None else hp,
        "block": block,
        "intents": intents or [],
        "statuses": statuses or [],
    }


class TestIroncladLiveBugfixes(unittest.TestCase):
    def test_01_true_grit_ordered_after_other_playable_cards(self):
        player = {
            "hp": 53,
            "max_hp": 90,
            "block": 0,
            "energy": 3,
            "stars": 0,
            "character": "IRONCLAD",
            "statuses": [{"id": "STRENGTH_POWER", "amount": 1}],
            "relics": [],
        }
        enemies = [
            _enemy(
                "EXOSKELETON_0",
                "Exoskeleton",
                27,
                intents=[{"type": "Attack", "label": "1x4"}],
                statuses=[{"id": "HARD_TO_KILL_POWER", "amount": 9}],
            ),
            _enemy(
                "EXOSKELETON_1",
                "Exoskeleton",
                29,
                intents=[{"type": "Attack", "label": "9"}],
                statuses=[{"id": "HARD_TO_KILL_POWER", "amount": 9}],
            ),
        ]
        hand = [
            _card("CLUMSY", "Clumsy", ctype="Curse", cost="0", desc="Unplayable. Ethereal.", idx=0, target_type="None", can_play=False),
            _card("SWORD_BOOMERANG", "Sword Boomerang", ctype="Attack", cost="1", desc="Deal 5 damage to a random enemy 3 times.", idx=1, target_type="RandomEnemy"),
            _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost="1", desc="Gain 5 Block.", idx=2),
            _card("TRUE_GRIT", "True Grit", ctype="Skill", cost="1", desc="Gain 7 Block. Exhaust 1 card at random.", idx=3),
        ]
        d = {}
        combat_engine.beam_search_best_turn_action(
            hand, 3, 0, player, enemies,
            {"EXOSKELETON_0": 4, "EXOSKELETON_1": 9},
            lambda e: 0, lambda e: False, 0, 0,
            acceptable_chip=3, _out_details=d,
        )
        names = [s["name"] for s in d.get("best_plan_steps", [])]
        self.assertIn("True Grit", names)
        self.assertEqual(names[-1], "True Grit")

    def test_02_fight_me_accounts_for_enemy_strength_gain(self):
        player = {"hp": 62, "max_hp": 90, "block": 0, "energy": 3, "stars": 0, "character": "IRONCLAD", "statuses": [], "relics": []}
        enemy = _enemy("LOUSE_PROGENITOR_0", "Louse Progenitor", 140, intents=[{"type": "Attack", "label": "10"}])
        hand = [
            _card("DEFEND_IRONCLAD", "Defend+", ctype="Skill", cost="1", desc="Gain 8 Block.", idx=0, is_upgraded=True),
            _card("FIGHT_ME", "Fight Me!", ctype="Attack", cost="2", desc="Deal 6 damage twice. Gain 3 Strength. The enemy gains 1 Strength.", idx=1, target_type="AnyEnemy"),
        ]
        d = {}
        combat_engine.beam_search_best_turn_action(
            hand, 3, 0, player, [enemy],
            {"LOUSE_PROGENITOR_0": 10},
            lambda e: 0, lambda e: False, 0, 0,
            acceptable_chip=0, _out_details=d,
        )
        names = [s["name"] for s in d.get("best_plan_steps", [])]
        self.assertIn("Fight Me!", names)
        # Enemy gains +1 Str -> 11 incoming - 8 Block = 3 unblocked (not 2)
        self.assertEqual(d.get("best_unblocked"), 3)

    def test_03_eot_hand_hazards_exclude_harmless_cards(self):
        player = {"hp": 50, "max_hp": 90, "block": 0, "energy": 3, "stars": 0, "character": "IRONCLAD", "statuses": [], "relics": []}
        enemy = _enemy("BUG_0", "Bowlbug", 30, intents=[{"type": "Attack", "label": "5"}])
        hand = [
            _card("BURNING_PACT", "Burning Pact", ctype="Skill", cost="1", desc="Exhaust 1 card. Draw 2 cards.", idx=0),
            _card("SOOT", "Soot", ctype="Status", cost="0", desc="Unplayable.", idx=1, target_type="None", can_play=False),
            _card("SLIMED", "Slimed", ctype="Status", cost="1", desc="Exhaust.", idx=2, target_type="None"),
            _card("ASCENDERS_BANE", "Ascender's Bane", ctype="Curse", cost="0", desc="Unplayable. Ethereal. Eternal.", idx=3, target_type="None", can_play=False),
            _card("CLUMSY", "Clumsy", ctype="Curse", cost="0", desc="Unplayable. Ethereal.", idx=4, target_type="None", can_play=False),
        ]
        adv = combat_engine.build_combat_advisor(
            {"battle": {"round": 1, "enemies": [enemy]}, "player": dict(player, hand=hand)}
        )
        haz_warns = [w for w in adv["warnings"] if "End-of-turn hand hazards" in w]
        self.assertEqual(haz_warns, [])

        # Real hazard (Burn) MUST still warn
        hand_burn = hand + [_card("BURN", "Burn", ctype="Status", cost="0", desc="Unplayable. At the end of your turn, take 2 damage.", idx=5, can_play=False)]
        adv_burn = combat_engine.build_combat_advisor(
            {"battle": {"round": 1, "enemies": [enemy]}, "player": dict(player, hand=hand_burn)}
        )
        haz_warns_burn = [w for w in adv_burn["warnings"] if "End-of-turn hand hazards" in w]
        self.assertEqual(len(haz_warns_burn), 1)
        self.assertIn("Burn", haz_warns_burn[0])
        self.assertNotIn("Burning Pact", haz_warns_burn[0])

    def test_04_armaments_plus_orders_first_and_previews_block_upgrade(self):
        player = {"hp": 60, "max_hp": 80, "block": 0, "energy": 3, "stars": 0, "character": "IRONCLAD", "statuses": [], "relics": []}
        enemy = _enemy("VINE_0", "Vine Shambler", 50, intents=[{"type": "Attack", "label": "21"}])
        hand = [
            _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost="1", desc="Gain 5 Block.", idx=0),
            _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost="1", desc="Gain 5 Block.", idx=1),
            _card("ARMAMENTS", "Armaments+", ctype="Skill", cost="1", desc="Gain 5 Block. Upgrade ALL cards in your Hand.", idx=2, is_upgraded=True),
        ]
        d = {}
        combat_engine.beam_search_best_turn_action(
            hand, 3, 0, player, [enemy],
            {"VINE_0": 21},
            lambda e: 0, lambda e: False, 0, 0,
            acceptable_chip=0, _out_details=d,
        )
        names = [s["name"] for s in d.get("best_plan_steps", [])]
        self.assertEqual(names[0], "Armaments+")
        # 5 (Armaments+) + 8 (Defend+) + 8 (Defend+) = 21 -> 0 unblocked!
        self.assertEqual(d.get("best_unblocked"), 0)

    def test_05_bygone_effigy_sleep_intent_not_penalized(self):
        player = {"hp": 65, "max_hp": 80, "block": 0, "energy": 3, "stars": 0, "character": "IRONCLAD", "statuses": [], "relics": []}
        effigy = _enemy("BYGONE_EFFIGY_0", "Bygone Effigy", 130, intents=[{"type": "Sleep", "title": "Sleeping"}])
        hand = [_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost="1", desc="Deal 6 damage.", idx=0, target_type="AnyEnemy")]
        d = {}
        combat_engine.beam_search_best_turn_action(
            hand, 3, 0, player, [effigy],
            {"BYGONE_EFFIGY_0": 0},
            lambda e: 0, lambda e: False, 0, 0,
            acceptable_chip=0, _out_details=d,
        )
        self.assertEqual([s["name"] for s in d.get("best_plan_steps", [])], ["Strike"])

    def test_06_shrink_power_scales_unbaked_attack_damage(self):
        enemy = _enemy("BEETLE_0", "Shrinker Beetle", 30)
        p_norm = {"hp": 60, "max_hp": 80, "statuses": [{"id": "STRENGTH_POWER", "amount": 2}]}
        p_shrunk = {"hp": 60, "max_hp": 80, "statuses": [{"id": "STRENGTH_POWER", "amount": 2}, {"id": "SHRINK_POWER", "amount": 1}]}
        bd = _card("BLADE_DANCE", "Blade Dance", ctype="Skill", cost="1", desc="Add 3 Shivs to your hand.")
        self.assertEqual(combat_engine.estimate_card_damage(bd, enemy=enemy, player=p_norm), 18)
        self.assertEqual(combat_engine.estimate_card_damage(bd, enemy=enemy, player=p_shrunk), 12)

    def test_07_random_multihit_pigeonhole_lethal_and_non_lethal_spread(self):
        player = {
            "hp": 29, "max_hp": 90, "block": 0, "energy": 3, "stars": 0, "character": "IRONCLAD",
            "statuses": [{"id": "STRENGTH_POWER", "amount": 1}], "relics": [],
        }
        e1 = _enemy("BOWLBUG_ROCK_0", "Bowlbug (Rock)", 1, intents=[{"type": "Attack", "label": "16"}])
        e2 = dict(_enemy("BOWLBUG_NECTAR_0", "Bowlbug (Nectar)", 6, intents=[{"type": "Attack", "label": "19"}], statuses=[{"id": "VULNERABLE_POWER", "amount": 4}]), id="2", combat_id="2")
        hand = [
            _card("SWORD_BOOMERANG", "Sword Boomerang+", ctype="Attack", cost="1", desc="Deal 4 damage to a random enemy 4 times.", idx=0, target_type="RandomEnemy", is_upgraded=True),
            _card("DEFEND_IRONCLAD", "Defend+", ctype="Skill", cost="1", desc="Gain 8 Block.", idx=1, is_upgraded=True),
        ]
        adv = combat_engine.build_combat_advisor(
            {"battle": {"round": 5, "enemies": [e1, e2]}, "player": dict(player, hand=hand)}
        )
        self.assertTrue(adv["has_guaranteed_lethal"])
        self.assertEqual(adv["lethal_sequence"][0]["card_id"], "SWORD_BOOMERANG")

    def test_08_shortest_guaranteed_lethal_preferred(self):
        player = {"hp": 65, "max_hp": 80, "block": 0, "energy": 3, "stars": 0, "character": "IRONCLAD", "statuses": [], "relics": []}
        enemy = _enemy("EFFIGY_0", "Bygone Effigy", 1, intents=[{"type": "Attack", "label": "15"}])
        hand = [
            _card("TRUE_GRIT", "True Grit+", ctype="Skill", cost="1", desc="Gain 10 Block. Exhaust 1 card.", idx=0, is_upgraded=True),
            _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost="1", desc="Deal 6 damage.", idx=1, target_type="AnyEnemy"),
        ]
        d = {}
        combat_engine.beam_search_best_turn_action(
            hand, 3, 0, player, [enemy],
            {"EFFIGY_0": 15},
            lambda e: 0, lambda e: False, 0, 0,
            acceptable_chip=0, _out_details=d,
        )
        self.assertTrue(d.get("has_guaranteed_lethal"))
        self.assertEqual([s["name"] for s in d.get("lethal_plan_steps", [])], ["Strike"])

    def test_10_bloodletting_rescues_zero_energy_turn(self):
        player = {
            "hp": 52, "max_hp": 90, "block": 6, "energy": 0, "stars": 0, "character": "IRONCLAD",
            "statuses": [{"id": "DARK_EMBRACE_POWER", "amount": 1}],
            "relics": [], "draw_pile": [], "discard_pile": [],
        }
        enemies = [
            _enemy("EXOSKELETON_0", "Exoskeleton", 27, intents=[{"type": "Attack", "label": "9"}], statuses=[{"id": "HARD_TO_KILL_POWER", "amount": 9}]),
            dict(_enemy("EXOSKELETON_2", "Exoskeleton", 28, intents=[{"type": "Attack", "label": "11"}], statuses=[{"id": "HARD_TO_KILL_POWER", "amount": 9}]), id="3", combat_id="3"),
            dict(_enemy("EXOSKELETON_3", "Exoskeleton", 18, intents=[{"type": "Attack", "label": "10"}], statuses=[{"id": "HARD_TO_KILL_POWER", "amount": 9}]), id="4", combat_id="4"),
        ]
        hand = [
            _card("DEFEND_IRONCLAD", "Defend+", ctype="Skill", cost="1", desc="Gain 8 Block.", idx=0, is_upgraded=True, can_play=False),
            _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost="1", desc="Gain 5 Block.", idx=1, can_play=False),
            _card("BLOODLETTING", "Bloodletting", ctype="Skill", cost="0", desc="Lose 3 HP. Gain [ironclad_energy_icon.png][ironclad_energy_icon.png].", idx=2, can_play=True),
            _card("ASCENDERS_BANE", "Ascender's Bane", ctype="Curse", cost="0", desc="Unplayable. Ethereal. Eternal.", idx=3, target_type="None", can_play=False),
        ]
        d = {}
        combat_engine.beam_search_best_turn_action(
            hand, 0, 0, player, enemies,
            {"EXOSKELETON_0": 9, "EXOSKELETON_2": 11, "EXOSKELETON_3": 10},
            lambda e: 0, lambda e: False, 6, 0,
            acceptable_chip=3, _out_details=d,
        )
        names = [s["name"] for s in d.get("best_plan_steps", [])]
        self.assertEqual(names, ["Bloodletting", "Defend+", "Defend"])
        self.assertEqual(d.get("best_unblocked"), 14)

    def test_11_ripple_basin_adds_4_block_when_no_attacks_played(self):
        player = {"hp": 59, "max_hp": 90, "block": 0, "relics": [{"id": "RIPPLE_BASIN", "name": "Ripple Basin"}], "statuses": []}
        self.assertEqual(combat_engine.compute_eot_auto_block(player, attacks_played=0), 4)
        self.assertEqual(combat_engine.compute_eot_auto_block(player, attacks_played=1), 0)
        self.assertEqual(combat_engine.compute_sim_eot_auto_block({"attacks_played_this_turn": 0, "block": 0}, player), 4)
        self.assertEqual(combat_engine.compute_sim_eot_auto_block({"attacks_played_this_turn": 1, "block": 0}, player), 0)

    def test_12_zero_cost_havoc_plus_recommended_with_dark_embrace(self):
        player = {
            "hp": 51, "max_hp": 90, "block": 0, "energy": 3, "stars": 0, "character": "IRONCLAD",
            "statuses": [{"id": "STRENGTH_POWER", "amount": 4}, {"id": "DARK_EMBRACE_POWER", "amount": 1}],
            "relics": [],
            "draw_pile": [_card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost="1", desc="Gain 5 Block.")],
            "discard_pile": [],
        }
        enemy = _enemy("LOUSE_PROGENITOR_0", "Louse Progenitor", 96, intents=[{"type": "Defend"}])
        hand = [
            _card("POMMEL_STRIKE", "Pommel Strike+", ctype="Attack", cost="1", desc="Deal 14 damage. Draw 2 cards.", idx=0, target_type="AnyEnemy", is_upgraded=True),
            _card("HAVOC", "Havoc+", ctype="Skill", cost="0", desc="Play the top card of your Draw Pile and Exhaust it.", idx=1, is_upgraded=True),
        ]
        d = {}
        combat_engine.beam_search_best_turn_action(
            hand, 3, 0, player, [enemy],
            {"LOUSE_PROGENITOR_0": 0},
            lambda e: 0, lambda e: False, 0, 0,
            acceptable_chip=3, _out_details=d,
        )
        names = [s["name"] for s in d.get("best_plan_steps", [])]
        self.assertIn("Havoc+", names)

    def test_13_hand_select_yields_or_prefers_howl_from_beyond_on_exhaust(self):
        state = {
            "state_type": "hand_select",
            "battle": {"enemies": [_enemy("EXO_0", "Exoskeleton", 18)]},
            "player": {"hp": 38, "max_hp": 90, "block": 11, "energy": 0, "character": "IRONCLAD"},
            "hand_select": {
                "prompt": "Choose a card to Exhaust.",
                "mode": "simple_select",
                "min_select": 1,
                "max_select": 1,
                "cards": [
                    _card("SOOT", "Soot", ctype="Status", cost="0", desc="Unplayable.", idx=0, can_play=False),
                    _card("HOWL_FROM_BEYOND", "Howl from Beyond+", ctype="Attack", cost="3", desc="Deal 28 damage to ALL enemies. At the end of your turn, if this is in your Exhaust Pile, play it.", idx=1, target_type="AllEnemies", is_upgraded=True, can_play=False),
                ],
            },
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = SessionCache(cache_path=f"{tmpdir}/cache.json")
            res = event_engine.handle_hand_select(state, api_post_fn=lambda p: {"status": "ok"}, yield_for_agent=True, session_cache=cache)
            self.assertIsInstance(res, dict)
            self.assertEqual(res.get("yield_type"), "COMBAT_HAND_SELECT_DECISION")

            posted = []
            event_engine.handle_hand_select(
                state,
                api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
                yield_for_agent=False,
                session_cache=cache,
            )
            self.assertTrue(any(p.get("action") == "combat_select_card" and p.get("card_index") == 1 for p in posted))

    def test_14_ethereal_curse_deprioritized_below_status_and_low_value_cards(self):
        from sts2_auto.state import reset_run_history
        reset_run_history()
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = SessionCache(cache_path=f"{tmpdir}/cache.json")
            # 1. Exhaust: prefers Status (Soot) over Ascender's Bane, and Strike over Clumsy
            st_exh_status = {
                "state_type": "hand_select",
                "battle": {"enemies": [_enemy("EXO_0", "Exoskeleton", 18)]},
                "player": {"hp": 50, "max_hp": 90, "block": 0, "energy": 1, "character": "IRONCLAD"},
                "hand_select": {
                    "prompt": "Choose a card to Exhaust.",
                    "mode": "simple_select",
                    "min_select": 1,
                    "max_select": 1,
                    "cards": [
                        _card("ASCENDERS_BANE", "Ascender's Bane", ctype="Curse", cost="0", desc="Unplayable. Ethereal. Eternal.", idx=0, can_play=False),
                        _card("SOOT", "Soot", ctype="Status", cost="0", desc="Unplayable.", idx=1, can_play=False),
                    ],
                },
            }
            posted_1 = []
            event_engine.handle_hand_select(st_exh_status, api_post_fn=lambda p: (posted_1.append(p), {"status": "ok"})[1], yield_for_agent=False, session_cache=cache)
            self.assertTrue(any(p.get("action") == "combat_select_card" and p.get("card_index") == 1 for p in posted_1))

            st_exh_strike = {
                "state_type": "hand_select",
                "battle": {"enemies": [_enemy("EXO_0", "Exoskeleton", 18)]},
                "player": {"hp": 50, "max_hp": 90, "block": 0, "energy": 1, "character": "IRONCLAD"},
                "hand_select": {
                    "prompt": "Choose a card to Exhaust.",
                    "mode": "simple_select",
                    "min_select": 1,
                    "max_select": 1,
                    "cards": [
                        _card("CLUMSY", "Clumsy", ctype="Curse", cost="0", desc="Unplayable. Ethereal.", idx=0, can_play=False),
                        _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost="1", desc="Deal 6 damage.", idx=1, target_type="AnyEnemy"),
                    ],
                },
            }
            posted_2 = []
            event_engine.handle_hand_select(st_exh_strike, api_post_fn=lambda p: (posted_2.append(p), {"status": "ok"})[1], yield_for_agent=False, session_cache=cache)
            self.assertTrue(any(p.get("action") == "combat_select_card" and p.get("card_index") == 1 for p in posted_2))

            # 2. Multi-discard (e.g. Gambler's Brew): does NOT pick Ethereal Curse (Ascender's Bane)
            st_disc = {
                "state_type": "hand_select",
                "battle": {"enemies": [_enemy("EXO_0", "Exoskeleton", 18)]},
                "player": {"hp": 50, "max_hp": 90, "block": 0, "energy": 1, "character": "IRONCLAD"},
                "hand_select": {
                    "prompt": "Discard any number of cards.",
                    "mode": "simple_select",
                    "min_select": 0,
                    "max_select": 2,
                    "cards": [
                        _card("ASCENDERS_BANE", "Ascender's Bane", ctype="Curse", cost="0", desc="Unplayable. Ethereal. Eternal.", idx=0, can_play=False),
                        _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost="1", desc="Deal 6 damage.", idx=1, target_type="AnyEnemy"),
                    ],
                },
            }
            posted_3 = []
            event_engine.handle_hand_select(st_disc, api_post_fn=lambda p: (posted_3.append(p), {"status": "ok"})[1], yield_for_agent=False, session_cache=cache)
            picked_3 = [p.get("card_index") for p in posted_3 if p.get("action") == "combat_select_card"]
            self.assertEqual(picked_3, [1])

            # 3. Transform: prefers Strike over Ascender's Bane
            st_tr = {
                "state_type": "hand_select",
                "battle": {"enemies": [_enemy("EXO_0", "Exoskeleton", 18)]},
                "player": {"hp": 50, "max_hp": 90, "block": 0, "energy": 1, "character": "IRONCLAD"},
                "hand_select": {
                    "prompt": "Choose a card to Transform.",
                    "mode": "simple_select",
                    "min_select": 1,
                    "max_select": 1,
                    "cards": [
                        _card("ASCENDERS_BANE", "Ascender's Bane", ctype="Curse", cost="0", desc="Unplayable. Ethereal. Eternal.", idx=0, can_play=False),
                        _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost="1", desc="Deal 6 damage.", idx=1, target_type="AnyEnemy"),
                    ],
                },
            }
            posted_4 = []
            event_engine.handle_hand_select(st_tr, api_post_fn=lambda p: (posted_4.append(p), {"status": "ok"})[1], yield_for_agent=False, session_cache=cache)
            self.assertTrue(any(p.get("action") == "combat_select_card" and p.get("card_index") == 1 for p in posted_4))


if __name__ == "__main__":
    unittest.main()

import os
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

    def test_15_fight_me_does_not_apply_own_strength_before_damage(self):
        # F30 R7 regression: 28 HP enemy, Fight Me! deals 13x2=26 (NOT 16x2=32 lethal!)
        player = {"hp": 50, "max_hp": 90, "block": 0, "energy": 2, "stars": 0, "character": "IRONCLAD", "statuses": [], "relics": []}
        enemy = _enemy("MYTE_0", "Myte", 28, intents=[{"type": "Attack", "label": "5"}])
        hand = [
            _card("FIGHT_ME", "Fight Me!", ctype="Attack", cost="2", desc="Deal 13 damage twice. Gain 3 Strength. The enemy gains 1 Strength.", idx=0, target_type="AnyEnemy"),
        ]
        adv = combat_engine.build_combat_advisor({"battle": {"round": 7, "enemies": [enemy]}, "player": dict(player, hand=hand)})
        self.assertFalse(adv["has_guaranteed_lethal"])

    def test_16_evil_eye_doubles_after_havoc_and_live_exhaust_telemetry(self):
        # F44 R6 regression: Havoc+ (0E) before Evil Eye (8->16 Block) blocks 22 incoming with 7 starting Block (0 dmg)
        player = {"hp": 91, "max_hp": 97, "block": 7, "energy": 2, "stars": 0, "character": "IRONCLAD", "statuses": [], "relics": []}
        enemy = _enemy("AXEBOT_0", "Axebot", 76, intents=[{"type": "Attack", "label": "22"}])
        hand = [
            _card("EVIL_EYE", "Evil Eye", ctype="Skill", cost="1", desc="Gain 8 Block. Gain another 8 Block if you have Exhausted a card this turn.", idx=0),
            _card("HAVOC", "Havoc+", ctype="Skill", cost="0", desc="Play the top card of your Draw Pile and Exhaust it.", idx=1, is_upgraded=True),
        ]
        adv = combat_engine.build_combat_advisor({"battle": {"round": 6, "enemies": [enemy]}, "player": dict(player, hand=hand)})
        names = [s["name"] for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(names[:2], ["Havoc+", "Evil Eye"])
        self.assertEqual(adv["est_unblocked"], 0)

        # Mid-turn interrupt telemetry: attacks_played_this_turn=1 disables RIPPLE_BASIN
        player_after_atk = {
            "hp": 50, "max_hp": 90, "block": 0, "energy": 0, "stars": 0,
            "character": "IRONCLAD", "statuses": [], "relics": [{"id": "RIPPLE_BASIN"}],
            "attacks_played_this_turn": 1,
        }
        adv_no_rb = combat_engine.build_combat_advisor({
            "battle": {"round": 2, "enemies": [_enemy("E_0", "Enemy", 30, intents=[{"type": "Attack", "label": "10"}])]},
            "player": dict(player_after_atk, hand=[]),
        })
        self.assertEqual(adv_no_rb["est_unblocked"], 10)

        # Howl from Beyond in exhaust_pile cancels RIPPLE_BASIN at EOT
        player_howl_exh = {
            "hp": 50, "max_hp": 90, "block": 0, "energy": 0, "stars": 0,
            "character": "IRONCLAD", "statuses": [], "relics": [{"id": "RIPPLE_BASIN"}],
            "exhaust_pile": [_card("HOWL_FROM_BEYOND", "Howl from Beyond+", ctype="Attack", cost="3", desc="Deal 25 damage to ALL enemies. At the end of your turn, if this is in your Exhaust Pile, play it.", is_upgraded=True)],
        }
        self.assertEqual(combat_engine.compute_eot_auto_block(player_howl_exh, attacks_played=0), 0)

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_17_dominate_orders_after_vulnerable_and_avoids_artifact(self):
        # F31 R1: Bash before Dominate gives +3 Str instead of +1 Str
        player = {"hp": 70, "max_hp": 90, "block": 0, "energy": 3, "stars": 0, "character": "IRONCLAD", "statuses": [], "relics": []}
        enemy = _enemy("HUNTER_0", "Hunter Killer", 120, intents=[{"type": "Attack", "label": "0"}])
        hand = [
            _card("DOMINATE", "Dominate", ctype="Skill", cost="1", desc="Apply 1 Vulnerable. Gain 1 Strength for each Vulnerable on the enemy. Exhaust.", idx=0, target_type="AnyEnemy"),
            _card("BASH", "Bash", ctype="Attack", cost="2", desc="Deal 9 damage. Apply 2 Vulnerable.", idx=1, target_type="AnyEnemy"),
        ]
        adv = combat_engine.build_combat_advisor({"battle": {"round": 1, "enemies": [enemy]}, "player": dict(player, hand=hand)})
        names = [s["name"] for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(names[:2], ["Bash", "Dominate"])

        # F48 R1: Do NOT waste Dominate+ into Artifact=2 when enemy has 0 Vulnerable
        boss = _enemy(
            "AEONGLASS_0", "Aeonglass", 535,
            intents=[{"type": "Attack", "label": "10"}],
            statuses=[{"id": "ARTIFACT_POWER", "amount": 2}],
        )
        hand_art = [
            _card("DOMINATE", "Dominate+", ctype="Skill", cost="1", desc="Apply 2 Vulnerable. Gain 1 Strength for each Vulnerable on the enemy. Exhaust.", idx=0, target_type="AnyEnemy", is_upgraded=True),
            _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost="1", desc="Gain 5 Block.", idx=1),
        ]
        adv_art = combat_engine.build_combat_advisor({"battle": {"round": 1, "enemies": [boss]}, "player": dict(player, energy=1, hand=hand_art)})
        names_art = [s["name"] for s in adv_art["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertNotIn("Dominate+", names_art)

    def test_18_tender_warning_reports_per_card_penalty_of_1(self):
        player = {
            "hp": 60, "max_hp": 90, "block": 0, "energy": 3, "stars": 0,
            "character": "IRONCLAD", "statuses": [{"id": "TENDER_POWER", "amount": 4}], "relics": [],
        }
        enemy = _enemy("HUNTER_0", "Hunter Killer", 100, intents=[{"type": "Attack", "label": "10"}])
        adv = combat_engine.build_combat_advisor({"battle": {"round": 3, "enemies": [enemy]}, "player": dict(player, hand=[])})
        tender_warns = [w for w in adv["warnings"] if "Tender:" in w]
        self.assertEqual(len(tender_warns), 1)
        self.assertIn("by 1", tender_warns[0])
        self.assertIn("-4", tender_warns[0])

    def test_19_random_enemy_multihit_not_false_lethal_with_multiple_enemies(self):
        # F46 R5 regression: Guardbot + Stabbot + Fabricator(31 HP); Thunderclap(7) + Pommel(18) leaves 6 HP -> Sword Boomerang (9x3) is NOT guaranteed lethal
        player = {"hp": 56, "max_hp": 97, "block": 7, "energy": 3, "stars": 0, "character": "IRONCLAD", "statuses": [{"id": "STRENGTH_POWER", "amount": 3}], "relics": []}
        enemies = [
            _enemy("GUARDBOT_0", "Guardbot", 19, intents=[{"type": "Defend"}], statuses=[{"id": "MINION_POWER", "amount": 1}]),
            _enemy("STABBOT_0", "Stabbot", 24, intents=[{"type": "Attack", "label": "12"}], statuses=[{"id": "MINION_POWER", "amount": 1}]),
            _enemy("FABRICATOR_0", "Fabricator", 31, intents=[{"type": "Summon"}]),
        ]
        enemies[0]["combat_id"] = "2"
        enemies[1]["combat_id"] = "3"
        enemies[2]["combat_id"] = "1"
        hand = [
            _card("THUNDERCLAP", "Thunderclap", ctype="Attack", cost="1", desc="Deal 7 damage and apply 1 Vulnerable to ALL enemies.", idx=0, target_type="AllEnemies"),
            _card("POMMEL_STRIKE", "Pommel Strike", ctype="Attack", cost="1", desc="Deal 12 damage. Draw 1 card.", idx=1, target_type="AnyEnemy"),
            _card("SWORD_BOOMERANG", "Sword Boomerang", ctype="Attack", cost="1", desc="Deal 6 damage to a random enemy 3 times.", idx=2, target_type="RandomEnemy"),
        ]
        adv = combat_engine.build_combat_advisor({"battle": {"round": 5, "enemies": enemies}, "player": dict(player, hand=hand)})
        self.assertFalse(adv["has_guaranteed_lethal"])

    def test_20_thrash_lethal_recognized_and_removes_sole_exhausted_attack(self):
        # F44 R8 regression: Thrash alone deals 37x2=74 >= 67 (63 HP + 4 Block) -> guaranteed lethal, no Bloodletting+ wasted
        player = {"hp": 91, "max_hp": 97, "block": 7, "energy": 1, "stars": 0, "character": "IRONCLAD", "statuses": [], "relics": []}
        enemy = _enemy("AXEBOT_0", "Axebot", 63, block=4, intents=[{"type": "Attack", "label": "26"}], statuses=[{"id": "VULNERABLE_POWER", "amount": 1}])
        hand = [
            _card("BLOODLETTING", "Bloodletting+", ctype="Skill", cost="0", desc="Lose 3 HP. Gain [ironclad_energy_icon.png][ironclad_energy_icon.png][ironclad_energy_icon.png].", idx=0, is_upgraded=True),
            _card("THRASH", "Thrash", ctype="Attack", cost="1", desc="Deal 25 damage twice. Exhaust a random Attack in your Hand and add its damage to this card.", idx=1, target_type="AnyEnemy"),
        ]
        adv = combat_engine.build_combat_advisor({"battle": {"round": 8, "enemies": [enemy]}, "player": dict(player, hand=hand)})
        self.assertTrue(adv["has_guaranteed_lethal"])
        names = [s["name"] for s in adv["lethal_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(names, ["Thrash"])

        # F48 R6 regression: Advisor must NOT recommend playing Howl from Beyond+ AFTER Thrash exhausts it
        boss = _enemy("AEONGLASS_0", "Aeonglass", 427, intents=[{"type": "Buff"}])
        hand_2 = [
            _card("BLOODLETTING", "Bloodletting+", ctype="Skill", cost="0", desc="Lose 3 HP. Gain [ironclad_energy_icon.png][ironclad_energy_icon.png][ironclad_energy_icon.png].", idx=0, is_upgraded=True),
            _card("HOWL_FROM_BEYOND", "Howl from Beyond+", ctype="Attack", cost="3", desc="Deal 37 damage to ALL enemies. At the end of your turn, if this is in your Exhaust Pile, play it.", idx=1, target_type="AllEnemies", is_upgraded=True),
            _card("THRASH", "Thrash", ctype="Attack", cost="1", desc="Deal 42 damage twice. Exhaust a random Attack in your Hand and add its damage to this card.", idx=2, target_type="AnyEnemy"),
        ]
        adv_2 = combat_engine.build_combat_advisor({"battle": {"round": 6, "enemies": [boss]}, "player": dict(player, energy=2, hand=hand_2)})
        seq_2 = [s["name"] for s in adv_2["recommended_sequence"] if s.get("action") == "play_card"]
        if "Thrash" in seq_2 and "Howl from Beyond+" in seq_2:
            self.assertLess(seq_2.index("Howl from Beyond+"), seq_2.index("Thrash"))

    def test_21_expect_a_fight_discounts_hand_attacks(self):
        # F39 R5 regression: 5E -> Expect a Fight+ (3E, +20 Block) makes Fight Me! (1E) and Pommel Strike (0E) both playable
        player = {"hp": 68, "max_hp": 90, "block": 18, "energy": 5, "stars": 0, "character": "IRONCLAD", "statuses": [], "relics": []}
        enemy = _enemy("DEVOTED_SCULPTOR_0", "Devoted Sculptor", 126, intents=[{"type": "Attack", "label": "43"}], statuses=[{"id": "VULNERABLE_POWER", "amount": 2}])
        hand = [
            _card("EXPECT_A_FIGHT", "Expect a Fight+", ctype="Skill", cost="3", desc="Gain 20 Block. Attacks in your Hand cost 1 less [ironclad_energy_icon.png] until played.", idx=0, is_upgraded=True),
            _card("FIGHT_ME", "Fight Me!", ctype="Attack", cost="2", desc="Deal 13 damage twice. Gain 3 Strength. The enemy gains 1 Strength.", idx=1, target_type="AnyEnemy"),
            _card("POMMEL_STRIKE", "Pommel Strike", ctype="Attack", cost="1", desc="Deal 17 damage. Draw 1 card.", idx=2, target_type="AnyEnemy"),
        ]
        adv = combat_engine.build_combat_advisor({"battle": {"round": 5, "enemies": [enemy]}, "player": dict(player, hand=hand)})
        names = [s["name"] for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("Expect a Fight+", names)
        self.assertIn("Pommel Strike", names)
        self.assertIn("Fight Me!", names)

    def test_22_armaments_not_scaled_when_hand_already_upgraded(self):
        card_arm = _card("ARMAMENTS", "Armaments+", ctype="Skill", cost="1", desc="Gain 5 Block. Upgrade ALL cards in your Hand.", idx=0, is_upgraded=True)
        hand_all_upg = [
            card_arm,
            _card("SHRUG_IT_OFF", "Shrug It Off+", ctype="Skill", cost="1", desc="Gain 11 Block. Draw 1 card.", idx=1, is_upgraded=True),
            _card("SECOND_WIND", "Second Wind+", ctype="Skill", cost="1", desc="Exhaust all non-Attack cards in your Hand. Gain 7 Block for each card Exhausted.", idx=2, is_upgraded=True),
        ]
        self.assertFalse(combat_engine.is_scaling_or_engine_skill(card_arm, hand=hand_all_upg, energy=1))

    def test_23_burning_pact_exhaust_keeps_upgraded_bash_over_thunderclap(self):
        from sts2_auto.state import reset_run_history
        reset_run_history()
        with tempfile.TemporaryDirectory() as td:
            cache = SessionCache(f"{td}/cache.json")
            st = {
                "state_type": "hand_select",
                "battle": {"enemies": [_enemy("DEVOTED_SCULPTOR_0", "Devoted Sculptor", 127)]},
                "player": {"hp": 79, "max_hp": 90, "block": 22, "energy": 0, "character": "IRONCLAD"},
                "hand_select": {
                    "prompt": "Choose a card to Exhaust.",
                    "mode": "simple_select",
                    "min_select": 1,
                    "max_select": 1,
                    "cards": [
                        _card("BASH", "Bash+", ctype="Attack", cost="2", desc="Deal 18 damage. Apply 3 Vulnerable.", idx=0, target_type="AnyEnemy", is_upgraded=True),
                        _card("THUNDERCLAP", "Thunderclap", ctype="Attack", cost="1", desc="Deal 12 damage and apply 1 Vulnerable to ALL enemies.", idx=1, target_type="AllEnemies"),
                    ],
                },
            }
            posted = []
            event_engine.handle_hand_select(st, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1], yield_for_agent=False, session_cache=cache)
            self.assertTrue(any(p.get("action") == "combat_select_card" and p.get("card_index") == 1 for p in posted))

    def test_24_bloodletting_not_wasted_when_energy_already_covers_hand(self):
        player = {"hp": 88, "max_hp": 97, "block": 13, "energy": 1, "stars": 0, "character": "IRONCLAD", "statuses": [], "relics": []}
        enemy = _enemy("FAB_0", "Fabricator", 155, intents=[{"type": "Summon"}])
        hand = [
            _card("BLOODLETTING", "Bloodletting+", ctype="Skill", cost="0", desc="Lose 3 HP. Gain [ironclad_energy_icon.png][ironclad_energy_icon.png][ironclad_energy_icon.png].", idx=0, is_upgraded=True),
            _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost="1", desc="Gain 5 Block.", idx=1),
        ]
        adv = combat_engine.build_combat_advisor({"battle": {"round": 1, "enemies": [enemy]}, "player": dict(player, hand=hand)})
        names = [s["name"] for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertNotIn("Bloodletting+", names)


if __name__ == "__main__":
    unittest.main()

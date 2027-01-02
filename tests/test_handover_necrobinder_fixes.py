"""Regression tests for the 16 [非熔断] bugs collected during the Necrobinder A10 run (v0.115.0, Seed E7T6S879S4TS)."""

import os
import unittest
from unittest.mock import MagicMock, patch

from sts2_auto.core import combat_engine as ce
from sts2_auto.core import event_engine as ee
from sts2_auto.core import monster_engine as me
from sts2_auto.core.turn_planner import CombatSequenceExecutor


def _card(cid, name, cost=1, ctype="Skill", desc="", idx=0, upgraded=False, target_type="Self", can_play=True, keywords=None):
    c = {
        "index": idx,
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": str(cost),
        "can_play": can_play,
        "is_upgraded": upgraded,
        "target_type": target_type,
        "description": desc,
    }
    if keywords is not None:
        c["keywords"] = keywords
    return c


def _player(hand, energy=3, hp=40, max_hp=80, block=0, osty_hp=0, statuses=None, relics=None, discard_pile=None, draw_pile=None, attacks_played=0):
    p = {
        "hp": hp,
        "max_hp": max_hp,
        "block": block,
        "energy": energy,
        "stars": 0,
        "pets": ([{"name": "Osty", "alive": True, "hp": osty_hp, "block": 0}] if osty_hp > 0 else []),
        "relics": list(relics or []),
        "statuses": list(statuses or []),
        "hand": hand,
        "attacks_played_this_turn": attacks_played,
    }
    if discard_pile is not None:
        p["discard_pile"] = list(discard_pile)
    if draw_pile is not None:
        p["draw_pile"] = list(draw_pile)
    return p


def _enemy(eid, name, hp, max_hp=None, dmg=0, hits=1, block=0, statuses=None, forecast_dmg=None):
    intents = []
    if dmg > 0:
        label = f"{dmg}x{hits} ({dmg * hits})" if hits > 1 else str(dmg)
        intents.append({"type": "Attack", "label": label})
    else:
        intents.append({"type": "Buff"})
    e = {
        "id": eid,
        "entity_id": eid,
        "name": name,
        "hp": hp,
        "max_hp": max_hp if max_hp is not None else hp,
        "block": block,
        "intents": intents,
        "statuses": list(statuses or []),
    }
    if forecast_dmg is not None:
        e["next_turn_forecast"] = {
            "expected_damage": float(forecast_dmg),
            "max_damage": int(forecast_dmg),
            "attack_prob": 1.0 if forecast_dmg > 0 else 0.0,
            "moves": [{"move_id": "NEXT", "prob": 1.0, "total_damage": int(forecast_dmg)}],
        }
    return e


def _adv(hand, player, enemies, round_num=1):
    return ce.build_combat_advisor({
        "battle": {"round": round_num, "enemies": enemies, "is_play_phase": True},
        "player": player,
    })


class TestHandoverNecrobinderFixes(unittest.TestCase):
    def test_01_chip_targets_higher_next_turn_threat(self):
        hand = [
            _card("DEFEND", "Defend", cost=1, desc="Gain 5 Block.", idx=0),
            _card("STRIKE", "Strike", cost=1, ctype="Attack", desc="Deal 6 damage.", idx=1, target_type="AnyEnemy"),
            _card("STRIKE", "Strike", cost=1, ctype="Attack", desc="Deal 6 damage.", idx=2, target_type="AnyEnemy"),
        ]
        p = _player(hand, energy=3, hp=33, max_hp=66, osty_hp=1)
        enemies = [
            _enemy("TOADPOLE_0", "Toadpole", hp=22, dmg=0, forecast_dmg=12),
            _enemy("TOADPOLE_1", "Toadpole", hp=23, dmg=8, forecast_dmg=0),
        ]
        adv = _adv(hand, p, enemies, round_num=1)
        atk_targets = [s["target_id"] for s in adv["recommended_sequence"] if s.get("card_id") == "STRIKE"]
        self.assertEqual(atk_targets, ["TOADPOLE_0", "TOADPOLE_0"])

    def test_02_03_post_hit_osty_preservation_and_defend_plus(self):
        # F3 R4: spend leftover Defends to protect Osty from incoming 8 damage
        hand_r4 = [
            _card("BODYGUARD", "Bodyguard", cost=1, desc="Summon 5.", idx=0),
            _card("DEFEND", "Defend", cost=1, desc="Gain 5 Block.", idx=1),
            _card("DEFEND", "Defend", cost=1, desc="Gain 5 Block.", idx=2),
            _card("UNLEASH", "Unleash", cost=1, ctype="Attack", desc="Osty deals 14 damage.", idx=3, target_type="AnyEnemy"),
        ]
        p_r4 = _player(hand_r4, energy=4, hp=31, max_hp=66, osty_hp=8)
        e_r4 = [_enemy("TOADPOLE_1", "Toadpole", hp=23, dmg=8)]
        adv_r4 = _adv(hand_r4, p_r4, e_r4, round_num=4)
        played_r4 = [s.get("card_id") for s in adv_r4["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played_r4.count("DEFEND"), 2)

        # F7 R1: prefer Defend+ (8 block, saves Osty) over Defend (5 block, loses Osty)
        hand_f7 = [
            _card("DEFEND", "Defend", cost=1, desc="Gain 5 Block.", idx=0),
            _card("DEFEND", "Defend+", cost=1, desc="Gain 8 Block.", idx=1, upgraded=True),
            _card("STRIKE", "Strike", cost=1, ctype="Attack", desc="Deal 6 damage.", idx=2, target_type="AnyEnemy"),
            _card("STRIKE", "Strike", cost=1, ctype="Attack", desc="Deal 6 damage.", idx=3, target_type="AnyEnemy"),
        ]
        p_f7 = _player(hand_f7, energy=3, hp=31, max_hp=66, osty_hp=1)
        e_f7 = [
            _enemy("CORPSE_SLUG_0", "Corpse Slug", hp=29, dmg=0),
            _enemy("CORPSE_SLUG_1", "Corpse Slug", hp=28, dmg=3, hits=2),
        ]
        adv_f7 = _adv(hand_f7, p_f7, e_f7, round_num=1)
        played_names = [s.get("name") for s in adv_f7["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("Defend+", played_names)
        self.assertNotIn("Defend", played_names)

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_04_07_10_12_danse_macabre_not_treated_as_afterimage(self):
        dm_desc = "Whenever you play a card that costs [necrobinder_energy_icon.png][necrobinder_energy_icon.png] or more, gain 4 Block."
        dmp_desc = "Whenever you play a card that costs [necrobinder_energy_icon.png][necrobinder_energy_icon.png] or more, gain 6 Block."

        # F11 R1: Danse Macabre + Grave Warden + Strike does NOT give 0 unblocked vs 16
        h11 = [
            _card("GRAVE_WARDEN", "Grave Warden", cost=1, desc="Gain 8 Block. Add a Soul into your Draw Pile.", idx=0),
            _card("DANSE_MACABRE", "Danse Macabre", cost=1, ctype="Power", desc=dm_desc, idx=1),
            _card("STRIKE", "Strike", cost=1, ctype="Attack", desc="Deal 6 damage.", idx=2, target_type="AnyEnemy"),
            _card("DEFEND", "Defend", cost=1, desc="Gain 5 Block.", idx=3),
        ]
        p11 = _player(h11, energy=3, hp=31, max_hp=66, osty_hp=1)
        e11 = [
            _enemy("TWO_TAILED_RAT_0", "Rat", hp=19, dmg=0),
            _enemy("TWO_TAILED_RAT_1", "Rat", hp=22, dmg=9),
            _enemy("TWO_TAILED_RAT_2", "Rat", hp=21, dmg=7),
        ]
        adv11 = _adv(h11, p11, e11, round_num=1)
        self.assertEqual(adv11["est_unblocked"], 2)

        # F15 R2: Danse Macabre + Severance+ (2) + Catastrophe (2) + Osty 2 = 10 vs 16 -> 6 unblocked
        h15 = [
            _card("UNLEASH", "Unleash+", cost=1, ctype="Attack", desc="Osty deals 11 damage.", idx=0, upgraded=True, target_type="AnyEnemy"),
            _card("SEVERANCE", "Severance+", cost=2, ctype="Attack", desc="Deal 18 damage. Add a Soul into your Draw Pile, Hand, and Discard Pile.", idx=1, upgraded=True, target_type="AnyEnemy"),
            _card("CATASTROPHE", "Catastrophe", cost=2, desc="Play 2 random cards from your Draw Pile.", idx=2),
            _card("DANSE_MACABRE", "Danse Macabre", cost=1, ctype="Power", desc=dm_desc, idx=3),
        ]
        p15 = _player(h15, energy=5, hp=43, max_hp=66, osty_hp=2)
        e15 = [_enemy("SKULKING_COLONY_0", "Skulking Colony", hp=80, dmg=16, statuses=[{"id": "HARDENED_SHELL_POWER", "amount": 20}])]
        adv15 = _adv(h15, p15, e15, round_num=2)
        self.assertEqual(adv15["est_unblocked"], 6)

        # F35 R5: Danse Macabre+ + Delay+ (13+6) + Osty 1 = 20 vs 25 -> 5 unblocked
        h35 = [
            _card("DANSE_MACABRE", "Danse Macabre+", cost=1, ctype="Power", desc=dmp_desc, idx=0, upgraded=True),
            _card("DELAY", "Delay+", cost=2, desc="Gain 13 Block. Next turn, gain 2 Energy.", idx=1, upgraded=True),
            _card("DEFEND", "Defend", cost=1, desc="Gain 5 Block.", idx=2),
        ]
        p35 = _player(h35, energy=3, hp=36, max_hp=66, osty_hp=1)
        e35 = [_enemy("TURRET_OPERATOR_0", "Turret Operator", hp=26, dmg=5, hits=5, block=25)]
        adv35 = _adv(h35, p35, e35, round_num=5)
        self.assertEqual(adv35["est_unblocked"], 5)

        # F39 R2: Danse Macabre+ + 0-cost Defend (3 blk) + 10 blk + 7 Osty = 20 vs 31 -> 11 unblocked
        h39 = [
            _card("DEFEND", "Defend", cost=0, desc="Gain 3 Block.", idx=0),
            _card("DANSE_MACABRE", "Danse Macabre+", cost=1, ctype="Power", desc=dmp_desc, idx=1, upgraded=True),
        ]
        p39 = _player(h39, energy=1, hp=35, max_hp=81, block=10, osty_hp=7, statuses=[{"id": "DEXTERITY_POWER", "amount": -2}])
        e39 = [
            _enemy("THE_LOST_0", "The Lost", hp=95, dmg=7, hits=2),
            _enemy("THE_FORGOTTEN_0", "The Forgotten", hp=111, dmg=17, block=8),
        ]
        adv39 = _adv(h39, p39, e39, round_num=2)
        self.assertEqual(adv39["est_unblocked"], 11)

    def test_05_06_kill_target_assignment_minimizes_overkill(self):
        # F11 R3: Reap+ (33) kills 22 HP rat instead of 21 HP rat
        h5 = [
            _card("REAP", "Reap+", cost=3, ctype="Attack", desc="Retain. Deal 33 damage.", idx=0, upgraded=True, target_type="AnyEnemy"),
            _card("BODYGUARD", "Bodyguard", cost=1, desc="Summon 5.", idx=1),
            _card("DEFILE", "Defile", cost=1, ctype="Attack", desc="Ethereal. Deal 13 damage.", idx=2, target_type="AnyEnemy"),
            _card("DEFEND", "Defend", cost=1, desc="Gain 3 Block.", idx=3),
            _card("SOUL", "Soul", cost=0, desc="Draw 2 cards. Exhaust.", idx=4),
        ]
        p5 = _player(h5, energy=5, hp=29, max_hp=66, osty_hp=2, statuses=[{"id": "DANSE_MACABRE_POWER", "amount": 4}, {"id": "FRAIL_POWER", "amount": 2}])
        e5 = [
            _enemy("TWO_TAILED_RAT_0", "Rat", hp=12, max_hp=19, dmg=0),
            _enemy("TWO_TAILED_RAT_1", "Rat", hp=22, max_hp=22, dmg=9),
            _enemy("TWO_TAILED_RAT_2", "Rat", hp=21, max_hp=21, dmg=9),
        ]
        adv5 = _adv(h5, p5, e5, round_num=3)
        reap_tgt = next(s["target_id"] for s in adv5["recommended_sequence"] if s.get("card_id") == "REAP")
        self.assertEqual(reap_tgt, "TWO_TAILED_RAT_1")

        # F12 R7: Reap+ (33) kills 31 HP attacking Gardener, Unleash hits 22 HP Gardener
        h7 = [
            _card("UNLEASH", "Unleash", cost=1, ctype="Attack", desc="Osty deals 14 damage.", idx=0, target_type="AnyEnemy"),
            _card("BODYGUARD", "Bodyguard", cost=1, desc="Summon 5.", idx=1),
            _card("DEFEND", "Defend", cost=1, desc="Gain 5 Block.", idx=2),
            _card("REAP", "Reap+", cost=3, ctype="Attack", desc="Retain. Deal 33 damage.", idx=3, upgraded=True, target_type="AnyEnemy"),
            _card("DEFEND", "Defend", cost=1, desc="Gain 5 Block.", idx=4),
        ]
        p7 = _player(h7, energy=5, hp=24, max_hp=66, osty_hp=8, statuses=[{"id": "DANSE_MACABRE_POWER", "amount": 4}])
        e7 = [
            _enemy("PHANTASMAL_GARDENER_1", "Phantasmal Gardener", hp=31, max_hp=31, dmg=4, hits=3, statuses=[{"id": "SKITTISH_POWER", "amount": 7}, {"id": "STRENGTH_POWER", "amount": 3}]),
            _enemy("PHANTASMAL_GARDENER_2", "Phantasmal Gardener", hp=22, max_hp=28, dmg=0, statuses=[{"id": "SKITTISH_POWER", "amount": 7}, {"id": "STRENGTH_POWER", "amount": 3}]),
        ]
        adv7 = _adv(h7, p7, e7, round_num=7)
        reap_t = next(s["target_id"] for s in adv7["recommended_sequence"] if s.get("card_id") == "REAP")
        unleash_t = next(s["target_id"] for s in adv7["recommended_sequence"] if s.get("card_id") == "UNLEASH")
        self.assertEqual(reap_t, "PHANTASMAL_GARDENER_1")
        self.assertEqual(unleash_t, "PHANTASMAL_GARDENER_2")

    def test_08_discard_pile_choice_flags_and_dredge_multi_select(self):
        cands = [
            _card("STRIKE", "Strike", cost=1, ctype="Attack", idx=0),
            _card("DEFEND", "Defend", cost=1, ctype="Skill", idx=1),
            _card("REAP", "Reap+", cost=3, ctype="Attack", idx=2, upgraded=True),
        ]
        enemy = _enemy("TEST_0", "Enemy", hp=100, dmg=0)
        # Dredge+ prompt without the words "discard pile"
        dredge_state = {
            "state_type": "card_select",
            "in_combat": True,
            "battle": {"round": 3, "is_play_phase": True, "enemies": [enemy]},
            "player": _player([], energy=1, discard_pile=cands),
            "card_select": {
                "screen_type": "simple_select",
                "prompt": "Choose 3 cards to put into your Hand",
                "cards": cands,
                "target_count": 1,
            },
        }
        res_dredge = ee.handle_card_select(dredge_state, api_post_fn=lambda p: {"status": "ok"}, yield_for_agent=True)
        self.assertEqual(res_dredge["yield_type"], "COMBAT_CARD_SELECT_DECISION")
        self.assertEqual(res_dredge["target_count"], 3)

        # Graveblast prompt ("put back in your Hand") must NOT report is_from_draw_pile=True
        gb_state = dict(
            dredge_state,
            card_select={
                "screen_type": "simple_select",
                "prompt": "Choose a card to put back in your Hand.",
                "cards": cands[:2],
                "target_count": 1,
            },
        )
        res_gb = ee.handle_card_select(gb_state, api_post_fn=lambda p: {"status": "ok"}, yield_for_agent=True)
        self.assertEqual(res_gb["yield_type"], "COMBAT_GENERATED_CARD_CHOICE")
        self.assertFalse(bool(res_gb.get("is_from_draw_pile")))

        # Curse of Knowledge must NOT report is_from_draw_pile=True
        curse_cands = [
            _card("DISINTEGRATION", "Disintegration", cost=0, ctype="Curse", desc="Take 6 damage at end of turn.", idx=0),
            _card("MIND_ROT", "Mind Rot", cost=0, ctype="Curse", desc="Draw 1 fewer card.", idx=1),
        ]
        kd_state = dict(
            dredge_state,
            card_select={
                "screen_type": "simple_select",
                "prompt": "Choose a card.",
                "cards": curse_cands,
                "target_count": 1,
            },
        )
        res_kd = ee.handle_card_select(kd_state, api_post_fn=lambda p: {"status": "ok"}, yield_for_agent=True)
        self.assertEqual(res_kd["yield_type"], "COMBAT_GENERATED_CARD_CHOICE")
        self.assertFalse(bool(res_kd.get("is_from_draw_pile")))

    def test_09_make_it_so_does_not_trigger_new_card_info(self):
        mis = _card("MAKE_IT_SO", "Make It So+", cost=0, ctype="Attack", desc="Deal 9 damage. Every 3 Skills you play in a turn, put this into your Hand.", idx=0, upgraded=True, target_type="AnyEnemy")
        strike = _card("STRIKE", "Strike", cost=1, ctype="Attack", desc="Deal 6 damage.", idx=1, target_type="AnyEnemy")
        enemy = _enemy("EN_0", "Enemy", hp=50, dmg=0)
        state = {
            "state_type": "monster",
            "run": {"act": 3, "floor": 40},
            "battle": {"round": 1, "is_play_phase": True, "in_card_play": False, "enemies": [enemy]},
            "player": _player([mis, strike], energy=1),
        }
        cache = MagicMock()
        stored = {}
        def set_dec(k, sub, val): stored[(k, sub)] = val
        def get_dec(k, sub): return stored.get((k, sub))
        def consume_dec(k, sub): return stored.pop((k, sub), None)
        cache.set_combat_decision.side_effect = set_dec
        cache.get_combat_decision.side_effect = get_dec
        cache.consume_combat_decision.side_effect = consume_dec

        executor = CombatSequenceExecutor()
        stored[("combat_turn_plan", "active")] = {
            "round": 1,
            "steps": [
                {"action": "play_card", "card_id": "MAKE_IT_SO", "upgraded": True, "target_id": "EN_0"},
                {"action": "play_card", "card_id": "STRIKE", "upgraded": False, "target_id": "EN_0"},
            ],
        }
        res1 = executor.execute_step(state, api_post_fn=lambda p: {"status": "ok"}, session_cache=cache)
        self.assertEqual(res1["kind"], "STEP")
        snap = stored[("combat_turn_plan", "active")]["expected_snapshot"]
        self.assertFalse(snap["step_triggers_new_info"])

    def test_11_dredge_held_on_empty_discard_pile(self):
        hand = [
            _card("DREDGE", "Dredge+", cost=1, desc="Retain. Put 3 cards from your Discard Pile into your Hand. Exhaust.", idx=0, upgraded=True, keywords=[{"name": "Retain"}, {"name": "Exhaust"}]),
            _card("DANSE_MACABRE", "Danse Macabre+", cost=1, ctype="Power", desc="Whenever you play a card that costs [necrobinder_energy_icon.png][necrobinder_energy_icon.png] or more, gain 6 Block.", idx=1, upgraded=True),
        ]
        p = _player(hand, energy=3, hp=36, max_hp=66, discard_pile=[])
        e = [_enemy("DEVOTED_SCULPTOR_0", "Devoted Sculptor", hp=172, dmg=0)]
        adv = _adv(hand, p, e, round_num=1)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertNotIn("DREDGE", played)

    def test_13_lethality_prefers_heavy_attack_before_fetch(self):
        # Osty attacks (FETCH) DO benefit from and consume LETHALITY (only player Str/Vigor/Weak are excluded),
        # so REAP must be played before FETCH to get +50% on 33 instead of 3.
        hand = [
            _card("REAP", "Reap+", cost=3, ctype="Attack", desc="Retain. Deal 33 damage.", idx=0, upgraded=True, target_type="AnyEnemy"),
            _card("FETCH", "Fetch", cost=0, ctype="Attack", desc="Osty deals 3 damage. If this is the first time this card has been played this turn, draw 1 card.", idx=1, target_type="AnyEnemy"),
        ]
        p = _player(hand, energy=3, hp=31, max_hp=76, block=6, osty_hp=1, statuses=[{"id": "LETHALITY_POWER", "amount": 50}], attacks_played=0)
        e = [_enemy("FLAIL_KNIGHT_0", "Flail Knight", hp=66, dmg=20)]
        adv = _adv(hand, p, e, round_num=5)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played[0], "REAP")

    def test_14_snap_skipped_when_only_curse_remains(self):
        hand = [
            _card("SNAP", "Snap+", cost=1, ctype="Attack", desc="Osty deals 10 damage. Add Retain to a card in your Hand.", idx=0, upgraded=True, target_type="AnyEnemy"),
            _card("GREED", "Greed", cost=0, ctype="Curse", desc="Unplayable. Eternal.", idx=1, can_play=False),
        ]
        p = _player(hand, energy=3, hp=58, max_hp=81, block=14, osty_hp=1)
        e = [_enemy("AEONGLASS_0", "Aeonglass", hp=518, max_hp=535, dmg=26)]
        adv = _adv(hand, p, e, round_num=1)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertNotIn("SNAP", played)

    def test_15_eradicate_skipped_into_intangible(self):
        hand = [
            _card("ERADICATE", "Eradicate+", cost="X", ctype="Attack", desc="Retain. Deal 13 damage X times.", idx=0, upgraded=True, target_type="AnyEnemy", keywords=[{"name": "Retain"}]),
            _card("DEFEND", "Defend+", cost=1, desc="Gain 8 Block.", idx=1, upgraded=True),
        ]
        p = _player(hand, energy=1, hp=32, max_hp=81, block=39, osty_hp=4, statuses=[{"id": "DANSE_MACABRE_POWER", "amount": 10}])
        e = [_enemy("TEST_SUBJECT_0", "Test Subject #C302", hp=312, max_hp=313, dmg=11, hits=3, statuses=[{"id": "NEMESIS_POWER", "amount": 1}, {"id": "INTANGIBLE_POWER", "amount": 1}])]
        adv = _adv(hand, p, e, round_num=7)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertNotIn("ERADICATE", played)

    def test_16_test_subject_phase3_guaranteed_lethal(self):
        p3_boss = _enemy("TEST_SUBJECT_0", "Test Subject #C302", hp=22, max_hp=313, dmg=0, statuses=[{"id": "NEMESIS_POWER", "amount": 1}])
        self.assertFalse(me.does_enemy_respawn_on_death(p3_boss))

        p1_boss = _enemy("TEST_SUBJECT_0", "Test Subject #C302", hp=111, max_hp=111, dmg=0, statuses=[{"id": "ADAPTABLE_POWER", "amount": 1}])
        self.assertTrue(me.does_enemy_respawn_on_death(p1_boss))

        hand = [
            _card("MINION_DIVE_BOMB", "Minion Dive Bomb+", cost=0, ctype="Attack", desc="Deal 12 damage. Exhaust.", idx=0, upgraded=True, target_type="AnyEnemy"),
            _card("MINION_DIVE_BOMB", "Minion Dive Bomb+", cost=0, ctype="Attack", desc="Deal 12 damage. Exhaust.", idx=1, upgraded=True, target_type="AnyEnemy"),
        ]
        p = _player(hand, energy=6, hp=31, max_hp=81, block=10, osty_hp=1, statuses=[{"id": "STRENGTH_POWER", "amount": -1}])
        adv = _adv(hand, p, [p3_boss], round_num=12)
        self.assertTrue(adv["has_guaranteed_lethal"])


if __name__ == "__main__":
    unittest.main()

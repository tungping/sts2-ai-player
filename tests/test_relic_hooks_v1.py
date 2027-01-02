"""Regression tests for STS2 v0.115.0 pruned deterministic relic synergy hooks (STS2_RELIC_HOOKS_V1)."""

import os
import unittest
from unittest.mock import patch

from sts2_auto.core import combat_engine as ce


def _card(cid, name, ctype="Skill", cost=1, desc="", idx=0, target_type="Self", upgraded=False, star_cost=0):
    return {
        "index": idx,
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": str(cost),
        "star_cost": star_cost,
        "can_play": True,
        "is_upgraded": upgraded,
        "target_type": target_type,
        "description": desc,
    }


def _enemy(eid, name, hp=80, dmg=10, hits=1, statuses=None):
    lbl = f"{dmg}x{hits}" if hits > 1 else str(dmg)
    return {
        "entity_id": eid,
        "id": eid,
        "name": name,
        "hp": hp,
        "max_hp": hp,
        "block": 0,
        "intents": ([{"type": "Attack", "label": lbl}] if dmg > 0 else [{"type": "Buff", "label": "Buff"}]),
        "status": list(statuses or []),
    }


def _adv(
    hand,
    enemies,
    relics,
    *,
    energy=3,
    stars=0,
    hp=60,
    max_hp=80,
    block=0,
    round_num=1,
    character="SILENT",
    cards_played=0,
    relic_hooks="1",
):
    player = {
        "character": character,
        "hp": hp,
        "max_hp": max_hp,
        "block": block,
        "energy": energy,
        "stars": stars,
        "hand": hand,
        "draw_pile": [],
        "discard_pile": [],
        "exhaust_pile": [],
        "status": [],
        "relics": relics,
        "cards_played_this_turn": cards_played,
    }
    state = {
        "state_type": "monster",
        "battle": {"round": round_num, "is_play_phase": True, "enemies": enemies},
        "player": player,
    }
    with patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0", "STS2_RELIC_HOOKS_V1": relic_hooks}):
        return ce.build_combat_advisor(state)


def _beam_score(hand, enemies, relics, *, energy=3, block=0, round_num=2, character="IRONCLAD", relic_hooks="1"):
    player = {
        "character": character,
        "hp": 60,
        "max_hp": 80,
        "block": block,
        "energy": energy,
        "stars": 0,
        "hand": hand,
        "draw_pile": [],
        "discard_pile": [],
        "exhaust_pile": [],
        "status": [],
        "relics": relics,
        "cards_played_this_turn": 0,
    }
    threats = {e["entity_id"]: 0 for e in enemies}
    with patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0", "STS2_RELIC_HOOKS_V1": relic_hooks}):
        res = ce.beam_search_best_turn_action(
            hand, energy, 0, player, enemies, threats, lambda e: 0, lambda e: False, block, 0, round_num=round_num, _disable_crn=True
        )
    return float(res[2])


class TestRelicHooksV1(unittest.TestCase):
    def test_01_helical_dart_orders_blade_dance_before_defend(self):
        # 2E vs 18 incoming dmg: Blade Dance (3 Shivs -> +3 Dex this turn) + Defend (5+3=8 Block) vs Defend first (5 Block)
        hand = [
            _card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0),
            _card("BLADE_DANCE", "Blade Dance", ctype="Skill", cost=1, desc="Add 3 Shivs into your Hand.", idx=1),
        ]
        en = _enemy("E0", "Brute", hp=80, dmg=18)
        adv = _adv(hand, [en], [{"id": "HELICAL_DART"}], energy=2, character="SILENT")
        played = [s["card_id"] for s in adv["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(played[0], "BLADE_DANCE", "Helical Dart must play Blade Dance BEFORE Defend for +3 Dexterity")
        self.assertEqual(adv["est_unblocked"], 10)

    def test_02_permafrost_grants_7_block_on_first_power_turn_1(self):
        # Round 1, 1E vs 7 incoming dmg: Footwork (Power, 1E) triggers Permafrost (+7 Block -> 0 unblocked!) vs Defend (5 Block)
        hand = [
            _card("FOOTWORK", "Footwork", ctype="Power", cost=1, desc="Gain 2 Dexterity.", idx=0),
            _card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1),
        ]
        en = _enemy("E0", "Brute", hp=80, dmg=7)
        adv = _adv(hand, [en], [{"id": "PERMAFROST"}], energy=1, round_num=1, character="SILENT")
        played = [s["card_id"] for s in adv["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(played, ["FOOTWORK"])
        self.assertEqual(adv["est_unblocked"], 0)

    def test_03_tuning_fork_grants_7_block_on_10th_skill(self):
        # Tuning Fork counter=9, 1E vs 12 dmg: Defend (5 Block + 7 Tuning Fork = 12 Block -> 0 unblocked!)
        hand = [
            _card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0),
            _card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1, target_type="AnyEnemy"),
        ]
        en = _enemy("E0", "Brute", hp=80, dmg=12)
        adv = _adv(hand, [en], [{"id": "TUNING_FORK", "counter": 9}], energy=1, round_num=2)
        played = [s["card_id"] for s in adv["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(played, ["DEFEND_SILENT"])
        self.assertEqual(adv["est_unblocked"], 0)

    def test_04_gremlin_horn_unlocks_extra_energy_after_kill(self):
        # 1E with Strike (6 dmg) + Defend (5 Block); E0 has 6 HP (0 dmg), E1 has 50 HP (5 dmg).
        # Killing E0 with Strike triggers Gremlin Horn (+1E) -> allows playing Defend too for 0 unblocked!
        hand = [
            _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0, target_type="AnyEnemy"),
            _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1),
        ]
        e0 = _enemy("E0", "Small", hp=6, dmg=0)
        e1 = _enemy("E1", "Big", hp=50, dmg=5)
        adv = _adv(hand, [e0, e1], [{"id": "GREMLIN_HORN"}], energy=1, round_num=2, character="IRONCLAD")
        played = [s["card_id"] for s in adv["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(played, ["STRIKE_IRONCLAD", "DEFEND_IRONCLAD"])
        self.assertEqual(adv["est_unblocked"], 0)

    def test_05_galactic_dust_grants_10_block_on_10th_star(self):
        # Galactic Dust counter=7, spending 3 stars on Gamma Blast triggers +10 Block -> 0 unblocked vs 10 dmg!
        hand = [
            _card(
                "GAMMA_BLAST",
                "Gamma Blast",
                ctype="Attack",
                cost=0,
                star_cost=3,
                desc="Deal 13 damage. Apply 2 Weak. Apply 2 Vulnerable.",
                idx=0,
                target_type="AnyEnemy",
            ),
        ]
        en = _enemy("E0", "Brute", hp=80, dmg=10)
        adv = _adv(hand, [en], [{"id": "GALACTIC_DUST", "counter": 7}], energy=0, stars=3, round_num=2, character="REGENT")
        self.assertEqual(adv["est_unblocked"], 0)

    def test_06_daughter_of_the_wind_and_lost_wisp(self):
        # Daughter of the Wind: playing Strike grants +1 Block (blocks 1 dmg cleanly)
        hand = [_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0, target_type="AnyEnemy")]
        en = _enemy("E0", "M", hp=50, dmg=1)
        adv = _adv(hand, [en], [{"id": "DAUGHTER_OF_THE_WIND"}], energy=1, round_num=2)
        self.assertEqual(adv["est_unblocked"], 0)

        # Lost Wisp: playing a Power deals 8 AoE lethal to an 8 HP enemy!
        hand_lw = [_card("FOOTWORK", "Footwork", ctype="Power", cost=1, desc="Gain 2 Dexterity.", idx=0)]
        en_lw = _enemy("E0", "M", hp=8, dmg=15)
        adv_lw = _adv(hand_lw, [en_lw], [{"id": "LOST_WISP"}], energy=1, round_num=2)
        self.assertTrue(adv_lw["has_guaranteed_lethal"])

    def test_07_parrying_shield_rewards_reaching_10_block(self):
        # No incoming damage, 2E: without hook, ends turn; with Parrying Shield hook, plays Defend+Defend for 10 Block (+6 EOT dmg)
        hand = [
            _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0),
            _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1),
        ]
        en = _enemy("E0", "Target", hp=80, dmg=0)
        adv_off = _adv(hand, [en], [{"id": "PARRYING_SHIELD"}], energy=2, round_num=2, character="IRONCLAD", relic_hooks="0")
        adv_on = _adv(hand, [en], [{"id": "PARRYING_SHIELD"}], energy=2, round_num=2, character="IRONCLAD", relic_hooks="1")
        played_off = [s["card_id"] for s in adv_off["recommended_sequence"] if s["action"] == "play_card"]
        played_on = [s["card_id"] for s in adv_on["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(played_off, [])
        self.assertEqual(played_on, ["DEFEND_IRONCLAD", "DEFEND_IRONCLAD"])

    def test_08_mummified_hand_and_game_piece_prioritize_power_first(self):
        # Mummified Hand: playing Power with expensive Attack in hand adds strong energy-discount utility
        hand = [
            _card("INFLAME", "Inflame", ctype="Power", cost=1, desc="Gain 2 Strength.", idx=0),
            _card("BLUDGEON", "Bludgeon", ctype="Attack", cost=3, desc="Deal 32 damage.", idx=1, target_type="AnyEnemy"),
        ]
        en = _enemy("E0", "Target", hp=120, dmg=0)
        sc_off = _beam_score(hand, [en], [{"id": "MUMMIFIED_HAND"}], energy=1, round_num=2, character="IRONCLAD", relic_hooks="0")
        sc_on = _beam_score(hand, [en], [{"id": "MUMMIFIED_HAND"}], energy=1, round_num=2, character="IRONCLAD", relic_hooks="1")
        self.assertGreater(sc_on, sc_off + 5.0)

        # Game Piece: Power draws a card when not No-Draw
        sc_gp_off = _beam_score(hand, [en], [{"id": "GAME_PIECE"}], energy=1, round_num=2, character="IRONCLAD", relic_hooks="0")
        sc_gp_on = _beam_score(hand, [en], [{"id": "GAME_PIECE"}], energy=1, round_num=2, character="IRONCLAD", relic_hooks="1")
        self.assertGreater(sc_gp_on, sc_gp_off + 4.0)

    def test_09_tough_bandages_and_tingsha_on_discard(self):
        # Survivor (8 Block, Discard 1) + Tough Bandages (+3 Block on discard = 11 Block -> 0 unblocked vs 11 dmg)
        hand = [
            _card("SURVIVOR", "Survivor", ctype="Skill", cost=1, desc="Gain 8 Block. Discard 1 card.", idx=0),
            _card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1, target_type="AnyEnemy"),
        ]
        en = _enemy("E0", "Brute", hp=50, dmg=11)
        adv_tb = _adv(hand, [en], [{"id": "TOUGH_BANDAGES"}], energy=1, round_num=2, character="SILENT")
        self.assertEqual(adv_tb["est_unblocked"], 0)

        # Tingsha: Survivor discarding 1 card deals 3 damage to a 3 HP enemy for guaranteed lethal!
        en_low = _enemy("E0", "Low", hp=3, dmg=20)
        adv_tsh = _adv(hand, [en_low], [{"id": "TINGSHA"}], energy=1, round_num=2, character="SILENT")
        self.assertTrue(adv_tsh["has_guaranteed_lethal"])

    def test_10_iron_club_and_knife_trap_regression_guard(self):
        # Iron Club counter=3: playing 1 card triggers 4th card draw bonus
        hand = [_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0, target_type="AnyEnemy")]
        en = _enemy("E0", "Brute", hp=80, dmg=0)
        sc_off = _beam_score(hand, [en], [{"id": "IRON_CLUB", "counter": 3}], energy=1, round_num=2, character="IRONCLAD", relic_hooks="0")
        sc_on = _beam_score(hand, [en], [{"id": "IRON_CLUB", "counter": 3}], energy=1, round_num=2, character="IRONCLAD", relic_hooks="1")
        self.assertGreater(sc_on, sc_off + 4.0)

        # Knife Trap must still work identically even when STS2_RELIC_HOOKS_V1=0 (regression guard for elif indentation)
        hand_kt = [_card("KNIFE_TRAP", "Knife Trap", ctype="Skill", cost=2, desc="Play every Shiv in your Exhaust Pile.", idx=0, target_type="AnyEnemy")]
        en_kt = _enemy("E0", "Low", hp=8, dmg=12)
        player_kt = {
            "character": "SILENT",
            "hp": 60,
            "max_hp": 80,
            "block": 0,
            "energy": 2,
            "stars": 0,
            "hand": hand_kt,
            "draw_pile": [],
            "discard_pile": [],
            "exhaust_pile": [
                {"id": "SHIV", "name": "Shiv", "is_upgraded": False},
                {"id": "SHIV", "name": "Shiv", "is_upgraded": False},
            ],
            "status": [],
            "relics": [],
        }
        st_kt = {"state_type": "monster", "battle": {"round": 2, "is_play_phase": True, "enemies": [en_kt]}, "player": player_kt}
        with patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0", "STS2_RELIC_HOOKS_V1": "0"}):
            adv_kt = ce.build_combat_advisor(st_kt)
        self.assertTrue(adv_kt["has_guaranteed_lethal"])


if __name__ == "__main__":
    unittest.main()

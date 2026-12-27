"""Regression tests for R26 follow-up fixes: P1-11 (Osty ignores player statuses),
P1-15 (FIEND_FIRE baked m_hit / vigor_used / pen_nib_baked_in),
P1-06 (multiplayer card isolation), and P0-03 (Live MCP cards_played_this_turn).
"""

import glob
import json
import os
import unittest

from sts2_auto.core import combat_engine as ce
from sts2_auto.core import draft_engine as de


def _card(cid, name, ctype="Attack", cost=1, desc="", idx=0, target_type="AnyEnemy", upgraded=False):
    return {
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": cost,
        "description": desc,
        "index": idx,
        "can_play": True,
        "target_type": target_type,
        "is_upgraded": upgraded,
    }


def _enemy(eid="E0", name="Dummy", hp=100, block=0, dmg=0, statuses=None):
    return {
        "entity_id": eid,
        "id": eid,
        "name": name,
        "hp": hp,
        "max_hp": hp,
        "block": block,
        "intents": ([{"type": "Attack", "damage": dmg, "hits": 1}] if dmg > 0 else [{"type": "Buff"}]),
        "status": list(statuses or []),
    }


def _player(hand, energy=3, hp=50, max_hp=80, block=0, osty_hp=0, statuses=None, relics=None, attacks_played=0):
    pets = [{"id": "OSTY", "name": "Osty", "alive": True, "hp": osty_hp, "max_hp": osty_hp}] if osty_hp > 0 else []
    return {
        "hp": hp,
        "max_hp": max_hp,
        "block": block,
        "energy": energy,
        "max_energy": 3,
        "hand": list(hand),
        "draw_pile": [],
        "discard_pile": [],
        "exhaust_pile": [],
        "pets": pets,
        "osty_hp": osty_hp,
        "status": list(statuses or []),
        "relics": list(relics or []),
        "attacks_played_this_turn": attacks_played,
    }


class TestR26UserConfirmedFixes(unittest.TestCase):
    def test_p1_11_osty_ignores_vigor_on_estimate_card_damage(self):
        # Osty attacks never bake player Vigor, so vigor_consumed=True must NOT subtract Vigor from Osty damage.
        poke = _card("POKE", "Poke", desc="Osty deals 6 damage.")
        p = _player([poke], osty_hp=5, statuses=[{"id": "VIGOR_POWER", "amount": 5}])
        e = _enemy(hp=40)
        d0 = ce.estimate_card_damage(poke, enemy=e, player=p, vigor_consumed=False, include_orb_damage=False)
        d1 = ce.estimate_card_damage(poke, enemy=e, player=p, vigor_consumed=True, include_orb_damage=False)
        self.assertEqual(d0, 6)
        self.assertEqual(d1, 6)

    def test_p1_11_osty_still_benefits_from_enemy_vuln_and_debilitate(self):
        poke = _card("POKE", "Poke", desc="Osty deals 6 damage.")
        p = _player([poke], osty_hp=5, statuses=[{"id": "WEAK_POWER", "amount": 2}, {"id": "STRENGTH_POWER", "amount": 4}])
        e_vuln = _enemy(hp=40, statuses=[{"id": "VULNERABLE_POWER", "amount": 2}])
        e_deb = _enemy(hp=40, statuses=[{"id": "VULNERABLE_POWER", "amount": 2}, {"id": "DEBILITATE_POWER", "amount": 2}])
        self.assertEqual(ce.estimate_card_damage(poke, enemy=e_vuln, player=p, include_orb_damage=False), 9)
        self.assertEqual(ce.estimate_card_damage(poke, enemy=e_deb, player=p, include_orb_damage=False), 12)

    def test_p1_11_beam_search_skips_player_str_and_vigor_but_applies_lethality_to_osty(self):
        # 1) Mid-turn Strength (+3 from Inflame) must NOT boost Osty attack POKE (6 dmg):
        #    total = 6, so a 9 HP enemy must NOT be guaranteed lethal with just Inflame + Poke.
        inflame = _card("INFLAME", "Inflame", ctype="Power", cost=1, desc="Gain 3 Strength.", idx=0, target_type="Self")
        poke = _card("POKE", "Poke", cost=0, desc="Osty deals 6 damage.", idx=1)
        p = _player([inflame, poke], energy=1, osty_hp=5)
        e_9 = _enemy(hp=9)
        adv = ce.build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [e_9]},
            "player": p,
        })
        self.assertFalse(adv["has_guaranteed_lethal"])

        # 2) Lethality (+50% on first Attack) IS applied to and consumed by Osty attacks:
        #    POKE (6 * 1.5 = 9) is lethal vs 9 HP, and consumes Lethality.
        p_leth_solo = _player([_card("POKE", "Poke", cost=0, desc="Osty deals 6 damage.", idx=0)], energy=0, osty_hp=5, statuses=[{"id": "LETHALITY_POWER", "amount": 50}])
        adv_leth_9 = ce.build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_enemy(hp=9)]},
            "player": p_leth_solo,
        })
        self.assertTrue(adv_leth_9["has_guaranteed_lethal"])
        adv_leth_10 = ce.build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_enemy(hp=10)]},
            "player": p_leth_solo,
        })
        self.assertFalse(adv_leth_10["has_guaranteed_lethal"])

        #    And REAP (33 * 1.5 = 49) + FETCH (3) = 52 lethal must open with REAP (since FETCH consumes Lethality).
        fetch = _card("FETCH", "Fetch", cost=0, desc="Osty deals 3 damage. If this is the first time this card has been played this turn, draw 1 card.", idx=0)
        reap = _card("REAP", "Reap+", cost=3, desc="Retain. Deal 33 damage.", idx=1, upgraded=True)
        p_leth = _player([fetch, reap], energy=3, osty_hp=5, statuses=[{"id": "LETHALITY_POWER", "amount": 50}])
        adv_leth = ce.build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_enemy(hp=52)]},
            "player": p_leth,
        })
        self.assertTrue(adv_leth["has_guaranteed_lethal"])
        seq_ids = [s.get("card_id") for s in adv_leth["lethal_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(seq_ids[0], "REAP")

    def test_p1_15_fiend_fire_vigor_consumed_and_pen_nib_baked_in(self):
        # FIEND_FIRE desc already bakes init_vigor=5 (7 + 5 = 12).
        # Playing Strike first consumes Vigor, so FIEND_FIRE must drop to 7/hit (total 6 + 7 = 13 < 18).
        strike = _card("STRIKE_IRONCLAD", "Strike", cost=1, desc="Deal 11 damage.", idx=0)  # 6 + 5 vigor baked
        ff = _card("FIEND_FIRE", "Fiend Fire", cost=2, desc="Exhaust your Hand. Deal 12 damage for each card Exhausted. Exhaust.", idx=1)
        fodder = _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=2, target_type="Self")
        p = _player([strike, ff, fodder], energy=3, statuses=[{"id": "VIGOR_POWER", "amount": 5}])
        # Playing FF first: 12 * 2 = 24 >= 20 (lethal).
        # Verify an enemy with 24 HP IS lethal (baked 12 * 2, not double-counted to 34 or dropped to 14).
        adv_24 = ce.build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_enemy(hp=24)]},
            "player": p,
        })
        self.assertTrue(adv_24["has_guaranteed_lethal"])
        adv_25 = ce.build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_enemy(hp=25)]},
            "player": p,
        })
        self.assertFalse(adv_25["has_guaranteed_lethal"])

        # With Pen Nib counter=9 baked in (FF desc says 14 = 7*2), playing Strike first consumes Pen Nib
        # so FF must revert to 7/hit (total 12 + 7 = 19, NOT 12 + 28 = 40).
        p_pen = _player(
            [
                _card("STRIKE_IRONCLAD", "Strike", cost=1, desc="Deal 12 damage.", idx=0),
                _card("FIEND_FIRE", "Fiend Fire", cost=2, desc="Exhaust your Hand. Deal 14 damage for each card Exhausted. Exhaust.", idx=1),
                _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=2, target_type="Self"),
            ],
            energy=3,
            relics=[{"id": "PEN_NIB", "counter": 9}],
        )
        adv_pen_28 = ce.build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_enemy(hp=28)]},
            "player": p_pen,
        })
        self.assertTrue(adv_pen_28["has_guaranteed_lethal"])
        adv_pen_29 = ce.build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_enemy(hp=29)]},
            "player": p_pen,
        })
        self.assertFalse(adv_pen_29["has_guaranteed_lethal"])

    def test_p1_06_multiplayer_ids_match_all_mechanisms_and_are_excluded_from_solo(self):
        mp_mech = set()
        for fp in sorted(glob.glob(os.path.join("sts2_auto", "data", "mechanisms_v0.115.0_*.json"))):
            with open(fp, encoding="utf-8") as f:
                data = json.load(f)
            for k, v in data.get("cards", {}).items():
                if v.get("meta", {}).get("is_multiplayer"):
                    mp_mech.add(k.split("::")[0])
        self.assertEqual(set(de._MULTIPLAYER_CARD_IDS), mp_mech)
        self.assertTrue(de._CREATE_FORGE_IDS.isdisjoint(mp_mech))
        self.assertTrue(de._CREATE_EXTRA_IDS.isdisjoint(mp_mech))
        self.assertTrue(ce._SUMMON_ONLY_CARD_IDS.isdisjoint(mp_mech))

        # SNEAKY must stay gated at -200 even when deck has >=3 discard enablers.
        enablers = [
            _card("PREPARED", "Prepared", ctype="Skill", cost=0, desc="Draw 1 card. Discard 1 card.")
            for _ in range(4)
        ]
        sneaky = _card("SNEAKY", "Sneaky", ctype="Power", cost=1, desc="Sly. Whenever another player discards a card, deal 6 damage.")
        self.assertEqual(de.evaluate_card(sneaky, deck=enablers, character="SILENT", player={"floor": 5, "act": 1}), -200)
        for mid in ("HAMMER_TIME", "GLIMPSE_BEYOND", "SOULBOUND", "SELF_DEPRECATE", "LEGION_OF_BONE", "CONSTELLATION", "UNDERWORLD"):
            self.assertEqual(
                de.evaluate_card(_card(mid, mid, ctype="Skill", cost=1, desc="Test."), deck=[], character="REGENT", player={"floor": 5, "act": 1}),
                -200,
                msg=mid,
            )

    def test_p0_03_mcp_state_builder_emits_cards_played_this_turn(self):
        with open(os.path.join("mod", "STS2_MCP", "McpMod.StateBuilder.cs"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn('state["cards_played_this_turn"] = cardsPlayedThisTurn;', src)


if __name__ == "__main__":
    unittest.main()

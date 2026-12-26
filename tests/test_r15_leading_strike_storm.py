"""Regression tests for R15 Silent LEADING_STRIKE and STORM_OF_STEEL Shiv modeling."""

import unittest

from sts2_auto.core import combat_engine


def _card(cid, ctype="Skill", cost=1, desc="", idx=0, target_type="Self", upgraded=False, can_play=True):
    return {
        "id": cid,
        "name": cid.replace("_", " ").title() + ("+" if upgraded else ""),
        "type": ctype,
        "cost": str(cost),
        "description": desc,
        "index": idx,
        "target_type": target_type,
        "is_upgraded": upgraded,
        "can_play": can_play,
    }


def _enemy(eid="CULTIST_0", hp=30, dmg=10):
    return {
        "entity_id": eid,
        "id": eid,
        "name": eid,
        "hp": hp,
        "max_hp": hp,
        "block": 0,
        "intents": [{"type": "Attack", "label": str(dmg)}],
        "status": [],
    }


def _player(hand, energy=1, hp=40, max_hp=70, status=None):
    return {
        "character": "The Silent",
        "hp": hp,
        "max_hp": max_hp,
        "block": 0,
        "energy": energy,
        "stars": 0,
        "hand": hand,
        "status": list(status or []),
        "relics": [],
    }


class TestR15LeadingStrikeStormOfSteel(unittest.TestCase):
    def test_leading_strike_deals_attack_plus_two_shivs_lethal(self):
        # 3 (Attack) + 2 * 4 (Shiv) = 11 dmg lethal vs 11 HP; Strike (6 dmg) is not lethal.
        ls = _card("LEADING_STRIKE", ctype="Attack", cost=1, desc="Deal 3 damage. Add 2 Shivs into your Hand.", idx=0, target_type="AnyEnemy")
        strike = _card("STRIKE_SILENT", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1, target_type="AnyEnemy")
        self.assertEqual(combat_engine._get_shiv_generator_spec(ls), (2, False, False, 0))
        state = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_enemy(hp=11, dmg=15)]},
            "player": _player([strike, ls], energy=1),
        }
        adv = combat_engine.build_combat_advisor(state)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played[0], "LEADING_STRIKE")
        self.assertEqual(adv["est_unblocked"], 0)
        self.assertTrue(adv["has_guaranteed_lethal"])

    def test_leading_strike_upgraded_accuracy_buffs_only_shivs(self):
        # Upgraded Leading Strike (6) + 2 * (4 + 4 Accuracy) = 22 dmg (NOT 6+4+16=26).
        ls_u = _card("LEADING_STRIKE", ctype="Attack", cost=1, desc="Deal 6 damage. Add 2 Shivs into your Hand.", idx=0, target_type="AnyEnemy", upgraded=True)
        state = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_enemy(hp=23, dmg=12)]},
            "player": _player([ls_u], energy=1, status=[{"id": "ACCURACY", "amount": 4}]),
        }
        adv = combat_engine.build_combat_advisor(state)
        self.assertFalse(adv["has_guaranteed_lethal"])
        self.assertEqual(adv["est_unblocked"], 12)

        state2 = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_enemy(hp=22, dmg=12)]},
            "player": _player([ls_u], energy=1, status=[{"id": "ACCURACY", "amount": 4}]),
        }
        adv2 = combat_engine.build_combat_advisor(state2)
        self.assertTrue(adv2["has_guaranteed_lethal"])
        self.assertEqual(adv2["est_unblocked"], 0)

    def test_storm_of_steel_discards_hand_and_spawns_upgraded_shivs(self):
        sos_u = _card("STORM_OF_STEEL", cost=1, desc="Discard your Hand. Add 1 Shiv+ into your Hand for each card discarded.", idx=0, upgraded=True)
        d1 = _card("DEFEND_SILENT", cost=1, desc="Gain 5 Block.", idx=1)
        d2 = _card("DEFEND_SILENT", cost=1, desc="Gain 5 Block.", idx=2)
        s1 = _card("STRIKE_SILENT", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=3, target_type="AnyEnemy")
        self.assertEqual(combat_engine._get_shiv_generator_spec(sos_u, discard_hand_count=3), (3, True, False, 0))
        self.assertEqual(combat_engine._get_shiv_generator_spec(sos_u, replay_mult=2, discard_hand_count=3), (3, True, False, 0))
        # 3 remaining cards -> 3 Shiv+ = 18 dmg lethal (beats playing Strike 6 dmg).
        state = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_enemy(hp=18, dmg=15)]},
            "player": _player([sos_u, d1, d2, s1], energy=1),
        }
        adv = combat_engine.build_combat_advisor(state)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played[0], "STORM_OF_STEEL")
        self.assertTrue(adv["has_guaranteed_lethal"])
        self.assertEqual(adv["est_unblocked"], 0)


if __name__ == "__main__":
    unittest.main()

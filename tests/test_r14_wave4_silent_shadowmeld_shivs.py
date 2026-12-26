"""Regression tests for R14 Wave 4: Silent SHADOWMELD block-gain doubling and UP_MY_SLEEVE / BLADE_OF_INK Shiv generators."""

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


def _enemy(eid="CEREMONIAL_BEAST_0", hp=60, dmg=16):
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


def _player(hand, energy=2, hp=30, max_hp=70, status=None):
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


class TestR14Wave4SilentShadowmeldShivs(unittest.TestCase):
    def test_shadowmeld_played_before_cloak_and_dagger_to_double_block(self):
        # Incoming 16 dmg. Cloak and Dagger gives 8 Block; Shadowmeld(0) doubles subsequent Block gain -> 16 Block!
        cad = _card("CLOAK_AND_DAGGER", cost=1, desc="Gain 8 Block. Add 1 Shiv into your Hand.", idx=0)
        shdw = _card("SHADOWMELD", cost=0, desc="Double your Block gain this turn.", idx=1, upgraded=True)
        strike = _card("STRIKE_SILENT", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2, target_type="AnyEnemy")
        state = {
            "state_type": "boss",
            "battle": {"round": 13, "is_play_phase": True, "enemies": [_enemy(hp=34, dmg=16)]},
            "player": _player([cad, shdw, strike], energy=1, hp=2, max_hp=70),
        }
        adv = combat_engine.build_combat_advisor(state)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played[:2], ["SHADOWMELD", "CLOAK_AND_DAGGER"])
        self.assertEqual(adv["est_unblocked"], 0)

    def test_up_my_sleeve_and_blade_of_ink_shiv_specs_and_inky_weak(self):
        ums = _card("UP_MY_SLEEVE", cost=2, desc="Add 3 Shivs into your Hand. Reduce this card's cost by 1.")
        ums_u = _card("UP_MY_SLEEVE", cost=2, desc="Add 4 Shivs into your Hand. Reduce this card's cost by 1.", upgraded=True)
        boi = _card("BLADE_OF_INK", cost=1, desc="Add 2 Inky Shivs into your Hand.")
        boi_u = _card("BLADE_OF_INK", cost=1, desc="Add 3 Inky Shivs into your Hand.", upgraded=True)
        self.assertEqual(combat_engine._get_shiv_generator_spec(ums), (3, False, False, 0))
        self.assertEqual(combat_engine._get_shiv_generator_spec(ums_u), (4, False, False, 0))
        self.assertEqual(combat_engine._get_shiv_generator_spec(boi), (2, False, False, 0))
        self.assertEqual(combat_engine._get_shiv_generator_spec(boi_u), (3, False, False, 0))

        # Blade of Ink (2x Inky Shiv = 8 dmg + 2 Weak) beats Strike (6 dmg) against a 20-dmg attack!
        strike = _card("STRIKE_SILENT", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0, target_type="AnyEnemy")
        boi_hand = _card("BLADE_OF_INK", cost=1, desc="Add 2 Inky Shivs into your Hand.", idx=1)
        state = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_enemy(hp=50, dmg=20)]},
            "player": _player([strike, boi_hand], energy=1, hp=30, max_hp=70),
        }
        adv = combat_engine.build_combat_advisor(state)
        first = next((s for s in adv["recommended_sequence"] if s.get("action") == "play_card"), None)
        self.assertIsNotNone(first)
        self.assertEqual(first.get("card_id"), "BLADE_OF_INK")
        # 20 weakened by 25% -> 15 incoming!
        self.assertEqual(adv["est_unblocked"], 15)


if __name__ == "__main__":
    unittest.main()

import unittest

from sts2_auto.core import draft_engine as de
from sts2_auto.core.semantic_sieve import sieve_card_text


class TestR19DefectRegexAndCapacitor(unittest.TestCase):
    def test_multicast_plus_x_plus_1_sieve(self):
        mc_upg = {
            "id": "MULTI_CAST",
            "name": "Multi-Cast+",
            "type": "Skill",
            "cost": "X",
            "description": "Evoke your rightmost Orb X+1 times.",
            "is_upgraded": True,
        }
        parsed = sieve_card_text(mc_upg, in_combat=False)
        self.assertTrue(parsed["atomic"]["x_times"])

    def test_tempest_plus_scores_at_least_base(self):
        t_base = {
            "id": "TEMPEST",
            "name": "Tempest",
            "type": "Skill",
            "cost": "X",
            "rarity": "Uncommon",
            "description": "Channel X Lightning. Exhaust.",
            "is_upgraded": False,
        }
        t_upg = {
            "id": "TEMPEST",
            "name": "Tempest+",
            "type": "Skill",
            "cost": "X",
            "rarity": "Uncommon",
            "description": "Channel X+1 Lightning. Exhaust.",
            "is_upgraded": True,
        }
        deck = [
            {"id": "STRIKE_DEFECT", "type": "Attack", "description": "Deal 6 damage."},
            {"id": "DEFEND_DEFECT", "type": "Skill", "description": "Gain 5 Block."},
            {"id": "ZAP", "type": "Skill", "description": "Channel 1 Lightning."},
            {"id": "DUALCAST", "type": "Skill", "description": "Evoke your rightmost Orb twice."},
        ]
        s_base = de.evaluate_card(t_base, deck=deck, character="DEFECT")
        s_upg = de.evaluate_card(t_upg, deck=deck, character="DEFECT")
        self.assertGreaterEqual(s_upg, s_base)

    def test_capacitor_not_double_counted(self):
        cap = {
            "id": "CAPACITOR",
            "name": "Capacitor",
            "type": "Power",
            "cost": 1,
            "rarity": "Uncommon",
            "description": "Gain 2 Orb Slots.",
            "is_upgraded": False,
        }
        deck_1orb = [
            {"id": "STRIKE_DEFECT", "type": "Attack", "description": "Deal 6 damage."},
            {"id": "DEFEND_DEFECT", "type": "Skill", "description": "Gain 5 Block."},
            {"id": "ZAP", "type": "Skill", "description": "Channel 1 Lightning."},
            {"id": "DUALCAST", "type": "Skill", "description": "Evoke your rightmost Orb twice."},
            {"id": "BALL_LIGHTNING", "type": "Attack", "description": "Deal 7 damage. Channel 1 Lightning."},
            {"id": "COLD_SNAP", "type": "Attack", "description": "Deal 6 damage. Channel 1 Frost."},
        ]
        score = de.evaluate_card(cap, deck=deck_1orb, character="DEFECT")
        # Without double-count (+25 on top of +16 orb_slots), Capacitor sits around ~73 instead of ~90
        self.assertLess(score, 85.0)
        self.assertGreater(score, 60.0)


if __name__ == "__main__":
    unittest.main()

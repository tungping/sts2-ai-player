"""Regression tests for R15 STOMP vs FINISHER matcher collision."""

import unittest

from sts2_auto.core import combat_engine as ce


class TestR15StompFinisherCollision(unittest.TestCase):
    def test_stomp_is_not_finisher_and_estimates_single_hit_aoe_damage(self):
        stomp = {
            "id": "STOMP",
            "name": "Stomp",
            "type": "Attack",
            "cost": "3",
            "target_type": "AllEnemies",
            "description": "Deal 12 damage to ALL enemies. Costs 1 less [ironclad_energy_icon.png] for each Attack played this turn.",
            "is_upgraded": False,
            "can_play": True,
        }
        self.assertFalse(ce._is_finisher_card("STOMP", stomp["description"].lower()))
        self.assertEqual(ce._estimate_card_hit_count(stomp, attacks_played_this_turn=0), 1)
        self.assertEqual(ce._estimate_card_hit_count(stomp, attacks_played_this_turn=2), 1)
        self.assertEqual(ce.estimate_card_damage(stomp, attacks_played_this_turn=0), 12)
        self.assertEqual(ce.estimate_card_damage(stomp, attacks_played_this_turn=2), 12)
        self.assertEqual(ce.estimate_card_damage(stomp, attacks_played_this_turn=3), 12)

    def test_finisher_still_scales_with_attacks_played(self):
        fin = {
            "id": "FINISHER",
            "name": "Finisher",
            "type": "Attack",
            "cost": "1",
            "target_type": "AnyEnemy",
            "description": "Deal 6 damage for each Attack already played this turn.",
            "is_upgraded": False,
            "can_play": True,
        }
        self.assertTrue(ce._is_finisher_card("FINISHER", fin["description"].lower()))
        self.assertEqual(ce.estimate_card_damage(fin, attacks_played_this_turn=0), 0)
        self.assertEqual(ce.estimate_card_damage(fin, attacks_played_this_turn=3), 18)


if __name__ == "__main__":
    unittest.main()

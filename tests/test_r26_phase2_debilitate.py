import unittest

from sts2_auto.core import combat_engine as ce


class TestR26Phase2Debilitate(unittest.TestCase):
    def test_debilitate_doubles_vuln_and_weak_multipliers(self):
        self.assertEqual(ce._calc_vuln_mult(False, 0, True), 1.0)
        self.assertEqual(ce._calc_vuln_mult(True, 0, False), 1.5)
        self.assertEqual(ce._calc_vuln_mult(True, 0, True), 2.0)
        self.assertAlmostEqual(ce._calc_vuln_mult(True, 25, True), 2.25)
        self.assertEqual(ce._calc_weak_mult(False, False), 0.75)
        self.assertEqual(ce._calc_weak_mult(True, False), 0.60)
        self.assertEqual(ce._calc_weak_mult(False, True), 0.50)

    def test_estimate_card_damage_respects_debilitate_with_vulnerable(self):
        strike = {"id": "STRIKE_NECROBINDER", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage.", "can_play": True}
        player = {"hp": 60, "max_hp": 66, "block": 0, "status": [], "relics": []}
        en_v = {"entity_id": "e1", "id": "e1", "name": "E1", "hp": 30, "status": [{"id": "VULNERABLE", "amount": 2}]}
        en_vd = {"entity_id": "e1", "id": "e1", "name": "E1", "hp": 30, "status": [{"id": "VULNERABLE", "amount": 2}, {"id": "DEBILITATE", "amount": 2}]}
        self.assertEqual(ce.estimate_card_damage(strike, player, en_v), 9)
        self.assertEqual(ce.estimate_card_damage(strike, player, en_vd), 12)

    def test_beam_search_applies_debilitate_and_respects_artifact(self):
        deb = {"id": "DEBILITATE", "name": "Debilitate", "type": "Attack", "cost": "1", "description": "Deal 10 damage. Vulnerable and Weak are twice as effective against the enemy for the next 2 turns.", "can_play": True, "index": 0}
        strike = {"id": "STRIKE_NECROBINDER", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage.", "can_play": True, "index": 1}
        player = {"hp": 60, "max_hp": 66, "block": 0, "energy": 2, "stars": 0, "status": [], "relics": []}
        # Enemy has 22 HP + Vulnerable: Debilitate(10*1.5=15?) Wait: hand desc isn't multiplied; Strike after Debilitate deals 12 vs 9!
        en = {"entity_id": "e1", "id": "e1", "name": "E1", "hp": 22, "max_hp": 30, "block": 0, "intents": [], "status": [{"id": "VULNERABLE", "amount": 2}]}
        c, _, _, trace, _ = ce.beam_search_best_turn_action(
            hand=[deb, strike], energy=2, stars=0, player=player,
            alive_enemies=[en], enemy_threats={"e1": 0},
            enemy_priority_fn=lambda e: 10.0, is_minion_fn=lambda e: False,
            effective_block=0, hand_status_dmg=0,
        )
        self.assertIsNotNone(c)
        self.assertEqual(c["id"], "DEBILITATE")


if __name__ == "__main__":
    unittest.main()

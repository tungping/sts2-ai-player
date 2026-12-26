import unittest

from sts2_auto.core.combat_engine import solve_lethal_knapsack


def _enemy(eid, hp, dmg=5):
    return {
        "entity_id": eid,
        "name": eid,
        "hp": hp,
        "max_hp": hp,
        "block": 0,
        "is_alive": True,
        "intents": [{"type": "Attack", "damage": dmg, "hits": 1}],
        "status": [],
    }


class TestR11Wave3Knapsack(unittest.TestCase):
    def test_single_lethal_prefers_plain_strike_over_falling_star_debuff_and_stars(self):
        # Regression: 0000 Regent F2 spent Falling Star (0E, 2 Stars, Weak+Vulnerable)
        # on a dying small slime while another slime was still alive.
        small = _enemy("LEAF_SLIME_S", hp=6, dmg=4)
        big = _enemy("TWIG_SLIME_M", hp=28, dmg=10)
        falling_star = {
            "index": 0, "id": "FALLING_STAR", "name": "Falling Star",
            "type": "Attack", "cost": "0", "star_cost": "2", "can_play": True,
            "description": "Deal 8 damage. Apply 1 Weak. Apply 1 Vulnerable.",
            "target_type": "AnyEnemy",
        }
        strike = {
            "index": 1, "id": "STRIKE_REGENT", "name": "Strike",
            "type": "Attack", "cost": "1", "star_cost": "0", "can_play": True,
            "description": "Deal 6 damage.",
            "target_type": "AnyEnemy",
        }
        ok, card, _, _, _ = solve_lethal_knapsack(
            [falling_star, strike], 3, 3, small, alive_enemy_count=2, alive_enemies=[small, big],
            player={"character": "Regent", "hp": 60, "max_hp": 75, "stars": 3},
        )
        self.assertTrue(ok)
        self.assertEqual(card["id"], "STRIKE_REGENT")

    def test_single_lethal_prefers_shiv_over_neutralize_when_other_enemy_alive(self):
        small = _enemy("LEAF_SLIME_S", hp=3, dmg=4)
        big = _enemy("TWIG_SLIME_M", hp=28, dmg=10)
        neutralize = {
            "index": 0, "id": "NEUTRALIZE", "name": "Neutralize",
            "type": "Attack", "cost": "0", "star_cost": "0", "can_play": True,
            "description": "Deal 3 damage. Apply 1 Weak.",
            "target_type": "AnyEnemy",
        }
        shiv = {
            "index": 1, "id": "SHIV", "name": "Shiv",
            "type": "Attack", "cost": "0", "star_cost": "0", "can_play": True,
            "description": "Deal 4 damage. Exhaust.",
            "target_type": "AnyEnemy",
        }
        ok, card, _, _, _ = solve_lethal_knapsack(
            [neutralize, shiv], 2, 0, small, alive_enemy_count=2, alive_enemies=[small, big],
            player={"character": "Silent", "hp": 60, "max_hp": 70},
        )
        self.assertTrue(ok)
        self.assertEqual(card["id"], "SHIV")


if __name__ == "__main__":
    unittest.main()

import unittest

from sts2_auto.core import draft_engine as de
from sts2_auto.core.semantic_sieve import sieve_card_text


class TestR11Wave2DraftSieve(unittest.TestCase):
    def test_temp_turn_buffs_split_from_permanent_attributes(self):
        setup = sieve_card_text(
            {"id": "SETUP_STRIKE", "name": "Setup Strike", "type": "Attack", "cost": "1",
             "description": "Deal 7 damage. Gain 3 Strength this turn."},
            in_combat=False,
        )["atomic"]
        self.assertEqual(setup["strength"], 0)
        self.assertEqual(setup["temp_strength"], 3)

        hotfix = sieve_card_text(
            {"id": "HOTFIX", "name": "Hotfix", "type": "Skill", "cost": "0",
             "description": "Gain 2 Focus this turn. Exhaust."},
            in_combat=False,
        )["atomic"]
        self.assertEqual(hotfix["focus"], 0)
        self.assertEqual(hotfix["temp_focus"], 2)

        anticipate = sieve_card_text(
            {"id": "ANTICIPATE", "name": "Anticipate", "type": "Skill", "cost": "0",
             "description": "Gain 2 Dexterity this turn."},
            in_combat=False,
        )["atomic"]
        self.assertEqual(anticipate["dexterity"], 0)
        self.assertEqual(anticipate["temp_dexterity"], 2)

        inflame = sieve_card_text(
            {"id": "INFLAME", "name": "Inflame", "type": "Power", "cost": "1",
             "description": "Gain 2 Strength."},
            in_combat=False,
        )["atomic"]
        self.assertEqual(inflame["strength"], 2)
        self.assertEqual(inflame["temp_strength"], 0)

    def test_borrowed_time_penalized_in_low_cost_deck_and_scales_with_high_cost(self):
        bt = {
            "id": "BORROWED_TIME", "name": "Borrowed Time", "type": "Skill", "rarity": "Uncommon", "cost": "1",
            "description": "Gain [necrobinder_energy_icon.png][necrobinder_energy_icon.png][necrobinder_energy_icon.png][necrobinder_energy_icon.png]. Cards cost an additional [necrobinder_energy_icon.png] this turn.",
        }
        flatten = {
            "id": "FLATTEN", "name": "Flatten", "type": "Attack", "rarity": "Common", "cost": "2",
            "description": "Osty deals 12 damage. This card costs 0 [necrobinder_energy_icon.png] if Osty has attacked this turn.",
        }
        low_deck = [{"id": "STRIKE_NECROBINDER", "type": "Attack", "cost": "1", "description": "Deal 6 damage."}] * 8
        high_deck = low_deck + [
            {"id": f"BIG_{i}", "type": "Attack", "cost": "2", "description": "Deal 14 damage."}
            for i in range(4)
        ]
        sc_bt_low = de.evaluate_card(bt, deck=low_deck, character="NECROBINDER", include_duplicate_penalty=False)
        sc_bt_high = de.evaluate_card(bt, deck=high_deck, character="NECROBINDER", include_duplicate_penalty=False)
        sc_flatten = de.evaluate_card(flatten, deck=low_deck, character="NECROBINDER", include_duplicate_penalty=False)
        self.assertLess(sc_bt_low, 65.0)
        self.assertLess(sc_bt_low, sc_flatten + 1.0)
        self.assertGreater(sc_bt_high, sc_bt_low + 8.0)

    def test_setup_strike_focused_strike_and_fear_recalibrated(self):
        setup_strike = {
            "id": "SETUP_STRIKE", "name": "Setup Strike", "type": "Attack", "rarity": "Common", "cost": "1",
            "description": "Deal 7 damage. Gain 3 Strength this turn.",
        }
        focused_strike = {
            "id": "FOCUSED_STRIKE", "name": "Focused Strike", "type": "Attack", "rarity": "Common", "cost": "1",
            "description": "Deal 9 damage. Gain 1 Focus this turn.",
        }
        fear = {
            "id": "FEAR", "name": "Fear", "type": "Skill", "rarity": "Common", "cost": "1",
            "description": "Ethereal. Apply 2 Vulnerable.",
        }
        defend_n = {
            "id": "DEFEND_NECROBINDER", "name": "Defend", "type": "Skill", "rarity": "Starter", "cost": "1",
            "description": "Gain 5 Block.",
        }
        self.assertLess(de.evaluate_card(setup_strike, deck=[], character="IRONCLAD", include_duplicate_penalty=False), 72.0)
        self.assertLess(de.evaluate_card(focused_strike, deck=[], character="DEFECT", include_duplicate_penalty=False), 74.0)
        self.assertGreater(
            de.evaluate_card(fear, deck=[], character="NECROBINDER", include_duplicate_penalty=False),
            de.evaluate_card(defend_n, deck=[], character="NECROBINDER", include_duplicate_penalty=False),
        )


if __name__ == "__main__":
    unittest.main()

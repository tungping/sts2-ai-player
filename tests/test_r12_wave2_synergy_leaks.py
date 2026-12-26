import unittest

from sts2_auto.core import draft_engine as de
from sts2_auto.profiles.defect import DefectProfile
from sts2_auto.profiles.ironclad import IroncladProfile
from sts2_auto.state import reset_run_history, run_history


class TestR12Wave2SynergyLeaks(unittest.TestCase):
    def setUp(self):
        reset_run_history()
        run_history["act"] = 1
        run_history["floor"] = 10

    def tearDown(self):
        reset_run_history()

    def test_no_cross_class_substring_synergy_collisions(self):
        cases = [
            ("DEFECT", {"id": "COLD_SNAP", "type": "Attack", "description": "Deal 6 damage. Channel 1 Frost."}, "NECRO_MINION"),
            ("NECROBINDER", {"id": "PAGESTORM", "type": "Power", "description": "Whenever you draw an Ethereal card, draw 1 card."}, "DEFECT_ORBS"),
            ("NECROBINDER", {"id": "SOUL_STORM", "type": "Attack", "description": "Deal 9 damage. Deals 4 additional damage for each Soul in your Exhaust Pile."}, "DEFECT_ORBS"),
            ("SILENT", {"id": "STORM_OF_STEEL", "type": "Skill", "description": "Discard your Hand. Add 1 Shiv into your Hand for each card discarded."}, "DEFECT_ORBS"),
            ("IRONCLAD", {"id": "THUNDERCLAP", "type": "Attack", "description": "Deal 4 damage and apply 1 Vulnerable to ALL enemies."}, "DEFECT_ORBS"),
            ("NECROBINDER", {"id": "FRIENDSHIP", "type": "Power", "description": "Lose 2 Strength. Gain [necrobinder_energy_icon.png] at the start of each turn."}, "IRONCLAD_STRENGTH"),
        ]
        for ch, card, forbidden_syn in cases:
            arch = de.analyze_deck_archetype([card], ch)
            self.assertNotIn(forbidden_syn, arch["synergies"], f"{card['id']} falsely triggered {forbidden_syn}")

    def test_temp_buffs_and_focus_loss_excluded_from_residuals_and_synergies(self):
        ic_prof = IroncladProfile()
        df_prof = DefectProfile()
        setup_strike = {"id": "SETUP_STRIKE", "name": "Setup Strike", "type": "Attack", "cost": "1", "description": "Deal 7 damage. Gain 3 Strength this turn."}
        inflame = {"id": "INFLAME", "name": "Inflame", "type": "Power", "cost": "1", "description": "Gain 2 Strength."}
        focused_strike = {"id": "FOCUSED_STRIKE", "name": "Focused Strike", "type": "Attack", "cost": "1", "description": "Deal 9 damage. Gain 1 Focus this turn."}
        hyperbeam = {"id": "HYPERBEAM", "name": "Hyperbeam", "type": "Attack", "cost": "2", "description": "Deal 24 damage to ALL enemies. Lose 3 Focus this turn."}
        defragment = {"id": "DEFRAGMENT", "name": "Defragment", "type": "Power", "cost": "1", "description": "Gain 1 Focus."}

        self.assertEqual(ic_prof.score_card_residual(setup_strike, {"synergies": set()}, {}), 0.0)
        self.assertEqual(ic_prof.score_card_residual(inflame, {"synergies": set()}, {}), 6.0)
        self.assertEqual(df_prof.score_card_residual(focused_strike, {"synergies": set()}, {}), 0.0)
        self.assertEqual(df_prof.score_card_residual(hyperbeam, {"synergies": set()}, {}), 0.0)
        self.assertEqual(df_prof.score_card_residual(defragment, {"synergies": set()}, {}), 8.0)

        self.assertNotIn("IRONCLAD_STRENGTH", de.analyze_deck_archetype([setup_strike], "IRONCLAD")["synergies"])
        self.assertIn("IRONCLAD_STRENGTH", de.analyze_deck_archetype([inflame], "IRONCLAD")["synergies"])
        self.assertNotIn("DEFECT_FOCUS", de.analyze_deck_archetype([focused_strike], "DEFECT")["synergies"])
        self.assertNotIn("DEFECT_FOCUS", de.analyze_deck_archetype([hyperbeam], "DEFECT")["synergies"])
        self.assertIn("DEFECT_FOCUS", de.analyze_deck_archetype([defragment], "DEFECT")["synergies"])

    def test_borrowed_time_does_not_double_dip_high_cost_energy_bonus(self):
        high_cost_filler = {"id": "BLUDGEON", "name": "Bludgeon", "type": "Attack", "cost": "3", "description": "Deal 32 damage."}
        deck_2hc = [high_cost_filler] * 2 + [{"id": "STRIKE_NECROBINDER", "type": "Attack", "cost": "1", "description": "Deal 6 damage."}] * 6
        deck_3hc = [high_cost_filler] * 3 + [{"id": "STRIKE_NECROBINDER", "type": "Attack", "cost": "1", "description": "Deal 6 damage."}] * 5
        bt = {
            "id": "BORROWED_TIME", "name": "Borrowed Time", "type": "Skill", "rarity": "Uncommon", "cost": "1",
            "description": "Gain [necrobinder_energy_icon.png][necrobinder_energy_icon.png][necrobinder_energy_icon.png][necrobinder_energy_icon.png]. Cards cost an additional [necrobinder_energy_icon.png] this turn.",
        }
        s2 = de.evaluate_card(bt, deck=deck_2hc, character="NECROBINDER")
        s3 = de.evaluate_card(bt, deck=deck_3hc, character="NECROBINDER")
        # Only bt_base rises +4.0 (no extra +8.5 jump from cand_e_gain high_cost energy-deficit bonus)
        self.assertAlmostEqual(s3 - s2, 4.0, delta=0.6)


if __name__ == "__main__":
    unittest.main()

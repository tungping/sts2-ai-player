"""Regression test for R17 Act-gated 2nd-copy duplicate penalty."""

import unittest

from sts2_auto.core import draft_engine as de
from sts2_auto.state import run_history


class TestR17ActGatedDupPenalty(unittest.TestCase):
    def setUp(self):
        self._orig_act = run_history.get("act")
        self._orig_floor = run_history.get("floor")

    def tearDown(self):
        run_history["act"] = self._orig_act
        run_history["floor"] = self._orig_floor

    def test_act2_softens_second_copy_core_power_and_skill_keeping_act1_and_third_strict(self):
        defrag = {
            "id": "DEFRAGMENT", "name": "Defragment", "type": "Power",
            "cost": "1", "description": "Gain 1 Focus.",
        }
        deck_base = [{"id": "STRIKE_DEFECT", "name": "Strike", "type": "Attack", "cost": "1"}] * 4
        deck_1 = deck_base + [defrag]
        deck_2 = deck_base + [defrag, defrag]

        run_history["act"] = 1
        run_history["floor"] = 10
        s1_a1_0 = de.evaluate_card(defrag, deck=deck_base, character="DEFECT")
        s1_a1_1 = de.evaluate_card(defrag, deck=deck_1, character="DEFECT")
        pen_a1_2nd = s1_a1_0 - s1_a1_1

        run_history["act"] = 2
        run_history["floor"] = 20
        s1_a2_0 = de.evaluate_card(defrag, deck=deck_base, character="DEFECT")
        s1_a2_1 = de.evaluate_card(defrag, deck=deck_1, character="DEFECT")
        s1_a2_2 = de.evaluate_card(defrag, deck=deck_2, character="DEFECT")
        pen_a2_2nd = s1_a2_0 - s1_a2_1
        pen_a2_3rd = s1_a2_0 - s1_a2_2

        # Act 2 2nd copy is softened by 12 pts (-18 -> -6); Act 1 stays strict and 3rd copy stays harsh (-90).
        self.assertAlmostEqual(pen_a1_2nd - pen_a2_2nd, 12.0, delta=0.5)
        self.assertGreater(pen_a2_3rd, 80.0)


if __name__ == "__main__":
    unittest.main()

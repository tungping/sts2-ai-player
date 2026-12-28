import os
import sys
import unittest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from scripts.train_crn_reranker import (
    FEAT_NAMES_MIN,
    build_group_folds,
    evaluate_group_cv,
    is_clean_label_row,
)


class TestTrainCrnReranker(unittest.TestCase):
    def test_is_clean_label_row_filters_truncated_and_errors(self):
        good = {
            "candidates": [
                {"n": 8, "wins": 5, "wiped": 3, "aborted": 0, "truncated": 0, "errors": 0},
                {"n": 8, "wins": 6, "wiped": 2, "aborted": 0, "errors": 0},
            ]
        }
        trunc_implicit = {
            "candidates": [
                {"n": 8, "wins": 5, "wiped": 0, "aborted": 0, "errors": 0},
                {"n": 8, "wins": 6, "wiped": 2, "aborted": 0, "errors": 0},
            ]
        }
        err_row = {
            "candidates": [
                {"n": 8, "wins": 5, "wiped": 3, "aborted": 0, "errors": 1},
                {"n": 8, "wins": 6, "wiped": 2, "aborted": 0, "errors": 0},
            ]
        }
        self.assertTrue(is_clean_label_row(good))
        self.assertFalse(is_clean_label_row(trunc_implicit))
        self.assertFalse(is_clean_label_row(err_row))

    def test_group_cv_keeps_scenarios_grouped_and_learns_signal(self):
        rows = []
        for i in range(10):
            sid = f"scen_{i}"
            for rnd in (1, 2):
                rows.append({
                    "scenario_id": sid,
                    "act": 2,
                    "room_type": "elite",
                    "round": rnd,
                    "hp_before_turn": 60,
                    "max_hp": 80,
                    "flipped_from_beam0": True,
                    "chosen_idx": 1,
                    "turn_snapshot": {"enemies": [{"hp": 180, "is_minion": False}]},
                    "candidates": [
                        {"rank_beam": 0, "card_id": "DEFEND_IRONCLAD", "card_type": "Skill", "cost": 1, "upgraded": False, "beam_score": 10.0, "est_unblk": 0, "n": 8, "wins": 3, "wiped": 5, "aborted": 0, "errors": 0},
                        {"rank_beam": 1, "card_id": "DEMON_FORM", "card_type": "Power", "cost": 3, "upgraded": False, "beam_score": 0.0, "est_unblk": 5, "n": 8, "wins": 6, "wiped": 2, "aborted": 0, "errors": 0},
                    ],
                    "paired_vs_beam0": [
                        {"cand_idx": 0, "win_delta": 0.0, "hp_loss_delta": 0.0},
                        {"cand_idx": 1, "win_delta": 0.375, "hp_loss_delta": -10.0},
                    ],
                })
        folds = build_group_folds(rows, n_folds=5, seed=42)
        self.assertEqual(len(folds), 10)
        res = evaluate_group_cv(rows, {}, FEAT_NAMES_MIN, lam=1.0, tau=0.5, n_folds=5, seed=42)
        self.assertEqual(res["n_rows"], 20)
        self.assertEqual(res["n_scenarios"], 10)
        self.assertGreater(res["flips"], 0)
        self.assertGreater(res["win_delta_pp"], 0.0)
        self.assertLess(res["hp_loss_delta"], 0.0)


if __name__ == "__main__":
    unittest.main()

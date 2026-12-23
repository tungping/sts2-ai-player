import json
import os
import sys
import tempfile
import unittest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from scripts import colab_train_risk_gate as trainer
from sts2_auto.core import feature_encoder as fe
from sts2_auto.core import risk_gate as rg


def _build_synthetic_bundle(build_id: str = "v0.115.0", schema_hash: str = "", character: str = "SILENT"):
    # Feature index of `deck_size` (0) and `hp_current`
    deck_size_idx = fe.FEATURE_NAMES.index("deck_size")
    room_elite_idx = fe.FEATURE_NAMES.index("room_is_elite")

    # Tree: if deck_size <= 12 -> 8.0 else 16.0; second tree: if is_elite <= 0.5 -> 0.0 else 12.0
    lgb_tree_1 = {
        "split_feature": deck_size_idx,
        "threshold": 12.0,
        "left_child": {"leaf_value": 8.0},
        "right_child": {"leaf_value": 16.0},
    }
    lgb_tree_2 = {
        "split_feature": room_elite_idx,
        "threshold": 0.5,
        "left_child": {"leaf_value": 0.0},
        "right_child": {"leaf_value": 12.0},
    }
    t1 = trainer.flatten_lgb_tree(lgb_tree_1)
    t2 = trainer.flatten_lgb_tree(lgb_tree_2)

    # Lethal logit tree: if is_elite <= 0.5 -> -2.0 (~0.119) else +0.5 (~0.622)
    t_let = trainer.flatten_lgb_tree({
        "split_feature": room_elite_idx,
        "threshold": 0.5,
        "left_child": {"leaf_value": -2.0},
        "right_child": {"leaf_value": 0.5},
    })

    return {
        "bundle_version": "1.0.0",
        "model_type": "lightgbm_quantile_risk_gate",
        "build_id": build_id,
        "character": character,
        "feature_schema_hash": schema_hash or fe.compute_feature_schema_hash(),
        "feature_names": list(fe.FEATURE_NAMES),
        "calibration": {
            "alpha": 0.90,
            "conformal_p90_offset_all": 3.0,
            "conformal_p90_offset_by_room": {"monster": 2.0, "elite": 5.0, "boss": 6.0},
        },
        "models": {
            "p50_hp_loss": {"objective": "quantile", "alpha": 0.50, "init_score": 0.0, "trees": [t1]},
            "p90_hp_loss": {"objective": "quantile", "alpha": 0.90, "init_score": 0.0, "trees": [t1, t2]},
            "lethal_prob": {"objective": "binary", "init_score": 0.0, "trees": [t_let]},
        },
    }


class TestRiskGate(unittest.TestCase):
    def tearDown(self):
        rg.clear_risk_gate_cache()

    def test_tree_flatten_inference_and_conformal_calibration(self):
        bundle = _build_synthetic_bundle()
        with tempfile.TemporaryDirectory() as td:
            bpath = os.path.join(td, "risk_gate_v0.115.0_silent.json")
            with open(bpath, "w", encoding="utf-8") as fp:
                json.dump(bundle, fp)

            model = rg.RiskGateModel.from_file(bpath, expected_build_id="v0.115.0", expected_character="SILENT")
            self.assertIsNotNone(model)

            small_deck = [{"id": "STRIKE_SILENT", "upgraded": False}] * 10
            # Monster: p50 = 8.0, p90_raw = 8.0, offset(monster) = 2.0 -> p90_cal = 10.0
            res_m = model.predict_combat_risk(deck=small_deck, hp=50, max_hp=70, room_type="monster")
            self.assertAlmostEqual(res_m["p50_hp_loss"], 8.0, places=2)
            self.assertAlmostEqual(res_m["p90_hp_loss"], 10.0, places=2)
            self.assertAlmostEqual(res_m["rem_hp_p90"], 40.0, places=2)
            self.assertLess(res_m["lethal_prob"], 0.15)

            # Elite with bloated deck (13 cards > 12): p50 = 16.0, p90_raw = 16+12 = 28.0, offset(elite) = 5.0 -> 33.0
            big_deck = [{"id": "STRIKE_SILENT", "upgraded": False}] * 13
            res_e = model.predict_combat_risk(deck=big_deck, hp=40, max_hp=70, room_type="elite")
            self.assertAlmostEqual(res_e["p50_hp_loss"], 16.0, places=2)
            self.assertAlmostEqual(res_e["p90_hp_loss"], 33.0, places=2)
            self.assertAlmostEqual(res_e["rem_hp_p90"], 7.0, places=2)
            self.assertGreater(res_e["lethal_prob"], 0.55)

            # Counterfactual card candidate: 12-card deck -> adding a 13th card raises risk and triggers safety veto!
            deck12 = [{"id": "STRIKE_SILENT", "upgraded": False}] * 12
            cand_eval = model.evaluate_card_candidates(
                base_deck=deck12,
                candidate_cards=[{"id": "DEADLY_POISON", "name": "Deadly Poison", "upgraded": False}],
                hp=40,
                max_hp=70,
                safety_floor_hp=10,
                lethal_prob_veto=0.90,
            )
            self.assertTrue(cand_eval["available"])
            self.assertFalse(cand_eval["skip"]["veto"])
            self.assertTrue(cand_eval["candidates"][0]["veto"])
            self.assertGreater(cand_eval["candidates"][0]["delta_p90_loss"], 0.0)

    def test_soft_fallback_on_missing_or_schema_or_build_drift(self):
        self.assertIsNone(rg.RiskGateModel.from_file("/nonexistent/risk_gate.json"))

        with tempfile.TemporaryDirectory() as td:
            # Build drift rejects by default
            bpath = os.path.join(td, "drift.json")
            with open(bpath, "w", encoding="utf-8") as fp:
                json.dump(_build_synthetic_bundle(build_id="v0.114.0"), fp)
            self.assertIsNone(rg.RiskGateModel.from_file(bpath, expected_build_id="v0.115.0"))

            # Schema hash mismatch always rejects
            spath = os.path.join(td, "bad_schema.json")
            with open(spath, "w", encoding="utf-8") as fp:
                json.dump(_build_synthetic_bundle(schema_hash="deadbeef00000000"), fp)
            self.assertIsNone(rg.RiskGateModel.from_file(spath, expected_build_id="v0.115.0"))

    def test_conformal_offset_helper_and_auroc(self):
        # 10 errors 1..10 -> 90th finite-sample conformal quantile
        off = trainer.conformal_quantile_offset([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], [0] * 10, alpha=0.90)
        self.assertEqual(off, 10.0)
        self.assertAlmostEqual(trainer.compute_auroc([0, 0, 1, 1], [0.1, 0.2, 0.8, 0.9]), 1.0)


if __name__ == "__main__":
    unittest.main()

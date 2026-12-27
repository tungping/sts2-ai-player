"""Regression tests for R22 Risk Gate native ensemble blending and Syn v6 trainer fixes."""

import json
import os
import subprocess
import unittest

from sts2_auto.core import feature_encoder as fe
from sts2_auto.core import risk_gate as rg

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestR22RgBlendAndSynV6Trainer(unittest.TestCase):
    def test_blended_tree_ensemble_exact_average(self):
        t_a = {"objective": "quantile", "init_score": 1.0, "trees": [{"f": [-1], "t": [0.0], "l": [-1], "r": [-1], "v": [5.0]}]}
        t_b = {"objective": "quantile", "init_score": 0.0, "trees": [{"f": [-1], "t": [0.0], "l": [-1], "r": [-1], "v": [10.0]}]}
        ea = rg.CompiledTreeEnsemble(t_a)
        eb = rg.CompiledTreeEnsemble(t_b)
        blended = rg.BlendedTreeEnsemble(ea, eb, 0.5)
        self.assertAlmostEqual(blended.predict([0.0]), 0.5 * 6.0 + 0.5 * 10.0, places=9)
        blended_30 = rg.BlendedTreeEnsemble(ea, eb, 0.3)
        self.assertAlmostEqual(blended_30.predict([0.0]), 0.7 * 6.0 + 0.3 * 10.0, places=9)

    def test_regent_bundle_is_native_50_50_blend(self):
        path = os.path.join(ROOT, "sts2_auto", "data", "risk_gate_v0.115.0_regent.json")
        with open(path, "r", encoding="utf-8") as fp:
            bundle = json.load(fp)
        self.assertEqual(bundle.get("blend_weight"), 0.5)
        self.assertIn("secondary_models", bundle)
        model = rg.RiskGateModel.from_file(path, expected_build_id="v0.115.0", expected_character="REGENT")
        self.assertIsNotNone(model)
        self.assertIsInstance(model.p50_model, rg.BlendedTreeEnsemble)
        self.assertIsInstance(model.p90_model, rg.BlendedTreeEnsemble)
        self.assertIsInstance(model.lethal_model, rg.BlendedTreeEnsemble)

        # Verify blended model output matches exact average of primary and secondary sub-bundles
        b1 = {k: v for k, v in bundle.items() if k not in ("secondary_models", "blend_weight")}
        b2 = {k: v for k, v in bundle.items() if k not in ("secondary_models", "blend_weight", "models")}
        b2["models"] = bundle["secondary_models"]
        m1 = rg.RiskGateModel(b1)
        m2 = rg.RiskGateModel(b2)
        vec = [0.0] * len(fe.FEATURE_NAMES)
        self.assertAlmostEqual(model.p50_model.predict(vec), 0.5 * (m1.p50_model.predict(vec) + m2.p50_model.predict(vec)), places=9)
        self.assertAlmostEqual(model.p90_model.predict(vec), 0.5 * (m1.p90_model.predict(vec) + m2.p90_model.predict(vec)), places=9)
        self.assertAlmostEqual(model.lethal_model.predict(vec), 0.5 * (m1.lethal_model.predict(vec) + m2.lethal_model.predict(vec)), places=9)

    def test_syn_v6_trainer_no_pol2_collapse_and_cosine_matches_eff_epochs(self):
        trainer = os.path.join(ROOT, "scripts", "colab_train_syn_v6.py")
        with open(trainer, "r", encoding="utf-8") as fp:
            src = fp.read()
        self.assertNotIn("0 if pol == 0 else 1", src)
        self.assertIn("def _detect_num_pols", src)
        self.assertIn("CosineAnnealingLR(opt, T_max=eff_epochs)", src)
        self.assertIn("self.v0_x[i, ctx_dim + pol] = 1.0", src)
        # Syntax check
        rc = subprocess.call(["python3", "-m", "py_compile", trainer])
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()

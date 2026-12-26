import os
import unittest
from unittest import mock

from sts2_auto.core import ancient_ranker as ar


class TestAncientRanker(unittest.TestCase):
    def setUp(self):
        ar.clear_ancient_ranker_cache()

    def tearDown(self):
        ar.clear_ancient_ranker_cache()

    def test_default_disabled_in_isolation(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("STS2_ANCIENT_RANKER_ENABLED", None)
            self.assertFalse(ar.is_ancient_ranker_enabled())
            self.assertEqual(ar.get_ancient_ranker_alpha(default=20.0), 20.0)

    def test_match_ancient_key_and_schema(self):
        self.assertEqual(ar.match_ancient_key("EVENT.NEOW", act=1), "NEOW")
        self.assertEqual(ar.match_ancient_key("EVENT.TEZCATARA", act=2), "TEZCATARA")
        self.assertEqual(ar.match_ancient_key("DARV", act=2), "DARV")
        self.assertEqual(ar.match_ancient_key("UNKNOWN_EVENT", act=1), "NEOW")
        self.assertEqual(len(ar.compute_schema_hash()), 16)
        self.assertEqual(len(ar.CHARACTER_VOCAB), 6)
        self.assertEqual(len(ar.ANCIENT_VOCAB), 8)

    def test_pure_python_forward_matches_expected_shape(self):
        bundle = {
            "bundle_version": "1.0.0",
            "build_id": "v0.115.0",
            "schema_version": ar.ANCIENT_RANKER_SCHEMA_VERSION,
            "schema_hash": ar.compute_schema_hash(),
            "characters": list(ar.CHARACTER_VOCAB),
            "ancients": list(ar.ANCIENT_VOCAB),
            "config": {"d_emb": 2, "d_hid": 2, "ctx_dim": ar.CTX_DIM},
            "card_vocab": {"<UNK>": 0, "STRIKE_IRONCLAD": 1},
            "relic_vocab": {"<UNK>": 0, "BURNING_BLOOD": 1, "ARCANE_SCROLL": 2, "LAVA_ROCK": 3},
            "weights": {
                "card_emb.weight": [[0.0, 0.0], [0.2, -0.1]],
                "relic_emb.weight": [[0.0, 0.0], [0.1, 0.1], [0.5, 0.4], [-0.4, -0.3]],
                "state_fc.weight": [[0.05] * (4 + ar.CTX_DIM), [-0.05] * (4 + ar.CTX_DIM)],
                "state_fc.bias": [0.0, 0.0],
                "state_ln.weight": [1.0, 1.0],
                "state_ln.bias": [0.0, 0.0],
                "cand_proj.weight": [[0.3, 0.2], [-0.2, 0.4]],
                "cand_proj.bias": [0.0, 0.0],
                "cand_proj_ln.weight": [1.0, 1.0],
                "cand_proj_ln.bias": [0.0, 0.0],
                "cand_fc.weight": [[0.1] * 6, [0.05] * 6],
                "cand_fc.bias": [0.0, 0.0],
                "cand_ln.weight": [1.0, 1.0],
                "cand_ln.bias": [0.0, 0.0],
                "cand_out.weight": [[0.6, 0.2]],
                "cand_out.bias": [0.0],
            },
        }
        model = ar.AncientRankerModel(bundle)
        res = model.score_options(
            candidate_relics=["ARCANE_SCROLL", "LAVA_ROCK", "MYSTERY_UNKNOWN"],
            deck=[{"id": "STRIKE_IRONCLAD"}],
            relics=["BURNING_BLOOD"],
            character="IRONCLAD",
            ancient_id="EVENT.NEOW",
            act=1, floor=1, ascension=10, hp=75, max_hp=80, gold=99,
        )
        self.assertTrue(res["available"])
        self.assertEqual(len(res["logits"]), 3)
        self.assertAlmostEqual(sum(res["probs"]), 1.0, places=5)
        self.assertEqual(res["known_mask"], [True, True, False])


if __name__ == "__main__":
    unittest.main()

import os
import unittest
from unittest import mock

from sts2_auto.core import draft_ranker as dr


class TestDraftRanker(unittest.TestCase):
    def setUp(self):
        dr.clear_draft_ranker_cache()

    def tearDown(self):
        dr.clear_draft_ranker_cache()

    def test_default_disabled_in_isolation(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("STS2_DRAFT_RANKER_ENABLED", None)
            self.assertFalse(dr.is_draft_ranker_enabled())
            self.assertEqual(dr.get_draft_ranker_alpha(default=0.0), 0.0)

    def test_schema_hash_includes_fool_and_6_chars(self):
        self.assertEqual(len(dr.CHARACTER_VOCAB), 6)
        self.assertIn("FOOL", dr.CHARACTER_VOCAB)
        h = dr.compute_ranker_schema_hash()
        self.assertEqual(len(h), 16)

    def test_pure_python_forward_and_status_curse_guard(self):
        # Tiny deterministic mock bundle (d_emb=2, d_hid=2)
        bundle = {
            "bundle_version": "1.0.0",
            "build_id": "v0.115.0",
            "schema_version": dr.DRAFT_RANKER_SCHEMA_VERSION,
            "schema_hash": dr.compute_ranker_schema_hash(),
            "characters": list(dr.CHARACTER_VOCAB),
            "config": {"d_emb": 2, "d_hid": 2, "ctx_dim": dr.CTX_DIM},
            "card_vocab": {"<UNK>": 0, "STRIKE_FOOL": 1, "BOUNCE": 2, "INJURY": 3},
            "relic_vocab": {"<UNK>": 0, "SONG_BOW": 1},
            "card_meta": {
                "STRIKE_FOOL": {"type": "Attack", "rarity": "Basic"},
                "BOUNCE": {"type": "Skill", "rarity": "Rare"},
                "INJURY": {"type": "Curse", "rarity": "Curse"},
            },
            "weights": {
                "card_emb.weight": [[0.0, 0.0], [0.1, -0.1], [0.4, 0.3], [-0.5, -0.5]],
                "relic_emb.weight": [[0.0, 0.0], [0.2, 0.1]],
                "card_proj.weight": [[0.1] * 10, [-0.1] * 10],
                "card_proj.bias": [0.0, 0.0],
                "card_ln.weight": [1.0, 1.0],
                "card_ln.bias": [0.0, 0.0],
                "state_fc.weight": [[0.05] * (2 * 2 + 2 + dr.CTX_DIM), [-0.05] * (2 * 2 + 2 + dr.CTX_DIM)],
                "state_fc.bias": [0.0, 0.0],
                "state_ln.weight": [1.0, 1.0],
                "state_ln.bias": [0.0, 0.0],
                "skip_out.weight": [[0.1, -0.1]],
                "skip_out.bias": [0.0],
                "cand_fc.weight": [[0.1] * (2 * 3 + 8), [0.05] * (2 * 3 + 8)],
                "cand_fc.bias": [0.0, 0.0],
                "cand_ln.weight": [1.0, 1.0],
                "cand_ln.bias": [0.0, 0.0],
                "cand_out.weight": [[0.5, 0.2]],
                "cand_out.bias": [0.1],
            },
        }
        model = dr.DraftRankerModel(bundle)
        deck = [{"id": "STRIKE_FOOL", "upgraded": False}]
        cands = [
            {"id": "BOUNCE", "type": "Skill", "rarity": "Rare", "index": 0},
            {"id": "INJURY", "type": "Curse", "rarity": "Curse", "index": 1},
        ]
        res = model.score_reward(deck=deck, candidates=cands, relics=["SONG_BOW"], character="FOOL", act=1, floor=5, ascension=10, hp=60, max_hp=77, gold=100)
        self.assertTrue(res["available"])
        self.assertEqual(len(res["cand_logits"]), 2)
        self.assertAlmostEqual(sum(res["cand_probs"]) + res["skip_prob"], 1.0, places=5)

        adj = dr.score_card_reward_ranker_adjustment(model, deck=deck, candidate_cards=cands, relics=["SONG_BOW"], character="FOOL", alpha=8.0)
        self.assertIn(0, adj)
        self.assertNotIn(1, adj)  # Curse excluded from bonus

    def test_alpha_schedule_parsing_and_shipped_bundles(self):
        with mock.patch.dict(os.environ, {"STS2_DRAFT_RANKER_SCHEDULE": dr.DEFAULT_ALPHA_SCHEDULE}):
            self.assertEqual(dr.get_draft_ranker_alpha(default=0.0, act=1, floor=1), 0.0)
            self.assertEqual(dr.get_draft_ranker_alpha(default=0.0, act=1, floor=8), 0.0)
            self.assertEqual(dr.get_draft_ranker_alpha(default=0.0, act=1, floor=9), 3.0)
            self.assertEqual(dr.get_draft_ranker_alpha(default=0.0, act=2, floor=19), 8.0)
            self.assertEqual(dr.get_draft_ranker_alpha(default=0.0, act=3, floor=35), 8.0)

        model = dr.load_draft_ranker("v0.115.0")
        self.assertIsNotNone(model, "Shipped draft_ranker_v0.115.0.json missing or schema mismatch")
        from sts2_auto.core import risk_gate as rg
        fool_rg = rg.load_risk_gate("FOOL", build_id="v0.115.0")
        self.assertIsNotNone(fool_rg, "Shipped risk_gate_v0.115.0_fool.json missing or schema mismatch")
        self.assertTrue(os.path.isfile(os.path.join(dr.DATA_DIR, "mechanisms_v0.115.0_fool.json")))


if __name__ == "__main__":
    unittest.main()

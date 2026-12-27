import os
import unittest
from unittest import mock

from sts2_auto.core import advantage_head as ah


def _make_dummy_bundle(scale=2.0):
    d_tok, d_h, d_emb, vocab_sz = 4, 6, 3, 5
    return {
        "schema_hash": ah.compute_adv_schema_hash(),
        "build_id": "v0.115.0",
        "characters": list(ah.CHARACTER_VOCAB),
        "card_vocab": {"<UNK>": 0, "SKIP": 1, "OFFERING": 2, "ANGER": 3, "WAH_BLAST": 4},
        "emb_scale": 0.3,
        "adv_scale": scale,
        "weights": {
            "deck_proj.weight": [[0.01 * (i + j) for j in range(ah.DECK_TOK_DIM)] for i in range(d_tok)],
            "deck_proj.bias": [0.0] * d_tok,
            "deck_ln.weight": [1.0] * d_tok,
            "deck_ln.bias": [0.0] * d_tok,
            "deck_attn.weight": [[0.1] * d_tok],
            "deck_attn.bias": [0.0],
            "deck_fuse.weight": [[0.02] * (d_tok * 2 + ah.CTX_DIM) for _ in range(d_h)],
            "deck_fuse.bias": [0.0] * d_h,
            "deck_fuse_ln.weight": [1.0] * d_h,
            "deck_fuse_ln.bias": [0.0] * d_h,
            "cand_proj.weight": [[0.01 * (i + 1) for _ in range(ah.CAND_DIM)] for i in range(d_h)],
            "cand_proj.bias": [0.0] * d_h,
            "cand_ln.weight": [1.0] * d_h,
            "cand_ln.bias": [0.0] * d_h,
            "card_emb.weight": [[0.1 * k] * d_emb for k in range(vocab_sz)],
            "emb_proj.weight": [[0.05] * d_emb for _ in range(d_h)],
            "emb_proj.bias": [0.0] * d_h,
            "adv_base.0.weight": [[0.05] * (d_h + ah.CTX_DIM) for _ in range(4)],
            "adv_base.0.bias": [0.0] * 4,
            "adv_base.2.weight": [[0.5, -0.2, 0.3, 0.1]],
            "adv_base.2.bias": [0.0],
            "adv_syn.0.weight": [[0.02] * (d_h * 3 + ah.CTX_DIM) for _ in range(4)],
            "adv_syn.0.bias": [0.0] * 4,
            "adv_syn.2.weight": [[0.4, 0.1, -0.1, 0.2]],
            "adv_syn.2.bias": [0.0],
        },
    }


class TestR19AdvantageHead(unittest.TestCase):
    def test_disabled_by_default_and_char_filter(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("STS2_ADV_HEAD_ENABLED", None)
            self.assertFalse(ah.is_advantage_head_enabled())

        m = ah.AdvantageHeadModel(_make_dummy_bundle())
        deck = [{"id": "STRIKE_FOOL", "type": "Attack", "description": "Deal 6 damage."}]
        cands = [{"index": 0, "id": "WAH_BLAST", "type": "Attack", "description": "Deal 14 damage."}]
        with mock.patch.dict(os.environ, {"STS2_ADV_CHARS": "FOOL"}):
            self.assertEqual(
                ah.score_card_reward_advantage_adjustment(m, base_deck=deck, candidate_cards=cands, character="IRONCLAD"),
                {},
            )
            res = ah.score_card_reward_advantage_adjustment(m, base_deck=deck, candidate_cards=cands, character="FOOL")
            self.assertIn(0, res)

    def test_risk_gate_veto_and_status_skip(self):
        m = ah.AdvantageHeadModel(_make_dummy_bundle(scale=10.0))
        deck = [{"id": "STRIKE_IRONCLAD", "type": "Attack", "description": "Deal 6 damage."}]
        cands = [
            {"index": 0, "id": "OFFERING", "type": "Skill", "description": "Gain 2 Energy. Draw 3 cards."},
            {"index": 1, "id": "WOUND", "type": "Status", "description": "Unplayable."},
        ]
        out = ah.score_card_reward_advantage_adjustment(
            m,
            base_deck=deck,
            candidate_cards=cands,
            character="IRONCLAD",
            rg_adjustments={0: {"veto": True, "delta_p90_loss": 2.5}},
        )
        self.assertNotIn(1, out)
        self.assertLessEqual(out[0]["bonus"], 0.0)

    def test_shipped_v0115_bundle_parity_and_fool_support(self):
        ah.clear_advantage_head_cache()
        model = ah.load_advantage_head("v0.115.0")
        if model is None:
            self.skipTest("advantage_head_v0.115.0.json archived (combat-only cleanup)")
        self.assertEqual(model.schema_hash, ah.compute_adv_schema_hash())
        self.assertIn("FOOL", model.enabled_chars)
        refs = model.bundle.get("parity_refs") or []
        self.assertGreaterEqual(len(refs), 1)
        max_diff = 0.0
        for ref in refs:
            got = model.evaluate_raw(
                deck_tokens=ref["dt"],
                ctx=ref["ctx"],
                cand_vecs=ref["cv"],
                cand_id_indices=ref["ci"],
            )
            for g, e in zip(got, ref["expected"]):
                max_diff = max(max_diff, abs(g - e))
        self.assertLess(max_diff, 1e-4)
        ah.clear_advantage_head_cache()


if __name__ == "__main__":
    unittest.main()

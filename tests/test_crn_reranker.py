import os
import sys
import unittest
from unittest import mock

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from scripts import train_crn_reranker as tr
from sts2_auto.core import crn_reranker as cr


class TestCrnReranker(unittest.TestCase):
    def test_feature_parity_with_trainer(self):
        c0 = {"rank_beam": 0, "card_index": 0, "card_id": "STRIKE_IRONCLAD", "upgraded": False, "cost": 1, "card_type": "Attack", "beam_score": 100.0, "est_unblk": 6}
        ck = {"rank_beam": 1, "card_index": 1, "card_id": "DEMON_FORM", "upgraded": True, "cost": 3, "card_type": "Power", "beam_score": 60.0, "est_unblk": 12}
        hand = [
            {"index": 0, "id": "STRIKE_IRONCLAD", "description": "Deal 6 damage.", "keywords": []},
            {"index": 1, "id": "DEMON_FORM", "description": "At the start of your turn, gain 3 Strength.", "keywords": []},
        ]
        card_meta = {
            ("STRIKE_IRONCLAD", False): {"cost": 1.0, "is_draw": 0.0, "is_egen": 0.0, "is_sgen": 0.0, "is_vuln": 0.0, "is_weak": 0.0, "is_str": 0.0, "is_blk": 0.0, "is_exh": 0.0, "is_aoe": 0.0},
            ("DEMON_FORM", True): {"cost": 3.0, "is_draw": 0.0, "is_egen": 0.0, "is_sgen": 0.0, "is_vuln": 0.0, "is_weak": 0.0, "is_str": 1.0, "is_blk": 0.0, "is_exh": 0.0, "is_aoe": 0.0},
        }
        row = {
            "hp_before_turn": 40,
            "max_hp": 80,
            "room_type": "boss",
            "act": 2,
            "round": 1,
            "turn_snapshot": {"enemies": [{"hp": 180, "is_minion": False}, {"hp": 20, "is_minion": True}]},
        }
        expected = tr.extract_pair_features(row, c0, ck, card_meta, tr.FEAT_NAMES_FULL)
        model = cr.CrnPairwiseReranker({
            "schema": "crn_pairwise_ridge_v1",
            "feature_names": list(tr.FEAT_NAMES_FULL),
            "weights": {n: 0.0 for n in tr.FEAT_NAMES_FULL},
            "tau": 0.5,
        })
        got = model.extract_pair_features(
            c0, ck,
            rank_beam=1,
            hand_by_idx={c["index"]: c for c in hand},
            hp_before=40,
            max_hp=80,
            rem_non_minion_hp=180.0,
            room_type="boss",
            act=2,
            round_num=1,
        )
        self.assertEqual(len(got), len(expected))
        for g, e in zip(got, expected):
            self.assertAlmostEqual(g, e, places=6)

    def test_tau_gate_target_skip_and_disabled_default(self):
        model = cr.CrnPairwiseReranker({
            "schema": "crn_pairwise_ridge_v1",
            "feature_names": ["bias", "d_pow"],
            "weights": {"bias": 0.0, "d_pow": 1.2},
            "tau": 0.5,
        })
        hand = [
            {"index": 0, "id": "STRIKE_IRONCLAD", "description": "Deal 6 damage."},
            {"index": 1, "id": "STRIKE_IRONCLAD", "description": "Deal 6 damage."},
            {"index": 2, "id": "LOOP", "description": "Trigger rightmost orb."},
        ]
        cands = [
            {"card_index": 0, "card_id": "STRIKE_IRONCLAD", "upgraded": False, "card_type": "Attack", "beam_score": 50.0, "est_unblk": 0},
            {"card_index": 1, "card_id": "STRIKE_IRONCLAD", "upgraded": False, "card_type": "Attack", "beam_score": 49.0, "est_unblk": 0},
            {"card_index": 2, "card_id": "LOOP", "upgraded": False, "card_type": "Power", "beam_score": 20.0, "est_unblk": 5},
        ]
        idx, pred = model.pick_best_index(
            cands, hand=hand, hp_before=50, max_hp=80, rem_non_minion_hp=120.0, room_type="elite", act=2, round_num=1,
        )
        self.assertEqual(idx, 2)
        self.assertAlmostEqual(pred, 1.2, places=6)
        # Suicide candidate (est_unblk >= hp_before) must be skipped
        idx_safe, _ = model.pick_best_index(
            cands, hand=hand, hp_before=5, max_hp=80, rem_non_minion_hp=120.0, room_type="elite", act=2, round_num=1,
        )
        self.assertEqual(idx_safe, 0)
        # Enabled by default when env var unset; disabled when explicitly "0"
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("STS2_CRN_RERANKER_ENABLED", None)
            os.environ.pop("STS2_CRN_RERANKER_PATH", None)
            self.assertIsNotNone(cr.load_active_crn_reranker())
        with mock.patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"}):
            self.assertIsNone(cr.load_active_crn_reranker())

    def test_combat_engine_wires_crn_reranker_end_to_end(self):
        import json, tempfile
        from sts2_auto.core import combat_engine as ce
        art = {
            "schema": "crn_pairwise_ridge_v1",
            "feature_names": ["bias", "d_pow"],
            "weights": {"bias": 0.0, "d_pow": -5.0},
            "tau": 0.5,
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            json.dump(art, tf)
            art_path = tf.name
        try:
            cr._CACHE.pop(art_path, None)
            hand = [
                {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1, "can_play": True, "target_type": "AnyEnemy", "damage": 6, "description": "Deal 6 damage."},
                {"index": 1, "id": "MYSTERIOUS_ENGINE", "name": "Mysterious Engine", "type": "Power", "cost": 1, "can_play": True, "target_type": "Self", "description": "Passive engine."},
            ]
            enemies = [{"index": 0, "entity_id": "E0", "id": "BOSS", "name": "Boss", "hp": 200, "max_hp": 200, "block": 0, "intents": [{"type": "Attack", "damage": 6, "hits": 1, "label": "6"}], "powers": []}]
            state = {
                "state_type": "boss", "in_combat": True,
                "run": {"act": 2, "floor": 33, "ascension": 10, "build_id": "v0.115.0"},
                "player": {"character": "IRONCLAD", "hp": 60, "max_hp": 80, "block": 0, "energy": 1, "stars": 0, "hand": hand, "draw_pile": [], "discard_pile": [], "relics": [], "potions": [], "powers": []},
                "battle": {"is_play_phase": True, "round": 1, "room_type": "boss", "enemies": enemies, "hand": hand},
            }
            posted_off, posted_on = [], []
            with mock.patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0", "STS2_COMBAT_VALUE_ENABLED": "0"}):
                ce.handle_combat(state, api_post_fn=lambda p: (posted_off.append(p) or {"status": "ok"}), yield_for_agent=False, allow_proactive_potions=False)
            with mock.patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "1", "STS2_CRN_RERANKER_PATH": art_path, "STS2_CRN_RERANKER_ELITE_BOSS_ONLY": "1", "STS2_COMBAT_VALUE_ENABLED": "0"}):
                ce.handle_combat(state, api_post_fn=lambda p: (posted_on.append(p) or {"status": "ok"}), yield_for_agent=False, allow_proactive_potions=False)
            self.assertEqual(posted_off[0]["card_index"], 1)
            self.assertEqual(posted_on[0]["card_index"], 0)
        finally:
            cr._CACHE.pop(art_path, None)
            os.unlink(art_path)

    def test_gbdt_schema_eb_only_and_default_artifact(self):
        # Verify compact GBDT tree evaluator, eb_only gating, and shipped default artifact.
        art = {
            "schema": "crn_pairwise_gbdt_v1",
            "feature_names": cr.build_rich_feature_names(include_te=True),
            "use_te": True,
            "te_global": 0.0,
            "te_c0": {"STRIKE_IRONCLAD": -0.5},
            "te_ck": {"APOTHEOSIS": 1.5},
            "tau": 0.25,
            "eb_only": True,
            "base_score": 0.0,
            # Split on last feature (te_diff = ck - c0 = 2.0 > 0.5 -> +1.1)
            "trees": [[len(cr.build_rich_feature_names(include_te=True)) - 1, 0.5, -0.5, 1.1]],
        }
        mdl = cr.CrnPairwiseGbdtReranker(art)
        hand = [
            {"index": 0, "id": "STRIKE_IRONCLAD", "description": "Deal 6 damage."},
            {"index": 1, "id": "APOTHEOSIS", "description": "Upgrade all cards."},
        ]
        cands = [
            {"card_index": 0, "card_id": "STRIKE_IRONCLAD", "upgraded": False, "card_type": "Attack", "beam_score": 50.0, "est_unblk": 0},
            {"card_index": 1, "card_id": "APOTHEOSIS", "upgraded": False, "card_type": "Skill", "beam_score": 40.0, "est_unblk": 2},
        ]
        # Monster room must be skipped when eb_only=True
        idx_m, _ = mdl.pick_best_index(cands, hand=hand, hp_before=50, max_hp=80, rem_non_minion_hp=40.0, room_type="monster", act=1, round_num=1)
        self.assertEqual(idx_m, 0)
        # Elite room applies GBDT + TE and flips to APOTHEOSIS
        idx_e, pred_e = mdl.pick_best_index(cands, hand=hand, hp_before=50, max_hp=80, rem_non_minion_hp=120.0, room_type="elite", act=2, round_num=1)
        self.assertEqual(idx_e, 1)
        self.assertAlmostEqual(pred_e, 1.1, places=6)
        # Suicide candidate (est_unblk >= hp_before) must still be skipped
        idx_s, _ = mdl.pick_best_index(cands, hand=hand, hp_before=2, max_hp=80, rem_non_minion_hp=120.0, room_type="elite", act=2, round_num=1)
        self.assertEqual(idx_s, 0)

        # Shipped default artifact loads cleanly as R18 GBDT eb_only=True
        cr._CACHE.clear()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("STS2_CRN_RERANKER_ENABLED", None)
            os.environ.pop("STS2_CRN_RERANKER_PATH", None)
            default_mdl = cr.load_active_crn_reranker()
        self.assertIsInstance(default_mdl, cr.CrnPairwiseGbdtReranker)
        self.assertTrue(default_mdl.eb_only)
        self.assertGreater(len(default_mdl.trees), 100)


if __name__ == "__main__":
    unittest.main()

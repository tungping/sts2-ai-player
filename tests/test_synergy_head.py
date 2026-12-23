import json
import os
import tempfile
import time
import unittest

from sts2_auto.core import risk_gate as rg
from sts2_auto.core import synergy_head as sh


class TestSynergyHead(unittest.TestCase):
    def setUp(self):
        sh.clear_synergy_head_cache()

    def tearDown(self):
        sh.clear_synergy_head_cache()

    def test_multiset_encoding_deduplicates_and_tracks_dilution(self):
        deck = [
            {"id": "STRIKE_SILENT", "name": "Strike", "type": "Attack", "cost": 1},
            {"id": "STRIKE_SILENT", "name": "Strike", "type": "Attack", "cost": 1},
            {"id": "STRIKE_SILENT", "name": "Strike", "type": "Attack", "cost": 1},
            {"id": "DEFEND_SILENT", "name": "Defend", "type": "Skill", "cost": 1},
            {"id": "FOOTWORK", "name": "Footwork", "type": "Power", "cost": 1},
        ]
        relics = [{"id": "RING_OF_THE_SNAKE"}, {"id": "TOUGH_BANDAGES"}]
        tbl = sh._get_mech_table_for_char("SILENT", "v0.115.0")
        self.assertIsNotNone(tbl)
        toks = sh.encode_entity_multiset(deck, relics, mech_table=tbl)
        # 3 identical Strikes collapse into 1 token -> 3 card tokens + 2 distinct relic tokens = 5 unique tokens
        self.assertEqual(len(toks), 5)
        for t in toks:
            self.assertEqual(len(t), sh.ENTITY_DIM)
        # Strikes share = 3/5 = 0.6; relics share = 0.0
        strike_tok = [t for t in toks if t[6] == 1.0][0]
        self.assertAlmostEqual(strike_tok[-1], 0.6, places=4)
        relic_toks = [t for t in toks if t[1] == 1.0]
        self.assertEqual(len(relic_toks), 2)
        self.assertTrue(any(rt[43] == 1.0 for rt in relic_toks))  # RING_OF_THE_SNAKE: ON_COMBAT_START
        self.assertTrue(any(rt[46] == 1.0 for rt in relic_toks))  # TOUGH_BANDAGES: ON_DISCARD
        for rt in relic_toks:
            self.assertEqual(rt[-1], 0.0)

    def test_context_orthogonality_zero_leakage(self):
        dc1, rc1 = sh.encode_contexts(
            character="SILENT", act=1, floor=10, ascension=10,
            deck_size=12, relic_count=1, hp=60, max_hp=70, gold=100, potion_count=1,
        )
        dc2, rc2 = sh.encode_contexts(
            character="SILENT", act=1, floor=10, ascension=10,
            deck_size=12, relic_count=1, hp=15, max_hp=70, gold=400, potion_count=3,
        )
        # Deck context must be 100% invariant to HP/gold/potions (anti-confounding)
        self.assertEqual(dc1, dc2)
        self.assertNotEqual(rc1, rc2)

        dc3, rc3 = sh.encode_contexts(
            character="SILENT", act=1, floor=10, ascension=10,
            deck_size=24, relic_count=8, hp=60, max_hp=70, gold=100, potion_count=1,
        )
        # Run context must be 100% invariant to deck_size and relic_count
        self.assertEqual(rc1, rc3)
        self.assertNotEqual(dc1, dc3)

    def test_trained_v0115_bundle_loads_matches_pytorch_parity_and_fast(self):
        model = sh.load_synergy_head("v0.115.0")
        self.assertIsNotNone(model, "Trained v0.115.0 synergy_head bundle missing")
        self.assertEqual(model.schema_hash, sh.compute_synergy_schema_hash())

        report_path = os.path.join(sh.DATA_DIR, "synergy_head_report_v0.115.0.json")
        self.assertTrue(os.path.isfile(report_path))
        with open(report_path, "r", encoding="utf-8") as fp:
            rep = json.load(fp)
        refs = rep.get("parity_refs") or []
        self.assertGreaterEqual(len(refs), 4)

        max_b = 0.0
        max_s = 0.0
        t0 = time.perf_counter()
        for ref in refs:
            b_py = model._run_context_baseline(ref["rc"])
            s_py = model._run_deck_synergy_branch(ref["tok"], ref["dc"])
            for x, y in zip(b_py, ref["base"]):
                max_b = max(max_b, abs(x - y))
            for x, y in zip(s_py, ref["syn"]):
                max_s = max(max_s, abs(x - y))
        dt_ms = (time.perf_counter() - t0) * 1000.0 / len(refs)
        self.assertLess(max_b, 1e-4)
        self.assertLess(max_s, 1e-4)
        self.assertLess(dt_ms, 15.0)

        # Unmodeled character (FOOL) cleanly returns available=0.0 without crashing
        fool_res = model.evaluate_state(
            deck=[{"id": "STRIKE_FOOL", "name": "Strike"}],
            character="FOOL", act=1, floor=3, ascension=10,
        )
        self.assertEqual(fool_res.get("available"), 0.0)

    def test_soft_fallback_on_missing_or_schema_drift(self):
        self.assertIsNone(sh.SynergyHeadModel.from_file("/nonexistent/synergy.json"))
        with tempfile.TemporaryDirectory() as td:
            bad_path = os.path.join(td, "bad_synergy.json")
            with open(bad_path, "w", encoding="utf-8") as fp:
                json.dump({"build_id": "v0.115.0", "schema_hash": "deadbeef", "weights": {}}, fp)
            self.assertIsNone(sh.SynergyHeadModel.from_file(bad_path, expected_build_id="v0.115.0"))

    def test_layer1_safety_veto_blocks_positive_upside_bonus(self):
        model = sh.load_synergy_head("v0.115.0")
        self.assertIsNotNone(model)
        deck = (
            [{"id": "STRIKE_DEFECT", "name": "Strike"}] * 4
            + [{"id": "DEFEND_DEFECT", "name": "Defend"}] * 4
            + [{"id": "ZAP", "name": "Zap"}, {"id": "COOLHEADED", "name": "Coolheaded"}]
        )
        cands = [
            {"index": 0, "id": "DEFRAGMENT", "name": "Defragment", "type": "Power", "cost": 1},
            {"index": 1, "id": "CLUMSY", "name": "Clumsy", "type": "Curse"},
        ]
        # Safe candidate gets positive upside bonus; vetoed candidate NEVER gets > 0; Curse skipped
        adj_safe = sh.score_card_reward_upside_adjustment(
            model, base_deck=deck, candidate_cards=cands,
            relics=[{"id": "CRACKED_CORE"}], character="DEFECT", act=1, floor=10, ascension=10,
            rg_adjustments={0: {"veto": False, "delta_p90_loss": 0.0}},
        )
        self.assertGreater(adj_safe[0]["bonus"], 0.0)
        self.assertNotIn(1, adj_safe)

        adj_veto = sh.score_card_reward_upside_adjustment(
            model, base_deck=deck, candidate_cards=cands,
            relics=[{"id": "CRACKED_CORE"}], character="DEFECT", act=1, floor=10, ascension=10,
            rg_adjustments={0: {"veto": True, "delta_p90_loss": 3.5}},
        )
        self.assertLessEqual(adj_veto[0]["bonus"], 0.0)

    def test_track2_strategy_params_isolation(self):
        from sts2_auto import adaptive

        old_env = os.environ.pop("STS2_SYNERGY_HEAD_ENABLED", None)
        old_path = adaptive.STRATEGY_PARAMS_PATH
        old_cache = adaptive._CACHED_PARAMS
        old_mtime = adaptive._CACHED_MTIME
        try:
            self.assertFalse(sh.is_synergy_head_cruise_enabled())
            with tempfile.TemporaryDirectory() as td:
                tmp_params = os.path.join(td, "strategy_params.json")
                with open(tmp_params, "w", encoding="utf-8") as fp:
                    json.dump({"version": 2, "macro_params": {"synergy_head_enabled": True}}, fp)
                adaptive.STRATEGY_PARAMS_PATH = tmp_params
                adaptive._CACHED_PARAMS = None
                adaptive._CACHED_MTIME = 0.0
                self.assertTrue(sh.is_synergy_head_cruise_enabled())
        finally:
            adaptive.STRATEGY_PARAMS_PATH = old_path
            adaptive._CACHED_PARAMS = old_cache
            adaptive._CACHED_MTIME = old_mtime
            if old_env is not None:
                os.environ["STS2_SYNERGY_HEAD_ENABLED"] = old_env

    def test_track1_shop_and_card_reward_counterfactuals_include_synergy_and_safe_pool_pick(self):
        deck = (
            [{"id": "STRIKE_SILENT", "name": "Strike"}] * 5
            + [{"id": "DEFEND_SILENT", "name": "Defend"}] * 5
            + [{"id": "ACROBATICS", "name": "Acrobatics"}, {"id": "SURVIVOR", "name": "Survivor"}]
        )
        cr_state = {
            "state_type": "card_reward",
            "run": {"act": 1, "floor": 8, "ascension": 10, "build_id": "v0.115.0"},
            "player": {
                "character": "SILENT", "hp": 65, "max_hp": 70, "gold": 120,
                "relics": [{"id": "RING_OF_THE_SNAKE"}], "potions": [], "deck": deck,
            },
            "card_reward": {
                "cards": [
                    {"index": 0, "id": "FOOTWORK", "name": "Footwork", "type": "Power", "cost": 1},
                    {"index": 1, "id": "NOXIOUS_FUMES", "name": "Noxious Fumes", "type": "Power", "cost": 1},
                ]
            },
        }
        adv = rg.build_risk_gate_advisory(cr_state)
        self.assertTrue(adv["available"])
        self.assertTrue(adv["synergy_head"]["available"])
        crcf = adv["card_reward_counterfactual"]
        self.assertIn("play_for_future_top_pick", crcf)
        for cand in crcf["candidates"]:
            self.assertIn("delta_upside_p80", cand)
            self.assertIn("delta_upside_score", cand)
        if crcf["play_for_future_safe_pool"]:
            self.assertIn(crcf["play_for_future_top_pick"], crcf["play_for_future_safe_pool"])


if __name__ == "__main__":
    unittest.main()

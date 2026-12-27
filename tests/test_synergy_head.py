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
        if model is None:
            self.skipTest("synergy_head_v0.115.0.json archived (combat-only cleanup)")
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
        if model is None:
            self.skipTest("synergy_head_v0.115.0.json archived (combat-only cleanup)")
        deck = (
            [{"id": "STRIKE_DEFECT", "name": "Strike"}] * 4
            + [{"id": "DEFEND_DEFECT", "name": "Defend"}] * 4
            + [{"id": "ZAP", "name": "Zap"}, {"id": "COOLHEADED", "name": "Coolheaded"}]
        )
        cands = [
            {"index": 0, "id": "GLACIER", "name": "Glacier", "type": "Skill", "cost": 2},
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
        if not adv.get("available"):
            self.skipTest("risk_gate/synergy_head bundles archived (combat-only cleanup)")
        self.assertTrue(adv["available"])
        self.assertTrue(adv["synergy_head"]["available"])
        crcf = adv["card_reward_counterfactual"]
        self.assertIn("play_for_future_top_pick", crcf)
        for cand in crcf["candidates"]:
            self.assertIn("delta_upside_p80", cand)
            self.assertIn("delta_upside_score", cand)
        if crcf["play_for_future_safe_pool"]:
            self.assertIn(crcf["play_for_future_top_pick"], crcf["play_for_future_safe_pool"])

    def test_thin_deck_non_skip_guard_preserves_card_ranking_without_forced_skip(self):
        from unittest import mock
        from sts2_auto.core import event_engine as ee

        # Deck <= 14 (effective_min_score=54): card 0 (base 55, syn -2 -> 53) beats card 1 (base 56, syn -6 -> 50),
        # and even though 53 < 54, card 0's pre_syn=55 >= 54 is NOT forced into SKIP on thin decks (<= 16).
        deck_thin = [{"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1}] * 12
        cards = [
            {"index": 0, "id": "HEADBUTT", "name": "Headbutt", "type": "Attack", "cost": 1, "description": "Deal 9 damage."},
            {"index": 1, "id": "ANGER", "name": "Anger", "type": "Attack", "cost": 0, "description": "Deal 6 damage."},
        ]
        state_thin = {
            "state_type": "card_reward",
            "run": {"act": 1, "floor": 10, "ascension": 10, "build_id": "v0.115.0"},
            "player": {"character": "IRONCLAD", "hp": 65, "max_hp": 80, "gold": 100, "relics": [], "potions": [], "deck": deck_thin},
            "card_reward": {"cards": cards, "can_skip": True},
        }
        posted = []

        def _fake_eval_thin(c, **_kw):
            return 55.0 if c["index"] == 0 else 56.0

        with mock.patch.object(ee, "get_macro_param", return_value=[54, 62, 70, 76]), \
             mock.patch.object(ee, "evaluate_card", side_effect=_fake_eval_thin), \
             mock.patch.object(rg, "is_risk_gate_cruise_enabled", return_value=False), \
             mock.patch.object(sh, "is_synergy_head_cruise_enabled", return_value=True), \
             mock.patch.object(sh, "load_synergy_head", return_value=object()), \
             mock.patch.object(sh, "score_card_reward_upside_adjustment", return_value={
                 0: {"bonus": -2.0},
                 1: {"bonus": -6.0},
             }):
            ee.handle_card_reward(
                state_thin, yield_for_agent=False,
                api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
            )
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["action"], "select_card_reward")
        self.assertEqual(posted[0]["card_index"], 0, "Expected synergy ranking to pick card 0 AND thin-deck guard to prevent SKIP")

        # Thick deck (18 cards, effective_min_score=62): negative Layer-3 penalty CAN push borderline card below threshold into SKIP
        posted.clear()
        state_thick = dict(state_thin)
        state_thick["player"] = dict(state_thin["player"], deck=deck_thin + deck_thin[:6])

        def _fake_eval_thick(c, **_kw):
            return 63.0 if c["index"] == 0 else 64.0

        with mock.patch.object(ee, "get_macro_param", return_value=[54, 62, 70, 76]), \
             mock.patch.object(ee, "evaluate_card", side_effect=_fake_eval_thick), \
             mock.patch.object(rg, "is_risk_gate_cruise_enabled", return_value=False), \
             mock.patch.object(sh, "is_synergy_head_cruise_enabled", return_value=True), \
             mock.patch.object(sh, "load_synergy_head", return_value=object()), \
             mock.patch.object(sh, "score_card_reward_upside_adjustment", return_value={
                 0: {"bonus": -2.0},
                 1: {"bonus": -6.0},
             }):
            ee.handle_card_reward(
                state_thick, yield_for_agent=False,
                api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
            )
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["action"], "skip_card_reward")

    def test_thin_deck_guard_uses_relative_risk_delta_not_absolute_crisis_veto(self):
        from unittest import mock
        from sts2_auto.core import event_engine as ee

        # Low-HP crisis before Boss: Layer-1 sets veto=True for baseline & candidates alike,
        # but BURNING_PACT reduces lethal prob (-0.008) & gets bonus +1.6 -> thin-deck guard must protect it from SKIP.
        deck_15 = [{"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1}] * 15
        cards = [
            {"index": 0, "id": "BURNING_PACT", "name": "Burning Pact", "type": "Skill", "cost": 1, "description": "Exhaust 1 card. Draw 2 cards."},
        ]
        state_crisis = {
            "state_type": "card_reward",
            "run": {"act": 1, "floor": 13, "ascension": 10, "build_id": "v0.115.0"},
            "player": {"character": "IRONCLAD", "hp": 32, "max_hp": 80, "gold": 100, "relics": [], "potions": [], "deck": deck_15},
            "card_reward": {"cards": cards, "can_skip": True},
        }
        posted = []
        with mock.patch.object(ee, "get_macro_param", return_value=[54, 62, 70, 76]), \
             mock.patch.object(ee, "evaluate_card", return_value=64.0), \
             mock.patch.object(rg, "is_risk_gate_cruise_enabled", return_value=True), \
             mock.patch.object(rg, "load_risk_gate", return_value=object()), \
             mock.patch.object(rg, "score_card_reward_risk_adjustment", return_value={
                 "adjustments": {0: {"bonus": 1.59, "delta_p90_loss": 0.2, "delta_lethal_prob": -0.0076, "veto": True}},
             }), \
             mock.patch.object(sh, "is_synergy_head_cruise_enabled", return_value=True), \
             mock.patch.object(sh, "load_synergy_head", return_value=object()), \
             mock.patch.object(sh, "score_card_reward_upside_adjustment", return_value={
                 0: {"bonus": -7.0},
             }):
            ee.handle_card_reward(
                state_crisis, yield_for_agent=False,
                api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
            )
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["action"], "select_card_reward")

        # Conversely, if adding the card meaningfully worsens Layer-1 risk (delta_p90_loss > 1.2 or delta_lethal_prob > 0.02),
        # the thin-deck guard must NOT rescue it from SKIP.
        posted.clear()
        with mock.patch.object(ee, "get_macro_param", return_value=[54, 62, 70, 76]), \
             mock.patch.object(ee, "evaluate_card", return_value=64.0), \
             mock.patch.object(rg, "is_risk_gate_cruise_enabled", return_value=True), \
             mock.patch.object(rg, "load_risk_gate", return_value=object()), \
             mock.patch.object(rg, "score_card_reward_risk_adjustment", return_value={
                 "adjustments": {0: {"bonus": -1.5, "delta_p90_loss": 2.4, "delta_lethal_prob": 0.04, "veto": True}},
             }), \
             mock.patch.object(sh, "is_synergy_head_cruise_enabled", return_value=True), \
             mock.patch.object(sh, "load_synergy_head", return_value=object()), \
             mock.patch.object(sh, "score_card_reward_upside_adjustment", return_value={
                 0: {"bonus": -7.0},
             }):
            ee.handle_card_reward(
                state_crisis, yield_for_agent=False,
                api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
            )
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["action"], "skip_card_reward")

    def test_focus_and_orb_slot_are_decoupled_in_59d_tokenizer(self):
        from sts2_auto.core import feature_encoder as fe

        self.assertEqual(sh.ENTITY_DIM, 59)
        self.assertEqual(sh.ENTITY_BASE_FEATURE_NAMES[35], "act_focus")
        self.assertEqual(sh.ENTITY_BASE_FEATURE_NAMES[56], "act_orb_slot")
        mt = fe.load_mechanism_table("sts2_auto/data/mechanisms_v0.115.0_defect.json")
        v_def = sh.encode_card_base_token({"id": "DEFRAGMENT", "name": "Defragment", "type": "Power"}, mt)
        v_cap = sh.encode_card_base_token({"id": "CAPACITOR", "name": "Capacitor", "type": "Power"}, mt)
        self.assertGreater(v_def[35], 0.0)
        self.assertEqual(v_def[56], 0.0)
        self.assertEqual(v_cap[35], 0.0)
        self.assertGreater(v_cap[56], 0.0)


if __name__ == "__main__":
    unittest.main()

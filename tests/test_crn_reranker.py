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

    def test_tau_gate_target_skip_and_enabled_default(self):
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

        # Shipped default artifact loads cleanly as R30 (R29 v4 all-room card ranker + v5 E/B EndTurn gate, tau=1.8, top_k=10)
        cr._CACHE.clear()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("STS2_CRN_RERANKER_ENABLED", None)
            os.environ.pop("STS2_CRN_RERANKER_PATH", None)
            default_mdl = cr.load_active_crn_reranker()
        self.assertIsInstance(default_mdl, cr.CrnPairwiseBlendReranker)
        self.assertFalse(default_mdl.eb_only)
        self.assertEqual(default_mdl.top_k, 10)
        self.assertTrue(default_mdl.allow_same_card_diff_target)
        self.assertTrue(default_mdl.supports_end_turn)
        self.assertIsNotNone(default_mdl.end_turn_gate)
        self.assertTrue(bool(default_mdl.end_turn_gate.get("eb_only")))
        self.assertAlmostEqual(default_mdl.end_turn_gate["tau"], 1.8, places=6)
        from sts2_auto.core import crn_set_attn as sa
        self.assertEqual(len(default_mdl.models), 6)
        self.assertIsInstance(default_mdl.models[0], sa.CrnPairwiseSetAttnReranker)
        self.assertIsInstance(default_mdl.models[1], cr.CrnPairwiseTwoHeadGbdtReranker)
        self.assertIsInstance(default_mdl.models[2], sa.CrnPairwiseSetAttnReranker)
        self.assertIsInstance(default_mdl.models[3], sa.CrnPairwiseSetAttnReranker)
        self.assertIsInstance(default_mdl.models[4], sa.CrnPairwiseSetAttnReranker)
        self.assertIsInstance(default_mdl.models[5], sa.CrnPairwiseSetAttnReranker)
        self.assertEqual(default_mdl.models[2].schema_ver, 4)
        self.assertEqual(default_mdl.models[3].schema_ver, 4)
        self.assertEqual(default_mdl.models[4].schema_ver, 5)
        self.assertEqual(default_mdl.models[5].schema_ver, 5)
        self.assertGreater(len(default_mdl.models[1].trees_win), 100)
        self.assertGreater(len(default_mdl.models[1].trees_hp), 100)

    def test_combat_engine_reports_crn_overrode_cv_diag(self):
        import json, tempfile
        from sts2_auto.core import combat_engine as ce
        from sts2_auto.core import combat_value as cv

        class _StubCv:
            def rerank_beam_leaves(self, pool, **_kw):
                return pool[0], float(pool[0].get("_score", 0.0)), {"leaves_evaluated": len(pool), "chosen_cv_adj": 1.25}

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
            details = {}
            with (
                mock.patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "1", "STS2_CRN_RERANKER_PATH": art_path, "STS2_COMBAT_VALUE_ENABLED": "1"}),
                mock.patch.object(cv, "load_combat_value_model", return_value=_StubCv()),
            ):
                ce.handle_combat(state, api_post_fn=lambda _p: {"status": "ok"}, yield_for_agent=False, allow_proactive_potions=False, beam_details=details)
            self.assertTrue(details["crn_reranker_diag"]["flipped"])
            self.assertTrue(details["crn_reranker_diag"]["overrode_cv"])
            self.assertTrue(details["combat_value_diag"]["overridden_by_crn"])
        finally:
            cr._CACHE.pop(art_path, None)
            os.unlink(art_path)

    def test_twohead_gbdt_schema_and_v2_snapshot_separation(self):
        # Verify v2 snapshot features separate cur_block/cur_excess_energy from next-turn powers
        c_attr = {"cid": "STRIKE_IRONCLAD", "beam_score": 10.0, "est_unblk": 0.0, "trace_len": 1.0,
                  "is_atk": 1.0, "is_skl": 0.0, "is_pow": 0.0, "is_defend": 0.0, "is_strike": 1.0,
                  "cost": 1.0, "upg": 0.0, **{k: 0.0 for k in cr.RICH_FLAGS}}
        snap = {"floor": 40, "next_turn_block": 12.0, "next_turn_energy_bonus": 1.0,
                "player_powers": {"BLOCK_NEXT_TURN": 7.0, "ENERGY_NEXT_TURN": 2.0, "PLATING": 4.0},
                "enemies": [{"hp": 150, "is_minion": False, "poison": 5}], "deck_summary": {"deck_poison_cards": 3.0}, "potions_count": 2}
        fnames = cr.build_rich_feature_names_v2(include_te=True)
        fv = cr.extract_rich_pair_features_v2(
            c_attr, {**c_attr, "cid": "APOTHEOSIS", "is_atk": 0.0, "is_skl": 1.0, "is_strike": 0.0},
            rank_beam=1, character="IRONCLAD", room_type="boss", act=3, floor=40, round_num=1,
            hp_before=50.0, max_hp=80.0, energy=3.0, stars=0.0, turn_snapshot=snap,
        )
        fmap = dict(zip(fnames[:-3], fv))
        self.assertEqual(fmap["floor"], 40.0)
        self.assertEqual(fmap["cur_block"], 12.0)
        self.assertEqual(fmap["nt_block_pow"], 7.0)
        self.assertEqual(fmap["cur_excess_energy"], 1.0)
        self.assertEqual(fmap["nt_energy_pow"], 2.0)
        self.assertEqual(fmap["en_poison_sum"], 5.0)
        self.assertEqual(fmap["deck_poison_cnt"], 3.0)

        art = {
            "schema": "crn_pairwise_twohead_gbdt_v1",
            "feature_names": fnames,
            "use_sym_te": True,
            "win_scale": 1.0, "hp_scale": 1.0, "u_scale": 0.0,
            "win_hp_weight": 20.0, "twohead_weight": 1.0, "u_blend_weight": 0.0,
            "tau": 0.25, "eb_only": True,
            "sym_te_win": {"STRIKE_IRONCLAD": -0.02, "APOTHEOSIS": 0.08},
            "sym_te_hp": {"STRIKE_IRONCLAD": 0.5, "APOTHEOSIS": -1.5},
            # te_diff is last feature: idx = len(fnames) - 1
            "trees_win": [[len(fnames) - 1, 0.05, 0.0, 0.05]],
            "trees_hp": [[len(fnames) - 1, -0.5, -1.0, 0.0]],
            "trees_u": [],
        }
        mdl = cr.CrnPairwiseTwoHeadGbdtReranker(art)
        self.assertTrue(mdl.needs_turn_snapshot)
        hand = [{"index": 0, "id": "STRIKE_IRONCLAD", "description": "Deal 6."},
                {"index": 1, "id": "APOTHEOSIS", "description": "Upgrade all."}]
        cands = [{"card_index": 0, "card_id": "STRIKE_IRONCLAD", "upgraded": False, "card_type": "Attack", "beam_score": 10.0, "est_unblk": 0},
                 {"card_index": 1, "card_id": "APOTHEOSIS", "upgraded": False, "card_type": "Skill", "beam_score": 5.0, "est_unblk": 2}]
        idx_m, _ = mdl.pick_best_index(cands, hand=hand, hp_before=50, max_hp=80, rem_non_minion_hp=40.0, room_type="monster", act=1, round_num=1, turn_snapshot=snap)
        self.assertEqual(idx_m, 0)
        idx_e, pred_e = mdl.pick_best_index(cands, hand=hand, hp_before=50, max_hp=80, rem_non_minion_hp=150.0, room_type="boss", act=3, round_num=1, turn_snapshot=snap)
        self.assertEqual(idx_e, 1)
        self.assertAlmostEqual(pred_e, 20.0 * 0.05 - (-1.0), places=6)

    def test_obs_v3_train_serve_parity_and_default_bundle_loads(self):
        from scripts import fork_exit as fe
        adapted = {
            "state_type": "elite",
            "run": {"act": 2, "floor": 24, "ascension": 10},
            "player": {
                "character": "IRONCLAD", "hp": 50, "max_hp": 80, "block": 0, "energy": 3, "max_energy": 3, "stars": 0,
                "cards_played_this_turn": 1, "attacks_played_this_turn": 1,
                "relics": [{"id": "PEN_NIB", "counter": 9}, {"id": "NUNCHAKU", "counter": 8}, {"id": "HAPPY_FLOWER", "counter": 2}, {"id": "ICE_CREAM"}, {"id": "MUMMIFIED_HAND"}],
                "hand": [
                    {"index": 0, "id": "BASH", "upgraded": False, "cost": 2, "type": "Attack", "target_type": "AnyEnemy", "can_play": True, "stats": {"damage": 16}, "damage_by_target": [{"target_index": 0, "damage": 16}]},
                    {"index": 1, "id": "DEFEND_IRONCLAD", "upgraded": False, "cost": 1, "type": "Skill", "target_type": "Self", "can_play": True, "stats": {"block": 5}},
                ],
                "draw_pile": [{"id": "STRIKE_IRONCLAD", "type": "Attack", "cost": 1}, {"id": "WOUND", "type": "Status", "cost": 0}, {"id": "INFLAME", "type": "Power", "cost": 1}],
                "discard_pile": [{"id": "SHRUG_IT_OFF", "type": "Skill", "cost": 1}],
                "exhaust_pile": [{"id": "ASCENDERS_BANE", "type": "Curse", "cost": 0}],
            },
            "battle": {
                "round": 2, "room_type": "elite",
                "enemies": [{"index": 0, "entity_id": "KNIGHT_0", "id": "KNIGHT", "hp": 90, "max_hp": 110, "block": 0, "intents": [{"type": "Attack", "damage": 8, "hits": 2, "total_damage": 16}], "powers": []}],
            },
        }
        obs = fe.extract_full_obs_state(adapted, cards_played_this_turn=1, attacks_played_this_turn=1)
        c0 = {"card_index": 0, "target": "KNIGHT_0"}
        ck = {"card_index": 1, "target": None}
        h_live = {c["index"]: c for c in adapted["player"]["hand"]}
        h_obs = {c["index"]: c for c in obs["hand"]}
        f_live = cr.extract_obs_v3_features(c0, ck, hand_by_idx=h_live, obs_state=adapted, hp_before=50)
        f_obs = cr.extract_obs_v3_features(c0, ck, hand_by_idx=h_obs, obs_state=obs, hp_before=50)
        self.assertEqual(len(f_live), len(cr.build_obs_v3_feature_names()))
        self.assertEqual(f_live, f_obs)
        # Default promoted R30 v5 blend bundle loads cleanly (4 R29 v4 card rankers + 2 v5 EndTurn gate models)
        art_path = os.path.join(PROJECT_DIR, "sts2_auto", "data", "crn_reranker_v0.115.0.json.gz")
        mdl = cr.load_crn_reranker_from_file(art_path)
        self.assertIsInstance(mdl, cr.CrnPairwiseBlendReranker)
        self.assertEqual(len(mdl.models), 6)
        self.assertTrue(mdl.supports_end_turn)
        self.assertEqual(mdl.top_k, 10)
        self.assertTrue(getattr(mdl, "allow_same_card_diff_target", False))
        self.assertTrue(getattr(mdl, "needs_obs_state", False))
        self.assertTrue(getattr(mdl, "needs_turn_snapshot", False))
        gbdt = mdl.models[1]
        self.assertTrue(getattr(gbdt, "use_obs_v3", False))
        self.assertEqual(len(gbdt.feature_names), len(cr.build_rich_feature_names_v3(include_te=True)))
        idx, _pred = mdl.pick_best_index(
            [
                {"card_index": 0, "card_id": "BASH", "card_type": "Attack", "cost": 2, "upgraded": False, "beam_score": 10.0, "est_unblk": 16, "target": "KNIGHT_0", "trace": ["Bash"]},
                {"card_index": 1, "card_id": "DEFEND_IRONCLAD", "card_type": "Skill", "cost": 1, "upgraded": False, "beam_score": 8.0, "est_unblk": 11, "target": None, "trace": ["Defend"]},
            ],
            hand=adapted["player"]["hand"], hp_before=50, max_hp=80, rem_non_minion_hp=90.0,
            room_type="elite", act=2, round_num=2, character="IRONCLAD", energy=3.0, stars=0.0,
            turn_snapshot={"floor": 24, "enemies": adapted["battle"]["enemies"], "player_powers": {}, "deck_summary": {}},
            obs_state=adapted,
        )
        self.assertIn(idx, (0, 1))

    def test_harvest_and_artifact_post_crn_guards_hold(self):
        from sts2_auto.core import combat_engine as ce

        class _FlipToIdx1:
            needs_turn_snapshot = False
            needs_obs_state = False
            trees = None

            def pick_best_index(self, cands, **_kw):
                return (1, 1.5) if len(cands) >= 2 else (0, 0.0)

        # 1) Non-lethal Exhaust Harvest (THE_HUNT) must NOT override Beam #0
        hunt_hand = [
            {"index": 0, "id": "THE_HUNT", "name": "The Hunt", "type": "Attack", "cost": "1", "description": "Deal 10 damage. If Fatal, gain an additional card reward. Exhaust.", "target_type": "AnyEnemy", "is_upgraded": False, "can_play": True, "keywords": []},
            {"index": 1, "id": "STRIKE_SILENT", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage.", "target_type": "AnyEnemy", "is_upgraded": False, "can_play": True, "keywords": []},
        ]
        boss_state = {
            "state_type": "boss", "in_combat": True,
            "run": {"act": 2, "floor": 33, "ascension": 10},
            "player": {"character": "The Silent", "hp": 50, "max_hp": 70, "block": 0, "energy": 1, "stars": 0, "hand": hunt_hand, "draw_pile": [], "discard_pile": [], "relics": [], "potions": [], "powers": []},
            "battle": {"is_play_phase": True, "round": 4, "room_type": "boss", "enemies": [{"index": 0, "id": "THE_INSATIABLE_0", "name": "The Insatiable", "hp": 120, "max_hp": 341, "block": 0, "is_alive": True, "intent": {"type": "unknown", "damage": 0, "hits": 0, "total_damage": 0}, "status": []}]},
        }
        with mock.patch.object(cr, "load_active_crn_reranker", return_value=_FlipToIdx1()):
            adv_h = ce.build_combat_advisor(boss_state)
        self.assertNotIn("THE_HUNT", [s.get("card_id") for s in adv_h["recommended_sequence"] if s.get("action") == "play_card"])

        # 2) Same-multiset Artifact strip keeps Deadly Poison ahead of Leg Sweep
        art_hand = [
            {"index": 0, "id": "DEADLY_POISON", "name": "Deadly Poison", "type": "Skill", "cost": "1", "description": "Apply 5 Poison.", "target_type": "AnyEnemy", "is_upgraded": False, "can_play": True, "keywords": []},
            {"index": 1, "id": "LEG_SWEEP", "name": "Leg Sweep", "type": "Skill", "cost": "2", "description": "Apply 2 Weak. Gain 11 Block.", "target_type": "AnyEnemy", "is_upgraded": False, "can_play": True, "keywords": []},
        ]
        art_state = {
            "state_type": "boss", "in_combat": True,
            "run": {"act": 3, "floor": 48, "ascension": 10},
            "player": {"character": "The Silent", "hp": 40, "max_hp": 68, "block": 0, "energy": 3, "stars": 0, "hand": art_hand, "draw_pile": [], "discard_pile": [], "relics": [], "potions": [], "powers": []},
            "battle": {"is_play_phase": True, "round": 2, "room_type": "boss", "enemies": [{"index": 0, "id": "AEONGLASS_0", "name": "Aeonglass", "hp": 250, "max_hp": 300, "block": 0, "is_alive": True, "intent": {"type": "attack", "damage": 20, "hits": 1, "total_damage": 20}, "status": [{"id": "ARTIFACT_POWER", "name": "Artifact", "amount": 1}]}]},
        }
        with mock.patch.object(cr, "load_active_crn_reranker", return_value=_FlipToIdx1()):
            adv_a = ce.build_combat_advisor(art_state)
        self.assertEqual([s.get("card_id") for s in adv_a["recommended_sequence"] if s.get("action") == "play_card"][:2], ["DEADLY_POISON", "LEG_SWEEP"])

    def test_blend_zero_beam_component_passes_flag(self):
        captured = []

        class _SpyModel:
            top_k = 10
            needs_obs_state = True
            needs_turn_snapshot = False

            def score_all_candidates(self, candidates, **kw):
                captured.append(kw.get("zero_beam", False))
                return [0.0] + [1.0] * (len(candidates) - 1)

        with mock.patch.object(cr, "build_crn_reranker", return_value=_SpyModel()):
            blend = cr.CrnPairwiseBlendReranker({
                "schema": "crn_pairwise_blend_v1", "tau": 0.05, "eb_only": True, "top_k": 10,
                "components": [
                    {"weight": 0.5, "model": {}},
                    {"weight": 0.5, "model": {}, "zero_beam": True},
                ],
            })
        cands = [
            {"card_index": 0, "card_id": "STRIKE_IRONCLAD", "upgraded": False, "est_unblk": 0},
            {"card_index": 1, "card_id": "BASH", "upgraded": False, "est_unblk": 0},
        ]
        idx, _ = blend.pick_best_index(
            cands, hand=[], hp_before=50, max_hp=80, rem_non_minion_hp=50.0,
            room_type="boss", act=1, round_num=1,
        )
        self.assertEqual(idx, 1)
        self.assertEqual(captured, [False, True])

    def test_load_crn_reranker_supports_gzip_and_magic_bytes(self):
        import gzip
        import json
        import tempfile

        art = {
            "schema": "crn_pairwise_ridge_v1",
            "feature_names": ["bs_diff"],
            "mu": [0.0],
            "sd": [1.0],
            "weights": [0.5],
            "bias": 0.0,
            "tau": 0.1,
            "eb_only": True,
            "top_k": 3,
        }
        raw = json.dumps(art).encode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            p_json = os.path.join(tmp, "m.json")
            p_gz = os.path.join(tmp, "m.json.gz")
            p_magic = os.path.join(tmp, "m_no_ext")
            with open(p_json, "wb") as fp:
                fp.write(raw)
            gz_raw = gzip.compress(raw, mtime=0)
            for p in (p_gz, p_magic):
                with open(p, "wb") as fp:
                    fp.write(gz_raw)
            for p in (p_json, p_gz, p_magic):
                mdl = cr.load_crn_reranker_from_file(p)
                self.assertIsInstance(mdl, cr.CrnPairwiseReranker)
                self.assertEqual(mdl.weights, (0.5,))

    def test_autoplay_maybe_reexec_into_project_venv(self):
        import tempfile
        import autoplay

        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = os.path.join(tmp, ".venv", "bin")
            os.makedirs(bin_dir, exist_ok=True)
            fake_py = os.path.join(bin_dir, "python")
            with open(fake_py, "w", encoding="utf-8") as fp:
                fp.write("#!/bin/sh\n")
            os.chmod(fake_py, 0o755)

            called = []
            env_clean = {k: v for k, v in os.environ.items() if k not in ("STS2_NO_VENV_REEXEC", "_STS2_VENV_REEXECED", "STS2_CRN_RERANKER_ENABLED")}
            with mock.patch.dict(os.environ, env_clean, clear=True):
                with mock.patch.object(autoplay.importlib.util, "find_spec", return_value=None):
                    # Skips non-combat commands like status
                    self.assertFalse(
                        autoplay._maybe_reexec_into_project_venv(["status"], project_root=tmp, execv_fn=lambda p, a: called.append((p, a)))
                    )
                    self.assertEqual(called, [])
                    # Re-execs for watch when numpy is absent
                    self.assertTrue(
                        autoplay._maybe_reexec_into_project_venv(["watch", "--model", "Test"], project_root=tmp, execv_fn=lambda p, a: called.append((p, a)))
                    )
                    self.assertEqual(len(called), 1)
                    self.assertEqual(called[0][0], fake_py)
                    self.assertEqual(called[0][1][2:], ["watch", "--model", "Test"])
                    # Guard env var prevents re-exec loops
                    self.assertFalse(
                        autoplay._maybe_reexec_into_project_venv(["watch"], project_root=tmp, execv_fn=lambda p, a: called.append((p, a)))
                    )

            with mock.patch.dict(os.environ, env_clean, clear=True):
                with mock.patch.object(autoplay.importlib.util, "find_spec", return_value=object()):
                    # Skips when numpy is already available
                    self.assertFalse(
                        autoplay._maybe_reexec_into_project_venv(["watch"], project_root=tmp, execv_fn=lambda p, a: called.append((p, a)))
                    )

    def test_load_active_warns_once_when_numpy_missing(self):
        import json
        import tempfile
        from sts2_auto.core import crn_set_attn as csa
        from sts2_auto import state as st_mod

        art = {
            "schema": "crn_pairwise_ridge_v1",
            "feature_names": ["bs_diff"],
            "mu": [0.0],
            "sd": [1.0],
            "weights": [0.5],
            "bias": 0.0,
            "tau": 0.1,
            "eb_only": True,
            "top_k": 3,
        }
        with tempfile.TemporaryDirectory() as tmp:
            p_json = os.path.join(tmp, "m.json")
            with open(p_json, "w", encoding="utf-8") as fp:
                json.dump(art, fp)
            logs = []
            with (
                mock.patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "1", "STS2_CRN_RERANKER_PATH": p_json}),
                mock.patch.object(cr, "_CACHE", {}),
                mock.patch.object(cr, "_WARNED_NO_NUMPY", False),
                mock.patch.object(csa, "_np", None),
                mock.patch.object(st_mod, "log", side_effect=logs.append),
            ):
                self.assertIsNotNone(cr.load_active_crn_reranker())
                cr._CACHE.clear()
                self.assertIsNotNone(cr.load_active_crn_reranker())
            no_np_logs = [x for x in logs if "lacks numpy" in x]
            self.assertEqual(len(no_np_logs), 1, logs)

    def test_end_turn_gate_eb_only_skips_monsters_when_blend_all_rooms(self):
        calls = []

        class _SpyCardModel:
            top_k = 10
            needs_obs_state = True
            needs_turn_snapshot = False
            supports_end_turn = False

            def score_all_candidates(self, cands, **_kw):
                calls.append(("card", _kw.get("room_type")))
                return [0.0, 0.5] + [0.0] * max(0, len(cands) - 2)

        class _SpyEtModel:
            top_k = 10
            needs_obs_state = True
            needs_turn_snapshot = False
            supports_end_turn = True

            def score_all_candidates(self, cands, **_kw):
                calls.append(("et", _kw.get("room_type")))
                return [0.0, 5.0]

        built = [_SpyCardModel(), _SpyEtModel()]
        with mock.patch.object(cr, "build_crn_reranker", side_effect=built):
            blend = cr.CrnPairwiseBlendReranker({
                "schema": "crn_pairwise_blend_v1",
                "tau": 0.05,
                "eb_only": False,
                "top_k": 10,
                "components": [
                    {"weight": 1.0, "model": {}},
                    {"weight": 0.0, "model": {}, "zero_beam": True},
                ],
                "end_turn_gate": {
                    "component_indices": [1],
                    "card_skip_indices": [1],
                    "weights": [1.0],
                    "tau": 1.0,
                    "zero_beam": True,
                    "mode": "score",
                    "eb_only": True,
                },
            })
        cands = [
            {"card_index": 0, "card_id": "STRIKE_IRONCLAD", "upgraded": False, "est_unblk": 0},
            {"card_index": 1, "card_id": "DEFEND_IRONCLAD", "upgraded": False, "est_unblk": 0},
            {"card_index": -1, "card_id": "__END_TURN__", "is_end_turn": True, "upgraded": False, "est_unblk": 0},
        ]
        idx_mon, _ = blend.pick_best_index(
            cands, hand=[], hp_before=50, max_hp=80, rem_non_minion_hp=40.0,
            room_type="monster", act=1, round_num=1, obs_state={"player": {}, "battle": {}},
        )
        self.assertEqual(idx_mon, 1, "Monster room should rerank cards (idx 1) and skip EndTurn gate")
        self.assertEqual(calls, [("card", "monster")])

        calls.clear()
        idx_boss, _ = blend.pick_best_index(
            cands, hand=[], hp_before=50, max_hp=80, rem_non_minion_hp=40.0,
            room_type="boss", act=1, round_num=1, obs_state={"player": {}, "battle": {}},
        )
        self.assertEqual(idx_boss, 2, "Boss room should run EndTurn gate and pick __END_TURN__ (idx 2)")
        self.assertEqual(calls, [("card", "boss"), ("et", "boss")])


if __name__ == "__main__":
    unittest.main()

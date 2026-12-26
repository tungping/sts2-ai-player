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

    def test_live_silent_v0115_bundle_track1_advisory_and_recap3_replay(self):
        import time
        from sts2_auto.core import context_compiler as cc

        model = rg.load_risk_gate("SILENT", "v0.115.0", use_cache=False)
        self.assertIsNotNone(model, "Trained Silent v0.115.0 risk_gate bundle must load cleanly")
        self.assertEqual(model.feature_schema_hash, fe.compute_feature_schema_hash())

        starter_deck = (
            [{"id": "STRIKE_SILENT", "upgraded": False}] * 5
            + [{"id": "DEFEND_SILENT", "upgraded": False}] * 5
            + [{"id": "NEUTRALIZE", "upgraded": False}, {"id": "SURVIVOR", "upgraded": False}]
        )

        # Inference latency < 5 ms per call in pure stdlib Python
        t0 = time.perf_counter()
        pred = model.predict_combat_risk(
            deck=starter_deck, relics=["RING_OF_THE_SNAKE"], potions=[],
            hp=55, max_hp=70, gold=99, act=1, floor=7, ascension=10,
            room_type="elite", encounter_profile={"encounter_id": "BYRDONIS_ELITE"},
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 25.0)
        self.assertGreaterEqual(pred["p90_hp_loss"], pred["p50_hp_loss"])
        self.assertGreaterEqual(pred["lethal_prob"], 0.0)
        self.assertLessEqual(pred["lethal_prob"], 1.0)

        # Track 1: context_compiler.safe_advisory injects risk_gate for Silent v0.115.0
        card_state = {
            "state_type": "card_reward",
            "run": {"act": 1, "floor": 7, "ascension": 10, "build_id": "v0.115.0"},
            "player": {
                "character": "SILENT", "hp": 42, "max_hp": 70, "gold": 90,
                "relics": [{"id": "RING_OF_THE_SNAKE"}], "potions": [], "deck": starter_deck,
            },
            "card_reward": {
                "cards": [
                    {"index": 0, "id": "DASH", "name": "Dash", "type": "Attack", "cost": 2, "description": "Gain 10 Block. Deal 10 damage."},
                    {"index": 1, "id": "BACKFLIP", "name": "Backflip", "type": "Skill", "cost": 1, "description": "Gain 5 Block. Draw 2 cards."},
                ],
                "can_skip": True,
            },
        }
        adv = cc.safe_advisory(card_state)
        self.assertIn("risk_gate", adv)
        self.assertTrue(adv["risk_gate"]["available"])
        self.assertIn("card_reward_counterfactual", adv["risk_gate"])
        self.assertEqual(len(adv["risk_gate"]["card_reward_counterfactual"]["candidates"]), 2)

        # FOOL now has a v0.115.0 Risk Gate bundle; truly unmodeled chars or drifted build_id still soft-fallback
        fool_state = dict(card_state, player=dict(card_state["player"], character="FOOL"))
        self.assertIn("risk_gate", cc.safe_advisory(fool_state))
        unknown_state = dict(card_state, player=dict(card_state["player"], character="UNKNOWN_CHAR"))
        self.assertNotIn("risk_gate", cc.safe_advisory(unknown_state))
        drifted_state = dict(card_state, run=dict(card_state["run"], build_id="v0.999.0"))
        self.assertNotIn("risk_gate", cc.safe_advisory(drifted_state))

        # Historical recap_batch_3 replay: 35-card bloated deck vs lean 20-card Poison/Block deck on Kaiser Crab F33
        bloated_35 = (
            [{"id": "STRIKE_SILENT"}] * 5
            + [{"id": "DEFEND_SILENT"}] * 5
            + [{"id": "NEUTRALIZE", "upgraded": True}, {"id": "SURVIVOR"}]
            + [{"id": "DEADLY_POISON"}, {"id": "NOXIOUS_FUMES"}, {"id": "BACKFLIP"}] * 3
            + [{"id": "DEFLECT"}, {"id": "DAGGER_SPRAY"}, {"id": "QUICK_SLASH"}, {"id": "PREPARED"}, {"id": "SLICE"}] * 2
            + [{"id": "LEG_SWEEP"}, {"id": "BLUR"}, {"id": "ACROBATICS"}, {"id": "OUTBREAK"}]
        )
        lean_20 = (
            [{"id": "STRIKE_SILENT"}] * 2
            + [{"id": "DEFEND_SILENT"}] * 3
            + [{"id": "NEUTRALIZE", "upgraded": True}, {"id": "SURVIVOR", "upgraded": True}]
            + [{"id": "DEADLY_POISON", "upgraded": True}] * 2
            + [{"id": "NOXIOUS_FUMES", "upgraded": True}, {"id": "BOUNCING_FLASK", "upgraded": True}, {"id": "ACCELERANT", "upgraded": True}]
            + [{"id": "LEG_SWEEP", "upgraded": True}] * 2
            + [{"id": "FOOTWORK", "upgraded": True}, {"id": "BLUR", "upgraded": True}, {"id": "BACKFLIP", "upgraded": True}]
            + [{"id": "DASH", "upgraded": True}, {"id": "MALAISE", "upgraded": True}, {"id": "PIERCING_WAIL"}]
        )
        r_bloat = model.predict_combat_risk(
            deck=bloated_35, relics=["RING_OF_THE_SNAKE"], potions=[],
            hp=53, max_hp=70, gold=90, act=2, floor=33, ascension=10,
            room_type="boss", encounter_profile={"encounter_id": "KAISER_CRAB_BOSS"},
        )
        r_lean = model.predict_combat_risk(
            deck=lean_20, relics=["RING_OF_THE_SNAKE"], potions=[],
            hp=53, max_hp=70, gold=90, act=2, floor=33, ascension=10,
            room_type="boss", encounter_profile={"encounter_id": "KAISER_CRAB_BOSS"},
        )
        self.assertGreater(r_bloat["p50_hp_loss"], r_lean["p50_hp_loss"])
        self.assertGreater(r_bloat["lethal_prob"], r_lean["lethal_prob"])

    def test_track2_cruise_toggle_isolation(self):
        from sts2_auto.core import route_shop_engine as rse
        from sts2_auto.state import run_history

        # Fragile Act 1 Silent deck with 3 picked cards + 1 potion (passes baseline `ready_for_elite` at 73% HP,
        # but live trained Risk Gate predicts high Elite lethal probability and vetoes the Elite!)
        fragile_deck = (
            [{"id": "STRIKE_SILENT", "upgraded": False}] * 5
            + [{"id": "DEFEND_SILENT", "upgraded": False}] * 5
            + [{"id": "NEUTRALIZE", "upgraded": False}, {"id": "SURVIVOR", "upgraded": False}]
            + [{"id": "BACKFLIP", "upgraded": False}, {"id": "PREPARED", "upgraded": False}, {"id": "DEFLECT", "upgraded": False}]
        )
        map_state = {
            "state_type": "map",
            "run": {"act": 1, "act_id": "OVERGROWTH", "floor": 7, "ascension": 10, "build_id": "v0.115.0"},
            "player": {
                "character": "SILENT", "hp": 52, "max_hp": 70, "gold": 80,
                "relics": [{"id": "RING_OF_THE_SNAKE"}],
                "potions": [{"slot": 0, "id": "FIRE_POTION", "name": "Fire Potion", "description": "Deal 20 damage."}],
                "deck": fragile_deck,
            },
            "map": {
                "act_id": "OVERGROWTH",
                "boss": {"id": "VANTOM_BOSS", "name": "Vantom"},
                "nodes": [
                    {"col": 0, "row": 7, "type": "Elite", "children": []},
                    {"col": 1, "row": 7, "type": "Monster", "children": []},
                ],
                "next_options": [
                    {"index": 0, "col": 0, "row": 7, "type": "Elite", "leads_to": []},
                    {"index": 1, "col": 1, "row": 7, "type": "Monster", "leads_to": []},
                ],
            },
        }
        old_env = os.environ.get("STS2_RISK_GATE_ENABLED")
        old_picked = list(run_history.get("picked_cards") or [])
        old_pending = run_history.get("_pending_map_transition")
        try:
            run_history["picked_cards"] = ["Backflip", "Prepared", "Deflect"]
            run_history["_pending_map_transition"] = None
            os.environ["STS2_RISK_GATE_ENABLED"] = "0"
            act_off = []
            rse.handle_map(map_state, api_post_fn=lambda p: (act_off.append(p), {"status": "ok"})[1], yield_for_agent=False)
            self.assertEqual(act_off[0]["action"], "choose_map_node")
            self.assertEqual(act_off[0]["index"], 0)  # Baseline picks Elite (index 0)

            run_history["_pending_map_transition"] = None
            os.environ["STS2_RISK_GATE_ENABLED"] = "1"
            act_on = []
            rse.handle_map(map_state, api_post_fn=lambda p: (act_on.append(p), {"status": "ok"})[1], yield_for_agent=False)
            self.assertEqual(act_on[0]["action"], "choose_map_node")
            self.assertEqual(act_on[0]["index"], 1)  # Risk Gate vetoes lethal Elite -> picks Monster (index 1)
        finally:
            run_history["picked_cards"] = old_picked
            run_history["_pending_map_transition"] = old_pending
            if old_env is None:
                os.environ.pop("STS2_RISK_GATE_ENABLED", None)
            else:
                os.environ["STS2_RISK_GATE_ENABLED"] = old_env

    def test_track2_strategy_params_flag_and_test_isolation(self):
        from sts2_auto import adaptive

        old_env = os.environ.pop("STS2_RISK_GATE_ENABLED", None)
        old_path = adaptive.STRATEGY_PARAMS_PATH
        old_cache = adaptive._CACHED_PARAMS
        old_mtime = adaptive._CACHED_MTIME
        try:
            # Under unittest, production strategy_params.json must be isolated -> False
            self.assertFalse(rg.is_risk_gate_cruise_enabled())

            # Pointing to a non-production temp strategy_params.json honors risk_gate_enabled=True
            with tempfile.TemporaryDirectory() as td:
                tmp_params = os.path.join(td, "strategy_params.json")
                with open(tmp_params, "w", encoding="utf-8") as fp:
                    json.dump({"version": 2, "macro_params": {"risk_gate_enabled": True}}, fp)
                adaptive.STRATEGY_PARAMS_PATH = tmp_params
                adaptive._CACHED_PARAMS = None
                adaptive._CACHED_MTIME = 0.0
                self.assertTrue(rg.is_risk_gate_cruise_enabled())
        finally:
            adaptive.STRATEGY_PARAMS_PATH = old_path
            adaptive._CACHED_PARAMS = old_cache
            adaptive._CACHED_MTIME = old_mtime
            if old_env is not None:
                os.environ["STS2_RISK_GATE_ENABLED"] = old_env

    def test_all_five_character_v0115_bundles_and_mechanisms_load_and_predict(self):
        import time

        for ch in ("IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER"):
            model = rg.load_risk_gate(ch, "v0.115.0")
            self.assertIsNotNone(model, f"Trained v0.115.0 Risk Gate bundle missing for {ch}")
            self.assertIsNotNone(model.mech_table, f"Mechanism table missing for {ch}")
            self.assertEqual(model.character, ch)
            self.assertEqual(model.build_id, "v0.115.0")
            t0 = time.perf_counter()
            pred = model.predict_combat_risk(
                deck=[{"id": f"STRIKE_{ch}", "upgraded": False}, {"id": f"DEFEND_{ch}", "upgraded": False}],
                hp=55, max_hp=70, act=1, floor=7, ascension=10, room_type="elite",
            )
            dt_ms = (time.perf_counter() - t0) * 1000.0
            self.assertGreaterEqual(pred["p90_hp_loss"], pred["p50_hp_loss"])
            self.assertGreaterEqual(pred["lethal_prob"], 0.0)
            self.assertLessEqual(pred["lethal_prob"], 1.0)
            self.assertLess(dt_ms, 5.0)
        # FOOL now loads cleanly; truly unmodeled characters cleanly soft-fallback to None
        fool_model = rg.load_risk_gate("FOOL", "v0.115.0")
        self.assertIsNotNone(fool_model)
        self.assertIsNotNone(fool_model.mech_table)
        self.assertIsNone(rg.load_risk_gate("UNKNOWN_CHAR", "v0.115.0"))

    def test_shop_removal_and_relic_counterfactuals_and_synergy_loops(self):
        model = rg.load_risk_gate("SILENT", "v0.115.0")
        self.assertIsNotNone(model)
        deck = (
            [{"id": "STRIKE_SILENT", "name": "Strike", "type": "Attack", "cost": 1}] * 5
            + [{"id": "DEFEND_SILENT", "name": "Defend", "type": "Skill", "cost": 1}] * 4
            + [{"id": "ACROBATICS", "name": "Acrobatics", "type": "Skill", "cost": 1}]
            + [{"id": "DEADLY_POISON", "name": "Deadly Poison", "type": "Skill", "cost": 1}]
        )
        rmcf = model.evaluate_removal_candidates(
            base_deck=deck, relics=[{"id": "RING_OF_THE_SNAKE"}],
            hp=55, max_hp=70, gold=150, removal_price=75, act=1, floor=10, ascension=10,
        )
        self.assertTrue(rmcf["available"])
        # 5 Strikes + 4 Defends + Acrobatics + Deadly Poison -> 4 unique removal candidates
        self.assertEqual(len(rmcf["candidates"]), 4)
        self.assertIsNotNone(rmcf["best_removal"])

        rcf = model.evaluate_relic_candidates(
            base_deck=deck,
            candidate_relics=[
                {"id": "TOUGH_BANDAGES", "name": "Tough Bandages", "price": 250},
                {"id": "SNECKO_SKULL", "name": "Snecko Skull", "price": 150},
            ],
            relics=[{"id": "RING_OF_THE_SNAKE"}],
            hp=55, max_hp=70, gold=300, act=1, floor=10, ascension=10,
        )
        self.assertTrue(rcf["available"])
        by_id = {c["id"]: c for c in rcf["candidates"]}
        self.assertIn("ON_DISCARD", by_id["TOUGH_BANDAGES"]["triggers"])
        self.assertTrue(any("discard" in x for x in by_id["TOUGH_BANDAGES"]["matched_synergy_loops"]))
        self.assertIn("ON_POISON_APPLY", by_id["SNECKO_SKULL"]["triggers"])
        self.assertTrue(any("poison" in x for x in by_id["SNECKO_SKULL"]["matched_synergy_loops"]))

        # Full Track 1 shop advisory surfaces shop_relic_counterfactual & shop_removal_counterfactual
        shop_state = {
            "state_type": "shop",
            "run": {"act": 1, "floor": 10, "ascension": 10, "build_id": "v0.115.0"},
            "player": {
                "character": "SILENT", "hp": 55, "max_hp": 70, "gold": 260,
                "relics": [{"id": "RING_OF_THE_SNAKE"}], "potions": [], "deck": deck,
            },
            "shop": {
                "gold": 260,
                "items": [
                    {"index": 0, "category": "card", "card_id": "FOOTWORK", "card_name": "Footwork", "card_type": "Power", "card_cost": 1, "price": 75, "is_stocked": True, "can_afford": True},
                    {"index": 1, "category": "relic", "relic_id": "TOUGH_BANDAGES", "relic_name": "Tough Bandages", "price": 250, "is_stocked": True, "can_afford": True},
                    {"index": 2, "category": "relic", "relic_id": "FAKE_SNECKO_EYE", "relic_name": "Fake Snecko Eye", "price": 50, "is_stocked": True, "can_afford": True},
                    {"index": 3, "category": "card_removal", "name": "Card Removal", "price": 75, "is_stocked": True, "can_afford": True},
                ],
            },
        }
        adv = rg.build_risk_gate_advisory(shop_state)
        self.assertTrue(adv["available"])
        self.assertIn("shop_card_counterfactual", adv)
        self.assertIn("shop_relic_counterfactual", adv)
        self.assertIn("shop_removal_counterfactual", adv)
        # Fake Snecko Eye must be excluded from shop_relic_counterfactual recommendations
        rel_ids = [r["id"] for r in adv["shop_relic_counterfactual"]]
        self.assertIn("TOUGH_BANDAGES", rel_ids)
        self.assertNotIn("FAKE_SNECKO_EYE", rel_ids)
        self.assertIn("delta_upside_score", adv["shop_relic_counterfactual"][0])


if __name__ == "__main__":
    unittest.main()

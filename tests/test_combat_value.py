import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from scripts import build_combat_value_dataset as bcvd
from scripts import colab_train_combat_value as cv_trainer
from sts2_auto.core import combat_engine as ce
from sts2_auto.core import combat_value as cv


def _make_synthetic_cv_bundle(build_id: str = "v0.115.0", schema_hash: str = "", character: str = "SILENT"):
    """
    Synthetic V_theta bundle:
      - If `pw_dexterity >= 1.5` (Footwork played!) -> predicts 10.0 future HP loss, low lethal prob (-3.0 logit)
      - Else -> predicts 28.0 future HP loss, moderate lethal prob (-0.8 logit)
    """
    dex_idx = cv.COMBAT_VALUE_FEATURE_NAMES.index("pw_dexterity")
    t_loss = cv_trainer.flatten_lgb_tree({
        "split_feature": dex_idx,
        "threshold": 1.5,
        "left_child": {"leaf_value": 28.0},
        "right_child": {"leaf_value": 10.0},
    })
    t_die = cv_trainer.flatten_lgb_tree({
        "split_feature": dex_idx,
        "threshold": 1.5,
        "left_child": {"leaf_value": -0.8},
        "right_child": {"leaf_value": -3.0},
    })
    return {
        "bundle_version": "1.0.0",
        "model_type": "lightgbm_combat_turn_value",
        "build_id": build_id,
        "character": character,
        "feature_schema_hash": schema_hash or cv.compute_combat_value_schema_hash(),
        "feature_names": list(cv.COMBAT_VALUE_FEATURE_NAMES),
        "models": {
            "rem_hp_loss": {"objective": "regression_l1", "init_score": 0.0, "trees": [t_loss]},
            "lethal_prob": {"objective": "binary", "init_score": 0.0, "trees": [t_die]},
        },
    }


class TestCombatValueModel(unittest.TestCase):
    def tearDown(self):
        cv.clear_combat_value_cache()

    def test_feature_encoding_schema_and_zero_enemy_short_circuit(self):
        fdict = cv.encode_turn_state_features(
            act=2,
            floor=24,
            ascension=10,
            round_num=3,
            room_type="boss",
            encounter_id="THE_INSATIABLE_BOSS",
            hp=55,
            max_hp=75,
            potions_count=1,
            player_powers={"DEXTERITY": 2, "NOXIOUS_FUMES": 3, "WEAK": 1},
            enemies=[
                {"id": "THE_INSATIABLE", "hp": 220, "max_hp": 341, "poison": 12, "strength": 3, "sandpit": 3, "weak": 1}
            ],
            deck=[{"id": "FOOTWORK", "type": "Power", "upgraded": True, "description": "Gain 3 Dexterity."}],
        )
        vec = cv.turn_features_to_vector(fdict)
        self.assertEqual(len(vec), len(cv.COMBAT_VALUE_FEATURE_NAMES))
        self.assertEqual(fdict["pw_dexterity"], 2.0)
        self.assertEqual(fdict["pw_noxious_fumes"], 3.0)
        self.assertEqual(fdict["min_enemy_sandpit"], 3.0)
        self.assertEqual(fdict["room_is_boss"], 1.0)

        # Model short-circuits to 0 loss / 0 lethal when 0 enemies survive
        model = cv.CombatValueModel(_make_synthetic_cv_bundle())
        f_dead = cv.encode_turn_state_features(hp=50, max_hp=70, enemies=[])
        pred_dead = model.predict_from_features(f_dead)
        self.assertEqual(pred_dead["pred_rem_hp_loss"], 0.0)
        self.assertEqual(pred_dead["pred_lethal_prob"], 0.0)

    def test_soft_fallback_and_unittest_isolation(self):
        from sts2_auto import adaptive

        self.assertIsNone(cv.CombatValueModel.from_file("/nonexistent/combat_value.json"))
        with tempfile.TemporaryDirectory() as td:
            # Build drift rejects
            p_drift = os.path.join(td, "drift.json")
            with open(p_drift, "w", encoding="utf-8") as fp:
                json.dump(_make_synthetic_cv_bundle(build_id="v0.114.0"), fp)
            self.assertIsNone(cv.CombatValueModel.from_file(p_drift, expected_build_id="v0.115.0"))

            # Schema hash mismatch rejects
            p_bad = os.path.join(td, "bad.json")
            with open(p_bad, "w", encoding="utf-8") as fp:
                json.dump(_make_synthetic_cv_bundle(schema_hash="0000000000000000"), fp)
            self.assertIsNone(cv.CombatValueModel.from_file(p_bad, expected_build_id="v0.115.0"))

        # Test isolation: unset env var under unittest returns False even if production strategy_params changes
        old_env = os.environ.pop("STS2_COMBAT_VALUE_ENABLED", None)
        old_path = adaptive.STRATEGY_PARAMS_PATH
        old_cache = adaptive._CACHED_PARAMS
        old_mtime = adaptive._CACHED_MTIME
        try:
            self.assertFalse(cv.is_combat_value_enabled())
            with tempfile.TemporaryDirectory() as td:
                tmp_p = os.path.join(td, "strategy_params.json")
                with open(tmp_p, "w", encoding="utf-8") as fp:
                    json.dump({"version": 2, "macro_params": {"combat_value_enabled": True}}, fp)
                adaptive.STRATEGY_PARAMS_PATH = tmp_p
                adaptive._CACHED_PARAMS = None
                adaptive._CACHED_MTIME = 0.0
                self.assertTrue(cv.is_combat_value_enabled())
        finally:
            adaptive.STRATEGY_PARAMS_PATH = old_path
            adaptive._CACHED_PARAMS = old_cache
            adaptive._CACHED_MTIME = old_mtime
            if old_env is not None:
                os.environ["STS2_COMBAT_VALUE_ENABLED"] = old_env

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_beam_leaf_reranking_flips_defend_to_footwork_and_preserves_lethal_anticheat(self):
        with tempfile.TemporaryDirectory() as td:
            bpath = os.path.join(td, "combat_value_v0.115.0_silent.json")
            with open(bpath, "w", encoding="utf-8") as fp:
                json.dump(_make_synthetic_cv_bundle(), fp)

            orig_data_dir = cv.DATA_DIR
            old_env = os.environ.get("STS2_COMBAT_VALUE_ENABLED")
            try:
                cv.DATA_DIR = td
                cv.clear_combat_value_cache()

                # Scenario A: Boss attacking for 14 at HP=50, 1 Energy, hand=[Defend+ (8 block), Footwork (+2 Dex)].
                # Pure single-turn heuristic (CV=0) picks Defend+ to avoid 8 HP now;
                # with V_theta (CV=1) valuing pw_dexterity>=2 at -18 future HP & -26% lethal, Beam Search FLIPS to Footwork!
                boss = {
                    "entity_id": "CEREMONIAL_BEAST_0",
                    "id": "CEREMONIAL_BEAST",
                    "name": "Ceremonial Beast",
                    "hp": 250,
                    "max_hp": 262,
                    "block": 0,
                    "is_dead": False,
                    "intents": [{"type": "Attack", "label": "14", "damage": 14, "hits": 1}],
                    "status": [],
                }
                hand = [
                    {"index": 0, "id": "DEFEND_SILENT", "name": "Defend+", "type": "Skill", "cost": 1, "description": "Gain 8 Block.", "target_type": "Self", "can_play": True, "is_upgraded": True},
                    {"index": 1, "id": "FOOTWORK", "name": "Footwork", "type": "Power", "cost": 1, "description": "Gain 2 Dexterity.", "target_type": "Self", "can_play": True},
                ]
                state_a = {
                    "state_type": "boss",
                    "run": {"act": 1, "floor": 17, "ascension": 10, "build_id": "v0.115.0"},
                    "battle": {"round": 1, "room_type": "boss", "encounter_id": "CEREMONIAL_BEAST_BOSS", "is_play_phase": True, "enemies": [boss]},
                    "player": {"character": "SILENT", "hp": 50, "max_hp": 70, "block": 0, "energy": 1, "hand": hand, "deck": hand, "status": []},
                }
                os.environ["STS2_COMBAT_VALUE_ENABLED"] = "0"
                adv_off = ce.build_combat_advisor(state_a)
                cids_off = [s.get("card_id") for s in adv_off["recommended_sequence"] if s.get("action") == "play_card"]
                self.assertEqual(cids_off, ["DEFEND_SILENT"])

                os.environ["STS2_COMBAT_VALUE_ENABLED"] = "1"
                adv_on = ce.build_combat_advisor(state_a)
                cids_on = [s.get("card_id") for s in adv_on["recommended_sequence"] if s.get("action") == "play_card"]
                self.assertEqual(cids_on, ["FOOTWORK"])

                # Scenario B (Anti-cheat): Enemy has 6 HP (1-turn Strike lethal!), hand=[Strike(6), Footwork(+2 Dex)].
                # Even though Footwork triggers V_theta's dex bonus, guaranteed 1-turn lethal MUST win!
                low_en = dict(boss, hp=6, intents=[{"type": "Buff", "label": ""}])
                hand_b = [
                    {"index": 0, "id": "STRIKE_SILENT", "name": "Strike", "type": "Attack", "cost": 1, "description": "Deal 6 damage.", "target_type": "AnyEnemy", "can_play": True},
                    {"index": 1, "id": "FOOTWORK", "name": "Footwork", "type": "Power", "cost": 1, "description": "Gain 2 Dexterity.", "target_type": "Self", "can_play": True},
                ]
                state_b = {
                    "state_type": "boss",
                    "run": {"act": 1, "floor": 17, "ascension": 10, "build_id": "v0.115.0"},
                    "battle": {"round": 8, "room_type": "boss", "encounter_id": "CEREMONIAL_BEAST_BOSS", "is_play_phase": True, "enemies": [low_en]},
                    "player": {"character": "SILENT", "hp": 70, "max_hp": 70, "block": 0, "energy": 1, "hand": hand_b, "deck": hand_b, "status": []},
                }
                adv_b = ce.build_combat_advisor(state_b)
                self.assertTrue(adv_b["has_guaranteed_lethal"])
                cids_b = [s.get("card_id") for s in adv_b["recommended_sequence"] if s.get("action") == "play_card"]
                self.assertEqual(cids_b, ["STRIKE_SILENT"])
            finally:
                cv.DATA_DIR = orig_data_dir
                cv.clear_combat_value_cache()
                if old_env is None:
                    os.environ.pop("STS2_COMBAT_VALUE_ENABLED", None)
                else:
                    os.environ["STS2_COMBAT_VALUE_ENABLED"] = old_env

    def test_dataset_builder_seed_grouping_and_dedup(self):
        with tempfile.TemporaryDirectory() as td:
            jpath = os.path.join(td, "turns.jsonl")
            out_dir = os.path.join(td, "ds")
            tar_p = os.path.join(td, "ds.tar.gz")
            recs = []
            for s_idx in range(30):
                seed = f"seed_cv_{s_idx:03d}"
                for rnd in (1, 2):
                    recs.append({
                        "record_type": "combat_turn_snapshot",
                        "build_id": "v0.115.0",
                        "seed": seed,
                        "character": "SILENT",
                        "policy_tag": "test",
                        "combat_idx": 0,
                        "snapshot": {
                            "act": 1, "floor": 5, "ascension": 10, "round_num": rnd,
                            "room_type": "monster", "encounter_id": "NIBBITS_NORMAL",
                            "hp": 60 - rnd * 3, "max_hp": 70, "potions_count": 1,
                            "player_powers": {"DEXTERITY": 2 if rnd == 2 else 0},
                            "enemies": [{"id": "NIBBIT", "hp": 30, "max_hp": 42, "poison": 0, "strength": 0}],
                            "deck_summary": {"deck_size": 14, "deck_upgraded_ratio": 0.2},
                        },
                        "rem_hp_loss": 8 - rnd * 2,
                        "died": False,
                        "rem_turns": 3 - rnd,
                    })
            # Duplicate first record to confirm dedup
            recs.append(recs[0])
            with open(jpath, "w", encoding="utf-8") as fp:
                for r in recs:
                    fp.write(json.dumps(r) + "\n")

            man = bcvd.build_dataset_directory([jpath], out_dir, character="SILENT", build_id="v0.115.0", tar_path=tar_p)
            self.assertEqual(man["total_rows"], 60)
            self.assertEqual(man["feature_schema_hash"], cv.compute_combat_value_schema_hash())
            self.assertTrue(os.path.isfile(tar_p))
            # Zero seed leakage across splits
            seen_seeds = {}
            for sp in ("train", "val", "test"):
                with open(os.path.join(out_dir, f"{sp}.csv"), "r", encoding="utf-8") as fp:
                    lines = fp.read().splitlines()[1:]
                    for ln in lines:
                        sd = ln.split(",")[0]
                        if sd in seen_seeds:
                            self.assertEqual(seen_seeds[sd], sp)
                        seen_seeds[sd] = sp

    def test_target_equivalence_dedup_and_short_hallway_horizon_gate(self):
        # Synthetic tree that spuriously rewards lower max_enemy_hp (simulating KIN_PRIEST vs KIN_FOLLOWER confounding)
        max_hp_idx = cv.COMBAT_VALUE_FEATURE_NAMES.index("max_enemy_hp")
        t_confound = cv_trainer.flatten_lgb_tree({
            "split_feature": max_hp_idx,
            "threshold": 180.0,
            "left_child": {"leaf_value": 10.0},
            "right_child": {"leaf_value": 45.0},
        })
        t_die = cv_trainer.flatten_lgb_tree({"leaf_value": -2.0})
        bundle = {
            "bundle_version": "1.0.0",
            "model_type": "lightgbm_combat_turn_value",
            "build_id": "v0.115.0",
            "character": "SILENT",
            "feature_schema_hash": cv.compute_combat_value_schema_hash(),
            "feature_names": list(cv.COMBAT_VALUE_FEATURE_NAMES),
            "models": {
                "rem_hp_loss": {"objective": "regression_l1", "init_score": 0.0, "trees": [t_confound]},
                "lethal_prob": {"objective": "binary", "init_score": 0.0, "trees": [t_die]},
            },
        }
        model = cv.CombatValueModel(bundle)
        player = {"character": "SILENT", "hp": 50, "max_hp": 70, "block": 0, "energy": 3, "deck": [], "status": [], "potions": []}
        boss_state = {
            "state_type": "boss",
            "run": {"act": 1, "floor": 17, "ascension": 10, "build_id": "v0.115.0"},
            "battle": {
                "round": 1, "room_type": "boss", "encounter_id": "THE_KIN_BOSS",
                "enemies": [
                    {"id": "KIN_PRIEST", "hp": 190, "max_hp": 190, "block": 0},
                    {"id": "KIN_FOLLOWER", "hp": 50, "max_hp": 50, "block": 0},
                ],
            },
        }
        # Two leaves with identical unblk=0 & total_enemy_hp=224, differing ONLY in target split:
        # Leaf 1 focuses KIN_FOLLOWER (higher deterministic h_sc=158); Leaf 2 pokes KIN_PRIEST (h_sc=149, max_hp=174).
        leaf_focus_follower = {
            "_score": 158.0, "_unblk": 0, "plan_steps": [], "block": 0, "str": 0, "dex": 0, "focus": 0,
            "afterimage": 0, "plating_delta": 0, "next_turn_energy": 0,
            "enemies": [
                {"id": "KIN_PRIEST", "hp": 190, "init_hp": 190, "block": 0, "poison": 0, "weak": 0, "vuln": 0, "is_minion": False},
                {"id": "KIN_FOLLOWER", "hp": 34, "init_hp": 50, "block": 0, "poison": 0, "weak": 0, "vuln": 0, "is_minion": False},
            ],
        }
        leaf_poke_priest = {
            "_score": 149.0, "_unblk": 0, "plan_steps": [], "block": 0, "str": 0, "dex": 0, "focus": 0,
            "afterimage": 0, "plating_delta": 0, "next_turn_energy": 0,
            "enemies": [
                {"id": "KIN_PRIEST", "hp": 174, "init_hp": 190, "block": 0, "poison": 0, "weak": 0, "vuln": 0, "is_minion": False},
                {"id": "KIN_FOLLOWER", "hp": 50, "init_hp": 50, "block": 0, "poison": 0, "weak": 0, "vuln": 0, "is_minion": False},
            ],
        }
        chosen, _, diag = model.rerank_beam_leaves(
            [leaf_focus_follower, leaf_poke_priest], state=boss_state, player=player, round_num=1
        )
        self.assertIs(chosen, leaf_focus_follower)
        self.assertEqual(diag.get("short_circuit"), "single_strategic_group")

        # Short hallway monster (< 90 total enemy HP) short-circuits cleanly via horizon gate
        short_state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 2, "ascension": 10, "build_id": "v0.115.0"},
            "battle": {
                "round": 1, "room_type": "monster", "encounter_id": "FUZZY_WURM_CRAWLER_WEAK",
                "enemies": [{"id": "FUZZY_WURM_CRAWLER", "hp": 45, "max_hp": 45, "block": 0}],
            },
        }
        chosen_s, _, diag_s = model.rerank_beam_leaves(
            [leaf_focus_follower, leaf_poke_priest], state=short_state, player=player, round_num=1
        )
        self.assertIs(chosen_s, leaf_focus_follower)
        self.assertEqual(diag_s.get("short_circuit"), "short_hallway_horizon_gate")

    def test_live_silent_v0115_bundle_integrity_monotonicity_and_latency(self):
        import time

        model = cv.load_combat_value_model("SILENT", "v0.115.0")
        self.assertIsNotNone(model, "Trained Silent v0.115.0 combat value bundle must exist and load")
        self.assertEqual(model.feature_schema_hash, cv.compute_combat_value_schema_hash())
        self.assertEqual(model.build_id, "v0.115.0")
        self.assertEqual(model.character, "SILENT")
        self.assertGreater(len(model.loss_model.trees), 50)
        self.assertIsNotNone(model.lethal_model)

        # Monotonic sanity check on Act 1 Boss: healthy player + Footwork + poisoned half-HP boss << low-HP no-power full-HP boss
        f_bad = cv.encode_turn_state_features(
            act=1, floor=17, ascension=10, round_num=1, room_type="boss", encounter_id="CEREMONIAL_BEAST_BOSS",
            hp=30, max_hp=65, player_powers={},
            enemies=[{"id": "CEREMONIAL_BEAST", "hp": 250, "max_hp": 262, "strength": 2}],
        )
        f_good = cv.encode_turn_state_features(
            act=1, floor=17, ascension=10, round_num=4, room_type="boss", encounter_id="CEREMONIAL_BEAST_BOSS",
            hp=60, max_hp=65, player_powers={"DEXTERITY": 3, "AFTERIMAGE": 1, "NOXIOUS_FUMES": 3},
            enemies=[{"id": "CEREMONIAL_BEAST", "hp": 90, "max_hp": 262, "poison": 18, "weak": 2}],
        )
        p_bad = model.predict_from_features(f_bad)
        p_good = model.predict_from_features(f_good)
        self.assertGreater(p_bad["pred_lethal_prob"], p_good["pred_lethal_prob"] + 0.30)
        self.assertGreater(p_bad["pred_rem_hp_loss"], p_good["pred_rem_hp_loss"])

        # Pure stdlib inference latency must stay well below 1.0 ms/call
        t0 = time.perf_counter()
        for _ in range(200):
            model.predict_from_features(f_bad)
        avg_ms = (time.perf_counter() - t0) * 1000.0 / 200.0
        self.assertLess(avg_ms, 1.0)

    def test_all_five_character_67dim_bundles_and_class_resource_adapters(self):
        import time
        from scripts import headless_sampler as hs

        # 1. All 6 characters (including FOOL) load cleanly on universal 67-dim schema with sub-ms latency
        self.assertEqual(len(cv.COMBAT_VALUE_FEATURE_NAMES), 67)
        for ch in ("IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER", "FOOL"):
            model = cv.load_combat_value_model(ch, "v0.115.0")
            self.assertIsNotNone(model, f"67-dim Combat Value bundle missing for {ch}")
            self.assertEqual(model.feature_schema_hash, cv.compute_combat_value_schema_hash())
            f_state = cv.encode_turn_state_features(
                act=1, floor=17, ascension=10, round_num=1, room_type="boss",
                encounter_id="CEREMONIAL_BEAST_BOSS", hp=55, max_hp=75,
                player_stars=3 if ch == "REGENT" else 0,
                orb_count=3 if ch == "DEFECT" else 0,
                orb_frost_count=2 if ch == "DEFECT" else 0,
                orb_dark_max_evoke=18 if ch == "DEFECT" else 0,
                osty_hp=12 if ch == "NECROBINDER" else 0,
                enemies=[{"id": "CEREMONIAL_BEAST", "hp": 250, "max_hp": 262, "doom": 20 if ch == "NECROBINDER" else 0}],
            )
            t0 = time.perf_counter()
            pred = model.predict_from_features(f_state)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            self.assertGreaterEqual(pred["pred_rem_hp_loss"], 0.0)
            self.assertGreaterEqual(pred["pred_lethal_prob"], 0.0)
            self.assertLessEqual(pred["pred_lethal_prob"], 1.0)
            self.assertLess(dt_ms, 5.0)

        # 2. Headless adapter regressions: Regent X-star-cost, Defect orb keys/empty slots, Necrobinder Osty ID
        hyd = hs.CatalogHydrator({
            "build_id": "v0.115.0",
            "cards": [{"id": "TEST_X_STAR", "name": "Star X", "type": "Attack", "base": {"cost": "1", "star_cost": "X", "description": "Deal 5 damage."}}],
        })
        c_x = hyd.hydrate_card({"id": "TEST_X_STAR", "cost": 1, "star_cost": "X"}, in_combat=True)
        self.assertEqual(c_x.get("star_cost"), "X")

        p_def_empty = hs.adapt_player({"player": {"id": "DEFECT", "hp": 60, "max_hp": 75}}, hyd, in_combat=True)
        self.assertEqual(p_def_empty.get("orb_slots"), 3)
        self.assertEqual(p_def_empty.get("orb_empty_slots"), 3)

        p_def_orbs = hs.adapt_player({
            "player": {"id": "DEFECT", "hp": 60, "max_hp": 75},
            "orbs": [{"index": 0, "name": "Lightning", "type": "Lightning", "passive": 3, "evoke": 8}],
            "orb_slots": 3,
        }, hyd, in_combat=True)
        self.assertEqual(p_def_orbs["orbs"][0]["id"], "LIGHTNING")
        self.assertEqual(p_def_orbs["orbs"][0]["passive_val"], 3)
        self.assertEqual(p_def_orbs["orbs"][0]["evoke_val"], 8)
        self.assertEqual(p_def_orbs["orb_empty_slots"], 2)

        p_necro = hs.adapt_player({
            "player": {"id": "NECROBINDER", "hp": 50, "max_hp": 66},
            "osty": {"name": "奥斯提", "hp": 14, "max_hp": 14, "block": 3, "alive": True},
        }, hyd, in_combat=True)
        self.assertEqual(p_necro["pets"][0]["id"], "OSTY")
        self.assertEqual(p_necro["osty_hp"], 14)


if __name__ == "__main__":
    unittest.main()

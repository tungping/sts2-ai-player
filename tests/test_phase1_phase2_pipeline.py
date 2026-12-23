import copy
import json
import os
import tempfile
import unittest

import autoplay
from scripts.compile_mechanisms import (
    compile_catalog,
    export_llm_review_batch,
    merge_llm_patch,
)
from scripts.validate_mechanisms import validate_mechanism_table
from sts2_auto.core.feature_encoder import (
    FEATURE_NAMES,
    compose_card_with_enchantment,
    compute_feature_schema_hash,
    encode_state_features,
    feature_dict_to_vector,
)
from sts2_auto.core.telemetry_logger import (
    is_telemetry_blocked_by_test,
    record_combat_outcome,
    record_macro_decision,
)
from sts2_auto.state import reset_run_history, run_history


def _sample_sts2_catalog():
    return {
        "status": "ok",
        "build_id": "v0.115.0",
        "cards": [
            {
                "id": "BACKFLIP",
                "name": "Backflip",
                "type": "Skill",
                "rarity": "Common",
                "pool": "SILENT",
                "is_colorless": False,
                "target_type": "Self",
                "base": {
                    "id": "BACKFLIP",
                    "name": "Backflip",
                    "type": "Skill",
                    "rarity": "Common",
                    "pool": "SILENT",
                    "cost": "1",
                    "description": "Gain 5 Block. Draw 2 cards.",
                    "keywords": [],
                },
                "upgraded": {
                    "id": "BACKFLIP",
                    "name": "Backflip+",
                    "type": "Skill",
                    "rarity": "Common",
                    "pool": "SILENT",
                    "cost": "1",
                    "description": "Gain 8 Block. Draw 2 cards.",
                    "keywords": [],
                },
            },
            {
                "id": "DEADLY_POISON",
                "name": "Deadly Poison",
                "type": "Skill",
                "rarity": "Common",
                "pool": "SILENT",
                "is_colorless": False,
                "target_type": "AnyEnemy",
                "base": {
                    "id": "DEADLY_POISON",
                    "name": "Deadly Poison",
                    "type": "Skill",
                    "cost": "1",
                    "description": "Apply 5 Poison.",
                    "keywords": [],
                },
                "upgraded": {
                    "id": "DEADLY_POISON",
                    "name": "Deadly Poison+",
                    "type": "Skill",
                    "cost": "1",
                    "description": "Apply 7 Poison.",
                    "keywords": [],
                },
            },
            {
                "id": "SURVIVOR",
                "name": "Survivor",
                "type": "Skill",
                "rarity": "Basic",
                "pool": "SILENT",
                "is_colorless": False,
                "target_type": "Self",
                "base": {
                    "id": "SURVIVOR",
                    "name": "Survivor",
                    "type": "Skill",
                    "cost": "1",
                    "description": "Gain 8 Block. Discard 1 card.",
                    "keywords": [],
                },
                "upgraded": {
                    "id": "SURVIVOR",
                    "name": "Survivor+",
                    "type": "Skill",
                    "cost": "1",
                    "description": "Gain 11 Block. Discard 1 card.",
                    "keywords": [],
                },
            },
            {
                "id": "REFLEX",
                "name": "Reflex",
                "type": "Skill",
                "rarity": "Uncommon",
                "pool": "SILENT",
                "is_colorless": False,
                "target_type": "Self",
                "base": {
                    "id": "REFLEX",
                    "name": "Reflex",
                    "type": "Skill",
                    "cost": "0",
                    "description": "Sly. Draw 2 cards.",
                    "keywords": [{"name": "Sly"}],
                },
                "upgraded": None,
            },
            {
                "id": "BLADE_DANCE",
                "name": "Blade Dance",
                "type": "Skill",
                "rarity": "Common",
                "pool": "SILENT",
                "is_colorless": False,
                "target_type": "Self",
                "base": {
                    "id": "BLADE_DANCE",
                    "name": "Blade Dance",
                    "type": "Skill",
                    "cost": "1",
                    "description": "Add 3 Shivs into your hand.",
                    "keywords": [],
                },
                "upgraded": {
                    "id": "BLADE_DANCE",
                    "name": "Blade Dance+",
                    "type": "Skill",
                    "cost": "1",
                    "description": "Add 4 Shivs into your hand.",
                    "keywords": [],
                },
            },
            {
                "id": "SCOURGE",
                "name": "Scourge",
                "type": "Skill",
                "rarity": "Common",
                "pool": "NECROBINDER",
                "is_colorless": False,
                "target_type": "AnyEnemy",
                "base": {
                    "id": "SCOURGE",
                    "name": "Scourge",
                    "type": "Skill",
                    "cost": "1",
                    "description": "Apply 13 Doom.",
                    "keywords": [],
                },
                "upgraded": None,
            },
        ],
        "relics": [
            {
                "id": "BURNING_BLOOD",
                "name": "Burning Blood",
                "rarity": "Starter",
                "pool": "IRONCLAD",
                "description": "At the end of combat, heal 6 HP.",
            },
            {
                "id": "RING_OF_THE_SNAKE",
                "name": "Ring of the Snake",
                "rarity": "Starter",
                "pool": "SILENT",
                "description": "At the start of each combat, draw 2 additional cards.",
            },
        ],
        "enchantments": [
            {
                "id": "SPIRAL",
                "name": "Spiral",
                "description": "Gain Replay 1.",
                "is_stackable": False,
            },
            {
                "id": "SWIFT",
                "name": "Swift",
                "description": "Draw 1 card.",
                "is_stackable": False,
            },
            {
                "id": "INSTINCT",
                "name": "Instinct",
                "description": "Double damage dealt by this card.",
                "is_stackable": False,
            },
            {
                "id": "SOULS_POWER",
                "name": "Soul's Power",
                "description": "Remove Exhaust from this card.",
                "is_stackable": False,
            },
        ],
    }


class TestMechanismCompilerAndValidator(unittest.TestCase):
    def test_compile_and_validate_silent_pool(self):
        catalog = _sample_sts2_catalog()
        table = compile_catalog(catalog, pool_filter="SILENT")
        self.assertIn("BACKFLIP::base", table["cards"])
        self.assertIn("BACKFLIP::upgraded", table["cards"])
        self.assertIn("DEADLY_POISON::base", table["cards"])
        self.assertNotIn("SCOURGE::base", table["cards"])

        # Poison timing must be ENEMY_SOT
        dp_effs = table["cards"]["DEADLY_POISON::base"]["mechanisms"][0]["effects"]
        self.assertEqual(dp_effs[0]["action"], "APPLY_POISON")
        self.assertEqual(dp_effs[0]["timing"], "ENEMY_SOT")

        # Reflex Sly keyword creates ON_DISCARD consumer hook
        ref_triggers = [m["trigger"] for m in table["cards"]["REFLEX::base"]["mechanisms"]]
        self.assertIn("ON_DISCARD", ref_triggers)

        # Full anti-hallucination validation passes with 0 errors
        errs = validate_mechanism_table(table, catalog=catalog)
        self.assertEqual(errs, [])

    def test_doom_uses_enemy_eot_timing(self):
        catalog = _sample_sts2_catalog()
        table = compile_catalog(catalog, pool_filter="ALL")
        scourge_effs = table["cards"]["SCOURGE::base"]["mechanisms"][0]["effects"]
        self.assertEqual(scourge_effs[0]["action"], "APPLY_DOOM")
        self.assertEqual(scourge_effs[0]["timing"], "ENEMY_EOT")
        self.assertEqual(validate_mechanism_table(table, catalog=catalog), [])

    def test_validator_catches_hallucination_and_bad_timing(self):
        catalog = _sample_sts2_catalog()
        table = compile_catalog(catalog, pool_filter="SILENT")

        # Tamper pure-atomic block value and poison timing
        bad = copy.deepcopy(table)
        bad["cards"]["BACKFLIP::base"]["mechanisms"][0]["effects"][0]["amount"] = 99
        bad["cards"]["DEADLY_POISON::base"]["mechanisms"][0]["effects"][0]["timing"] = "ENEMY_EOT"

        errs = validate_mechanism_table(bad, catalog=catalog)
        self.assertTrue(any("pure-atomic block 5 missing" in e for e in errs))
        self.assertTrue(any("APPLY_POISON must use timing='ENEMY_SOT'" in e for e in errs))

    def test_llm_review_export_and_merge_preserves_meta(self):
        catalog = _sample_sts2_catalog()
        catalog["relics"].append(
            {
                "id": "MYSTIC_TEST_RELIC",
                "name": "Mystic Test Relic",
                "rarity": "Rare",
                "pool": "RELIC_POOL.SHARED_RELIC_POOL",
                "description": "Whenever you discard 3 cards in one turn, draw 1 card.",
            }
        )
        table = compile_catalog(catalog, pool_filter="SILENT")
        # Built-in Silent starter relic is deterministically modeled
        self.assertFalse(table["relics"]["RING_OF_THE_SNAKE"]["fallback"]["has_unmodeled_mechanic"])
        batch = export_llm_review_batch(table)
        self.assertIn("MYSTIC_TEST_RELIC", batch["relics"])

        patch = {
            "relics": {
                "MYSTIC_TEST_RELIC": {
                    "meta": {"id": "HACKED_META"},
                    "mechanisms": [
                        {
                            "scope": "PERSISTENT_COMBAT",
                            "trigger": "ON_DISCARD",
                            "trigger_filter": "NONE",
                            "conditions": ["DISCARD_COUNT_3"],
                            "effects": [
                                {
                                    "action": "DRAW_CARD",
                                    "target": "SELF",
                                    "subtype": "NONE",
                                    "amount": 1,
                                    "scaling": "FIXED",
                                    "timing": "NOW",
                                }
                            ],
                        }
                    ],
                    "fallback": {"has_unmodeled_mechanic": False},
                }
            }
        }
        merged, cnt = merge_llm_patch(table, patch)
        self.assertEqual(cnt, 1)
        # Ground-truth meta must never be overwritten by LLM patch
        self.assertEqual(merged["relics"]["MYSTIC_TEST_RELIC"]["meta"]["id"], "MYSTIC_TEST_RELIC")
        self.assertFalse(merged["relics"]["MYSTIC_TEST_RELIC"]["fallback"]["has_unmodeled_mechanic"])
        self.assertEqual(validate_mechanism_table(merged, catalog=catalog), [])

    def test_live_silent_v0115_mechanism_table_integrity(self):
        table_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "sts2_auto",
            "data",
            "mechanisms_v0.115.0_silent.json",
        )
        self.assertTrue(os.path.exists(table_path))
        with open(table_path, "r", encoding="utf-8") as fp:
            table = json.load(fp)
        self.assertEqual(validate_mechanism_table(table), [])
        silent_pending = export_llm_review_batch(table, pool_only="SILENT")
        self.assertEqual(silent_pending["counts"]["cards"], 0)
        self.assertEqual(silent_pending["counts"]["relics"], 0)
        self.assertEqual(silent_pending["counts"]["enchantments"], 0)


class TestFeatureEncoder(unittest.TestCase):
    def test_enchantment_composition_and_synergy_features(self):
        catalog = _sample_sts2_catalog()
        table = compile_catalog(catalog, pool_filter="SILENT")

        # Compose Backflip with SPIRAL (Replay 1) and SWIFT (+1 draw)
        bf_spiral = compose_card_with_enchantment(table["cards"]["BACKFLIP::base"], table["enchantments"]["SPIRAL"])
        self.assertEqual(bf_spiral["meta"]["replay"], 1)
        self.assertIn("REPLAY", bf_spiral["meta"]["keywords"])

        deck = [
            {"id": "STRIKE_SILENT", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."},
            {"id": "DEFEND_SILENT", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block."},
            {"id": "BACKFLIP", "name": "Backflip+", "is_upgraded": True, "enchantment": "SPIRAL"},
            {"id": "SURVIVOR", "name": "Survivor"},
            {"id": "REFLEX", "name": "Reflex"},
            {"id": "DEADLY_POISON", "name": "Deadly Poison+"},
            {"id": "BLADE_DANCE", "name": "Blade Dance"},
        ]
        feats = encode_state_features(
            deck,
            relics=[{"id": "RING_OF_THE_SNAKE"}],
            potions=[{"id": "SKILL_POTION", "can_use_in_combat": True}],
            hp=52,
            max_hp=70,
            gold=180,
            act=3,
            floor=48,
            ascension=10,
            room_type="boss",
            encounter_profile={"encounter_id": "AEONGLASS_BOSS", "summary": "Withering Presence adds Wither"},
            mech_table=table,
        )
        vec = feature_dict_to_vector(feats)
        self.assertEqual(len(vec), len(FEATURE_NAMES))
        self.assertEqual(len(compute_feature_schema_hash()), 16)

        # Replay 1 doubles Backflip+ block (8*2=16) + Defend (5) + Survivor (8) = 29 / 7
        self.assertAlmostEqual(feats["avg_blk_per_card"], 29.0 / 7.0, places=2)
        self.assertEqual(feats["replay_total"], 1.0)
        self.assertGreaterEqual(feats["loop_discard_synergy"], 1.0)
        self.assertEqual(feats["enc_anti_spam"], 1.0)
        self.assertEqual(feats["enc_status_pollution"], 1.0)
        self.assertGreater(feats["deck_size_x_pollution"], 0.0)


class TestTelemetryLoggerAndHook(unittest.TestCase):
    def test_prod_telemetry_is_blocked_during_unittest(self):
        self.assertTrue(is_telemetry_blocked_by_test(None))
        res = record_combat_outcome(
            build_id="v0.115.0",
            seed="TESTSEED",
            character="SILENT",
            ascension=10,
            policy_tag="live_smart",
            act=1,
            floor=3,
            room_type="monster",
            encounter_id="TEST_ENC",
            enemies=[],
            hp_before=70,
            max_hp=70,
            gold=99,
            deck=[],
            relics=[],
            potions_before=[],
            hp_after=65,
        )
        self.assertIsNone(res)

    def test_combat_and_macro_jsonl_emission_in_isolated_dir(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rec = record_combat_outcome(
                build_id="v0.115.0",
                seed="SEED123",
                character="IRONCLAD",
                ascension=10,
                policy_tag="headless_heuristic",
                act=1,
                floor=6,
                room_type="elite",
                encounter_id="TERROR_EEL",
                enemies=[{"entity_id": "TERROR_EEL", "max_hp": 140}],
                hp_before=72,
                max_hp=80,
                gold=120,
                deck=[{"id": "BASH", "is_upgraded": True, "enchantment": "SWIFT"}],
                relics=[{"id": "BURNING_BLOOD"}],
                potions_before=[{"id": "FLEX_POTION"}, {"id": "FIRE_POTION"}],
                hp_after=60,
                potions_after=[{"id": "FLEX_POTION"}],
                turns=4,
                died=False,
                telemetry_dir=tmpdir,
            )
            self.assertIsNotNone(rec)
            # Raw delta 12 + Burning Blood post-combat heal 6 => net combat HP loss 18
            self.assertEqual(rec["raw_hp_delta"], 12)
            self.assertEqual(rec["post_combat_heal_est"], 6)
            self.assertEqual(rec["combat_hp_loss"], 18)
            self.assertEqual(rec["potions_used"], ["FIRE_POTION"])
            self.assertEqual(rec["deck"], [{"id": "BASH", "upgraded": True, "enchantment": "SWIFT"}])

            mrec = record_macro_decision(
                build_id="v0.115.0",
                seed="SEED123",
                character="IRONCLAD",
                ascension=10,
                policy_tag="headless_heuristic",
                act=1,
                floor=6,
                screen_type="card_reward",
                hp=60,
                max_hp=80,
                gold=145,
                deck=[{"id": "BASH", "is_upgraded": True}],
                relics=["BURNING_BLOOD"],
                potions=["FLEX_POTION"],
                candidates=["SHRUG_IT_OFF", "POMMEL_STRIKE", "HEADBUTT", "SKIP"],
                chosen="SHRUG_IT_OFF",
                decision_source="heuristic",
                telemetry_dir=tmpdir,
            )
            self.assertIsNotNone(mrec)
            path = os.path.join(tmpdir, "telemetry_v0.115.0_headless_heuristic.jsonl")
            with open(path, "r", encoding="utf-8") as fp:
                lines = [json.loads(line) for line in fp if line.strip()]
            self.assertEqual(len(lines), 2)
            self.assertEqual(lines[0]["record_type"], "combat_outcome")
            self.assertEqual(lines[1]["record_type"], "macro_decision")

    def test_autoplay_combat_snapshot_emits_on_victory_and_death(self):
        reset_run_history()
        run_history["game_version"] = "v0.115.0"
        run_history["seed"] = "SNAPSEED"
        run_history["character"] = "SILENT"
        run_history["ascension"] = 10
        run_history["autonomy_mode"] = "ooc_only"
        run_history["act"] = 1
        run_history["floor"] = 5

        with tempfile.TemporaryDirectory() as tmpdir:
            prev_dir = os.environ.get("STS2_TELEMETRY_DIR")
            os.environ["STS2_TELEMETRY_DIR"] = tmpdir
            try:
                combat_state = {
                    "state_type": "monster",
                    "run": {"build_id": "v0.115.0", "seed": "SNAPSEED", "ascension": 10},
                    "player": {
                        "character": "SILENT",
                        "hp": 64,
                        "max_hp": 70,
                        "gold": 88,
                        "deck": [{"id": "BACKFLIP", "name": "Backflip"}],
                        "relics": [{"id": "RING_OF_THE_SNAKE"}],
                        "potions": [{"id": "SKILL_POTION"}],
                    },
                    "battle": {
                        "round": 1,
                        "enemies": [{"entity_id": "SLUDGE_SPINNER", "name": "Sludge Spinner", "hp": 45, "max_hp": 45}],
                    },
                }
                autoplay._update_combat_journal_snapshot(combat_state)
                # Round 3 advance
                combat_state["battle"]["round"] = 3
                autoplay._update_combat_journal_snapshot(combat_state)
                # Exit to game_over (defeat)
                death_state = {
                    "state_type": "game_over",
                    "run": {"build_id": "v0.115.0", "seed": "SNAPSEED", "ascension": 10},
                    "player": {"character": "SILENT", "hp": 0, "max_hp": 70, "potions": []},
                    "game_over": {"victory": False},
                }
                autoplay._update_combat_journal_snapshot(death_state)
            finally:
                if prev_dir is None:
                    os.environ.pop("STS2_TELEMETRY_DIR", None)
                else:
                    os.environ["STS2_TELEMETRY_DIR"] = prev_dir

            out_path = os.path.join(tmpdir, "telemetry_v0.115.0_live_ooc_human.jsonl")
            self.assertTrue(os.path.exists(out_path))
            with open(out_path, "r", encoding="utf-8") as fp:
                recs = [json.loads(l) for l in fp if l.strip()]
            self.assertEqual(len(recs), 1)
            self.assertTrue(recs[0]["died"])
            self.assertEqual(recs[0]["turns"], 3)
            self.assertEqual(recs[0]["combat_hp_loss"], 64)
            self.assertEqual(recs[0]["potions_used"], ["SKILL_POTION"])


if __name__ == "__main__":
    unittest.main()

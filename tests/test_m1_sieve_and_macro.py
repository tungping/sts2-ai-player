"""
Milestone 1 Acceptance Test Suite:
Atomic Regular Expression Sieve, Dual-Track Session Cache, and Adaptive Macro Pruning.

Covers the 5 hard criteria from IMPLEMENTATION_PLAN.md for M1 (v2.1.0):
1. test_1_atomic_combat_sieve_and_borrowed_time
2. test_2_conditional_infection_and_functional_draft_split
3. test_3_upgrade_skeleton_diff
4. test_4_session_cache_seed_reset_and_dual_track
5. test_5_adaptive_macro_only_and_zero_sts1_terms
"""

import json
import os
import re
import tempfile
import time
import unittest
from unittest.mock import patch

import sts2_auto
from sts2_auto.core.semantic_sieve import sieve_card_text, diff_card_upgrade
from sts2_auto.core.session_cache import SessionCache, compute_combat_state_bucket
import sts2_auto.adaptive as adaptive


class TestM1SieveAndMacro(unittest.TestCase):

    def setUp(self):
        self.sleep_patcher = patch("time.sleep", return_value=None)
        self.sleep_patcher.start()

    def tearDown(self):
        self.sleep_patcher.stop()

    def test_1_atomic_combat_sieve_and_borrowed_time(self):
        """
        Criterion 1:
        Input Strike, Defend, Bash, Venerate (Star gen), Bodyguard (Summon Osty),
        Borrowed Time ('Gain 4 Energy. Cards cost an additional 1 Energy this turn.')
        with in_combat=True:
        Assert is_pure_atomic == True and residual_clauses == [].
        Borrowed Time accurately extracts energy_gain=4, turn_cost_delta=1.
        Also verifies bracket dynamic truth value priority extraction.
        """
        # 1. Strike
        strike = {"id": "STRIKE", "name": "Strike", "type": "Attack", "cost": 1, "description": "Deal 6 damage."}
        s_res = sieve_card_text(strike, in_combat=True)
        self.assertTrue(s_res["is_pure_atomic"], f"Strike should be pure atomic: {s_res}")
        self.assertEqual(s_res["residual_clauses"], [])
        self.assertEqual(s_res["atomic"]["damage"], 6)
        self.assertEqual(s_res["atomic"]["hits"], 1)

        # 2. Defend
        defend = {"id": "DEFEND", "name": "Defend", "type": "Skill", "cost": 1, "description": "Gain 5 Block."}
        d_res = sieve_card_text(defend, in_combat=True)
        self.assertTrue(d_res["is_pure_atomic"])
        self.assertEqual(d_res["residual_clauses"], [])
        self.assertEqual(d_res["atomic"]["block"], 5)

        # 3. Bash
        bash = {"id": "BASH", "name": "Bash", "type": "Attack", "cost": 2, "description": "Deal 8 damage. Apply 2 Vulnerable."}
        b_res = sieve_card_text(bash, in_combat=True)
        self.assertTrue(b_res["is_pure_atomic"])
        self.assertEqual(b_res["residual_clauses"], [])
        self.assertEqual(b_res["atomic"]["damage"], 8)
        self.assertEqual(b_res["atomic"]["vulnerable"], 2)

        # 4. Venerate (Regent Star generator)
        venerate = {"id": "VENERATE", "name": "Venerate", "type": "Skill", "cost": 1, "description": "Gain 2 Stars."}
        v_res = sieve_card_text(venerate, in_combat=True)
        self.assertTrue(v_res["is_pure_atomic"])
        self.assertEqual(v_res["residual_clauses"], [])
        self.assertEqual(v_res["atomic"]["star_gain"], 2)

        # 5. Bodyguard (Necrobinder Osty summoner)
        bodyguard = {"id": "BODYGUARD", "name": "Bodyguard", "type": "Skill", "cost": 1, "description": "Summon 12."}
        bg_res = sieve_card_text(bodyguard, in_combat=True)
        self.assertTrue(bg_res["is_pure_atomic"])
        self.assertEqual(bg_res["residual_clauses"], [])
        self.assertEqual(bg_res["atomic"]["summon"], 12)

        # 6. Borrowed Time
        borrowed_time = {
            "id": "BORROWED_TIME",
            "name": "Borrowed Time",
            "type": "Skill",
            "cost": 0,
            "description": "Gain 4 Energy. Cards cost an additional 1 Energy this turn.",
        }
        bt_res = sieve_card_text(borrowed_time, in_combat=True)
        self.assertTrue(bt_res["is_pure_atomic"], f"Borrowed Time should be pure atomic in combat: {bt_res}")
        self.assertEqual(bt_res["residual_clauses"], [])
        self.assertEqual(bt_res["atomic"]["energy_gain"], 4)
        self.assertEqual(bt_res["atomic"]["turn_cost_delta"], 1)

        # 7. Highest priority bracket truth value
        strike_dynamic = {
            "id": "STRIKE",
            "name": "Strike",
            "type": "Attack",
            "cost": 1,
            "description": "Deal 6(15) damage. (Hits 2 times).",
        }
        sd_res = sieve_card_text(strike_dynamic, in_combat=True)
        self.assertEqual(sd_res["atomic"]["damage"], 15)
        self.assertEqual(sd_res["atomic"]["hits"], 2)

        defend_dynamic = {
            "id": "DEFEND",
            "name": "Defend",
            "type": "Skill",
            "cost": 1,
            "description": "Gain !B!([Gain 18 Block]).",
        }
        dd_res = sieve_card_text(defend_dynamic, in_combat=True)
        self.assertEqual(dd_res["atomic"]["block"], 18)

    def test_2_conditional_infection_and_functional_draft_split(self):
        """
        Criterion 2:
        - Clauses with conditional tokens ('Gain 2 Energy next turn', 'If the enemy intends to attack, gain 8 Block')
          must NOT be stripped as unconditional atomic values; is_pure_atomic == False.
        - Functional cards Bullet Time and Dredge:
          Bullet Time is recognized as built-in operator in combat (free_hand = True),
          but in out-of-combat (in_combat=False) drafting/shop evaluations, both Bullet Time and Dredge
          strictly return is_pure_atomic == False!
        """
        # Conditional clause: next turn
        c1 = {"id": "OUTMANEUVER", "name": "Outmaneuver", "type": "Skill", "cost": 1, "description": "Gain 2 Energy next turn."}
        r1 = sieve_card_text(c1, in_combat=True)
        self.assertFalse(r1["is_pure_atomic"])
        self.assertEqual(r1["atomic"]["energy_gain"], 0)
        self.assertIn("Gain 2 Energy next turn", r1["residual_clauses"])

        # Conditional clause: if check
        c2 = {"id": "PREDICT", "name": "Predict", "type": "Skill", "cost": 1, "description": "If the enemy intends to attack, gain 8 Block."}
        r2 = sieve_card_text(c2, in_combat=True)
        self.assertFalse(r2["is_pure_atomic"])
        self.assertEqual(r2["atomic"]["block"], 0)
        self.assertIn("If the enemy intends to attack, gain 8 Block", r2["residual_clauses"])

        # Bullet Time
        bullet_time = {
            "id": "BULLET_TIME",
            "name": "Bullet Time",
            "type": "Skill",
            "cost": 3,
            "description": "All cards in your hand are free to play this turn.",
        }
        bt_combat = sieve_card_text(bullet_time, in_combat=True)
        self.assertTrue(bt_combat["is_pure_atomic"])
        self.assertTrue(bt_combat["atomic"]["free_hand"])

        bt_draft = sieve_card_text(bullet_time, in_combat=False)
        self.assertFalse(bt_draft["is_pure_atomic"], "Bullet Time must be non-atomic out of combat for AI evaluation")

        # Dredge (Necrobinder discard pile retrieval)
        dredge = {
            "id": "DREDGE",
            "name": "Dredge",
            "type": "Skill",
            "cost": 1,
            "description": "Take 2 cards from your discard pile into your hand.",
        }
        dr_combat = sieve_card_text(dredge, in_combat=True)
        self.assertFalse(dr_combat["is_pure_atomic"])

        dr_draft = sieve_card_text(dredge, in_combat=False)
        self.assertFalse(dr_draft["is_pure_atomic"], "Dredge must strictly be non-atomic out of combat")

        # Power card
        power_card = {
            "id": "INFLAME",
            "name": "Inflame",
            "type": "Power",
            "cost": 1,
            "description": "Gain 2 Strength.",
        }
        p_combat = sieve_card_text(power_card, in_combat=True)
        self.assertTrue(p_combat["is_pure_atomic"])
        p_draft = sieve_card_text(power_card, in_combat=False)
        self.assertFalse(p_draft["is_pure_atomic"], "All Powers must be non-atomic out of combat")

    def test_3_upgrade_skeleton_diff(self):
        """
        Criterion 3:
        - Pure numeric upgrades (Pommel Strike, Inflame):
          has_semantic_leap == False, accurate numeric atomic_diffs.
        - Qualitative semantic leaps:
          True Grit: 'random card' -> 'a card'
          Armaments: 'a card' -> 'ALL cards'
          Mad Science+: gains Innate
          Assert has_semantic_leap == True and leap_summary is non-empty.
        """
        # 1. Pommel Strike: Deal 9 -> 10, Draw 1 -> 2
        pommel_base = {"id": "POMMEL_STRIKE", "name": "Pommel Strike", "cost": 1, "description": "Deal 9 damage. Draw 1 card."}
        pommel_upg = {"id": "POMMEL_STRIKE", "name": "Pommel Strike+", "cost": 1, "description": "Deal 10 damage. Draw 2 cards."}
        p_diff = diff_card_upgrade(pommel_base, pommel_base, pommel_upg)
        self.assertFalse(p_diff["has_semantic_leap"])
        self.assertEqual(p_diff["atomic_diffs"].get("damage"), 1)
        self.assertEqual(p_diff["atomic_diffs"].get("draw"), 1)
        self.assertEqual(p_diff["cost_diff"], 0)

        # 2. Inflame: Strength 2 -> 3
        inflame_base = {"id": "INFLAME", "name": "Inflame", "cost": 1, "description": "Gain 2 Strength."}
        inflame_upg = {"id": "INFLAME", "name": "Inflame+", "cost": 1, "description": "Gain 3 Strength."}
        i_diff = diff_card_upgrade(inflame_base, inflame_base, inflame_upg)
        self.assertFalse(i_diff["has_semantic_leap"])
        self.assertEqual(i_diff["atomic_diffs"].get("strength"), 1)

        # 3. True Grit: Targeted selection instead of random
        true_grit_base = {"id": "TRUE_GRIT", "name": "True Grit", "cost": 1, "description": "Gain 7 Block. Exhaust a random card in your hand."}
        true_grit_upg = {"id": "TRUE_GRIT", "name": "True Grit+", "cost": 1, "description": "Gain 9 Block. Exhaust a card in your hand."}
        tg_diff = diff_card_upgrade(true_grit_base, true_grit_base, true_grit_upg)
        self.assertTrue(tg_diff["has_semantic_leap"])
        self.assertIn("random", tg_diff["leap_summary"].lower())
        self.assertEqual(tg_diff["atomic_diffs"].get("block"), 2)

        # 4. Armaments: single card -> ALL cards
        armaments_base = {"id": "ARMAMENTS", "name": "Armaments", "cost": 1, "description": "Gain 5 Block. Upgrade a card in your hand for the rest of combat."}
        armaments_upg = {"id": "ARMAMENTS", "name": "Armaments+", "cost": 1, "description": "Gain 5 Block. Upgrade ALL cards in your hand for the rest of combat."}
        arm_diff = diff_card_upgrade(armaments_base, armaments_base, armaments_upg)
        self.assertTrue(arm_diff["has_semantic_leap"])
        self.assertIn("all", arm_diff["leap_summary"].lower())

        # 5. Mad Science: gains Innate
        ms_base = {"id": "MAD_SCIENCE", "name": "Mad Science", "cost": 1, "description": "Choose 1 of 3 modifications.", "keywords": []}
        ms_upg = {"id": "MAD_SCIENCE", "name": "Mad Science+", "cost": 1, "description": "Innate. Choose 1 of 3 modifications.", "keywords": [{"name": "Innate"}]}
        ms_diff = diff_card_upgrade(ms_base, ms_base, ms_upg)
        self.assertTrue(ms_diff["has_semantic_leap"])
        self.assertIn("innate", ms_diff["leap_summary"].lower())

        # 6. Replay multiplier from SPIRAL enchantment
        spiral_card = {"id": "STRIKE", "name": "Strike", "enchantment": "SPIRAL"}
        strike_base = {"id": "STRIKE", "cost": 1, "description": "Deal 6 damage."}
        strike_upg = {"id": "STRIKE", "cost": 1, "description": "Deal 9 damage."}
        sp_diff = diff_card_upgrade(spiral_card, strike_base, strike_upg)
        self.assertEqual(sp_diff["replay_mult"], 2)

    def test_4_session_cache_seed_reset_and_dual_track(self):
        """
        Criterion 4:
        - In a temporary directory, instantiate SessionCache with seed='SEED_A'.
        - Write cached scalar overrides (static vs context_sensitive).
        - Call sync_seed('SEED_B'): assert 100% of old cache is flushed.
        - context_sensitive=False entry matches across state buckets.
        - context_sensitive=True entry strictly returns None when state bucket changes.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            cache_file = os.path.join(tmp_dir, ".session_cache.json")
            cache = SessionCache(cache_path=cache_file, seed="SEED_A")

            # Store static scalar
            cache.set_combat_scalar(
                card_id="STATIC_CARD",
                residual_text="gain 1 artifact next turn",
                scalar_val={"utility_delta": 12.0},
                context_sensitive=False,
            )

            # Store context-sensitive scalar
            bucket_1 = "(HP_HIGH,THREAT_LOW,E_MID,DRAW_MID,DISC_LOW,NO_DEBUFF)"
            bucket_2 = "(HP_CRITICAL,THREAT_FATAL,E_LOW,DRAW_LOW,DISC_HIGH,VULN)"
            cache.set_combat_scalar(
                card_id="CONTEXT_CARD",
                residual_text="deal damage equal to cards in hand",
                scalar_val={"dmg_delta": 18.0},
                context_sensitive=True,
                state_bucket=bucket_1,
            )

            # Static hit regardless of state bucket
            self.assertEqual(
                cache.get_combat_scalar("STATIC_CARD", "gain 1 artifact next turn")["utility_delta"],
                12.0,
            )
            self.assertEqual(
                cache.get_combat_scalar("STATIC_CARD", "gain 1 artifact next turn", state_bucket=bucket_2)["utility_delta"],
                12.0,
            )

            # Context hit on matching bucket
            ctx_val = cache.get_combat_scalar("CONTEXT_CARD", "deal damage equal to cards in hand", state_bucket=bucket_1)
            self.assertIsNotNone(ctx_val)
            self.assertEqual(ctx_val["dmg_delta"], 18.0)

            # Context miss on different bucket or None
            self.assertIsNone(
                cache.get_combat_scalar("CONTEXT_CARD", "deal damage equal to cards in hand", state_bucket=bucket_2)
            )
            self.assertIsNone(
                cache.get_combat_scalar("CONTEXT_CARD", "deal damage equal to cards in hand", state_bucket=None)
            )

            # Seed synchronization reset
            cache.sync_seed("SEED_B")
            self.assertEqual(cache.run_seed, "SEED_B")
            self.assertEqual(len(cache.static_scalars), 0)
            self.assertEqual(len(cache.context_scalars), 0)
            self.assertIsNone(cache.get_combat_scalar("STATIC_CARD", "gain 1 artifact next turn"))
            self.assertIsNone(cache.get_combat_scalar("CONTEXT_CARD", "deal damage equal to cards in hand", state_bucket=bucket_1))

            # Test state bucket discretization function
            player_state = {"hp": 20, "max_hp": 80, "energy": 1, "draw_pile": [1, 2], "discard_pile": [1, 2, 3, 4, 5]}
            enemies = [{"intents": [{"type": "Attack", "label": "30"}], "status": [{"id": "VULNERABLE", "amount": 2}]}]
            b_calc = compute_combat_state_bucket(player_state, enemies)
            self.assertIn("HP_CRITICAL", b_calc)
            self.assertIn("THREAT_FATAL", b_calc)
            self.assertIn("E_LOW", b_calc)
            self.assertIn("VULN", b_calc)

            # Multi-hit intent strings ("6x5", "4×2") and enemy "powers" debuff list
            enemies_multihit_fatal = [
                {
                    "intents": [{"type": "Attack", "label": "6x5"}],
                    "powers": [{"id": "POISON", "amount": 4}],
                }
            ]
            b_multi_fatal = compute_combat_state_bucket(player_state, enemies_multihit_fatal)
            self.assertIn("THREAT_FATAL", b_multi_fatal)
            self.assertIn("POISON", b_multi_fatal)

            enemies_multihit_low = [{"intents": [{"type": "Attack", "label": "4×2"}]}]
            b_multi_low = compute_combat_state_bucket(player_state, enemies_multihit_low)
            self.assertIn("THREAT_LOW", b_multi_low)

    def test_5_adaptive_macro_only_and_zero_sts1_terms(self):
        """
        Criterion 5:
        - adaptive.py no longer produces micro card/relic/event EMA delta tables
          or legacy 25-dim card_signatures / reworked_cards databases.
        - evolve_macro_strategy_on_batch_complete adapts and rolls back macro parameters in temp environment.
        - get_actuarial_advisory outputs correct actuarial baseline values.
        - Zero legacy STS1 terms across codebase.
        """
        self.assertFalse(hasattr(adaptive, "compute_card_semantic_signature"))
        self.assertFalse(
            adaptive.check_and_handle_card_rework({"id": "BASH", "description": "Deal 8 damage."}, "Attack")
        )

        # Real persisted shared_knowledge.json keeps 74 runs and omits signature tables
        with open(adaptive.SHARED_KNOWLEDGE_PATH, "r", encoding="utf-8") as sfp:
            real_shared = json.load(sfp)
        self.assertGreaterEqual(int(real_shared.get("total_runs_calibrated") or 0), 74)
        self.assertEqual(real_shared.get("total_runs_calibrated"), len(real_shared.get("processed_run_seeds", [])))
        self.assertNotIn("card_signatures", real_shared)
        self.assertNotIn("reworked_cards", real_shared)

        with tempfile.TemporaryDirectory() as tmp_dir:
            orig_params_dir = adaptive.PARAMS_DIR
            orig_shared_path = adaptive.SHARED_KNOWLEDGE_PATH
            orig_strat_path = adaptive.STRATEGY_PARAMS_PATH
            try:
                adaptive.PARAMS_DIR = tmp_dir
                adaptive.SHARED_KNOWLEDGE_PATH = os.path.join(tmp_dir, "shared_knowledge.json")
                adaptive.STRATEGY_PARAMS_PATH = os.path.join(tmp_dir, "strategy_params.json")
                adaptive._CACHED_PARAMS = None
                adaptive._CACHED_SHARED = None
                adaptive._CACHED_SHARED_MTIME = 0.0
                adaptive._CACHED_MTIME = 0.0
                adaptive._CACHED_CHAR_PARAMS.clear()
                adaptive._CACHED_CHAR_MTIME.clear()

                # Telemetry run with card picks and events
                adaptive.update_from_run_telemetry(
                    seed="m1_test_seed_1",
                    character="IRONCLAD",
                    total_floor=18,
                    is_win=False,
                    killer_name="Corpse Slug",
                    killer_dmg=35,
                    picked_cards=["FEED", "BASH", "INFLAME"],
                    event_choices=[["WOOD_CARVINGS", "SNAKE", 0]],
                )

                shared = adaptive.load_shared_knowledge(force_reload=True)
                # Must NOT generate micro EMA tables or signature databases
                self.assertNotIn("learned_card_deltas", shared)
                self.assertNotIn("learned_ancient_deltas", shared)
                self.assertNotIn("learned_event_deltas", shared)
                self.assertNotIn("learned_enemy_focus_deltas", shared)
                self.assertNotIn("learned_synergy_deltas", shared)
                self.assertNotIn("card_signatures", shared)
                self.assertNotIn("reworked_cards", shared)
                self.assertFalse(hasattr(adaptive, "extract_entity_mechanic_tags"))

                # Test get_actuarial_advisory
                advisory = adaptive.get_actuarial_advisory({
                    "character": "IRONCLAD",
                    "act": 1,
                    "deck": [{"id": "STRIKE"}] * 12,
                })
                self.assertEqual(advisory["character"], "IRONCLAD")
                self.assertEqual(advisory["deck_size"], 12)
                self.assertIn("recommended_rest_hp_pct", advisory)
                self.assertIn("elite_min_hp_pct", advisory)
                self.assertIn("card_skip_score_threshold", advisory)

                # Test evolve_macro_strategy_on_batch_complete
                recap_file = os.path.join(tmp_dir, "recap_batch_1.md")
                recap_content = "### 对局 1\n**职业**：铁甲战士\n**种子**：`S1`\n**止步层数**：第 1 幕 第 7 层\n**死因**：Corpse Slug 击杀\n**抓牌记录**：Bash\n\n" * 10
                with open(recap_file, "w", encoding="utf-8") as rfp:
                    rfp.write(recap_content)

                init_rest = adaptive.get_macro_param("rest_hp_threshold", character="IRONCLAD")
                params, note = adaptive.evolve_macro_strategy_on_batch_complete(1, recap_file)
                new_rest = params["macro_params"]["rest_hp_threshold"]
                self.assertGreater(new_rest, init_rest, "Hallway attrition must increase rest_hp_threshold")

            finally:
                adaptive.PARAMS_DIR = orig_params_dir
                adaptive.SHARED_KNOWLEDGE_PATH = orig_shared_path
                adaptive.STRATEGY_PARAMS_PATH = orig_strat_path
                adaptive._CACHED_PARAMS = None
                adaptive._CACHED_SHARED = None
                adaptive._CACHED_SHARED_MTIME = 0.0
                adaptive._CACHED_MTIME = 0.0
                adaptive._CACHED_CHAR_PARAMS.clear()
                adaptive._CACHED_CHAR_MTIME.clear()

        # Zero legacy STS1 terms static source code scan
        import base64
        pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        # B64 encoded list of legacy STS1 forbidden terms to prevent self-matching in static scanners
        b64_terms = "UEFOQUNFQSxTV0lGVF9QVURETEUsTUFETkVTUyxCQU5EQUdFX1VQLERPUFBFTEdBTkdFUixSRUlORk9SQ0VEX0JPRFksU0VWRVJfU09VTCxDQVJOQUdFLEhFQVZZX0JMQURFLEdMQVNTX0tOSUZFLENPTExFQ1QsQ09OU1VNRSxUUkFOU01VVEUsQ0xFQVZFLENMRUFWRV9BTFQsTElNSVRfQlJFQUssVEhPVVNBTkRfQ1VUUyxDT1JQU0VfRVhQTE9TSU9OLEVMRUNUUk9EWU5BTUlDUyxQVU1NRUwsU1VORElBTCxPUkFOR0VfUEVMTEVUUyxDTE9DS1dPUktfU09VVkVOSVI="
        forbidden_terms = base64.b64decode(b64_terms).decode("utf-8").split(",")

        forbidden_re = re.compile(r"\b(" + "|".join(re.escape(t) for t in forbidden_terms) + r")\b")
        violations = []
        skip_files = {"test_audit_step3.py"}
        for target in [os.path.join(pkg_root, "sts2_auto"), os.path.join(pkg_root, "tests")]:
            for root, _, files in os.walk(target):
                for f in files:
                    if f.endswith(".py") and f not in skip_files:
                        path = os.path.join(root, f)
                        with open(path, "r", encoding="utf-8") as fp:
                            for idx, line in enumerate(fp, 1):
                                clean = line.split("#")[0]
                                m = forbidden_re.search(clean)
                                if m:
                                    violations.append(f"{os.path.relpath(path, pkg_root)}:{idx} contains '{m.group(1)}': {line.strip()}")

        self.assertEqual(violations, [], f"Found forbidden STS1 terms in codebase:\n" + "\n".join(violations))

    def test_6_audit_regression_span_erasure_icons_orbs_and_skeletons(self):
        """
        Regression suite for M1 audit defects:
        - Compound clauses never swallow trailing negative/side-effect clauses (Span Erasure).
        - Multi-icon Energy & Star descriptions count every icon accurately.
        - Channel N Lightning expands into N orb entries and reports channel_count diff.
        - X times sets x_times=True without misclassifying as hits=1.
        - Replay K computes replay_mult = 1 + K.
        - Generalized residual skeleton diff catches newly introduced residual effects.
        """
        # 1. Partial-match swallowing guards
        wound_strike = {
            "id": "ASHEN_STRIKE",
            "name": "Ashen Strike",
            "type": "Attack",
            "cost": 1,
            "description": "Deal 8 damage and shuffle a Wound into your deck.",
        }
        ws_res = sieve_card_text(wound_strike, in_combat=True)
        self.assertFalse(ws_res["is_pure_atomic"])
        self.assertEqual(ws_res["atomic"]["damage"], 8)
        self.assertEqual(len(ws_res["residual_clauses"]), 1)
        self.assertIn("wound", ws_res["residual_clauses"][0].lower())

        lose_str_atk = {
            "id": "RECKLESS_TEST",
            "name": "Reckless Test",
            "type": "Attack",
            "cost": 1,
            "description": "Deal 10 damage, lose 1 Strength.",
        }
        ls_res = sieve_card_text(lose_str_atk, in_combat=True)
        self.assertFalse(ls_res["is_pure_atomic"])
        self.assertEqual(ls_res["atomic"]["damage"], 10)
        self.assertEqual(len(ls_res["residual_clauses"]), 1)
        self.assertIn("lose 1 strength", ls_res["residual_clauses"][0].lower())

        pure_compound = {
            "id": "IRON_WAVE",
            "name": "Iron Wave",
            "type": "Attack",
            "cost": 1,
            "description": "Deal 6 damage and gain 5 Block.",
        }
        pc_res = sieve_card_text(pure_compound, in_combat=True)
        self.assertTrue(pc_res["is_pure_atomic"])
        self.assertEqual(pc_res["residual_clauses"], [])
        self.assertEqual(pc_res["atomic"]["damage"], 6)
        self.assertEqual(pc_res["atomic"]["block"], 5)

        # 2. Multi-icon energy & star extraction
        bloodletting = {
            "id": "BLOODLETTING",
            "name": "Bloodletting",
            "type": "Skill",
            "cost": 0,
            "description": "Lose 3 HP. Gain [energy_icon.png] [energy_icon.png].",
        }
        bl_res = sieve_card_text(bloodletting, in_combat=True)
        self.assertTrue(bl_res["is_pure_atomic"], f"Bloodletting should be pure atomic: {bl_res}")
        self.assertEqual(bl_res["residual_clauses"], [])
        self.assertEqual(bl_res["atomic"]["self_hp_loss"], 3)
        self.assertEqual(bl_res["atomic"]["energy_gain"], 2)

        venerate_icons = {
            "id": "VENERATE",
            "name": "Venerate",
            "type": "Skill",
            "cost": 1,
            "description": "Gain [star_icon.png] [star_icon.png].",
        }
        vi_res = sieve_card_text(venerate_icons, in_combat=True)
        self.assertTrue(vi_res["is_pure_atomic"])
        self.assertEqual(vi_res["residual_clauses"], [])
        self.assertEqual(vi_res["atomic"]["star_gain"], 2)

        # 3. Channel N orb expansion & channel_count upgrade delta
        chan_card = {
            "id": "TEMPEST_NODE",
            "name": "Arc Conduit",
            "type": "Skill",
            "cost": 1,
            "description": "Channel 2 Lightning.",
        }
        cc_res = sieve_card_text(chan_card, in_combat=True)
        self.assertTrue(cc_res["is_pure_atomic"])
        self.assertEqual(cc_res["atomic"]["channel"], ["lightning", "lightning"])

        frost_base = {"id": "GLACIER_NODE", "cost": 1, "description": "Channel 1 Frost."}
        frost_upg = {"id": "GLACIER_NODE", "cost": 1, "description": "Channel 2 Frost."}
        fr_diff = diff_card_upgrade(frost_base, frost_base, frost_upg)
        self.assertFalse(fr_diff["has_semantic_leap"])
        self.assertEqual(fr_diff["atomic_diffs"].get("channel_count"), 1)

        # 4. X times handling (Whirlwind)
        whirlwind = {
            "id": "WHIRLWIND",
            "name": "Whirlwind",
            "type": "Attack",
            "cost": "X",
            "description": "Deal 5 damage to ALL enemies X times.",
        }
        ww_res = sieve_card_text(whirlwind, in_combat=True)
        self.assertEqual(ww_res["atomic"]["damage"], 5)
        self.assertTrue(ww_res["atomic"]["is_aoe"])
        self.assertTrue(ww_res["atomic"]["x_times"])
        self.assertEqual(ww_res["atomic"]["hits"], 0)

        # 5. Replay N -> replay_mult = 1 + N
        replay2_card = {
            "id": "STRIKE",
            "name": "Strike",
            "cost": 1,
            "description": "Replay 2. Deal 6 damage.",
            "keywords": [{"name": "Replay", "amount": 2}],
        }
        r2_diff = diff_card_upgrade(
            replay2_card,
            {"id": "STRIKE", "cost": 1, "description": "Deal 6 damage."},
            {"id": "STRIKE", "cost": 1, "description": "Deal 9 damage."},
        )
        self.assertEqual(r2_diff["replay_mult"], 3)

        # 6. General residual skeleton comparison
        draw_until_base = {"id": "GUARD_BASE", "cost": 1, "description": "Gain 5 Block."}
        draw_until_upg = {
            "id": "GUARD_BASE",
            "cost": 1,
            "description": "Gain 5 Block. Draw cards until you have 6 cards in hand.",
        }
        du_diff = diff_card_upgrade(draw_until_base, draw_until_base, draw_until_upg)
        self.assertTrue(du_diff["has_semantic_leap"])
        self.assertTrue(len(du_diff["leap_summary"]) > 0)

        # Numeric-only change in identical conditional skeleton must NOT trigger leap
        cond_base = {"id": "PREDICT", "cost": 1, "description": "If the enemy intends to attack, gain 8 Block."}
        cond_upg = {"id": "PREDICT", "cost": 1, "description": "If the enemy intends to attack, gain 11 Block."}
        cond_diff = diff_card_upgrade(cond_base, cond_base, cond_upg)
        self.assertFalse(cond_diff["has_semantic_leap"])



if __name__ == "__main__":
    unittest.main()

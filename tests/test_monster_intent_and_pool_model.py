import os
import tempfile
import unittest

import autoplay
from sts2_auto.state import reset_run_history, run_history
from sts2_auto.core import monster_engine
from sts2_auto.core.combat_engine import beam_search_best_turn_action
from sts2_auto.core.context_compiler import compile_shop_manifest
from sts2_auto.core.event_engine import handle_card_reward
from sts2_auto.core.route_shop_engine import handle_map
from sts2_auto.core.session_cache import SessionCache
from sts2_auto.core.turn_planner import (
    build_combat_turn_plan_yield,
    should_trigger_smart_turn_plan,
)


def _sample_overgrowth_model(
    normal_hist=None,
    elite_hist=None,
    weak_count=3,
    extra_elites=None,
):
    elites = [
        {"id": "BygoneEffigyElite", "tags": [], "monsters": ["BygoneEffigy"]},
        {"id": "ByrdonisElite", "tags": [], "monsters": ["Byrdonis"]},
        {"id": "PhrogParasiteElite", "tags": [], "monsters": ["PhrogParasite", "Wriggler"]},
    ]
    if extra_elites:
        elites.extend(extra_elites)
    return {
        "act_id": "Overgrowth",
        "act_title": "Overgrowth",
        "number_of_weak_encounters": weak_count,
        "pools": {
            "weak": [
                {"id": "FuzzyWurmCrawlerWeak", "tags": ["Crawler"], "monsters": ["FuzzyWurmCrawler"]},
                {"id": "NibbitsWeak", "tags": ["Nibbit"], "monsters": ["Nibbit"]},
                {"id": "ShrinkerBeetleWeak", "tags": ["Shrinker"], "monsters": ["ShrinkerBeetle"]},
                {"id": "SlimesWeak", "tags": ["Slimes"], "monsters": ["TwigSlimeS", "TwigSlimeM"]},
            ],
            "regular": [
                {"id": "NibbitsNormal", "tags": ["Nibbit"], "monsters": ["Nibbit"]},
                {"id": "SlimesNormal", "tags": ["Slimes"], "monsters": ["TwigSlimeM", "LeafSlimeM"]},
                {"id": "FogmogNormal", "tags": [], "monsters": ["Fogmog"]},
                {"id": "MawlerNormal", "tags": [], "monsters": ["Mawler"]},
            ],
            "elite": elites,
            "boss": [
                {"id": "VantomBoss", "tags": [], "monsters": ["Vantom"]},
                {"id": "CeremonialBeastBoss", "tags": [], "monsters": ["CeremonialBeast"]},
                {"id": "TheKinBoss", "tags": [], "monsters": ["KinPriest", "KinFollower"]},
            ],
        },
        "history": {
            "normal_encounters": list(normal_hist or []),
            "elite_encounters": list(elite_hist or []),
            "boss_encounters": [],
        },
    }


class TestMonsterIntentAndPoolModel(unittest.TestCase):
    def setUp(self):
        self._old_isolation = os.environ.get("STS2_TEST_ISOLATION")
        os.environ["STS2_TEST_ISOLATION"] = "1"
        reset_run_history()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cache_path = os.path.join(self.tmpdir.name, "session_cache.json")

    def tearDown(self):
        reset_run_history()
        self.tmpdir.cleanup()
        if self._old_isolation is None:
            os.environ.pop("STS2_TEST_ISOLATION", None)
        else:
            os.environ["STS2_TEST_ISOLATION"] = self._old_isolation

    def test_grabbag_weak_to_regular_and_tag_avoidance(self):
        # 0 fought -> weak phase, 3 remaining, 4 candidates
        m0 = _sample_overgrowth_model(normal_hist=[])
        d0 = monster_engine.compute_act_encounter_distribution(m0, build_id=monster_engine.VERIFIED_MODEL_BUILD_ID)
        self.assertEqual(d0["normal_phase"], "weak")
        self.assertEqual(d0["weak_remaining"], 3)
        self.assertEqual(len(d0["next_normal_candidates"]), 4)
        self.assertEqual(d0["model_warnings"], [])

        # 3 fought (last was NibbitsWeak with tag Nibbit) -> transitions to regular phase!
        # NibbitsNormal shares tag Nibbit so it must be excluded by AddWithoutRepeatingTags
        m3 = _sample_overgrowth_model(
            normal_hist=["FuzzyWurmCrawlerWeak", "SlimesWeak", "NibbitsWeak"]
        )
        d3 = monster_engine.compute_act_encounter_distribution(m3, build_id=monster_engine.VERIFIED_MODEL_BUILD_ID)
        self.assertEqual(d3["normal_phase"], "regular")
        self.assertEqual(d3["weak_remaining"], 0)
        cand_ids = {c["id"] for c in d3["next_normal_candidates"]}
        self.assertNotIn("NIBBITS_NORMAL", cand_ids)
        self.assertEqual(cand_ids, {"SLIMES_NORMAL", "FOGMOG_NORMAL", "MAWLER_NORMAL"})
        for c in d3["next_normal_candidates"]:
            self.assertAlmostEqual(c["prob"], 1.0 / 3.0, places=3)

    def test_grabbag_tag_avoidance_fallback_when_all_filtered(self):
        # Single remaining candidate shares tag with last -> must fallback instead of returning empty
        pool = [
            {"id": "A_ENCOUNTER", "tags": ["Slimes"], "monsters": []},
            {"id": "B_ENCOUNTER", "tags": ["Slimes"], "monsters": []},
        ]
        res = monster_engine._simulate_grabbag_posterior(
            pool,
            history_ids=["A_ENCOUNTER"],
            last_encounter_id="A_ENCOUNTER",
            last_encounter_tags={"Slimes"},
        )
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["id"], "B_ENCOUNTER")
        self.assertAlmostEqual(res[0]["prob"], 1.0, places=4)

    def test_elite_3pool_posterior_and_refill(self):
        # 0 elites fought -> 1/3 each
        d0 = monster_engine.compute_act_encounter_distribution(_sample_overgrowth_model(elite_hist=[]))
        self.assertEqual(len(d0["next_elite_candidates"]), 3)
        self.assertAlmostEqual(d0["next_elite_candidates"][0]["prob"], 1.0 / 3.0, places=3)

        # 1 elite fought -> 1/2 each remaining
        d1 = monster_engine.compute_act_encounter_distribution(
            _sample_overgrowth_model(elite_hist=["BygoneEffigyElite"])
        )
        ids1 = {c["id"]: c["prob"] for c in d1["next_elite_candidates"]}
        self.assertEqual(set(ids1.keys()), {"BYRDONIS_ELITE", "PHROG_PARASITE_ELITE"})
        self.assertAlmostEqual(ids1["BYRDONIS_ELITE"], 0.5, places=3)

        # 2 elites fought -> 100% remaining 3rd elite
        d2 = monster_engine.compute_act_encounter_distribution(
            _sample_overgrowth_model(elite_hist=["BygoneEffigyElite", "ByrdonisElite"])
        )
        self.assertEqual(len(d2["next_elite_candidates"]), 1)
        self.assertEqual(d2["next_elite_candidates"][0]["id"], "PHROG_PARASITE_ELITE")
        self.assertAlmostEqual(d2["next_elite_candidates"][0]["prob"], 1.0, places=4)
        self.assertAlmostEqual(d2["dominant_elite_needs"]["aoe"], 1.0, places=4)

        # 3 elites fought -> bag refills, last fought PhrogParasiteElite avoided -> 1/2 each of other 2
        d3 = monster_engine.compute_act_encounter_distribution(
            _sample_overgrowth_model(
                elite_hist=["BygoneEffigyElite", "ByrdonisElite", "PhrogParasiteElite"]
            )
        )
        ids3 = {c["id"]: c["prob"] for c in d3["next_elite_candidates"]}
        self.assertEqual(set(ids3.keys()), {"BYGONE_EFFIGY_ELITE", "BYRDONIS_ELITE"})
        self.assertAlmostEqual(ids3["BYGONE_EFFIGY_ELITE"], 0.5, places=3)

    def test_blitz_weak_count_and_drift_warnings(self):
        m_blitz = _sample_overgrowth_model(
            normal_hist=["SlimesWeak"],
            weak_count=1,
            extra_elites=[{"id": "BrandNewPatchElite", "tags": [], "monsters": ["NewBeast"]}],
        )
        dist = monster_engine.compute_act_encounter_distribution(m_blitz, build_id="v0.999.0")
        self.assertEqual(dist["normal_phase"], "regular")
        self.assertTrue(any("build_id mismatch" in w for w in dist["model_warnings"]))
        self.assertTrue(any("uncalibrated_elite_encounter:BRAND_NEW_PATCH_ELITE" in w for w in dist["model_warnings"]))

    def test_forecast_beam_search_priority_and_backwards_compat(self):
        # Two identical enemies (12 HP each, 0 threat this turn); one threatens 30 next turn, one threatens 0 next turn.
        strike = {
            "index": 0,
            "id": "CARD.STRIKE_IRONCLAD",
            "name": "Strike",
            "type": "Attack",
            "cost": "1",
            "can_play": True,
            "target_type": "AnyEnemy",
            "description": "Deal 12 damage.",
        }
        player = {"hp": 60, "max_hp": 80, "block": 0, "energy": 1, "stars": 0, "orbs": [], "pets": [], "relics": [], "status": []}

        # Without forecast: backwards compatible (picks first enemy deterministically)
        enemies_plain = [
            {"entity_id": "enemy_a", "combat_id": "1", "name": "Enemy A", "hp": 12, "max_hp": 40, "block": 0, "intents": [{"type": "Buff", "label": ""}], "status": []},
            {"entity_id": "enemy_b", "combat_id": "2", "name": "Enemy B", "hp": 12, "max_hp": 40, "block": 0, "intents": [{"type": "Buff", "label": ""}], "status": []},
        ]
        _, target_plain, _, _, _ = beam_search_best_turn_action(
            hand=[dict(strike)],
            energy=1,
            stars=0,
            player=player,
            alive_enemies=enemies_plain,
            enemy_threats={"enemy_a": 0, "enemy_b": 0},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertEqual(target_plain, "enemy_a")

        # With next_turn_forecast: Enemy B threatens 30 dmg next turn -> Beam Search prioritizes killing Enemy B!
        enemies_fc = [
            {
                "entity_id": "enemy_a",
                "combat_id": "1",
                "name": "Enemy A",
                "hp": 12,
                "max_hp": 40,
                "block": 0,
                "intents": [{"type": "Buff", "label": ""}],
                "status": [],
                "next_turn_forecast": {
                    "current_move_id": "BUFF_MOVE",
                    "expected_damage": 0.0,
                    "max_damage": 0,
                    "min_damage": 0,
                    "attack_prob": 0.0,
                    "has_conditional_branch": False,
                    "moves": [{"move_id": "WAIT_MOVE", "prob": 1.0, "total_damage": 0, "repeats": 0, "intent_types": ["Buff"]}],
                },
            },
            {
                "entity_id": "enemy_b",
                "combat_id": "2",
                "name": "Enemy B",
                "hp": 12,
                "max_hp": 40,
                "block": 0,
                "intents": [{"type": "Buff", "label": ""}],
                "status": [],
                "next_turn_forecast": {
                    "current_move_id": "CHARGE_MOVE",
                    "expected_damage": 30.0,
                    "max_damage": 30,
                    "min_damage": 30,
                    "attack_prob": 1.0,
                    "has_conditional_branch": False,
                    "moves": [{"move_id": "SMASH_MOVE", "prob": 1.0, "total_damage": 30, "repeats": 1, "intent_types": ["Attack"]}],
                },
            },
        ]
        _, target_fc, _, _, _ = beam_search_best_turn_action(
            hand=[dict(strike)],
            energy=1,
            stars=0,
            player=player,
            alive_enemies=enemies_fc,
            enemy_threats={"enemy_a": 0, "enemy_b": 0},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertEqual(target_fc, "enemy_b")

    def test_turn_planner_attaches_forecast_and_smart_gate(self):
        state = {
            "state_type": "monster",
            "player": {"hp": 25, "max_hp": 80, "block": 0, "energy": 3, "stars": 0, "hand": [], "relics": [], "potions": [], "status": []},
            "battle": {
                "round": 2,
                "enemies": [
                    {
                        "entity_id": "enemy_b",
                        "combat_id": "2",
                        "name": "Enemy B",
                        "hp": 40,
                        "max_hp": 40,
                        "block": 0,
                        "intents": [{"type": "Buff", "label": ""}],
                        "status": [],
                        "next_turn_forecast": {
                            "current_move_id": "CHARGE_MOVE",
                            "expected_damage": 32.0,
                            "max_damage": 32,
                            "min_damage": 32,
                            "attack_prob": 1.0,
                            "has_conditional_branch": False,
                            "moves": [{"move_id": "SMASH_MOVE", "prob": 1.0, "total_damage": 32, "repeats": 1, "intent_types": ["Attack"]}],
                        },
                    }
                ],
            },
        }
        advisor = {"has_guaranteed_lethal": False, "est_unblocked": 0, "acceptable_chip": 2}
        should_yield, reasons = should_trigger_smart_turn_plan(state, advisor)
        self.assertTrue(should_yield)
        self.assertIn("next_turn_lethal_threat", reasons)

        payload = build_combat_turn_plan_yield(state, advisor, trigger_reasons=reasons)
        self.assertIn("next_turn_forecast", payload["enemies"][0])
        self.assertEqual(payload["enemies"][0]["next_turn_forecast"]["max_damage"], 32)

    def test_ooc_propagation_and_session_cache_persistence(self):
        act_model = _sample_overgrowth_model(elite_hist=["BygoneEffigyElite"])
        state = {
            "state_type": "map",
            "run": {
                "act": 1,
                "act_id": "Overgrowth",
                "floor": 6,
                "seed": "SEED_TEST_POOL_1",
                "build_id": monster_engine.VERIFIED_MODEL_BUILD_ID,
                "act_encounter_model": act_model,
            },
            "player": {"hp": 70, "max_hp": 80, "gold": 150, "deck": [], "relics": [], "potions": []},
            "map": {
                "act_id": "Overgrowth",
                "boss": {"id": "VantomBoss", "col": 3, "row": 17},
                "next_options": [
                    {"index": 0, "col": 1, "row": 6, "type": "Monster", "leads_to": []},
                    {"index": 1, "col": 2, "row": 6, "type": "Elite", "leads_to": []},
                ],
                "nodes": [],
            },
        }
        cache = SessionCache(cache_path=self.cache_path)
        autoplay.sync_run_history_from_state(state, session_cache=cache)
        autoplay.save_run_history_to_cache(cache, save=True)

        # Reload from isolated cache file to verify persistence
        cache_reloaded = SessionCache(cache_path=self.cache_path)
        loaded_rs = cache_reloaded.load_run_state()
        self.assertIn("act_encounter_model", loaded_rs)
        self.assertIn("upcoming_pool_profile", loaded_rs)
        self.assertEqual(loaded_rs["upcoming_pool_profile"]["act_id"], "OVERGROWTH")

        # handle_map yield includes upcoming_pool_profile
        map_yield = handle_map(state, api_post_fn=lambda p: {"status": "ok"}, yield_for_agent=True, session_cache=cache)
        self.assertEqual(map_yield["screen_type"], "map")
        self.assertIn("upcoming_pool_profile", map_yield)
        self.assertEqual(len(map_yield["upcoming_pool_profile"]["next_elite_candidates"]), 2)

        # handle_card_reward & compile_shop_manifest propagate upcoming_pool_profile in route_context
        reward_state = {
            "state_type": "card_reward",
            "run": state["run"],
            "player": state["player"],
            "card_reward": {
                "cards": [
                    {"index": 0, "id": "CARD.WHIRLWIND", "name": "Whirlwind", "type": "Attack", "cost": "X", "description": "Deal 5 damage to ALL enemies X times."}
                ],
                "can_skip": True,
            },
        }
        cr_yield = handle_card_reward(reward_state, api_post_fn=lambda p: {"status": "ok"}, yield_for_agent=True, session_cache=cache)
        self.assertIn("upcoming_pool_profile", cr_yield["route_context"])

        shop_state = {
            "state_type": "shop",
            "run": state["run"],
            "player": state["player"],
            "shop": {"gold": 150, "items": []},
        }
        manifest = compile_shop_manifest(shop_state)
        self.assertIn("upcoming_pool_profile", manifest["route_context"])


if __name__ == "__main__":
    unittest.main()

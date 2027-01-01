"""Regression tests for non-blocking live smoke fixes from R30 v5 run Y2XFWGG09AHR.

1. `_play_card_safely_core` handles dead-target / combat-ended animation race cleanly
   (`Skipped stale ...` instead of `Failed to play ...`, returning True to re-sync).
2. `autoplay._is_stale_ooc_yield` and `autoplay.inject_and_continue` clear stale
   cached `OUT_OF_COMBAT_DECISION` yields when live `state_type` changed across restart,
   applying compatible payloads directly and refusing mismatched payloads cleanly.
"""

import os
import tempfile
import unittest
from unittest import mock

import autoplay
from sts2_auto.core import combat_engine
from sts2_auto.core.session_cache import SessionCache


class TestStaleTargetPlayRace(unittest.TestCase):
    def test_dead_target_error_logs_skipped_stale_and_resyncs(self):
        logs = []
        card = {"name": "Strike", "index": 0, "target_type": "AnyEnemy", "type": "Attack"}
        with mock.patch.object(combat_engine, "log", side_effect=logs.append):
            ok = combat_engine._play_card_safely_core(
                card,
                target_id="PHANTASMAL_GARDENER_0",
                api_post_fn=lambda _p: {
                    "status": "error",
                    "error": "Target 'PHANTASMAL_GARDENER_0' not found among alive enemies",
                },
            )
        self.assertTrue(ok)
        self.assertTrue(any("Skipped stale Strike" in line for line in logs), logs)
        self.assertFalse(any("Failed to play" in line for line in logs), logs)

    def test_not_in_combat_logs_skipped_stale(self):
        logs = []
        card = {"name": "Strike", "index": 0, "target_type": "AnyEnemy", "type": "Attack"}
        with mock.patch.object(combat_engine, "log", side_effect=logs.append):
            ok = combat_engine._play_card_safely_core(
                card,
                target_id="SLIME_0",
                api_post_fn=lambda _p: {"status": "error", "error": "Not in combat"},
            )
        self.assertTrue(ok)
        self.assertTrue(any("Skipped stale Strike" in line for line in logs), logs)

    def test_other_error_still_logs_failed_to_play(self):
        logs = []
        card = {"name": "Strike", "index": 0, "target_type": "AnyEnemy", "type": "Attack"}
        with mock.patch.object(combat_engine, "log", side_effect=logs.append):
            ok = combat_engine._play_card_safely_core(
                card,
                target_id="SLIME_0",
                api_post_fn=lambda _p: {"status": "error", "error": "Not enough energy"},
            )
        self.assertTrue(ok)
        self.assertTrue(any("Failed to play Strike: Not enough energy" in line for line in logs), logs)


class TestStaleOocYieldOnInject(unittest.TestCase):
    def test_stale_helper_compatibility_cases(self):
        ly_card = {"yield_type": "OUT_OF_COMBAT_DECISION", "screen_type": "card_reward"}
        self.assertTrue(autoplay._is_stale_ooc_yield(ly_card, {"state_type": "map"}))
        self.assertFalse(autoplay._is_stale_ooc_yield(ly_card, {"state_type": "card_reward"}))
        self.assertFalse(
            autoplay._is_stale_ooc_yield(ly_card, {"state_type": "rewards", "card_reward": {"cards": []}})
        )
        self.assertFalse(
            autoplay._is_stale_ooc_yield(
                ly_card, {"state_type": "rewards", "rewards": {"card_reward": {"cards": []}}}
            )
        )
        ly_menu = {"yield_type": "OUT_OF_COMBAT_DECISION", "screen_type": "menu"}
        self.assertFalse(autoplay._is_stale_ooc_yield(ly_menu, {"state_type": "character_select"}))
        self.assertFalse(autoplay._is_stale_ooc_yield(ly_menu, {"state_type": "main_menu"}))
        self.assertTrue(autoplay._is_stale_ooc_yield(ly_menu, {"state_type": "map"}))

        ly_popup = {"yield_type": "OUT_OF_COMBAT_DECISION", "screen_type": "popup"}
        self.assertFalse(autoplay._is_stale_ooc_yield(ly_popup, {"state_type": "map", "popup": {"title": "Quit"}}))
        self.assertTrue(autoplay._is_stale_ooc_yield(ly_popup, {"state_type": "map"}))

        ly_turn = {"yield_type": "COMBAT_TURN_PLAN", "screen_type": "elite"}
        self.assertFalse(autoplay._is_stale_ooc_yield(ly_turn, {"state_type": "map"}))

    def test_inject_clears_stale_card_reward_and_applies_matching_map_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = os.path.join(tmp, ".session_cache.json")
            cache = SessionCache(cache_path=cache_path)
            cache.sync_seed("SEED_TEST_1")
            cache.set_last_yield({
                "yield_type": "OUT_OF_COMBAT_DECISION",
                "screen_type": "card_reward",
                "state_context": {},
            })
            live_map = {"state_type": "map", "run": {"seed": "SEED_TEST_1", "act": 1, "floor": 8}}
            with (
                mock.patch.object(autoplay, "_default_api_get", return_value=live_map),
                mock.patch.object(autoplay, "log"),
            ):
                res = autoplay.inject_and_continue(
                    {"node_index": 0},
                    continue_run=False,
                    cache_path=cache_path,
                )
            self.assertEqual(res["status"], "INJECTED")
            self.assertEqual(res["stale_yield_cleared"], "card_reward")
            self.assertEqual(res["decision_key"], "map")
            reloaded = SessionCache(cache_path=cache_path)
            self.assertIsNone(reloaded.get_last_yield())
            self.assertEqual(reloaded.get_combat_decision("map", "active"), {"node_index": 0})
            self.assertIsNone(reloaded.get_combat_decision("card_reward", "active"))

    def test_inject_clears_stale_card_reward_and_skips_mismatched_pick_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = os.path.join(tmp, ".session_cache.json")
            cache = SessionCache(cache_path=cache_path)
            cache.sync_seed("SEED_TEST_2")
            cache.set_last_yield({
                "yield_type": "OUT_OF_COMBAT_DECISION",
                "screen_type": "card_reward",
                "state_context": {},
            })
            live_map = {"state_type": "map", "run": {"seed": "SEED_TEST_2", "act": 1, "floor": 8}}
            with (
                mock.patch.object(autoplay, "_default_api_get", return_value=live_map),
                mock.patch.object(autoplay, "log"),
            ):
                res = autoplay.inject_and_continue(
                    {"decision": "pick", "index": 0},
                    continue_run=False,
                    cache_path=cache_path,
                )
            self.assertEqual(res["status"], "STALE_YIELD_CLEARED")
            self.assertEqual(res["stale_yield_cleared"], "card_reward")
            self.assertEqual(res["live_screen_type"], "map")
            reloaded = SessionCache(cache_path=cache_path)
            self.assertIsNone(reloaded.get_last_yield())
            self.assertIsNone(reloaded.get_combat_decision("map", "active"))
            self.assertIsNone(reloaded.get_combat_decision("card_reward", "active"))

    def test_inject_does_not_clear_matching_card_reward(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = os.path.join(tmp, ".session_cache.json")
            cache = SessionCache(cache_path=cache_path)
            cache.sync_seed("SEED_TEST_3")
            cache.set_last_yield({
                "yield_type": "OUT_OF_COMBAT_DECISION",
                "screen_type": "card_reward",
                "state_context": {},
            })
            live_cr = {"state_type": "card_reward", "run": {"seed": "SEED_TEST_3", "act": 1, "floor": 8}}
            with (
                mock.patch.object(autoplay, "_default_api_get", return_value=live_cr),
                mock.patch.object(autoplay, "log"),
            ):
                res = autoplay.inject_and_continue(
                    {"decision": "pick", "index": 1},
                    continue_run=False,
                    cache_path=cache_path,
                )
            self.assertEqual(res["status"], "INJECTED")
            self.assertNotIn("stale_yield_cleared", res)
            self.assertEqual(res["decision_key"], "card_reward")


if __name__ == "__main__":
    unittest.main()

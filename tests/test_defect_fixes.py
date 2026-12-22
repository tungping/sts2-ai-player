"""
Isolated regression tests for issues encountered during Defect A10 runs (v0.115.0):
1. Ethereal hover-tip leaking "Exhaust" into sieve_card_text / diff_card_upgrade (ECHO_FORM).
2. Upgrade scoring: removing Ethereal alone (ECHO_FORM+) must rank below scaling upgrades
   (DEFRAGMENT+ Focus, CAPACITOR+ Orb Slots), while APPARITION keeps its special bonus.
3. Next-turn energy icon parsing (SCAVENGE+) and Orb Slot parsing (CAPACITOR+) in diff_card_upgrade.
4. LOSS_RECAP_SUMMARY must still persist defeat recap when the game returns to `menu` before
   a retried `inject` completes, and invalid --payload JSON must preserve pending yield state.
"""
import os
import sys
import json
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import autoplay
import sts2_auto.state as state_mod
from sts2_auto.core.session_cache import SessionCache
from sts2_auto.core.semantic_sieve import sieve_card_text, diff_card_upgrade
from sts2_auto.core.draft_engine import evaluate_card_upgrade


class TestDefectRunFixes(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp_dir = self._tmpdir.name
        self.cache_path = os.path.join(self.tmp_dir, ".session_cache.json")
        self.recap_dir = os.path.join(self.tmp_dir, "recaps")
        self.log_dir = os.path.join(self.tmp_dir, "logs")
        os.makedirs(self.recap_dir, exist_ok=True)
        os.makedirs(self.log_dir, exist_ok=True)
        self._orig_recap_dir = state_mod.RECAP_DIR
        self._orig_log_dir = state_mod.LOG_DIR
        state_mod.RECAP_DIR = self.recap_dir
        state_mod.LOG_DIR = self.log_dir
        state_mod.reset_run_history()

    def tearDown(self):
        state_mod.RECAP_DIR = self._orig_recap_dir
        state_mod.LOG_DIR = self._orig_log_dir
        state_mod.reset_run_history()
        self._tmpdir.cleanup()

    def test_01_ethereal_hover_tip_does_not_leak_exhaust(self):
        echo_base = {
            "id": "ECHO_FORM",
            "name": "Echo Form",
            "type": "Power",
            "cost": 3,
            "description": "The first card you play each turn is played an extra time.",
            "keywords": [{"name": "Ethereal"}, {"name": "Exhaust"}],
        }
        echo_upg = {
            "id": "ECHO_FORM",
            "name": "Echo Form+",
            "type": "Power",
            "cost": 3,
            "description": "The first card you play each turn is played an extra time.",
            "keywords": [],
        }
        s_base = sieve_card_text(echo_base, in_combat=True)
        self.assertTrue(s_base["atomic"]["ethereal"])
        self.assertFalse(s_base["atomic"]["exhaust"])

        diff = diff_card_upgrade(echo_base, echo_base, echo_upg)
        self.assertTrue(diff["has_semantic_leap"])
        self.assertIn("Removes Ethereal", diff["leap_summary"])
        self.assertNotIn("Removes Exhaust", diff["leap_summary"])

        # Card with genuine standalone Exhaust AND Ethereal must keep both flags
        both_card = {
            "id": "FAKE_BOTH",
            "name": "Fake Both",
            "type": "Skill",
            "cost": 1,
            "description": "Gain 1 Intangible. Exhaust.\nEthereal.",
            "keywords": [{"name": "Ethereal"}, {"name": "Exhaust"}],
        }
        s_both = sieve_card_text(both_card, in_combat=True)
        self.assertTrue(s_both["atomic"]["ethereal"])
        self.assertTrue(s_both["atomic"]["exhaust"])

        # Card with Exhaust keyword and NO Ethereal must still trust keyword
        ex_only = {
            "id": "FAKE_EX",
            "name": "Fake Ex",
            "type": "Skill",
            "cost": 1,
            "description": "Gain 5 Block.",
            "keywords": [{"name": "Exhaust"}],
        }
        s_ex = sieve_card_text(ex_only, in_combat=True)
        self.assertTrue(s_ex["atomic"]["exhaust"])

    def test_02_capacitor_and_scavenge_upgrade_diffs(self):
        cap_base = {
            "id": "CAPACITOR",
            "name": "Capacitor",
            "type": "Power",
            "cost": 1,
            "description": "Gain 2 Orb Slots.",
            "keywords": [],
        }
        cap_upg = {
            "id": "CAPACITOR",
            "name": "Capacitor+",
            "type": "Power",
            "cost": 1,
            "description": "Gain 3 Orb Slots.",
            "keywords": [],
        }
        cap_diff = diff_card_upgrade(cap_base, cap_base, cap_upg)
        self.assertEqual(cap_diff["atomic_diffs"].get("orb_slots"), 1)
        self.assertFalse(cap_diff["has_semantic_leap"])

        scav_base = {
            "id": "SCAVENGE",
            "name": "Scavenge",
            "type": "Skill",
            "cost": 1,
            "description": "Exhaust a card.\nNext turn, gain [defect_energy_icon.png][defect_energy_icon.png].",
            "keywords": [{"name": "Exhaust"}],
        }
        scav_upg = {
            "id": "SCAVENGE",
            "name": "Scavenge+",
            "type": "Skill",
            "cost": 1,
            "description": "Exhaust a card.\nNext turn, gain [defect_energy_icon.png][defect_energy_icon.png][defect_energy_icon.png].",
            "keywords": [{"name": "Exhaust"}],
        }
        scav_diff = diff_card_upgrade(scav_base, scav_base, scav_upg)
        self.assertEqual(scav_diff["atomic_diffs"].get("next_turn_energy"), 1)
        self.assertEqual(scav_diff["atomic_diffs"].get("energy_gain"), None)
        self.assertFalse(scav_diff["has_semantic_leap"])

    def test_03_defragment_and_capacitor_outrank_echo_form_upgrade(self):
        echo_base = {
            "id": "ECHO_FORM",
            "name": "Echo Form",
            "type": "Power",
            "cost": 3,
            "description": "The first card you play each turn is played an extra time.",
            "keywords": [{"name": "Ethereal"}, {"name": "Exhaust"}],
        }
        echo_upg = {
            "id": "ECHO_FORM",
            "name": "Echo Form+",
            "type": "Power",
            "cost": 3,
            "description": "The first card you play each turn is played an extra time.",
            "keywords": [],
        }
        defrag_base = {
            "id": "DEFRAGMENT",
            "name": "Defragment",
            "type": "Power",
            "cost": 1,
            "description": "Gain 1 Focus.",
            "keywords": [],
        }
        defrag_upg = {
            "id": "DEFRAGMENT",
            "name": "Defragment+",
            "type": "Power",
            "cost": 1,
            "description": "Gain 2 Focus.",
            "keywords": [],
        }
        cap_base = {
            "id": "CAPACITOR",
            "name": "Capacitor",
            "type": "Power",
            "cost": 1,
            "description": "Gain 2 Orb Slots.",
            "keywords": [],
        }
        cap_upg = {
            "id": "CAPACITOR",
            "name": "Capacitor+",
            "type": "Power",
            "cost": 1,
            "description": "Gain 3 Orb Slots.",
            "keywords": [],
        }
        wiki_map = {
            "ECHO_FORM": {"base": echo_base, "upgraded": echo_upg},
            "DEFRAGMENT": {"base": defrag_base, "upgraded": defrag_upg},
            "CAPACITOR": {"base": cap_base, "upgraded": cap_upg},
        }
        with patch("sts2_auto.core.draft_engine.get_wiki_card", side_effect=lambda cid, cname="": wiki_map.get(cid)):
            s_echo = evaluate_card_upgrade(echo_base, deck=[echo_base, defrag_base, cap_base], character="The Defect")
            s_defrag = evaluate_card_upgrade(defrag_base, deck=[echo_base, defrag_base, cap_base], character="The Defect")
            s_cap = evaluate_card_upgrade(cap_base, deck=[echo_base, defrag_base, cap_base], character="The Defect")
        self.assertGreater(s_defrag, s_echo)
        self.assertGreater(s_cap, s_echo)

    def test_04_loss_recap_persists_when_game_returned_to_menu_and_bad_json_preserves_yield(self):
        cache = SessionCache(cache_path=self.cache_path)
        state_mod.run_history.update({
            "character": "The Defect",
            "seed": "R6DK755FASVQ",
            "act": 3,
            "floor": 48,
            "ascension": 10,
            "game_mode": "standard",
            "last_enemy": "AEONGLASS_BOSS",
            "ancient_choice": "Preserved Fog",
            "picked_cards": ["Defragment", "Echo Form"],
            "decision_journal": ["F48 Boss Aeonglass: -71 HP (held Stable Serum)"],
            "model_version": "Gemini Helium (High)",
            "game_version": "v0.115.0",
        })
        game_over_state = {
            "state_type": "game_over",
            "run": {"act": 3, "floor": 48, "seed": "R6DK755FASVQ", "ascension": 10},
            "player": {"character": "The Defect", "hp": 0, "max_hp": 75, "deck": [], "relics": []},
            "game_over": {"is_victory": False, "victory": False, "killer": "AEONGLASS_BOSS"},
        }
        menu_state = {
            "state_type": "menu",
            "menu": {"screen": "main", "options": ["singleplayer", "quit"]},
        }

        with patch("sts2_auto.state.update_from_run_telemetry"), \
             patch("sts2_auto.state.get_latest_run_data", return_value=None):
            # Step 1: Yield LOSS_RECAP_SUMMARY at game_over
            y = autoplay.step_autopilot(
                mode="ooc_only",
                api_get_fn=lambda: game_over_state,
                api_post_fn=lambda _p: {"status": "ok"},
                session_cache=cache,
                recap_dir=self.recap_dir,
                model_version="Gemini Helium (High)",
            )
            self.assertEqual(y["yield_type"], "LOSS_RECAP_SUMMARY")
            self.assertIsNotNone(cache.get_last_yield())

            # Step 2: Invalid --payload JSON must error without clearing last_yield
            rc = autoplay.main([
                "inject",
                "--cache-path", self.cache_path,
                "--payload", r'{"reflection": "bad \x27 escape"}',
            ])
            self.assertEqual(rc, 1)
            reloaded = SessionCache(cache_path=self.cache_path)
            self.assertEqual((reloaded.get_last_yield() or {}).get("yield_type"), "LOSS_RECAP_SUMMARY")

            # Step 3: Valid retry while client is ALREADY at main menu still persists recap
            res = autoplay.inject_and_continue(
                {"model": "Gemini Helium (High)", "reflection": "F48 Aeonglass defeat test summary."},
                mode="ooc_only",
                api_get_fn=lambda: menu_state,
                api_post_fn=lambda _p: {"status": "ok"},
                session_cache=reloaded,
                recap_dir=self.recap_dir,
                model_version="Gemini Helium (High)",
            )
            self.assertEqual(res["status"], "RUN_COMPLETE")
            self.assertFalse(res["victory"])
            self.assertTrue(res["returned_to_menu"])
            self.assertTrue(res["ai_reflection_recorded"])
            self.assertTrue(res["recap_written_from_snapshot"])

            recap_files = os.listdir(self.recap_dir)
            self.assertEqual(len(recap_files), 1)
            with open(os.path.join(self.recap_dir, recap_files[0]), encoding="utf-8") as f:
                content = f.read()
            self.assertIn("R6DK755FASVQ", content)
            self.assertIn("AEONGLASS_BOSS", content)
            self.assertIn("F48 Aeonglass defeat test summary.", content)

            # Step 4: Transient loss_recap is cleared (no duplicate write on next menu poll)
            reloaded_after = SessionCache(cache_path=self.cache_path)
            self.assertFalse(
                any(k.startswith("loss_recap::") for k in reloaded_after.transient_combat_decisions)
            )
            self.assertIsNone(reloaded_after.get_last_yield())


if __name__ == "__main__":
    unittest.main()

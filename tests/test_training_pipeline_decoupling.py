"""Unit tests for R6/R7 training pipeline decoupling (pure-A10 RG/CV + bounded conformal shrinkage)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from scripts import build_combat_value_dataset, build_dataset, colab_train_risk_gate  # noqa: E402


class TestTrainingPipelineDecoupling(unittest.TestCase):
    def test_build_dataset_ascension_filter_isolates_a10_from_a0(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "mixed.jsonl")
            recs = [
                {
                    "record_type": "combat_outcome",
                    "build_id": "v0.115.0",
                    "character": "DEFECT",
                    "ascension": 0,
                    "seed": "s_a0",
                    "act": 1,
                    "floor": 4,
                    "encounter_id": "SLIMES_WEAK",
                    "hp_before": 75,
                    "max_hp": 75,
                    "hp_after": 72,
                    "combat_hp_loss": 3,
                    "turns": 3,
                    "deck": [{"id": "ZAP"}],
                },
                {
                    "record_type": "combat_outcome",
                    "build_id": "v0.115.0",
                    "character": "DEFECT",
                    "ascension": 10,
                    "seed": "s_a10",
                    "act": 1,
                    "floor": 4,
                    "encounter_id": "SLIMES_WEAK",
                    "hp_before": 75,
                    "max_hp": 75,
                    "hp_after": 60,
                    "combat_hp_loss": 15,
                    "turns": 4,
                    "deck": [{"id": "ZAP"}],
                },
            ]
            with open(p, "w", encoding="utf-8") as fp:
                for r in recs:
                    fp.write(json.dumps(r) + "\n")

            all_rows, _ = build_dataset.load_combat_records([p], character_filter="DEFECT", build_id_filter="v0.115.0")
            self.assertEqual(len(all_rows), 2)

            a10_rows, stats = build_dataset.load_combat_records(
                [p], character_filter="DEFECT", build_id_filter="v0.115.0", ascension_filter=10
            )
            self.assertEqual(len(a10_rows), 1)
            self.assertEqual(a10_rows[0]["seed"], "s_a10")
            self.assertEqual(stats["filtered_out"], 1)

    def test_build_combat_value_ascension_filter_isolates_a10_turns(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "mixed_turns.jsonl")
            recs = [
                {
                    "record_type": "combat_turn_snapshot",
                    "build_id": "v0.115.0",
                    "character": "NECROBINDER",
                    "seed": "n_a0",
                    "combat_idx": 0,
                    "snapshot": {"act": 1, "floor": 5, "ascension": 0, "round_num": 1},
                    "rem_hp_loss": 2,
                    "died": False,
                    "rem_turns": 3,
                },
                {
                    "record_type": "combat_turn_snapshot",
                    "build_id": "v0.115.0",
                    "character": "NECROBINDER",
                    "seed": "n_a10",
                    "combat_idx": 0,
                    "snapshot": {"act": 1, "floor": 5, "ascension": 10, "round_num": 1},
                    "rem_hp_loss": 18,
                    "died": False,
                    "rem_turns": 4,
                },
            ]
            with open(p, "w", encoding="utf-8") as fp:
                for r in recs:
                    fp.write(json.dumps(r) + "\n")

            all_turns = build_combat_value_dataset.load_turn_records([p], character="NECROBINDER", build_id="v0.115.0")
            self.assertEqual(len(all_turns), 2)

            a10_turns = build_combat_value_dataset.load_turn_records(
                [p], character="NECROBINDER", build_id="v0.115.0", ascension_filter=10
            )
            self.assertEqual(len(a10_turns), 1)
            self.assertEqual(a10_turns[0]["seed"], "n_a10")

    def test_conformal_room_offsets_prevent_small_sample_elite_explosion(self):
        # 400 well-calibrated monster rows (residuals ~ 0.0) + 60 elite rows with huge +12.0 tail spikes
        va_y = [10.0] * 400 + [30.0] * 10 + [10.0] * 50
        va_p90 = [10.0] * 400 + [18.0] * 10 + [10.0] * 50
        va_rooms = ["monster"] * 400 + ["elite"] * 60

        global_off, room_offs = colab_train_risk_gate.compute_shrunk_room_conformal_offsets(
            va_y, va_p90, va_rooms, alpha=0.90
        )
        # Raw elite conformal offset would be +12.0; shrunk & bounded offset must stay <= global + 1.5
        self.assertLessEqual(room_offs["elite"], global_off + 1.5)
        self.assertLess(room_offs["elite"], 2.0)
        # Boss slice has < min_room_n rows -> cleanly falls back to global_off
        self.assertEqual(room_offs["boss"], global_off)


if __name__ == "__main__":
    unittest.main()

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

from scripts import build_combat_value_dataset  # noqa: E402


class TestTrainingPipelineDecoupling(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()

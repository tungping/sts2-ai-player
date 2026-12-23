import csv
import json
import os
import sys
import tarfile
import tempfile
import unittest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from scripts import build_dataset as bd
from sts2_auto.core import feature_encoder as fe


def _make_combat_record(seed: str, floor: int, ascension: int = 10, hp_loss: int = 8, policy_tag: str = "headless_a10_heur", used_potion: bool = False):
    return {
        "record_type": "combat_outcome",
        "schema_ver": "1.0.0",
        "ts": 1700000000 + floor,
        "build_id": "v0.115.0",
        "seed": seed,
        "character": "SILENT",
        "ascension": ascension,
        "policy_tag": policy_tag,
        "act": 1 if floor <= 17 else 2,
        "floor": floor,
        "room_type": "elite" if floor == 9 else "monster",
        "encounter_id": "BYRDONIS_ELITE" if floor == 9 else "NIBBITS_NORMAL",
        "enemies": [{"id": "BYRDONIS" if floor == 9 else "NIBBIT", "max_hp": 45}],
        "hp_before": 60,
        "max_hp": 70,
        "gold": 99,
        "deck": [
            {"id": "STRIKE_SILENT", "upgraded": False},
            {"id": "DEFEND_SILENT", "upgraded": False},
            {"id": "NEUTRALIZE", "upgraded": True},
            {"id": "SURVIVOR", "upgraded": False},
        ],
        "relics": ["RING_OF_THE_SNAKE"],
        "potions_before": ["FIRE_POTION"] if used_potion else [],
        "hp_after": max(0, 60 - hp_loss),
        "raw_hp_delta": hp_loss,
        "post_combat_heal_est": 0,
        "combat_hp_loss": hp_loss,
        "potions_used": ["FIRE_POTION"] if used_potion else [],
        "used_any_potion": used_potion,
        "turns": 4,
        "died": hp_loss >= 60,
    }


class TestBuildDataset(unittest.TestCase):
    def test_seed_grouped_split_zero_leakage_and_tarball_package(self):
        with tempfile.TemporaryDirectory() as td:
            in_jsonl = os.path.join(td, "telemetry.jsonl")
            out_tar = os.path.join(td, "export", "sts2_dataset_test.tar.gz")

            with open(in_jsonl, "w", encoding="utf-8") as fp:
                # 20 distinct seeds across A10 and A0, 3 combats each -> 60 valid combat rows
                for i in range(15):
                    seed = f"seed_a10_{i:03d}"
                    for fl in (2, 5, 9):
                        fp.write(json.dumps(_make_combat_record(seed, fl, ascension=10, hp_loss=fl + i, used_potion=(fl == 9))) + "\n")
                for i in range(5):
                    seed = f"seed_a00_{i:03d}"
                    for fl in (2, 18):
                        fp.write(json.dumps(_make_combat_record(seed, fl, ascension=0, hp_loss=4, policy_tag="headless_a00_exp15")) + "\n")
                # Duplicate row (must be dropped)
                fp.write(json.dumps(_make_combat_record("seed_a10_000", 2, ascension=10, hp_loss=2)) + "\n")
                # Macro row (must be skipped)
                fp.write(json.dumps({"record_type": "macro_decision", "seed": "seed_a10_000"}) + "\n")
                # Dirty row missing encounter_id (must be dropped)
                bad = _make_combat_record("seed_dirty", 3, ascension=10, hp_loss=5)
                bad["encounter_id"] = ""
                fp.write(json.dumps(bad) + "\n")

            manifest = bd.build_dataset_package(
                input_paths=[in_jsonl],
                mechanism_table_path=bd.DEFAULT_MECHANISM_TABLE,
                output_tar_gz=out_tar,
                character_filter="SILENT",
                build_id_filter="v0.115.0",
            )

            self.assertEqual(manifest["total_rows"], 55)
            self.assertEqual(manifest["bad_feature_rows_dropped"], 0)
            self.assertEqual(manifest["load_stats"]["duplicates_dropped"], 1)
            self.assertEqual(manifest["load_stats"]["macro_skipped"], 1)
            self.assertEqual(manifest["load_stats"]["dirty_dropped"], 1)
            self.assertEqual(manifest["feature_dim"], len(fe.FEATURE_NAMES))
            self.assertEqual(manifest["feature_schema_hash"], fe.compute_feature_schema_hash())
            self.assertTrue(os.path.isfile(out_tar))

            # Verify archive contents: ONLY CSVs and manifest JSON, never game binaries
            with tarfile.open(out_tar, "r:gz") as tar:
                names = sorted(tar.getnames())
            self.assertEqual(names, ["dataset_manifest.json", "test.csv", "train.csv", "val.csv"])

            # Verify strict zero seed leakage across CSV files
            split_seeds = {}
            for sp in ("train", "val", "test"):
                csv_p = os.path.join(manifest["stage_dir"], f"{sp}.csv")
                with open(csv_p, "r", encoding="utf-8") as fp:
                    reader = csv.DictReader(fp)
                    rows = list(reader)
                split_seeds[sp] = {r["seed"] for r in rows}
                self.assertEqual(len(rows), manifest["splits"][sp]["rows"])
                for fname in fe.FEATURE_NAMES:
                    self.assertIn(fname, reader.fieldnames)

            self.assertEqual(split_seeds["train"] & split_seeds["val"], set())
            self.assertEqual(split_seeds["train"] & split_seeds["test"], set())
            self.assertEqual(split_seeds["val"] & split_seeds["test"], set())
            self.assertGreater(len(split_seeds["train"]), 0)
            self.assertGreater(len(split_seeds["val"]), 0)
            self.assertGreater(len(split_seeds["test"]), 0)


if __name__ == "__main__":
    unittest.main()

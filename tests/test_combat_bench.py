import gzip
import json
import os
import sys
import tempfile
import unittest
from argparse import Namespace

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from scripts import combat_bench as cb


class TestCombatBenchExclude(unittest.TestCase):
    def test_cmd_build_excludes_run_hash_and_scenario_id(self):
        with tempfile.TemporaryDirectory() as td:
            cat_path = os.path.join(td, "cat.json")
            with open(cat_path, "w", encoding="utf-8") as fp:
                json.dump({"cards": [{"id": "STRIKE_IRONCLAD"}, {"id": "DEFEND_IRONCLAD"}, {"id": "BASH"}, {"id": "ASCENDERS_BANE"}], "relics": [{"id": "BURNING_BLOOD"}]}, fp)

            def _mk_run(rhash: str, enc: str):
                return {
                    "build_id": "v0.115.0",
                    "ascension": 10,
                    "game_mode": "standard",
                    "is_custom_game": False,
                    "was_abandoned": False,
                    "modifiers": [],
                    "run_hash": rhash,
                    "win": False,
                    "players": [{
                        "character": "CHARACTER.IRONCLAD",
                        "deck": [{"id": "CARD.STRIKE_IRONCLAD"}] * 5 + [{"id": "CARD.DEFEND_IRONCLAD"}] * 4 + [{"id": "CARD.BASH"}, {"id": "CARD.ASCENDERS_BANE"}],
                    }],
                    "map_point_history": [[{
                        "map_point_type": "monster",
                        "rooms": [{"room_type": "monster", "model_id": f"ENCOUNTER.{enc}", "turns_taken": 3}],
                        "player_stats": [{"current_hp": 60, "max_hp": 80, "damage_taken": 10, "hp_healed": 0, "current_gold": 99}],
                    }]],
                }

            in_path = os.path.join(td, "runs.jsonl.gz")
            with gzip.open(in_path, "wt", encoding="utf-8") as fp:
                fp.write(json.dumps(_mk_run("EXCLHASH123456", "ENC_EXCL")) + "\n")
                fp.write(json.dumps(_mk_run("KEEPHASH123456", "ENC_KEEP")) + "\n")
                fp.write(json.dumps(_mk_run("SIDEXHASH12345", "ENC_SID")) + "\n")

            ex_path = os.path.join(td, "exclude.jsonl")
            with open(ex_path, "w", encoding="utf-8") as fp:
                fp.write(json.dumps({"run_hash": "EXCLHASH1234", "scenario_id": "unrelated"}) + "\n")
                fp.write(json.dumps({"scenario_id": "ironclad_a1_mon_f1_SIDEXHAS"}) + "\n")

            out_path = os.path.join(td, "out.jsonl")
            args = Namespace(
                input=in_path,
                catalog=cat_path,
                output=out_path,
                build_id="v0.115.0",
                ascension=10,
                monster_per_cell=2,
                elite_per_cell=0,
                boss_per_cell=0,
                salt="test_salt",
                exclude_bench=[ex_path],
            )
            rc = cb.cmd_build(args)
            self.assertEqual(rc, 0)
            rows = [json.loads(l) for l in open(out_path, encoding="utf-8") if l.strip()]
            self.assertEqual([r["encounter_id"] for r in rows], ["ENC_KEEP"])

    def test_cmd_build_filters_modded_enchantments_and_encounters(self):
        with tempfile.TemporaryDirectory() as td:
            cat_path = os.path.join(td, "cat.json")
            with open(cat_path, "w", encoding="utf-8") as fp:
                json.dump({
                    "cards": [{"id": "STRIKE_IRONCLAD"}, {"id": "DEFEND_IRONCLAD"}, {"id": "BASH"}, {"id": "ASCENDERS_BANE"}],
                    "relics": [{"id": "BURNING_BLOOD"}],
                    "enchantments": [{"id": "ADROIT"}],
                    "acts": [{"act_id": "OVERGROWTH", "pools": {"regular": ["ENC_NATIVE"]}}],
                }, fp)

            def _mk_run(rhash: str, enc: str, ench=None):
                ps0 = {"current_hp": 60, "max_hp": 80, "damage_taken": 10, "hp_healed": 0, "current_gold": 99}
                if ench:
                    ps0["cards_enchanted"] = [{"card": {"id": "CARD.STRIKE_IRONCLAD", "enchantment": {"id": ench, "amount": 1}}, "enchantment": ench}]
                return {
                    "build_id": "v0.115.0",
                    "ascension": 10,
                    "game_mode": "standard",
                    "is_custom_game": False,
                    "was_abandoned": False,
                    "modifiers": [],
                    "run_hash": rhash,
                    "win": False,
                    "players": [{
                        "character": "CHARACTER.IRONCLAD",
                        "deck": [{"id": "CARD.STRIKE_IRONCLAD"}] * 5 + [{"id": "CARD.DEFEND_IRONCLAD"}] * 4 + [{"id": "CARD.BASH"}, {"id": "CARD.ASCENDERS_BANE"}],
                    }],
                    "map_point_history": [[{
                        "map_point_type": "monster",
                        "rooms": [{"room_type": "monster", "model_id": f"ENCOUNTER.{enc}", "turns_taken": 3}],
                        "player_stats": [ps0],
                    }]],
                }

            in_path = os.path.join(td, "runs.jsonl.gz")
            with gzip.open(in_path, "wt", encoding="utf-8") as fp:
                fp.write(json.dumps(_mk_run("MODENC12345678", "THINGS_VAKUU_REMNANT_ELITE")) + "\n")
                fp.write(json.dumps(_mk_run("MODENCH1234567", "ENC_NATIVE", ench="THINGS_OVERCLOCKED")) + "\n")
                fp.write(json.dumps(_mk_run("OKRUN123456789", "ENC_NATIVE", ench="ADROIT")) + "\n")

            out_path = os.path.join(td, "out.jsonl")
            args = Namespace(
                input=in_path, catalog=cat_path, output=out_path,
                build_id="v0.115.0", ascension=10,
                monster_per_cell=3, elite_per_cell=0, boss_per_cell=0,
                salt="test_salt", exclude_bench=[],
            )
            self.assertEqual(cb.cmd_build(args), 0)
            rows = [json.loads(l) for l in open(out_path, encoding="utf-8") if l.strip()]
            self.assertEqual([r["run_hash"] for r in rows], ["OKRUN1234567"])


if __name__ == "__main__":
    unittest.main()

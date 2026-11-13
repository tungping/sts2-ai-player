import os
import sys
import unittest
import tempfile
import shutil
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import sts2_auto.config as config
import sts2_auto.state as state
from sts2_auto.state import (
    write_run_recap,
    write_loss_recap,
    record_victory_telemetry,
    run_history,
)
from sts2_auto.adaptive import (
    parse_recap_markdown_runs,
    evolve_macro_strategy_on_batch_complete,
)


class TestRecapSystem(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.orig_config_recap_dir = config.RECAP_DIR
        self.orig_state_recap_dir = state.RECAP_DIR
        config.RECAP_DIR = self.test_dir
        state.RECAP_DIR = self.test_dir

    def tearDown(self):
        config.RECAP_DIR = self.orig_config_recap_dir
        state.RECAP_DIR = self.orig_state_recap_dir
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_recap_dir_name_has_no_losses(self):
        """Verifies that the configured RECAP_DIR does not contain 'losses' (case-insensitive)."""
        self.assertNotIn("losses", self.orig_config_recap_dir.lower())
        self.assertTrue(self.orig_config_recap_dir.endswith("STS2 Recap"))

    @patch("time.sleep", return_value=None)
    @patch("sts2_auto.state.get_latest_run_data")
    @patch("sts2_auto.state.update_from_run_telemetry")
    def test_write_loss_run_records_failure_analysis(self, mock_telemetry, mock_run_data, mock_sleep):
        mock_run_data.return_value = None
        run_history["character"] = "The Silent"
        run_history["seed"] = "TEST_LOSS_SEED"
        run_history["act"] = 2
        run_history["floor"] = 24
        run_history["picked_cards"] = ["Bouncing Flask", "Backflip"]
        run_history["last_enemy"] = "Kaiser Crab Boss"
        run_history["ancient_choice"] = "Nutritious Oyster"
        run_history["events"] = ["第3层【Doors:Dark】"]

        write_run_recap(is_win=False)

        recap_file = os.path.join(self.test_dir, "recap_batch_1.md")
        self.assertTrue(os.path.exists(recap_file))

        with open(recap_file, "r", encoding="utf-8") as f:
            content = f.read()

        # Loss run must include failure analysis metrics
        self.assertIn("### 对局 1", content)
        self.assertIn("- **游戏版本**：", content)
        self.assertIn("- **止步层数**：第 2 幕 第 24 层", content)
        self.assertIn("- **战败原因**：【Kaiser Crab Boss】", content)
        self.assertIn("- **道中大战损**：", content)
        self.assertNotIn("- **对局结果**：通关", content)

        # Telemetry updated with is_win=False
        mock_telemetry.assert_called_once()
        self.assertFalse(mock_telemetry.call_args[1]["is_win"])

    @patch("time.sleep", return_value=None)
    @patch("sts2_auto.state.get_latest_run_data")
    @patch("sts2_auto.state.update_from_run_telemetry")
    def test_write_win_run_records_only_victory_no_failure_analysis(self, mock_telemetry, mock_run_data, mock_sleep):
        mock_run_data.return_value = None
        run_history["character"] = "Ironclad"
        run_history["seed"] = "TEST_WIN_SEED"
        run_history["act"] = 3
        run_history["floor"] = 35
        run_history["picked_cards"] = ["Bash", "Armaments", "Demon Slayer"]
        run_history["last_enemy"] = "Final Boss"
        run_history["ancient_choice"] = "Burning Blood"
        run_history["events"] = []

        write_run_recap(is_win=True)

        recap_file = os.path.join(self.test_dir, "recap_batch_1.md")
        self.assertTrue(os.path.exists(recap_file))

        with open(recap_file, "r", encoding="utf-8") as f:
            content = f.read()

        # Victory run MUST state outcome as '通关'
        self.assertIn("- **对局结果**：通关", content)

        # Victory run MUST NOT include failure-analysis records:
        self.assertNotIn("- **战败原因**", content)
        self.assertNotIn("- **道中大战损**", content)
        self.assertNotIn("- **止步层数**", content)

        # General run stats should still be recorded
        self.assertIn("- **游戏版本**：", content)
        self.assertIn("- **职业**：Ironclad", content)
        self.assertIn("- **种子**：`TEST_WIN_SEED`", content)
        self.assertIn("- **开局遗物**：Burning Blood", content)
        self.assertIn("- **抓牌记录**：Bash、Armaments、Demon Slayer", content)

        # Telemetry updated with is_win=True
        mock_telemetry.assert_called_once()
        self.assertTrue(mock_telemetry.call_args[1]["is_win"])

    def test_parse_recap_runs_distinguishes_wins_and_losses(self):
        sample_recap = os.path.join(self.test_dir, "recap_batch_1.md")
        with open(sample_recap, "w", encoding="utf-8") as f:
            f.write("""# Slay the Spire 2 对局记录 (批次 1)

### 对局 1
- **开始时间**：2026-11-10 17:07
- **游戏版本**：v0.113.0
- **职业**：静默猎手 (The Silent)
- **种子**：`LOSS_SEED_1`
- **止步层数**：第 1 幕 第 8 层
- **战败原因**：【Gremlin Merc】(-18血)
- **开局遗物**：Nutritious Oyster
- **抓牌记录**：Bouncing Flask
- **事件选择**：无
- **道中大战损**：第7层【Thieving Hopper】(-12血)
---

### 对局 2
- **开始时间**：2026-11-10 18:20
- **职业**：铁甲战士 (Ironclad)
- **种子**：`WIN_SEED_2`
- **对局结果**：通关
- **开局遗物**：Burning Blood
- **抓牌记录**：Bash、Armaments
- **事件选择**：无
<!-- 达成：第3幕 第35层 -->
---
""")

        runs = parse_recap_markdown_runs(sample_recap)
        self.assertEqual(len(runs), 2)

        # Check loss run
        r1 = runs[0]
        self.assertFalse(r1["is_win"])
        self.assertEqual(r1["game_version"], "v0.113.0")
        self.assertEqual(r1["killer_name"], "Gremlin Merc")
        self.assertEqual(r1["killer_dmg"], 18)
        self.assertEqual(len(r1["damage_events"]), 1)
        self.assertEqual(r1["floor"], 8)

        # Check win run
        r2 = runs[1]
        self.assertTrue(r2["is_win"])
        self.assertEqual(r2["killer_name"], "")
        self.assertEqual(r2["killer_dmg"], 0)
        self.assertEqual(r2["damage_events"], [])
        self.assertEqual(r2["floor"], 35)
        self.assertEqual(r2["act"], 3)


if __name__ == "__main__":
    unittest.main()

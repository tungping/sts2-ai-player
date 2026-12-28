import os
import sys
import unittest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from scripts.fork_rollout import (
    ForkHeadlessClient,
    RolloutOutcome,
    _default_simple_policy,
    paired_delta,
    summarize_rollouts,
)


class TestForkRolloutHelpers(unittest.TestCase):
    def test_summarize_rollouts_empty_and_populated(self):
        self.assertEqual(summarize_rollouts([])["n"], 0)
        outs = [
            RolloutOutcome(index=0, child_pid=101, seed=1, outcome="won", hp_start=70, hp_end=60, hp_delta=-10, rounds=5),
            RolloutOutcome(index=1, child_pid=102, seed=2, outcome="wiped", hp_start=70, hp_end=0, hp_delta=-70, rounds=8),
            RolloutOutcome(index=2, child_pid=103, seed=3, outcome="won", hp_start=70, hp_end=70, hp_delta=0, rounds=4),
            RolloutOutcome(index=3, child_pid=104, seed=4, outcome="error", hp_start=70, hp_end=70, hp_delta=0, rounds=0),
            RolloutOutcome(index=4, child_pid=105, seed=5, outcome="truncated", hp_start=70, hp_end=65, hp_delta=-5, rounds=30),
        ]
        s = summarize_rollouts(outs)
        self.assertEqual(s["n"], 5)
        self.assertEqual(s["wins"], 2)
        self.assertEqual(s["wiped"], 1)
        self.assertEqual(s["aborted"], 0)
        self.assertEqual(s["truncated"], 1)
        self.assertEqual(s["errors"], 1)
        self.assertAlmostEqual(s["win_rate"], 0.4, places=4)
        self.assertAlmostEqual(s["mean_hp_loss"], 17.0, places=3)
        self.assertAlmostEqual(s["mean_rounds"], 9.4, places=2)

    def test_paired_delta_matches_common_random_numbers(self):
        base = [
            RolloutOutcome(index=0, child_pid=1, seed=10, outcome="won", hp_start=70, hp_end=50),
            RolloutOutcome(index=1, child_pid=2, seed=20, outcome="wiped", hp_start=70, hp_end=0),
            RolloutOutcome(index=2, child_pid=3, seed=30, outcome="won", hp_start=70, hp_end=60),
        ]
        cand = [
            RolloutOutcome(index=0, child_pid=4, seed=20, outcome="won", hp_start=70, hp_end=40),
            RolloutOutcome(index=1, child_pid=5, seed=10, outcome="won", hp_start=70, hp_end=60),
            RolloutOutcome(index=2, child_pid=6, seed=99, outcome="won", hp_start=70, hp_end=70),
        ]
        d = paired_delta(base, cand)
        self.assertEqual(d["n"], 2)
        self.assertAlmostEqual(d["win_delta"], 0.5, places=4)
        # seed 10: 10 - 20 = -10; seed 20: 30 - 70 = -40 -> mean = -25.0
        self.assertAlmostEqual(d["hp_loss_delta"], -25.0, places=3)
        self.assertLess(d["t"], 0.0)

    def test_default_simple_policy_decisions(self):
        p_sel = _default_simple_policy({"decision": "card_select"})
        self.assertEqual(p_sel["action"], "select_cards")
        p_play = _default_simple_policy({
            "decision": "combat_play",
            "energy": 2,
            "hand": [{"id": "CARD.STRIKE", "cost": 1, "type": "Attack", "playable": True}],
            "enemies": [{"hp": 10}, {"hp": 12}],
        })
        self.assertEqual(p_play["action"], "play_card")
        self.assertEqual(p_play["args"]["card_index"], 0)
        self.assertEqual(p_play["args"]["target_index"], 0)
        p_skip = _default_simple_policy({
            "decision": "combat_play",
            "energy": 2,
            "hand": [
                {"id": "CARD.ASCENDERS_BANE", "cost": 0, "type": "Curse", "can_play": False},
                {"id": "CARD.STRIKE_IRONCLAD", "cost": 1, "type": "Attack", "can_play": True},
            ],
            "enemies": [{"hp": 10}, {"hp": 12}],
        })
        self.assertEqual(p_skip["action"], "play_card")
        self.assertEqual(p_skip["args"]["card_index"], 1)
        self.assertEqual(p_skip["args"]["target_index"], 0)
        p_end = _default_simple_policy({
            "decision": "combat_play",
            "energy": 0,
            "hand": [{"id": "CARD.STRIKE", "cost": 1, "type": "Attack", "playable": True}],
            "enemies": [{"hp": 10}],
        })
        self.assertEqual(p_end["action"], "end_turn")

    def test_fork_headless_client_sets_non_concurrent_gc_env(self):
        from unittest.mock import MagicMock, patch
        import io
        captured = {}
        fake_proc = MagicMock()
        fake_proc.stdout.fileno.return_value = 99
        def fake_popen(_cmd, **kw):
            captured["env"] = kw["env"]
            return fake_proc
        with patch("scripts.fork_rollout.subprocess.Popen", side_effect=fake_popen), \
             patch("scripts.fork_rollout.select.select", return_value=([99], [], [])), \
             patch("scripts.fork_rollout.os.read", return_value=b'{"type":"ready"}\n'):
            cli = ForkHeadlessClient(fork_env=True)
            res = cli.start()
        self.assertEqual(res["type"], "ready")
        self.assertEqual(captured["env"]["DOTNET_EnableWriteXorExecute"], "0")
        self.assertEqual(captured["env"]["DOTNET_TieredCompilation"], "0")
        self.assertEqual(captured["env"]["DOTNET_gcConcurrent"], "0")
        self.assertEqual(captured["env"]["DOTNET_gcServer"], "0")


if __name__ == "__main__":
    unittest.main()

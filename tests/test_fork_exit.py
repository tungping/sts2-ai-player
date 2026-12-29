import os
import sys
import unittest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from scripts import fork_exit as fe
from scripts import fork_rollout as fr
from sts2_auto.core import combat_engine as ce


class TestForkExit(unittest.TestCase):
    def test_derive_crn_seeds_deterministic_and_turn_sensitive(self):
        s1 = fe._derive_crn_seeds("sc_1", 2, 1, 8)
        s2 = fe._derive_crn_seeds("sc_1", 2, 1, 8)
        s3 = fe._derive_crn_seeds("sc_1", 3, 1, 8)
        self.assertEqual(s1, s2)
        self.assertEqual(len(set(s1)), 8)
        self.assertNotEqual(s1, s3)
        self.assertTrue(all(x > 0 for x in s1))

    def test_choose_best_candidate_conservative_gate_and_decensored_won_loss(self):
        cands = [
            {"card_index": 0, "card_id": "STRIKE_IRONCLAD", "beam_score": 10.0, "est_unblk": 5},
            {"card_index": 1, "card_id": "DEFEND_IRONCLAD", "beam_score": 9.5, "est_unblk": 0},
            {"card_index": 2, "card_id": "BAD_PLAY", "beam_score": 8.0, "est_unblk": 10},
        ]
        # Candidate 1 has tiny HP win (-0.5) < min_hp_margin=1.0 -> must NOT flip
        outs_noise = [
            [
                fr.RolloutOutcome(0, 1, 10, "won", hp_start=50, hp_end=40),
                fr.RolloutOutcome(1, 2, 20, "wiped", hp_start=50, hp_end=0),
            ],
            [
                fr.RolloutOutcome(0, 3, 10, "won", hp_start=50, hp_end=41),
                fr.RolloutOutcome(1, 4, 20, "wiped", hp_start=50, hp_end=0),
            ],
            [
                fr.RolloutOutcome(0, 5, 10, "error", hp_start=50, hp_end=50),
                fr.RolloutOutcome(1, 6, 20, "won", hp_start=50, hp_end=50),
            ],
        ]
        r_noise = fe.choose_best_candidate_from_rollouts(cands, outs_noise, min_hp_margin=1.0)
        self.assertEqual(r_noise["chosen_idx"], 0)
        self.assertFalse(r_noise["flipped_from_beam0"])
        self.assertEqual(r_noise["summaries"][0]["mean_hp_loss_if_won"], 10.0)
        self.assertEqual(r_noise["summaries"][1]["mean_hp_loss_if_won"], 9.0)

        # Candidate 1 wins an extra fight -> MUST flip (ignoring errored candidate 2)
        outs_win = [
            [
                fr.RolloutOutcome(0, 1, 10, "won", hp_start=50, hp_end=40),
                fr.RolloutOutcome(1, 2, 20, "wiped", hp_start=50, hp_end=0),
            ],
            [
                fr.RolloutOutcome(0, 3, 10, "won", hp_start=50, hp_end=35),
                fr.RolloutOutcome(1, 4, 20, "won", hp_start=50, hp_end=20),
            ],
            [
                fr.RolloutOutcome(0, 5, 10, "won", hp_start=50, hp_end=50),
                fr.RolloutOutcome(1, 6, 20, "error", hp_start=50, hp_end=50),
            ],
        ]
        r_win = fe.choose_best_candidate_from_rollouts(cands, outs_win, min_hp_margin=1.0)
        self.assertEqual(r_win["chosen_idx"], 1)
        self.assertTrue(r_win["flipped_from_beam0"])
        self.assertEqual(r_win["best_crn_idx"], 1)

    def test_beam_search_captures_top_k_distinct_first_actions(self):
        hand = [
            {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1, "can_play": True, "target_type": "AnyEnemy", "damage": 6, "description": "Deal 6 damage."},
            {"index": 1, "id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": 1, "can_play": True, "target_type": "Self", "block": 5, "description": "Gain 5 Block."},
            {"index": 2, "id": "BASH", "name": "Bash", "type": "Attack", "cost": 2, "can_play": True, "target_type": "AnyEnemy", "damage": 8, "description": "Deal 8 damage. Apply 2 Vulnerable."},
        ]
        enemies = [
            {"index": 0, "entity_id": "E0", "id": "SLIME", "name": "Slime", "hp": 40, "max_hp": 40, "block": 0, "intents": [{"type": "Attack", "damage": 10, "hits": 1, "label": "10"}], "powers": []},
        ]
        state = {
            "state_type": "monster",
            "in_combat": True,
            "run": {"act": 1, "floor": 2, "ascension": 10, "build_id": "v0.115.0"},
            "player": {"character": "IRONCLAD", "hp": 60, "max_hp": 80, "block": 0, "energy": 3, "stars": 0, "hand": hand, "draw_pile": [], "discard_pile": [], "relics": [], "potions": [], "powers": []},
            "battle": {"is_play_phase": True, "round": 1, "room_type": "monster", "enemies": enemies, "hand": hand},
        }
        details = {"_capture_top_k": 4}
        posted = []
        ce.handle_combat(state, api_post_fn=lambda p: (posted.append(p) or {"status": "ok"}), yield_for_agent=False, allow_proactive_potions=False, beam_details=details)
        top_cands = details.get("top_candidates") or []
        self.assertGreaterEqual(len(top_cands), 2)
        keys = [(c["card_index"], c["target"]) for c in top_cands]
        self.assertEqual(len(keys), len(set(keys)))

    def test_summarize_paired_eval(self):
        rows = [
            {"scenario_id": "a", "mode": "baseline", "died": True, "hp_loss": 60},
            {"scenario_id": "a", "mode": "exit_topk", "died": False, "hp_loss": 20, "forked_turns": 4, "flipped_turns": 1},
            {"scenario_id": "b", "mode": "baseline", "died": False, "hp_loss": 15},
            {"scenario_id": "b", "mode": "exit_topk", "died": False, "hp_loss": 15, "forked_turns": 2, "flipped_turns": 0},
        ]
        s = fe.summarize_paired_eval(rows)
        self.assertEqual(s["n"], 2)
        self.assertEqual(s["win_delta_pp"], 50.0)
        self.assertEqual(s["hp_loss_delta"], -20.0)
        self.assertEqual(s["wlt"], "1W/0L/1T")
        self.assertEqual(s["flip_rate"], round(1 / 6, 3))

    def test_load_scenarios_per_char_and_resume(self):
        import json, tempfile
        with tempfile.TemporaryDirectory() as td:
            bp = os.path.join(td, "bench.jsonl")
            outp = os.path.join(td, "eval.jsonl")
            with open(bp, "w", encoding="utf-8") as fp:
                for ch in ("ironclad", "silent", "defect"):
                    for i in range(4):
                        fp.write(json.dumps({"scenario_id": f"{ch}_{i}", "character": ch, "room_type": "elite"}) + "\n")
            with open(outp, "w", encoding="utf-8") as fp:
                fp.write(json.dumps({"scenario_id": "ironclad_0", "mode": "baseline"}) + "\n")
                fp.write(json.dumps({"scenario_id": "ironclad_0", "mode": "exit_topk"}) + "\n")
                fp.write(json.dumps({"scenario_id": "silent_0", "mode": "baseline"}) + "\n")
            done, existing = fe._load_completed_eval_ids(outp)
            self.assertEqual(done, {"ironclad_0"})
            self.assertEqual(len(existing), 3)
            picked = fe._load_scenarios(bp, "elite", "ALL", 0, done, per_char=2, per_char_offset=0)
            self.assertEqual([r["scenario_id"] for r in picked], ["defect_0", "defect_1", "ironclad_1", "silent_0", "silent_1"])

    def test_resolve_use_potion_translates_slot_and_target(self):
        cmd = fe._resolve_action_to_sim_cmd(
            {"action": "use_potion", "slot": 1, "target": "CEREMONIAL_BEAST_0"},
            [],
            {"CEREMONIAL_BEAST_0": 0, "MINION_1": 1},
        )
        self.assertEqual(cmd, {"cmd": "action", "action": "use_potion", "args": {"potion_index": 1, "target_index": 0}})

    def test_hydrate_slim_state_keys_by_id_and_upgraded(self):
        cache = {}
        s1 = {
            "hand": [
                {"id": "CARD.STRIKE_IRONCLAD", "upgraded": False, "description": "Deal 6 damage."},
                {"id": "CARD.STRIKE_IRONCLAD", "upgraded": True, "description": "Deal 9 damage."},
            ],
            "draw_pile": [
                {"id": "CARD.STRIKE_IRONCLAD", "upgraded": False},
            ],
        }
        fe._hydrate_slim_state(s1, cache)
        self.assertEqual(s1["draw_pile"][0]["description"], "Deal 6 damage.")
        s2 = {
            "hand": [
                {"id": "CARD.STRIKE_IRONCLAD", "upgraded": True},
                {"id": "CARD.STRIKE_IRONCLAD", "upgraded": False},
            ]
        }
        fe._hydrate_slim_state(s2, cache)
        self.assertEqual(s2["hand"][0]["description"], "Deal 9 damage.")
        self.assertEqual(s2["hand"][1]["description"], "Deal 6 damage.")

    def test_build_safe_batch_cmd_stops_at_unsafe_card_or_relic(self):
        hand = [
            {"index": 0, "id": "STRIKE_IRONCLAD", "upgraded": False, "cost": 1, "target_type": "AnyEnemy", "description": "Deal 6 damage.", "keywords": []},
            {"index": 1, "id": "DEFEND_IRONCLAD", "upgraded": False, "cost": 1, "target_type": "Self", "description": "Gain 5 Block.", "keywords": []},
            {"index": 2, "id": "POMMEL_STRIKE", "upgraded": False, "cost": 1, "target_type": "AnyEnemy", "description": "Deal 9 damage. Draw 1 card.", "keywords": []},
        ]
        plan = [
            {"action": "play_card", "card_id": "STRIKE_IRONCLAD", "upgraded": False, "current_cost": 1, "target_id": "E0"},
            {"action": "play_card", "card_id": "DEFEND_IRONCLAD", "upgraded": False, "current_cost": 1, "target_id": None},
            {"action": "play_card", "card_id": "POMMEL_STRIKE", "upgraded": False, "current_cost": 1, "target_id": "E0"},
        ]
        cmd = fe._build_safe_batch_cmd(plan, hand, {"E0": 0}, {"player": {"relics": []}})
        self.assertIsNotNone(cmd)
        self.assertEqual(cmd["cmd"], "exec_batch")
        self.assertEqual([a["match_id"] for a in cmd["actions"]], ["CARD.STRIKE_IRONCLAD", "CARD.DEFEND_IRONCLAD"])
        self.assertEqual(cmd["actions"][0]["target_index"], 0)
        # Unsafe relic disables batching completely
        self.assertIsNone(fe._build_safe_batch_cmd(plan, hand, {"E0": 0}, {"player": {"relics": [{"id": "MUMMIFIED_HAND"}]}}))
        # Unsafe first card yields None
        self.assertIsNone(fe._build_safe_batch_cmd([plan[2], plan[0]], hand, {"E0": 0}, {"player": {"relics": []}}))

    def test_partition_scenarios_and_label_done_sidecar(self):
        import tempfile
        scs = [{"scenario_id": f"s{i}"} for i in range(10)]
        chunks = fe._partition_scenarios(scs, 4)
        self.assertEqual([len(c) for c in chunks], [3, 3, 2, 2])
        flat = [r["scenario_id"] for c in chunks for r in c]
        self.assertEqual(sorted(flat), sorted(f"s{i}" for i in range(10)))
        with tempfile.TemporaryDirectory() as td:
            outp = os.path.join(td, "labels.jsonl")
            fe._append_done_id(outp, "s0")
            fe._append_done_id(outp, "s3")
            self.assertEqual(fe._load_completed_label_ids(outp), {"s0", "s3"})

    def test_probe_linux_proc_and_compact_cmd_label(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            pdir = os.path.join(td, "4242")
            os.makedirs(pdir)
            with open(os.path.join(pdir, "wchan"), "w", encoding="utf-8") as fp:
                fp.write("futex_wait_queue\n")
            # Minimal /proc/<pid>/stat format: pid (comm) state ppid pgrp session tty_nr tpgid flags minflt cminflt majflt cmajflt utime stime
            stat_tail = "S 1 1 1 0 -1 0 0 0 0 0 85 15 0 0"
            with open(os.path.join(pdir, "stat"), "w", encoding="utf-8") as fp:
                fp.write(f"4242 (dotnet (x)) {stat_tail}\n")
            diag = fe._probe_linux_proc(
                4242,
                {"steps": 17, "last_round": 3, "last_dec": "combat_play", "last_cmd": fe._compact_cmd_label({"cmd": "action", "action": "play_card", "args": {"card_index": 2, "target_index": 1}})},
                proc_root=td,
            )
            self.assertIn("pid=4242", diag)
            self.assertIn("steps=17", diag)
            self.assertIn("r=3", diag)
            self.assertIn("dec=combat_play", diag)
            self.assertIn("last=play_card(i=2,t=1)", diag)
            self.assertIn("wchan=futex_wait_queue", diag)
            self.assertIn("st=S", diag)
            self.assertIn("ticks=85+15", diag)
        self.assertEqual(fe._compact_cmd_label({"cmd": "action", "action": "end_turn"}), "action:end_turn")
        self.assertEqual(fe._compact_cmd_label({"cmd": "exec_batch", "actions": [{}, {}]}), "exec_batch(n=2)")

    def test_default_use_batch_is_false_for_beam_parity(self):
        import inspect
        self.assertFalse(inspect.signature(fe._make_child_controller).parameters["use_batch"].default)
        self.assertFalse(inspect.signature(fe._evaluate_candidates_crn).parameters["use_batch"].default)
        self.assertFalse(inspect.signature(fe.run_scenario).parameters["use_batch"].default)
        self.assertFalse(inspect.signature(fe.run_scenario).parameters["fast_greedy"].default)

    def test_run_fork_batch_fast_greedy_handles_direct_fight_end(self):
        import json, socket, threading
        from unittest import mock

        captured_req = {}

        class _FakeCli:
            def send(self, req):
                captured_req.update(req)
                sock_path = req["socket_path"]

                def _child():
                    cs = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    cs.connect(sock_path)
                    msg = {
                        "type": "fight_end",
                        "tag": req["tag"],
                        "index": 0,
                        "child_pid": 999999,
                        "seed": str(req["seeds"][0]),
                        "outcome": "won",
                        "hp_start": 60,
                        "hp_end": 48,
                        "hp_delta": -12,
                        "rounds": 5,
                        "steps": 22,
                    }
                    cs.sendall((json.dumps(msg) + "\n").encode("utf-8"))
                    cs.close()

                threading.Thread(target=_child, daemon=True).start()
                return {"type": "forked", "child_pids": [999999], "abnormal_exits": 0}

        outs, meta = fe._run_fork_batch(
            _FakeCli(),
            [12345],
            lambda _i, _s: (lambda _st: {"cmd": "quit"}),
            tag=7,
            rollout_policy="fast_greedy",
            first_cmd={"cmd": "action", "action": "play_card", "args": {"card_index": 0}},
        )
        self.assertEqual(captured_req["rollout_policy"], "fast_greedy")
        self.assertEqual(captured_req["first_cmd"]["action"], "play_card")
        self.assertEqual(len(outs), 1)
        self.assertEqual(outs[0].outcome, "won")
        self.assertEqual(outs[0].hp_loss, 12)
        self.assertEqual(outs[0].steps, 22)
        self.assertEqual(outs[0].rounds, 5)
        self.assertEqual(meta["n"], 1)

    def test_balance_scenarios_by_char_and_warmup_uses_dummy_seed(self):
        scs = [
            {"scenario_id": "d_b", "character": "defect", "room_type": "boss"},
            {"scenario_id": "d_e", "character": "defect", "room_type": "elite"},
            {"scenario_id": "f_b", "character": "fool", "room_type": "boss"},
            {"scenario_id": "f_e", "character": "fool", "room_type": "elite"},
            {"scenario_id": "i_b", "character": "ironclad", "room_type": "boss"},
            {"scenario_id": "i_e", "character": "ironclad", "room_type": "elite"},
        ]
        bal = fe._balance_scenarios_by_char(scs)
        self.assertEqual(
            [r["scenario_id"] for r in bal],
            ["d_b", "f_b", "i_b", "d_e", "f_e", "i_e"],
        )

        sent = []

        class _WarmCli:
            def send(self, req):
                sent.append(req)
                return {"type": "ok"}

        wsc = {"scenario_id": "d_b", "character": "defect", "ascension": 10, "seed": "REAL_SEED", "hp_before": 50, "max_hp": 75, "gold": 100, "relics": [], "deck": [], "room_type": "boss", "encounter_id": "VANTOM_BOSS"}
        elapsed = fe._warmup_scenario_jit(_WarmCli(), wsc, max_steps=60)
        self.assertGreaterEqual(elapsed, 0.0)
        self.assertEqual(sent[0]["cmd"], "start_run")
        self.assertEqual(sent[0]["seed"], "JIT_WARMUP_DEFECT")
        self.assertEqual(wsc["seed"], "REAL_SEED")
        self.assertEqual(sent[-1], {"cmd": "run_fast_greedy", "max_steps": 60})

    def test_scenario_floor_and_extract_override_act_floor(self):
        from scripts import headless_sampler as hs
        self.assertEqual(fe._scenario_floor({"scenario_id": "ironclad_a3_eli_f40_abc", "floor": 42}), 42)
        self.assertEqual(fe._scenario_floor({"scenario_id": "ironclad_a3_eli_f40_abc"}), 40)
        self.assertEqual(fe._scenario_floor({"scenario_id": "ironclad_custom"}), 1)

        raw = {
            "decision": "combat_play",
            "round": 1,
            "energy": 3,
            "context": {"act": 1, "floor": 1, "total_floor": 1, "room_type": "Elite", "encounter_id": "SOUL_NEXUS_ELITE"},
            "player": {"hp": 50, "max_hp": 80, "block": 0, "powers": []},
            "hand": [{"index": 0, "id": "CARD.STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1, "can_play": True, "target_type": "AnyEnemy", "damage": 6, "description": "Deal 6 damage."}],
            "enemies": [{"index": 0, "id": "SOUL_NEXUS", "name": "Soul Nexus", "hp": 120, "max_hp": 120, "block": 0, "intents": [{"type": "Attack", "damage": 10, "hits": 1}], "powers": []}],
        }
        adapted, _e, _p, _cmd, _bd = fe._extract_turn_decision_and_candidates(
            raw, hs.CatalogHydrator({}), "Ironclad", 10, "SEED",
            cards_played_this_turn=0, attacks_played_this_turn=0, top_k=0,
            scenario_act=3, scenario_floor=40,
        )
        self.assertEqual(adapted["run"]["act"], 3)
        self.assertEqual(adapted["run"]["floor"], 40)

    def test_run_scenario_defers_label_write_until_action_succeeds(self):
        import io
        from unittest import mock

        class _ErrCli:
            def __init__(self):
                self.calls = 0

            def send(self, req):
                self.calls += 1
                if req.get("cmd") == "action":
                    return {"type": "error", "message": "still in hand after action"}
                return {"type": "ok"}

        raw_play = {
            "decision": "combat_play",
            "round": 1,
            "energy": 3,
            "context": {"act": 1, "floor": 1, "room_type": "Elite", "encounter_id": "SOUL_NEXUS_ELITE"},
            "player": {"hp": 50, "max_hp": 80, "block": 0, "powers": []},
            "hand": [
                {"index": 0, "id": "CARD.STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1, "can_play": True, "target_type": "AnyEnemy", "damage": 6, "description": "Deal 6 damage."},
                {"index": 1, "id": "CARD.DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": 1, "can_play": True, "target_type": "Self", "block": 5, "description": "Gain 5 Block."},
            ],
            "enemies": [{"index": 0, "id": "SOUL_NEXUS", "name": "Soul Nexus", "hp": 120, "max_hp": 120, "block": 0, "intents": [{"type": "Attack", "damage": 10, "hits": 1}], "powers": []}],
        }
        buf = io.StringIO()
        sc = {"scenario_id": "ironclad_a3_eli_f40_abc", "character": "ironclad", "ascension": 10, "act": 3, "room_type": "elite", "encounter_id": "SOUL_NEXUS_ELITE", "seed": "S", "hp_before": 50, "max_hp": 80, "relics": [], "deck": []}
        fake_crn = {
            "summaries": [{"n": 16, "wins": 8, "wiped": 8, "aborted": 0, "truncated": 0, "errors": 0}],
            "paired_vs_beam0": [],
            "best_crn_idx": 0,
            "chosen_idx": 0,
            "flipped_from_beam0": False,
        }
        with (
            mock.patch.object(fe, "_enter_scenario", return_value=raw_play),
            mock.patch.object(fe, "_evaluate_candidates_crn", return_value=(fake_crn, 10.0, 16)),
        ):
            with self.assertRaisesRegex(RuntimeError, "still in hand after action"):
                fe.run_scenario(
                    _ErrCli(), sc, fe.hs.CatalogHydrator({}),
                    mode="labels", top_k=3, rollouts=16, batch_size=1,
                    min_win_margin=0.0, min_hp_margin=1.0, max_turns_per_fight=1,
                    tag_counter=[0], label_fp=buf,
                )
        self.assertEqual(buf.getvalue(), "")


if __name__ == "__main__":
    unittest.main()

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

    def test_import_does_not_leak_env_and_apply_helper_sets_defaults(self):
        import subprocess
        code = (
            "import os; "
            "os.environ.pop('STS2_CRN_RERANKER_ENABLED', None); "
            "from scripts import fork_exit as fe; "
            "assert 'STS2_CRN_RERANKER_ENABLED' not in os.environ; "
            "fe._apply_pure_heuristic_env(); "
            "assert os.environ['STS2_CRN_RERANKER_ENABLED'] == '0'"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, msg=res.stderr)

    def test_extract_full_obs_state_is_order_blind_and_preserves_rich_fields(self):
        adapted = {
            "state_type": "elite",
            "run": {"act": 2, "floor": 24, "ascension": 10},
            "player": {
                "character": "SILENT",
                "hp": 45, "max_hp": 70, "block": 6, "energy": 3, "max_energy": 3, "stars": 0,
                "powers": [{"id": "DEXTERITY", "amount": 2}, {"id": "AFTERIMAGE", "amount": 1}],
                "relics": [{"id": "PEN_NIB", "counter": 9}, {"id": "LIZARD_TAIL", "used_up": True}],
                "potions": [{"id": "BLOCK_POTION", "slot": 0}],
                "hand": [
                    {
                        "index": 0, "id": "NEUTRALIZE", "upgraded": True, "cost": 0, "type": "Attack",
                        "rarity": "Starter", "target_type": "AnyEnemy", "can_play": True,
                        "keywords": [{"name": "Weak"}], "stats": {"damage": 4, "weak": 2},
                        "damage_by_target": [{"target_index": 0, "name": "Gremlin", "damage": 4}],
                    },
                    {
                        "index": 1, "id": "MAD_SCIENCE", "upgraded": False, "cost": 1, "type": "Skill",
                        "rarity": "Event", "target_type": "Self", "can_play": True,
                        "props": {"ints": [{"name": "TinkerTimeType", "value": 2}, {"name": "TinkerTimeRider", "value": 4}]},
                    },
                ],
                "draw_pile": [
                    {"id": "STRIKE_SILENT", "upgraded": False, "cost": 1, "type": "Attack"},
                    {"id": "BACKFLIP", "upgraded": True, "cost": 1, "type": "Skill"},
                ],
                "discard_pile": [
                    {"id": "SURVIVOR", "upgraded": False, "cost": 1, "type": "Skill"},
                ],
                "exhaust_pile": [
                    {"id": "ADRENALINE", "upgraded": False, "cost": 0, "type": "Skill"},
                ],
            },
            "battle": {
                "round": 3, "room_type": "elite", "encounter_id": "KNIGHTS_ELITE",
                "enemies": [
                    {
                        "index": 0, "entity_id": "KNIGHT_0", "id": "KNIGHT", "hp": 90, "max_hp": 110, "block": 10,
                        "intents": [{"type": "Attack", "damage": 12, "hits": 2, "total_damage": 24}],
                        "powers": [{"id": "VULNERABLE", "amount": 2}],
                    }
                ],
            },
        }
        obs1 = fe.extract_full_obs_state(adapted, cards_played_this_turn=1, attacks_played_this_turn=1)
        adapted_rev = dict(adapted, player=dict(adapted["player"], draw_pile=list(reversed(adapted["player"]["draw_pile"]))))
        obs2 = fe.extract_full_obs_state(adapted_rev, cards_played_this_turn=1, attacks_played_this_turn=1)
        self.assertEqual(obs1["draw_pile"], obs2["draw_pile"])
        self.assertEqual([c["id"] for c in obs1["draw_pile"]], ["BACKFLIP", "STRIKE_SILENT"])
        self.assertEqual([c["id"] for c in obs1["hand"]], ["NEUTRALIZE", "MAD_SCIENCE"])
        self.assertEqual(obs1["hand"][0]["damage_by_target"][0]["damage"], 4)
        self.assertEqual(obs1["hand"][1]["props"]["ints"][0]["value"], 2)
        self.assertEqual(obs1["relics"], [{"id": "PEN_NIB", "counter": 9}, {"id": "LIZARD_TAIL", "used_up": True}])
        self.assertEqual(obs1["exhaust_pile"][0]["id"], "ADRENALINE")
        self.assertEqual(obs1["enemies"][0]["entity_id"], "KNIGHT_0")
        self.assertEqual(obs1["enemies"][0]["intents"][0]["total_damage"], 24)
        self.assertEqual(obs1["player"]["cards_played_this_turn"], 1)
        self.assertEqual(obs1["player"]["attacks_played_this_turn"], 1)

    def test_run_scenario_emits_obs_state_and_turn_starts_sidecar(self):
        import io, json
        from unittest import mock

        raw_r1 = {
            "decision": "combat_play",
            "round": 1,
            "energy": 3,
            "context": {"act": 1, "floor": 1, "room_type": "Elite", "encounter_id": "KNIGHTS_ELITE"},
            "player": {"hp": 50, "max_hp": 80, "block": 0, "relics": [{"id": "HAPPY_FLOWER", "counter": 1}]},
            "hand": [
                {"index": 0, "id": "CARD.STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1, "can_play": True, "target_type": "AnyEnemy", "damage": 6, "description": "Deal 6 damage."},
                {"index": 1, "id": "CARD.DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": 1, "can_play": True, "target_type": "Self", "block": 5, "description": "Gain 5 Block."},
            ],
            "draw_pile": [],
            "discard_pile": [],
            "exhaust_pile": [],
            "enemies": [{"index": 0, "id": "FLAIL_KNIGHT", "name": "Flail Knight", "hp": 100, "max_hp": 100, "block": 0, "intents": [{"type": "Attack", "damage": 10, "hits": 1}], "powers": []}],
        }
        raw_r2 = {
            "decision": "combat_play",
            "round": 2,
            "energy": 3,
            "context": {"act": 1, "floor": 1, "room_type": "Elite", "encounter_id": "KNIGHTS_ELITE"},
            "player": {"hp": 42, "max_hp": 80, "block": 0, "relics": [{"id": "HAPPY_FLOWER", "counter": 2}]},
            "hand": [
                {"index": 0, "id": "CARD.STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1, "can_play": True, "target_type": "AnyEnemy", "damage": 6, "description": "Deal 6 damage."},
            ],
            "draw_pile": [],
            "discard_pile": [],
            "exhaust_pile": [],
            "enemies": [{"index": 0, "id": "FLAIL_KNIGHT", "name": "Flail Knight", "hp": 70, "max_hp": 100, "block": 0, "intents": [{"type": "Attack", "damage": 10, "hits": 1}], "powers": []}],
        }
        raw_win = {"decision": "rewards", "player": {"hp": 38, "max_hp": 80}}

        class _SeqCli:
            def __init__(self):
                self.seq = [raw_r2, raw_win]

            def send(self, _req):
                return self.seq.pop(0)

        lbl_buf = io.StringIO()
        ts_buf = io.StringIO()
        sc = {"scenario_id": "ironclad_a2_eli_f22_xyz", "character": "ironclad", "ascension": 10, "act": 2, "floor": 22, "room_type": "elite", "encounter_id": "KNIGHTS_ELITE", "seed": "S", "hp_before": 50, "max_hp": 80, "relics": [], "deck": []}
        fake_crn = {
            "summaries": [{"n": 8, "wins": 6, "wiped": 2, "aborted": 0, "truncated": 0, "errors": 0}],
            "paired_vs_beam0": [],
            "best_crn_idx": 0,
            "chosen_idx": 0,
            "flipped_from_beam0": False,
        }
        with (
            mock.patch.object(fe, "_enter_scenario", return_value=raw_r1),
            mock.patch.object(fe, "_evaluate_candidates_crn", return_value=(fake_crn, 10.0, 8)),
        ):
            res = fe.run_scenario(
                _SeqCli(), sc, fe.hs.CatalogHydrator({}),
                mode="labels", top_k=3, rollouts=8, batch_size=1,
                min_win_margin=0.0, min_hp_margin=1.0, max_turns_per_fight=1,
                tag_counter=[0], label_fp=lbl_buf, turn_start_fp=ts_buf,
            )
        self.assertEqual(res["labels_written"], 1)
        lbl = json.loads(lbl_buf.getvalue().strip())
        self.assertIn("obs_state", lbl)
        self.assertEqual(lbl["obs_state"]["act"], 2)
        self.assertEqual(lbl["obs_state"]["floor"], 22)
        self.assertEqual(lbl["obs_state"]["relics"], [{"id": "HAPPY_FLOWER", "counter": 1}])
        self.assertEqual(lbl["obs_state"]["exhaust_pile"], [])
        ts = json.loads(ts_buf.getvalue().strip())
        self.assertEqual(ts["record_type"], "fight_turn_starts")
        self.assertFalse(ts["died"])
        self.assertEqual([(t["round"], t["hp"], t["rem_hp_loss"]) for t in ts["turns"]], [(1, 50, 12), (2, 42, 4)])

    def test_max_forks_per_round_caps_each_round_independently(self):
        import io, json
        from unittest import mock

        def _mk_state(rnd):
            return {
                "decision": "combat_play",
                "round": rnd,
                "energy": 3,
                "context": {"act": 1, "floor": 1, "room_type": "Elite", "encounter_id": "KNIGHTS_ELITE"},
                "player": {"hp": 50, "max_hp": 80, "block": 0, "relics": []},
                "hand": [
                    {"index": 0, "id": "CARD.STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1, "can_play": True, "target_type": "AnyEnemy", "damage": 6, "description": "Deal 6 damage."},
                    {"index": 1, "id": "CARD.DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": 1, "can_play": True, "target_type": "Self", "block": 5, "description": "Gain 5 Block."},
                ],
                "draw_pile": [],
                "discard_pile": [],
                "exhaust_pile": [],
                "enemies": [{"index": 0, "id": "FLAIL_KNIGHT", "name": "Flail Knight", "hp": 100, "max_hp": 100, "block": 0, "intents": [{"type": "Attack", "damage": 10, "hits": 1}], "powers": []}],
            }

        class _SeqCli:
            def __init__(self):
                # Two decisions in Round 1, two in Round 2, then win
                self.seq = [_mk_state(1), _mk_state(2), _mk_state(2), {"decision": "rewards", "player": {"hp": 40, "max_hp": 80}}]

            def send(self, _req):
                return self.seq.pop(0)

        lbl_buf = io.StringIO()
        sc = {"scenario_id": "ironclad_a1_eli_f5_mfr", "character": "ironclad", "ascension": 10, "act": 1, "floor": 5, "room_type": "elite", "encounter_id": "KNIGHTS_ELITE", "seed": "S", "hp_before": 50, "max_hp": 80, "relics": [], "deck": []}
        fake_crn = {
            "summaries": [{"n": 8, "wins": 5, "wiped": 3, "aborted": 0, "truncated": 0, "errors": 0}],
            "paired_vs_beam0": [],
            "best_crn_idx": 0,
            "chosen_idx": 0,
            "flipped_from_beam0": False,
        }
        with (
            mock.patch.object(fe, "_enter_scenario", return_value=_mk_state(1)),
            mock.patch.object(fe, "_evaluate_candidates_crn", return_value=(fake_crn, 10.0, 8)),
        ):
            res = fe.run_scenario(
                _SeqCli(), sc, fe.hs.CatalogHydrator({}),
                mode="labels", top_k=3, rollouts=8, batch_size=1,
                min_win_margin=0.0, min_hp_margin=1.0,
                max_turns_per_fight=6, max_forks_per_round=1,
                tag_counter=[0], label_fp=lbl_buf,
            )
        rows = [json.loads(l) for l in lbl_buf.getvalue().splitlines() if l.strip()]
        self.assertEqual(res["forked_turns"], 2)
        self.assertEqual([r["round"] for r in rows], [1, 2])

    def test_partition_scenarios_avoids_mod6_char_aliasing(self):
        chars = ["IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER", "FOOL"]
        scenarios = []
        for i in range(12):
            for ch in chars:
                for rt in ("elite", "boss"):
                    scenarios.append({"scenario_id": f"{ch}_{rt}_{i}", "character": ch, "room_type": rt})
        balanced = fe._balance_scenarios_by_char(scenarios)
        chunks = fe._partition_scenarios(balanced, 12)
        self.assertEqual(len(chunks), 12)
        for chunk in chunks:
            ch_set = {r["character"] for r in chunk}
            rt_set = {r["room_type"] for r in chunk}
            self.assertEqual(ch_set, set(chars))
            self.assertEqual(rt_set, {"elite", "boss"})

    def test_a4_truncated_soft_metrics_and_paired_delta(self):
        base = [
            fe.fr.RolloutOutcome(0, 1, 10, "won", hp_start=50, hp_end=40, rounds=2),
            fe.fr.RolloutOutcome(1, 2, 20, "a4_truncated", hp_start=50, hp_end=35, rounds=4, est_win=0.6, est_hp_loss=25.0),
        ]
        cand = [
            fe.fr.RolloutOutcome(0, 3, 10, "won", hp_start=50, hp_end=44, rounds=2),
            fe.fr.RolloutOutcome(1, 4, 20, "a4_truncated", hp_start=50, hp_end=40, rounds=4, est_win=0.8, est_hp_loss=19.0),
        ]
        sb = fe.fr.summarize_rollouts(base)
        self.assertEqual(sb["a4_truncated"], 1)
        self.assertEqual(sb["truncated"], 0)
        self.assertAlmostEqual(sb["win_rate"], 0.8, places=4)
        self.assertAlmostEqual(sb["mean_hp_loss"], 17.5, places=3)
        d = fe.fr.paired_delta(base, cand)
        self.assertAlmostEqual(d["win_delta"], 0.1, places=4)
        self.assertAlmostEqual(d["hp_loss_delta"], -5.0, places=3)

    def test_halving_keep_runs_two_waves_and_preserves_beam0(self):
        from unittest import mock

        cands = [
            {"card_index": i, "card_id": f"C{i}", "card_name": f"C{i}", "upgraded": False, "cost": 1, "card_type": "Attack", "target_type": "Self", "beam_score": 10.0 - i}
            for i in range(5)
        ]
        wave_calls = []

        def _fake_batch(_cli, seeds, _cf, **_kw):
            cid = _kw["first_cmd"]["args"]["card_index"]
            wave_calls.append((cid, len(seeds)))
            # Make candidate 3 clearly best, candidate 1 second best, 2 & 4 worst
            hp_map = {0: 30, 1: 22, 2: 45, 3: 15, 4: 48}
            outs = [
                fe.fr.RolloutOutcome(i, i + 1, int(s), "won", hp_start=60, hp_end=60 - hp_map[cid], rounds=3)
                for i, s in enumerate(seeds)
            ]
            return outs, {"n": len(seeds), "total_ms": 1.0}

        with mock.patch.object(fe, "_run_fork_batch", side_effect=_fake_batch):
            res, _ms, n_fi = fe._evaluate_candidates_crn(
                None, cands, list(range(1, 17)),
                batch_size=8, ent_to_idx={}, hydrator=fe.hs.CatalogHydrator({}),
                ch_title="Ironclad", ascension=10, scenario_seed="S",
                cards_played_this_turn=0, attacks_played_this_turn=0,
                last_played_card_id="", last_hand_ids=[], last_adapted=None,
                tag_counter=[0], min_win_margin=0.0, min_hp_margin=1.0,
                fast_greedy=True, halving_keep=3,
            )
        # 5*8 + 3*8 = 64 rollouts
        self.assertEqual(n_fi, 64)
        self.assertEqual([s["n"] for s in res["summaries"]], [16, 16, 8, 16, 8])
        self.assertEqual([s["halving_wave"] for s in res["summaries"]], [2, 2, 1, 2, 1])
        self.assertEqual(res["chosen_idx"], 3)
        self.assertEqual(res["paired_vs_beam0"][2]["n"], 8)
        self.assertEqual(res["paired_vs_beam0"][3]["n"], 16)


if __name__ == "__main__":
    unittest.main()

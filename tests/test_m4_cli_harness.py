import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout

import autoplay
from sts2_auto import __version__ as PKG_VERSION
from sts2_auto.core.session_cache import SessionCache
from sts2_auto.state import reset_run_history, run_history, set_log_options


def _make_card(cid, name, ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0, can_play=True, target_type="AnyEnemy"):
    return {
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": cost,
        "description": desc,
        "index": idx,
        "can_play": can_play,
        "target_type": target_type,
    }


def _make_enemy(eid="louse_progenitor_1", name="Louse Progenitor", hp=12, dmg=6):
    return {
        "entity_id": eid,
        "name": name,
        "hp": hp,
        "max_hp": hp,
        "block": 0,
        "intents": [{"type": "Attack", "label": str(dmg)}],
        "status": [],
    }


class TestM4CliHarness(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cache_path = os.path.join(self.tmpdir.name, "m4_session_cache.json")
        reset_run_history()
        run_history["character"] = "Ironclad"
        run_history["seed"] = "M4_TEST_SEED"
        self.log_buf = io.StringIO()
        set_log_options(stream=self.log_buf, write_files=False)

    def tearDown(self):
        set_log_options(stream=io.StringIO(), write_files=False)
        reset_run_history()
        self.tmpdir.cleanup()

    def test_0_version_bumped_to_2_4_0(self):
        ver_tuple = tuple(int(p) for p in PKG_VERSION.split("."))
        self.assertGreaterEqual(ver_tuple, (2, 4, 0))

    def test_1_autopilot_fast_forward_through_deterministic_states(self):
        """
        Continuous deterministic sequence:
        Turn 1 atomic Strike -> Turn 2 lethal Strike -> Rewards gold + proceed -> Single-path map
        -> Card Reward containing functional card Dredge (yields cleanly as stdout JSON).
        """
        states = [
            {
                "state_type": "monster",
                "run": {"act": 1, "floor": 1, "seed": "SEED_FF_1"},
                "player": {
                    "character": "Necrobinder",
                    "hp": 70,
                    "max_hp": 75,
                    "block": 0,
                    "energy": 2,
                    "hand": [_make_card("STRIKE_NECROBINDER", "Strike", idx=0, desc="Deal 6 damage.")],
                    "draw_pile": [],
                    "discard_pile": [],
                    "exhaust_pile": [],
                    "potions": [],
                },
                "battle": {
                    "round": 1,
                    "is_play_phase": True,
                    "enemies": [_make_enemy(hp=12, dmg=6)],
                },
            },
            {
                "state_type": "monster",
                "run": {"act": 1, "floor": 1, "seed": "SEED_FF_1"},
                "player": {
                    "character": "Necrobinder",
                    "hp": 64,
                    "max_hp": 75,
                    "block": 0,
                    "energy": 1,
                    "hand": [_make_card("STRIKE_NECROBINDER", "Strike", idx=0, desc="Deal 6 damage.")],
                    "draw_pile": [],
                    "discard_pile": [],
                    "exhaust_pile": [],
                    "potions": [],
                },
                "battle": {
                    "round": 2,
                    "is_play_phase": True,
                    "enemies": [_make_enemy(hp=6, dmg=6)],
                },
            },
            {
                "state_type": "rewards",
                "run": {"act": 1, "floor": 1, "seed": "SEED_FF_1"},
                "player": {"character": "Necrobinder", "hp": 64, "max_hp": 75, "potions": []},
                "rewards": {
                    "items": [{"type": "gold", "index": 0, "gold": 18}],
                    "can_proceed": True,
                },
            },
            {
                "state_type": "rewards",
                "run": {"act": 1, "floor": 1, "seed": "SEED_FF_1"},
                "player": {"character": "Necrobinder", "hp": 64, "max_hp": 75, "potions": []},
                "rewards": {"items": [], "can_proceed": True},
            },
            {
                "state_type": "map",
                "run": {"act": 1, "floor": 1, "seed": "SEED_FF_1"},
                "player": {"character": "Necrobinder", "hp": 64, "max_hp": 75, "gold": 118, "relics": []},
                "map": {
                    "boss": {"id": "VANTOM_BOSS", "name": "Vantom"},
                    "nodes": [
                        {"col": 0, "row": 0, "type": "Monster", "children": [{"col": 0, "row": 1}]},
                        {"col": 0, "row": 1, "type": "Monster", "children": []},
                    ],
                    "next_options": [{"index": 0, "type": "Monster", "col": 0, "row": 1}],
                },
            },
            {
                "state_type": "card_reward",
                "run": {"act": 1, "floor": 2, "seed": "SEED_FF_1"},
                "player": {
                    "character": "Necrobinder",
                    "hp": 64,
                    "max_hp": 75,
                    "deck": [_make_card("STRIKE_NECROBINDER", "Strike", idx=0)],
                    "relics": [],
                },
                "card_reward": {
                    "can_skip": True,
                    "cards": [
                        _make_card("DREDGE", "Dredge", ctype="Skill", cost=1, desc="Put 3 cards from your discard pile into your hand.", idx=0, target_type="Self"),
                        _make_card("BODYGUARD", "Bodyguard", ctype="Skill", cost=1, desc="Summon 5 Osty.", idx=1, target_type="Self"),
                        _make_card("UNLEASH", "Unleash", ctype="Attack", cost=1, desc="Osty deals 6 damage.", idx=2),
                    ],
                },
            },
        ]
        state_iter = iter(states)
        posted_actions = []

        def mock_get():
            return next(state_iter)

        def mock_post(payload):
            posted_actions.append(payload)
            return {"status": "ok"}

        stdout_buf = io.StringIO()
        with redirect_stdout(stdout_buf):
            rc = autoplay.main(
                ["step", "--mode", "coach", "--combat-mode", "heuristic", "--max-steps", "20", "--cache-path", self.cache_path],
                api_get_fn=mock_get,
                api_post_fn=mock_post,
            )

        self.assertEqual(rc, 0)
        parsed = json.loads(stdout_buf.getvalue())
        self.assertEqual(parsed["status"], "YIELD_FOR_AGENT")
        self.assertEqual(parsed["yield_type"], "OUT_OF_COMBAT_DECISION")
        self.assertEqual(parsed["screen_type"], "card_reward")
        self.assertEqual(parsed["autonomy_mode"], "coach")
        self.assertFalse(parsed["escalation_hint"]["should_consider_asking_user"])
        self.assertEqual(parsed["steps_executed"], 5)

        action_names = [a["action"] for a in posted_actions]
        self.assertEqual(
            action_names,
            ["play_card", "play_card", "claim_reward", "proceed", "choose_map_node"],
        )

    def test_2_inject_combat_scalars_and_resume_turn(self):
        """
        Unknown residual card yields COMBAT_JIT_PRICING; `inject` persists scalars to SessionCache,
        wakes up Beam Search for immediate play, and next turn with same static card hits cache with 0 yield.
        """
        residual_card_t1 = _make_card(
            "SPIRIT_OF_ASH",
            "Spirit of Ash",
            ctype="Skill",
            cost=1,
            desc="Gain 4 Block. Whenever you exhaust a status this turn, gain custom surge.",
            idx=0,
            target_type="Self",
        )
        turn1_state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 3, "seed": "SEED_JIT_2"},
            "player": {
                "character": "Ironclad",
                "hp": 70,
                "max_hp": 80,
                "block": 0,
                "energy": 1,
                "hand": [residual_card_t1],
                "draw_pile": [],
                "discard_pile": [],
                "exhaust_pile": [],
                "potions": [],
            },
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [_make_enemy(hp=25, dmg=10)],
            },
        }
        # Turn 2 has a different state bucket (low HP & draw pile high), drawing same static card again
        turn2_state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 3, "seed": "SEED_JIT_2"},
            "player": {
                "character": "Ironclad",
                "hp": 20,
                "max_hp": 80,
                "block": 0,
                "energy": 1,
                "hand": [dict(residual_card_t1)],
                "draw_pile": [_make_card(f"D{i}", "Defend", ctype="Skill", desc="Gain 5 Block.", idx=i) for i in range(9)],
                "discard_pile": [],
                "exhaust_pile": [],
                "potions": [],
            },
            "battle": {
                "round": 2,
                "is_play_phase": True,
                "enemies": [_make_enemy(hp=25, dmg=8)],
            },
        }
        game_over_state = {
            "state_type": "game_over",
            "run": {"act": 1, "floor": 3, "seed": "SEED_JIT_2"},
            "player": {"character": "Ironclad", "hp": 55, "max_hp": 80},
        }

        posted = []

        def mock_post(payload):
            posted.append(payload)
            return {"status": "ok"}

        # Step 1: initial poll triggers COMBAT_JIT_PRICING yield
        y1 = autoplay.step_autopilot(
            mode="coach",
            max_steps=10,
            api_get_fn=lambda: turn1_state,
            api_post_fn=mock_post,
            cache_path=self.cache_path,
            combat_mode="jit",
        )
        self.assertEqual(y1["status"], "YIELD_FOR_AGENT")
        self.assertEqual(y1["yield_type"], "COMBAT_JIT_PRICING")
        self.assertEqual(len(y1["state_context"]["unknown_cards"]), 1)
        self.assertEqual(y1["state_context"]["unknown_cards"][0]["card_id"], "SPIRIT_OF_ASH")
        self.assertEqual(posted, [])

        # Step 2: inject static scalar payload via CLI `inject --continue`, stepping through Turn 1 + Turn 2 -> game_over
        resume_seq = iter([turn1_state, turn2_state, game_over_state])
        inject_payload = json.dumps({
            "card_scalars": {
                "SPIRIT_OF_ASH": {
                    "blk_delta": 8.0,
                    "utility_delta": 12.0,
                    "context_sensitive": False,
                }
            }
        })
        stdout_buf = io.StringIO()
        with redirect_stdout(stdout_buf):
            rc = autoplay.main(
                ["inject", "--payload", inject_payload, "--continue", "--mode", "coach", "--cache-path", self.cache_path],
                api_get_fn=lambda: next(resume_seq),
                api_post_fn=mock_post,
            )

        self.assertEqual(rc, 0)
        res_out = json.loads(stdout_buf.getvalue())
        self.assertEqual(res_out["status"], "RUN_COMPLETE")
        self.assertTrue(res_out["victory"])
        self.assertEqual(
            posted,
            [
                {"action": "play_card", "card_index": 0},
                {"action": "play_card", "card_index": 0},
                {"action": "menu_select", "option": "main_menu"},
            ],
        )

        # Verify scalar persisted in SessionCache under static_scalars
        reloaded_cache = SessionCache(cache_path=self.cache_path)
        self.assertGreaterEqual(len(reloaded_cache.static_scalars), 1)

    def test_3_inject_out_of_combat_decision_and_resume(self):
        """
        Verifies:
        1) `card_reward` inject->continue emits `select_card_reward` with `card_index` and advances to forked map yield;
        2) `card_select` `{"indices": []}` normalizes cleanly to `{"decision": "confirm"}`;
        3) Crossing out of combat clears stale `potion::...` hold keys so subsequent floors are unaffected.
        """
        # Seed a stale potion hold decision from an earlier encounter
        cache = SessionCache(cache_path=self.cache_path, seed="SEED_OOC_3")
        cache.set_combat_decision("potion", "2::(HP_HIGH,THREAT_MID,E_MID,DRAW_LOW,DISC_LOW,NO_DEBUFF)", "hold")

        card_reward_state = {
            "state_type": "card_reward",
            "run": {"act": 1, "floor": 4, "seed": "SEED_OOC_3"},
            "player": {
                "character": "Silent",
                "hp": 60,
                "max_hp": 70,
                "deck": [_make_card("STRIKE_SILENT", "Strike", idx=0)],
                "relics": [],
            },
            "card_reward": {
                "can_skip": True,
                "cards": [
                    _make_card("DASH", "Dash", ctype="Attack", cost=2, desc="Gain 10 Block. Deal 10 damage.", idx=0),
                    _make_card("ACROBATICS", "Acrobatics", ctype="Skill", cost=1, desc="Draw 3 cards. Discard 1 card.", idx=1, target_type="Self"),
                ],
            },
        }
        map_fork_state = {
            "state_type": "map",
            "run": {"act": 1, "floor": 4, "seed": "SEED_OOC_3"},
            "player": {"character": "Silent", "hp": 60, "max_hp": 70, "gold": 120, "relics": []},
            "map": {
                "boss": {"id": "SOUL_FYSH_BOSS", "name": "Soul Fysh"},
                "nodes": [
                    {"col": 0, "row": 0, "type": "Monster", "children": [{"col": 0, "row": 1}, {"col": 1, "row": 1}]},
                    {"col": 0, "row": 1, "type": "Shop", "children": []},
                    {"col": 1, "row": 1, "type": "Elite", "children": []},
                ],
                "next_options": [
                    {"index": 0, "type": "Shop", "col": 0, "row": 1},
                    {"index": 1, "type": "Elite", "col": 1, "row": 1},
                ],
            },
        }

        posted = []

        def mock_post(payload):
            posted.append(payload)
            return {"status": "ok"}

        # Yield on card_reward (also clears stale potion::... hold keys because card_reward is OOC!)
        y_cr = autoplay.step_autopilot(
            mode="coach",
            api_get_fn=lambda: card_reward_state,
            api_post_fn=mock_post,
            cache_path=self.cache_path,
        )
        self.assertEqual(y_cr["status"], "YIELD_FOR_AGENT")
        self.assertEqual(y_cr["screen_type"], "card_reward")

        cache_after_ooc = SessionCache(cache_path=self.cache_path)
        self.assertIsNone(
            cache_after_ooc.get_combat_decision("potion", "2::(HP_HIGH,THREAT_MID,E_MID,DRAW_LOW,DISC_LOW,NO_DEBUFF)"),
            "Stale potion hold decision must be wiped after leaving combat",
        )

        # Inject pick index=1 and auto-advance through card_reward until forked map yields
        seq_after_pick = iter([card_reward_state, map_fork_state])
        y_map = autoplay.inject_and_continue(
            {"decision": "pick", "index": 1},
            continue_run=True,
            mode="coach",
            api_get_fn=lambda: next(seq_after_pick),
            api_post_fn=mock_post,
            cache_path=self.cache_path,
        )
        self.assertEqual(y_map["status"], "YIELD_FOR_AGENT")
        self.assertEqual(y_map["screen_type"], "map")
        self.assertEqual(posted[0], {"action": "select_card_reward", "card_index": 1, "index": 1})

        # Also check Sea Glass `{"indices": []}` empty list normalization -> `confirm_selection`
        sea_glass_state = {
            "state_type": "card_select",
            "run": {"act": 1, "floor": 5, "seed": "SEED_OOC_3"},
            "player": {"character": "Silent", "hp": 60, "max_hp": 70, "relics": []},
            "card_select": {
                "screen_type": "choose",
                "prompt": "Sea Glass: choose any number of cards",
                "target_count": 3,
                "is_up_to": True,
                "can_confirm": True,
                "cards": [_make_card("STRIKE_SILENT", "Strike", idx=0)],
                "selected_cards": [],
            },
        }
        y_cs = autoplay.step_autopilot(
            mode="coach",
            api_get_fn=lambda: sea_glass_state,
            api_post_fn=mock_post,
            cache_path=self.cache_path,
        )
        self.assertEqual(y_cs["screen_type"], "card_select")
        seq_cs = iter([sea_glass_state, {"state_type": "game_over", "player": {"hp": 60}}])
        res_cs = autoplay.inject_and_continue(
            {"indices": []},
            continue_run=True,
            mode="coach",
            api_get_fn=lambda: next(seq_cs),
            api_post_fn=mock_post,
            cache_path=self.cache_path,
        )
        self.assertEqual(res_cs["status"], "RUN_COMPLETE")
        self.assertIn({"action": "confirm_selection"}, posted)

    def test_4_autonomy_mode_escalation_hints_and_status_cli(self):
        """
        Tests full_auto / coach / co_pilot escalation_hint logic across Ancient Relic, Boss Relic,
        Shop budget >= 200 vs < 200, Tinker Time, routine card_reward, and CLI `status`.
        """
        ancient_event_state = {
            "state_type": "event",
            "run": {"act": 1, "floor": 1, "seed": "SEED_ESC_4"},
            "player": {"character": "Regent", "hp": 75, "max_hp": 75, "gold": 99, "relics": []},
            "event": {
                "id": "PAEL",
                "title": "Pael",
                "description": "An Ancient offers gifts.",
                "is_ancient": True,
                "options": [
                    {"index": 0, "title": "Pael's Claw", "relic_name": "Pael's Claw", "description": "Enchant Strikes with Goopy."},
                    {"index": 1, "title": "Pael's Wing", "relic_name": "Pael's Wing", "description": "Sacrifice card rewards."},
                ],
            },
        }
        routine_reward_state = {
            "state_type": "card_reward",
            "run": {"act": 1, "floor": 2, "seed": "SEED_ESC_4"},
            "player": {"character": "Regent", "hp": 70, "max_hp": 75, "relics": [], "deck": []},
            "card_reward": {
                "can_skip": True,
                "cards": [_make_card("VENERATE", "Venerate", ctype="Skill", desc="Gain 2 Stars.", idx=0)],
            },
        }
        big_shop_state = {
            "state_type": "shop",
            "run": {"act": 2, "floor": 20, "seed": "SEED_ESC_4"},
            "player": {"character": "Regent", "hp": 50, "max_hp": 75, "gold": 250, "relics": [], "deck": []},
            "shop": {
                "gold": 250,
                "items": [{"index": 0, "category": "relic", "relic_name": "Vajra", "price": 150, "is_stocked": True, "can_afford": True}],
            },
        }
        small_shop_state = {
            "state_type": "shop",
            "run": {"act": 1, "floor": 6, "seed": "SEED_ESC_4"},
            "player": {"character": "Regent", "hp": 65, "max_hp": 75, "gold": 95, "relics": [], "deck": []},
            "shop": {
                "gold": 95,
                "items": [{"index": 0, "category": "card", "card_name": "Forge", "price": 60, "is_stocked": True, "can_afford": True}],
            },
        }
        tinker_state = {
            "state_type": "event",
            "run": {"act": 1, "floor": 7, "seed": "SEED_ESC_4"},
            "player": {"character": "Regent", "hp": 65, "max_hp": 75, "gold": 95, "relics": []},
            "event": {
                "id": "TINKER_TIME",
                "title": "Tinker Time",
                "description": "Craft a custom card.",
                "options": [{"index": 0, "title": "Attack", "description": "Craft attack card."}],
            },
        }

        def _noop_post(_):
            return {"status": "ok"}

        # Ancient event across 3 autonomy modes
        y_fa = autoplay.step_autopilot(mode="full_auto", api_get_fn=lambda: ancient_event_state, api_post_fn=_noop_post, cache_path=self.cache_path)
        y_ch = autoplay.step_autopilot(mode="coach", api_get_fn=lambda: ancient_event_state, api_post_fn=_noop_post, cache_path=self.cache_path)
        y_cp = autoplay.step_autopilot(mode="co_pilot", api_get_fn=lambda: ancient_event_state, api_post_fn=_noop_post, cache_path=self.cache_path)
        self.assertFalse(y_fa["escalation_hint"]["should_consider_asking_user"])
        self.assertTrue(y_ch["escalation_hint"]["should_consider_asking_user"])
        self.assertTrue(y_cp["escalation_hint"]["should_consider_asking_user"])

        # Routine card reward: coach -> False, co_pilot -> True, full_auto -> False
        r_ch = autoplay.step_autopilot(mode="coach", api_get_fn=lambda: routine_reward_state, api_post_fn=_noop_post, cache_path=self.cache_path)
        r_cp = autoplay.step_autopilot(mode="co_pilot", api_get_fn=lambda: routine_reward_state, api_post_fn=_noop_post, cache_path=self.cache_path)
        self.assertFalse(r_ch["escalation_hint"]["should_consider_asking_user"])
        self.assertTrue(r_cp["escalation_hint"]["should_consider_asking_user"])

        # Large shop (>= 200g) vs small shop (< 200g) & Tinker Time in coach mode
        s_big = autoplay.step_autopilot(mode="coach", api_get_fn=lambda: big_shop_state, api_post_fn=_noop_post, cache_path=self.cache_path)
        s_small = autoplay.step_autopilot(mode="coach", api_get_fn=lambda: small_shop_state, api_post_fn=_noop_post, cache_path=self.cache_path)
        t_ch = autoplay.step_autopilot(mode="coach", api_get_fn=lambda: tinker_state, api_post_fn=_noop_post, cache_path=self.cache_path)
        self.assertTrue(s_big["escalation_hint"]["should_consider_asking_user"])
        self.assertFalse(s_small["escalation_hint"]["should_consider_asking_user"])
        self.assertTrue(t_ch["escalation_hint"]["should_consider_asking_user"])

        # Read-only CLI `status` subcommand
        status_buf = io.StringIO()
        with redirect_stdout(status_buf):
            rc = autoplay.main(["status", "--cache-path", self.cache_path], api_get_fn=lambda: big_shop_state)
        self.assertEqual(rc, 0)
        status_json = json.loads(status_buf.getvalue())
        self.assertEqual(status_json["status"], "OK")
        self.assertEqual(status_json["seed"], "SEED_ESC_4")
        self.assertEqual(status_json["floor"], 20)
        self.assertEqual(status_json["act"], 2)
        self.assertIn("static_scalar_count", status_json["cache_stats"])

    def test_5_cross_process_card_reward_skip_no_loop(self):
        """P0-1: Skipping card_reward across cold CLI processes must not loop and must proceed from rewards -> map."""
        actions = []
        card_reward_state = {
            "state_type": "card_reward",
            "run": {"act": 1, "floor": 3, "seed": "M4_TEST_SEED"},
            "player": {"character": "Ironclad", "hp": 70, "max_hp": 80, "gold": 99, "deck": [], "relics": []},
            "card_reward": {
                "can_skip": True,
                "cards": [
                    _make_card("SHRUG_IT_OFF", "Shrug It Off", ctype="Skill", cost=1, desc="Gain 8 Block. Draw 1 card.", idx=0, target_type="Self"),
                    _make_card("POMMEL_STRIKE", "Pommel Strike", ctype="Attack", cost=1, desc="Deal 9 damage. Draw 1 card.", idx=1),
                ],
            },
        }
        rewards_state = {
            "state_type": "rewards",
            "run": {"act": 1, "floor": 3, "seed": "M4_TEST_SEED"},
            "player": {"character": "Ironclad", "hp": 70, "max_hp": 80, "gold": 99, "deck": [], "relics": []},
            "rewards": {
                "items": [{"type": "card", "index": 0}],
                "can_proceed": True,
            },
        }
        map_state = {
            "state_type": "map",
            "run": {"act": 1, "floor": 3, "seed": "M4_TEST_SEED"},
            "player": {"character": "Ironclad", "hp": 70, "max_hp": 80, "gold": 99, "deck": [], "relics": []},
            "map": {
                "boss": {"id": "VANTOM_BOSS", "name": "Vantom"},
                "current_position": {"col": 1, "row": 3},
                "next_options": [{"index": 0, "type": "Event", "col": 1, "row": 4, "leads_to": []}],
                "nodes": [
                    {"col": 1, "row": 3, "type": "Monster", "children": [[1, 4]]},
                    {"col": 1, "row": 4, "type": "Event", "children": []},
                ],
            },
        }
        after_map_event_state = {
            "state_type": "event",
            "run": {"act": 1, "floor": 4, "seed": "M4_TEST_SEED"},
            "player": {"character": "Ironclad", "hp": 70, "max_hp": 80, "gold": 99, "relics": []},
            "event": {
                "id": "AMALGAMATOR",
                "title": "Amalgamator",
                "description": "Two Spirits offer to combine cards in your deck.",
                "options": [
                    {"index": 0, "title": "Combine Strikes", "description": "Remove 2 Strikes, obtain 1 Ultimate Strike."},
                    {"index": 1, "title": "Skip", "description": "Leave the shrine untouched."},
                ],
            },
        }

        def get_state():
            posted_actions = [a.get("action") for a in actions]
            if "choose_map_node" in posted_actions:
                return after_map_event_state
            if "proceed" in posted_actions:
                return map_state
            if "skip_card_reward" in posted_actions or "skip" in posted_actions:
                return rewards_state
            return card_reward_state

        def post_action(payload):
            actions.append(payload)
            return {"status": "ok"}

        # CLI invocation #1: coach yields on card_reward
        res1 = autoplay.step_autopilot(
            mode="coach",
            max_steps=5,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(res1["status"], "YIELD_FOR_AGENT")
        self.assertEqual(res1["screen_type"], "card_reward")

        # Simulate process death & cold CLI restart before inject
        reset_run_history()

        # CLI invocation #2: inject skip -> must NOT open rewards card again or yield endlessly; advances through rewards -> map -> event!
        res2 = autoplay.inject_and_continue(
            {"decision": "skip"},
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        posted_actions = [a.get("action") for a in actions]
        self.assertIn("skip_card_reward", posted_actions)
        self.assertIn("proceed", posted_actions)
        self.assertIn("choose_map_node", posted_actions)
        self.assertNotIn("claim_reward", posted_actions)
        self.assertEqual(res2["status"], "YIELD_FOR_AGENT")
        self.assertEqual(res2["screen_type"], "event")

    def test_6_cross_process_deck_and_route_context_persistence(self):
        """P0-1: tracked_deck, picked_cards, and route_context must survive CLI process restarts even when subsequent states omit player.deck."""
        actions = []
        rewards_with_card = {
            "state_type": "card_reward",
            "run": {"act": 1, "floor": 2, "seed": "M4_TEST_SEED"},
            "player": {
                "character": "Ironclad",
                "hp": 72,
                "max_hp": 80,
                "gold": 140,
                "deck": [_make_card("STRIKE_IRONCLAD", "Strike", idx=0)],
                "relics": [{"id": "BURNING_BLOOD", "name": "Burning Blood"}],
            },
            "card_reward": {
                "can_skip": True,
                "cards": [
                    _make_card("FEEL_NO_PAIN", "Feel No Pain", ctype="Power", cost=1, desc="Whenever a card is Exhausted, gain 3 Block.", idx=0, target_type="Self"),
                    _make_card("ASHEN_STRIKE", "Ashen Strike", ctype="Attack", cost=1, desc="Deal 6 damage. Deals 3 additional damage for each card in your Exhaust pile.", idx=1),
                ],
            },
        }
        map_single_shop_ahead = {
            "state_type": "map",
            "run": {"act": 1, "floor": 2, "seed": "M4_TEST_SEED"},
            "player": {"character": "Ironclad", "hp": 72, "max_hp": 80, "gold": 140},  # Intentionally omits deck & relics!
            "map": {
                "boss": {"id": "VANTOM_BOSS", "name": "Vantom"},
                "current_position": {"col": 2, "row": 2},
                "next_options": [
                    {
                        "index": 0,
                        "type": "Event",
                        "col": 2,
                        "row": 3,
                        "leads_to": [{"type": "Shop", "col": 2, "row": 4}],
                    }
                ],
                "nodes": [
                    {"col": 2, "row": 2, "type": "Monster", "children": [[2, 3]]},
                    {"col": 2, "row": 3, "type": "Event", "children": [[2, 4]]},
                    {"col": 2, "row": 4, "type": "Shop", "children": []},
                ],
            },
        }
        event_no_deck = {
            "state_type": "event",
            "run": {"act": 1, "floor": 3, "seed": "M4_TEST_SEED"},
            "player": {"character": "Ironclad", "hp": 72, "max_hp": 80, "gold": 140},  # Intentionally omits player.deck!
            "event": {
                "id": "AMALGAMATOR",
                "title": "Amalgamator",
                "description": "Two Spirits offer to combine cards in your deck.",
                "options": [
                    {"index": 0, "title": "Combine Strikes", "description": "Remove 2 Strikes, obtain 1 Ultimate Strike."},
                    {"index": 1, "title": "Skip", "description": "Leave the shrine untouched."},
                ],
            },
        }

        def post_action(payload):
            actions.append(payload)
            return {"status": "ok"}

        # Process 1: coach yields on card_reward (syncs initial deck & relics into cache)
        r1 = autoplay.step_autopilot(
            mode="coach",
            max_steps=5,
            api_get_fn=lambda: rewards_with_card,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(r1["status"], "YIELD_FOR_AGENT")
        self.assertEqual(r1["screen_type"], "card_reward")

        # Process 2: cold restart -> inject pick card 0 -> immediately hits map single path -> yields at event
        reset_run_history()

        def get_phase2_state():
            if not any(a.get("action") == "select_card_reward" for a in actions):
                return rewards_with_card
            if not any(a.get("action") == "choose_map_node" for a in actions):
                return map_single_shop_ahead
            return event_no_deck

        r2 = autoplay.inject_and_continue(
            {"decision": 0},
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=get_phase2_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(r2["status"], "YIELD_FOR_AGENT")
        self.assertEqual(r2["screen_type"], "event")
        self.assertEqual(r2["state_context"]["deck_profile"]["total_cards"], 2)

        # Process 3: cold restart -> verify `status` + restored run_history retain deck, picked card, and route_context
        reset_run_history()
        status_buf = io.StringIO()
        with redirect_stdout(status_buf):
            rc = autoplay.main(
                ["status", "--cache-path", self.cache_path],
                api_get_fn=lambda: event_no_deck,
            )
        self.assertEqual(rc, 0)
        st = json.loads(status_buf.getvalue())
        self.assertEqual(st["seed"], "M4_TEST_SEED")
        self.assertEqual(len(run_history["tracked_deck"]), 2)
        self.assertIn("Feel No Pain", run_history["picked_cards"])
        self.assertTrue(run_history["route_context"].get("has_shop_ahead"))
        self.assertEqual(run_history["route_context"].get("shop_distance"), 1)

    def test_7_potion_hold_survives_energy_bucket_jump_within_round(self):
        """P0-2: Injecting 'hold' on POTION_STOP_LOSS must hold for the entire current round even as energy drops 2 -> 1 -> 0."""
        actions = []
        potion_combat_state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 6, "seed": "M4_TEST_SEED"},
            "player": {
                "character": "Ironclad",
                "hp": 18,
                "max_hp": 80,
                "block": 0,
                "energy": 2,
                "max_energy": 3,
                "powers": [],
                "hand": [
                    _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0),
                    _make_card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self"),
                ],
                "draw_pile": [],
                "discard_pile": [],
                "exhaust_pile": [],
                "potions": [
                    {"id": "ENTROPIC_BREW", "name": "Entropic Brew", "can_use": True, "requires_target": False}
                ],
            },
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [_make_enemy("byrdonis_1", "Byrdonis", hp=80, dmg=35)],
            },
        }

        def post_action(payload):
            actions.append(payload)
            if payload.get("action") == "play_card":
                potion_combat_state["player"]["energy"] = max(
                    0, potion_combat_state["player"]["energy"] - 1
                )
                idx = payload.get("card_index")
                potion_combat_state["player"]["hand"] = [
                    c for c in potion_combat_state["player"]["hand"] if c.get("index") != idx
                ]
            elif payload.get("action") == "end_turn":
                # Simulated victory / exit combat right after turn ends cleanly
                potion_combat_state["state_type"] = "map"
                potion_combat_state["map"] = {
                    "boss": {"id": "VANTOM_BOSS", "name": "Vantom"},
                    "current_position": {"col": 0, "row": 6},
                    "next_options": [
                        {"index": 0, "type": "RestSite", "col": 0, "row": 7, "leads_to": []},
                        {"index": 1, "type": "Monster", "col": 1, "row": 7, "leads_to": []},
                    ],
                    "nodes": [],
                }
            return {"status": "ok"}

        # Step 1: coach yields POTION_STOP_LOSS at energy=2, round=1
        y1 = autoplay.step_autopilot(
            mode="coach",
            max_steps=5,
            api_get_fn=lambda: potion_combat_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
            combat_mode="jit",
        )
        self.assertEqual(y1["status"], "YIELD_FOR_AGENT")
        self.assertEqual(y1["yield_type"], "POTION_STOP_LOSS")

        # Cold restart -> inject "hold" -> MUST play remaining 2 cards (energy 2 -> 1 -> 0) and end turn WITHOUT re-yielding POTION_STOP_LOSS!
        reset_run_history()
        y2 = autoplay.inject_and_continue(
            {"decision": "hold"},
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=lambda: potion_combat_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        played = [a for a in actions if a.get("action") == "play_card"]
        self.assertGreaterEqual(len(played), 2)
        self.assertTrue(any(a.get("action") == "end_turn" for a in actions))
        self.assertEqual(y2["status"], "YIELD_FOR_AGENT")
        self.assertEqual(y2["yield_type"], "OUT_OF_COMBAT_DECISION")
        self.assertEqual(y2["screen_type"], "map")

    def test_8_menu_continue_auto_start_and_inject_start_run(self):
        """P1-3: menu with 'continue' auto-resumes; menu without 'continue' supports --auto-start --character and yield->inject start_run."""
        # Case A: Main menu with 'continue' option -> auto-clicks continue
        actions_a = []
        in_game_after_continue = {"clicked": False}

        def get_menu_a():
            if in_game_after_continue["clicked"]:
                return {
                    "state_type": "map",
                    "run": {"act": 1, "floor": 1, "seed": "M4_MENU_A"},
                    "player": {"character": "Ironclad", "hp": 80, "max_hp": 80, "gold": 99, "relics": []},
                    "map": {
                        "boss": {"id": "VANTOM_BOSS", "name": "Vantom"},
                        "current_position": {"col": 0, "row": 1},
                        "next_options": [
                            {"index": 0, "type": "Monster", "col": 0, "row": 2, "leads_to": []},
                            {"index": 1, "type": "Event", "col": 1, "row": 2, "leads_to": []},
                        ],
                        "nodes": [],
                    },
                }
            return {"state_type": "menu", "options": ["continue", "start_new_run", "abandon_run"]}

        def post_menu_a(payload):
            actions_a.append(payload)
            if payload.get("action") == "menu_select" and payload.get("option") == "continue":
                in_game_after_continue["clicked"] = True
            return {"status": "ok"}

        res_a = autoplay.step_autopilot(
            mode="coach",
            max_steps=5,
            api_get_fn=get_menu_a,
            api_post_fn=post_menu_a,
            cache_path=self.cache_path,
        )
        self.assertIn({"action": "menu_select", "option": "continue"}, actions_a)
        self.assertEqual(res_a["screen_type"], "map")

        # Case B: Fresh menu without 'continue' -> CLI step --auto-start --character SILENT starts Silent run
        actions_b = []
        started_b = {"done": False}
        post_menu_map = {
            "state_type": "map",
            "run": {"act": 1, "floor": 0, "seed": "M4_MENU_B"},
            "player": {"character": "Silent", "hp": 70, "max_hp": 70, "gold": 99, "relics": []},
            "map": {
                "boss": {"id": "VANTOM_BOSS", "name": "Vantom"},
                "current_position": {"col": 0, "row": 0},
                "next_options": [
                    {"index": 0, "type": "Monster", "col": 0, "row": 1, "leads_to": []},
                    {"index": 1, "type": "Event", "col": 1, "row": 1, "leads_to": []},
                ],
                "nodes": [],
            },
        }

        def get_menu_b():
            return post_menu_map if started_b["done"] else {"state_type": "menu", "options": ["start_new_run"]}

        def post_menu_b(payload):
            actions_b.append(payload)
            if payload.get("action") == "menu_select" and payload.get("option") == "SILENT":
                started_b["done"] = True
            return {"status": "ok"}

        out_b = io.StringIO()
        with redirect_stdout(out_b):
            rc_b = autoplay.main(
                ["step", "--mode", "coach", "--auto-start", "--character", "SILENT", "--cache-path", self.cache_path],
                api_get_fn=get_menu_b,
                api_post_fn=post_menu_b,
            )
        self.assertEqual(rc_b, 0)
        res_b = json.loads(out_b.getvalue())
        self.assertEqual(
            actions_b,
            [
                {"action": "menu_select", "option": "singleplayer"},
                {"action": "menu_select", "option": "standard"},
                {"action": "menu_select", "option": "SILENT"},
                {"action": "menu_select", "option": "embark"},
            ],
        )
        self.assertEqual(res_b["status"], "YIELD_FOR_AGENT")
        self.assertEqual(res_b["screen_type"], "map")

        # Case C: Fresh menu without --auto-start -> yields menu -> inject start_run IRONCLAD resumes cleanly
        actions_c = []
        started_c = {"done": False}

        def get_menu_c():
            return post_menu_map if started_c["done"] else {"state_type": "menu", "options": ["start_new_run"]}

        def post_menu_c(payload):
            actions_c.append(payload)
            if payload.get("action") == "menu_select" and payload.get("option") == "IRONCLAD":
                started_c["done"] = True
            return {"status": "ok"}

        reset_run_history()
        y_c = autoplay.step_autopilot(
            mode="coach",
            auto_start=False,
            api_get_fn=get_menu_c,
            api_post_fn=post_menu_c,
            cache_path=self.cache_path,
        )
        self.assertEqual(y_c["status"], "YIELD_FOR_AGENT")
        self.assertEqual(y_c["screen_type"], "menu")
        self.assertEqual(actions_c, [])

        reset_run_history()
        r_c = autoplay.inject_and_continue(
            {"decision": "start_run", "character": "IRONCLAD"},
            continue_run=True,
            mode="coach",
            max_steps=5,
            api_get_fn=get_menu_c,
            api_post_fn=post_menu_c,
            cache_path=self.cache_path,
        )
        self.assertEqual(
            actions_c,
            [
                {"action": "menu_select", "option": "singleplayer"},
                {"action": "menu_select", "option": "standard"},
                {"action": "menu_select", "option": "IRONCLAD"},
                {"action": "menu_select", "option": "embark"},
            ],
        )
        self.assertEqual(r_c["status"], "YIELD_FOR_AGENT")
        self.assertEqual(r_c["screen_type"], "map")


if __name__ == "__main__":
    unittest.main()

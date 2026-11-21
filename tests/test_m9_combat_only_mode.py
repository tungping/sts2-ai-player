import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import autoplay
from sts2_auto.core.session_cache import SessionCache
from sts2_auto.state import reset_run_history, run_history, set_log_options


def _make_card(
    cid,
    name,
    ctype="Attack",
    cost=1,
    desc="Deal 6 damage.",
    idx=0,
    can_play=True,
    target_type="AnyEnemy",
):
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


class TestM9CombatOnlyMode(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cache_path = os.path.join(self.tmpdir.name, "m9_session_cache.json")
        self.recap_dir = os.path.join(self.tmpdir.name, "recaps")
        reset_run_history()
        self.log_buf = io.StringIO()
        set_log_options(stream=self.log_buf, write_files=False)

    def tearDown(self):
        set_log_options(stream=io.StringIO(), write_files=False)
        reset_run_history()
        self.tmpdir.cleanup()

    def test_1_rewards_auto_loots_only_gold_and_yields_silently(self):
        """
        Under --mode combat_only, rewards screen auto-claims gold items ONLY,
        never claims card/relic/potion/special_card, never clicks proceed,
        and yields USER_OUT_OF_COMBAT with silent minimal state_context.
        """
        posted = []
        states = iter(
            [
                {
                    "state_type": "rewards",
                    "run": {"act": 1, "floor": 4, "seed": "M9_REWARDS"},
                    "player": {"character": "Ironclad", "hp": 68, "max_hp": 80, "potions": []},
                    "rewards": {
                        "items": [
                            {"type": "gold", "index": 0, "gold": 22},
                            {"type": "potion", "index": 1, "potion_name": "Fire Potion"},
                            {"type": "card", "index": 2},
                            {"type": "relic", "index": 3, "relic_name": "Vajra"},
                        ],
                        "can_proceed": True,
                    },
                },
                {
                    "state_type": "rewards",
                    "run": {"act": 1, "floor": 4, "seed": "M9_REWARDS"},
                    "player": {"character": "Ironclad", "hp": 68, "max_hp": 80, "potions": []},
                    "rewards": {
                        "items": [
                            {"type": "potion", "index": 0, "potion_name": "Fire Potion"},
                            {"type": "card", "index": 1},
                            {"type": "relic", "index": 2, "relic_name": "Vajra"},
                        ],
                        "can_proceed": True,
                    },
                },
            ]
        )

        res = autoplay.step_autopilot(
            mode="combat_only",
            max_steps=10,
            api_get_fn=lambda: next(states),
            api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1],
            cache_path=self.cache_path,
        )

        self.assertEqual(posted, [{"action": "claim_reward", "index": 0}])
        self.assertEqual(res["status"], "YIELD_FOR_AGENT")
        self.assertEqual(res["yield_type"], "USER_OUT_OF_COMBAT")
        self.assertEqual(res["autonomy_mode"], "combat_only")
        self.assertEqual(res["screen_type"], "rewards")
        self.assertTrue(res["escalation_hint"]["should_consider_asking_user"])
        # Silent OOC advisory: must not emit deck_profile, actuarial_advisory, or route_context
        sctx = res["state_context"]
        self.assertNotIn("deck_profile", sctx)
        self.assertNotIn("actuarial_advisory", sctx)
        self.assertNotIn("route_context", sctx)

    def test_2_all_other_ooc_screens_and_menu_never_click_anything(self):
        """
        Every non-rewards OOC screen (single-path map, card_reward OOC, rest_site, shop,
        fake_merchant, event, treasure, overlay, relic_select, bundle_select,
        card_select OOC, menu with continue/auto_start) yields USER_OUT_OF_COMBAT with 0 posts.
        """
        ooc_states = [
            {
                "state_type": "menu",
                "menu_screen": "main",
                "options": [{"name": "continue", "enabled": True}],
            },
            {
                "state_type": "map",
                "run": {"act": 1, "floor": 2, "seed": "M9_OOC_ALL"},
                "player": {"character": "Silent", "hp": 60, "max_hp": 70, "gold": 99},
                "map": {
                    "available_nodes": [{"index": 0, "type": "Monster", "x": 0, "y": 2}],
                    "all_nodes": [{"index": 0, "type": "Monster", "x": 0, "y": 2}],
                },
            },
            {
                "state_type": "card_reward",
                "run": {"act": 1, "floor": 2, "seed": "M9_OOC_ALL"},
                "player": {"character": "Silent", "hp": 60, "max_hp": 70},
                "card_reward": {
                    "cards": [_make_card("DAGGER_SPRAY", "Dagger Spray", idx=0)],
                    "can_skip": True,
                },
            },
            {
                "state_type": "rest_site",
                "run": {"act": 1, "floor": 6, "seed": "M9_OOC_ALL"},
                "player": {"character": "Silent", "hp": 30, "max_hp": 70},
                "rest_site": {"options": [{"id": "REST"}, {"id": "SMITH"}]},
            },
            {
                "state_type": "shop",
                "run": {"act": 1, "floor": 7, "seed": "M9_OOC_ALL"},
                "player": {"character": "Silent", "hp": 60, "max_hp": 70, "gold": 250},
                "shop": {"items": []},
            },
            {
                "state_type": "event",
                "run": {"act": 1, "floor": 8, "seed": "M9_OOC_ALL"},
                "player": {"character": "Silent", "hp": 60, "max_hp": 70},
                "event": {"id": "TEST_EV", "options": [{"index": 0, "title": "Leave"}]},
            },
            {
                "state_type": "treasure",
                "run": {"act": 1, "floor": 9, "seed": "M9_OOC_ALL"},
                "player": {"character": "Silent", "hp": 60, "max_hp": 70},
            },
            {
                "state_type": "overlay",
                "run": {"act": 1, "floor": 9, "seed": "M9_OOC_ALL"},
                "player": {"character": "Silent", "hp": 60, "max_hp": 70},
            },
            {
                "state_type": "card_select",
                "run": {"act": 1, "floor": 9, "seed": "M9_OOC_ALL"},
                "player": {"character": "Silent", "hp": 60, "max_hp": 70},
                "card_select": {
                    "prompt": "Choose a card to upgrade",
                    "cards": [_make_card("STRIKE_SILENT", "Strike", idx=0)],
                    "target_count": 1,
                },
            },
            {
                "state_type": "relic_select",
                "run": {"act": 1, "floor": 17, "seed": "M9_OOC_ALL"},
                "player": {"character": "Silent", "hp": 60, "max_hp": 70},
                "relic_select": {"relics": [{"index": 0, "name": "Vajra"}]},
            },
        ]

        for st in ooc_states:
            posted = []
            res = autoplay.step_autopilot(
                mode="combat_only",
                auto_start=True,
                max_steps=5,
                api_get_fn=lambda s=st: s,
                api_post_fn=lambda p, buf=posted: (buf.append(dict(p)), {"status": "ok"})[1],
                cache_path=self.cache_path,
            )
            self.assertEqual(posted, [], f"Screen {st['state_type']} should have 0 api_post calls")
            self.assertEqual(res["yield_type"], "USER_OUT_OF_COMBAT")
            self.assertEqual(res["screen_type"], st["state_type"])
            self.assertNotIn("deck_profile", res["state_context"])

    def test_3_combat_only_handles_in_combat_with_ai_and_stops_at_rewards(self):
        """
        Under --mode combat_only --combat-mode smart, AI + script handle monster combat
        (including COMBAT_TURN_PLAN inject and in-combat hand_select), then loot gold on
        rewards and stop cleanly at USER_OUT_OF_COMBAT.
        """
        posted = []
        combat_s1 = {
            "state_type": "elite",
            "run": {"act": 1, "floor": 6, "seed": "M9_COMBAT_AI"},
            "player": {
                "character": "Silent",
                "hp": 60,
                "max_hp": 70,
                "block": 0,
                "energy": 2,
                "hand": [
                    _make_card("SURVIVOR", "Survivor", ctype="Skill", cost=1, desc="Gain 8 Block. Discard 1 card.", idx=0, target_type="Self"),
                    _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1, target_type="AnyEnemy"),
                ],
                "draw_pile": [],
                "discard_pile": [],
                "exhaust_pile": [],
                "potions": [],
            },
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [_make_enemy("enemy_1", "Vantom", hp=6, dmg=10)],
            },
        }
        rewards_s2 = {
            "state_type": "rewards",
            "run": {"act": 1, "floor": 6, "seed": "M9_COMBAT_AI"},
            "player": {"character": "Silent", "hp": 60, "max_hp": 70, "potions": []},
            "rewards": {
                "items": [
                    {"type": "gold", "index": 0, "gold": 35},
                    {"type": "card", "index": 1},
                ],
                "can_proceed": True,
            },
        }
        rewards_s3 = {
            "state_type": "rewards",
            "run": {"act": 1, "floor": 6, "seed": "M9_COMBAT_AI"},
            "player": {"character": "Silent", "hp": 60, "max_hp": 70, "potions": []},
            "rewards": {
                "items": [{"type": "card", "index": 0}],
                "can_proceed": True,
            },
        }

        # Step 1: Elite combat triggers COMBAT_TURN_PLAN
        y1 = autoplay.step_autopilot(
            mode="combat_only",
            combat_mode="smart",
            max_steps=10,
            api_get_fn=lambda: combat_s1,
            api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1],
            cache_path=self.cache_path,
        )
        self.assertEqual(y1["yield_type"], "COMBAT_TURN_PLAN")
        self.assertEqual(y1["autonomy_mode"], "combat_only")

        # Step 2: Inject lethal Strike; combat ends -> rewards gold loot -> rewards USER_OUT_OF_COMBAT
        seq = iter([combat_s1, rewards_s2, rewards_s3])
        y2 = autoplay.inject_and_continue(
            {"accept_advisor": True},
            continue_run=True,
            max_steps=10,
            api_get_fn=lambda: next(seq),
            api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1],
            cache_path=self.cache_path,
        )
        self.assertEqual(y2["yield_type"], "USER_OUT_OF_COMBAT")
        self.assertEqual(y2["screen_type"], "rewards")
        self.assertEqual(posted[0]["action"], "play_card")
        self.assertEqual(posted[0]["card_index"], 1)
        self.assertEqual(posted[1], {"action": "claim_reward", "index": 0})
        self.assertEqual(len(posted), 2)

    def test_4_wait_ooc_polls_passively_until_combat_and_never_triggers_stuck_proceed(self):
        """
        With --wait-ooc, step_autopilot passively polls through OOC screens (>26 frames)
        without ever firing stuck_counter proceed, loots gold once, and wakes on combat.
        """
        posted = []
        ooc_frames = [
            {
                "state_type": "rewards",
                "run": {"act": 1, "floor": 3, "seed": "M9_WAIT"},
                "player": {"character": "Ironclad", "hp": 70, "max_hp": 80, "potions": []},
                "rewards": {"items": [{"type": "gold", "index": 0, "gold": 15}, {"type": "card", "index": 1}], "can_proceed": True},
            },
        ]
        # 28 consecutive map frames (>25 stuck_counter threshold)
        for _ in range(28):
            ooc_frames.append(
                {
                    "state_type": "map",
                    "run": {"act": 1, "floor": 3, "seed": "M9_WAIT"},
                    "player": {"character": "Ironclad", "hp": 70, "max_hp": 80, "gold": 115},
                    "map": {"available_nodes": [{"index": 0, "type": "Monster", "x": 0, "y": 4}]},
                }
            )
        # User enters combat on Floor 4
        ooc_frames.append(
            {
                "state_type": "boss",
                "run": {"act": 1, "floor": 17, "seed": "M9_WAIT"},
                "player": {
                    "character": "Ironclad",
                    "hp": 70,
                    "max_hp": 80,
                    "block": 0,
                    "energy": 3,
                    "hand": [_make_card("STRIKE_IRONCLAD", "Strike", idx=0)],
                    "draw_pile": [],
                    "discard_pile": [],
                    "exhaust_pile": [],
                    "potions": [],
                },
                "battle": {
                    "round": 1,
                    "is_play_phase": True,
                    "enemies": [_make_enemy("boss_1", "Vantom", hp=50, dmg=10)],
                },
            }
        )
        it = iter(ooc_frames)
        res = autoplay.step_autopilot(
            mode="combat_only",
            combat_mode="smart",
            wait_ooc=-1.0,
            max_steps=40,
            api_get_fn=lambda: next(it),
            api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1],
            cache_path=self.cache_path,
        )
        self.assertEqual(posted, [{"action": "claim_reward", "index": 0}])
        self.assertEqual(res["yield_type"], "COMBAT_TURN_PLAN")
        self.assertEqual(res["screen_type"], "boss")

    @patch("sts2_auto.state.get_latest_run_data", return_value=None)
    @patch("sts2_auto.state.update_from_run_telemetry")
    def test_5_shop_http_500_and_game_over_never_auto_click(self, mock_telemetry, mock_run_data):
        """
        Shop HTTP 500 yields USER_OUT_OF_COMBAT silently; game_over writes recap
        but NEVER posts menu_select -> main_menu.
        """
        posted = []
        res_shop = autoplay.step_autopilot(
            mode="combat_only",
            max_steps=5,
            api_get_fn=lambda: (_ for _ in ()).throw(
                autoplay.ShopStateSerializationError("Method not found: MerchantRoom.GetLocalInventory")
            ),
            api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1],
            cache_path=self.cache_path,
        )
        self.assertEqual(posted, [])
        self.assertEqual(res_shop["yield_type"], "USER_OUT_OF_COMBAT")
        self.assertEqual(res_shop["screen_type"], "shop")

        go_state = {
            "state_type": "game_over",
            "run": {"act": 3, "floor": 51, "seed": "M9_VICTORY"},
            "player": {"character": "Silent", "hp": 42, "max_hp": 72, "deck": [], "relics": []},
        }
        res_go = autoplay.step_autopilot(
            mode="combat_only",
            max_steps=5,
            api_get_fn=lambda: go_state,
            api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1],
            cache_path=self.cache_path,
            recap_dir=self.recap_dir,
            model_version="Test-Model-v1",
        )
        self.assertEqual(res_go["status"], "RUN_COMPLETE")
        self.assertTrue(res_go["victory"])
        self.assertEqual(posted, [])
        self.assertTrue(os.path.isfile(os.path.join(self.recap_dir, "recap_batch_1.md")))

    def test_6_inject_resume_clears_user_ooc_and_enters_combat(self):
        """Injecting {'decision': 'resume'} after USER_OUT_OF_COMBAT resumes cleanly."""
        cache = SessionCache(cache_path=self.cache_path)
        cache.set_last_yield({"yield_type": "USER_OUT_OF_COMBAT", "screen_type": "map"})

        posted = []
        combat_s = {
            "state_type": "elite",
            "run": {"act": 1, "floor": 5, "seed": "M9_RES"},
            "player": {
                "character": "Ironclad",
                "hp": 60,
                "max_hp": 80,
                "block": 0,
                "energy": 1,
                "hand": [_make_card("STRIKE_IRONCLAD", "Strike", idx=0)],
                "draw_pile": [],
                "discard_pile": [],
                "exhaust_pile": [],
                "potions": [],
            },
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [_make_enemy("e_1", "Spiny Toad", hp=20, dmg=8)],
            },
        }
        res = autoplay.inject_and_continue(
            {"decision": "resume"},
            continue_run=True,
            mode="combat_only",
            combat_mode="smart",
            max_steps=5,
            api_get_fn=lambda: combat_s,
            api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1],
            session_cache=cache,
        )
        self.assertEqual(res["yield_type"], "COMBAT_TURN_PLAN")
        self.assertEqual(res["screen_type"], "elite")

    @patch("sts2_auto.state.get_latest_run_data", return_value=None)
    @patch("sts2_auto.state.update_from_run_telemetry")
    def test_7_watch_combat_only_daemon_end_to_end(self, mock_telemetry, mock_run_data):
        """
        autoplay.py watch companion loop:
        - waits silently at menu/map/shop (0 OOC posts)
        - auto-fights monster combat (plays Strike, kills Louse Progenitor)
        - auto-loots gold on rewards without clicking card/proceed
        - syncs user-bought deck/relics on next combat
        - writes recap exactly once on game_over without clicking main_menu
        """
        posted = []
        frames = [
            {"state_type": "menu", "menu_screen": "main", "options": [{"name": "continue", "enabled": True}]},
            {
                "state_type": "map",
                "run": {"act": 1, "floor": 1, "seed": "M9_WATCH"},
                "player": {"character": "Ironclad", "hp": 80, "max_hp": 80, "gold": 99, "deck": [], "relics": []},
                "map": {"available_nodes": [{"index": 0, "type": "Monster", "x": 0, "y": 1}]},
            },
            {
                "state_type": "monster",
                "run": {"act": 1, "floor": 1, "seed": "M9_WATCH"},
                "player": {
                    "character": "Ironclad",
                    "hp": 80,
                    "max_hp": 80,
                    "block": 0,
                    "energy": 2,
                    "hand": [_make_card("STRIKE_IRONCLAD", "Strike", idx=0)],
                    "draw_pile": [],
                    "discard_pile": [],
                    "exhaust_pile": [],
                    "potions": [],
                    "deck": [_make_card("STRIKE_IRONCLAD", "Strike", idx=0)],
                    "relics": [],
                },
                "battle": {
                    "round": 1,
                    "is_play_phase": True,
                    "enemies": [_make_enemy("louse_progenitor_w", "Louse Progenitor", hp=6, dmg=5)],
                },
            },
            {
                "state_type": "rewards",
                "run": {"act": 1, "floor": 1, "seed": "M9_WATCH"},
                "player": {"character": "Ironclad", "hp": 80, "max_hp": 80, "potions": []},
                "rewards": {
                    "items": [{"type": "gold", "index": 0, "gold": 19}, {"type": "card", "index": 1}],
                    "can_proceed": True,
                },
            },
            {
                "state_type": "rewards",
                "run": {"act": 1, "floor": 1, "seed": "M9_WATCH"},
                "player": {"character": "Ironclad", "hp": 80, "max_hp": 80, "potions": []},
                "rewards": {"items": [{"type": "card", "index": 0}], "can_proceed": True},
            },
            {
                "state_type": "shop",
                "run": {"act": 1, "floor": 2, "seed": "M9_WATCH"},
                "player": {
                    "character": "Ironclad",
                    "hp": 80,
                    "max_hp": 80,
                    "gold": 18,
                    "relics": [{"id": "VAJRA", "name": "Vajra"}],
                    "deck": [
                        _make_card("STRIKE_IRONCLAD", "Strike", idx=0),
                        _make_card("BLUDGEON", "Bludgeon", idx=1, cost=3, desc="Deal 32 damage."),
                    ],
                },
                "shop": {"items": []},
            },
            # Two consecutive game_over frames -> recap written once, never clicks main_menu
            {
                "state_type": "game_over",
                "run": {"act": 1, "floor": 17, "seed": "M9_WATCH"},
                "player": {"character": "Ironclad", "hp": 0, "max_hp": 80, "deck": [], "relics": []},
                "game_over": {"killer": "Vantom"},
            },
            {
                "state_type": "game_over",
                "run": {"act": 1, "floor": 17, "seed": "M9_WATCH"},
                "player": {"character": "Ironclad", "hp": 0, "max_hp": 80, "deck": [], "relics": []},
                "game_over": {"killer": "Vantom"},
            },
        ]
        it = iter(frames)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = autoplay.main(
                ["watch", "--cache-path", self.cache_path, "--max-cycles", str(len(frames)), "--model", "Test-Watch-Model", "--recap-dir", self.recap_dir],
                api_get_fn=lambda: next(it),
                api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1],
            )
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(os.path.join(self.recap_dir, "recap_batch_1.md")))
        summary = json.loads(buf.getvalue())
        self.assertEqual(summary["status"], "WATCH_STOPPED")
        self.assertEqual(summary["autonomy_mode"], "combat_only")
        self.assertEqual(summary["combats_acted"], 1)
        self.assertEqual(summary["gold_looted"], 1)
        self.assertEqual(summary["runs_completed"], 1)

        # Only 2 posts across all 8 frames: Strike in combat + claim gold on rewards
        self.assertEqual(len(posted), 2)
        self.assertEqual(posted[0]["action"], "play_card")
        self.assertEqual(posted[1], {"action": "claim_reward", "index": 0})


if __name__ == "__main__":
    unittest.main()

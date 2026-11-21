import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import autoplay
from sts2_auto.adaptive import parse_recap_markdown_runs
from sts2_auto.core.session_cache import SessionCache
from sts2_auto.state import reset_run_history, run_history, set_log_options, write_run_recap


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


class TestM10OocOnlyAndSetup(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cache_path = os.path.join(self.tmpdir.name, "m10_session_cache.json")
        self.recap_dir = os.path.join(self.tmpdir.name, "recaps")
        reset_run_history()
        self.log_buf = io.StringIO()
        set_log_options(stream=self.log_buf, write_files=False)

    def tearDown(self):
        set_log_options(stream=io.StringIO(), write_files=False)
        reset_run_history()
        self.tmpdir.cleanup()

    def test_1_ooc_only_never_touches_combat_or_in_combat_popups(self):
        """
        Under --mode ooc_only, monster/elite/boss/hand_select/in-combat card_reward/in-combat card_select
        must produce ZERO api_post calls and yield USER_IN_COMBAT.
        """
        combat_states = [
            {
                "state_type": "monster",
                "run": {"act": 1, "floor": 1, "seed": "M10_CMB", "game_mode": "standard", "ascension": 7},
                "player": {
                    "character": "Ironclad",
                    "hp": 75,
                    "max_hp": 80,
                    "energy": 3,
                    "hand": [_make_card("STRIKE_IRONCLAD", "Strike", idx=0)],
                    "draw_pile": [],
                    "discard_pile": [],
                    "exhaust_pile": [],
                    "potions": [],
                },
                "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy(hp=10)]},
            },
            {
                "state_type": "hand_select",
                "run": {"act": 1, "floor": 1, "seed": "M10_CMB"},
                "player": {"character": "Silent", "hp": 60, "max_hp": 70, "hand": [_make_card("STRIKE_SILENT", "Strike", idx=0)]},
                "hand_select": {"prompt": "Discard 1 card.", "cards": [_make_card("STRIKE_SILENT", "Strike", idx=0)], "target_count": 1},
                "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy()]},
            },
            {
                "state_type": "card_reward",
                "run": {"act": 1, "floor": 1, "seed": "M10_CMB"},
                "player": {"character": "Silent", "hp": 60, "max_hp": 70},
                "card_reward": {"in_combat": True, "cards": [_make_card("SHIV", "Shiv", cost=0, idx=0)], "can_skip": True},
                "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy()]},
            },
            {
                "state_type": "card_select",
                "run": {"act": 1, "floor": 1, "seed": "M10_CMB"},
                "player": {"character": "Defect", "hp": 60, "max_hp": 70, "hand": [_make_card("ZAP", "Zap", idx=0)]},
                "card_select": {"prompt": "Choose a card from your draw pile.", "cards": [_make_card("ZAP", "Zap", idx=0)], "target_count": 1},
                "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy()]},
            },
        ]

        for st in combat_states:
            posted = []
            res = autoplay.step_autopilot(
                mode="ooc_only",
                max_steps=5,
                api_get_fn=lambda s=st: s,
                api_post_fn=lambda p, buf=posted: (buf.append(dict(p)), {"status": "ok"})[1],
                cache_path=self.cache_path,
            )
            self.assertEqual(posted, [], f"{st['state_type']} should have 0 api_post calls in ooc_only")
            self.assertEqual(res["yield_type"], "USER_IN_COMBAT")
            self.assertEqual(res["autonomy_mode"], "ooc_only")
            self.assertTrue(res["escalation_hint"]["should_consider_asking_user"])

    def test_2_ooc_only_handles_out_of_combat_and_wait_combat_resumes(self):
        """
        With --wait-combat, step_autopilot passively polls through combat until rewards,
        then automatically claims gold, proceeds, advances single-path map, and yields at map fork.
        """
        posted = []
        frames = iter(
            [
                {
                    "state_type": "monster",
                    "run": {"act": 1, "floor": 3, "seed": "M10_WAIT_CMB", "game_mode": "standard", "ascension": 5},
                    "player": {"character": "Ironclad", "hp": 72, "max_hp": 80, "energy": 3, "hand": [_make_card("STRIKE_IRONCLAD", "Strike", idx=0)], "potions": []},
                    "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy(hp=6)]},
                },
                {
                    "state_type": "monster",
                    "run": {"act": 1, "floor": 3, "seed": "M10_WAIT_CMB", "game_mode": "standard", "ascension": 5},
                    "player": {"character": "Ironclad", "hp": 72, "max_hp": 80, "energy": 2, "hand": [], "potions": []},
                    "battle": {"round": 1, "is_play_phase": False, "enemies": [_make_enemy(hp=0)]},
                },
                {
                    "state_type": "rewards",
                    "run": {"act": 1, "floor": 3, "seed": "M10_WAIT_CMB"},
                    "player": {"character": "Ironclad", "hp": 72, "max_hp": 80, "potions": []},
                    "rewards": {"items": [{"type": "gold", "index": 0, "gold": 18}], "can_proceed": True},
                },
                {
                    "state_type": "rewards",
                    "run": {"act": 1, "floor": 3, "seed": "M10_WAIT_CMB"},
                    "player": {"character": "Ironclad", "hp": 72, "max_hp": 80, "potions": []},
                    "rewards": {"items": [], "can_proceed": True},
                },
                {
                    "state_type": "map",
                    "run": {"act": 1, "floor": 3, "seed": "M10_WAIT_CMB"},
                    "map": {
                        "boss": {"id": "VANTOM_BOSS", "name": "Vantom"},
                        "next_options": [
                            {"index": 0, "type": "Shop", "col": 0, "row": 4},
                            {"index": 1, "type": "Elite", "col": 2, "row": 4},
                        ],
                    },
                },
            ]
        )

        res = autoplay.step_autopilot(
            mode="ooc_only",
            wait_combat=-1.0,
            max_steps=10,
            api_get_fn=lambda: next(frames),
            api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1],
            cache_path=self.cache_path,
        )
        self.assertEqual(posted, [{"action": "claim_reward", "index": 0}, {"action": "proceed"}])
        self.assertEqual(res["yield_type"], "OUT_OF_COMBAT_DECISION")
        self.assertEqual(res["screen_type"], "map")

    def test_3_run_setup_prompt_respects_save_unlocked_modes_chars_random_and_ascension(self):
        """
        Startup without --mode (or --ask-setup) emits RUN_SETUP_PROMPT with single-choice questions,
        strictly omitting locked game modes, locked characters, and RANDOM_CHARACTER if locked.
        """
        # Case A: Partial save — only standard unlocked, only IRONCLAD + SILENT, random locked, max_asc=3
        partial_profile = {
            "unlocked_game_modes": ["standard"],
            "unlocked_characters": ["IRONCLAD", "SILENT"],
            "random_character_unlocked": False,
            "max_ascension_by_character": {"IRONCLAD": 3, "SILENT": 1},
            "max_ascension_across_all_characters": 3,
            "has_run_save": False,
        }
        menu_state = {"state_type": "menu", "menu_screen": "main", "options": ["singleplayer"]}

        y_a = autoplay.step_autopilot(
            mode=None,
            max_steps=5,
            api_get_fn=lambda: menu_state,
            api_post_fn=lambda p: {"status": "ok"},
            api_get_profile_fn=lambda: partial_profile,
            cache_path=self.cache_path,
        )
        self.assertEqual(y_a["yield_type"], "RUN_SETUP_PROMPT")
        self.assertTrue(y_a["escalation_hint"]["should_consider_asking_user"])
        uc_a = y_a["state_context"]["unlocked_capabilities"]
        self.assertEqual(uc_a["unlocked_game_modes"], ["standard"])
        self.assertEqual(uc_a["character_choices"], ["IRONCLAD", "SILENT"])
        self.assertNotIn("RANDOM_CHARACTER", uc_a["character_choices"])
        self.assertEqual(uc_a["ascension_choices"], ["MAX", "3", "2", "1", "0"])

        q_map_a = {q["id"]: [o["value"] for o in q["options"]] for q in y_a["state_context"]["single_choice_questions"]}
        self.assertEqual(set(q_map_a.keys()), {"run_mode", "game_mode", "combat_mode", "character", "ascension"})
        self.assertIn("ooc_only", q_map_a["run_mode"])
        self.assertIn("combat_only", q_map_a["run_mode"])
        self.assertEqual(q_map_a["game_mode"], ["standard"])
        self.assertEqual(q_map_a["character"], ["IRONCLAD", "SILENT"])
        self.assertNotIn("RANDOM_CHARACTER", q_map_a["character"])

        # Case B: Fully unlocked save with daily+custom unlocked and RANDOM_CHARACTER unlocked
        full_profile = {
            "unlocked_game_modes": ["standard", "daily", "custom"],
            "unlocked_characters": ["IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER", "FOOL"],
            "random_character_unlocked": True,
            "max_ascension_across_all_characters": 10,
            "has_run_save": True,
        }
        reset_run_history()
        cache_b = os.path.join(self.tmpdir.name, "m10_b.json")
        y_b = autoplay.step_autopilot(
            mode="coach",
            ask_setup=True,
            max_steps=5,
            api_get_fn=lambda: menu_state,
            api_post_fn=lambda p: {"status": "ok"},
            api_get_profile_fn=lambda: full_profile,
            cache_path=cache_b,
        )
        uc_b = y_b["state_context"]["unlocked_capabilities"]
        self.assertEqual(uc_b["unlocked_game_modes"], ["standard", "daily", "custom"])
        self.assertIn("RANDOM_CHARACTER", uc_b["character_choices"])
        self.assertIn("FOOL", uc_b["character_choices"])
        q_map_b = {q["id"]: [o["value"] for o in q["options"]] for q in y_b["state_context"]["single_choice_questions"]}
        self.assertEqual(q_map_b["game_mode"], ["continue", "standard", "daily", "custom"])

    def test_4_setup_injection_starts_run_with_chosen_mode_char_ascension_and_enters_ooc_only(self):
        """
        Injecting RUN_SETUP_PROMPT answers applies run_mode/game_mode/combat_mode/character/ascension,
        embarks via menu_select (including ascension_3), and yields USER_IN_COMBAT when entering combat.
        """
        posted = []
        phase = {"stage": "menu"}

        def get_fn():
            if phase["stage"] == "menu":
                return {"state_type": "menu", "menu_screen": "main", "options": ["singleplayer"]}
            return {
                "state_type": "monster",
                "run": {"act": 1, "floor": 1, "seed": "M10_SETUP_RUN", "game_mode": "standard", "ascension": 3},
                "player": {
                    "character": "Silent",
                    "hp": 70,
                    "max_hp": 70,
                    "energy": 3,
                    "hand": [_make_card("STRIKE_SILENT", "Strike", idx=0)],
                    "potions": [],
                },
                "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy(hp=12)]},
            }

        def post_fn(p):
            posted.append(dict(p))
            if p.get("action") == "menu_select" and p.get("option") == "embark":
                phase["stage"] = "combat"
            return {"status": "ok"}

        y1 = autoplay.step_autopilot(
            mode=None,
            max_steps=5,
            api_get_fn=get_fn,
            api_post_fn=post_fn,
            api_get_profile_fn=lambda: {
                "unlocked_game_modes": ["standard"],
                "unlocked_characters": ["IRONCLAD", "SILENT"],
                "random_character_unlocked": False,
                "max_ascension_across_all_characters": 3,
            },
            cache_path=self.cache_path,
        )
        self.assertEqual(y1["yield_type"], "RUN_SETUP_PROMPT")

        y2 = autoplay.inject_and_continue(
            {
                "run_mode": "ooc_only",
                "game_mode": "standard",
                "combat_mode": "smart",
                "character": "SILENT",
                "ascension": 3,
                "model": "Test-Setup-Model",
            },
            continue_run=True,
            max_steps=5,
            api_get_fn=get_fn,
            api_post_fn=post_fn,
            cache_path=self.cache_path,
        )
        self.assertEqual(y2["yield_type"], "USER_IN_COMBAT")
        self.assertEqual(y2["autonomy_mode"], "ooc_only")
        self.assertEqual(
            posted,
            [
                {"action": "menu_select", "option": "singleplayer"},
                {"action": "menu_select", "option": "standard"},
                {"action": "menu_select", "option": "SILENT"},
                {"action": "menu_select", "option": "ascension_3", "ascension": 3},
                {"action": "menu_select", "option": "embark"},
            ],
        )

    @patch("sts2_auto.state.get_latest_run_data", return_value=None)
    @patch("sts2_auto.state.update_from_run_telemetry")
    def test_5_recap_and_logs_record_run_mode_ingame_mode_and_ascension(self, mock_telemetry, mock_run_data):
        """
        Both log() output and recap_batch_1.md (Victory & Defeat) record 运行模式, 游戏内模式, and 进阶,
        and parse_recap_markdown_runs parses them cleanly.
        """
        log_buf = io.StringIO()
        set_log_options(stream=log_buf, write_files=False)

        run_history["autonomy_mode"] = "ooc_only"
        run_history["game_mode"] = "standard"
        run_history["combat_mode"] = "smart"
        run_history["ascension"] = 9
        autoplay.sync_run_history_from_state(
            {
                "state_type": "monster",
                "run": {"act": 1, "floor": 1, "seed": "M10_LOG_SEED", "game_mode": "standard", "ascension": 9},
                "player": {"character": "Ironclad", "hp": 80, "max_hp": 80, "deck": [], "relics": []},
            }
        )
        write_run_recap(
            is_win=True,
            model_version="Test-Recap-Model",
            recap_dir=self.recap_dir,
            sleep_delay=0.0,
            autonomy_mode="ooc_only",
            game_mode="standard",
            combat_mode="manual (ooc_only)",
            ascension=9,
        )
        write_run_recap(
            is_win=False,
            ai_reflection="Lost to boss.",
            model_version="Test-Recap-Model",
            recap_dir=self.recap_dir,
            sleep_delay=0.0,
            autonomy_mode="coach",
            game_mode="daily",
            combat_mode="full_ai",
            ascension=10,
        )

        logs = log_buf.getvalue()
        self.assertIn("RunMode: ooc_only", logs)
        self.assertIn("InGameMode: standard / 战斗:manual (ooc_only)", logs)
        self.assertIn("Ascension: 9", logs)
        self.assertIn("Ascension: 进阶 9", logs)
        self.assertIn("RunMode: coach | InGameMode: daily / 战斗:full_ai | Ascension: 进阶 10", logs)

        recap_path = os.path.join(self.recap_dir, "recap_batch_1.md")
        with open(recap_path, "r", encoding="utf-8") as fp:
            txt = fp.read()
        self.assertIn("- **运行模式**：ooc_only", txt)
        self.assertIn("- **游戏内模式**：standard / 战斗:manual (ooc_only)", txt)
        self.assertIn("- **进阶**：进阶 9", txt)
        self.assertIn("- **运行模式**：coach", txt)
        self.assertIn("- **游戏内模式**：daily / 战斗:full_ai", txt)
        self.assertIn("- **进阶**：进阶 10", txt)

        parsed = parse_recap_markdown_runs(recap_path)
        self.assertEqual(len(parsed), 2)
        self.assertTrue(parsed[0]["is_win"])
        self.assertEqual(parsed[0]["run_mode"], "ooc_only")
        self.assertEqual(parsed[0]["ingame_mode"], "standard / 战斗:manual (ooc_only)")
        self.assertEqual(parsed[0]["ascension"], "进阶 9")
        self.assertFalse(parsed[1]["is_win"])
        self.assertEqual(parsed[1]["run_mode"], "coach")
        self.assertEqual(parsed[1]["ingame_mode"], "daily / 战斗:full_ai")
        self.assertEqual(parsed[1]["ascension"], "进阶 10")

    @patch("sts2_auto.state.get_latest_run_data", return_value=None)
    @patch("sts2_auto.state.update_from_run_telemetry")
    def test_6_watch_ooc_only_daemon_end_to_end(self, mock_telemetry, mock_run_data):
        """
        autoplay.py watch-ooc companion loop:
        - stays read-only during combat (0 combat posts)
        - auto-claims rewards gold, skips low-score/proceeds, advances single-path map
        - writes recap once on game_over without clicking main_menu
        """
        posted = []
        frames = iter(
            [
                {
                    "state_type": "monster",
                    "run": {"act": 1, "floor": 1, "seed": "M10_WOOC", "game_mode": "standard", "ascension": 4},
                    "player": {"character": "Ironclad", "hp": 80, "max_hp": 80, "energy": 3, "hand": [_make_card("STRIKE_IRONCLAD", "Strike", idx=0)], "potions": []},
                    "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy(hp=6)]},
                },
                {
                    "state_type": "rewards",
                    "run": {"act": 1, "floor": 1, "seed": "M10_WOOC", "game_mode": "standard", "ascension": 4},
                    "player": {"character": "Ironclad", "hp": 76, "max_hp": 80, "potions": []},
                    "rewards": {"items": [{"type": "gold", "index": 0, "gold": 20}], "can_proceed": True},
                },
                {
                    "state_type": "rewards",
                    "run": {"act": 1, "floor": 1, "seed": "M10_WOOC", "game_mode": "standard", "ascension": 4},
                    "player": {"character": "Ironclad", "hp": 76, "max_hp": 80, "potions": []},
                    "rewards": {"items": [], "can_proceed": True},
                },
                {
                    "state_type": "map",
                    "run": {"act": 1, "floor": 1, "seed": "M10_WOOC", "game_mode": "standard", "ascension": 4},
                    "player": {"character": "Ironclad", "hp": 76, "max_hp": 80, "gold": 120},
                    "map": {"next_options": [{"index": 0, "type": "Monster", "col": 0, "row": 2}]},
                },
                {
                    "state_type": "game_over",
                    "run": {"act": 1, "floor": 2, "seed": "M10_WOOC", "game_mode": "standard", "ascension": 4},
                    "player": {"character": "Ironclad", "hp": 0, "max_hp": 80, "deck": [], "relics": []},
                    "game_over": {"killer": "Vantom"},
                },
            ]
        )

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = autoplay.main(
                ["watch-ooc", "--cache-path", self.cache_path, "--max-cycles", "5", "--model", "Test-WOOC-Model", "--recap-dir", self.recap_dir],
                api_get_fn=lambda: next(frames),
                api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1],
            )
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(os.path.join(self.recap_dir, "recap_batch_1.md")))
        summary = json.loads(buf.getvalue())
        self.assertEqual(summary["status"], "WATCH_OOC_STOPPED")
        self.assertEqual(summary["autonomy_mode"], "ooc_only")
        self.assertEqual(summary["ooc_acted"], 3)
        self.assertEqual(summary["runs_completed"], 1)
        self.assertEqual(
            posted,
            [
                {"action": "claim_reward", "index": 0},
                {"action": "proceed"},
                {"action": "choose_map_node", "index": 0},
            ],
        )

    @patch("sts2_auto.state.get_latest_run_data", return_value=None)
    @patch("sts2_auto.state.update_from_run_telemetry")
    def test_7_setup_inject_with_ask_setup_does_not_loop_and_continue_does_not_pollute_recap(self, mock_telemetry, mock_run_data):
        """
        1) inject_and_continue(..., ask_setup=True) must NOT re-trigger RUN_SETUP_PROMPT after applying setup.
        2) Choosing game_mode='continue' must resume the save and never record 'continue' as 游戏内模式 in recaps.
        3) build_unlocked_setup_choices strips RANDOM/ROTATING placeholders from unlocked_characters.
        """
        choices = autoplay.build_unlocked_setup_choices(
            state={
                "state_type": "menu",
                "menu_screen": "character_select",
                "characters": [
                    {"id": "IRONCLAD", "locked": False},
                    {"id": "RANDOM", "locked": False},
                    {"id": "ROTATING_CHARACTER", "locked": False},
                ],
                "random_character_unlocked": False,
            }
        )
        self.assertEqual(choices["unlocked_characters"], ["IRONCLAD"])
        self.assertEqual(choices["character_choices"], ["IRONCLAD"])

        posted = []
        stage = {"cur": "menu"}

        def get_fn():
            if stage["cur"] == "menu":
                return {"state_type": "menu", "menu_screen": "main", "options": ["continue", "abandon_run"]}
            return {
                "state_type": "game_over",
                "run": {"act": 2, "floor": 20, "seed": "M10_CONT_CLEAN", "ascension": 5},
                "player": {"character": "Silent", "hp": 35, "max_hp": 70, "deck": [], "relics": []},
            }

        def post_fn(p):
            posted.append(dict(p))
            if p.get("action") == "menu_select" and p.get("option") == "continue":
                stage["cur"] = "game_over"
            return {"status": "ok"}

        y1 = autoplay.step_autopilot(
            mode="coach",
            ask_setup=True,
            max_steps=5,
            api_get_fn=get_fn,
            api_post_fn=post_fn,
            api_get_profile_fn=lambda: {
                "unlocked_game_modes": ["standard"],
                "unlocked_characters": ["IRONCLAD", "SILENT"],
                "random_character_unlocked": False,
                "max_ascension_across_all_characters": 5,
                "has_run_save": True,
            },
            cache_path=self.cache_path,
        )
        self.assertEqual(y1["yield_type"], "RUN_SETUP_PROMPT")

        res = autoplay.inject_and_continue(
            {"run_mode": "coach", "game_mode": "continue", "combat_mode": "smart", "model": "Test-Cont-Model"},
            continue_run=True,
            ask_setup=True,
            max_steps=5,
            recap_dir=self.recap_dir,
            api_get_fn=get_fn,
            api_post_fn=post_fn,
            cache_path=self.cache_path,
        )
        self.assertEqual(res["status"], "RUN_COMPLETE")
        self.assertEqual(res["game_mode"], "standard")
        self.assertIn({"action": "menu_select", "option": "continue"}, posted)
        recap_path = os.path.join(self.recap_dir, "recap_batch_1.md")
        parsed = parse_recap_markdown_runs(recap_path)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["ingame_mode"], "standard / 战斗:smart")

    def test_8_setup_new_run_abandons_existing_save_and_handles_custom_daily_dread(self):
        """
        When main menu only exposes continue+abandon_run (no singleplayer) and setup selects a new run,
        start_new_run clicks abandon_run -> yes -> singleplayer -> mode -> char -> asc -> embark.
        Also verifies daily skips char/asc and dread skips asc.
        """
        posted_custom = []
        autoplay.start_new_run(
            state={"state_type": "menu", "menu_screen": "main", "options": ["continue", "abandon_run"]},
            api_post_fn=lambda p: (posted_custom.append(dict(p)), {"status": "ok"})[1],
            character="SILENT",
            game_mode="custom",
            ascension=2,
            clear_cache=SessionCache(self.cache_path),
        )
        self.assertEqual(
            posted_custom,
            [
                {"action": "menu_select", "option": "abandon_run"},
                {"action": "menu_select", "option": "yes"},
                {"action": "menu_select", "option": "singleplayer"},
                {"action": "menu_select", "option": "custom"},
                {"action": "menu_select", "option": "SILENT"},
                {"action": "menu_select", "option": "ascension_2", "ascension": 2},
                {"action": "menu_select", "option": "embark"},
            ],
        )

        posted_daily = []
        autoplay.start_new_run(
            state={"state_type": "menu", "menu_screen": "main", "options": ["singleplayer"]},
            api_post_fn=lambda p: (posted_daily.append(dict(p)), {"status": "ok"})[1],
            character="IRONCLAD",
            game_mode="daily",
            ascension="MAX",
            clear_cache=SessionCache(self.cache_path),
        )
        self.assertEqual(
            posted_daily,
            [
                {"action": "menu_select", "option": "singleplayer"},
                {"action": "menu_select", "option": "daily"},
                {"action": "menu_select", "option": "embark"},
            ],
        )

        posted_dread = []
        autoplay.start_new_run(
            state={"state_type": "menu", "menu_screen": "main", "options": ["singleplayer"]},
            api_post_fn=lambda p: (posted_dread.append(dict(p)), {"status": "ok"})[1],
            character="DEFECT",
            game_mode="dread",
            ascension="MAX",
            clear_cache=SessionCache(self.cache_path),
        )
        self.assertEqual(
            posted_dread,
            [
                {"action": "menu_select", "option": "singleplayer"},
                {"action": "menu_select", "option": "dread"},
                {"action": "menu_select", "option": "DEFECT"},
                {"action": "menu_select", "option": "embark"},
            ],
        )

    @patch("sts2_auto.state.get_latest_run_data", return_value=None)
    @patch("sts2_auto.state.update_from_run_telemetry")
    def test_9_mid_run_setup_scopes_questions_and_ooc_only_act_loss_recap(self, mock_telemetry, mock_run_data):
        """
        1) Calling step_autopilot(mode=None) while mid-run emits in_progress_run=True with only [run_mode, combat_mode].
        2) Injecting ooc_only handles ACT_TRANSITION and LOSS_RECAP_SUMMARY with manual (ooc_only) recap metadata.
        """
        stage = {"cur": "map_act2"}

        def get_fn():
            if stage["cur"] == "map_act2":
                return {
                    "state_type": "map",
                    "run": {"act": 2, "floor": 17, "seed": "M10_MID_RUN", "game_mode": "blitz", "ascension": 4},
                    "player": {"character": "Defect", "hp": 50, "max_hp": 75, "gold": 100, "deck": [], "relics": []},
                    "map": {"boss": {"id": "VANTOM_BOSS"}, "next_options": [{"index": 0, "type": "Monster", "col": 0, "row": 1}]},
                }
            return {
                "state_type": "game_over",
                "run": {"act": 2, "floor": 18, "seed": "M10_MID_RUN", "game_mode": "blitz", "ascension": 4},
                "player": {"character": "Defect", "hp": 0, "max_hp": 75, "deck": [], "relics": []},
            }

        run_history["act"] = 1
        run_history["last_acknowledged_act"] = 1
        run_history["character"] = "Defect"
        run_history["seed"] = "M10_MID_RUN"

        y_setup = autoplay.step_autopilot(
            mode=None,
            max_steps=5,
            api_get_fn=get_fn,
            api_post_fn=lambda p: {"status": "ok"},
            api_get_profile_fn=lambda: {"unlocked_game_modes": ["standard", "blitz"], "unlocked_characters": ["DEFECT"]},
            cache_path=self.cache_path,
        )
        self.assertEqual(y_setup["yield_type"], "RUN_SETUP_PROMPT")
        self.assertTrue(y_setup["state_context"]["in_progress_run"])
        q_ids = [q["id"] for q in y_setup["state_context"]["single_choice_questions"]]
        self.assertEqual(q_ids, ["run_mode", "combat_mode"])

        # Inject ooc_only -> advances into ACT_TRANSITION from Act 1 -> Act 2
        y_act = autoplay.inject_and_continue(
            {"run_mode": "ooc_only", "combat_mode": "smart", "model": "Test-Mid-Model"},
            continue_run=True,
            max_steps=5,
            api_get_fn=get_fn,
            api_post_fn=lambda p: {"status": "ok"},
            cache_path=self.cache_path,
        )
        self.assertEqual(y_act["yield_type"], "ACT_TRANSITION")
        self.assertEqual(y_act["autonomy_mode"], "ooc_only")

        # Ack ACT_TRANSITION and transition to game_over -> yields LOSS_RECAP_SUMMARY
        def post_step(p):
            if p.get("action") == "choose_map_node":
                stage["cur"] = "game_over"
            return {"status": "ok"}

        y_loss = autoplay.inject_and_continue(
            {"decision": "ack", "act_note": "Act 2 AoE needed."},
            continue_run=True,
            max_steps=5,
            api_get_fn=get_fn,
            api_post_fn=post_step,
            cache_path=self.cache_path,
        )
        self.assertEqual(y_loss["yield_type"], "LOSS_RECAP_SUMMARY")

        res = autoplay.inject_and_continue(
            {"reflection": "F18 died due to low block.", "model": "Test-Mid-Model"},
            continue_run=True,
            max_steps=5,
            recap_dir=self.recap_dir,
            api_get_fn=get_fn,
            api_post_fn=post_step,
            cache_path=self.cache_path,
        )
        self.assertEqual(res["status"], "RUN_COMPLETE")
        self.assertEqual(res["game_mode"], "blitz")
        self.assertEqual(res["combat_mode"], "manual (ooc_only)")
        parsed = parse_recap_markdown_runs(os.path.join(self.recap_dir, "recap_batch_1.md"))
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["run_mode"], "ooc_only")
        self.assertEqual(parsed[0]["ingame_mode"], "blitz / 战斗:manual (ooc_only)")
        self.assertEqual(parsed[0]["ascension"], "进阶 4")

if __name__ == "__main__":
    unittest.main()

import os
import unittest
from unittest.mock import patch
import urllib.error

import autoplay
from autoplay import (
    exit_game_to_desktop,
    dispatch_state,
    step_autopilot,
    _infer_ooc_decision_key,
    build_required_response_schema,
    main as cli_main,
)
from sts2_auto.core.session_cache import SessionCache


class TestMenuExitAndPopupConfirm(unittest.TestCase):
    def test_exit_game_from_main_menu_two_step_popup(self):
        """When starting on main menu, exit_game_to_desktop sends 'quit', encounters popup, and sends 'yes'."""
        states = [
            {"state_type": "menu", "menu_screen": "main", "options": ["continue", "abandon_run", "quit"]},
            {"state_type": "menu", "menu_screen": "popup", "options": [{"name": "yes", "enabled": True}, {"name": "no", "enabled": True}]},
        ]
        state_idx = [0]
        posted_actions = []

        def mock_get():
            idx = min(state_idx[0], len(states) - 1)
            return states[idx]

        def mock_post(payload):
            posted_actions.append(payload.get("option"))
            state_idx[0] += 1
            return {"status": "ok"}

        res = exit_game_to_desktop(
            api_get_fn=mock_get,
            api_post_fn=mock_post,
            is_mock=True,
        )

        self.assertTrue(res.get("exited"))
        self.assertEqual(res.get("actions"), ["quit", "yes"])
        self.assertEqual(posted_actions, ["quit", "yes"])

    def test_exit_game_already_on_popup(self):
        """When already on popup screen, exit_game_to_desktop sends 'yes' immediately."""
        initial_state = {
            "state_type": "menu",
            "menu_screen": "popup",
            "options": [{"name": "yes", "enabled": True}, {"name": "no", "enabled": True}],
        }
        posted_actions = []

        def mock_post(payload):
            posted_actions.append(payload.get("option"))
            return {"status": "ok"}

        res = exit_game_to_desktop(
            initial_state=initial_state,
            api_get_fn=lambda: initial_state,
            api_post_fn=mock_post,
            is_mock=True,
        )

        self.assertTrue(res.get("exited"))
        self.assertEqual(res.get("actions"), ["yes"])
        self.assertEqual(posted_actions, ["yes"])

    def test_exit_game_process_closed_network_drop(self):
        """When Godot process terminates and drops connection after 'yes', handles URLError gracefully."""
        states = [
            {"state_type": "menu", "menu_screen": "main", "options": ["quit"]},
            {"state_type": "menu", "menu_screen": "popup", "options": ["yes", "no"]},
        ]
        state_idx = [0]
        posted_actions = []

        def mock_get():
            idx = state_idx[0]
            if idx >= len(states):
                raise urllib.error.URLError("Connection refused")
            return states[idx]

        def mock_post(payload):
            opt = payload.get("option")
            posted_actions.append(opt)
            state_idx[0] += 1
            if opt == "yes":
                raise urllib.error.URLError("Connection refused (process terminated)")
            return {"status": "ok"}

        res = exit_game_to_desktop(
            api_get_fn=mock_get,
            api_post_fn=mock_post,
            is_mock=True,
        )

        self.assertTrue(res.get("exited"))
        self.assertEqual(res.get("actions"), ["quit", "yes"])
        self.assertEqual(posted_actions, ["quit", "yes"])

    def test_exit_game_initial_state_already_unreachable(self):
        """If game process was already killed before exit_game_to_desktop, returns exited=True cleanly."""
        def mock_get():
            raise urllib.error.URLError("Connection refused")

        res = exit_game_to_desktop(
            api_get_fn=mock_get,
            api_post_fn=lambda p: {"status": "ok"},
            is_mock=True,
        )
        self.assertTrue(res.get("exited"))
        self.assertEqual(res.get("actions"), [])

    def test_dispatch_state_injected_quit(self):
        """dispatch_state handles injected 'quit' decision, executes exit chain, and returns kind='QUIT'."""
        import tempfile
        tmp = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        tmp.close()
        try:
            cache = SessionCache(cache_path=tmp.name)
            cache.set_combat_decision("menu", "active", {"decision": "quit"})

            states = [
                {"state_type": "menu", "menu_screen": "main", "options": ["continue", "quit"]},
                {"state_type": "menu", "menu_screen": "popup", "options": ["yes", "no"]},
            ]
            state_idx = [0]
            posted = []

            def mock_get():
                idx = min(state_idx[0], len(states) - 1)
                return states[idx]

            def mock_post(payload):
                posted.append(payload.get("option"))
                state_idx[0] += 1
                return {"status": "ok"}

            outcome = dispatch_state(
                states[0],
                api_get_fn=mock_get,
                api_post_fn=mock_post,
                session_cache=cache,
                yield_for_agent=True,
            )

            self.assertEqual(outcome.get("kind"), "QUIT")
            self.assertEqual(outcome.get("actions"), ["quit", "yes"])
            self.assertTrue(outcome.get("exited"))
            self.assertEqual(posted, ["quit", "yes"])
        finally:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)

    def test_dispatch_state_injected_popup_yes_no(self):
        """dispatch_state handles injected 'yes' or 'no' on popup screen."""
        import tempfile
        tmp = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        tmp.close()
        try:
            cache = SessionCache(cache_path=tmp.name)
            cache.set_combat_decision("menu", "active", {"decision": "yes"})

            posted = []
            popup_state = {"state_type": "menu", "menu_screen": "popup", "options": ["yes", "no"]}

            out_yes = dispatch_state(
                popup_state,
                api_post_fn=lambda p: (posted.append(p.get("option")), {"status": "ok"})[1],
                session_cache=cache,
                yield_for_agent=True,
            )
            self.assertEqual(out_yes.get("kind"), "STEP")
            self.assertEqual(posted, ["yes"])

            cache.set_combat_decision("menu", "active", {"decision": "no"})
            out_no = dispatch_state(
                popup_state,
                api_post_fn=lambda p: (posted.append(p.get("option")), {"status": "ok"})[1],
                session_cache=cache,
                yield_for_agent=True,
            )
            self.assertEqual(out_no.get("kind"), "STEP")
            self.assertEqual(posted, ["yes", "no"])
        finally:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)

    def test_step_autopilot_injected_quit(self):
        """step_autopilot returns status='QUIT' when quit is executed."""
        import tempfile
        tmp = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        tmp.close()
        try:
            cache = SessionCache(cache_path=tmp.name)
            cache.set_combat_decision("menu", "active", {"decision": "quit"})

            states = [
                {"state_type": "menu", "menu_screen": "main", "options": ["continue", "quit"]},
                {"state_type": "menu", "menu_screen": "popup", "options": ["yes", "no"]},
            ]
            state_idx = [0]

            def mock_get():
                idx = min(state_idx[0], len(states) - 1)
                return states[idx]

            def mock_post(payload):
                state_idx[0] += 1
                return {"status": "ok"}

            res = step_autopilot(
                mode="full_auto",
                api_get_fn=mock_get,
                api_post_fn=mock_post,
                session_cache=cache,
                max_steps=5,
            )

            self.assertEqual(res.get("status"), "QUIT")
            self.assertEqual(res.get("actions"), ["quit", "yes"])
            self.assertTrue(res.get("exited"))
        finally:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)

    def test_schema_and_inference_coverage(self):
        """Verifies quit/popup decisions are included in schemas and inferred to menu/popup."""
        # Inference
        self.assertEqual(_infer_ooc_decision_key({"decision": "quit"}), "menu")
        self.assertEqual(_infer_ooc_decision_key({"decision": "exit"}), "menu")
        self.assertEqual(_infer_ooc_decision_key({"decision": "yes"}), "menu")
        self.assertEqual(_infer_ooc_decision_key({}, screen_hint="popup"), "popup")

        # Required response schema
        menu_schema = build_required_response_schema("OUT_OF_COMBAT_DECISION", "menu")
        menu_opts = menu_schema.get("options", [])
        self.assertTrue(any(o.get("decision") == "quit" for o in menu_opts))

        popup_schema = build_required_response_schema("OUT_OF_COMBAT_DECISION", "popup")
        popup_opts = popup_schema.get("options", [])
        self.assertTrue(any(o.get("decision") == "yes" for o in popup_opts))
        self.assertTrue(any(o.get("decision") == "no" for o in popup_opts))

    def test_cli_quit_subcommand(self):
        """Verifies python3 autoplay.py quit calls exit_game_to_desktop cleanly."""
        states = [
            {"state_type": "menu", "menu_screen": "main", "options": ["quit"]},
            {"state_type": "menu", "menu_screen": "popup", "options": ["yes", "no"]},
        ]
        state_idx = [0]
        posted = []

        def mock_get():
            idx = min(state_idx[0], len(states) - 1)
            return states[idx]

        def mock_post(payload):
            posted.append(payload.get("option"))
            state_idx[0] += 1
            return {"status": "ok"}

        with patch("sys.stdout.write") as mock_stdout:
            ret = cli_main(
                argv=["quit"],
                api_get_fn=mock_get,
                api_post_fn=mock_post,
            )
            self.assertEqual(ret, 0)
            self.assertEqual(posted, ["quit", "yes"])


if __name__ == "__main__":
    unittest.main()

"""
Unit tests verifying audit fixes from Phase A (IMPLEMENTATION_PLAN.md).
Ensures zero STS1 contamination and verifies the 6 required audit regression tests:
1. Necrobinder Osty block deduction fidelity (no double counting).
2. Defect orb evoke single-counting and Radiate damage formula.
3. Act boss wiring in navigation.handle_map and cards.evaluate_card.
4. Status damage dynamic tracking (purged status does not deal damage).
5. Multi-target event enchantment persistence across card selections.
6. Nunchaku cross-turn counter simulation in Beam Search.
"""

import os
import unittest
from unittest.mock import patch

from sts2_auto.state import run_history, reset_run_history
from sts2_auto.combat import (
    beam_search_best_turn_action,
    estimate_card_damage,
    solve_lethal_knapsack,
)
from sts2_auto.cards import evaluate_card
from sts2_auto.navigation import handle_map
from sts2_auto.events import handle_event, handle_card_select


class TestAuditFixesPhaseA(unittest.TestCase):
    def setUp(self):
        self.sleep_patcher = patch("time.sleep", return_value=None)
        self.sleep_patcher.start()
        reset_run_history()

    def tearDown(self):
        self.sleep_patcher.stop()
        reset_run_history()

    def test_1_necrobinder_osty_single_counting(self):
        """
        Assertion 1:
        Necrobinder player.block=0, osty_hp=10 facing 18 incoming damage:
        beam_search_best_turn_action returns est_unblocked == 8 (18 - 10 = 8),
        verifying that Osty HP is NOT deducted twice.
        """
        hand = [
            {
                "id": "STRIKE_NECROBINDER",
                "name": "Strike",
                "type": "Attack",
                "cost": "1",
                "can_play": True,
                "description": "Deal 6 damage.",
            }
        ]
        player = {
            "hp": 50,
            "max_hp": 60,
            "block": 0,
            "status": [],
            "relics": [],
            "character": "Necrobinder",
            "pets": [{"id": "OSTY", "name": "Osty", "alive": True, "hp": 10, "block": 0}],
        }
        enemy = {
            "entity_id": "enemy_1",
            "id": "LOUSE_PROGENITOR",
            "name": "Louse Progenitor",
            "hp": 60,
            "max_hp": 60,
            "block": 0,
            "status": [],
            "intents": [{"label": "18"}],
        }
        enemy_threats = {"enemy_1": 18}
        effective_block = 10  # block (0) + osty_hp (10)

        card, target, score, trace, est_unblocked = beam_search_best_turn_action(
            hand=hand,
            energy=3,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats=enemy_threats,
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=effective_block,
            hand_status_dmg=0,
        )

        self.assertEqual(
            est_unblocked,
            8,
            f"Expected est_unblocked=8 (18 incoming - 10 Osty), got {est_unblocked}. (Double counted if 0)",
        )

    def test_2_defect_orb_and_radiate_fidelity(self):
        """
        Assertion 2:
        1. Radiate (unupgraded, +2 stars gained this turn) deals exactly 6 damage (3 * 2).
        2. Defect with 1 Lightning Orb (evoke 8) playing single Dualcast against 30 HP enemy:
           solve_lethal_knapsack reports tot_dmg=16 and is_lethal=False (30 - 16 = 14 HP remaining, NOT 32 damage overkill).
        """
        # Part 1: Radiate native STS2 damage formula: 3 per star unupgraded, 4 upgraded
        radiate_card = {
            "id": "RADIATE",
            "name": "Radiate",
            "type": "Attack",
            "cost": "1",
            "is_upgraded": False,
            "description": "Deal 3 damage for each Star gained this turn.",
        }
        radiate_dmg = estimate_card_damage(
            radiate_card,
            stars_gained_this_turn=2,
            include_orb_damage=True,
        )
        self.assertEqual(radiate_dmg, 6, f"Radiate unupgraded with 2 stars should deal 6 dmg, got {radiate_dmg}")

        # Part 2: Dualcast single-counting
        dualcast_card = {
            "id": "DUALCAST",
            "name": "Dualcast",
            "type": "Skill",
            "cost": "1",
            "can_play": True,
            "description": "Evoke your next Orb twice.",
        }
        player = {
            "hp": 50,
            "max_hp": 70,
            "block": 0,
            "status": [],
            "relics": [],
            "orb_slots": 3,
        }
        enemy = {
            "entity_id": "enemy_1",
            "id": "SEAPUNK",
            "name": "Seapunk",
            "hp": 30,
            "max_hp": 30,
            "block": 0,
            "status": [],
        }
        orbs = [{"id": "Lightning", "name": "Lightning", "evoke_val": 8, "passive_val": 3}]

        is_lethal, best_card, tot_dmg, spent_e, atk_hits = solve_lethal_knapsack(
            hand=[dualcast_card],
            energy=3,
            stars=0,
            alive_enemies=[enemy],
            enemy=enemy,
            player=player,
            orbs=orbs,
        )

        self.assertFalse(is_lethal, "Dualcast (16 dmg) on 30 HP enemy must not report lethal!")
        self.assertEqual(
            tot_dmg,
            16,
            f"Dualcast should deal 16 damage (8 * 2), got {tot_dmg}. (Double counted if 32)",
        )

    def test_3_act_boss_wiring_navigation_to_cards(self):
        """
        Assertion 3:
        Calling navigation.handle_map with boss.id = 'SOUL_FYSH_BOSS':
        Directly calling cards.evaluate_card(Prepared) without manually editing run_history
        yields a score +14.0 points higher than without the boss.
        """
        prep_card = {
            "id": "PREPARED",
            "name": "Prepared",
            "type": "Skill",
            "cost": "0",
            "description": "Draw 1 card. Discard 1 card.",
        }

        # Baseline score without act boss
        reset_run_history()
        run_history["character"] = "Silent"
        run_history["floor"] = 6
        score_without_boss = evaluate_card(prep_card)

        # State map with Soul Fysh boss
        state_map = {
            "map": {
                "boss": {"id": "SOUL_FYSH_BOSS", "name": "Soul Fysh"},
                "nodes": [],
                "next_options": [{"col": 0, "row": 0, "symbol": "M"}],
            },
            "player": {"hp": 60, "max_hp": 70, "gold": 100, "character": "Silent"},
        }

        with patch("sts2_auto.navigation.api_post", return_value={"status": "ok"}):
            handle_map(state_map)

        self.assertEqual(run_history.get("act_boss"), "SOUL_FYSH_BOSS")

        score_with_boss = evaluate_card(prep_card)
        delta = score_with_boss - score_without_boss
        self.assertAlmostEqual(
            delta,
            14.0,
            places=1,
            msg=f"Prepared against Soul Fysh should gain +14.0 score, got delta={delta}",
        )

    def test_4_status_damage_dynamic_purging(self):
        """
        Assertion 4:
        Passed hand_status_dmg=5 (simulating outer call) and hand contains [Toxic, Prepared].
        When Prepared is played and discards Toxic, Beam Search evaluates est_unblocked == 0
        (Toxic is purged, and hand_status_dmg is not statically double-counted).
        """
        toxic_card = {
            "id": "TOXIC",
            "name": "Toxic",
            "type": "Status",
            "cost": "unplayable",
            "can_play": False,
            "description": "At the end of your turn, take 5 damage.",
        }
        prep_card = {
            "id": "PREPARED",
            "name": "Prepared",
            "type": "Skill",
            "cost": "0",
            "can_play": True,
            "description": "Draw 1 card. Discard 1 card.",
        }
        hand = [toxic_card, prep_card]
        player = {
            "hp": 50,
            "max_hp": 70,
            "block": 0,
            "status": [],
            "relics": [],
        }
        enemy = {
            "entity_id": "enemy_1",
            "id": "SLIME",
            "name": "Slime",
            "hp": 40,
            "max_hp": 40,
            "block": 0,
            "status": [],
            "intent": "Defend",
        }
        enemy_threats = {"enemy_1": 0}

        card, target, score, trace, est_unblocked = beam_search_best_turn_action(
            hand=hand,
            energy=3,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats=enemy_threats,
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=5,
        )

        self.assertEqual(
            est_unblocked,
            0,
            f"Playing Prepared purges Toxic, so est_unblocked should be 0, got {est_unblocked}.",
        )

    def test_5_waterlogged_scriptorium_multi_target_enchant(self):
        """
        Assertion 5:
        Waterlogged Scriptorium picks Prickly Sponge (target_count=2):
        During 1st and 2nd card selection calls, pending_enchant_type remains 'STEADY'.
        Only after confirmation does pending_enchant_type reset to None.
        """
        posted = []

        def mock_post(payload):
            posted.append(payload)
            return {"status": "ok"}

        deck = [
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1"},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1"},
            {"id": "IRON_WAVE", "name": "Iron Wave", "type": "Attack", "cost": "1"},
        ]

        state_event = {
            "event": {
                "event_id": "WATERLOGGED_SCRIPTORIUM",
                "id": "WATERLOGGED_SCRIPTORIUM",
                "name": "Waterlogged Scriptorium",
                "options": [
                    {"index": 0, "title": "Bloody Ink", "description": "+6 Max HP.", "is_locked": False},
                    {"index": 1, "title": "Prickly Sponge", "description": "Pay 99 Gold. Steady 2 cards.", "is_locked": False},
                ],
            },
            "deck": deck,
            "player": {"hp": 60, "max_hp": 80, "gold": 250, "relics": [], "deck": deck, "character": "Ironclad"},
        }

        with patch("sts2_auto.events.api_post", side_effect=mock_post):
            handle_event(state_event)

        # Assertion: Prickly Sponge picked, pending_enchant_type is STEADY
        self.assertEqual(run_history.get("pending_enchant_type"), "STEADY")

        # Step 1: Select 1st card
        state_select_1 = {
            "screen_type": "enchant",
            "card_select": {
                "prompt": "Choose 2 cards to enchant with Steady",
                "target_count": 2,
                "selected_indices": [],
                "cards": [
                    {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1"},
                    {"index": 1, "id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1"},
                    {"index": 2, "id": "IRON_WAVE", "name": "Iron Wave", "type": "Attack", "cost": "1"},
                ],
            },
            "deck": deck,
            "player": state_event["player"],
        }

        with patch("sts2_auto.events.api_post", side_effect=mock_post):
            handle_card_select(state_select_1)

        # After 1st selection, pending_enchant_type MUST STILL BE 'STEADY'
        self.assertEqual(
            run_history.get("pending_enchant_type"),
            "STEADY",
            "pending_enchant_type was prematurely cleared after 1st card selection!",
        )

        # Step 2: Select 2nd card and confirm
        state_select_2 = {
            "screen_type": "enchant",
            "card_select": {
                "prompt": "Choose 2 cards to enchant with Steady",
                "target_count": 2,
                "selected_indices": [0],
                "cards": [
                    {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1"},
                    {"index": 1, "id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1"},
                    {"index": 2, "id": "IRON_WAVE", "name": "Iron Wave", "type": "Attack", "cost": "1"},
                ],
                "can_confirm": True,
            },
            "deck": deck,
            "player": state_event["player"],
        }

        with patch("sts2_auto.events.api_post", side_effect=mock_post):
            handle_card_select(state_select_2)

        # After confirmation, pending_enchant_type resets to None
        self.assertIsNone(
            run_history.get("pending_enchant_type"),
            "pending_enchant_type should reset to None after final confirmation.",
        )

    def test_6_nunchaku_counter_simulation(self):
        """
        Assertion 6:
        Nunchaku initial counter=9, energy=1. Hand contains 2x 1-cost Attacks.
        Playing the 1st Attack triggers Nunchaku ((9 + 1) % 10 == 0), refunding 1 Energy,
        allowing the 2nd Attack to be planned in the same turn.
        """
        strike_1 = {
            "id": "STRIKE_A",
            "name": "Strike",
            "type": "Attack",
            "cost": "1",
            "can_play": True,
            "description": "Deal 6 damage.",
        }
        strike_2 = {
            "id": "STRIKE_B",
            "name": "Strike",
            "type": "Attack",
            "cost": "1",
            "can_play": True,
            "description": "Deal 6 damage.",
        }
        player = {
            "hp": 50,
            "max_hp": 70,
            "block": 0,
            "status": [],
            "relics": [{"id": "NUNCHAKU", "counter": 9}],
        }
        enemy = {
            "entity_id": "enemy_1",
            "id": "SLIME",
            "name": "Slime",
            "hp": 50,
            "max_hp": 50,
            "block": 0,
            "status": [],
            "intent": "Defend",
        }
        enemy_threats = {"enemy_1": 0}

        card, target, score, trace, est_unblocked = beam_search_best_turn_action(
            hand=[strike_1, strike_2],
            energy=1,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats=enemy_threats,
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )

        # With 1 energy and no Nunchaku, trace would have length 1.
        # With Nunchaku counter=9 -> 10 refunding 1 energy, both strikes are played!
        self.assertEqual(
            len(trace),
            2,
            f"Expected trace of length 2 (both attacks played via Nunchaku energy refund), got {trace}",
        )


class TestFix01PythonCompatibilityAndSafety(unittest.TestCase):
    def test_typing_hints_no_name_error(self):
        import typing
        from sts2_auto.core import combat_engine, event_engine
        hints_combat = typing.get_type_hints(combat_engine._parse_attack_intent_label)
        self.assertIn("return", hints_combat)
        hints_event = typing.get_type_hints(event_engine._slim_ooc_cards)
        self.assertIn("return", hints_event)

    def test_full_codebase_ast_typing_scanner(self):
        import ast
        import os
        import re
        from sts2_auto.config import PROJECT_DIR, PACKAGE_DIR

        typing_symbols = {"Tuple", "List", "Dict", "Optional", "Union", "Set", "Callable", "Any"}
        py_files = []
        for root, _, files in os.walk(PACKAGE_DIR):
            for f in files:
                if f.endswith(".py"):
                    py_files.append(os.path.join(root, f))
        py_files.append(os.path.join(PROJECT_DIR, "autoplay.py"))

        typing_pattern = re.compile(r'\b(Tuple|List|Dict|Optional|Union|Set|Callable|Any)\b')
        import_from_re = re.compile(r'from\s+typing\s+import\s+(?:\(([^)]+)\)|([^\n]+))')

        for fpath in py_files:
            with open(fpath, "r", encoding="utf-8") as fp:
                code = fp.read()
            if not any(sym in code for sym in typing_symbols):
                continue

            fast_imported = set()
            for g1, g2 in import_from_re.findall(code):
                raw = g1 or g2
                for item in raw.split(","):
                    t = item.strip().split()
                    if t and t[0] != "as":
                        fast_imported.add(t[0])
            if "import typing" in code:
                fast_imported.add("typing")

            needs_ast = False
            for line in code.splitlines():
                if line.strip().startswith("#"):
                    continue
                for sym in typing_pattern.findall(line):
                    if sym not in fast_imported:
                        needs_ast = True
                        break
                if needs_ast:
                    break
            if not needs_ast:
                continue

            tree = ast.parse(code, filename=fpath)

            imported = set()
            for stmt in tree.body:
                if isinstance(stmt, ast.ImportFrom) and stmt.module == "typing":
                    for alias in stmt.names:
                        imported.add(alias.name)
                elif isinstance(stmt, ast.Import):
                    for alias in stmt.names:
                        if alias.name == "typing":
                            imported.add("typing")

            tc = self

            class FastTypingVisitor(ast.NodeVisitor):
                def visit_FunctionDef(self, node):
                    for a in node.args.args + node.args.kwonlyargs:
                        if a.annotation:
                            for sub in ast.walk(a.annotation):
                                if isinstance(sub, ast.Name) and sub.id in typing_symbols:
                                    tc.assertIn(
                                        sub.id,
                                        imported,
                                        f"{fpath}:{node.lineno} arg {a.arg} uses {sub.id} without importing from typing",
                                    )
                    if node.returns:
                        for sub in ast.walk(node.returns):
                            if isinstance(sub, ast.Name) and sub.id in typing_symbols:
                                tc.assertIn(
                                    sub.id,
                                    imported,
                                    f"{fpath}:{node.lineno} return annotation uses {sub.id} without importing from typing",
                                )
                    for stmt in node.body:
                        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.AnnAssign)):
                            self.visit(stmt)

                visit_AsyncFunctionDef = visit_FunctionDef

                def visit_ClassDef(self, node):
                    for stmt in node.body:
                        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.AnnAssign)):
                            self.visit(stmt)

                def visit_AnnAssign(self, node):
                    if node.annotation:
                        for sub in ast.walk(node.annotation):
                            if isinstance(sub, ast.Name) and sub.id in typing_symbols:
                                tc.assertIn(
                                    sub.id,
                                    imported,
                                    f"{fpath}:{node.lineno} variable annotation uses {sub.id} without importing from typing",
                                )

            FastTypingVisitor().visit(tree)

    def test_fool_profile_normalized_and_max_hp(self):
        from sts2_auto.profiles import get_profile, FoolProfile
        prof1 = get_profile("The Fool")
        self.assertIsInstance(prof1, FoolProfile)
        self.assertEqual(prof1.max_hp, 77)

        prof2 = get_profile("愚者")
        self.assertIsInstance(prof2, FoolProfile)
        self.assertEqual(prof2.max_hp, 77)

        prof3 = get_profile("CHARACTER.FOOL")
        self.assertIsInstance(prof3, FoolProfile)

        prof_ironclad = get_profile("The Ironclad")
        self.assertEqual(prof_ironclad.name, "IRONCLAD")

    def test_session_cache_none_values_safety(self):
        from sts2_auto.core.session_cache import compute_combat_state_bucket
        # Test explicit None for hp, max_hp, energy
        player = {"hp": None, "max_hp": None, "energy": None, "draw_pile": None}
        bucket = compute_combat_state_bucket(player=player, alive_enemies=[])
        self.assertIsInstance(bucket, str)

    def test_adaptive_advisory_empty_act_safety(self):
        from sts2_auto.adaptive import get_actuarial_advisory
        adv1 = get_actuarial_advisory({"act": ""})
        self.assertEqual(adv1["act"], 1)
        adv2 = get_actuarial_advisory({"act": "Act 2"})
        self.assertEqual(adv2["act"], 2)

    def test_context_compiler_fake_merchant_none_safety(self):
        from sts2_auto.core.context_compiler import compile_shop_manifest
        manifest = compile_shop_manifest({"fake_merchant": None, "shop": None})
        self.assertIn("gold", manifest)

    def test_state_run_recap_empty_or_none_players(self):
        from sts2_auto.state import _extract_telemetry_from_run_file
        run_file_data = {
            "players": [],
            "map_point_history": [[{"player_stats": [], "rooms": []}]],
            "killed_by_event": None,
            "killed_by_encounter": None,
        }
        res = _extract_telemetry_from_run_file(run_file_data)
        self.assertIn("seed", res)


class TestFix02TestIsolationAndTelemetry(unittest.TestCase):
    def test_get_wiki_card_network_error_no_permanent_none_cache(self):
        import urllib.error
        from sts2_auto.state import get_wiki_card, WIKI_CARD_CACHE
        # Clear cache for this key
        WIKI_CARD_CACHE.pop("NET_ERR_CARD", None)
        with patch.dict(os.environ, {"STS2_ALLOW_HTTP": "1"}), \
             patch("urllib.request.urlopen", side_effect=urllib.error.URLError("Connection refused")):
            res = get_wiki_card("NET_ERR_CARD")
            self.assertIsNone(res)
            # Must NOT write permanent None to cache on network error
            self.assertNotIn("NET_ERR_CARD", WIKI_CARD_CACHE)

    def test_get_latest_run_data_strict_seed_matching(self):
        import json, tempfile
        from sts2_auto.state import get_latest_run_data
        with tempfile.TemporaryDirectory() as tmpdir:
            hist_dir = os.path.join(tmpdir, "history")
            os.makedirs(hist_dir)
            f1 = os.path.join(hist_dir, "run1.run")
            with open(f1, "w", encoding="utf-8") as fp:
                json.dump({"seed": "SEED_A", "build_id": "v0.113.1"}, fp)

            with patch("sts2_auto.state.STEAM_HISTORY_BASE", tmpdir), \
                 patch.dict(os.environ, {"STS2_ALLOW_STEAM_DISK": "1"}):
                # When looking for SEED_B, it must return None rather than falling back to SEED_A
                match_none = get_latest_run_data(expected_seed="SEED_B")
                self.assertIsNone(match_none)
                # When looking for SEED_A, it returns SEED_A
                match_a = get_latest_run_data(expected_seed="SEED_A")
                self.assertIsNotNone(match_a)
                self.assertEqual(match_a.get("seed"), "SEED_A")

    def test_recap_and_run_identified_include_model_version(self):
        from sts2_auto.state import write_run_recap, run_history
        import tempfile, io
        with tempfile.TemporaryDirectory() as tmpdir:
            buf = io.StringIO()
            with patch("sts2_auto.state._LOG_STREAM", buf):
                write_run_recap(
                    is_win=True,
                    recap_dir=tmpdir,
                    model_version="Claude Sonnet 4.6",
                    sleep_delay=0.0,
                )
            log_out = buf.getvalue()
            self.assertIn("[Model: Claude Sonnet 4.6]", log_out)

    def test_get_wiki_card_empty_cname_and_cid_does_not_false_match(self):
        import json
        from sts2_auto.state import get_wiki_card, WIKI_CARD_CACHE
        from unittest.mock import MagicMock
        WIKI_CARD_CACHE.pop("CARD_ID_ONLY", None)
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "results": [
                {"id": "OTHER_CARD", "name": "", "description": "No name card"},
                {"id": "CARD_ID_ONLY", "name": "Card Id Only", "description": "Correct card"},
            ]
        }).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        with patch.dict(os.environ, {"STS2_ALLOW_HTTP": "1"}), \
             patch("urllib.request.urlopen", return_value=mock_resp):
            res = get_wiki_card("CARD_ID_ONLY", cname="")
            self.assertIsNotNone(res)
            self.assertEqual(res.get("id"), "CARD_ID_ONLY")

    def test_tenth_run_closeout_and_evolution_logs_land_in_batch_log(self):
        import tempfile
        from unittest.mock import patch
        from sts2_auto.state import write_run_recap, run_history, reset_run_history

        reset_run_history()
        run_history["character"] = "FOOL"
        run_history["seed"] = "TEST_BATCH_10TH"
        run_history["act"] = 3
        run_history["floor"] = 45
        run_history["model_version"] = "TestModel-v1"

        with tempfile.TemporaryDirectory() as tmpdir:
            recap_dir = os.path.join(tmpdir, "recap")
            log_dir = os.path.join(tmpdir, "logs")
            os.makedirs(recap_dir, exist_ok=True)
            os.makedirs(log_dir, exist_ok=True)

            # Pre-populate recap_dir with 9 runs for batch 1
            recap_file = os.path.join(recap_dir, "recap_batch_1.md")
            with open(recap_file, "w", encoding="utf-8") as f:
                f.write("# Recap\n\n")
                for i in range(1, 10):
                    f.write(f"### 对局 {i} (FOOL / SEED_{i})\n- **对局模式**：STANDARD\n- **对局结果**：胜利\n---\n")

            with patch.dict(os.environ, {"STS2_ALLOW_TEST_LOG_FILES": "1"}), \
                 patch("sts2_auto.state.RECAP_DIR", recap_dir), \
                 patch("sts2_auto.state.LOG_DIR", log_dir), \
                 patch("sts2_auto.state._DEFAULT_LOG_DIR", ""), \
                 patch("sts2_auto.state.evolve_macro_strategy_on_batch_complete", return_value=(True, "Evolution applied")):
                write_run_recap(is_win=True, recap_dir=recap_dir, allow_adaptive_save=True, sleep_delay=0.0)

            batch_1_log = os.path.join(log_dir, "log_batch_1.log")
            self.assertTrue(os.path.exists(batch_1_log), "log_batch_1.log should exist")
            with open(batch_1_log, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertIn("Victory recap written to", content)
            self.assertIn("macro evolution completed: Evolution applied", content)


class TestFix03SubstringCollisionsAndFormulas(unittest.TestCase):
    def test_status_curse_no_substring_false_positives(self):
        from sts2_auto.config import is_status_or_curse_id
        from sts2_auto.core.draft_engine import (
            is_card_upgradable,
            evaluate_card,
            evaluate_enchant_target_gain,
        )

        # High value non-status/curse cards that contain substrings: "GREED", "BURN", "VOID"
        test_cards = [
            {"id": "HAND_OF_GREED", "name": "Hand of Greed", "type": "Attack", "cost": "2"},
            {"id": "BURNING_PACT", "name": "Burning Pact", "type": "Skill", "cost": "1"},
            {"id": "VOID_FORM", "name": "Void Form", "type": "Power", "cost": "3"},
            {"id": "CALL_OF_THE_VOID", "name": "Call of the Void", "type": "Skill", "cost": "1"},
        ]

        for card in test_cards:
            cid = card["id"]
            ctype = card["type"]
            self.assertFalse(is_status_or_curse_id(cid, ctype), f"{cid} must not be flagged as status/curse")
            self.assertFalse(is_status_or_curse_id(card), f"{cid} dict must not be flagged as status/curse")
            self.assertTrue(is_card_upgradable(card), f"{cid} must be upgradable")
            eval_score = evaluate_card(card, deck=[], character="IRONCLAD")
            self.assertGreater(eval_score, 0, f"{cid} evaluate_card score must be > 0 (was {eval_score})")
            enchant_score = evaluate_enchant_target_gain(card, "STEADY", deck=[], character="IRONCLAD")
            self.assertNotEqual(enchant_score, -1000.0, f"{cid} must not be rejected from enchantment with -1000")

        # Genuine statuses and curses must be correctly recognized
        real_curses = ["BURN", "VOID", "WOUND", "ASCENDERS_BANE", "REGRET", "SLIMED"]
        for cid in real_curses:
            self.assertTrue(is_status_or_curse_id(cid), f"{cid} must be recognized as status/curse")
            self.assertTrue(is_status_or_curse_id({"id": cid, "type": "Status"}), f"{cid} dict must be recognized")

    def test_star_not_matching_start(self):
        from sts2_auto.core.draft_engine import evaluate_card, analyze_deck_archetype
        from sts2_auto.profiles.regent import RegentProfile

        # Powers on other characters with "At the start of your turn, gain ..."
        demon_form = {
            "id": "DEMON_FORM",
            "name": "Demon Form",
            "type": "Power",
            "cost": "3",
            "description": "At the start of your turn, gain 3 Strength.",
        }
        score = evaluate_card(demon_form, deck=[], character="IRONCLAD")
        self.assertGreater(score, 0, f"Demon Form must not be penalized -500 (got {score})")

        berserk = {
            "id": "BERSERK",
            "name": "Berserk",
            "type": "Power",
            "cost": "0",
            "description": "Gain 2 Vulnerable. At the start of your turn, gain 1 Energy.",
        }
        b_score = evaluate_card(berserk, deck=[], character="IRONCLAD")
        self.assertGreater(b_score, 0, f"Berserk must not be penalized -500 (got {b_score})")

        biased_cog = {
            "id": "BIASED_COGNITION",
            "name": "Biased Cognition",
            "type": "Power",
            "cost": "1",
            "description": "Gain 5 Focus. At the start of your turn, lose 1 Focus.",
        }
        # In Defect, it should evaluate normally
        bc_score = evaluate_card(biased_cog, deck=[], character="DEFECT")
        self.assertGreater(bc_score, 0, f"Biased Cognition must not be penalized -500 on Defect (got {bc_score})")

        # analyze_deck_archetype must NOT count demon form as a star generator
        arch = analyze_deck_archetype([demon_form], character="IRONCLAD")
        self.assertEqual(arch.get("star_generators", 0), 0, "Demon Form must not increment star_generators")

        # RegentProfile.score_card_residual must not award star bonus for "start of your turn"
        regent_prof = RegentProfile()
        regent_res = regent_prof.score_card_residual(demon_form, {}, {})
        self.assertEqual(regent_res, 0.0, f"Demon Form residual on Regent must be 0, got {regent_res}")

    def test_turn_prompt_transform_detection(self):
        from sts2_auto.core.event_engine import _is_turn_transform_prompt

        # Combat retrieval prompts must NOT match transform
        self.assertFalse(_is_turn_transform_prompt("Choose a card to return to your hand."))
        self.assertFalse(_is_turn_transform_prompt("Return a card from your discard pile to your hand."))
        self.assertFalse(_is_turn_transform_prompt("Play a card for free this turn."))
        self.assertFalse(_is_turn_transform_prompt("Choose a card to play twice this turn."))
        self.assertFalse(_is_turn_transform_prompt("Deal 5 damage at the end of your turn."))

        # Legitimate transform prompts MUST match
        self.assertTrue(_is_turn_transform_prompt("Turn a card into an Apparition."))
        self.assertTrue(_is_turn_transform_prompt("Turn 1 Strike into a Bite."))
        self.assertTrue(_is_turn_transform_prompt("Turn all Strikes into Bites."))
        self.assertTrue(_is_turn_transform_prompt("Turn your card into gold."))

    def test_slippery_bridge_prefers_longest_matching_card(self):
        from sts2_auto.core.event_engine import handle_event

        deck = [
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"},
            {"id": "POMMEL_STRIKE", "name": "Pommel Strike", "type": "Attack", "description": "Deal 9 damage. Draw 1 card."},
        ]
        options = [
            {
                "index": 0,
                "title": "Overcome",
                "description": "Lose Pommel Strike. Gain a Relic.",
            },
            {
                "index": 1,
                "title": "Turn Back",
                "description": "Leave without penalty.",
            },
        ]
        state = {
            "event": {
                "id": "SLIPPERY_BRIDGE",
                "options": options,
            },
            "deck": deck,
            "player": {"hp": 60, "max_hp": 80, "character": "IRONCLAD"},
        }
        posted = []
        handle_event(state, api_post_fn=lambda p: posted.append(p), yield_for_agent=False)
        self.assertTrue(len(posted) > 0, "Event choice should have been posted")
        self.assertEqual(posted[0].get("option_index", posted[0].get("index")), 1, "Should choose Turn Back (index 1), not Overcome")

    def test_combat_card_select_does_not_modify_tracked_deck(self):
        from sts2_auto.core.event_engine import handle_card_select
        from sts2_auto.state import run_history, reset_run_history

        reset_run_history()
        run_history["tracked_deck"] = [
            {"id": "STRIKE_IRONCLAD", "name": "Strike"},
            {"id": "DEFEND_IRONCLAD", "name": "Defend"},
            {"id": "BASH", "name": "Bash"},
        ]
        deck_len_before = len(run_history["tracked_deck"])
        state = {
            "screen_type": "card_select",
            "in_combat": True,
            "combat_state": {"round": 2},
            "card_select": {
                "prompt": "Choose a card from your discard pile to return to your hand.",
                "cards": [
                    {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "cost": 1},
                ],
                "can_confirm": True,
                "is_up_to": True,
                "selected_indices": [],
            },
            "player": {"character": "IRONCLAD", "hp": 50, "max_hp": 80},
        }
        posted = []
        handle_card_select(state, api_post_fn=lambda p: posted.append(p))
        self.assertEqual(len(run_history["tracked_deck"]), deck_len_before, "In-combat card return must not remove card from tracked_deck")

    def test_enchantment_bonus_not_double_counted(self):
        from sts2_auto.core.draft_engine import evaluate_card
        base_card = {
            "id": "IRON_WAVE",
            "name": "Iron Wave",
            "type": "Attack",
            "cost": "1",
            "description": "Deal 5 damage. Gain 5 Block.",
        }
        ench_card = dict(base_card)
        ench_card["enchantment"] = "SLITHER"
        sc_base = evaluate_card(base_card, character="IRONCLAD")
        sc_ench = evaluate_card(ench_card, character="IRONCLAD")
        # SLITHER enchantment adds exactly 14.0 bonus once, not twice (+28.0)
        self.assertAlmostEqual(sc_ench - sc_base, 14.0, delta=1.0)

    def test_necro_soul_synergy_cross_class_unlock(self):
        from sts2_auto.core.draft_engine import evaluate_card
        soul_card = {
            "id": "SOUL_STORM",
            "name": "Soul Storm",
            "type": "Skill",
            "cost": "1",
            "description": "For each Soul, deal 5 damage.",
        }
        # Without NECRO_SOUL or NECRO_MINION synergy: hard gated to -500.0
        sc_no_syn = evaluate_card(soul_card, character="IRONCLAD", deck=[])
        self.assertEqual(sc_no_syn, -500.0)

        # With NECRO_SOUL synergy present in deck/relics: unlocked (not -500.0)
        sc_with_syn = evaluate_card(soul_card, character="IRONCLAD", deck=[{"id": "SOUL_VESSEL", "name": "Soul Vessel", "description": "Gain 1 Soul."}])
        self.assertGreater(sc_with_syn, 0.0)

    def test_damage_formula_single_hit_aoe_and_osty(self):
        from sts2_auto.core.draft_engine import evaluate_card_dynamic_semantics
        from unittest.mock import patch

        # 1-hit attack: damage 6, hits 1
        atomic_1hit = {"damage": 6, "hits": 1}
        card_1hit = {"id": "TEST_ATK1", "type": "Attack", "cost": "1", "description": "Deal 6 damage."}
        with patch("sts2_auto.core.draft_engine.sieve_card_text", return_value={"atomic": atomic_1hit}):
            score_1hit = evaluate_card_dynamic_semantics(card_1hit)

        # 2-hit attack: damage 6, hits 2
        atomic_2hit = {"damage": 6, "hits": 2}
        card_2hit = {"id": "TEST_ATK2", "type": "Attack", "cost": "1", "description": "Deal 6 damage twice."}
        with patch("sts2_auto.core.draft_engine.sieve_card_text", return_value={"atomic": atomic_2hit}):
            score_2hit = evaluate_card_dynamic_semantics(card_2hit)

        self.assertGreater(score_2hit, score_1hit, "2-hit attack must score higher than 1-hit attack of same base damage")

        # AoE attack with is_aoe
        atomic_aoe = {"damage": 6, "hits": 1, "is_aoe": True}
        card_aoe = {"id": "TEST_AOE", "type": "Attack", "cost": "1", "description": "Deal 6 damage to all enemies."}
        with patch("sts2_auto.core.draft_engine.sieve_card_text", return_value={"atomic": atomic_aoe}):
            score_aoe = evaluate_card_dynamic_semantics(card_aoe)
        self.assertGreater(score_aoe, score_1hit, "AoE attack must score higher than single target attack")

        # Osty damage
        atomic_osty = {"damage": 0, "hits": 1, "osty_damage": 8}
        card_osty = {"id": "TEST_OSTY", "type": "Attack", "cost": "1", "description": "Osty deals 8 damage."}
        with patch("sts2_auto.core.draft_engine.sieve_card_text", return_value={"atomic": atomic_osty}):
            score_osty = evaluate_card_dynamic_semantics(card_osty)
        self.assertGreater(score_osty, 42.0, "Osty damage must add to attack score")

    def test_semantic_leap_summary_string_handling(self):
        from sts2_auto.core.draft_engine import evaluate_card_upgrade
        from unittest.mock import patch

        card = {
            "id": "TEST_LEAP",
            "name": "Test Leap",
            "type": "Skill",
            "cost": "1",
            "is_upgraded": False,
        }
        sdiff_with_str = {
            "has_semantic_leap": True,
            "leap_summary": "Upgraded to affect all cards",
            "atomic_diffs": {},
        }
        mock_wiki = {
            "base": {"description": "Upgrade a card."},
            "upgraded": {"description": "Upgrade all cards."},
        }
        with patch("sts2_auto.core.draft_engine.get_wiki_card", return_value=mock_wiki), \
             patch("sts2_auto.core.draft_engine.diff_card_upgrade", return_value=sdiff_with_str):
            score = evaluate_card_upgrade(card)
            # 60.0 leap bonus for 'all cards' plus base
            self.assertGreater(score, 60.0, f"Leap summary string must grant 'all cards' bonus (got {score})")

    def test_cross_class_synergy_not_blocked_when_synergy_present(self):
        from sts2_auto.core.draft_engine import evaluate_card

        # Non-Regent character (IRONCLAD) with REGENT_STAR_GEN synergy in deck
        deck_with_star_gen = [
            {"id": "VENERATE", "name": "Venerate", "type": "Skill", "cost": "1", "description": "Gain 2 Stars."},
            {"id": "HIDDEN_CACHE", "name": "Hidden Cache", "type": "Skill", "cost": "1", "description": "Gain 4 Stars."},
        ]
        # Cross-class card that spends/costs stars
        star_card = {
            "id": "ASTRAL_PULSE",
            "name": "Astral Pulse",
            "type": "Attack",
            "cost": "1",
            "star_cost": "2",
            "description": "Spend 2 Stars. Deal 14 damage.",
        }
        score = evaluate_card(star_card, deck=deck_with_star_gen, character="IRONCLAD")
        self.assertGreater(score, 0, f"Star card must NOT be blocked at -500 when deck has REGENT_STAR_GEN (got {score})")


class TestFix04InjectionRoutingAndSessionCache(unittest.TestCase):
    def test_injection_routing_anti_hijacking_out_of_combat(self):
        import tempfile
        from sts2_auto.core.session_cache import SessionCache
        import autoplay

        with tempfile.TemporaryDirectory() as tmpdir:
            cpath = os.path.join(tmpdir, "cache.json")
            cache = SessionCache(cpath)

            # Scenario 1: Fake merchant out-of-combat yield
            last_yield_merchant = {
                "yield_type": "OUT_OF_COMBAT_DECISION",
                "screen_type": "fake_merchant",
                "state_context": {"screen_type": "fake_merchant"},
            }
            # Injecting use_potion for merchant must NOT be hijacked to POTION_STOP_LOSS
            res1 = autoplay.normalize_and_apply_injection(
                {"action": "use_potion", "slot": 0},
                session_cache=cache,
                last_yield=last_yield_merchant,
            )
            self.assertEqual(res1["applied_type"], "OUT_OF_COMBAT_DECISION")
            self.assertEqual(res1["decision_key"], "fake_merchant")
            # Must NOT write to potion::active
            self.assertIsNone(cache.get_combat_decision("potion", "active"))
            # Must be retrievable via get_combat_decision("fake_merchant", "active")
            self.assertIsNotNone(cache.get_combat_decision("fake_merchant", "active"))

            # Scenario 2: Rest site campfire smithing
            last_yield_rest = {
                "yield_type": "OUT_OF_COMBAT_DECISION",
                "screen_type": "rest_site",
                "state_context": {"screen_type": "rest_site"},
            }
            # Injecting smith with card_id must NOT be hijacked to COMBAT_JIT_PRICING
            res2 = autoplay.normalize_and_apply_injection(
                {"decision": "smith", "card_id": "BASH"},
                session_cache=cache,
                last_yield=last_yield_rest,
            )
            self.assertEqual(res2["applied_type"], "OUT_OF_COMBAT_DECISION")
            self.assertEqual(res2["decision_key"], "rest_site")

    def test_scalar_shadowing_prevention(self):
        import tempfile
        from sts2_auto.core.session_cache import SessionCache

        with tempfile.TemporaryDirectory() as tmpdir:
            cpath = os.path.join(tmpdir, "cache.json")
            cache = SessionCache(cpath)

            # First set static scalar for STRIKE
            cache.set_combat_scalar("STRIKE", "Deal 6 damage.", {"scale": 1.0}, context_sensitive=False)
            val1 = cache.get_combat_scalar("STRIKE", "Deal 6 damage.")
            self.assertEqual(val1, {"scale": 1.0})

            # Now set context-sensitive scalar for STRIKE in LETHAL bucket
            # It must clear the conflicting static scalar so it isn't shadowed!
            cache.set_combat_scalar("STRIKE", "Deal 6 damage.", {"scale": 2.5}, context_sensitive=True, state_bucket="LETHAL")
            val_ctx = cache.get_combat_scalar("STRIKE", "Deal 6 damage.", state_bucket="LETHAL")
            self.assertEqual(val_ctx, {"scale": 2.5})
            # Without state bucket, the old static scalar is gone (returns None)
            val_none = cache.get_combat_scalar("STRIKE", "Deal 6 damage.", state_bucket=None)
            self.assertIsNone(val_none)

    def test_act_transition_real_object_and_recent_journal(self):
        import tempfile
        from sts2_auto.state import reset_run_history, run_history
        from sts2_auto.core.session_cache import SessionCache
        import autoplay

        reset_run_history()
        run_history["decision_journal"] = [f"Decision {i}" for i in range(10)]
        run_history["act"] = 2
        run_history["last_acknowledged_act"] = 1

        with tempfile.TemporaryDirectory() as tmpdir:
            cpath = os.path.join(tmpdir, "cache.json")
            cache = SessionCache(cpath)
            state = {
                "state_type": "map",
                "run": {"act": 2, "floor": 18, "seed": "TRANS_SEED"},
                "player": {"character": "IRONCLAD", "hp": 65, "max_hp": 80, "gold": 120},
            }
            # Archive digest
            d = autoplay._archive_act_digest(1, state)
            self.assertIn(d, run_history["act_digests"])

            # Injected ack with act_note
            cache.set_combat_decision("act_transition", "to_2", {"decision": "ack", "act_note": "Save gold for shop"})
            outcome = autoplay.dispatch_state(
                state,
                session_cache=cache,
                yield_for_agent=True,
                api_post_fn=lambda p: None,
            )
            # Must update the real object in run_history["act_digests"]
            matched = next(x for x in run_history["act_digests"] if x.get("act") == 1)
            self.assertEqual(matched.get("agent_note"), "Save gold for shop")

            # Check that build_act_handoff_summary includes Recent:
            summary = autoplay.build_act_handoff_summary(state=state, session_cache=cache, to_act=2)
            self.assertIn("Recent:", summary)

            # Act handoff file write guards: production (is_mock=False) writes default cache,
            # while test environment (is_mock=True) guards default cache but allows isolated temp cache.
            import types
            from sts2_auto.core import session_cache as _sc_mod
            default_cache_stub = types.SimpleNamespace(cache_path=_sc_mod.DEFAULT_SESSION_CACHE_PATH)
            self.assertTrue(autoplay._should_write_handoff_file(default_cache_stub, is_mock=False))
            self.assertFalse(autoplay._should_write_handoff_file(default_cache_stub, is_mock=True))
            self.assertTrue(autoplay._should_write_handoff_file(cache, is_mock=True))

    def test_seed_switch_preserves_config(self):
        import tempfile
        from sts2_auto.state import reset_run_history, run_history
        from sts2_auto.core.session_cache import SessionCache
        import autoplay

        reset_run_history()
        run_history["model_version"] = "Gemini 3.8 Flash"
        run_history["autonomy_mode"] = "full_auto"
        run_history["combat_mode"] = "smart"
        run_history["game_mode"] = "standard"
        run_history["target_game_mode"] = "standard"
        run_history["target_character"] = "FOOL"
        run_history["target_ascension"] = 10
        run_history["setup_confirmed"] = True
        run_history["seed"] = "OLD_SEED_1"
        run_history["picked_cards"] = [{"id": "STRIKE"}]
        run_history["last_alive_hp"] = 45

        with tempfile.TemporaryDirectory() as tmpdir:
            cpath = os.path.join(tmpdir, "cache.json")
            cache = SessionCache(cpath, seed="OLD_SEED_1")

            new_state = {
                "state_type": "event",
                "run": {"seed": "NEW_SEED_2", "act": 1, "floor": 1, "ascension": 10},
                "player": {"character": "FOOL", "hp": 77, "max_hp": 77},
            }
            autoplay.sync_run_history_from_state(new_state, session_cache=cache)

            # Assert new seed synced
            self.assertEqual(run_history["seed"], "NEW_SEED_2")
            self.assertEqual(cache.run_seed, "NEW_SEED_2")

            # Assert configs preserved
            self.assertEqual(run_history["model_version"], "Gemini 3.8 Flash")
            self.assertEqual(run_history["autonomy_mode"], "full_auto")
            self.assertEqual(run_history["combat_mode"], "smart")
            self.assertEqual(run_history["game_mode"], "standard")
            self.assertEqual(run_history["target_game_mode"], "standard")
            self.assertEqual(run_history["target_character"], "FOOL")
            self.assertEqual(run_history["target_ascension"], 10)
            self.assertTrue(run_history["setup_confirmed"])

            # Assert run-specific cards cleared and old run last_alive_hp (45) replaced by new state (77)
            self.assertEqual(len(run_history["picked_cards"]), 0)
            self.assertEqual(run_history.get("last_alive_hp"), 77)

            # Assert reset_run_history(preserve_config=True) completely wipes last_alive_hp
            reset_run_history(preserve_config=True)
            self.assertIsNone(run_history.get("last_alive_hp"))

    def test_cold_cli_args_not_overwritten_by_stale_cache(self):
        import tempfile
        from sts2_auto.state import reset_run_history, run_history
        from sts2_auto.core.session_cache import SessionCache
        import autoplay

        with tempfile.TemporaryDirectory() as tmpdir:
            cpath = os.path.join(tmpdir, "cache.json")
            cache = SessionCache(cpath, seed="SEED_STALE")
            cache.save_run_state({
                "model_version": "stale-model-v0",
                "game_mode": "seeded",
                "autonomy_mode": "coach",
                "setup_confirmed": False,
            })

            # Cold process initializes CLI args
            reset_run_history()
            run_history["model_version"] = "cli-model-v2"
            run_history["game_mode"] = "standard"
            run_history["setup_confirmed"] = True

            autoplay._restore_if_cold_process(cache)

            self.assertEqual(run_history["model_version"], "cli-model-v2", "CLI model must not be overwritten by stale cache")
            self.assertEqual(run_history["game_mode"], "standard", "CLI game mode must not be overwritten by stale cache")
            self.assertTrue(run_history["setup_confirmed"])

    def test_load_shared_knowledge_corrupt_file_protection(self):
        import tempfile
        from sts2_auto import adaptive

        with tempfile.TemporaryDirectory() as tmpdir:
            bad_file = os.path.join(tmpdir, "shared_knowledge.json")
            with open(bad_file, "w", encoding="utf-8") as fp:
                fp.write("CORRUPTED_NOT_JSON {{{")

            with patch("sts2_auto.adaptive.SHARED_KNOWLEDGE_PATH", bad_file):
                data = adaptive.load_shared_knowledge(force_reload=True)
                self.assertTrue(data.get("_unwritable"))
                # save_shared_knowledge must refuse to overwrite the bad file with empty content
                adaptive.save_shared_knowledge(data)
                with open(bad_file, "r", encoding="utf-8") as fp:
                    content = fp.read()
                self.assertIn("CORRUPTED_NOT_JSON", content)


class TestFix05LiveBlockEotAutoBlockAndSelfDamagePruning(unittest.TestCase):
    """
    FIX-05 Regression Tests:
    1. Separation of live_block and dynamic EOT auto-block (Plating/Frost/Cloak Clasp/Orichalcum).
    2. Mid-turn instant resolution of Thorns and Galvanic against live_block + lethal pruning.
    3. Entrench doubles only live_block, not future EOT auto-block.
    4. Relic block (Ornamental Fan) disables Orichalcum without double counting.
    5. Removal of hardcoded <= 12 HP self-damage pruning (Offering/Hemokinesis allowed at 14 HP).
    """

    def setUp(self):
        from sts2_auto.state import reset_run_history
        reset_run_history()

    def test_plating_cannot_absorb_midturn_thorns_lethal(self):
        """0 live block + 6 Plating at 6 HP must not treat Thorns 6 as survivable."""
        from sts2_auto.core.combat_engine import beam_search_best_turn_action

        player = {
            "hp": 6,
            "max_hp": 80,
            "block": 0,
            "powers": [{"id": "PLATING", "amount": 6}],
            "relics": [],
        }
        enemy = {
            "id": "twig_slime",
            "name": "Twig Slime",
            "hp": 25,
            "max_hp": 25,
            "block": 0,
            "powers": [{"id": "THORNS", "amount": 6}],
            "intents": [{"type": "SingleAttack", "damage": 5, "label": "5"}],
        }
        bludgeon = {
            "id": "BLUDGEON",
            "name": "Bludgeon",
            "type": "Attack",
            "cost": "3",
            "description": "Deal 32 damage.",
            "can_play": True,
        }
        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[bludgeon],
            energy=3,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"twig_slime": 5},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=6, # includes plating
            hand_status_dmg=0,
        )
        # Bludgeon attacks Thorns 6 with 0 live block -> 6 unblocked damage -> 6 HP - 6 = 0 (Lethal!)
        # The branch must be pruned, so best_card cannot be Bludgeon (or trace must be empty / not suicidal)
        self.assertNotEqual(trace, ["Bludgeon->Twig Slime"], "Suicidal Bludgeon into Thorns 6 was not pruned despite 0 live block!")

    def test_defend_before_bludgeon_vs_thorns(self):
        """With 6 HP and 0 block against Thorns 6, player MUST play Defend first to survive."""
        from sts2_auto.core.combat_engine import beam_search_best_turn_action

        player = {
            "hp": 6,
            "max_hp": 80,
            "block": 0,
            "powers": [],
            "relics": [],
        }
        enemy = {
            "id": "twig_slime",
            "name": "Twig Slime",
            "hp": 25,
            "max_hp": 25,
            "block": 0,
            "powers": [{"id": "THORNS", "amount": 6}],
            "intents": [{"type": "SingleAttack", "damage": 0, "label": "Buff"}],
        }
        defend = {
            "id": "DEFEND_IRONCLAD",
            "name": "Defend",
            "type": "Skill",
            "cost": "1",
            "description": "Gain 5 Block.",
            "can_play": True,
        }
        bludgeon = {
            "id": "BLUDGEON",
            "name": "Bludgeon",
            "type": "Attack",
            "cost": "3",
            "description": "Deal 32 damage.",
            "can_play": True,
        }
        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[bludgeon, defend],
            energy=4,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"twig_slime": 0},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        # Sequence [Bludgeon, Defend] dies on Bludgeon (6 HP - 6 thorns = 0 HP)
        # Sequence [Defend, Bludgeon] survives: Defend gives 5 block, Bludgeon takes 6 thorns -> 1 HP loss -> 5 HP remain.
        self.assertEqual(best_card.get("id"), "DEFEND_IRONCLAD", f"Expected Defend first, got {best_card.get('id')}")
        self.assertEqual(len(trace), 2)
        self.assertEqual(trace[0], "Defend")
        self.assertTrue(trace[1].startswith("Bludgeon"))

    def test_entrench_doubles_only_live_block_not_future_plating(self):
        """Entrench must double only real live block, not future EOT Plating."""
        from sts2_auto.core.combat_engine import beam_search_best_turn_action, estimate_card_block

        entrench = {
            "id": "ENTRENCH",
            "name": "Entrench",
            "type": "Skill",
            "cost": "1",
            "description": "Double your Block.",
            "can_play": True,
        }
        # Direct formula test: 0 live block -> 0 gain. 8 live block -> 8 gain.
        self.assertEqual(estimate_card_block(entrench, current_player_block=0), 0)
        self.assertEqual(estimate_card_block(entrench, current_player_block=8), 8)

        # Beam search test: 8 live block + 6 plating vs 25 incoming threat.
        # Entrench doubles 8 to 16 live block. + 6 plating at EOT = 22 total.
        # Unblocked damage is max(0, 25 - 22) = 3 (proves plating was not doubled to 12).
        player = {
            "hp": 60,
            "max_hp": 80,
            "block": 8,
            "powers": [{"id": "PLATING", "amount": 6}],
            "relics": [],
        }
        enemy = {
            "id": "louse_progenitor",
            "name": "Louse Progenitor",
            "hp": 50,
            "max_hp": 50,
            "block": 0,
            "powers": [],
            "intents": [{"type": "SingleAttack", "damage": 25, "label": "25"}],
        }
        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[entrench],
            energy=1,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"louse_progenitor": 25},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=14,
            hand_status_dmg=0,
        )
        self.assertEqual(trace, ["Entrench"])
        self.assertEqual(unblk, 3, f"Expected 3 unblocked with 8 live block doubled to 16 + 6 plating vs 25 threat, got {unblk}")

        # Sub-case: 0 live block + 6 plating vs 10 incoming threat -> unblk == 4 (10 - 6 = 4)
        player_0 = {
            "hp": 60,
            "max_hp": 80,
            "block": 0,
            "powers": [{"id": "PLATING", "amount": 6}],
            "relics": [],
        }
        enemy_0 = {
            "id": "louse_progenitor",
            "name": "Louse Progenitor",
            "hp": 50,
            "max_hp": 50,
            "block": 0,
            "powers": [],
            "intents": [{"type": "SingleAttack", "damage": 10, "label": "10"}],
        }
        _, _, _, _, unblk_0 = beam_search_best_turn_action(
            hand=[entrench],
            energy=1,
            stars=0,
            player=player_0,
            alive_enemies=[enemy_0],
            enemy_threats={"louse_progenitor": 10},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=6,
            hand_status_dmg=0,
        )
        self.assertEqual(unblk_0, 4, f"Expected 4 unblocked with 0 live block doubled to 0 + 6 plating vs 10 threat, got {unblk_0}")

    def test_orichalcum_and_ornamental_fan_do_not_double_count(self):
        """Triggering Ornamental Fan (+4 block) disables Orichalcum (does not yield 4+6=10)."""
        from sts2_auto.core.combat_engine import beam_search_best_turn_action, compute_sim_eot_auto_block

        player = {
            "hp": 50,
            "max_hp": 80,
            "block": 0,
            "powers": [],
            "relics": [{"id": "ORICHALCUM"}, {"id": "ORNAMENTAL_FAN"}],
        }
        # Unit check on EOT helper:
        sim_idle = {"block": 0, "orichalcum_active": True, "remaining": (), "orbs": []}
        self.assertEqual(compute_sim_eot_auto_block(sim_idle, player), 6)
        sim_fan = {"block": 4, "orichalcum_active": False, "remaining": (), "orbs": []}
        self.assertEqual(compute_sim_eot_auto_block(sim_fan, player), 0)

        # Beam search check: with threat 8, 3 strikes trigger Fan (+4 block).
        # Orichalcum is disabled because live block > 0, so unblocked = 8 - 4 = 4.
        enemy = {
            "id": "tunneler",
            "name": "Tunneler",
            "hp": 50,
            "max_hp": 50,
            "block": 0,
            "powers": [],
            "intents": [{"type": "SingleAttack", "damage": 8, "label": "8"}],
        }
        strike = {
            "id": "STRIKE_IRONCLAD",
            "name": "Strike",
            "type": "Attack",
            "cost": "1",
            "description": "Deal 12 damage.",
            "can_play": True,
        }
        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[strike, dict(strike), dict(strike)],
            energy=3,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"tunneler": 8},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=6,
            hand_status_dmg=0,
        )
        self.assertEqual(len(trace), 3)
        self.assertEqual(unblk, 4, f"Expected 4 unblocked with 4 fan block vs 8 threat (Orichalcum disabled), got {unblk}")

    def test_galvanic_lethal_pruning_with_plating(self):
        """0 live block + 6 Plating at 6 HP against Galvanic 6 self-damage must be pruned as lethal."""
        from sts2_auto.core.combat_engine import beam_search_best_turn_action

        player = {
            "hp": 6,
            "max_hp": 80,
            "block": 0,
            "powers": [{"id": "PLATING", "amount": 6}],
            "relics": [],
        }
        enemy = {
            "id": "fogmog",
            "name": "Fogmog",
            "hp": 10,
            "max_hp": 30,
            "block": 0,
            "powers": [{"id": "GALVANIC", "amount": 6}],
            "intents": [{"type": "SingleAttack", "damage": 0, "label": "Buff"}],
        }
        power_card = {
            "id": "INFLAME",
            "name": "Inflame",
            "type": "Power",
            "cost": "1",
            "description": "Gain 2 Strength.",
            "can_play": True,
        }
        # Hand has only Inflame: playing Inflame against Galvanic 6 enemy takes 6 unblocked damage immediately!
        # With 6 HP and 0 live block (Plating only triggers at EOT), player dies on card play.
        # Beam search must prune Inflame and return None (or not play it).
        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[power_card],
            energy=1,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"fogmog": 0},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=6,
            hand_status_dmg=0,
        )
        self.assertIsNone(best_card, "Suicidal Galvanic power play at 6 HP with 0 live block must be pruned")

    def test_hemokinesis_allowed_at_14_hp(self):
        """Player at 14 HP can play Hemokinesis (loses 2 HP -> 12 HP) to lethal the enemy."""
        from sts2_auto.core.combat_engine import beam_search_best_turn_action

        player = {
            "hp": 14,
            "max_hp": 80,
            "block": 0,
            "powers": [],
            "relics": [],
        }
        enemy = {
            "id": "fogmog",
            "name": "Fogmog",
            "hp": 15,
            "max_hp": 40,
            "block": 0,
            "powers": [],
            "intents": [{"type": "SingleAttack", "damage": 12, "label": "12"}],
        }
        hemo = {
            "id": "HEMOKINESIS",
            "name": "Hemokinesis",
            "type": "Attack",
            "cost": "1",
            "description": "Lose 2 HP. Deal 15 damage.",
            "can_play": True,
        }
        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[hemo],
            energy=2,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"fogmog": 12},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        # In old code: 14 - 2 <= 12 -> Hemokinesis was pruned!
        # In fixed code: 14 - 2 = 12 > 0 -> Hemokinesis is played and kills enemy, eliminating 12 incoming threat!
        self.assertEqual(best_card.get("id"), "HEMOKINESIS", f"Hemokinesis should be played at 14 HP, got {best_card}")
        self.assertTrue(trace[0].startswith("Hemokinesis"))


class TestFix06CombatEngineLethalAndEotPrecision(unittest.TestCase):
    def test_dynamic_orb_eot_damage_after_dualcast(self):
        """1 Lightning orb + Dualcast against 19 HP enemy: no ghost passive damage after evoke."""
        from sts2_auto.core.combat_engine import beam_search_best_turn_action

        player = {
            "hp": 50,
            "max_hp": 80,
            "block": 0,
            "orbs": [{"id": "Lightning", "name": "Lightning", "passive_val": 3, "evoke_val": 8}],
            "powers": [],
            "relics": [],
        }
        enemy = {
            "id": "test_subject",
            "name": "Test Subject",
            "hp": 19,
            "max_hp": 50,
            "block": 0,
            "powers": [],
            "intents": [{"type": "SingleAttack", "damage": 10, "label": "10"}],
        }
        dualcast = {
            "id": "DUALCAST",
            "name": "Dualcast",
            "type": "Skill",
            "cost": "1",
            "description": "Evoke your rightmost Orb twice.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }
        # Dualcast deals 16 damage (8 * 2). Enemy has 3 HP left.
        # With dynamic EOT damage, orbs are empty -> 0 passive damage dealt.
        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[dualcast],
            energy=2,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"test_subject": 10},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
            orbs=player["orbs"],
        )
        # Enemy is NOT dead pre-attack because 19 - 16 = 3 > 0, so incoming threat (10) remains unblocked!
        self.assertEqual(unblk, 10, f"Enemy should survive with 3 HP and deal 10 unblocked dmg, got unblk={unblk}")

    def test_player_eot_hazard_sequencing_prevents_suicide_win(self):
        """Player at 5 HP holding Beckon (lose 6 HP at EOT) dies before enemy 20 Doom triggers."""
        from sts2_auto.core.combat_engine import beam_search_best_turn_action

        player = {
            "hp": 5,
            "max_hp": 80,
            "block": 0,
            "powers": [],
            "relics": [],
        }
        enemy = {
            "id": "spiny_toad",
            "name": "Spiny Toad",
            "hp": 10,
            "max_hp": 30,
            "block": 0,
            "powers": [{"id": "DOOM", "amount": 20}],
            "intents": [{"type": "SingleAttack", "damage": 0, "label": "0"}],
        }
        beckon = {
            "id": "BECKON",
            "name": "Beckon",
            "type": "Curse",
            "cost": "Unplayable",
            "description": "At the end of your turn, lose 6 HP.",
            "can_play": False,
        }
        defend = {
            "id": "DEFEND",
            "name": "Defend",
            "type": "Skill",
            "cost": "1",
            "description": "Gain 5 Block.",
            "can_play": True,
        }
        out_details = {}
        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[defend, beckon],
            energy=3,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"spiny_toad": 0},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=6,
            _out_details=out_details,
        )
        # Player has 5 HP and takes 6 HP loss at player EOT before enemy Doom executes.
        # unblk must be >= 6 (fatal), and has_guaranteed_lethal must be False.
        self.assertGreaterEqual(unblk, 6)
        self.assertFalse(out_details.get("has_guaranteed_lethal", False))

    def test_test_subject_boss_respawn_does_not_flag_guaranteed_lethal(self):
        """Test Subject has ADAPTABLE: does_enemy_respawn_on_death returns True, no instant win."""
        from sts2_auto.core import monster_engine

        test_subject = {
            "id": "TEST_SUBJECT",
            "name": "Test Subject",
            "hp": 10,
            "powers": [{"id": "ADAPTABLE", "amount": 1}],
        }
        self.assertTrue(monster_engine.does_enemy_respawn_on_death(test_subject))

    def test_knapsack_hemokinesis_suicide_pruned(self):
        """Knapsack lethal solver skips Hemokinesis when player HP <= 2."""
        from sts2_auto.core.combat_engine import solve_lethal_knapsack

        player = {
            "hp": 2,
            "max_hp": 80,
            "block": 0,
            "powers": [],
            "relics": [],
        }
        enemy = {
            "id": "living_fog",
            "name": "Living Fog",
            "hp": 10,
            "block": 0,
            "powers": [],
        }
        hemo = {
            "id": "HEMOKINESIS",
            "name": "Hemokinesis",
            "type": "Attack",
            "cost": "1",
            "description": "Lose 2 HP. Deal 15 damage.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }
        is_lethal, first_card, tot_dmg, spent_e, atk_hits = solve_lethal_knapsack(
            hand=[hemo],
            energy=2,
            stars=0,
            enemy=enemy,
            player=player,
        )
        self.assertFalse(is_lethal, "Suicidal Hemokinesis (2 HP loss at 2 HP) must not be flagged as lethal")

    def test_knapsack_end_of_days_non_sticky_doom(self):
        """End of Days non-sticky doom: [End of Days, Bludgeon] on 60 HP / 30 Doom is not lethal, reverse is."""
        from sts2_auto.core.combat_engine import solve_lethal_knapsack

        player = {
            "hp": 50,
            "max_hp": 80,
            "block": 0,
            "powers": [],
            "relics": [],
        }
        enemy = {
            "id": "waterfall_giant",
            "name": "Waterfall Giant",
            "hp": 60,
            "block": 0,
            "powers": [{"id": "DOOM", "amount": 30}],
        }
        eod = {
            "id": "END_OF_DAYS",
            "name": "End of Days",
            "type": "Skill",
            "cost": "1",
            "description": "Trigger Doom immediately.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }
        bludgeon = {
            "id": "BLUDGEON",
            "name": "Bludgeon",
            "type": "Attack",
            "cost": "3",
            "description": "Deal 32 damage.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }
        # With 4 energy:
        # If order is Bludgeon (deals 32, enemy HP 28 <= 30 Doom) -> End of Days (triggers Doom immediately) -> lethal!
        is_lethal_rev, first_card_rev, _, _, _ = solve_lethal_knapsack(
            hand=[bludgeon, eod],
            energy=4,
            stars=0,
            enemy=enemy,
            player=player,
            allow_post_attack_doom=False,
        )
        self.assertTrue(is_lethal_rev, "Bludgeon followed by End of Days should be lethal")
        self.assertEqual(first_card_rev.get("id"), "BLUDGEON")

        # If candidates only contain [eod, bludgeon] with 3 energy (can only play one):
        # Neither can kill alone!
        is_lethal_single, _, _, _, _ = solve_lethal_knapsack(
            hand=[eod, bludgeon],
            energy=3,
            stars=0,
            enemy=enemy,
            player=player,
            allow_post_attack_doom=False,
        )
        self.assertFalse(is_lethal_single, "Neither alone can kill 60 HP enemy")


class TestFix07MultiEnemyAndFormulaPrecision(unittest.TestCase):
    """Regression tests for FIX-07: multi-enemy beam search, card formulas, and potion guards."""

    def test_status_getters_signed_and_prefix_collision(self):
        from sts2_auto.core.combat_engine import (
            get_player_status_amount,
            get_enemy_status_amount,
        )

        player = {
            "powers": [
                {"id": "STRENGTH", "amount": -2},
                {"id": "LOSE_STRENGTH", "amount": 4},
                {"id": "DEXTERITY", "amount": -1},
                {"id": "LOSE_DEXTERITY", "amount": 2},
                {"id": "FOCUS", "amount": -3},
            ]
        }
        enemy = {
            "powers": [
                {"id": "STRENGTH", "amount": -4},
                {"id": "TEMPORARY_STRENGTH", "amount": 6},
                {"id": "FOCUS", "amount": -1},
            ]
        }

        self.assertEqual(get_player_status_amount(player, "STRENGTH"), -2)
        self.assertEqual(get_player_status_amount(player, "DEXTERITY"), -1)
        self.assertEqual(get_player_status_amount(player, "FOCUS"), -3)
        self.assertEqual(get_enemy_status_amount(enemy, "STRENGTH"), -4)
        self.assertEqual(get_enemy_status_amount(enemy, "FOCUS"), -1)

    def test_enemy_is_attacking_all_sts2_intent_types(self):
        from sts2_auto.core.combat_engine import enemy_is_attacking

        self.assertTrue(enemy_is_attacking({"intents": [{"type": "SingleAttack", "label": "12"}]}))
        self.assertTrue(enemy_is_attacking({"intents": [{"type": "MultiAttack", "label": "3x4"}]}))
        self.assertTrue(enemy_is_attacking({"intents": [{"type": "DeathBlow", "label": "99"}]}))
        self.assertTrue(enemy_is_attacking({"intents": [{"type": "Attack", "label": "7"}]}))
        self.assertFalse(enemy_is_attacking({"intents": [{"type": "Defend"}]}))
        self.assertFalse(enemy_is_attacking({"intents": [{"type": "Buff"}]}))

    def test_song_path_and_violent_chord_tutor(self):
        from sts2_auto.core.combat_engine import _evaluate_tutor_candidates

        # CHO melody triggers Song Path (gives block); WAH triggers Violent Chord (deals damage)
        draw_pile = [
            {"id": "CHO_CARD", "name": "Cho Card", "type": "Skill", "cost": 1, "description": "Melody: CHO.", "tags": ["CHO"], "can_play": True},
            {"id": "WAH_CARD", "name": "Wah Card", "type": "Attack", "cost": 1, "description": "Melody: WAH.", "tags": ["WAH"], "can_play": True},
        ]
        enemy_atk = {"id": "e1", "hp": 20, "block": 0, "intent_damage": 10, "intent_is_attack": True}
        sim_ctx_sp = {"energy": 2, "stars": 0, "melodies": frozenset(), "motif_amt": 0, "enemies": [enemy_atk]}
        sim_ctx_vc = {"energy": 2, "stars": 0, "melodies": frozenset(), "motif_amt": 0, "enemies": [enemy_atk]}
        player_sp = {"hp": 50, "max_hp": 80, "block": 0, "powers": [{"id": "SONG_PATH", "amount": 8}]}
        player_vc = {"hp": 50, "max_hp": 80, "block": 0, "powers": [{"id": "VIOLENT_CHORD", "amount": 5}]}
        alive_enemies = [enemy_atk]

        # Under Song Path (def deficit = 10), CHO card should score high
        _, sc_sp_cho, best_sp = _evaluate_tutor_candidates("Any", [draw_pile[0]], sim_ctx_sp, player_sp, alive_enemies)
        # Under Violent Chord, WAH card should score high
        _, sc_vc_wah, best_vc = _evaluate_tutor_candidates("Any", [draw_pile[1]], sim_ctx_vc, player_vc, alive_enemies)

        self.assertIsNotNone(best_sp)
        self.assertEqual(best_sp.get("id"), "CHO_CARD")
        self.assertIsNotNone(best_vc)
        self.assertEqual(best_vc.get("id"), "WAH_CARD")

    def test_estimate_card_block_rage_and_second_wind_return_zero(self):
        from sts2_auto.core.combat_engine import estimate_card_block

        rage = {"id": "RAGE", "type": "Skill", "description": "Whenever you play an Attack this turn, gain 3 Block."}
        second_wind = {"id": "SECOND_WIND", "type": "Skill", "description": "Exhaust all non-Attack cards in hand. Gain 5 Block for each."}

        self.assertEqual(estimate_card_block(rage), 0)
        self.assertEqual(estimate_card_block(second_wind), 0)

    def test_body_slam_and_times_up_damage(self):
        from sts2_auto.core.combat_engine import estimate_card_damage

        body_slam = {"id": "BODY_SLAM", "type": "Attack", "cost": "1", "description": "Deal damage equal to your current Block."}
        times_up = {"id": "TIMES_UP", "type": "Skill", "cost": "1", "description": "Deals damage equal to enemy's Doom. (Deals 0 damage)"}

        # Body slam with dynamic block 28
        dmg_bs = estimate_card_damage(body_slam, current_player_block=28)
        self.assertEqual(dmg_bs, 28)

        # Time's up with live enemy doom 22
        enemy = {"id": "boss", "doom": 22, "powers": [{"id": "DOOM", "amount": 22}]}
        dmg_tu = estimate_card_damage(times_up, enemy=enemy)
        self.assertEqual(dmg_tu, 22)

    def test_shiv_accuracy_no_double_counting(self):
        from sts2_auto.core.combat_engine import estimate_card_damage

        # In STS2, card in hand already has Accuracy formatted into description: "Deal 8 damage."
        shiv = {"id": "SHIV", "type": "Attack", "cost": "0", "description": "Deal 8 damage. Exhaust."}
        player = {"powers": [{"id": "ACCURACY", "amount": 4}]}

        # estimate_card_damage without explicit accuracy delta should return 8, NOT 8 + 4 = 12!
        dmg = estimate_card_damage(shiv, player=player)
        self.assertEqual(dmg, 8)

    def test_multihit_vulnerable_floor_per_hit(self):
        from sts2_auto.core.combat_engine import estimate_card_damage

        # Twin Strike: 5 damage, 2 times
        twin_strike = {"id": "TWIN_STRIKE", "type": "Attack", "cost": "1", "description": "Deal 5 damage 2 times."}
        enemy = {"id": "e", "powers": [{"id": "VULNERABLE", "amount": 1}]}

        # 5 * 1.5 = 7.5 -> 7 per hit * 2 = 14 (NOT int(10 * 1.5) = 15)
        dmg = estimate_card_damage(twin_strike, enemy=enemy, force_vulnerable=True)
        self.assertEqual(dmg, 14)

    def test_turbo_does_not_purge_bad_luck(self):
        from sts2_auto.core.combat_engine import beam_search_best_turn_action

        # Turbo puts a Void into your DISCARD PILE. It must not purge Bad Luck from hand!
        turbo = {"id": "TURBO", "name": "Turbo", "type": "Skill", "cost": "0", "description": "Gain [E] [E]. Add a Void into your discard pile.", "can_play": True}
        defend = {"id": "DEFEND_DEFECT", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block.", "can_play": True}
        bad_luck = {"id": "BAD_LUCK", "name": "Bad Luck", "type": "Curse", "cost": "unplayable", "can_play": False, "description": "At the end of your turn, lose 6 HP."}

        player = {"hp": 40, "max_hp": 75, "block": 0, "powers": [], "relics": []}
        enemy = {"id": "e1", "name": "Enemy", "hp": 50, "max_hp": 50, "block": 0, "intents": [{"type": "Attack", "label": "10"}]}

        card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[turbo, defend, bad_luck],
            energy=2,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"e1": 10},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=6,
        )
        # Even after playing Turbo and Defend, unblocked damage MUST still include the 6 HP loss from Bad Luck!
        self.assertGreaterEqual(unblk, 6, "Bad Luck must not be purged by Turbo's mention of 'discard pile'")

    def test_feeding_frenzy_grants_turn_strength(self):
        from sts2_auto.core.combat_engine import beam_search_best_turn_action

        frenzy = {"id": "FEEDING_FRENZY", "name": "Feeding Frenzy", "type": "Skill", "cost": "0", "description": "Gain 5 Strength this turn.", "can_play": True}
        strike = {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage.", "can_play": True}

        player = {"hp": 70, "max_hp": 80, "block": 0, "powers": [], "relics": []}
        # Enemy with 11 HP: base Strike (6 dmg) cannot kill; Feeding Frenzy (+5 Str) + Strike (11 dmg) kills!
        enemy = {"id": "e1", "name": "Enemy", "hp": 11, "max_hp": 11, "block": 0, "intents": []}

        card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[frenzy, strike],
            energy=2,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"e1": 0},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNotNone(card)
        self.assertEqual(card.get("id"), "FEEDING_FRENZY")
        self.assertIn("Strike", trace)

    def test_maul_bonus_chaining(self):
        from sts2_auto.core.combat_engine import beam_search_best_turn_action

        maul1 = {"id": "MAUL", "name": "Maul", "type": "Attack", "cost": "1", "description": "Deal 6 damage. Increase the damage of all Maul cards by 2 this combat.", "can_play": True}
        maul2 = {"id": "MAUL", "name": "Maul", "type": "Attack", "cost": "1", "description": "Deal 6 damage. Increase the damage of all Maul cards by 2 this combat.", "can_play": True}

        player = {"hp": 70, "max_hp": 80, "block": 0, "powers": [], "relics": []}
        # Enemy with 14 HP: 6 + 8 = 14 kills exactly if Maul bonus chains!
        enemy = {"id": "e1", "name": "Enemy", "hp": 14, "max_hp": 14, "block": 0, "intents": []}

        card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[maul1, maul2],
            energy=2,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"e1": 0},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNotNone(card)
        self.assertEqual(len(trace), 2, "Both Maul cards should be played to reach 14 damage")

    def test_second_wind_with_wounds_not_pruned(self):
        from sts2_auto.core.combat_engine import beam_search_best_turn_action

        second_wind = {"id": "SECOND_WIND", "name": "Second Wind", "type": "Skill", "cost": "1", "description": "Exhaust all non-Attack cards in hand. Gain 5 Block for each.", "can_play": True}
        wound1 = {"id": "WOUND", "name": "Wound", "type": "Status", "cost": "unplayable", "description": "Unplayable.", "can_play": False}
        wound2 = {"id": "WOUND", "name": "Wound", "type": "Status", "cost": "unplayable", "description": "Unplayable.", "can_play": False}

        player = {"hp": 30, "max_hp": 80, "block": 0, "powers": [], "relics": []}
        enemy = {"id": "e1", "name": "Enemy", "hp": 40, "max_hp": 40, "block": 0, "intents": [{"type": "Attack", "label": "10"}]}

        card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[second_wind, wound1, wound2],
            energy=2,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"e1": 10},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNotNone(card)
        self.assertEqual(card.get("id"), "SECOND_WIND")
        self.assertEqual(unblk, 0, "Second Wind exhausts 2 Wounds gaining 10 Block to fully block 10 incoming threat")

    def test_foul_potion_suicide_guard(self):
        from unittest.mock import patch
        from sts2_auto.core.combat_engine import handle_combat

        state = {
            "screen_type": "combat",
            "floor": 5,
            "act": 1,
            "player": {
                "hp": 10,
                "max_hp": 80,
                "block": 0,
                "energy": 3,
                "hand": [{"id": "DEFEND", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block.", "can_play": True}],
                "potions": [
                    {"id": "FOUL_POTION", "name": "Foul Potion", "can_use_in_combat": True, "slot": 0, "description": "Deal 20 damage. Lose 12 HP.", "target_type": "AnyEnemy"}
                ],
                "powers": [],
                "relics": [],
            },
            "enemies": [
                {"entity_id": "e1", "id": "e1", "name": "Enemy", "hp": 18, "max_hp": 25, "block": 0, "intents": [{"type": "Attack", "label": "5"}]}
            ],
        }

        api_calls = []
        def mock_api_post(payload):
            api_calls.append(payload)
            return {"status": "ok"}

        handle_combat(state, api_post_fn=mock_api_post)
        # Verify Foul Potion was NOT used (because 10 HP <= 12 HP self loss)
        used_potions = [call for call in api_calls if call.get("action") == "use_potion"]
        self.assertEqual(len(used_potions), 0, "Foul Potion at 10 HP must be blocked from suicide use")

    def test_proactive_s_tier_potion_locked_in_hallway(self):
        from unittest.mock import patch
        from sts2_auto.core.combat_engine import handle_combat

        state = {
            "screen_type": "combat",
            "floor": 2,
            "act": 1,
            "room_type": "monster",
            "player": {
                "hp": 75,
                "max_hp": 80,
                "block": 0,
                "energy": 3,
                "hand": [{"id": "STRIKE", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage.", "can_play": True}],
                "potions": [
                    {"id": "ENTROPIC_BREW", "name": "Entropic Brew", "can_use_in_combat": True, "slot": 0, "description": "Fill all potion slots with random potions.", "target_type": "None"},
                    {"id": "BLOCK_POTION", "name": "Block Potion", "can_use_in_combat": True, "slot": 1, "description": "Gain 12 Block.", "target_type": "None"},
                    {"id": "ATTACK_POTION", "name": "Attack Potion", "can_use_in_combat": True, "slot": 2, "description": "Add a random attack.", "target_type": "None"},
                ],
                "powers": [],
                "relics": [],
            },
            "enemies": [
                {"entity_id": "e1", "id": "e1", "name": "Louse Progenitor", "hp": 40, "max_hp": 40, "block": 0, "intents": [{"type": "Attack", "label": "7"}]}
            ],
        }

        api_calls = []
        def mock_api_post(payload):
            api_calls.append(payload)
            return {"status": "ok"}

        handle_combat(state, api_post_fn=mock_api_post)
        # Verify Entropic Brew (slot 0) was NOT proactively consumed
        used_potions = [call for call in api_calls if call.get("action") == "use_potion" and call.get("slot") == 0]
        self.assertEqual(len(used_potions), 0, "Entropic Brew (q=90) must not be blown on Round 1 of normal hallway combat")


class TestFix08CombatSequenceAndSievePrecision(unittest.TestCase):
    """Regression tests for FIX-08: turn planner guards, sieve precision, monster norm and artifact/enrage."""

    def test_multi_enemy_kill_retains_turn_plan_steps(self):
        import tempfile
        import os
        from sts2_auto.core.session_cache import SessionCache
        from sts2_auto.core.turn_planner import execute_turn_plan_step

        with tempfile.TemporaryDirectory() as td:
            session_cache = SessionCache(cache_path=os.path.join(td, "session_cache.json"))
            # Initial snapshot expected e1 and e2
            queue_obj = {
                "steps": [
                    {"action": "play_card", "card_id": "STRIKE", "target_id": "e2"},
                    {"action": "end_turn"},
                ],
                "source": "advisor",
                "round": 1,
                "expected_snapshot": {
                    "act": 1,
                    "floor": 1,
                    "round": 1,
                    "enc_sig": "e1:0|e2:15",
                    "alive_enemy_ids": ["e1", "e2"],
                    "draw_pile_len": 10,
                    "expected_hand_counts": {"STRIKE|0|": 1},
                    "attacks_played_this_turn": 0,
                },
            }
            session_cache.set_combat_decision("combat_turn_plan", "active", queue_obj)

            # State where e1 is already dead; only e2 remains alive
            state = {
                "run": {"act": 1, "floor": 1},
                "battle": {
                    "is_play_phase": True,
                    "in_card_play": False,
                    "round": 1,
                    "enemies": [
                        {"combat_id": "e1", "entity_id": "e1", "id": "e1", "hp": 0, "is_dead": True},
                        {"combat_id": "e2", "entity_id": "e2", "id": "e2", "hp": 15, "max_hp": 20, "block": 0},
                    ],
                },
                "player": {
                    "hp": 70,
                    "max_hp": 80,
                    "block": 0,
                    "energy": 3,
                    "stars": 0,
                    "hand": [
                        {"id": "STRIKE", "name": "Strike", "type": "Attack", "cost": "1", "can_play": True, "index": 0, "target_type": "AnyEnemy"}
                    ],
                    "draw_pile": [{} for _ in range(10)],
                },
            }

            api_calls = []
            def mock_api_post(payload):
                api_calls.append(payload)
                return {"status": "ok"}

            step_res = execute_turn_plan_step(state, api_post_fn=mock_api_post, session_cache=session_cache)
            self.assertEqual(step_res, {"kind": "STEP"})
            self.assertEqual(len(api_calls), 1)
            self.assertEqual(api_calls[0].get("action"), "play_card")
            self.assertEqual(api_calls[0].get("target"), "e2")

            # Verify next active plan in cache has 1 remaining step (end_turn)
            remaining = session_cache.get_combat_decision("combat_turn_plan", "active")
            self.assertIsNotNone(remaining)
            self.assertEqual(len(remaining.get("steps", [])), 1)
            self.assertEqual(remaining["steps"][0].get("action"), "end_turn")

    def test_turn_planner_x_cost_and_cost_mismatch(self):
        import tempfile
        import os
        from sts2_auto.core.session_cache import SessionCache
        from sts2_auto.core.turn_planner import execute_turn_plan_step

        with tempfile.TemporaryDirectory() as td:
            session_cache = SessionCache(cache_path=os.path.join(td, "session_cache.json"))
            # 1. Matching X cost card
            queue_x = {
                "steps": [
                    {"action": "play_card", "card_id": "WHIRLWIND", "current_cost": "X"},
                ],
                "source": "advisor",
                "round": 1,
            }
            session_cache.set_combat_decision("combat_turn_plan", "active", queue_x)

            state_x = {
                "battle": {
                    "is_play_phase": True,
                    "in_card_play": False,
                    "round": 1,
                    "enemies": [{"entity_id": "e1", "id": "e1", "hp": 20, "max_hp": 20, "block": 0}],
                },
                "player": {
                    "hp": 70,
                    "max_hp": 80,
                    "block": 0,
                    "energy": 2,
                    "stars": 0,
                    "hand": [
                        {"id": "WHIRLWIND", "name": "Whirlwind", "type": "Attack", "cost": "X", "can_play": True, "index": 0}
                    ],
                },
            }
            api_calls = []
            def mock_api_post(payload):
                api_calls.append(payload)
                return {"status": "ok"}

            res_x = execute_turn_plan_step(state_x, api_post_fn=mock_api_post, session_cache=session_cache)
            self.assertEqual(res_x, {"kind": "STEP"})
            self.assertEqual(len(api_calls), 1)
            self.assertEqual(api_calls[0].get("action"), "play_card")

            # 2. Cost mismatch: step expects cost 2, but hand has cost 1
            queue_mismatch = {
                "steps": [
                    {"action": "play_card", "card_id": "STRIKE", "current_cost": 2},
                ],
                "source": "advisor",
                "round": 1,
            }
            session_cache.set_combat_decision("combat_turn_plan", "active", queue_mismatch)
            state_mismatch = {
                "battle": {
                    "is_play_phase": True,
                    "in_card_play": False,
                    "round": 1,
                    "enemies": [{"entity_id": "e1", "id": "e1", "hp": 20, "max_hp": 20, "block": 0}],
                },
                "player": {
                    "hp": 70,
                    "max_hp": 80,
                    "block": 0,
                    "energy": 3,
                    "stars": 0,
                    "hand": [
                        {"id": "STRIKE", "name": "Strike", "type": "Attack", "cost": "1", "can_play": True, "index": 0}
                    ],
                },
            }
            res_mismatch = execute_turn_plan_step(state_mismatch, api_post_fn=mock_api_post, session_cache=session_cache)
            self.assertIsInstance(res_mismatch, dict)
            self.assertEqual(res_mismatch.get("status"), "YIELD_FOR_AGENT")
            self.assertEqual(res_mismatch.get("interrupt_reason"), "ACTION_OR_RESOURCE_MISMATCH")

    def test_turn_planner_guardrails(self):
        from sts2_auto.core.session_cache import SessionCache
        from sts2_auto.core.turn_planner import CombatSequenceExecutor, execute_turn_plan_step

        executor = CombatSequenceExecutor()
        player = {"hp": 50, "max_hp": 80, "relics": [{"id": "CHEMICAL_X"}], "hand": [{}, {}, {}, {}, {}]}

        # 1. Finisher hits
        finisher = {"id": "FINISHER", "description": "Deal 6 damage. (hits 3 times)"}
        hits_fin = executor._compute_card_hits(finisher, energy=2, player=player, attacks_played_this_turn=2)
        self.assertEqual(hits_fin, 3, "Finisher should use max(3, 2) = 3 without double-counting")

        # 2. Fiend Fire hits
        fiend_fire = {"id": "FIEND_FIRE", "description": "Exhaust your hand. Deal 7 damage for each."}
        hits_ff = executor._compute_card_hits(fiend_fire, energy=2, player=player)
        self.assertEqual(hits_ff, 4, "Fiend Fire hits should equal len(hand) - 1 = 4")

        # 3. Chemical X hits
        skewer = {"id": "SKEWER", "cost": "X", "description": "Deal 7 damage X times."}
        hits_chem = executor._compute_card_hits(skewer, energy=2, player=player)
        self.assertEqual(hits_chem, 4, "Chemical X should add +2 hits to X-cost attack (2 + 2 = 4)")

        # 4. Fisticuffs thorns guardrail (instant_blk = 0)
        import tempfile
        import os
        with tempfile.TemporaryDirectory() as td:
            session_cache = SessionCache(cache_path=os.path.join(td, "session_cache.json"))
            fisticuffs_card = {
                "id": "FISTICUFFS",
                "name": "Fisticuffs",
                "type": "Attack",
                "cost": "1",
                "description": "Deal 4 damage 4 times. Gain Block equal to unblocked damage dealt.",
                "can_play": True,
                "index": 0,
                "target_type": "AnyEnemy",
            }
            queue_fist = {
                "steps": [{"action": "play_card", "card_id": "FISTICUFFS", "target_id": "e1"}],
                "source": "advisor",
                "round": 1,
            }
            session_cache.set_combat_decision("combat_turn_plan", "active", queue_fist)
            # Enemy with 2 Thorns; 4 hits = 8 thorns dmg. Player HP is 5.
            state_fist = {
                "battle": {
                    "is_play_phase": True,
                    "in_card_play": False,
                    "round": 1,
                    "enemies": [
                        {"entity_id": "e1", "id": "e1", "hp": 50, "max_hp": 50, "block": 0, "powers": [{"id": "THORNS", "amount": 2}]}
                    ],
                },
                "player": {
                    "hp": 5,
                    "max_hp": 80,
                    "block": 0,
                    "energy": 2,
                    "stars": 0,
                    "hand": [fisticuffs_card],
                },
            }
            res_fist = execute_turn_plan_step(state_fist, api_post_fn=lambda p: {"status": "ok"}, session_cache=session_cache)
            self.assertIsInstance(res_fist, dict)
            self.assertEqual(res_fist.get("status"), "YIELD_FOR_AGENT")
            self.assertIn("FATAL_SELF_OR_THORNS_INTERCEPTED", str(res_fist.get("guardrail_warning")))

            # 5. Foul potion suicide guardrail (HP <= 12)
            queue_pot = {
                "steps": [{"action": "use_potion", "slot": "0", "target_id": "e1"}],
                "source": "advisor",
                "round": 1,
            }
            session_cache.set_combat_decision("combat_turn_plan", "active", queue_pot)
            state_pot = {
                "battle": {
                    "is_play_phase": True,
                    "in_card_play": False,
                    "round": 1,
                    "enemies": [{"entity_id": "e1", "id": "e1", "hp": 30, "max_hp": 30, "block": 0}],
                },
                "player": {
                    "hp": 10,
                    "max_hp": 80,
                    "potions": [
                        {"id": "FOUL_POTION", "name": "Foul Potion", "slot": 0, "can_use_in_combat": True, "target_type": "AnyEnemy"}
                    ],
                },
            }
            res_pot = execute_turn_plan_step(state_pot, api_post_fn=lambda p: {"status": "ok"}, session_cache=session_cache)
            self.assertIsInstance(res_pot, dict)
            self.assertEqual(res_pot.get("interrupt_reason"), "FATAL_SELF_HARM")

            # 6. Bounce does NOT set returns_self_to_hand (because of 'next turn')
            bounce_card = {
                "id": "BOUNCE",
                "name": "Bounce",
                "type": "Attack",
                "cost": "1",
                "description": "Deal 9 damage. Next turn, return this card to your hand.",
                "can_play": True,
                "index": 0,
                "target_type": "AnyEnemy",
            }
            queue_bounce = {
                "steps": [{"action": "play_card", "card_id": "BOUNCE", "target_id": "e1"}],
                "source": "advisor",
                "round": 1,
            }
            session_cache.set_combat_decision("combat_turn_plan", "active", queue_bounce)
            state_bounce = {
                "battle": {
                    "is_play_phase": True,
                    "in_card_play": False,
                    "round": 1,
                    "enemies": [{"entity_id": "e1", "id": "e1", "hp": 30, "max_hp": 30, "block": 0}],
                },
                "player": {
                    "hp": 50,
                    "max_hp": 80,
                    "energy": 2,
                    "stars": 0,
                    "hand": [bounce_card],
                },
            }
            execute_turn_plan_step(state_bounce, api_post_fn=lambda p: {"status": "ok"}, session_cache=session_cache)
            bounce_snap = session_cache.get_combat_decision("combat_turn_plan", "active")
            exp_h = bounce_snap.get("expected_snapshot", {}).get("expected_hand_counts", {})
            self.assertEqual(exp_h.get("BOUNCE|0|", 0), 0, "Bounce should be exhausted/discarded this turn, not retained in expected hand")

            # 7. Apotheosis does not upgrade curses/statuses
            apoth_card = {
                "id": "APOTHEOSIS",
                "name": "Apotheosis",
                "type": "Skill",
                "cost": "2",
                "description": "Upgrade all your cards for the rest of combat.",
                "can_play": True,
                "index": 0,
            }
            wound_card = {"id": "WOUND", "name": "Wound", "type": "Status", "cost": "-2", "can_play": False, "index": 1}
            strike_card = {"id": "STRIKE", "name": "Strike", "type": "Attack", "cost": "1", "can_play": True, "index": 2}
            queue_apoth = {
                "steps": [{"action": "play_card", "card_id": "APOTHEOSIS"}],
                "source": "advisor",
                "round": 1,
            }
            session_cache.set_combat_decision("combat_turn_plan", "active", queue_apoth)
            state_apoth = {
                "battle": {
                    "is_play_phase": True,
                    "in_card_play": False,
                    "round": 1,
                    "enemies": [{"entity_id": "e1", "id": "e1", "hp": 30, "max_hp": 30, "block": 0}],
                },
                "player": {
                    "hp": 50,
                    "max_hp": 80,
                    "energy": 3,
                    "stars": 0,
                    "hand": [apoth_card, wound_card, strike_card],
                },
            }
            execute_turn_plan_step(state_apoth, api_post_fn=lambda p: {"status": "ok"}, session_cache=session_cache)
            apoth_snap = session_cache.get_combat_decision("combat_turn_plan", "active")
            exp_h_apoth = apoth_snap.get("expected_snapshot", {}).get("expected_hand_counts", {})
            self.assertEqual(exp_h_apoth.get("WOUND|0|"), 1, "Status/Curse card must not be upgraded by Apotheosis")
            self.assertEqual(exp_h_apoth.get("STRIKE|1|"), 1, "Playable card must be upgraded to |1| by Apotheosis")

            # 8. Hidden Daggers allow_shiv_add
            daggers_card = {
                "id": "HIDDEN_DAGGERS",
                "name": "Hidden Daggers",
                "type": "Skill",
                "cost": "1",
                "description": "Add 2 Shivs to your hand.",
                "can_play": True,
                "is_upgraded": True,
                "index": 0,
            }
            queue_daggers = {
                "steps": [{"action": "play_card", "card_id": "HIDDEN_DAGGERS"}],
                "source": "advisor",
                "round": 1,
            }
            session_cache.set_combat_decision("combat_turn_plan", "active", queue_daggers)
            state_daggers = {
                "battle": {
                    "is_play_phase": True,
                    "in_card_play": False,
                    "round": 1,
                    "enemies": [{"entity_id": "e1", "id": "e1", "hp": 30, "max_hp": 30, "block": 0}],
                },
                "player": {
                    "hp": 50,
                    "max_hp": 80,
                    "energy": 2,
                    "stars": 0,
                    "hand": [daggers_card],
                },
            }
            execute_turn_plan_step(state_daggers, api_post_fn=lambda p: {"status": "ok"}, session_cache=session_cache)
            daggers_snap = session_cache.get_combat_decision("combat_turn_plan", "active")
            self.assertEqual(daggers_snap.get("expected_snapshot", {}).get("allow_shiv_add"), 2)

            # 9. End turn API error preserves plan
            queue_end = {
                "steps": [{"action": "end_turn"}],
                "source": "advisor",
                "round": 1,
            }
            session_cache.set_combat_decision("combat_turn_plan", "active", queue_end)
            state_end = {
                "battle": {
                    "is_play_phase": True,
                    "in_card_play": False,
                    "round": 1,
                    "enemies": [{"entity_id": "e1", "id": "e1", "hp": 30, "max_hp": 30, "block": 0}],
                },
                "player": {
                    "hp": 50,
                    "max_hp": 80,
                    "energy": 0,
                    "stars": 0,
                    "hand": [],
                },
            }
            res_end = execute_turn_plan_step(state_end, api_post_fn=lambda p: {"status": "error"}, session_cache=session_cache)
            self.assertEqual(res_end.get("status"), "YIELD_FOR_AGENT")
            self.assertEqual(res_end.get("interrupt_reason"), "ACTION_REJECTED")

    def test_semantic_sieve_precision(self):
        from sts2_auto.core.semantic_sieve import sieve_card_text, diff_card_upgrade, CONDITIONAL_PATTERNS

        # 1. Bracket block takes priority and does not double-count
        card_blk = {"id": "DEFEND", "description": "Gain 5 Block. (Gain 8 Block)"}
        sieve_blk = sieve_card_text(card_blk, in_combat=True)
        self.assertEqual(sieve_blk["atomic"]["block"], 8)

        # 2. ALL enemies lose HP is not self HP loss
        card_aoe_loss = {"id": "CLEANSE", "description": "ALL enemies lose 10 HP."}
        sieve_aoe = sieve_card_text(card_aoe_loss, in_combat=True)
        self.assertEqual(sieve_aoe["atomic"]["self_hp_loss"], 0)

        # 3. CONDITIONAL_PATTERNS word boundaries
        self.assertIsNone(CONDITIONAL_PATTERNS.search("motif played this combat"))
        self.assertIsNone(CONDITIONAL_PATTERNS.search("reaper scythe strikes"))
        self.assertIsNotNone(CONDITIONAL_PATTERNS.search("if the enemy is vulnerable"))

        # 4. diff_card_upgrade with stretch, evoke_all, and non-numeric X cost
        base_c = {"id": "TEST", "cost": "X", "description": "Gain 2 Stretch. Evoke your next Orb."}
        upg_c = {"id": "TEST", "cost": "X", "description": "Gain 4 Stretch. Evoke all Orbs."}
        diff = diff_card_upgrade(base_c, base_c, upg_c)
        self.assertEqual(diff["atomic_diffs"]["stretch"], 2)
        self.assertTrue(diff["has_semantic_leap"])
        self.assertIn("Evokes ALL orbs", diff["leap_summary"])
        self.assertEqual(diff["cost_diff"], 0)

    def test_monster_engine_norm_and_enrage_artifact(self):
        from sts2_auto.core import monster_engine
        from sts2_auto.core.combat_engine import solve_lethal_knapsack

        # 1. _norm and monster detectors
        hopper = {"entity_id": "thieving_hopper_1"}
        self.assertEqual(monster_engine._norm(hopper), "THIEVING_HOPPER_1")
        self.assertTrue(monster_engine.is_thieving_hopper(hopper))

        fog = {"id": "LIVING_FOG"}
        self.assertEqual(monster_engine._norm(fog), "LIVING_FOG")
        self.assertTrue(monster_engine.is_living_fog(fog))

        self.assertTrue(monster_engine.is_gas_bomb("gas-bomb-2"))

        # 2. Knowledge Demon boss draft bonus
        bonus = monster_engine.get_boss_draft_bonus({"description": "Apply 2 Weak."}, "Knowledge Demon", cur_floor=6)
        self.assertGreaterEqual(bonus, 12.0)

        # 3. Idempotent adjust_fog_and_gas_bombs
        fog_e = {"id": "LIVING_FOG", "hp": 30, "max_hp": 30, "is_dead": False}
        bomb_e = {"id": "GAS_BOMB", "hp": 20, "max_hp": 20, "is_dead": False, "threat": 0, "is_minion": True}
        monsters = [fog_e, bomb_e]
        monster_engine.adjust_fog_and_gas_bombs(monsters, can_kill_fog_this_turn=False)
        self.assertEqual(bomb_e["threat"], 20)
        self.assertFalse(bomb_e["is_minion"])
        self.assertEqual(bomb_e["focus_priority_bonus"], 350.0)
        # Calling second time should be idempotent
        monster_engine.adjust_fog_and_gas_bombs(monsters, can_kill_fog_this_turn=False)
        self.assertEqual(bomb_e["focus_priority_bonus"], 350.0)

        # 4. is_known_enemy_status exact and token boundaries
        self.assertTrue(monster_engine.is_known_enemy_status("ARTIFACT"))
        self.assertTrue(monster_engine.is_known_enemy_status("VULNERABLE"))
        self.assertFalse(monster_engine.is_known_enemy_status("UNKNOWN_SPECIAL_STATUS"))

        # 5. ARTIFACT absorbs first debuff in solve_lethal_knapsack
        bash = {
            "id": "BASH",
            "name": "Bash",
            "type": "Attack",
            "cost": "2",
            "description": "Deal 8 damage. Apply 2 Vulnerable.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }
        strike = {
            "id": "STRIKE",
            "name": "Strike",
            "type": "Attack",
            "cost": "1",
            "description": "Deal 6 damage.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }
        player = {"hp": 50, "max_hp": 80, "block": 0, "powers": [], "relics": []}

        # Case A: Enemy has ARTIFACT = 1 and 15 HP
        # Bash deals 8, Artifact negates Vulnerable. Strike deals 6 (total 14 < 15 HP). NOT lethal.
        enemy_with_art = {
            "id": "e1",
            "name": "Enemy",
            "hp": 15,
            "max_hp": 30,
            "block": 0,
            "powers": [{"id": "ARTIFACT", "amount": 1}],
        }
        is_lethal_art, _, tot_dmg_art, _, _ = solve_lethal_knapsack(
            hand=[bash, strike],
            energy=3,
            stars=0,
            enemy=enemy_with_art,
            player=player,
        )
        self.assertFalse(is_lethal_art, "Artifact absorbs Vulnerable; total damage 14 cannot kill 15 HP enemy")

        # Case B: Enemy has ARTIFACT = 0 and 15 HP
        # Bash deals 8, applies Vulnerable. Strike deals 6 * 1.5 = 9 (total 17 >= 15 HP). Lethal!
        enemy_no_art = {
            "id": "e1",
            "name": "Enemy",
            "hp": 15,
            "max_hp": 30,
            "block": 0,
            "powers": [],
        }
        is_lethal_no_art, _, tot_dmg_no_art, _, _ = solve_lethal_knapsack(
            hand=[bash, strike],
            energy=3,
            stars=0,
            enemy=enemy_no_art,
            player=player,
        )
        self.assertTrue(is_lethal_no_art, "Without Artifact, Vulnerable applies and total damage 17 is lethal")


class TestCP2BatchAuditRemediations(unittest.TestCase):
    """Regression tests verifying all 18 P0/P1 audit fixes for CP2."""

    def test_status_matches_keyword_power_suffix(self):
        from sts2_auto.core.combat_engine import _status_matches_keyword, get_player_status_amount
        self.assertTrue(_status_matches_keyword("STRENGTH_POWER", "", "STRENGTH"))
        self.assertTrue(_status_matches_keyword("DEXTERITY_POWER", "", "DEXTERITY"))
        self.assertTrue(_status_matches_keyword("FOCUS_POWER", "", "FOCUS"))
        self.assertTrue(_status_matches_keyword("com.megacrit.cardcrawl.powers.Strength_Power", "", "STRENGTH"))
        self.assertFalse(_status_matches_keyword("LOSE_STRENGTH_POWER", "", "STRENGTH"))
        self.assertFalse(_status_matches_keyword("TEMPORARY_STRENGTH_POWER", "", "STRENGTH"))
        p = {"powers": [{"id": "STRENGTH_POWER", "amount": 3}]}
        self.assertEqual(get_player_status_amount(p, "STRENGTH"), 3)

    def test_dynamic_eot_damage_and_shatter_into_strike(self):
        from sts2_auto.core.combat_engine import beam_search_best_turn_action
        player = {
            "hp": 25,
            "max_hp": 75,
            "energy": 1,
            "block": 0,
            "powers": [],
            "relics": [],
            "orb_slots": 2,
        }
        enemy = {
            "entity_id": "spiny_toad",
            "name": "Spiny Toad",
            "hp": 11,
            "max_hp": 30,
            "block": 0,
            "powers": [],
            "intents": [{"type": "Attack", "label": "12"}],
        }
        shatter = {
            "id": "SHATTER",
            "name": "Shatter",
            "type": "Skill",
            "cost": "1",
            "description": "Evoke all your Orbs.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }
        strike = {
            "id": "STRIKE",
            "name": "Strike",
            "type": "Attack",
            "cost": "1",
            "description": "Deal 6 damage.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }
        orbs = [
            {"id": "PLASMA", "kind": "plasma"},
            {"id": "LIGHTNING", "kind": "lightning", "evoke_val": 8, "passive_val": 3},
        ]
        out_details = {}
        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[shatter, strike],
            energy=1,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"spiny_toad": 12},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
            orbs=orbs,
            orb_empty_slots=1,
            _out_details=out_details,
        )
        self.assertTrue(out_details.get("has_guaranteed_lethal", False))
        self.assertEqual(unblk, 0)
        plan_ids = [s.get("card_id") for s in out_details.get("best_plan_steps", [])]
        self.assertEqual(plan_ids, ["SHATTER", "STRIKE"])

    def test_end_of_days_non_sticky_doom_with_bone_shards(self):
        from sts2_auto.core.combat_engine import solve_lethal_knapsack
        player = {"hp": 50, "max_hp": 80, "block": 0, "powers": [], "relics": []}
        enemy = {
            "id": "waterfall_giant",
            "name": "Waterfall Giant",
            "hp": 60,
            "block": 0,
            "powers": [{"id": "DOOM", "amount": 30}],
        }
        eod = {
            "id": "END_OF_DAYS",
            "name": "End of Days",
            "type": "Skill",
            "cost": "1",
            "description": "Trigger Doom on all enemies.",
            "can_play": True,
            "target_type": "None",
        }
        bone_shards = {
            "id": "BONE_SHARDS",
            "name": "Bone Shards",
            "type": "Attack",
            "cost": "1",
            "description": "Deal 35 damage.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }
        is_lethal, first_card, _, _, _ = solve_lethal_knapsack(
            hand=[eod, bone_shards],
            energy=2,
            stars=0,
            enemy=enemy,
            player=player,
        )
        self.assertFalse(is_lethal)

    def test_shiv_accuracy_no_double_counting_in_beam_search(self):
        from sts2_auto.core.combat_engine import beam_search_best_turn_action
        player = {
            "hp": 15,
            "max_hp": 75,
            "energy": 1,
            "block": 0,
            "powers": [{"id": "ACCURACY", "amount": 4}],
            "relics": [],
        }
        enemy = {
            "entity_id": "spiny_toad",
            "name": "Spiny Toad",
            "hp": 10,
            "max_hp": 30,
            "block": 0,
            "powers": [],
            "intents": [{"type": "Attack", "label": "20"}],
        }
        shiv = {
            "id": "SHIV",
            "name": "Shiv",
            "type": "Attack",
            "cost": "0",
            "description": "Deal 8 damage. Exhaust.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }
        defend = {
            "id": "DEFEND",
            "name": "Defend",
            "type": "Skill",
            "cost": "1",
            "description": "Gain 5 Block.",
            "can_play": True,
            "target_type": "None",
        }
        out_details = {}
        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[shiv, defend],
            energy=1,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"spiny_toad": 20},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
            _out_details=out_details,
        )
        self.assertFalse(out_details.get("has_guaranteed_lethal", False), "Shiv (8 dmg) must not kill 10 HP enemy by double-counting Accuracy")

    def test_intangible_vigor_spiral_damage(self):
        from sts2_auto.core.combat_engine import estimate_card_damage
        player = {"powers": [{"id": "VIGOR", "amount": 5}]}
        enemy = {"powers": [{"id": "INTANGIBLE", "amount": 1}]}
        strike_spiral = {
            "id": "STRIKE",
            "type": "Attack",
            "cost": "1",
            "description": "Deal 11 damage. (Gain Spiral 1)",
            "enchantment": "SPIRAL",
        }
        twin_strike_spiral = {
            "id": "TWIN_STRIKE",
            "type": "Attack",
            "cost": "1",
            "description": "Deal 10 damage twice. (Gain Spiral 1)",
            "enchantment": "SPIRAL",
        }
        d_strike = estimate_card_damage(strike_spiral, current_energy=1, enemy=enemy, player=player)
        self.assertEqual(d_strike, 2, "1 hit per cast x 2 casts against Intangible 1 should deal 2 damage")
        d_twin = estimate_card_damage(twin_strike_spiral, current_energy=1, enemy=enemy, player=player)
        self.assertEqual(d_twin, 4, "2 hits per cast x 2 casts against Intangible 1 should deal 4 damage")

    def test_slippery_multi_hit_and_aoe_damage(self):
        from sts2_auto.core.combat_engine import estimate_card_damage
        enemy = {"powers": [{"id": "SLIPPERY", "amount": 1}]}
        twin = {
            "id": "TWIN_STRIKE",
            "type": "Attack",
            "cost": "1",
            "description": "Deal 6 damage twice.",
        }
        d_twin = estimate_card_damage(twin, current_energy=1, enemy=enemy)
        self.assertEqual(d_twin, 7, "Twin Strike 6x2 vs Slippery 1: 1st hit capped to 1, 2nd hit deals 6 = 7")

    def test_fiend_fire_beam_search_thorns_and_replay_empty_hand(self):
        from sts2_auto.core.combat_engine import beam_search_best_turn_action
        player = {"hp": 8, "max_hp": 80, "energy": 2, "block": 0, "powers": [], "relics": []}
        enemy = {
            "entity_id": "thorns_e",
            "name": "Spike Enemy",
            "hp": 20,
            "max_hp": 50,
            "block": 0,
            "powers": [{"id": "THORNS", "amount": 5}],
            "intents": [{"type": "Attack", "label": "10"}],
        }
        ff = {
            "id": "FIEND_FIRE",
            "name": "Fiend Fire",
            "type": "Attack",
            "cost": "2",
            "description": "Exhaust your hand. Deal 7 damage for each. (Gain Spiral 1)",
            "can_play": True,
            "enchantment": "SPIRAL",
            "target_type": "AnyEnemy",
        }
        defend1 = {"id": "DEFEND", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block.", "can_play": False}
        defend2 = {"id": "DEFEND", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block.", "can_play": False}
        out_details = {}
        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[ff, defend1, defend2],
            energy=2,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"thorns_e": 10},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
            _out_details=out_details,
        )
        self.assertFalse(out_details.get("has_guaranteed_lethal", False))
        self.assertNotIn("FIEND_FIRE", [s.get("card_id") for s in out_details.get("best_plan_steps", [])])

    def test_malaise_plus_strength_reduction(self):
        from sts2_auto.core.combat_engine import beam_search_best_turn_action
        player = {"hp": 50, "max_hp": 80, "energy": 0, "block": 0, "powers": [], "relics": [{"id": "CHEMICAL_X"}]}
        enemy = {
            "entity_id": "multi_e",
            "name": "Multi Attacker",
            "hp": 30,
            "max_hp": 50,
            "block": 0,
            "powers": [],
            "intents": [{"type": "Attack", "label": "4x3"}],
        }
        malaise_plus = {
            "id": "MALAISE",
            "name": "Malaise+",
            "type": "Skill",
            "cost": "X",
            "description": "Enemy loses X+1 Strength. Apply X+1 Weak. Exhaust.",
            "can_play": True,
            "is_upgraded": True,
            "target_type": "AnyEnemy",
        }
        out_details = {}
        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[malaise_plus],
            energy=0,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"multi_e": 12},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
            _out_details=out_details,
        )
        # Chemical X gives X=2. 0 energy + Chemical X 2 + upgraded 1 = 3 strength loss and 3 weak.
        # Threat 4x3 becomes max(0, 4 - 3) * 0.75 = 0 damage.
        self.assertEqual(unblk, 0)
        self.assertTrue(len(out_details.get("best_plan_steps", [])) > 0)

    def test_arrow_stab_does_not_purge_bad_luck(self):
        from sts2_auto.core.combat_engine import beam_search_best_turn_action
        player = {"hp": 10, "max_hp": 75, "energy": 1, "block": 0, "powers": [], "relics": []}
        enemy = {
            "entity_id": "spiny_toad",
            "name": "Spiny Toad",
            "hp": 20,
            "max_hp": 40,
            "block": 0,
            "powers": [],
            "intents": [{"type": "Attack", "label": "0"}],
        }
        arrow_stab = {
            "id": "ARROW_STAB",
            "name": "Arrow Stab",
            "type": "Attack",
            "cost": "1",
            "description": "Deal 6 damage. Return a Shoot card from your discard to your hand.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }
        bad_luck = {
            "id": "BAD_LUCK",
            "name": "Bad Luck",
            "type": "Curse",
            "cost": "Unplayable",
            "description": "At the end of your turn, lose 13 HP.",
            "can_play": False,
        }
        out_details = {}
        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[arrow_stab, bad_luck],
            energy=1,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"spiny_toad": 0},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=13,
            _out_details=out_details,
        )
        self.assertGreaterEqual(unblk, 13, "Arrow Stab must not purge Bad Luck from hand")

    def test_stretch_defend_and_quick_shot_replay_limits(self):
        from sts2_auto.core.combat_engine import estimate_card_block, estimate_card_damage
        player_stretch = {"powers": [{"id": "STRETCH", "amount": 5}]}
        defend_spiral = {
            "id": "DEFEND",
            "type": "Skill",
            "cost": "1",
            "description": "Gain 10 Block. (Gain Spiral 1)",
            "enchantment": "SPIRAL",
        }
        blk = estimate_card_block(defend_spiral, current_energy=1, player=player_stretch)
        self.assertEqual(blk, 15, "Defend 10 with baked Stretch 5 and Spiral 1: 1st cast 15, 2nd cast base 10 -> 15")

        player_fool = {"arrows": 1, "powers": [{"id": "AIM", "amount": 5}]}
        quick_shot = {
            "id": "QUICK_SHOT",
            "type": "Attack",
            "cost": "1",
            "description": "Deal 11 damage. Shoot. (Gain Spiral 1)",
            "enchantment": "SPIRAL",
        }
        dmg = estimate_card_damage(quick_shot, current_energy=1, player=player_fool, arrows_available=1)
        self.assertEqual(dmg, 11, "Quick Shot with 1 arrow cannot shoot second arrow on replay -> deals 11 damage")

    def test_single_card_bash_vs_10hp_not_lethal(self):
        from sts2_auto.core.combat_engine import solve_lethal_knapsack
        player = {"hp": 50, "max_hp": 80, "block": 0, "powers": [], "relics": []}
        enemy = {"id": "e1", "hp": 10, "block": 0, "powers": []}
        bash = {
            "id": "BASH",
            "name": "Bash",
            "type": "Attack",
            "cost": "2",
            "description": "Deal 8 damage. Apply 2 Vulnerable.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }
        is_lethal, _, tot_dmg, _, _ = solve_lethal_knapsack([bash], 2, 0, enemy, player=player)
        self.assertFalse(is_lethal, "Single-card Bash (8 dmg) against 10 HP must not pre-apply its own Vulnerable to itself")

    def test_knapsack_artifact_blocks_poison_and_doom(self):
        from sts2_auto.core.combat_engine import solve_lethal_knapsack
        player = {"hp": 50, "max_hp": 80, "block": 0, "powers": [], "relics": []}
        enemy = {"id": "e1", "hp": 5, "block": 0, "powers": [{"id": "ARTIFACT", "amount": 1}]}
        deadly_poison = {
            "id": "DEADLY_POISON",
            "name": "Deadly Poison",
            "type": "Skill",
            "cost": "1",
            "description": "Apply 5 Poison.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }
        is_lethal, _, _, _, _ = solve_lethal_knapsack([deadly_poison], 1, 0, enemy, player=player)
        self.assertFalse(is_lethal, "Artifact 1 absorbs Deadly Poison, so 5 HP enemy survives")

        enemy_doom = {"id": "e2", "hp": 20, "block": 0, "powers": [{"id": "ARTIFACT", "amount": 1}]}
        deathbringer = {
            "id": "DEATHBRINGER",
            "name": "Deathbringer",
            "type": "Skill",
            "cost": "1",
            "description": "Apply 21 Doom.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }
        is_lethal_doom, _, _, _, _ = solve_lethal_knapsack([deathbringer], 1, 0, enemy_doom, player=player, allow_post_attack_doom=True)
        self.assertFalse(is_lethal_doom, "Artifact 1 absorbs Doom from Deathbringer")

    def test_semantic_sieve_twice_and_all_enemies_lose_hp(self):
        from sts2_auto.core.semantic_sieve import sieve_card_text
        c_twice = {"description": "Deal 6 damage twice."}
        s_twice = sieve_card_text(c_twice)
        self.assertEqual(s_twice["atomic"]["hits"], 2)
        self.assertEqual(s_twice["atomic"]["damage"], 6)
        self.assertNotIn("twice", s_twice.get("residual_clauses", []))

        c_lose = {"description": "ALL enemies lose 10 HP."}
        s_lose = sieve_card_text(c_lose)
        self.assertEqual(s_lose["atomic"]["damage"], 10)
        self.assertEqual(s_lose["atomic"]["hits"], 1)
        self.assertTrue(s_lose["atomic"]["is_aoe"])
        self.assertEqual(s_lose["atomic"]["self_hp_loss"], 0)

        c_gain = {"description": "Gain 10 Block. ALL enemies gain 2 Strength."}
        s_gain = sieve_card_text(c_gain)
        self.assertEqual(s_gain["atomic"]["block"], 10)
        self.assertTrue(any("gain 2 strength" in r.lower() for r in s_gain.get("residual_clauses", [])))

    def test_turn_planner_combat_id_string_and_empty_slot_rejection(self):
        import tempfile
        import os
        from sts2_auto.core.session_cache import SessionCache
        from sts2_auto.core.turn_planner import execute_turn_plan_step

        with tempfile.TemporaryDirectory() as td:
            session_cache = SessionCache(cache_path=os.path.join(td, "session_cache.json"))
            # 1. combat_id serialized as string in target payload
            queue = {
                "steps": [{"action": "play_card", "card_id": "STRIKE", "target_id": 42}],
                "source": "advisor",
                "round": 1,
            }
            session_cache.set_combat_decision("combat_turn_plan", "active", queue)
            state = {
                "battle": {
                    "is_play_phase": True,
                    "in_card_play": False,
                    "round": 1,
                    "enemies": [{"combat_id": 42, "entity_id": "e_42", "id": "e_42", "hp": 20, "max_hp": 20, "block": 0}],
                },
                "player": {
                    "hp": 50,
                    "max_hp": 80,
                    "energy": 2,
                    "stars": 0,
                    "hand": [{"id": "STRIKE", "name": "Strike", "type": "Attack", "cost": "1", "can_play": True, "index": 0, "target_type": "AnyEnemy"}],
                },
            }
            api_calls = []
            execute_turn_plan_step(state, api_post_fn=lambda p: (api_calls.append(p) or {"status": "ok"}), session_cache=session_cache)
            self.assertEqual(len(api_calls), 1)
            self.assertEqual(api_calls[0].get("target"), "42", "combat_id must be cast to string for C# GetString compatibility")

            # 2. Potion slot rejection when slot is absent
            queue_pot = {
                "steps": [{"action": "use_potion", "slot": 1}],
                "source": "advisor",
                "round": 1,
            }
            session_cache.set_combat_decision("combat_turn_plan", "active", queue_pot)
            state_pot = {
                "battle": {"is_play_phase": True, "in_card_play": False, "round": 1, "enemies": [{"id": "e1", "hp": 20}]},
                "player": {
                    "hp": 50,
                    "max_hp": 80,
                    "potions": [
                        {"slot": 0, "id": "FIRE_POTION", "can_use_in_combat": True},
                        {"slot": 2, "id": "BLOCK_POTION", "can_use_in_combat": True},
                    ],
                },
            }
            res_pot = execute_turn_plan_step(state_pot, api_post_fn=lambda p: {"status": "ok"}, session_cache=session_cache)
            self.assertEqual(res_pot.get("interrupt_reason"), "ACTION_OR_RESOURCE_MISMATCH")

    def test_enrage_multi_enemy_isolation_and_dynamic_layers(self):
        from sts2_auto.core.combat_engine import beam_search_best_turn_action
        player = {"hp": 30, "max_hp": 80, "energy": 1, "block": 0, "powers": [], "relics": []}
        enrager = {
            "entity_id": "enrager",
            "name": "Enrager",
            "hp": 30,
            "max_hp": 30,
            "block": 0,
            "powers": [{"id": "ENRAGE", "amount": 3}],
            "intents": [{"type": "Buff"}],
        }
        bystander = {
            "entity_id": "bystander",
            "name": "Bystander",
            "hp": 30,
            "max_hp": 30,
            "block": 0,
            "powers": [],
            "intents": [{"type": "Attack", "label": "10"}],
        }
        defend = {
            "id": "DEFEND",
            "name": "Defend",
            "type": "Skill",
            "cost": "1",
            "description": "Gain 5 Block.",
            "can_play": True,
            "target_type": "None",
        }
        out_details = {}
        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[defend],
            energy=1,
            stars=0,
            player=player,
            alive_enemies=[enrager, bystander],
            enemy_threats={"enrager": 0, "bystander": 10},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
            _out_details=out_details,
        )
        self.assertEqual(unblk, 5, "Enrage must not leak to bystander enemies")

    def test_does_enemy_respawn_on_death_entity_id_norm(self):
        from sts2_auto.core.monster_engine import does_enemy_respawn_on_death
        enemy_cn = {"entity_id": "TEST_SUBJECT", "name": "实验对象"}
        self.assertTrue(does_enemy_respawn_on_death(enemy_cn), "does_enemy_respawn_on_death must recognize Test Subject via entity_id even with Chinese name")

    def test_dark_orb_glacier_survival_not_pruned(self):
        from sts2_auto.core.combat_engine import beam_search_best_turn_action
        player = {
            "hp": 10,
            "max_hp": 70,
            "block": 0,
            "energy": 2,
            "stars": 0,
            "character": "Defect",
            "orb_slots": 3,
            "orbs": [
                {"id": "DARK", "name": "Dark", "passive_val": 6, "evoke_val": 16},
                {"id": "FROST", "name": "Frost", "passive_val": 2, "evoke_val": 5},
                {"id": "FROST", "name": "Frost", "passive_val": 2, "evoke_val": 5},
            ],
            "powers": [],
            "relics": [],
        }
        enemy = {
            "entity_id": "e_boss",
            "name": "Soul Fysh",
            "hp": 30,
            "max_hp": 50,
            "block": 0,
            "powers": [],
            "intents": [{"type": "Attack", "label": "14"}],
        }
        glacier = {
            "id": "GLACIER",
            "name": "Glacier",
            "cost": 2,
            "type": "Skill",
            "target_type": "Self",
            "can_play": True,
            "index": 0,
            "description": "Gain 7 Block. Channel 2 Frost.",
        }
        out_details = {}
        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[glacier],
            energy=2,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"e_boss": 14},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=4,
            hand_status_dmg=0,
            orbs=player["orbs"],
            orb_empty_slots=0,
            _out_details=out_details,
        )
        self.assertIsNotNone(best_card, "Glacier must NOT be hard pruned when incoming threat is lethal")
        self.assertEqual(best_card.get("id"), "GLACIER")
        self.assertLess(unblk, 10, "Playing Glacier must survive incoming attack (unblk < 10)")

    def test_dark_orb_zap_ball_lightning_lethal_combo(self):
        from sts2_auto.core.combat_engine import beam_search_best_turn_action
        player = {
            "hp": 50,
            "max_hp": 70,
            "block": 0,
            "energy": 2,
            "stars": 0,
            "character": "Defect",
            "orb_slots": 3,
            "orbs": [
                {"id": "DARK", "name": "Dark", "passive_val": 6, "evoke_val": 16},
                {"id": "FROST", "name": "Frost", "passive_val": 2, "evoke_val": 5},
                {"id": "FROST", "name": "Frost", "passive_val": 2, "evoke_val": 5},
            ],
            "powers": [],
            "relics": [],
        }
        enemy = {
            "entity_id": "e_target",
            "name": "Target Monster",
            "hp": 20,
            "max_hp": 40,
            "block": 0,
            "powers": [],
            "intents": [{"type": "Attack", "label": "5"}],
        }
        zap = {
            "id": "ZAP",
            "name": "Zap",
            "cost": 0,
            "type": "Skill",
            "target_type": "Self",
            "can_play": True,
            "index": 0,
            "description": "Channel 1 Lightning.",
        }
        ball = {
            "id": "BALL_LIGHTNING",
            "name": "Ball Lightning",
            "cost": 1,
            "type": "Attack",
            "target_type": "AnyEnemy",
            "can_play": True,
            "index": 1,
            "description": "Deal 7 damage. Channel 1 Lightning.",
        }
        out_details = {}
        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[zap, ball],
            energy=2,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"e_target": 5},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=4,
            hand_status_dmg=0,
            orbs=player["orbs"],
            orb_empty_slots=0,
            _out_details=out_details,
        )
        self.assertTrue(out_details.get("has_guaranteed_lethal", False), "Zap + Ball Lightning squeezing out Dark 16 must achieve lethal")
        plan_ids = [s.get("card_id") for s in out_details.get("best_plan_steps", [])]
        self.assertEqual(set(plan_ids), {"ZAP", "BALL_LIGHTNING"})

    def test_slippery_aoe_multihit_recalc_strip(self):
        from sts2_auto.core.combat_engine import beam_search_best_turn_action
        player = {
            "hp": 15,
            "max_hp": 80,
            "block": 0,
            "energy": 1,
            "stars": 0,
            "powers": [],
            "relics": [],
        }
        e_vuln = {
            "entity_id": "e_vuln",
            "name": "Vuln Enemy",
            "hp": 20,
            "max_hp": 30,
            "block": 0,
            "powers": [{"id": "VULNERABLE", "amount": 2}],
            "intents": [{"type": "Attack", "label": "5"}],
        }
        e_slip1 = {
            "entity_id": "e_slip1",
            "name": "Slippery Enemy",
            "hp": 7,
            "max_hp": 20,
            "block": 0,
            "powers": [{"id": "SLIPPERY", "amount": 1}],
            "intents": [{"type": "Attack", "label": "20"}],
        }
        twin_sweep = {
            "id": "TWIN_SWEEP",
            "name": "Twin Sweep",
            "cost": 1,
            "type": "Attack",
            "target_type": "AllEnemies",
            "can_play": True,
            "index": 0,
            "description": "Deal 6 damage to ALL enemies twice.",
        }
        defend = {
            "id": "DEFEND",
            "name": "Defend",
            "cost": 1,
            "type": "Skill",
            "target_type": "Self",
            "can_play": True,
            "index": 1,
            "description": "Gain 5 Block.",
        }
        out_details = {}
        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=[twin_sweep, defend],
            energy=1,
            stars=0,
            player=player,
            alive_enemies=[e_vuln, e_slip1],
            enemy_threats={"e_vuln": 5, "e_slip1": 20},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
            _out_details=out_details,
        )
        self.assertEqual(best_card.get("id"), "TWIN_SWEEP", "Twin Sweep must kill 7 HP Slippery 1 enemy (1 + 6 = 7 damage) to eliminate 20 incoming threat")
        self.assertLess(unblk, 15, f"Killing e_slip1 must prevent 20 lethal damage, unblk={unblk}")

    def test_turn_planner_target_id_zero_not_falsy_swallowed(self):
        import tempfile
        import os
        from sts2_auto.core.session_cache import SessionCache
        from sts2_auto.core.turn_planner import execute_turn_plan_step

        with tempfile.TemporaryDirectory() as td:
            session_cache = SessionCache(cache_path=os.path.join(td, "cache.json"), seed="SEED")
            queue = {
                "steps": [{"action": "play_card", "card_id": "STRIKE", "target_id": 0}],
                "source": "advisor",
                "round": 1,
            }
            session_cache.set_combat_decision("combat_turn_plan", "active", queue)
            state = {
                "battle": {
                    "is_play_phase": True,
                    "in_card_play": False,
                    "round": 1,
                    "enemies": [{"combat_id": 0, "id": "e0", "hp": 20}],
                },
                "player": {
                    "hp": 50,
                    "max_hp": 80,
                    "energy": 2,
                    "stars": 0,
                    "hand": [{"id": "STRIKE", "name": "Strike", "type": "Attack", "cost": "1", "can_play": True, "index": 0, "target_type": "AnyEnemy"}],
                },
            }
            api_calls = []
            execute_turn_plan_step(state, api_post_fn=lambda p: (api_calls.append(p) or {"status": "ok"}), session_cache=session_cache)
            self.assertEqual(len(api_calls), 1)
            self.assertEqual(api_calls[0].get("target"), "0", "target_id=0 must not be swallowed as falsy None")

    def test_shop_unready_state_retry_guard_preserves_plan(self):
        import tempfile
        import os
        from sts2_auto.core.session_cache import SessionCache
        from sts2_auto.core.route_shop_engine import handle_shop
        from sts2_auto.core.context_compiler import set_ooc_binding, get_ooc_binding

        with tempfile.TemporaryDirectory() as td:
            session_cache = SessionCache(cache_path=os.path.join(td, "cache.json"), seed="SEED")
            set_ooc_binding(session_cache, "shop_plan_queue", [{"index": 1, "want_id": "VAJRA"}])
            state = {
                "shop": {"items": [], "can_proceed": False},
                "player": {"gold": 300, "deck": []},
            }
            api_calls = []
            res = handle_shop(
                state,
                api_post_fn=lambda p: (api_calls.append(p) or {"status": "ok"}),
                session_cache=session_cache,
            )
            # Shop unready should not execute purchase or proceed, and must preserve shop_plan_queue
            self.assertEqual(len(api_calls), 0)
            self.assertEqual(res.get("status"), "WAIT_FOR_SHOP_READY")
            saved_q = get_ooc_binding(session_cache, "shop_plan_queue")
            self.assertEqual(len(saved_q), 1)
            self.assertEqual(saved_q[0]["want_id"], "VAJRA")

    def test_shop_resolve_step_index_drift_and_removal_prefix(self):
        from sts2_auto.core.route_shop_engine import _resolve_shop_step_index

        items = [
            {"id": "STRIKE", "index": 0, "type": "card", "is_stocked": True, "can_afford": True},
            {"id": "BLUDGEON", "index": 1, "type": "card", "is_stocked": True, "can_afford": True},
            {"id": "VAJRA", "index": 2, "type": "relic", "is_stocked": True, "can_afford": True},
            {"id": "purge", "index": 3, "type": "card_removal", "is_stocked": True, "can_afford": True},
        ]
        # 1. Index drift fallback to want_id
        step_drift = {"index": 0, "want_id": "CARD.BLUDGEON"}
        self.assertEqual(_resolve_shop_step_index(step_drift, items)[0], 1)

        # 2. Relic prefix stripping
        step_relic = {"index": 99, "want_id": "RELIC.VAJRA"}
        self.assertEqual(_resolve_shop_step_index(step_relic, items)[0], 2)

        # 3. Card removal mapping
        step_purge = {"index": 99, "want_id": "CARD_REMOVAL"}
        self.assertEqual(_resolve_shop_step_index(step_purge, items)[0], 3)

    def test_tent_campfire_fallback_and_rest_smith_binding(self):
        import tempfile
        import os
        from sts2_auto.core.session_cache import SessionCache
        from sts2_auto.core.route_shop_engine import handle_rest_site
        from sts2_auto.core.context_compiler import get_ooc_binding

        with tempfile.TemporaryDirectory() as td:
            session_cache = SessionCache(cache_path=os.path.join(td, "cache.json"), seed="SEED")
            # Case 1: Miniature Tent fallback when at full HP, deck has no non-innate upgradable cards, can_proceed=False
            state_tent = {
                "rest_site": {
                    "options": [{"id": "REST", "label": "Rest", "index": 0, "is_enabled": True}],
                    "can_proceed": False,
                },
                "player": {
                    "hp": 80,
                    "max_hp": 80,
                    "relics": [{"id": "MINIATURE_TENT", "name": "Miniature Tent"}],
                    "deck": [{"id": "STRIKE", "is_upgraded": True, "upgrades": 1}],
                },
            }
            api_calls = []
            handle_rest_site(
                state_tent,
                api_post_fn=lambda p: (api_calls.append(p) or {"status": "ok"}),
                session_cache=session_cache,
            )
            self.assertEqual(len(api_calls), 1)
            self.assertEqual(api_calls[0].get("action"), "choose_rest_option")
            self.assertEqual(api_calls[0].get("index"), 0)

            # Case 2: Injected smith decision using "index" alias (not "option_index")
            session_cache.set_combat_decision("rest_site", "active", {"decision": "smith", "index": 1, "target_card_id": "STRIKE"})
            state_smith = {
                "rest_site": {
                    "options": [
                        {"id": "REST", "index": 0, "is_enabled": True},
                        {"id": "SMITH", "index": 1, "is_enabled": True},
                    ],
                    "can_proceed": False,
                },
                "player": {"hp": 80, "max_hp": 80, "deck": []},
            }
            calls_smith = []
            handle_rest_site(
                state_smith,
                api_post_fn=lambda p: (calls_smith.append(p) or {"status": "ok"}),
                session_cache=session_cache,
            )
            self.assertEqual(calls_smith, [{"action": "choose_rest_option", "index": 1}])
            binding = get_ooc_binding(session_cache, "rest_smith")
            self.assertIsNotNone(binding)
            self.assertEqual(binding.get("target_card_id"), "STRIKE")

            # Case 3: Smith api_post failure does NOT record binding
            session_cache.set_combat_decision("rest_site", "active", {"decision": "smith", "index": 1, "target_card_id": "DEFEND"})
            handle_rest_site(
                state_smith,
                api_post_fn=lambda p: {"status": "error", "error": "locked"},
                session_cache=session_cache,
            )
            # Binding should remain the previous one, not DEFEND
            binding2 = get_ooc_binding(session_cache, "rest_smith")
            self.assertEqual(binding2.get("target_card_id"), "STRIKE")

    def test_reward_discard_potion_delayed_and_sozu(self):
        from sts2_auto.core.event_engine import handle_rewards

        # Case 1: Player has SOZU relic -> potion rewards must be skipped, never claim or discard potion
        state_sozu = {
            "rewards": {
                "can_proceed": True,
                "items": [
                    {"type": "potion", "index": 0, "potion": {"id": "FIRE_POTION", "name": "Fire Potion"}},
                ],
            },
            "player": {
                "hp": 50,
                "max_hp": 80,
                "relics": [{"id": "SOZU", "name": "Sozu"}],
                "potions": [
                    {"slot": 0, "id": "BLOCK_POTION", "name": "Block Potion"},
                ],
            },
        }
        api_calls = []
        handle_rewards(
            state_sozu,
            api_post_fn=lambda p: (api_calls.append(p) or {"status": "ok"}),
        )
        # Should proceed past rewards and NOT claim potion or discard potion
        for call in api_calls:
            self.assertNotEqual(call.get("action"), "claim_reward")
            self.assertNotEqual(call.get("action"), "discard_potion")

    def test_fake_merchant_foul_potion_safety_and_plan_queue(self):
        import tempfile
        import os
        from sts2_auto.core.session_cache import SessionCache
        from sts2_auto.core.route_shop_engine import handle_fake_merchant

        with tempfile.TemporaryDirectory() as td:
            session_cache = SessionCache(cache_path=os.path.join(td, "cache.json"), seed="SEED")
            # 1. yield_for_agent=True: must NOT throw Foul Potion autonomously and returns YIELD_FOR_AGENT
            state_yield = {
                "fake_merchant": {
                    "shop": {
                        "items": [
                            {"id": "VAJRA", "relic_name": "Vajra", "index": 0, "cost": 50, "can_afford": True, "is_stocked": True}
                        ]
                    }
                },
                "player": {
                    "hp": 80,
                    "max_hp": 80,
                    "gold": 100,
                    "potions": [{"slot": 0, "id": "FOUL_POTION", "name": "Foul Potion"}],
                },
            }
            api_calls = []
            res = handle_fake_merchant(
                state_yield,
                api_post_fn=lambda p: (api_calls.append(p) or {"status": "ok"}),
                session_cache=session_cache,
                yield_for_agent=True,
            )
            self.assertEqual(res.get("status"), "YIELD_FOR_AGENT")
            self.assertEqual(len(api_calls), 0)

            # 2. Dangerous HP: must NOT throw Foul Potion autonomously
            state_low_hp = {
                "fake_merchant": {
                    "shop": {
                        "items": [
                            {"id": "VAJRA", "relic_name": "Vajra", "index": 0, "cost": 50, "can_afford": True, "is_stocked": True}
                        ]
                    }
                },
                "player": {
                    "hp": 15,
                    "max_hp": 80,
                    "gold": 100,
                    "potions": [{"slot": 0, "id": "FOUL_POTION", "name": "Foul Potion"}],
                },
            }
            api_calls = []
            handle_fake_merchant(
                state_low_hp,
                api_post_fn=lambda p: (api_calls.append(p) or {"status": "ok"}),
                session_cache=session_cache,
                yield_for_agent=False,
            )
            for call in api_calls:
                self.assertNotEqual(call.get("action"), "use_potion")

    def test_event_name_body_priority_locked_option_rejection(self):
        import tempfile
        import os
        from sts2_auto.core.session_cache import SessionCache
        from sts2_auto.core.event_engine import handle_event
        from sts2_auto.core.context_compiler import get_ooc_binding

        with tempfile.TemporaryDirectory() as td:
            session_cache = SessionCache(cache_path=os.path.join(td, "cache.json"), seed="SEED")
            state = {
                "event": {
                    "event_name": "Test Event Name",
                    "title": "Old Event Title",
                    "body": "Body description",
                    "options": [
                        {"index": 0, "title": "Locked Gold", "is_locked": True},
                        {"index": 1, "title": "Safe Rest", "is_locked": False},
                    ],
                },
                "player": {"hp": 50, "max_hp": 80, "gold": 100, "deck": []},
            }

            # 1. yield_for_agent=True returns event_name and body
            res_yield = handle_event(state, yield_for_agent=True, session_cache=session_cache)
            self.assertEqual(res_yield.get("status"), "YIELD_FOR_AGENT")
            self.assertEqual(res_yield.get("event_name"), "Test Event Name")
            self.assertEqual(res_yield.get("body"), "Body description")

            # 2. Injected locked index 0 rejected and no dirty event_card_select binding left
            session_cache.set_combat_decision("event", "active", {"decision": 0, "index": 0, "target_card_ids": ["STRIKE"]})
            api_calls = []
            handle_event(
                state,
                api_post_fn=lambda p: (api_calls.append(p) or {"status": "ok"}),
                session_cache=session_cache,
            )
            self.assertEqual(len(api_calls), 0)
            self.assertIsNone(get_ooc_binding(session_cache, "event_card_select"))

    def test_hand_select_allowed_count_slice_and_put_positive_retain(self):
        import tempfile
        import os
        from sts2_auto.core.session_cache import SessionCache
        from sts2_auto.core.event_engine import handle_hand_select

        with tempfile.TemporaryDirectory() as td:
            session_cache = SessionCache(cache_path=os.path.join(td, "cache.json"), seed="SEED")

            # Case 1: Injected discard list sliced to [:allowed_count]
            session_cache.set_combat_decision("hand_select", "active", [0, 1, 2])
            state_slice = {
                "hand_select": {
                    "max_select": 1,
                    "min_select": 1,
                    "prompt": "Choose 1 card to discard.",
                    "cards": [
                        {"id": "STRIKE", "name": "Strike", "index": 0},
                        {"id": "DEFEND", "name": "Defend", "index": 1},
                        {"id": "BLUDGEON", "name": "Bludgeon", "index": 2},
                    ],
                },
                "player": {"hp": 50, "max_hp": 80, "deck": []},
            }
            api_calls = []
            handle_hand_select(
                state_slice,
                api_post_fn=lambda p: (api_calls.append(p) or {"status": "ok"}),
                session_cache=session_cache,
            )
            select_calls = [c for c in api_calls if c.get("action") == "combat_select_card"]
            self.assertEqual(len(select_calls), 1)
            self.assertEqual(select_calls[0].get("card_index"), 0)
            confirm_calls = [c for c in api_calls if c.get("action") == "combat_confirm_selection"]
            self.assertEqual(len(confirm_calls), 1)

            # Case 2: "put" prompt uses positive retention score (chooses high-value card Bludgeon over Strike)
            state_put = {
                "hand_select": {
                    "prompt": "Choose 1 card to put on top of your draw pile.",
                    "min_select": 1,
                    "max_select": 1,
                    "cards": [
                        {"id": "STRIKE", "name": "Strike", "index": 0, "cost": "1", "type": "Attack"},
                        {"id": "BLUDGEON", "name": "Bludgeon", "index": 1, "cost": "3", "type": "Attack", "description": "Deal 32 damage."},
                    ],
                },
                "player": {"hp": 50, "max_hp": 80, "deck": []},
            }
            calls_put = []
            handle_hand_select(
                state_put,
                api_post_fn=lambda p: (calls_put.append(p) or {"status": "ok"}),
                session_cache=session_cache,
            )
            self.assertTrue(any(c.get("card_index") == 1 for c in calls_put))

            # Case 3: min_select == 0 and all cards high value -> confirms immediately without selecting cards
            state_min0 = {
                "hand_select": {
                    "prompt": "Exhaust cards.",
                    "min_select": 0,
                    "max_select": 2,
                    "cards": [
                        {"id": "BLUDGEON", "name": "Bludgeon", "index": 0, "cost": "3", "type": "Attack"},
                    ],
                },
                "player": {"hp": 50, "max_hp": 80, "deck": []},
            }
            calls_min0 = []
            handle_hand_select(
                state_min0,
                api_post_fn=lambda p: (calls_min0.append(p) or {"status": "ok"}),
                session_cache=session_cache,
            )
            self.assertEqual(calls_min0, [{"action": "combat_confirm_selection"}])

    def test_card_select_single_up_to_two_frame_confirm(self):
        import tempfile
        import os
        from sts2_auto.core.session_cache import SessionCache
        from sts2_auto.core.event_engine import handle_card_select
        from sts2_auto.core.context_compiler import get_ooc_binding

        with tempfile.TemporaryDirectory() as td:
            session_cache = SessionCache(cache_path=os.path.join(td, "cache.json"), seed="SEED")
            session_cache.set_combat_decision("card_select", "active", {"index": 2})

            # Frame 1: Agent injects single index 2 into up-to-3 selection, can_confirm is False
            state_f1 = {
                "card_select": {
                    "prompt": "Choose up to 3 cards to remove",
                    "min_select": 1,
                    "max_select": 3,
                    "is_up_to": True,
                    "can_confirm": False,
                    "cards": [
                        {"id": "STRIKE", "index": 0},
                        {"id": "DEFEND", "index": 1},
                        {"id": "CURSE", "index": 2},
                    ],
                    "selected_cards": [],
                },
                "player": {"deck": []},
            }
            calls_f1 = []
            handle_card_select(
                state_f1,
                api_post_fn=lambda p: (calls_f1.append(p) or {"status": "ok"}),
                session_cache=session_cache,
            )
            self.assertEqual(calls_f1, [{"action": "select_card", "index": 2}])
            self.assertIsNotNone(get_ooc_binding(session_cache, "card_select_pending"))

            # Frame 2: Selected cards refreshed, can_confirm is True -> must confirm and clear pending
            state_f2 = {
                "card_select": {
                    "prompt": "Choose up to 3 cards to remove",
                    "min_select": 1,
                    "max_select": 3,
                    "is_up_to": True,
                    "can_confirm": True,
                    "cards": [
                        {"id": "STRIKE", "index": 0},
                        {"id": "DEFEND", "index": 1},
                        {"id": "CURSE", "index": 2},
                    ],
                    "selected_cards": [{"index": 2}],
                },
                "player": {"deck": []},
            }
            calls_f2 = []
            handle_card_select(
                state_f2,
                api_post_fn=lambda p: (calls_f2.append(p) or {"status": "ok"}),
                session_cache=session_cache,
            )
            self.assertEqual(calls_f2, [{"action": "confirm_selection"}])
            self.assertIsNone(get_ooc_binding(session_cache, "card_select_pending"))

    def test_save_char_params_default_rejected_and_recap_event_dmg_dedup(self):
        import tempfile
        import os
        from sts2_auto.adaptive import save_char_params, parse_recap_markdown_runs

        # 1. save_char_params with "DEFAULT" must return immediately without writing to ironclad_params.json
        iron_path = os.path.join(os.path.dirname(__file__), "..", "sts2_auto", "params", "ironclad_params.json")
        mtime_before = os.path.getmtime(iron_path) if os.path.exists(iron_path) else 0.0
        save_char_params("DEFAULT", {"test_pollute": True})
        save_char_params("default", {"test_pollute": True})
        mtime_after = os.path.getmtime(iron_path) if os.path.exists(iron_path) else 0.0
        self.assertEqual(mtime_before, mtime_after)

        # 2. parse_recap_markdown_runs must not count event choice damage into damage_events
        b = chr(96)
        content = f"""# Recap Batch 1

### 对局 1
- **职业**：Ironclad
- **种子**：{b}SEED123{b}
- **对局结果**：战败
- **止步层数**：第 1 幕 第 15 层
- **战败原因**：【Soul Fysh】(-20血)
- **事件选择**：第 5 层【WATERLOGGED_SCRIPTORIUM:Prickly Sponge】(-10血)
- **道中大战损**：第 8 层【Louse Progenitor】(-12血)
- **AI 复盘结论**：战败
- **模型版本**：test
"""
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
            f.write(content)
            fpath = f.name
        try:
            runs = parse_recap_markdown_runs(fpath)
            self.assertEqual(len(runs), 1)
            self.assertIn((12, "Louse Progenitor"), runs[0]["damage_events"])
            self.assertNotIn((10, "WATERLOGGED_SCRIPTORIUM:Prickly Sponge"), runs[0]["damage_events"])
            self.assertEqual(len(runs[0]["damage_events"]), 1)
        finally:
            if os.path.exists(fpath):
                os.remove(fpath)

    def test_shop_card_cost_zero_preserved_and_ascension_range_check(self):
        import tempfile
        import os
        import io
        import json
        from contextlib import redirect_stdout
        import autoplay
        from sts2_auto.core.session_cache import SessionCache
        from sts2_auto.core.route_shop_engine import handle_shop

        # 1. Shop card_cost == 0 is preserved as "0" and evaluated appropriately
        with tempfile.TemporaryDirectory() as td:
            sc = SessionCache(cache_path=os.path.join(td, "cache.json"))
            state = {
                "shop": {
                    "items": [
                        {
                            "id": "ANGER",
                            "name": "Anger",
                            "index": 0,
                            "type": "card",
                            "card_type": "Attack",
                            "card_cost": 0,
                            "is_stocked": True,
                            "can_afford": True,
                            "price": 50,
                            "description": "Deal 6 damage.",
                        },
                    ],
                    "can_proceed": True,
                    "gold": 100,
                },
                "player": {"gold": 100, "hp": 80, "max_hp": 80, "character": "IRONCLAD", "deck": []},
            }
            calls = []
            handle_shop(
                state,
                api_post_fn=lambda p: (calls.append(p) or {"status": "ok"}),
                session_cache=sc,
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0], {"action": "shop_purchase", "index": 0})

        # 2. CLI --ascension 99 and -1 rejected with exit code 1
        for invalid_asc in ["99", "-1", "21"]:
            out = io.StringIO()
            with redirect_stdout(out):
                rc = autoplay.main(["step", "--ascension", invalid_asc, "--cache-path", "/tmp/null"])
            self.assertEqual(rc, 1)
            res = json.loads(out.getvalue())
            self.assertEqual(res.get("status"), "ERROR")
            self.assertIn("Invalid --ascension", res.get("error", ""))

    def test_fix13_cli_main_invalid_ascension_returns_exit1_json(self):
        import io
        import json
        import tempfile
        from contextlib import redirect_stdout
        import autoplay

        with tempfile.TemporaryDirectory() as td:
            cpath = os.path.join(td, "cache.json")
            out = io.StringIO()
            with redirect_stdout(out):
                rc = autoplay.main(["step", "--ascension", "invalid_val", "--cache-path", cpath])
            self.assertEqual(rc, 1)
            raw = out.getvalue().strip()
            res = json.loads(raw)
            self.assertEqual(res.get("status"), "ERROR")
            self.assertIn("Invalid --ascension", res.get("error", ""))

    def test_fix13_cli_main_invalid_payload_returns_exit1_json(self):
        import io
        import json
        import tempfile
        from contextlib import redirect_stdout
        import autoplay

        with tempfile.TemporaryDirectory() as td:
            cpath = os.path.join(td, "cache.json")
            out = io.StringIO()
            with redirect_stdout(out):
                rc = autoplay.main(["inject", "--payload", "not_a_json_object", "--cache-path", cpath])
            self.assertEqual(rc, 1)
            raw = out.getvalue().strip()
            res = json.loads(raw)
            self.assertEqual(res.get("status"), "ERROR")
            self.assertIn("Invalid --payload", res.get("error", ""))

    def test_fix13_menu_auto_start_starts_new_run_even_with_saved_run(self):
        import tempfile
        import autoplay

        with tempfile.TemporaryDirectory() as td:
            cpath = os.path.join(td, "cache.json")
            actions = []
            menu_state = {
                "state_type": "menu",
                "options": ["continue", "start_new_run", "abandon_run"],
            }
            map_state = {
                "state_type": "map",
                "run": {"act": 1, "floor": 0, "seed": "TEST_SEED"},
                "player": {"character": "Defect", "hp": 75, "max_hp": 75, "gold": 99, "relics": []},
                "map": {"current_position": {"col": 0, "row": 0}, "next_options": [], "nodes": []},
            }

            def mock_get():
                return map_state if any(a.get("option") == "embark" for a in actions) else menu_state

            def mock_post(payload):
                actions.append(payload)
                return {"status": "ok"}

            res = autoplay.step_autopilot(
                mode="coach",
                max_steps=5,
                auto_start=True,
                character="DEFECT",
                api_get_fn=mock_get,
                api_post_fn=mock_post,
                cache_path=cpath,
            )
            self.assertNotIn({"action": "menu_select", "option": "continue"}, actions)
            self.assertIn({"action": "menu_select", "option": "DEFECT"}, actions)
            self.assertIn({"action": "menu_select", "option": "embark"}, actions)

    def test_fix13_advance_game_over_retries_on_animation_swallowed(self):
        import autoplay

        states = [
            {"state_type": "game_over", "game_over": {"stage": "continue_ready", "actionable_options": ["continue"]}},
            {"state_type": "game_over", "game_over": {"stage": "continue_ready", "actionable_options": ["continue"]}},
            {"state_type": "game_over", "game_over": {"stage": "main_menu_ready", "actionable_options": ["main_menu"]}},
            {"state_type": "menu", "menu_screen": "main"},
        ]
        state_idx = [0]

        def mock_get():
            idx = min(state_idx[0], len(states) - 1)
            return states[idx]

        actions_sent = []

        def mock_post(payload):
            actions_sent.append(payload.get("option"))
            state_idx[0] += 1
            return {"status": "ok"}

        adv_res = autoplay._advance_game_over_to_main_menu(
            states[0],
            api_get_fn=mock_get,
            api_post_fn=mock_post,
            is_mock=True,
        )
        self.assertTrue(adv_res.get("returned_to_menu"))
        self.assertEqual(adv_res.get("final_state_type"), "menu")
        self.assertIn("continue", actions_sent)
        self.assertIn("main_menu", actions_sent)

    def test_fix13_adaptive_3act_partitioning_and_deepcopy(self):
        from sts2_auto.adaptive import load_strategy_params
        from sts2_auto.core.monster_engine import compute_act_relative_floor

        # 1. Deepcopy isolation
        p1 = load_strategy_params()
        p1["macro_params"]["test_poison_key"] = 12345
        p2 = load_strategy_params()
        self.assertNotIn("test_poison_key", p2.get("macro_params", {}))

        # 2. 3-Act relative floor computation
        self.assertEqual(compute_act_relative_floor(1), 1)
        self.assertEqual(compute_act_relative_floor(17), 17)
        self.assertEqual(compute_act_relative_floor(18), 1)
        self.assertEqual(compute_act_relative_floor(33), 16)
        self.assertEqual(compute_act_relative_floor(34), 1)
        self.assertEqual(compute_act_relative_floor(50), 17)


class TestAuditRemediationRegressions(unittest.TestCase):
    """Regression coverage for P0/P1 audit findings fixed across Python engines and tests."""

    def setUp(self):
        import io
        import tempfile
        import sts2_auto.state as _state_mod

        self.tmpdir = tempfile.TemporaryDirectory()
        self.cache_path = os.path.join(self.tmpdir.name, "cache.json")
        self._orig_log_stream = _state_mod._LOG_STREAM
        self._orig_log_write_files = _state_mod._LOG_WRITE_FILES
        self.log_buf = io.StringIO()
        _state_mod.set_log_options(stream=self.log_buf, write_files=False)
        reset_run_history()
        self.sleep_patcher = patch("time.sleep", return_value=None)
        self.sleep_patcher.start()

    def tearDown(self):
        import sts2_auto.state as _state_mod

        self.sleep_patcher.stop()
        reset_run_history()
        _state_mod.set_log_options(
            stream=self._orig_log_stream,
            write_files=self._orig_log_write_files,
        )
        self.tmpdir.cleanup()

    def test_01_decide_combat_potions_fortifier_no_nameerror(self):
        from sts2_auto.core.combat_engine import _decide_combat_potions

        posted = []
        player = {
            "character": "IRONCLAD",
            "hp": 40,
            "max_hp": 80,
            "block": 10,
            "energy": 1,
            "powers": [],
            "relics": [],
            "potions": [
                {
                    "slot": 0,
                    "id": "FORTIFIER",
                    "name": "Fortifier",
                    "description": "Triple your Block.",
                    "can_use_in_combat": True,
                    "target_type": "Self",
                }
            ],
        }
        enemy = {
            "entity_id": "e0",
            "name": "Slime",
            "hp": 40,
            "max_hp": 40,
            "block": 0,
            "powers": [],
            "intents": [{"type": "Attack", "label": "25"}],
        }
        res = _decide_combat_potions(
            state={"state_type": "monster", "player": player, "battle": {"enemies": [enemy]}},
            player=player,
            alive_enemies=[enemy],
            attack_target=enemy,
            target_id="e0",
            hand=[],
            energy=1,
            stars=0,
            unblocked=15,
            effective_block=10,
            hand_status_dmg=0,
            round_num=1,
            is_dps_race=False,
            has_enrage_enemy=False,
            has_fogmog_alive=False,
            can_attack=False,
            is_lethal_primary=False,
            yield_for_agent=False,
            allow_proactive_potions=True,
            session_cache=None,
            api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            enemy_threats={"e0": 25},
            enemy_will_die_before_attack_fn=lambda e: False,
            _should_sleep=False,
        )
        self.assertTrue(res)
        self.assertEqual(posted, [{"action": "use_potion", "slot": 0}])

    def test_02_handle_map_act2_unknown_row_gt_2_no_nameerror(self):
        posted = []
        state = {
            "state_type": "map",
            "run": {"act": 2, "floor": 22},
            "map": {
                "next_options": [
                    {"index": 0, "type": "Unknown", "col": 1, "row": 4},
                    {"index": 1, "type": "Monster", "col": 2, "row": 4},
                ],
                "nodes": [],
            },
            "player": {"hp": 60, "max_hp": 80, "gold": 120, "relics": [], "potions": []},
            "deck": [],
        }
        handle_map(state, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1])
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["action"], "choose_map_node")

    def test_03_run_continuous_progress_breaker_and_shop_err_cap(self):
        import autoplay
        from sts2_auto.state import ShopStateSerializationError

        class _StopTestLoop(BaseException):
            pass

        # A: 35 progressing combat frames do NOT trip circuit breaker
        frame = [0]

        def progressing_get():
            frame[0] += 1
            if frame[0] > 35:
                raise _StopTestLoop()
            return {
                "state_type": "monster",
                "battle": {
                    "round": 1,
                    "is_play_phase": True,
                    "enemies": [{"entity_id": "e1", "hp": max(1, 50 - frame[0]), "block": 0}],
                },
                "player": {
                    "hp": 80,
                    "block": 0,
                    "energy": 3,
                    "hand": [{"id": "STRIKE"}],
                },
            }

        with patch.object(autoplay, "_default_api_get", side_effect=progressing_get), \
             patch.object(autoplay, "_default_api_post", return_value={"status": "ok"}), \
             patch.object(autoplay, "dispatch_state", return_value={"kind": "STEPPED"}), \
             patch.object(autoplay, "load_strategy_params", return_value={"total_runs_calibrated": 1, "macro_params": {}}):
            with self.assertRaises(_StopTestLoop):
                autoplay.run_continuous(target_runs=1)
        self.assertEqual(frame[0], 36)

        # B: 30 identical stagnant combat frames DO trip circuit breaker
        stagnant_state = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [{"entity_id": "e1", "hp": 30, "block": 0}]},
            "player": {"hp": 80, "block": 0, "energy": 0, "hand": []},
        }
        with patch.object(autoplay, "_default_api_get", return_value=stagnant_state), \
             patch.object(autoplay, "_default_api_post", return_value={"status": "ok"}), \
             patch.object(autoplay, "dispatch_state", return_value={"kind": "STEPPED"}), \
             patch.object(autoplay, "load_strategy_params", return_value={"total_runs_calibrated": 1, "macro_params": {}}):
            with self.assertRaisesRegex(RuntimeError, "stuck in state 'monster'"):
                autoplay.run_continuous(target_runs=1)

        # C: 30 consecutive ShopStateSerializationError exceptions trip shop circuit breaker
        with patch.object(autoplay, "_default_api_get", side_effect=ShopStateSerializationError("shop broken")), \
             patch.object(autoplay, "load_strategy_params", return_value={"total_runs_calibrated": 1, "macro_params": {}}):
            with self.assertRaisesRegex(RuntimeError, "persistent shop serialization error"):
                autoplay.run_continuous(target_runs=1)

    def test_04_deathbringer_then_times_up_lethal(self):
        player = {"hp": 50, "max_hp": 80, "energy": 2, "block": 0, "powers": [], "relics": []}
        enemy = {
            "entity_id": "doom_e",
            "name": "Target",
            "hp": 21,
            "max_hp": 50,
            "block": 0,
            "powers": [],
            "intents": [{"type": "Attack", "label": "40"}],
        }
        deathbringer = {
            "id": "DEATHBRINGER",
            "name": "Deathbringer",
            "type": "Skill",
            "cost": "1",
            "description": "Apply 21 Doom.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }
        times_up = {
            "id": "TIMES_UP",
            "name": "Time's Up",
            "type": "Attack",
            "cost": "1",
            "description": "Deal damage equal to the enemy's Doom.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }

        is_lethal, first_card, tot_dmg, _, _ = solve_lethal_knapsack(
            [times_up, deathbringer],
            energy=2,
            stars=0,
            enemy=enemy,
            player=player,
            allow_post_attack_doom=False,
        )
        self.assertTrue(is_lethal)
        self.assertGreaterEqual(tot_dmg, 21)
        self.assertIsNotNone(first_card)
        self.assertEqual(first_card["id"], "DEATHBRINGER")

        out_details = {}
        _, _, _, trace, unblk = beam_search_best_turn_action(
            hand=[times_up, deathbringer],
            energy=2,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"doom_e": 40},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
            _out_details=out_details,
        )
        self.assertTrue(out_details.get("has_guaranteed_lethal"))
        self.assertEqual(unblk, 0)
        self.assertEqual(
            [s["card_id"] for s in out_details.get("best_plan_steps", []) if s.get("action") == "play_card"],
            ["DEATHBRINGER", "TIMES_UP"],
        )

    def test_05_beam_search_aoe_vigor_pen_nib_and_mixed_intangible(self):
        e_intan = {
            "entity_id": "e_intan",
            "name": "Ghost",
            "hp": 2,
            "max_hp": 10,
            "block": 0,
            "powers": [{"id": "INTANGIBLE", "amount": 1}],
            "intents": [{"type": "Attack", "label": "5"}],
        }

        # Case A: Vigor 5 + AoE 8 against mixed Intangible (hp=2, cap 1) & Normal (hp=13)
        player_vig = {
            "hp": 50,
            "max_hp": 80,
            "energy": 1,
            "block": 0,
            "powers": [{"id": "VIGOR", "amount": 5}],
            "relics": [],
        }
        e_norm_vig = {
            "entity_id": "e_norm",
            "name": "Brute",
            "hp": 13,
            "max_hp": 20,
            "block": 0,
            "powers": [],
            "intents": [{"type": "Attack", "label": "15"}],
        }
        aoe_vig = {
            "id": "SWEEP_AOE",
            "name": "Sweep",
            "type": "Attack",
            "cost": "1",
            # Client card descriptions in hand already bake active Vigor (8 + 5 = 13).
            "description": "Deal 13 damage to ALL enemies.",
            "can_play": True,
            "target_type": "AllEnemies",
        }
        out_vig = {}
        best_vig, _, _, _, unblk_vig = beam_search_best_turn_action(
            hand=[aoe_vig],
            energy=1,
            stars=0,
            player=player_vig,
            alive_enemies=[dict(e_intan), e_norm_vig],
            enemy_threats={"e_intan": 5, "e_norm": 15},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
            _out_details=out_vig,
        )
        self.assertIsNotNone(best_vig)
        self.assertEqual(unblk_vig, 5)

        # Case B: Pen Nib counter=9 (client bakes 2x = 16 into description) against mixed Intangible (hp=2) & Normal (hp=16)
        player_pn = {
            "hp": 50,
            "max_hp": 80,
            "energy": 1,
            "block": 0,
            "powers": [],
            "relics": [{"id": "PEN_NIB", "counter": 9}],
        }
        e_norm_pn = {
            "entity_id": "e_norm",
            "name": "Brute",
            "hp": 16,
            "max_hp": 20,
            "block": 0,
            "powers": [],
            "intents": [{"type": "Attack", "label": "15"}],
        }
        aoe_pn = {
            "id": "SWEEP_AOE",
            "name": "Sweep",
            "type": "Attack",
            "cost": "1",
            "description": "Deal 16 damage to ALL enemies.",
            "can_play": True,
            "target_type": "AllEnemies",
        }
        out_pn = {}
        best_pn, _, _, _, unblk_pn = beam_search_best_turn_action(
            hand=[aoe_pn],
            energy=1,
            stars=0,
            player=player_pn,
            alive_enemies=[dict(e_intan), e_norm_pn],
            enemy_threats={"e_intan": 5, "e_norm": 15},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
            _out_details=out_pn,
        )
        self.assertIsNotNone(best_pn)
        self.assertEqual(unblk_pn, 5)
        self.assertFalse(out_pn.get("has_guaranteed_lethal", False))

    def test_06_fisticuffs_defers_block_until_after_thorns(self):
        player = {"hp": 5, "max_hp": 80, "energy": 1, "block": 0, "powers": [], "relics": []}
        thorns_enemy = {
            "entity_id": "spiky",
            "name": "Spiny",
            "hp": 20,
            "max_hp": 30,
            "block": 0,
            "powers": [{"id": "THORNS", "amount": 6}],
            "intents": [{"type": "Attack", "label": "10"}],
        }
        fisticuffs = {
            "id": "FISTICUFFS",
            "name": "Fisticuffs",
            "type": "Attack",
            "cost": "1",
            "description": "Deal 7 damage. Gain Block equal to unblocked damage dealt.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }
        out_details = {}
        best_card, _, _, _, _ = beam_search_best_turn_action(
            hand=[fisticuffs],
            energy=1,
            stars=0,
            player=player,
            alive_enemies=[thorns_enemy],
            enemy_threats={"spiky": 10},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
            _out_details=out_details,
        )
        self.assertIsNone(best_card, "Fisticuffs at 5 HP vs 6 Thorns must be pruned (Thorns resolves before post-damage Block)")

    def test_07_melodic_shot_wah_ordering_in_knapsack(self):
        player = {"character": "FOOL", "hp": 60, "max_hp": 77, "energy": 2, "block": 0, "powers": [], "relics": []}
        enemy = {
            "entity_id": "boss0",
            "name": "Target",
            "hp": 16,
            "max_hp": 50,
            "block": 0,
            "powers": [],
            "intents": [{"type": "Attack", "label": "20"}],
        }
        melodic_shot = {
            "id": "MELODIC_SHOT",
            "name": "Melodic Shot",
            "type": "Attack",
            "cost": "1",
            "description": "Deal 8 damage an additional time for each Melody played this turn.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }
        wah_card = {
            "id": "WAH_NOTE",
            "name": "Wah Note",
            "type": "Skill",
            "cost": "1",
            "description": "Gain 4 Block. Play WAH.",
            "can_play": True,
            "target_type": "Self",
        }
        is_lethal, first_card, tot_dmg, _, _ = solve_lethal_knapsack(
            [melodic_shot, wah_card],
            energy=2,
            stars=0,
            enemy=enemy,
            player=player,
            allow_post_attack_doom=False,
        )
        self.assertTrue(is_lethal)
        self.assertGreaterEqual(tot_dmg, 16)
        self.assertIsNotNone(first_card)
        self.assertEqual(first_card["id"], "WAH_NOTE")

    def test_08_multihit_attack_lethal_atk_hits_counts_hits(self):
        player = {"hp": 50, "max_hp": 80, "energy": 1, "block": 0, "powers": [], "relics": []}
        enemy = {
            "entity_id": "spiny",
            "name": "Spiny",
            "hp": 10,
            "max_hp": 30,
            "block": 0,
            "powers": [{"id": "THORNS", "amount": 4}],
            "intents": [{"type": "Attack", "label": "5"}],
        }
        twin = {
            "id": "TWIN_STRIKE",
            "name": "Twin Strike",
            "type": "Attack",
            "cost": "1",
            "description": "Deal 6 damage twice.",
            "can_play": True,
            "target_type": "AnyEnemy",
        }
        is_lethal, _, tot_dmg, _, atk_hits = solve_lethal_knapsack(
            [twin],
            energy=1,
            stars=0,
            enemy=enemy,
            player=player,
        )
        self.assertTrue(is_lethal)
        self.assertEqual(tot_dmg, 12)
        self.assertEqual(atk_hits, 2)

    def test_09_handle_combat_skips_passive_lethal_on_adaptable_respawn(self):
        from sts2_auto.combat import handle_combat

        posted = []
        adaptable_boss = {
            "entity_id": "ts0",
            "id": "TEST_SUBJECT_BOSS",
            "name": "Test Subject",
            "hp": 10,
            "max_hp": 150,
            "block": 0,
            "powers": [{"id": "ADAPTABLE", "amount": 1}, {"id": "POISON", "amount": 25}],
            "intents": [{"type": "Attack", "label": "10"}],
        }
        inflame = {
            "id": "INFLAME",
            "name": "Inflame",
            "type": "Power",
            "cost": "1",
            "index": 0,
            "description": "Gain 2 Strength.",
            "can_play": True,
            "target_type": "Self",
        }
        state = {
            "state_type": "boss",
            "run": {"act": 3, "floor": 50},
            "battle": {"round": 1, "is_play_phase": True, "enemies": [adaptable_boss]},
            "player": {"character": "IRONCLAD", "hp": 40, "max_hp": 80, "block": 0, "energy": 1, "hand": [inflame], "powers": [], "relics": [], "potions": []},
        }
        handle_combat(state, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1], yield_for_agent=False)
        self.assertTrue(posted)
        self.assertEqual(posted[0]["action"], "play_card", "Must not end_turn on passive Poison lethal vs ADAPTABLE Test Subject when Power Inflame can scale Phase 2")

    def test_10_defragment_plus_dualcast_lightning_applies_focus_delta(self):
        player = {"character": "DEFECT", "hp": 50, "max_hp": 75, "energy": 2, "orb_slots": 3, "block": 0, "powers": [], "relics": []}
        enemy = {
            "entity_id": "e0",
            "name": "TargetDummy",
            "hp": 20,
            "max_hp": 40,
            "block": 0,
            "powers": [],
            "intents": [{"type": "Attack", "label": "18"}],
        }
        defrag_plus = {
            "id": "DEFRAGMENT",
            "name": "Defragment+",
            "type": "Power",
            "cost": "1",
            "description": "Gain 2 Focus.",
            "is_upgraded": True,
            "can_play": True,
            "target_type": "Self",
        }
        dualcast = {
            "id": "DUALCAST",
            "name": "Dualcast",
            "type": "Skill",
            "cost": "1",
            "description": "Evoke your next Orb twice.",
            "can_play": True,
            "target_type": "Self",
        }
        out_details = {}
        _, _, _, _, unblk = beam_search_best_turn_action(
            hand=[dualcast, defrag_plus],
            energy=2,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"e0": 18},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
            orbs=[{"id": "Lightning", "name": "Lightning", "passive_val": 3, "evoke_val": 8}],
            _out_details=out_details,
        )
        self.assertTrue(out_details.get("has_guaranteed_lethal"))
        self.assertEqual(unblk, 0)
        self.assertEqual(
            [s["card_id"] for s in out_details.get("best_plan_steps", []) if s.get("action") == "play_card"],
            ["DEFRAGMENT", "DUALCAST"],
        )

    def test_11_resolve_shop_step_index_rejects_unaffordable_or_sold_index_only_step(self):
        from sts2_auto.core.route_shop_engine import _resolve_shop_step_index

        items = [
            {"index": 0, "category": "card", "id": "EXPENSIVE_RARE", "price": 150, "can_afford": False, "is_stocked": True},
            {"index": 1, "category": "card", "id": "CHEAP_CARD", "price": 40, "can_afford": True, "is_stocked": True},
        ]
        # Index-only step without want_id must NOT fall back to index 1!
        idx, item = _resolve_shop_step_index({"action": "buy_card", "index": 0}, items, gold=60)
        self.assertIsNone(idx)
        self.assertIsNone(item)

        # Removal step without want_id still resolves card_removal item
        items_rem = [
            {"index": 0, "category": "card_removal", "id": "CARD_REMOVAL", "price": 75, "can_afford": True, "is_stocked": True},
        ]
        r_idx, r_item = _resolve_shop_step_index({"action": "buy_card_removal", "index": 0}, items_rem, gold=100)
        self.assertEqual(r_idx, 0)
        self.assertEqual(r_item["category"], "card_removal")

    def test_12_is_in_combat_context_bottle_relic_ooc_card_select(self):
        import autoplay

        ooc_bottle_state = {
            "state_type": "card_select",
            "card_select": {
                "prompt": "Choose an Attack card. Start each combat with this card in your hand (attack enemy in combat).",
                "cards": [{"id": "BASH", "name": "Bash", "type": "Attack", "index": 0}],
            },
            "player": {"character": "IRONCLAD", "hp": 70, "max_hp": 80, "deck": []},
        }
        self.assertFalse(autoplay.is_in_combat_context(ooc_bottle_state))

    def test_13_handle_event_gold_proximity_prefers_lose_hp_gain_gold(self):
        posted = []
        ev_state = {
            "state_type": "event",
            "player": {"character": "IRONCLAD", "hp": 70, "max_hp": 80, "gold": 50, "deck": [], "relics": []},
            "event": {
                "event_id": "GOLD_SHRINE_TEST",
                "title": "Shrine",
                "options": [
                    {"index": 0, "title": "Offer Blood", "description": "Lose 10 HP."},
                    {"index": 1, "title": "Take Tribute", "description": "Lose 10 HP. Gain 100 Gold."},
                ],
            },
        }
        handle_event(ev_state, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1])
        self.assertEqual(posted, [{"action": "choose_event_option", "index": 1}])

    def test_14_session_cache_clear_run_state_and_sync_seed_flushes_scalars(self):
        from sts2_auto.core.session_cache import SessionCache

        sc = SessionCache(cache_path=self.cache_path, seed="RUN1")
        sc.set_combat_scalar("MY_CARD", "residual", {"utility_delta": 5.0}, context_sensitive=False)
        sc.set_combat_scalar("CTX_CARD", "ctx", {"dmg_delta": 3.0}, context_sensitive=True, state_bucket="B1")
        self.assertEqual(len(sc.static_scalars), 1)
        self.assertEqual(len(sc.context_scalars), 1)

        # Case A: clear_seed=True immediately clears static_scalars & context_scalars and subsequent sync_seed stays clean
        sc.clear_run_state(clear_seed=True)
        self.assertEqual(sc.run_seed, "")
        self.assertEqual(sc.static_scalars, {})
        self.assertEqual(sc.context_scalars, {})
        sc.sync_seed("RUN2")
        self.assertEqual(sc.run_seed, "RUN2")
        self.assertEqual(sc.static_scalars, {})
        self.assertEqual(sc.context_scalars, {})

        # Case B: clear_seed=False keeps seed & scalars bound until sync_seed("RUN3") flushes them
        sc.set_combat_scalar("MY_CARD", "residual", {"utility_delta": 5.0}, context_sensitive=False)
        sc.clear_run_state(clear_seed=False)
        self.assertEqual(sc.run_seed, "RUN2")
        self.assertEqual(len(sc.static_scalars), 1)
        sc.sync_seed("RUN3")
        self.assertEqual(sc.run_seed, "RUN3")
        self.assertEqual(sc.static_scalars, {})

    def test_15_draft_engine_empty_desc_enchant_no_double_and_armaments_no_extra_25(self):
        from sts2_auto.core.draft_engine import evaluate_card_dynamic_semantics, evaluate_card_upgrade

        plain_empty = {"id": "UNKNOWN_EMPTY", "name": "Mystery", "type": "Attack", "rarity": "Uncommon", "cost": "1", "description": ""}
        sharp_empty = dict(plain_empty, enchantment="SHARP 3")

        # evaluate_card_dynamic_semantics must not add enchantment bonus (handled once downstream in evaluate_card)
        self.assertEqual(evaluate_card_dynamic_semantics(sharp_empty), evaluate_card_dynamic_semantics(plain_empty))
        diff_eval = evaluate_card(sharp_empty, deck=[], character="IRONCLAD") - evaluate_card(plain_empty, deck=[], character="IRONCLAD")
        self.assertAlmostEqual(diff_eval, 24.0, places=1)

        arm = {"id": "ARMAMENTS", "name": "Armaments", "type": "Skill", "cost": "1", "description": "Gain 5 Block. Upgrade a card in your hand."}
        wiki_base = {
            "base": {"id": "ARMAMENTS", "cost": "1", "description": "Gain 5 Block. Upgrade a card in your hand for the rest of Combat."},
            "upgraded": {"id": "ARMAMENTS", "cost": "1", "description": "Gain 5 Block. Upgrade ALL cards in your hand for the rest of Combat."},
        }
        with patch("sts2_auto.core.draft_engine.get_wiki_card", return_value=wiki_base):
            arm_score = evaluate_card_upgrade(arm, deck=[], character="IRONCLAD")
        # Should not add +25 fallback semantic_leap bonus for ARMAMENTS
        wiki_same = {
            "base": {"id": "ARMAMENTS", "cost": "1", "description": "Gain 5 Block. Upgrade a card in your hand for the rest of Combat."},
            "upgraded": {"id": "ARMAMENTS", "cost": "1", "description": "Gain 5 Block. Upgrade a card in your hand for the rest of Combat."},
        }
        with patch("sts2_auto.core.draft_engine.get_wiki_card", return_value=wiki_same):
            arm_no_leap_score = evaluate_card_upgrade(arm, deck=[], character="IRONCLAD")
        self.assertAlmostEqual(arm_score, arm_no_leap_score, places=1)

    def test_16_adaptive_isolation_default_key_and_unwritable_shared(self):
        import json
        import sts2_auto.adaptive as adaptive

        orig_strat_cache = adaptive._CACHED_PARAMS
        orig_char_cache = dict(adaptive._CACHED_CHAR_PARAMS)
        orig_shared_cache = adaptive._CACHED_SHARED
        try:
            # A: Test isolation with fresh temp dir pretending to be prod path -> 0 writes
            nonexistent_dir = os.path.join(self.tmpdir.name, "prod_like_params")
            nonexistent_shared = os.path.join(nonexistent_dir, "shared_knowledge.json")
            with patch.object(adaptive, "PARAMS_DIR", nonexistent_dir), \
                 patch.object(adaptive, "SHARED_KNOWLEDGE_PATH", nonexistent_shared), \
                 patch.object(adaptive, "is_test_isolation_active", return_value=True):
                adaptive._CACHED_CHAR_PARAMS.clear()
                adaptive._CACHED_SHARED = None
                _ = adaptive.load_char_params("FOOL")
                _ = adaptive.load_shared_knowledge()
                self.assertFalse(os.path.exists(nonexistent_dir), "Isolated load must create 0 files on disk")

            # B: DEFAULT character must not alias IRONCLAD
            def_p = adaptive.load_char_params("UNKNOWN_CLASS")
            self.assertEqual(def_p["character"], "DEFAULT")
            adaptive.save_char_params("DEFAULT", def_p)

            # C: Corrupt shared_knowledge.json (_unwritable=True) must NOT overwrite strategy_params.json
            tdir = os.path.join(self.tmpdir.name, "temp_adaptive")
            os.makedirs(tdir, exist_ok=True)
            t_strat = os.path.join(tdir, "strategy_params.json")
            t_shared = os.path.join(tdir, "shared_knowledge.json")
            with open(t_strat, "w", encoding="utf-8") as fp:
                json.dump({"version": 2, "total_runs_calibrated": 42, "processed_run_seeds": ["S1"], "macro_params": {}, "character_baselines": {}}, fp)
            with open(t_shared, "w", encoding="utf-8") as fp:
                fp.write("{CORRUPT_JSON")

            with patch.dict(os.environ, {"STS2_ALLOW_PARAM_MUTATION": "1"}), \
                 patch.object(adaptive, "PARAMS_DIR", tdir), \
                 patch.object(adaptive, "STRATEGY_PARAMS_PATH", t_strat), \
                 patch.object(adaptive, "SHARED_KNOWLEDGE_PATH", t_shared), \
                 patch.object(adaptive, "is_test_isolation_active", return_value=False):
                adaptive._CACHED_SHARED = None
                adaptive._CACHED_PARAMS = None
                adaptive._CACHED_CHAR_PARAMS.clear()
                res = adaptive.update_from_run_telemetry(seed="NEW_RUN_X", character="DEFECT", total_floor=12, is_win=False)
                self.assertTrue(res.get("_unwritable"))
            with open(t_strat, "r", encoding="utf-8") as fp:
                strat_after = json.load(fp)
            self.assertEqual(strat_after["total_runs_calibrated"], 42, "Corrupt shared_knowledge must not wipe strategy_params.json")
        finally:
            adaptive._CACHED_PARAMS = orig_strat_cache
            adaptive._CACHED_CHAR_PARAMS = orig_char_cache
            adaptive._CACHED_SHARED = orig_shared_cache

    def test_17_watch_game_over_empty_run_sacrifice_rest_card_id_act_floor_unknown_status(self):
        import autoplay
        from sts2_auto.core.session_cache import SessionCache
        from sts2_auto.core.event_engine import handle_card_reward
        from sts2_auto.core.route_shop_engine import handle_rest_site
        from sts2_auto.core.monster_engine import compute_act_relative_floor, is_known_enemy_status

        # 1. _handle_watch_game_over with empty `run` does not write duplicate recap on frame 2
        cache = SessionCache(cache_path=self.cache_path)
        recap_dir = os.path.join(self.tmpdir.name, "recaps")
        os.makedirs(recap_dir, exist_ok=True)
        go_empty_run = {"state_type": "game_over", "run": {}, "game_over": {"victory": False}}
        with patch("autoplay.write_run_recap") as mock_recap:
            sig1, done1 = autoplay._handle_watch_game_over(
                state=go_empty_run,
                cache=cache,
                last_game_over_sig=None,
                cli_or_env_model="Test-Model",
                should_write_recap=True,
                effective_recap_dir=recap_dir,
                is_mock=True,
                autonomy_mode="combat_only",
                combat_mode="heuristic",
            )
            self.assertTrue(done1)
            sig2, done2 = autoplay._handle_watch_game_over(
                state=go_empty_run,
                cache=cache,
                last_game_over_sig=sig1,
                cli_or_env_model="Test-Model",
                should_write_recap=True,
                effective_recap_dir=recap_dir,
                is_mock=True,
                autonomy_mode="combat_only",
                combat_mode="heuristic",
            )
            self.assertFalse(done2)
            self.assertEqual(mock_recap.call_count, 1)

        # 2. Injected `sacrifice` resets current_pack_rerolled = False
        reset_run_history()
        run_history["current_pack_rerolled"] = True
        cr_posted = []
        handle_card_reward(
            {
                "state_type": "card_reward",
                "card_reward": {
                    "cards": [{"id": "BASH", "name": "Bash", "index": 0}],
                    "extra_options": [{"action": "sacrifice", "index": 0}],
                },
                "card_reward_decision": {"decision": "sacrifice"},
            },
            api_post_fn=lambda p: (cr_posted.append(p), {"status": "ok"})[1],
        )
        self.assertFalse(run_history["current_pack_rerolled"])

        # 3. handle_rest_site respects `card_id` fallback in injected smith decision
        reset_run_history()
        rest_posted = []
        sc_rest = SessionCache(cache_path=os.path.join(self.tmpdir.name, "rest_cache.json"))
        handle_rest_site(
            {
                "state_type": "rest_site",
                "run": {"act": 1, "floor": 6},
                "player": {"character": "IRONCLAD", "hp": 70, "max_hp": 80, "deck": [{"id": "BASH", "name": "Bash", "index": 0}]},
                "rest_site": {"options": [{"index": 1, "id": "SMITH", "is_enabled": True}]},
                "rest_decision": {"decision": "smith", "card_id": "BASH"},
            },
            api_post_fn=lambda p: (rest_posted.append(p), {"status": "ok"})[1],
            session_cache=sc_rest,
        )
        self.assertEqual(rest_posted, [{"action": "choose_rest_option", "index": 1}])
        self.assertEqual(sc_rest.get_combat_decision("ooc_binding", "rest_smith")["target_card_id"], "BASH")

        # 4. compute_act_relative_floor(1, act=2) == 1
        self.assertEqual(compute_act_relative_floor(1, act=2), 1)

        # 5. Arbitrary DARK_STRENGTH is not falsely recognized via *_KNOWN suffix
        self.assertFalse(is_known_enemy_status("DARK_STRENGTH"))
        self.assertTrue(is_known_enemy_status("STRENGTH"))


if __name__ == "__main__":
    unittest.main()

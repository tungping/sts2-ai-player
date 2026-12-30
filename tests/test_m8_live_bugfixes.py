import io
import os
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

import autoplay
import sts2_auto.state as state_mod
from sts2_auto.core.combat_engine import (
    build_combat_advisor,
    get_remaining_card_play_limit,
    handle_combat,
    solve_lethal_knapsack,
)
from sts2_auto.core import monster_engine
from sts2_auto.core.draft_engine import evaluate_card, evaluate_potion_quality
from sts2_auto.core.route_shop_engine import handle_map, handle_rest_site
from sts2_auto.core.event_engine import handle_card_reward, handle_card_select, handle_event
from sts2_auto.core.turn_planner import execute_turn_plan_step
from sts2_auto.core.context_compiler import set_ooc_binding
from sts2_auto.core.session_cache import SessionCache
from sts2_auto.state import (
    ShopStateSerializationError,
    reset_run_history,
    set_log_options,
)


def _make_card(cid, name, ctype="Attack", cost=1, desc="", idx=0, can_play=True, target_type="AnyEnemy", is_upgraded=False):
    return {
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": str(cost),
        "description": desc,
        "index": idx,
        "can_play": can_play,
        "target_type": target_type,
        "is_upgraded": is_upgraded,
    }


def _make_enemy(eid="e1", name="Louse Progenitor", hp=20, max_hp=20, block=0, dmg=0):
    intents = [{"type": "Attack", "damage": dmg, "hits": 1, "label": str(dmg)}] if dmg > 0 else [{"type": "Buff", "label": "Buff"}]
    return {
        "entity_id": eid,
        "id": eid,
        "name": name,
        "hp": hp,
        "max_hp": max_hp,
        "block": block,
        "is_dead": False,
        "intents": intents,
        "statuses": [],
    }


from types import SimpleNamespace


class TestM8LiveBugfixes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._shared_tmpdir = tempfile.TemporaryDirectory()

    @classmethod
    def tearDownClass(cls):
        cls._shared_tmpdir.cleanup()

    def setUp(self):
        set_log_options(stream=io.StringIO(), write_files=False)
        self.tmpdir_path = os.path.join(self._shared_tmpdir.name, self._testMethodName)
        os.makedirs(self.tmpdir_path, exist_ok=True)
        self.tmpdir = SimpleNamespace(name=self.tmpdir_path, cleanup=lambda: None)
        self.cache_path = os.path.join(self.tmpdir_path, "m8_cache.json")
        reset_run_history()

    def tearDown(self):
        reset_run_history()

    def test_1_api_get_detects_build_shop_state_http_500(self):
        err_body = (
            '{"error": "Failed to read game state: Method not found: \'MerchantRoom.GetLocalInventory()\'",'
            ' "exception_type": "System.MissingMethodException",'
            ' "stack_trace": "   at STS2_MCP.McpMod.BuildShopState(MerchantRoom merchantRoom, RunState runState)"}'
        ).encode("utf-8")
        http_err = urllib.error.HTTPError(
            url="http://127.0.0.1:15526/api/v1/singleplayer",
            code=500,
            msg="Internal Server Error",
            hdrs=None,
            fp=io.BytesIO(err_body),
        )
        try:
            with patch.object(urllib.request, "urlopen", side_effect=http_err):
                with self.assertRaises(ShopStateSerializationError) as ctx:
                    state_mod.api_get()
        finally:
            http_err.close()
        self.assertIn("GetLocalInventory", str(ctx.exception))

        # Non-shop HTTP 500 still raises HTTPError untouched
        other_err = urllib.error.HTTPError(
            url="http://127.0.0.1:15526/api/v1/singleplayer",
            code=500,
            msg="Internal Server Error",
            hdrs=None,
            fp=io.BytesIO(b'{"error": "Other failure"}'),
        )
        try:
            with patch.object(urllib.request, "urlopen", side_effect=other_err):
                with self.assertRaises(urllib.error.HTTPError):
                    state_mod.api_get()
        finally:
            other_err.close()
    def test_2_shop_http_500_graceful_yield_and_two_step_proceed_recovery(self):
        shop_err_json = (
            '{"error": "Method not found: \'MerchantRoom.GetLocalInventory()\'",'
            ' "stack_trace": "at STS2_MCP.McpMod.BuildShopState(MerchantRoom merchantRoom, RunState runState)"}'
        ).encode("utf-8")
        phase = {"step": "shop_shelf_open"}
        posted = []
        created_errs = []

        def fake_get():
            if phase["step"] in ("shop_shelf_open", "shop_room"):
                err = urllib.error.HTTPError(
                    url="http://127.0.0.1:15526/api/v1/singleplayer",
                    code=500,
                    msg="Internal Server Error",
                    hdrs=None,
                    fp=io.BytesIO(shop_err_json),
                )
                created_errs.append(err)
                raise err
            if phase["step"] == "map":
                return {
                    "state_type": "map",
                    "run": {"act": 1, "floor": 13, "seed": "M8_SHOP_500"},
                    "player": {"character": "FOOL", "hp": 60, "max_hp": 77, "gold": 120},
                    "map": {
                        "current_floor": 13,
                        "nodes": [],
                        "next_options": [{"index": 0, "type": "RestSite", "col": 0, "row": 14, "leads_to": []}],
                    },
                }
            return {
                "state_type": "rest_site",
                "run": {"act": 1, "floor": 14, "seed": "M8_SHOP_500"},
                "player": {"character": "FOOL", "hp": 60, "max_hp": 77, "gold": 120},
                "rest_site": {"can_proceed": False, "options": [{"index": 0, "id": "REST", "enabled": True}]},
            }

        def fake_post(payload):
            posted.append(dict(payload))
            if payload.get("action") == "proceed":
                if phase["step"] == "shop_shelf_open":
                    phase["step"] = "shop_room"
                elif phase["step"] == "shop_room":
                    phase["step"] = "map"
            elif payload.get("action") == "choose_map_node":
                phase["step"] = "rest_site"
            return {"status": "ok"}
        try:
            y1 = autoplay.step_autopilot(
                mode="coach",
                max_steps=5,
                api_get_fn=fake_get,
                api_post_fn=fake_post,
                cache_path=self.cache_path,
            )
            self.assertEqual(y1["status"], "YIELD_FOR_AGENT")
            self.assertEqual(y1["yield_type"], "OUT_OF_COMBAT_DECISION")
            self.assertEqual(y1["screen_type"], "shop")
            self.assertTrue(y1["state_context"]["shop_degraded"])
            self.assertTrue(y1["escalation_hint"]["should_consider_asking_user"])

            # get_status_report also recognizes degraded shop instead of reporting disconnected
            status_rep = autoplay.get_status_report(api_get_fn=fake_get, cache_path=self.cache_path)
            self.assertTrue(status_rep["game"]["connected"])
            self.assertTrue(status_rep["game"]["shop_degraded"])

            # Inject leave_shop -> closes shelf + leaves MerchantRoom via proceed, then yields at map/rest
            y2 = autoplay.inject_and_continue(
                {"decision": "leave_shop"},
                continue_run=True,
                mode="coach",
                max_steps=5,
                api_get_fn=fake_get,
                api_post_fn=fake_post,
                cache_path=self.cache_path,
            )
            self.assertEqual([p.get("action") for p in posted[:2]], ["proceed", "proceed"])
            self.assertEqual(y2["screen_type"], "rest_site")
        finally:
            for _e in created_errs:
                _e.close()
        # Also verify manual exit ("continue" after user already exited to map) does NOT poison next readable shop
        phase2 = {"step": "shop_broken"}
        posted2 = []
        cache2_path = os.path.join(self.tmpdir.name, "m8_cache2.json")

        def fake_get2():
            if phase2["step"] == "shop_broken":
                raise ShopStateSerializationError("BuildShopState missing GetLocalInventory")
            if phase2["step"] == "map":
                return {
                    "state_type": "map",
                    "run": {"act": 1, "floor": 13, "seed": "M8_SHOP_OK"},
                    "player": {"character": "SILENT", "hp": 60, "max_hp": 70, "gold": 120},
                    "map": {
                        "current_floor": 13,
                        "nodes": [],
                        "next_options": [{"index": 0, "type": "Shop", "col": 0, "row": 14, "leads_to": []}],
                    },
                }
            return {
                "state_type": "shop",
                "run": {"act": 1, "floor": 14, "seed": "M8_SHOP_OK"},
                "player": {"character": "SILENT", "hp": 60, "max_hp": 70, "gold": 120},
                "shop": {"gold": 120, "items": [{"index": 0, "category": "card", "id": "BACKFLIP", "name": "Backflip", "price": 50}]},
            }

        def fake_post2(payload):
            posted2.append(dict(payload))
            if payload.get("action") == "choose_map_node":
                phase2["step"] = "readable_shop"
            return {"status": "ok"}

        y_deg = autoplay.step_autopilot(mode="coach", max_steps=5, api_get_fn=fake_get2, api_post_fn=fake_post2, cache_path=cache2_path)
        self.assertTrue(y_deg["state_context"]["shop_degraded"])
        # User shopped & left to map manually before injecting continue
        phase2["step"] = "map"
        y_next_shop = autoplay.inject_and_continue(
            {"decision": "continue"},
            continue_run=True,
            mode="coach",
            max_steps=5,
            api_get_fn=fake_get2,
            api_post_fn=fake_post2,
            cache_path=cache2_path,
        )
        self.assertEqual(y_next_shop["screen_type"], "shop")
        self.assertFalse(y_next_shop["state_context"].get("shop_degraded", False))
        self.assertEqual([p.get("action") for p in posted2], ["choose_map_node"])

    def test_3_anyplayer_potion_target_id_does_not_false_interrupt(self):
        # A. Multi-step plan with AnyPlayer potion (e.g. Block Potion with target_id="AnyPlayer")
        pot_state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 17, "seed": "M8_ANYPLAYER"},
            "player": {
                "character": "FOOL",
                "hp": 45,
                "max_hp": 77,
                "block": 0,
                "energy": 1,
                "stars": 0,
                "potions": [
                    {
                        "slot": 0,
                        "id": "BLOCK_POTION",
                        "name": "Block Potion",
                        "description": "Gain 12 Block.",
                        "target_type": "AnyPlayer",
                        "requires_target": False,
                        "can_use": True,
                        "can_use_in_combat": True,
                    },
                ],
                "hand": [_make_card("STRIKE_FOOL", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0)],
                "draw_pile": [],
                "discard_pile": [],
                "relics": [],
                "statuses": [],
            },
            "battle": {
                "round": 5,
                "is_play_phase": True,
                "enemies": [_make_enemy("ceremonial_1", "Ceremonial Beast", hp=6, max_hp=120, dmg=15)],
            },
        }
        posted = []
        phase = {"done": False}

        def get_fn():
            if phase["done"]:
                return {
                    "state_type": "map",
                    "run": {"act": 1, "floor": 17, "seed": "M8_ANYPLAYER"},
                    "player": {"character": "FOOL", "hp": 45, "max_hp": 77},
                    "map": {
                        "current_floor": 17,
                        "nodes": [],
                        "next_options": [
                            {"index": 0, "type": "Monster", "col": 0, "row": 18, "leads_to": []},
                            {"index": 1, "type": "Elite", "col": 1, "row": 18, "leads_to": []},
                        ],
                    },
                }
            return pot_state

        def post_fn(payload):
            posted.append(dict(payload))
            act = payload.get("action")
            if act == "use_potion":
                pot_state["player"]["potions"] = []
                pot_state["player"]["block"] += 12
            elif act == "play_card":
                pot_state["player"]["hand"] = []
                pot_state["player"]["energy"] = 0
                pot_state["battle"]["enemies"][0]["hp"] = 0
                pot_state["battle"]["enemies"][0]["is_dead"] = True
                phase["done"] = True
            return {"status": "ok"}

        y1 = autoplay.step_autopilot(
            mode="coach",
            combat_mode="full_ai",
            max_steps=5,
            api_get_fn=get_fn,
            api_post_fn=post_fn,
            cache_path=self.cache_path,
        )
        self.assertEqual(y1["yield_type"], "COMBAT_TURN_PLAN")

        y2 = autoplay.inject_and_continue(
            {
                "plan": [
                    {"action": "use_potion", "slot": 0, "target_id": "AnyPlayer"},
                    {"action": "play_card", "card_id": "STRIKE_FOOL"},
                    {"action": "end_turn"},
                ]
            },
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=get_fn,
            api_post_fn=post_fn,
            cache_path=self.cache_path,
        )
        self.assertEqual(y2["screen_type"], "map")
        self.assertEqual(posted[0], {"action": "use_potion", "slot": 0})
        self.assertNotIn("target", posted[0])

        # B. AnyEnemy potion with missing/dead enemy target_id MUST still trigger TARGET_ALREADY_DEAD
        enemy_pot_state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 5, "seed": "M8_DEAD_POT"},
            "player": {
                "character": "SILENT",
                "hp": 50,
                "max_hp": 70,
                "block": 0,
                "energy": 3,
                "potions": [
                    {
                        "slot": 0,
                        "id": "FIRE_POTION",
                        "name": "Fire Potion",
                        "description": "Deal 20 damage.",
                        "target_type": "AnyEnemy",
                        "requires_target": True,
                        "can_use": True,
                        "can_use_in_combat": True,
                    },
                ],
                "hand": [_make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self")],
                "draw_pile": [],
                "discard_pile": [],
                "relics": [],
            },
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [_make_enemy("alive_1", "Spiny Toad", hp=30, max_hp=40, dmg=11)],
            },
        }
        cache_b = os.path.join(self.tmpdir.name, "m8_dead_pot.json")
        autoplay.step_autopilot(
            mode="coach",
            combat_mode="full_ai",
            max_steps=5,
            api_get_fn=lambda: enemy_pot_state,
            api_post_fn=lambda p: {"status": "ok"},
            cache_path=cache_b,
        )
        y_dead = autoplay.inject_and_continue(
            {"plan": [{"action": "use_potion", "slot": 0, "target_id": "dead_progenitor"}]},
            continue_run=True,
            mode="coach",
            max_steps=5,
            api_get_fn=lambda: enemy_pot_state,
            api_post_fn=lambda p: {"status": "ok"},
            cache_path=cache_b,
        )
        self.assertEqual(y_dead["yield_type"], "COMBAT_TURN_PLAN")
        self.assertEqual(y_dead["state_context"]["interrupt_reason"], "TARGET_ALREADY_DEAD")

        # C. handle_combat POTION_STOP_LOSS injection strips "AnyPlayer" target string on AnyPlayer potion
        stop_loss_state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 5, "seed": "M8_SL_POT"},
            "player": {
                "character": "SILENT",
                "hp": 25,
                "max_hp": 70,
                "block": 0,
                "energy": 1,
                "potions": [
                    {
                        "slot": 0,
                        "id": "ENTROPIC_BREW",
                        "name": "Entropic Brew",
                        "description": "Fill all your empty potion slots with random Potions.",
                        "target_type": "AnyPlayer",
                        "requires_target": False,
                        "can_use": True,
                        "can_use_in_combat": True,
                    }
                ],
                "hand": [],
                "draw_pile": [],
                "discard_pile": [],
                "relics": [],
            },
            "battle": {"round": 6, "is_play_phase": True, "enemies": [_make_enemy("e1", "Beast", hp=50, dmg=12)]},
            "injected_potion_decision": {"decision": "use_potion", "slot": 0, "target_id": "AnyPlayer"},
        }
        sl_posted = []
        handle_combat(stop_loss_state, api_post_fn=lambda p: sl_posted.append(dict(p)) or {"status": "ok"})
        self.assertEqual(sl_posted, [{"action": "use_potion", "slot": 0}])

    def test_4_ringing_normality_and_velvet_choker_card_play_limits(self):
        # 1. Ceremonial Beast RINGING_POWER repro: 5 playable cards in hand, but Ringing caps plays to 1!
        ringing_state = {
            "state_type": "boss",
            "run": {"act": 1, "floor": 17, "seed": "M8_RINGING"},
            "player": {
                "character": "FOOL",
                "hp": 40,
                "max_hp": 77,
                "block": 0,
                "energy": 4,
                "stars": 0,
                "cards_played_this_turn": 0,
                "statuses": [
                    {"id": "RINGING_POWER", "name": "Ringing", "amount": 1, "description": "You can only play 1 card this turn."},
                ],
                "hand": [
                    _make_card("FOOLISH_SHOT", "Foolish Shot", ctype="Attack", cost=1, desc="Deal 8 damage.", idx=0),
                    _make_card("WAH_HAMMER", "Wah Hammer", ctype="Attack", cost=1, desc="Deal 10 damage.", idx=1),
                    _make_card("DEEP_STRETCH", "Deep Stretch", ctype="Skill", cost=1, desc="Gain 7 Block.", idx=2, target_type="Self"),
                    _make_card("STRIKE_FOOL", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=3),
                    _make_card("STRIKE_FOOL", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=4),
                ],
                "draw_pile": [],
                "discard_pile": [],
                "relics": [],
            },
            "battle": {
                "round": 8,
                "is_play_phase": True,
                "enemies": [_make_enemy("ceremonial", "Ceremonial Beast", hp=15, max_hp=150, dmg=18)],
            },
        }
        adv = build_combat_advisor(ringing_state)
        self.assertEqual(adv["max_cards_playable"], 1)
        self.assertFalse(adv["has_guaranteed_lethal"])
        play_steps = [s for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertLessEqual(len(play_steps), 1)
        self.assertEqual(adv["recommended_sequence"][-1]["action"], "end_turn")
        self.assertTrue(any("Card-play limit" in w and "Ringing" in w for w in adv["warnings"]))

        # solve_lethal_knapsack must NOT combine 2 Strikes (6+10=16 >= 15) when Ringing caps to 1 card
        is_leth, _, _, _, _ = solve_lethal_knapsack(
            ringing_state["player"]["hand"],
            4,
            0,
            ringing_state["battle"]["enemies"][0],
            player=ringing_state["player"],
        )
        self.assertFalse(is_leth)

        # 2. handle_combat under Ringing (1 play left) must NOT blow its sole card play on Stage-1 0-cost Adrenaline!
        ringing_adr_state = {
            "state_type": "boss",
            "run": {"act": 1, "floor": 17, "seed": "M8_RINGING_ADR"},
            "player": {
                "character": "SILENT",
                "hp": 10,
                "max_hp": 70,
                "block": 0,
                "energy": 1,
                "stars": 0,
                "cards_played_this_turn": 0,
                "statuses": [{"id": "RINGING_POWER", "name": "Ringing", "amount": 1}],
                "hand": [
                    _make_card("ADRENALINE", "Adrenaline", ctype="Skill", cost=0, desc="Gain 1 Energy. Draw 2 cards.", idx=0, target_type="Self"),
                    _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 8 Block.", idx=1, target_type="Self"),
                ],
                "draw_pile": [_make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0)],
                "discard_pile": [],
                "relics": [],
            },
            "battle": {
                "round": 8,
                "is_play_phase": True,
                "enemies": [_make_enemy("ceremonial", "Ceremonial Beast", hp=50, max_hp=150, dmg=10)],
            },
        }
        adr_posted = []
        handle_combat(ringing_adr_state, api_post_fn=lambda p: adr_posted.append(dict(p)) or {"status": "ok"})
        self.assertEqual(adr_posted, [{"action": "play_card", "card_index": 1}])

        # When 1 card already played under Ringing (0 plays left), handle_combat ends turn immediately
        ringing_done_state = dict(ringing_adr_state)
        ringing_done_state["player"] = dict(ringing_adr_state["player"], cards_played_this_turn=1)
        done_posted = []
        handle_combat(ringing_done_state, api_post_fn=lambda p: done_posted.append(dict(p)) or {"status": "ok"})
        self.assertEqual(done_posted, [{"action": "end_turn"}])

        # 3. Normality (3-card cap) & Velvet Choker (counter=5 -> 1 play remaining)
        norm_player = {
            "character": "IRONCLAD",
            "hp": 60,
            "max_hp": 80,
            "block": 0,
            "energy": 5,
            "cards_played_this_turn": 0,
            "hand": [
                _make_card("NORMALITY", "Normality", ctype="Curse", cost=-2, desc="Unplayable. You cannot play more than 3 cards this turn.", idx=0, can_play=False, target_type="None"),
                _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
                _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2),
                _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=3),
                _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=4),
            ],
            "draw_pile": [],
            "discard_pile": [],
            "relics": [],
        }
        norm_state = {
            "state_type": "monster",
            "player": norm_player,
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("e1", "Louse Progenitor", hp=24, max_hp=24, dmg=5)]},
        }
        adv_norm = build_combat_advisor(norm_state)
        self.assertEqual(adv_norm["max_cards_playable"], 3)
        self.assertFalse(adv_norm["has_guaranteed_lethal"])  # 3 Strikes = 18 < 24 HP
        self.assertLessEqual(sum(1 for s in adv_norm["recommended_sequence"] if s.get("action") == "play_card"), 3)

        choker_player = {
            "relics": [{"id": "VELVET_CHOKER", "name": "Velvet Choker", "counter": 5, "description": "You cannot play more than 6 cards per turn."}],
            "hand": [],
        }
        rem_ch, reasons_ch = get_remaining_card_play_limit(choker_player)
        self.assertEqual(rem_ch, 1)
        self.assertTrue(any("Velvet Choker" in r for r in reasons_ch))

        # 4. CombatSequenceExecutor blocks play_card when 0 plays remain under Ringing
        cache_r = os.path.join(self.tmpdir.name, "m8_ring_exec.json")
        sc = SessionCache(cache_path=cache_r)
        sc.sync_seed("M8_RINGING")
        autoplay.step_autopilot(
            mode="coach",
            combat_mode="full_ai",
            max_steps=5,
            api_get_fn=lambda: ringing_done_state,
            api_post_fn=lambda p: {"status": "ok"},
            session_cache=sc,
        )
        y_ring_block = autoplay.inject_and_continue(
            {"plan": [{"action": "play_card", "card_id": "DEFEND_SILENT"}, {"action": "end_turn"}]},
            continue_run=True,
            mode="coach",
            max_steps=5,
            api_get_fn=lambda: ringing_done_state,
            api_post_fn=lambda p: {"status": "ok"},
            session_cache=sc,
        )
        self.assertEqual(y_ring_block["yield_type"], "COMBAT_TURN_PLAN")
        self.assertEqual(y_ring_block["state_context"]["interrupt_reason"], "ACTION_OR_RESOURCE_MISMATCH")

    def test_5_fool_character_selection_and_profile_support(self):
        from sts2_auto.adaptive import normalize_char_key
        from sts2_auto.profiles import get_profile
        from sts2_auto.state import init_tracked_deck, reset_run_history, run_history

        # 1. Profile, deck init, and normalization recognize FOOL
        self.assertEqual(normalize_char_key("The Fool"), "FOOL")
        self.assertEqual(normalize_char_key("愚者"), "FOOL")
        prof = get_profile("FOOL")
        self.assertEqual(prof.name, "FOOL")
        reset_run_history()
        init_tracked_deck("The Fool")
        self.assertEqual(len(run_history["tracked_deck"]), 10)
        self.assertIn("FOOLISH_SHOT", [c["id"] for c in run_history["tracked_deck"]])

        # 2. CLI parser accepts --character FOOL
        parser = autoplay.build_cli_parser()
        args = parser.parse_args(["step", "--character", "FOOL", "--mode", "full_auto"])
        self.assertEqual(args.character, "FOOL")
        self.assertEqual(args.mode, "full_auto")

        # 3. start_new_run handles character_select dict options and singleplayer skip
        posted_cs = []
        autoplay.start_new_run(
            state={
                "state_type": "menu",
                "menu_screen": "character_select",
                "options": [
                    {"name": "IRONCLAD", "enabled": True},
                    {"name": "FOOL", "enabled": True},
                    {"name": "embark", "enabled": False},
                ],
            },
            api_post_fn=lambda p: (posted_cs.append(dict(p)), {"status": "ok"})[1],
            character="FOOL",
        )
        self.assertEqual(
            posted_cs,
            [{"action": "menu_select", "option": "FOOL"}, {"action": "menu_select", "option": "embark"}],
        )

        posted_sp = []
        autoplay.start_new_run(
            state={"state_type": "menu", "menu_screen": "singleplayer", "options": ["standard"]},
            api_post_fn=lambda p: (posted_sp.append(dict(p)), {"status": "ok"})[1],
            character="FOOL",
        )
        self.assertEqual(
            posted_sp,
            [
                {"action": "menu_select", "option": "standard"},
                {"action": "menu_select", "option": "FOOL"},
                {"action": "menu_select", "option": "embark"},
            ],
        )

    def test_6_autonomy_mode_persistence_across_inject(self):
        from sts2_auto.core.session_cache import SessionCache

        cache_m = os.path.join(self.tmpdir.name, "m8_mode_persist.json")
        event_state = {
            "state_type": "event",
            "run": {"act": 1, "floor": 1, "seed": "M8_MODE_PERSIST"},
            "player": {"character": "FOOL", "hp": 75, "max_hp": 75, "gold": 99},
            "event": {
                "id": "NEOW",
                "title": "Neow",
                "options": [{"index": 0, "title": "Arcane Scroll", "description": "Obtain a random Rare Card."}],
            },
        }
        map_state = {
            "state_type": "map",
            "run": {"act": 1, "floor": 1, "seed": "M8_MODE_PERSIST"},
            "player": {"character": "FOOL", "hp": 75, "max_hp": 75, "gold": 99},
            "map": {
                "current_floor": 1,
                "nodes": [],
                "next_options": [
                    {"index": 0, "type": "Monster", "col": 0, "row": 2, "leads_to": []},
                    {"index": 1, "type": "Event", "col": 1, "row": 2, "leads_to": []},
                ],
            },
        }
        phase = {"step": "event"}

        def get_fn():
            return event_state if phase["step"] == "event" else map_state

        def post_fn(p):
            if "event" in str(p.get("action", "")).lower():
                phase["step"] = "map"
            return {"status": "ok"}

        # Start in full_auto via cold cache
        y1 = autoplay.step_autopilot(
            mode="full_auto",
            max_steps=5,
            api_get_fn=get_fn,
            api_post_fn=post_fn,
            cache_path=cache_m,
        )
        self.assertEqual(y1["autonomy_mode"], "full_auto")

        # Simulate cold CLI inject WITHOUT --mode (mode=None): must preserve full_auto
        autoplay.reset_run_history()
        y2 = autoplay.inject_and_continue(
            {"option_index": 0},
            continue_run=True,
            mode=None,
            max_steps=5,
            api_get_fn=get_fn,
            api_post_fn=post_fn,
            cache_path=cache_m,
        )
        self.assertEqual(y2["autonomy_mode"], "full_auto")
        self.assertEqual(y2["screen_type"], "map")
        self.assertEqual(autoplay.get_status_report(api_get_fn=get_fn, cache_path=cache_m)["autonomy_mode"], "full_auto")

    def test_7_deathblow_999999999_hp_prioritizes_survival_and_warns(self):
        wf_state = {
            "state_type": "boss",
            "run": {"act": 1, "floor": 17, "seed": "M8_DEATHBLOW"},
            "player": {
                "character": "The Necrobinder",
                "hp": 40,
                "max_hp": 66,
                "block": 0,
                "energy": 2,
                "stars": 0,
                "hand": [
                    {"index": 0, "id": "STRIKE_NECROBINDER", "name": "Strike", "type": "Attack", "cost": 1, "can_play": True, "target_type": "AnyEnemy", "description": "Deal 6 damage."},
                    {"index": 1, "id": "DEFEND_NECROBINDER", "name": "Defend", "type": "Skill", "cost": 1, "can_play": True, "target_type": "Self", "description": "Gain 5 Block."},
                    {"index": 2, "id": "DEFEND_NECROBINDER", "name": "Defend", "type": "Skill", "cost": 1, "can_play": True, "target_type": "Self", "description": "Gain 5 Block."},
                ],
                "draw_pile": [],
                "discard_pile": [],
                "exhaust_pile": [],
                "relics": [],
                "potions": [],
            },
            "battle": {
                "is_play_phase": True,
                "round": 12,
                "enemies": [
                    {
                        "entity_id": "waterfall_giant_0",
                        "name": "Waterfall Giant",
                        "hp": 999999960,
                        "max_hp": 999999999,
                        "block": 0,
                        "is_dying": True,
                        "intents": [{"type": "DeathBlow", "label": "47", "title": "Death Blow"}],
                        "status": [],
                    }
                ],
            },
        }

        # 1. solve_lethal_knapsack must never treat sentinel 999999999 HP / DeathBlow enemy as killable
        is_l, _, _, _, _ = solve_lethal_knapsack(
            wf_state["player"]["hand"],
            2,
            0,
            wf_state["battle"]["enemies"][0],
            alive_enemies=wf_state["battle"]["enemies"],
            player=wf_state["player"],
        )
        self.assertFalse(is_l)

        # 2. Advisor counts 47 incoming damage, sets acceptable_chip=0, skips Strike, recommends Defends, and warns
        adv = build_combat_advisor(wf_state)
        self.assertFalse(adv["has_guaranteed_lethal"])
        self.assertEqual(adv["incoming_damage"], 47)
        self.assertEqual(adv["acceptable_chip"], 0)
        rec_cards = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(rec_cards, ["DEFEND_NECROBINDER", "DEFEND_NECROBINDER"])
        self.assertTrue(any("DeathBlow" in w for w in adv["warnings"]))

        # 3. handle_combat plays Defend instead of Strike
        from sts2_auto.core.session_cache import SessionCache
        posted = []
        sc_db = SessionCache(cache_path=os.path.join(self.tmpdir.name, "m8_db.json"))
        handle_combat(wf_state, api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1], session_cache=sc_db, yield_for_agent=False)
        self.assertTrue(posted)
        self.assertEqual(posted[0]["action"], "play_card")
        self.assertEqual(posted[0]["card_index"], 1)


    def test_8_disintegration_and_player_debuff_eot_accounting(self):
        from sts2_auto.core.combat_engine import beam_search_best_turn_action

        # Replicate Act 2 Knowledge Demon Boss: 19 Attack + Disintegration=13 on player
        hand = [
            _make_card("DEFEND_FOOL", "Defend+", ctype="Skill", cost=1, desc="Gain 8 Block.", idx=0, target_type="Self", is_upgraded=True),
            _make_card("DEFEND_FOOL", "Defend+", ctype="Skill", cost=1, desc="Gain 8 Block.", idx=1, target_type="Self", is_upgraded=True),
            _make_card("DEFEND_FOOL", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=2, target_type="Self"),
            _make_card("STRIKE_FOOL", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=3, target_type="AnyEnemy"),
        ]
        boss = {
            "entity_id": "KNOWLEDGE_DEMON_0",
            "id": "KNOWLEDGE_DEMON",
            "name": "Knowledge Demon",
            "hp": 180,
            "max_hp": 350,
            "block": 0,
            "intents": [{"type": "Attack", "damage": 19, "hits": 1, "label": "19"}],
            "status": [],
        }
        player = {
            "character": "The Fool",
            "hp": 20,
            "max_hp": 77,
            "block": 0,
            "energy": 3,
            "stars": 0,
            "hand": hand,
            "draw_pile": [],
            "discard_pile": [],
            "exhaust_pile": [],
            "relics": [],
            "potions": [],
            "status": [{"id": "DISINTEGRATION", "name": "Disintegration", "amount": 13}],
        }
        state = {
            "state_type": "boss",
            "run": {"act": 2, "floor": 33, "seed": "M8_DISINT"},
            "player": player,
            "battle": {"is_play_phase": True, "round": 6, "enemies": [boss]},
        }

        adv = build_combat_advisor(state)
        self.assertEqual(adv["incoming_damage"], 32)
        self.assertEqual(adv["est_unblocked"], 11)  # 8 + 8 + 5 = 21 block vs 32 incoming -> 11 unblocked
        rec_ids = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(rec_ids, ["DEFEND_FOOL", "DEFEND_FOOL", "DEFEND_FOOL"])
        self.assertTrue(any("Disintegration" in w for w in adv["warnings"]))

        # Direct beam search call with hand_status_dmg=0 must still account for player DISINTEGRATION
        best_card, _, _, _, est_unblk = beam_search_best_turn_action(
            hand=hand,
            energy=3,
            stars=0,
            player=player,
            alive_enemies=[boss],
            enemy_threats={"KNOWLEDGE_DEMON_0": 19},
            enemy_priority_fn=lambda e: 100.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNotNone(best_card)
        self.assertEqual(best_card["id"], "DEFEND_FOOL")
        self.assertEqual(est_unblk, 11)

        # Poison on player ignores Block; Magic Bomb clears when Magi Knight is killed
        poison_player = dict(player, hp=30, block=20, status=[{"id": "POISON", "name": "Poison", "amount": 7}])
        _, _, _, _, poison_unblk = beam_search_best_turn_action(
            hand=[_make_card("STRIKE_FOOL", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0)],
            energy=1,
            stars=0,
            player=poison_player,
            alive_enemies=[boss],
            enemy_threats={"KNOWLEDGE_DEMON_0": 0},
            enemy_priority_fn=lambda e: 100.0,
            is_minion_fn=lambda e: False,
            effective_block=20,
            hand_status_dmg=0,
        )
        self.assertEqual(poison_unblk, 7)

        magi = {
            "entity_id": "MAGI_KNIGHT_0",
            "id": "MAGI_KNIGHT",
            "name": "Magi Knight",
            "hp": 6,
            "max_hp": 40,
            "block": 0,
            "intents": [{"type": "Defend"}],
            "status": [],
        }
        bomb_player = dict(player, hp=30, block=0, status=[{"id": "MAGIC_BOMB", "name": "Magic Bomb", "amount": 20}])
        _, _, _, _, bomb_unblk = beam_search_best_turn_action(
            hand=[_make_card("STRIKE_FOOL", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0)],
            energy=1,
            stars=0,
            player=bomb_player,
            alive_enemies=[magi, boss],
            enemy_threats={"MAGI_KNIGHT_0": 0, "KNOWLEDGE_DEMON_0": 0},
            enemy_priority_fn=lambda e: 100.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertEqual(bomb_unblk, 0)

    def test_9_prefixed_energy_icon_and_borrowed_time_parsing(self):
        from sts2_auto.core.combat_engine import beam_search_best_turn_action
        from sts2_auto.core.semantic_sieve import sieve_card_text

        prod = _make_card(
            "PRODUCTION",
            "Production",
            ctype="Skill",
            cost=0,
            desc="Gain [colorless_energy_icon.png][colorless_energy_icon.png]. Exhaust.",
            idx=0,
            target_type="Self",
        )
        prod_sv = sieve_card_text(prod, in_combat=True)
        self.assertTrue(prod_sv["is_pure_atomic"], prod_sv)
        self.assertEqual(prod_sv["atomic"]["energy_gain"], 2)
        self.assertTrue(prod_sv["atomic"]["exhaust"])

        encore = _make_card(
            "ENCORE",
            "Encore",
            ctype="Skill",
            cost=0,
            desc="Gain [fool_energy_icon.png]. Draw 2 cards.",
            idx=1,
            target_type="Self",
        )
        enc_sv = sieve_card_text(encore, in_combat=True)
        self.assertTrue(enc_sv["is_pure_atomic"], enc_sv)
        self.assertEqual(enc_sv["atomic"]["energy_gain"], 1)
        self.assertEqual(enc_sv["atomic"]["draw"], 2)

        bt_plus = _make_card(
            "BORROWED_TIME",
            "Borrowed Time+",
            ctype="Skill",
            cost=0,
            desc="Gain 6[necrobinder_energy_icon.png]. Cards cost an additional [necrobinder_energy_icon.png] this turn.",
            idx=2,
            target_type="Self",
            is_upgraded=True,
        )
        bt_sv = sieve_card_text(bt_plus, in_combat=True)
        self.assertTrue(bt_sv["is_pure_atomic"], bt_sv)
        self.assertEqual(bt_sv["atomic"]["energy_gain"], 6)
        self.assertEqual(bt_sv["atomic"]["turn_cost_delta"], 1)

        star_card = _make_card("VENERATE", "Venerate", ctype="Skill", cost=1, desc="Gain 5[star_icon.png]. Exhaust.", idx=3, target_type="Self")
        star_sv = sieve_card_text(star_card, in_combat=True)
        self.assertTrue(star_sv["is_pure_atomic"], star_sv)
        self.assertEqual(star_sv["atomic"]["star_gain"], 5)

        # In combat at 0 energy, beam search plays Production -> Dash (2 cost) to block 10 incoming
        dash = _make_card("DASH", "Dash", ctype="Attack", cost=2, desc="Gain 10 Block. Deal 10 damage.", idx=1, target_type="AnyEnemy")
        enemy = _make_enemy("e1", "Louse Progenitor", hp=20, dmg=10)
        player = {"hp": 40, "max_hp": 70, "block": 0, "status": []}
        best_card, _, _, _, est_unblk = beam_search_best_turn_action(
            hand=[prod, dash],
            energy=0,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"e1": 10},
            enemy_priority_fn=lambda e: 100.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNotNone(best_card)
        self.assertEqual(best_card["id"], "PRODUCTION")
        self.assertEqual(est_unblk, 0)

    def test_10_shop_plan_leave_shop_auto_closes_inventory(self):
        from sts2_auto.core.route_shop_engine import handle_shop
        from sts2_auto.core.session_cache import SessionCache

        sc = SessionCache(cache_path=os.path.join(self.tmpdir.name, "m8_shop_leave.json"))
        sc.set_combat_decision("shop", "active", {"shop_plan": [{"action": "leave_shop"}]})
        calls = []

        def post_shop(payload):
            calls.append(dict(payload))
            if len(calls) == 1:
                return {"status": "ok", "message": "Closing shop inventory; call proceed again to leave the shop room"}
            return {"status": "ok", "message": "Proceeding from shop"}

        shop_state = {
            "state_type": "shop",
            "run": {"act": 1, "floor": 14, "seed": "M8_SHOP"},
            "player": {"character": "FOOL", "hp": 60, "max_hp": 77, "gold": 50, "deck": []},
            "shop": {"gold": 50, "items": [{"index": 0, "category": "card", "card_id": "STRIKE_FOOL", "price": 75, "can_afford": False}]},
        }
        res = handle_shop(shop_state, api_post_fn=post_shop, yield_for_agent=True, session_cache=sc)
        self.assertIsNone(res)
        self.assertEqual(calls, [{"action": "proceed"}, {"action": "proceed"}])

    def test_11_start_new_run_embark_transition_no_reentry(self):
        posted = []
        phase = {"frame": 0}

        def get_state():
            f = phase["frame"]
            phase["frame"] += 1
            if f == 0:
                return {"state_type": "menu", "menu_screen": "main", "options": [{"name": "singleplayer", "enabled": True}]}
            if f == 1:
                # Transition lag frame right after embark before Act 1 Neow loads
                return {"state_type": "menu", "menu_screen": "character_select", "options": [{"name": "FOOL", "enabled": True}, {"name": "embark", "enabled": True}]}
            return {
                "state_type": "event",
                "run": {"act": 1, "floor": 1, "seed": "M8_EMBARK_ONCE"},
                "player": {"character": "The Fool", "hp": 77, "max_hp": 77, "gold": 99},
                "event": {"id": "NEOW", "title": "Neow", "options": [{"index": 0, "title": "Neow Blessing", "description": "Gain 100 Gold."}]},
            }

        def post_state(payload):
            posted.append(dict(payload))
            return {"status": "ok"}

        res = autoplay.step_autopilot(
            mode="coach",
            auto_start=True,
            character="FOOL",
            max_steps=8,
            api_get_fn=get_state,
            api_post_fn=post_state,
            cache_path=os.path.join(self.tmpdir.name, "m8_embark.json"),
        )
        self.assertEqual(res["status"], "YIELD_FOR_AGENT")
        self.assertEqual(res["screen_type"], "event")
        embark_posts = [p for p in posted if p.get("action") == "menu_select" and p.get("option") == "embark"]
        fool_posts = [p for p in posted if p.get("action") == "menu_select" and p.get("option") == "FOOL"]
        self.assertEqual(len(embark_posts), 1, posted)
        self.assertEqual(len(fool_posts), 1, posted)

    def test_12_unittest_log_isolation(self):
        log_dir_default = state_mod.LOG_DIR
        batch_num, _ = state_mod.get_active_batch_info()
        default_log_file = os.path.join(log_dir_default, f"log_batch_{batch_num}.log")
        before_size = os.path.getsize(default_log_file) if os.path.exists(default_log_file) else 0

        # Even with write_files=True in unittest, default LOG_DIR must NOT be touched
        set_log_options(stream=io.StringIO(), write_files=True)
        state_mod.log("M8_TEST_ISOLATION_DEFAULT")
        after_size = os.path.getsize(default_log_file) if os.path.exists(default_log_file) else 0
        self.assertEqual(before_size, after_size)

        # Redirecting LOG_DIR explicitly to a temp dir still allows writing logs there
        custom_log_dir = os.path.join(self.tmpdir.name, "logs")
        orig_log_dir = state_mod.LOG_DIR
        orig_recap_dir = state_mod.RECAP_DIR
        try:
            state_mod.LOG_DIR = custom_log_dir
            state_mod.RECAP_DIR = os.path.join(self.tmpdir.name, "recaps")
            state_mod.log("M8_TEST_ISOLATION_CUSTOM")
            custom_log_file = os.path.join(custom_log_dir, "log_batch_1.log")
            self.assertTrue(os.path.exists(custom_log_file))
            with open(custom_log_file, "r", encoding="utf-8") as fp:
                self.assertIn("M8_TEST_ISOLATION_CUSTOM", fp.read())
        finally:
            state_mod.LOG_DIR = orig_log_dir
            state_mod.RECAP_DIR = orig_recap_dir
            set_log_options(stream=io.StringIO(), write_files=False)

    def test_13_game_over_victory_with_zero_hp_and_is_victory(self):
        posted = []
        win_state = {
            "state_type": "game_over",
            "run": {"act": 3, "floor": 48, "seed": "FOOL_WIN_ZERO_HP", "ascension": 0},
            "player": {"character": "The Fool", "hp": 0, "max_hp": 94, "deck": [], "relics": []},
            "game_over": {"message": "Run ended.", "options": ["main_menu"], "is_victory": True, "was_abandoned": False},
        }
        recap_dir = os.path.join(self.tmpdir.name, "recaps")
        res = autoplay.step_autopilot(
            mode="full_auto",
            max_steps=5,
            api_get_fn=lambda: win_state,
            api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
            cache_path=os.path.join(self.tmpdir.name, "m8_win_go.json"),
            recap_dir=recap_dir,
            model_version="Gemini 4 Hydrogen",
        )
        self.assertEqual(res["status"], "RUN_COMPLETE")
        self.assertTrue(res["victory"])
        self.assertTrue(any(p.get("action") == "menu_select" and p.get("option") == "main_menu" for p in posted))
        recap_file = os.path.join(recap_dir, "recap_batch_1.md")
        self.assertTrue(os.path.exists(recap_file))
        with open(recap_file, "r", encoding="utf-8") as fp:
            txt = fp.read()
        self.assertIn("**对局结果**：通关", txt)
        self.assertNotIn("战败原因", txt)

        # Defeat with is_victory=False still yields LOSS_RECAP_SUMMARY
        reset_run_history()
        loss_state = {
            "state_type": "game_over",
            "run": {"act": 3, "floor": 48, "seed": "FOOL_LOSS", "ascension": 0},
            "player": {"character": "The Fool", "hp": 0, "max_hp": 94, "deck": [], "relics": []},
            "game_over": {"message": "Run ended.", "is_victory": False, "killed_by": "QUEEN_BOSS"},
        }
        y_loss = autoplay.step_autopilot(
            mode="full_auto",
            max_steps=5,
            api_get_fn=lambda: loss_state,
            api_post_fn=lambda p: {"status": "ok"},
            cache_path=os.path.join(self.tmpdir.name, "m8_loss_go.json"),
            recap_dir=recap_dir,
            model_version="Gemini 4 Hydrogen",
        )
        self.assertEqual(y_loss["status"], "YIELD_FOR_AGENT")
        self.assertEqual(y_loss["yield_type"], "LOSS_RECAP_SUMMARY")

    def test_14_campfire_heal_not_overwritten_by_wuppy_restore(self):
        posted = []
        cache = SessionCache(os.path.join(self.tmpdir.name, "m8_rest.json"))
        cache.set_combat_decision("rest_site", "active", {"decision": "rest"})
        rest_state = {
            "state_type": "rest_site",
            "run": {"act": 3, "floor": 47},
            "player": {"character": "The Fool", "hp": 65, "max_hp": 94, "deck": [], "relics": [{"id": "WUPPY", "name": "Wuppy"}]},
            "rest_site": {
                "can_proceed": False,
                "options": [
                    {"index": 0, "id": "HEAL", "name": "Rest", "description": "Heal 28 HP", "is_enabled": True},
                    {"index": 1, "id": "SMITH", "name": "Smith", "description": "Upgrade a card", "is_enabled": True},
                    {"index": 2, "id": "RESTORE", "name": "Restore", "description": "Restore Wuppy", "is_enabled": True},
                ],
            },
        }
        handle_rest_site(
            rest_state,
            api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
            yield_for_agent=True,
            session_cache=cache,
        )
        self.assertEqual(posted, [{"action": "choose_rest_option", "index": 0}])

    def test_15_fool_arrow_ammo_and_dislodge_combo(self):
        enemy_45 = _make_enemy("FAB_0", "Fabricator", hp=45, max_hp=45, dmg=10)
        sky_shot = _make_card("SKY_SHOT", "Sky Shot+", cost=1, desc="Innate. Shoot an Arrow to deal 36 damage. Exhaust.", idx=0, is_upgraded=True)
        heavy_shot = _make_card("HEAVY_SHOT", "Heavy Shot", cost=2, desc="Shoot an Arrow to deal 20 damage. Aim affects this card 2 times.", idx=1)
        player_1_arrow = {
            "character": "The Fool",
            "hp": 60,
            "max_hp": 77,
            "block": 0,
            "energy": 3,
            "arrows": 1,
            "statuses": [],
            "relics": [],
        }
        is_l, _, _, _, _ = solve_lethal_knapsack(
            [sky_shot, heavy_shot], 3, 0, enemy_45, alive_enemy_count=1, alive_enemies=[enemy_45], player=player_1_arrow
        )
        self.assertFalse(is_l)
        adv = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy_45]},
            "player": {**player_1_arrow, "hand": [sky_shot, heavy_shot]},
        })
        self.assertFalse(adv["has_guaranteed_lethal"])
        shot_steps = [s for s in adv["recommended_sequence"] if s.get("card_id") in ("SKY_SHOT", "HEAVY_SHOT")]
        self.assertEqual(len(shot_steps), 1)
        self.assertTrue(any("Arrow ammo" in w for w in adv["warnings"]))

        # With Wrest+ (Dislodge) between Sky Shot+ and Heavy Shot, 50 HP enemy IS lethal!
        enemy_50 = _make_enemy("FAB_0", "Fabricator", hp=50, max_hp=50, dmg=10)
        wrest = _make_card("WREST", "Wrest+", ctype="Skill", cost=0, desc="If the enemy is Impaled, Dislodge and draw 2 cards.", idx=2, is_upgraded=True)
        adv_combo = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy_50]},
            "player": {**player_1_arrow, "hand": [sky_shot, heavy_shot, wrest]},
        })
        self.assertTrue(adv_combo["has_guaranteed_lethal"])
        combo_ids = [s.get("card_id") for s in adv_combo["lethal_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(combo_ids, ["SKY_SHOT", "WREST", "HEAVY_SHOT"])

    def test_16_bound_affliction_limits_one_bound_card_per_turn(self):
        enemy = _make_enemy("QUEEN_0", "Queen", hp=120, max_hp=120, dmg=20)
        wah_sym = _make_card(
            "WAH_SYMPHONY", "Wah Symphony+", cost=2,
            desc="Deal 90 damage to ALL enemies.", idx=0, target_type="AllEnemies", is_upgraded=True
        )
        wah_sym["affliction"] = "BOUND"
        ki_hop = _make_card("KI_HOP", "Ki Hop+", cost=1, desc="Deal 10 damage. If the enemy is Impaled, draw 2 cards.", idx=1, is_upgraded=True)
        ki_hop["affliction"] = "BOUND"
        defend = _make_card("DEFEND_FOOL", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=2, target_type="Self")
        state = {
            "state_type": "boss",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [enemy]},
            "player": {
                "character": "The Fool",
                "hp": 65,
                "max_hp": 94,
                "block": 0,
                "energy": 3,
                "arrows": 1,
                "hand": [wah_sym, ki_hop, defend],
                "statuses": [],
                "relics": [],
            },
        }
        adv = build_combat_advisor(state)
        rec_ids = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        bound_played_ids = [cid for cid in rec_ids if cid in ("WAH_SYMPHONY", "KI_HOP")]
        self.assertEqual(bound_played_ids, ["WAH_SYMPHONY"])
        self.assertIn("DEFEND_FOOL", rec_ids)
        self.assertTrue(any("Bound limit" in w for w in adv["warnings"]))

    def test_17_turn_planner_whistling_trick_shot_razor_tooth_and_in_card_play(self):
        cache = SessionCache(os.path.join(self.tmpdir.name, "m8_tp.json"))
        enemy = _make_enemy("QUEEN_0", "Queen", hp=100, max_hp=100, dmg=0)

        # 1. in_card_play=True waits cleanly without corrupting plan
        cache.set_combat_decision("combat_turn_plan", "active", {
            "steps": [{"action": "play_card", "card_id": "SKY_SHOT", "target_id": "QUEEN_0"}],
            "source": "agent",
            "round": 1,
            "expected_snapshot": None,
        })
        st_busy = {
            "state_type": "boss",
            "run": {"act": 3, "floor": 48},
            "battle": {"round": 1, "is_play_phase": True, "in_card_play": True, "enemies": [enemy]},
            "player": {"character": "The Fool", "hp": 65, "max_hp": 94, "energy": 3, "hand": [_make_card("SKY_SHOT", "Sky Shot+", idx=0, is_upgraded=True)]},
        }
        step_busy = execute_turn_plan_step(st_busy, api_post_fn=lambda p: {"status": "ok"}, session_cache=cache, combat_mode="smart")
        self.assertEqual(step_busy, {"kind": "STEP"})
        self.assertIsNotNone(cache.get_combat_decision("combat_turn_plan", "active"))

        # 2. Trick Shot + Razor Tooth upgrades in-hand returning copy without NEW_CARD_INFO or mismatch
        cache.consume_combat_decision("combat_turn_plan", "active")
        trick_0 = _make_card("TRICK_SHOT", "Trick Shot", cost=1, desc="Shoot an Arrow to deal 12 damage and return this card to your Hand.", idx=0, is_upgraded=False)
        trick_1 = _make_card("TRICK_SHOT", "Trick Shot+", cost=1, desc="Shoot an Arrow to deal 16 damage and return this card to your Hand.", idx=0, is_upgraded=True)
        posted_tp = []
        cache.set_combat_decision("combat_turn_plan", "active", {
            "steps": [
                {"action": "play_card", "card_id": "TRICK_SHOT", "upgraded": False, "target_id": "QUEEN_0"},
                {"action": "play_card", "card_id": "TRICK_SHOT", "upgraded": False, "target_id": "QUEEN_0"},
            ],
            "source": "agent",
            "round": 1,
            "expected_snapshot": None,
        })
        st_t1 = {
            "state_type": "boss",
            "run": {"act": 3, "floor": 48},
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy]},
            "player": {"character": "The Fool", "hp": 65, "max_hp": 94, "energy": 3, "hand": [trick_0], "relics": [{"id": "RAZOR_TOOTH", "name": "Razor Tooth"}], "draw_pile": [], "discard_pile": []},
        }
        r1 = execute_turn_plan_step(st_t1, api_post_fn=lambda p: (posted_tp.append(p), {"status": "ok"})[1], session_cache=cache, combat_mode="smart")
        self.assertEqual(r1, {"kind": "STEP"})
        st_t2 = {
            "state_type": "boss",
            "run": {"act": 3, "floor": 48},
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy]},
            "player": {"character": "The Fool", "hp": 65, "max_hp": 94, "energy": 2, "hand": [trick_1], "relics": [{"id": "RAZOR_TOOTH", "name": "Razor Tooth"}], "draw_pile": [], "discard_pile": []},
        }
        r2 = execute_turn_plan_step(st_t2, api_post_fn=lambda p: (posted_tp.append(p), {"status": "ok"})[1], session_cache=cache, combat_mode="smart")
        self.assertEqual(r2, {"kind": "STEP"})
        self.assertEqual(len(posted_tp), 2)

        # 3. Whistling Arrows returning from discard on Shot does not trigger NEW_CARD_INFO mid-plan
        cache.consume_combat_decision("combat_turn_plan", "active")
        sky_c = _make_card("SKY_SHOT", "Sky Shot+", cost=1, desc="Shoot an Arrow to deal 30 damage.", idx=0, is_upgraded=True)
        wrest_c = _make_card("WREST", "Wrest+", ctype="Skill", cost=0, desc="If the enemy is Impaled, Dislodge and draw 2 cards.", idx=1, is_upgraded=True)
        whist_c = _make_card("WHISTLING_ARROWS", "Whistling Arrows+", ctype="Skill", cost=0, desc="Gain 5 Block. Whenever you Shoot an Arrow, return this to your Hand from the Discard Pile.", idx=2, target_type="Self", is_upgraded=True)
        posted_w = []
        cache.set_combat_decision("combat_turn_plan", "active", {
            "steps": [
                {"action": "play_card", "card_id": "SKY_SHOT", "target_id": "QUEEN_0"},
                {"action": "play_card", "card_id": "WREST", "target_id": "QUEEN_0"},
            ],
            "source": "agent",
            "round": 2,
            "expected_snapshot": None,
        })
        st_w1 = {
            "state_type": "boss",
            "run": {"act": 3, "floor": 48},
            "battle": {"round": 2, "is_play_phase": True, "enemies": [enemy]},
            "player": {"character": "The Fool", "hp": 65, "max_hp": 94, "energy": 3, "hand": [sky_c, wrest_c], "draw_pile": [], "discard_pile": [whist_c]},
        }
        rw1 = execute_turn_plan_step(st_w1, api_post_fn=lambda p: (posted_w.append(p), {"status": "ok"})[1], session_cache=cache, combat_mode="smart")
        self.assertEqual(rw1, {"kind": "STEP"})
        st_w2 = {
            "state_type": "boss",
            "run": {"act": 3, "floor": 48},
            "battle": {"round": 2, "is_play_phase": True, "enemies": [enemy]},
            "player": {"character": "The Fool", "hp": 65, "max_hp": 94, "energy": 2, "hand": [wrest_c, whist_c], "draw_pile": [], "discard_pile": []},
        }
        rw2 = execute_turn_plan_step(st_w2, api_post_fn=lambda p: (posted_w.append(p), {"status": "ok"})[1], session_cache=cache, combat_mode="smart")
        self.assertEqual(rw2, {"kind": "STEP"})
        self.assertEqual(len(posted_w), 2)

    def test_18_pending_revive_empty_enemies_does_not_spin(self):
        cache = SessionCache(os.path.join(self.tmpdir.name, "m8_revive.json"))
        nock = _make_card("NOCK", "Nock", ctype="Skill", cost=0, desc="Gain 1 Arrow.", idx=0, target_type="Self")
        st_revive = {
            "state_type": "boss",
            "run": {"act": 3, "floor": 48},
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "in_card_play": False,
                "enemies": [],
                "has_pending_revive": True,
                "reviving_enemies": [{"id": "TEST_SUBJECT", "name": "Test Subject #C8", "is_reviving": True}],
            },
            "player": {"character": "The Fool", "hp": 77, "max_hp": 77, "energy": 0, "hand": [nock], "relics": []},
        }
        out = autoplay.dispatch_state(st_revive, api_post_fn=lambda p: {"status": "ok"}, session_cache=cache, yield_for_agent=True, combat_mode="smart")
        self.assertEqual(out["kind"], "YIELD")
        self.assertEqual(out["payload"]["yield_type"], "COMBAT_TURN_PLAN")
        self.assertEqual(out["payload"]["interrupt_reason"], "awaiting_enemy_revive")

        # Inject Nock + end_turn and ensure TurnPlan executes both without spinning on empty enemies
        posted = []
        cache.set_combat_decision("combat_turn_plan", "active", {
            "steps": [{"action": "play_card", "card_id": "NOCK"}, {"action": "end_turn", "force": False}],
            "source": "agent",
            "round": 1,
            "expected_snapshot": None,
        })
        r_nock = autoplay.dispatch_state(st_revive, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1], session_cache=cache, yield_for_agent=True, combat_mode="smart")
        self.assertEqual(r_nock["kind"], "STEP")
        st_revive_after = dict(st_revive)
        st_revive_after["player"] = {"character": "The Fool", "hp": 77, "max_hp": 77, "energy": 0, "hand": [], "relics": []}
        r_end = autoplay.dispatch_state(st_revive_after, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1], session_cache=cache, yield_for_agent=True, combat_mode="smart")
        self.assertEqual(r_end["kind"], "STEP")
        self.assertEqual([p.get("action") for p in posted], ["play_card", "end_turn"])

        # Fallback heuristic mode without has_pending_revive flag also escapes after 4 empty play-phase polls
        reset_run_history()
        heur_posted = []
        st_empty = {
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "in_card_play": False, "enemies": []},
            "player": {"character": "The Fool", "hp": 77, "max_hp": 77, "energy": 0, "hand": []},
        }
        for _ in range(4):
            handle_combat(st_empty, api_post_fn=lambda p: (heur_posted.append(p), {"status": "ok"})[1], yield_for_agent=False)
        self.assertEqual([p.get("action") for p in heur_posted], ["end_turn"])

    def test_19_architect_victory_with_zero_hp_and_journal(self):
        reset_run_history()
        st_go_missing = {
            "state_type": "game_over",
            "player": {"character": "The Fool", "hp": 0, "max_hp": 77},
            "game_over": {"message": "Run ended.", "options": ["main_menu"]},
        }
        # Decision journal entry alone resolves victory
        v1, hp1 = autoplay._resolve_game_over_victory(
            st_go_missing,
            run_hist={"events": ["Answer", "Continue", "Proceed"], "decision_journal": ["F48 Event THE_ARCHITECT: picked Proceed"]},
        )
        self.assertTrue(v1)
        self.assertEqual(hp1, 0)

        # sync_run_history_from_state sets seen_architect on THE_ARCHITECT event
        autoplay.sync_run_history_from_state({
            "state_type": "event",
            "run": {"act": 3, "floor": 48, "seed": "ARCH_SEED"},
            "event": {"id": "THE_ARCHITECT", "title": "The Architect"},
            "player": {"character": "The Fool", "hp": 77, "max_hp": 77},
        })
        self.assertTrue(autoplay.run_history.get("seen_architect"))
        res = autoplay.dispatch_state(st_go_missing, api_post_fn=lambda p: {"status": "ok"})
        self.assertEqual(res, {"kind": "GAME_OVER", "victory": True, "final_hp": 0})

    def test_20_potion_gating_prevents_full_block_flex_power_and_chip_speed(self):
        reset_run_history()
        posted_1 = []
        # Scenario 1: Act 3 F35 Devoted Sculptor R2 (HP 77/77, Block 40 vs 12 dmg -> Unblocked 0, Energy 1)
        st_sculptor = {
            "state_type": "monster",
            "act": 3,
            "floor": 35,
            "battle": {
                "round": 2,
                "is_play_phase": True,
                "enemies": [{"entity_id": "DEVOTED_SCULPTOR_0", "id": "DEVOTED_SCULPTOR", "name": "Devoted Sculptor", "hp": 110, "max_hp": 150, "block": 0, "intents": [{"type": "Attack", "label": "12"}]}],
            },
            "player": {
                "character": "The Fool",
                "hp": 77,
                "max_hp": 77,
                "block": 40,
                "energy": 1,
                "max_potion_slots": 5,
                "potions": [
                    {"slot": 0, "id": "FLEX_POTION", "name": "Flex Potion", "description": "Gain 5 Strength. At the end of your turn, lose 5 Strength.", "can_use_in_combat": True, "target_type": "Self"},
                    {"slot": 1, "id": "POWER_POTION", "name": "Power Potion", "description": "Choose 1 of 3 random Power cards to add into your Hand.", "can_use_in_combat": True, "target_type": "Self"},
                ],
                "hand": [_make_card("HOBBLING_SHOT", "Hobbling Shot", cost=1, desc="Shoot an Arrow to deal 9 damage.", idx=0)],
            },
        }
        handle_combat(st_sculptor, api_post_fn=lambda p: (posted_1.append(p), {"status": "ok"})[1], yield_for_agent=False)
        self.assertFalse(any(p.get("action") == "use_potion" for p in posted_1))

        # Scenario 2: Act 1 F2 Slimes R2 (HP 77/77, Block 0 vs 8 dmg, Defend=5 in hand -> 3 chip)
        reset_run_history()
        posted_2 = []
        st_slimes = {
            "state_type": "monster",
            "act": 1,
            "floor": 2,
            "battle": {
                "round": 2,
                "is_play_phase": True,
                "enemies": [{"entity_id": "LEAF_SLIME_0", "id": "LEAF_SLIME", "name": "Leaf Slime", "hp": 25, "max_hp": 30, "block": 0, "intents": [{"type": "Attack", "label": "8"}]}],
            },
            "player": {
                "character": "The Fool",
                "hp": 77,
                "max_hp": 77,
                "block": 0,
                "energy": 3,
                "max_potion_slots": 3,
                "potions": [
                    {"slot": 0, "id": "SPEED_POTION", "name": "Speed Potion", "description": "Gain 5 Dexterity. At the end of your turn, lose 5 Dexterity.", "can_use_in_combat": True, "target_type": "Self"},
                ],
                "hand": [
                    _make_card("DEFEND_FOOL", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self"),
                    _make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=1),
                ],
            },
        }
        handle_combat(st_slimes, api_post_fn=lambda p: (posted_2.append(p), {"status": "ok"})[1], yield_for_agent=False)
        self.assertFalse(any(p.get("action") == "use_potion" for p in posted_2))

        # Scenario 3: smart-mode mid-turn fallback after TurnPlan acted in same round skips proactive potions
        reset_run_history()
        cache3 = SessionCache(os.path.join(self.tmpdir.name, "m8_smart_pot.json"))
        autoplay.run_history["_turn_plan_acted_round"] = 1
        posted_3 = []
        st_mid = {
            "state_type": "monster",
            "act": 1,
            "floor": 4,
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [{"entity_id": "GRAVE_MOTH_0", "id": "GRAVE_MOTH", "name": "Grave Moth", "hp": 45, "max_hp": 45, "block": 0, "intents": [{"type": "Attack", "label": "10"}]}],
            },
            "player": {
                "character": "The Fool",
                "hp": 77,
                "max_hp": 77,
                "block": 0,
                "energy": 2,
                "max_potion_slots": 3,
                "potions": [
                    {"slot": 0, "id": "FIRE_POTION", "name": "Fire Potion", "description": "Deal 20 damage.", "can_use_in_combat": True, "target_type": "AnyEnemy"},
                    {"slot": 1, "id": "FLEX_POTION", "name": "Flex Potion", "description": "Gain 5 Strength. At the end of your turn, lose 5 Strength.", "can_use_in_combat": True, "target_type": "Self"},
                ],
                "hand": [_make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=0)],
            },
        }
        autoplay.dispatch_state(st_mid, api_post_fn=lambda p: (posted_3.append(p), {"status": "ok"})[1], session_cache=cache3, yield_for_agent=True, combat_mode="smart")
        self.assertFalse(any(p.get("action") == "use_potion" for p in posted_3))

    def test_21_rest_site_empty_options_transition_does_not_yield(self):
        reset_run_history()
        posted = []
        api = lambda p: (posted.append(dict(p)), {"status": "ok"})[1]
        anim_state = {
            "state_type": "rest_site",
            "rest_site": {"can_proceed": False, "options": []},
            "player": {"hp": 77, "max_hp": 77, "gold": 100},
        }
        res1 = handle_rest_site(anim_state, api_post_fn=api, yield_for_agent=True)
        self.assertIsNone(res1)
        self.assertEqual(posted, [])

        done_state = {
            "state_type": "rest_site",
            "rest_site": {"can_proceed": True, "options": []},
            "player": {"hp": 77, "max_hp": 77, "gold": 100},
        }
        res2 = handle_rest_site(done_state, api_post_fn=api, yield_for_agent=True)
        self.assertIsNone(res2)
        self.assertEqual(posted, [{"action": "proceed"}])

        # Circuit breaker after 15 consecutive empty polls exposes state
        for _ in range(15):
            r_cb = handle_rest_site(anim_state, api_post_fn=api, yield_for_agent=True)
        self.assertIsInstance(r_cb, dict)
        self.assertEqual(r_cb["status"], "YIELD_FOR_AGENT")
        self.assertEqual(r_cb["options"], [])

    def test_22_hard_to_kill_vs_hardened_shell_and_pen_nib_kusarigama(self):
        reset_run_history()
        # 1. Exoskeleton with HARD_TO_KILL 9 at 18 HP: 1-hit 23 dmg is NOT lethal, 2-hit 12x2 IS lethal
        exo = _make_enemy("EXO_0", "Exoskeleton", hp=18, max_hp=40)
        exo["statuses"] = [{"id": "HARD_TO_KILL_POWER", "name": "Hard to Kill", "amount": 9}]
        big_hit = _make_card("FOOLISH_SHOT", "Foolish Shot", cost=1, desc="Shoot an Arrow to deal 23 damage.", idx=0)
        st_1hit = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [exo]},
            "player": {"character": "The Fool", "hp": 70, "max_hp": 77, "block": 0, "energy": 3, "arrows": 3, "hand": [big_hit]},
        }
        adv_1 = build_combat_advisor(st_1hit)
        self.assertFalse(adv_1["has_guaranteed_lethal"])
        is_l_1, _, _, _, _ = solve_lethal_knapsack([big_hit], 3, 0, exo, player=st_1hit["player"])
        self.assertFalse(is_l_1)

        multi_hit = _make_card("WHISTLING_ARROWS", "Whistling Arrows", cost=1, desc="Deal 12 damage 2 times.", idx=0)
        st_2hit = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [exo]},
            "player": {"character": "The Fool", "hp": 70, "max_hp": 77, "block": 0, "energy": 3, "arrows": 3, "hand": [multi_hit]},
        }
        adv_2 = build_combat_advisor(st_2hit)
        self.assertTrue(adv_2["has_guaranteed_lethal"])
        is_l_2, _, _, _, _ = solve_lethal_knapsack([multi_hit], 3, 0, exo, player=st_2hit["player"])
        self.assertTrue(is_l_2)

        # 2. Skulking Colony with HARDENED_SHELL 15 at 25 HP: 20 + 20 = 40 raw dmg cannot kill through 15/turn cap
        colony = _make_enemy("COLONY_0", "Skulking Colony", hp=25, max_hp=60)
        colony["statuses"] = [{"id": "HARDENED_SHELL_POWER", "name": "Hardened Shell", "amount": 15}]
        atk_a = _make_card("HEAVY_SHOT", "Heavy Shot", cost=1, desc="Deal 20 damage.", idx=0)
        atk_b = _make_card("WAH_KI", "Wah Ki", cost=1, desc="Deal 20 damage.", idx=1)
        st_col = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [colony]},
            "player": {"character": "The Fool", "hp": 70, "max_hp": 77, "block": 0, "energy": 3, "hand": [atk_a, atk_b]},
        }
        adv_col = build_combat_advisor(st_col)
        self.assertFalse(adv_col["has_guaranteed_lethal"])

        # 3. Pen Nib counter==9 at turn start: hand descriptions already have 2x baked in!
        # Snapshot Strike (12) + Heavy Strike (28): best order Heavy Strike (28) + Strike (12//2=6) = 34 dmg (NOT 62 or 38)
        e_35 = _make_enemy("E35", "Grave Moth", hp=35, max_hp=50)
        p_nib_player = {
            "character": "The Fool",
            "hp": 70,
            "max_hp": 77,
            "block": 0,
            "energy": 2,
            "relics": [{"id": "PEN_NIB", "name": "Pen Nib", "counter": 9}],
            "hand": [
                _make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 12 damage.", idx=0),
                _make_card("HEAVY_STRIKE", "Heavy Strike", cost=1, desc="Deal 28 damage.", idx=1),
            ],
        }
        adv_nib = build_combat_advisor({"state_type": "monster", "battle": {"round": 1, "is_play_phase": True, "enemies": [e_35]}, "player": p_nib_player})
        self.assertFalse(adv_nib["has_guaranteed_lethal"])
        e_34 = _make_enemy("E34", "Grave Moth", hp=34, max_hp=50)
        adv_nib_34 = build_combat_advisor({"state_type": "monster", "battle": {"round": 1, "is_play_phase": True, "enemies": [e_34]}, "player": p_nib_player})
        self.assertTrue(adv_nib_34["has_guaranteed_lethal"])
        self.assertEqual(adv_nib_34["lethal_sequence"][0]["card_id"], "HEAVY_STRIKE")

        # 4. Kusarigama counter==2 fires ONCE (+6), never twice (+12): 10 + 6 + 6 = 22 < 25 HP
        e_25 = _make_enemy("E25", "Soul Fysh", hp=25, max_hp=120)
        p_kusa_player = {
            "character": "The Fool",
            "hp": 70,
            "max_hp": 77,
            "block": 0,
            "energy": 2,
            "relics": [{"id": "KUSARIGAMA", "name": "Kusarigama", "counter": 2}],
            "hand": [
                _make_card("STEADY_CADENCE", "Steady Cadence", cost=1, desc="Deal 10 damage. Draw 1 card for each Melody you have.", idx=0),
                _make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=1),
            ],
        }
        adv_kusa = build_combat_advisor({"state_type": "monster", "battle": {"round": 6, "is_play_phase": True, "enemies": [e_25]}, "player": p_kusa_player})
        self.assertFalse(adv_kusa["has_guaranteed_lethal"])

    def test_23_liquid_memories_free_play_card_select_and_bound_miss_warning(self):
        reset_run_history()
        cache = SessionCache(os.path.join(self.tmpdir.name, "m8_lm.json"))
        enemy_50 = _make_enemy("BYRDONIS_0", "Byrdonis", hp=50, max_hp=90)
        enemy_50["statuses"] = [{"id": "IMPALED_POWER", "name": "Impaled", "amount": 1}]
        lm_potion = {
            "slot": 1,
            "id": "LIQUID_MEMORIES",
            "name": "Liquid Memories",
            "description": "Put a card from your Discard Pile into your Hand. It's free to play this turn.",
            "can_use_in_combat": True,
            "target_type": "AnyPlayer",
        }
        combat_state = {
            "state_type": "elite",
            "act": 3,
            "floor": 45,
            "battle": {"round": 4, "is_play_phase": True, "enemies": [enemy_50]},
            "player": {"character": "The Fool", "hp": 63, "max_hp": 77, "block": 0, "energy": 1, "potions": [lm_potion], "hand": []},
        }
        cache.set_combat_decision("combat_turn_plan", "active", {"steps": [{"action": "use_potion", "slot": 1}], "source": "agent", "round": 4})
        posted_pot = []
        step_res = execute_turn_plan_step(combat_state, api_post_fn=lambda p: (posted_pot.append(dict(p)), {"status": "ok"})[1], session_cache=cache)
        self.assertEqual(step_res, {"kind": "STEP"})
        self.assertTrue(autoplay.run_history.get("pending_combat_free_select"))

        wah_cho_ki = _make_card("WAH_CHO_KI", "Wah Cho Ki", cost=1, desc="Deal 12 damage.", idx=0)
        wah_symphony = _make_card("WAH_SYMPHONY", "Wah Symphony+", cost=2, desc="Deal 78 damage.", idx=1, is_upgraded=True)
        cs_state = {
            "state_type": "card_select",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [enemy_50]},
            "player": {"character": "The Fool", "hp": 63, "max_hp": 77, "block": 0, "energy": 1, "hand": []},
            "card_select": {
                "prompt": "Choose a card from your Discard Pile.",
                "screen_type": "simple_select",
                "target_count": 1,
                "cards": [wah_cho_ki, wah_symphony],
            },
        }
        posted_cs = []
        cs_res = handle_card_select(cs_state, api_post_fn=lambda p: (posted_cs.append(dict(p)), {"status": "ok"})[1], yield_for_agent=True, session_cache=cache)
        self.assertIsNone(cs_res)
        self.assertEqual(posted_cs[0], {"action": "select_card", "index": 1})

        # OOC unmatched bound target logs warning and yields warning field
        set_ooc_binding(cache, "rest_smith", {"action": "smith", "target_card_id": "NONEXISTENT_CARD"})
        ooc_cs = {
            "state_type": "card_select",
            "player": {"character": "The Fool", "hp": 70, "max_hp": 77, "deck": [wah_cho_ki]},
            "card_select": {
                "prompt": "Choose a card to Upgrade.",
                "screen_type": "upgrade",
                "target_count": 1,
                "cards": [wah_cho_ki],
            },
        }
        y_miss = handle_card_select(ooc_cs, api_post_fn=lambda p: {"status": "ok"}, yield_for_agent=True, session_cache=cache)
        self.assertIsInstance(y_miss, dict)
        self.assertEqual(y_miss["status"], "YIELD_FOR_AGENT")
        self.assertIn("warning", y_miss)


    def test_24_act_boss_prep_profiles_and_knowledge_demon_advisory(self):
        reset_run_history()
        all_12_bosses = [
            "VANTOM_BOSS", "CEREMONIAL_BEAST_BOSS", "THE_KIN_BOSS",
            "LAGAVULIN_MATRIARCH_BOSS", "SOUL_FYSH_BOSS", "WATERFALL_GIANT_BOSS",
            "KNOWLEDGE_DEMON_BOSS", "THE_INSATIABLE_BOSS", "KAISER_CRAB_BOSS",
            "AEONGLASS_BOSS", "QUEEN_BOSS", "TEST_SUBJECT_BOSS",
        ]
        for bid in all_12_bosses:
            prof = monster_engine.get_boss_prep_profile(bid)
            self.assertIsNotNone(prof, f"Missing prep profile for {bid}")
            self.assertTrue(prof.get("summary"))

        # 1. handle_map populates route_context['boss_prep'] and yields boss_prep on multi-path map
        map_state = {
            "state_type": "map",
            "run": {"act": 2, "floor": 18},
            "map": {
                "boss": {"id": "KNOWLEDGE_DEMON_BOSS", "name": "Knowledge Demon"},
                "nodes": [],
                "next_options": [
                    {"index": 0, "col": 1, "row": 18, "type": "Monster"},
                    {"index": 1, "col": 3, "row": 18, "type": "Shop"},
                ],
            },
            "player": {"character": "The Fool", "hp": 60, "max_hp": 77, "gold": 120, "deck": []},
        }
        y_map = handle_map(map_state, api_post_fn=lambda p: {"status": "ok"}, yield_for_agent=True)
        self.assertEqual(y_map["boss"], "KNOWLEDGE_DEMON_BOSS")
        self.assertEqual(y_map["boss_prep"]["id"], "KNOWLEDGE_DEMON_BOSS")

        # Auto-selecting a map node updates run_history['route_context']['boss_prep'], exposed on card_reward
        handle_map(map_state, api_post_fn=lambda p: {"status": "ok"}, yield_for_agent=False)
        self.assertEqual(autoplay.run_history["route_context"]["act_boss"], "KNOWLEDGE_DEMON_BOSS")
        cr_state = {
            "state_type": "card_reward",
            "player": {"character": "The Fool", "hp": 60, "max_hp": 77, "deck": []},
            "card_reward": {"cards": [_make_card("DEFEND_TEST", "Iron Shield", ctype="Skill", cost=1, desc="Gain 12 Block.", idx=0)]},
        }
        y_cr = handle_card_reward(cr_state, api_post_fn=lambda p: {"status": "ok"}, yield_for_agent=True)
        self.assertEqual(y_cr["route_context"]["boss_prep"]["id"], "KNOWLEDGE_DEMON_BOSS")

        # 2. RestSite raises emergency heal threshold before Knowledge Demon (74% HP < 0.72 + 0.06 = 0.78 -> rests!)
        autoplay.run_history["next_node_is_boss"] = True
        autoplay.run_history["act"] = 2
        autoplay.run_history["floor"] = 32
        posted_rest = []
        rest_state = {
            "state_type": "rest_site",
            "run": {"act": 2, "floor": 32},
            "player": {"character": "The Fool", "hp": 57, "max_hp": 77},
            "rest_site": {
                "options": [
                    {"index": 0, "id": "HEAL", "name": "Rest", "is_enabled": True},
                    {"index": 1, "id": "SMITH", "name": "Smith", "is_enabled": True},
                ]
            },
        }
        handle_rest_site(rest_state, api_post_fn=lambda p: (posted_rest.append(dict(p)), {"status": "ok"})[1], yield_for_agent=False)
        self.assertEqual(posted_rest, [{"action": "choose_rest_option", "index": 0}])

        # 3. Knowledge Demon Curse of Knowledge in combat: Disintegration vs Sloth
        disint_card = _make_card("DISINTEGRATION", "Disintegration", ctype="Status", cost=0, desc="At the end of your turn, take 7 damage.", idx=0)
        sloth_card = _make_card("SLOTH", "Sloth", ctype="Status", cost=0, desc="You cannot play more than 3 cards each turn.", idx=1)
        kd_enemy = _make_enemy("KD_0", "Knowledge Demon", hp=320, max_hp=379)
        heavy_deck = [
            _make_card("HEAVY_SHOT", "Heavy Shot", ctype="Attack", cost=2, desc="Deal 18 damage."),
            _make_card("STEADY_GUARD", "Steady Guard", ctype="Skill", cost=2, desc="Gain 16 Block."),
            _make_card("STRIKE_FOOL", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage."),
            _make_card("DEFEND_FOOL", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block."),
        ]
        cs_kd = {
            "state_type": "card_select",
            "battle": {"round": 5, "is_play_phase": False, "enemies": [kd_enemy]},
            "player": {"character": "The Fool", "hp": 46, "max_hp": 77, "energy": 3, "deck": heavy_deck},
            "card_select": {"prompt": "Make your choice.", "screen_type": "choose", "target_count": 1, "cards": [disint_card, sloth_card]},
        }
        y_kd = handle_card_select(cs_kd, api_post_fn=lambda p: {"status": "ok"}, yield_for_agent=True)
        self.assertEqual(y_kd["yield_type"], "COMBAT_GENERATED_CARD_CHOICE")
        self.assertTrue(y_kd["curse_of_knowledge_advisory"]["is_curse_of_knowledge"])
        self.assertEqual(y_kd["curse_of_knowledge_advisory"]["recommended_id"], "SLOTH")

        # Auto-resolve (heuristic mode) picks Sloth (index 1) over Disintegration at low HP
        posted_kd = []
        handle_card_select(cs_kd, api_post_fn=lambda p: (posted_kd.append(dict(p)), {"status": "ok"})[1], yield_for_agent=False)
        self.assertEqual(posted_kd[0], {"action": "select_card", "index": 1})

        # Combat advisor surfaces Knowledge Demon cycle warning
        adv_kd = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [kd_enemy]},
            "player": {"character": "The Fool", "hp": 60, "max_hp": 77, "energy": 3, "hand": [_make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.")]},
        })
        self.assertTrue(any("Knowledge Demon cycle" in w for w in adv_kd["warnings"]))

    def test_25_ooc_cost_efficiency_energy_curve_and_zero_cost_opportunity(self):
        reset_run_history()
        autoplay.run_history["character"] = "Ironclad"
        autoplay.run_history["floor"] = 10
        autoplay.run_history["act"] = 1

        # 1. Non-damage/block scaling normalization: 1-cost +2 Str beats 3-cost +2 Str
        p_1cost = _make_card("LEAN_POWER", "Lean Power", ctype="Power", cost=1, desc="Gain 2 Strength.")
        p_3cost = _make_card("CLUNKY_POWER", "Clunky Power", ctype="Power", cost=3, desc="Gain 2 Strength.")
        self.assertGreater(evaluate_card(p_1cost, deck=[], character="Ironclad"), evaluate_card(p_3cost, deck=[], character="Ironclad") + 10.0)

        # 2. Energy curve congestion: heavy 2-cost deck penalizes extra 2-cost non-energy card vs lean deck,
        #    and energy relic (Blessed Antler) relieves congestion penalty
        heavy_deck = [
            _make_card(f"HEAVY_{i}", f"Heavy {i}", ctype="Attack", cost=2, desc="Deal 14 damage.")
            for i in range(6)
        ] + [
            _make_card(f"STRIKE_IRONCLAD_{i}", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.")
            for i in range(4)
        ]
        lean_deck = [
            _make_card(f"STRIKE_IRONCLAD_{i}", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.")
            for i in range(5)
        ] + [
            _make_card(f"DEFEND_IRONCLAD_{i}", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.")
            for i in range(5)
        ]
        cand_2cost = _make_card("HEAVY_CLEAVE_SYN", "Heavy Attack", ctype="Attack", cost=2, desc="Deal 15 damage.")
        sc_heavy = evaluate_card(cand_2cost, deck=heavy_deck, character="Ironclad", relics=[])
        sc_lean = evaluate_card(cand_2cost, deck=lean_deck, character="Ironclad", relics=[])
        sc_heavy_relic = evaluate_card(
            cand_2cost,
            deck=heavy_deck,
            character="Ironclad",
            relics=[{"id": "BLESSED_ANTLER", "name": "Blessed Antler", "description": "At the start of each turn, gain 1 Energy."}],
        )
        self.assertLess(sc_heavy, sc_lean)
        self.assertGreater(sc_heavy_relic, sc_heavy)

        # Energy-gen card gets boosted when deck is heavy
        cand_egen = _make_card("BLOODLETTING", "Bloodletting", ctype="Skill", cost=1, desc="Gain 2 Energy.")
        self.assertGreater(
            evaluate_card(cand_egen, deck=heavy_deck, character="Ironclad"),
            evaluate_card(cand_egen, deck=lean_deck, character="Ironclad"),
        )

        # 3. 0-cost draw-slot opportunity cost: low-draw deck with 0-cost cards (and vs Knowledge Demon)
        #    penalizes pure 0-cost filler, while draw-heavy deck values 0-cost velocity
        low_draw_0c_deck = [
            _make_card(f"ZERO_{i}", f"Zero {i}", ctype="Attack", cost=0, desc="Deal 4 damage.")
            for i in range(3)
        ] + lean_deck[:7]
        high_draw_deck = [
            _make_card(f"DRAW_{i}", f"Draw {i}", ctype="Skill", cost=1, desc="Draw 2 cards. Gain 5 Block.")
            for i in range(4)
        ] + lean_deck[:6]
        zero_filler = _make_card("SCRATCH_ZERO", "Scratch Zero", ctype="Attack", cost=0, desc="Deal 4 damage.")
        autoplay.run_history["act_boss"] = "KNOWLEDGE_DEMON_BOSS"
        sc_0_kd = evaluate_card(zero_filler, deck=low_draw_0c_deck, character="Ironclad")
        autoplay.run_history["act_boss"] = ""
        sc_0_draw = evaluate_card(zero_filler, deck=high_draw_deck, character="Ironclad")
        self.assertLess(sc_0_kd, sc_0_draw - 8.0)

    def test_26_combat_energy_gain_beam_and_stage1_sequencing(self):
        reset_run_history()
        # 1. Double Energy+ (idx 0, 0-cost) + Adrenaline (idx 1, 0-cost) + Heavy Blow (2-cost, 24 dmg) at energy=0 vs 24 HP
        #    Stage 1 must NOT fire Double Energy+ at 0 energy; Beam Search & Stage 1 must play Adrenaline first -> Double Energy+ -> Heavy Blow!
        dbl_e = _make_card("DOUBLE_ENERGY", "Double Energy+", ctype="Skill", cost=0, desc="Double your Energy.", idx=0, is_upgraded=True)
        adr = _make_card("ADRENALINE", "Adrenaline", ctype="Skill", cost=0, desc="Gain 1 Energy. Draw 1 card.", idx=1)
        heavy = _make_card("HEAVY_BLOW_SYN", "Heavy Blow", ctype="Attack", cost=2, desc="Deal 24 damage.", idx=2)
        en_24 = _make_enemy("E24", "Grave Moth", hp=24, max_hp=50)
        st_dbl = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [en_24]},
            "player": {"character": "Defect", "hp": 60, "max_hp": 70, "block": 0, "energy": 0, "hand": [dbl_e, adr, heavy], "draw_pile": [], "discard_pile": []},
        }
        posted_dbl = []
        handle_combat(st_dbl, api_post_fn=lambda p: (posted_dbl.append(dict(p)), {"status": "ok"})[1], yield_for_agent=False)
        self.assertEqual(posted_dbl[0]["action"], "play_card")
        self.assertEqual(posted_dbl[0]["card_index"], 1)  # Adrenaline, NOT Double Energy+ at idx 0

        adv_dbl = build_combat_advisor(st_dbl)
        self.assertTrue(adv_dbl["has_guaranteed_lethal"])
        self.assertEqual([s["card_id"] for s in adv_dbl["lethal_sequence"] if s["action"] == "play_card"], ["ADRENALINE", "DOUBLE_ENERGY", "HEAVY_BLOW_SYN"])

        # 2. Turbo wasted side-effect guard: at 3 energy with only Strike(1-cost), Turbo is NOT played pointlessly
        turbo = _make_card("TURBO", "Turbo", ctype="Skill", cost=0, desc="Gain 2 Energy. Add a Void into your discard pile.", idx=0)
        strike = _make_card("STRIKE_DEFECT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1)
        en_20 = _make_enemy("E20", "Grave Moth", hp=20, max_hp=50)
        adv_turbo_waste = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [en_20]},
            "player": {"character": "Defect", "hp": 60, "max_hp": 70, "block": 0, "energy": 3, "hand": [turbo, strike]},
        })
        played_ids_waste = [s["card_id"] for s in adv_turbo_waste["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(played_ids_waste, ["STRIKE_DEFECT"])

        # 3. Next-turn energy valuation: Charge Battery (7 blk + 1E next turn) beats Defend+ (8 blk) vs 6 incoming dmg
        chg_bat = _make_card("CHARGE_BATTERY", "Charge Battery", ctype="Skill", cost=1, desc="Gain 7 Block. Gain 1 Energy next turn.", idx=0)
        dfn_plus = _make_card("DEFEND_DEFECT", "Defend+", ctype="Skill", cost=1, desc="Gain 8 Block.", idx=1, is_upgraded=True)
        en_atk6 = _make_enemy("E6", "Louse Progenitor", hp=30, max_hp=30, dmg=6)
        adv_next_e = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [en_atk6]},
            "player": {"character": "Defect", "hp": 60, "max_hp": 70, "block": 0, "energy": 1, "hand": [dfn_plus, chg_bat]},
        })
        played_next_e = [s["card_id"] for s in adv_next_e["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(played_next_e, ["CHARGE_BATTERY"])

        # 4. Beam pruning protection in a wide hand: Turbo (0-cost +2E) unlocks two 2-cost heavies at energy=2
        wide_hand = [
            _make_card(f"STRIKE_W_{i}", f"Strike {i}", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=i)
            for i in range(4)
        ] + [
            _make_card(f"DEFEND_W_{i}", f"Defend {i}", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=4 + i)
            for i in range(3)
        ] + [
            _make_card("TURBO", "Turbo", ctype="Skill", cost=0, desc="Gain 2 Energy. Add a Void into your discard pile.", idx=7),
            _make_card("HEAVY_A", "Heavy A", ctype="Attack", cost=2, desc="Deal 20 damage.", idx=8),
            _make_card("HEAVY_B", "Heavy B", ctype="Attack", cost=2, desc="Deal 20 damage.", idx=9),
        ]
        en_40 = _make_enemy("E40", "Spiny Toad", hp=40, max_hp=40)
        adv_wide = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [en_40]},
            "player": {"character": "Defect", "hp": 60, "max_hp": 70, "block": 0, "energy": 2, "hand": wide_hand},
        })
        self.assertTrue(adv_wide["has_guaranteed_lethal"])
        self.assertIn("TURBO", [s["card_id"] for s in adv_wide["lethal_sequence"] if s["action"] == "play_card"])

    def test_27_fool_encore_cho_firm_melody_and_architect_fixes(self):
        reset_run_history()
        # 1. ENCORE_POWER remaining play cap ("1 more card") vs cards_played_this_turn
        rem_1, _ = get_remaining_card_play_limit(
            {
                "cards_played_this_turn": 2,
                "statuses": [{"id": "ENCORE_POWER", "name": "Encore", "amount": 1, "description": "You can only play 1 more card this turn."}],
            }
        )
        self.assertEqual(rem_1, 1)
        rem_0, _ = get_remaining_card_play_limit(
            {
                "cards_played_this_turn": 3,
                "statuses": [{"id": "ENCORE_POWER", "name": "Encore", "amount": 0, "description": "You can only play 0 more cards this turn."}],
            }
        )
        self.assertEqual(rem_0, 0)

        # 2. Encore+ in hand constrains beam search & knapsack: never plans >1 card after Encore+
        encore = _make_card("ENCORE", "Encore+", ctype="Skill", cost=0, desc="Gain [fool_energy_icon.png]. Draw 3 cards. You can only play 1 more card this turn.", idx=0, target_type="Self", is_upgraded=True)
        hammer = _make_card("WAH_HAMMER", "Wah Hammer+", ctype="Attack", cost=1, desc="Deal 11 damage.", idx=1, is_upgraded=True)
        rshot = _make_card("RAIN_SHOT", "Rain Shot+", ctype="Attack", cost=1, desc="Shoot an Arrow to deal 4 damage 3 times.", idx=2, is_upgraded=True)
        strike_f = _make_card("STRIKE_FOOL", "Strike+", ctype="Attack", cost=1, desc="Deal 9 damage.", idx=3, is_upgraded=True)
        en_45 = _make_enemy("E45", "Waterfall Giant", hp=45, max_hp=100, dmg=10)
        adv_enc = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [en_45]},
            "player": {
                "character": "The Fool",
                "hp": 70,
                "max_hp": 80,
                "block": 0,
                "energy": 3,
                "hand": [encore, hammer, rshot, strike_f],
                "draw_pile": [],
                "discard_pile": [],
                "statuses": [],
                "relics": [],
            },
        })
        self.assertFalse(adv_enc["has_guaranteed_lethal"])
        rec_ids_enc = [s["card_id"] for s in adv_enc["recommended_sequence"] if s["action"] == "play_card"]
        if "ENCORE" in rec_ids_enc:
            self.assertLessEqual(len(rec_ids_enc) - rec_ids_enc.index("ENCORE") - 1, 1)
        self.assertNotEqual(rec_ids_enc[0], "ENCORE")

        # 2b. At 0 energy, Encore+ (+1E = 1E) -> Card A (1E, 11 dmg, +1E) still cannot chain Card B (1E, 10 dmg) due to Encore's 1-more-card cap
        en_20 = _make_enemy("E20", "Waterfall Giant", hp=20, max_hp=100, dmg=10)
        atk_refund = _make_card("REFUND_ATK", "Flying Knee+", ctype="Attack", cost=1, desc="Deal 11 damage. Gain [fool_energy_icon.png].", idx=1)
        atk_follow = _make_card("FOLLOW_ATK", "Strike+", ctype="Attack", cost=1, desc="Deal 10 damage.", idx=2)
        adv_enc_0e = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [en_20]},
            "player": {
                "character": "The Fool",
                "hp": 70,
                "max_hp": 80,
                "block": 0,
                "energy": 0,
                "hand": [encore, atk_refund, atk_follow],
                "draw_pile": [],
                "discard_pile": [],
                "statuses": [],
                "relics": [],
            },
        })
        self.assertFalse(adv_enc_0e["has_guaranteed_lethal"])
        rec_ids_0e = [s["card_id"] for s in adv_enc_0e["recommended_sequence"] if s["action"] == "play_card"]
        if "ENCORE" in rec_ids_0e:
            self.assertLessEqual(len(rec_ids_0e) - rec_ids_0e.index("ENCORE") - 1, 1)

        # 2c. Active ENCORE_POWER (amount=1) caps advisor to 1 card even with 3 Energy
        adv_enc_active = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [en_20]},
            "player": {
                "character": "The Fool",
                "hp": 70,
                "max_hp": 80,
                "block": 0,
                "energy": 3,
                "hand": [hammer, rshot, strike_f],
                "draw_pile": [],
                "discard_pile": [],
                "statuses": [{"id": "ENCORE_POWER", "name": "Encore", "amount": 1, "description": "You can only play 1 more card this turn."}],
                "relics": [],
            },
        })
        self.assertFalse(adv_enc_active["has_guaranteed_lethal"])
        self.assertEqual(len([s for s in adv_enc_active["recommended_sequence"] if s["action"] == "play_card"]), 1)
        # 3. Cho Firm+ ordered BEFORE Rain Shot+ when 1 Arrow is available (16 Block vs 8 Block)
        cho_firm = _make_card("CHO_FIRM", "Cho Firm+", ctype="Skill", cost=1, desc="Gain 8 Block. If you have an Arrow, gain Block an additional time.", idx=0, target_type="Self", is_upgraded=True)
        rshot_2 = _make_card("RAIN_SHOT", "Rain Shot+", ctype="Attack", cost=1, desc="Shoot an Arrow to deal 4 damage 3 times.", idx=1, is_upgraded=True)
        en_atk16 = _make_enemy("E16", "Axebot", hp=60, max_hp=60, dmg=16)
        adv_cho = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [en_atk16]},
            "player": {
                "character": "The Fool",
                "hp": 70,
                "max_hp": 80,
                "block": 0,
                "energy": 2,
                "hand": [rshot_2, cho_firm],
                "statuses": [],
                "relics": [],
            },
        })
        rec_cho = [s["card_id"] for s in adv_cho["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(rec_cho, ["CHO_FIRM", "RAIN_SHOT"])
        self.assertEqual(adv_cho["est_unblocked"], 0)

        # 4. Melody synergy: Wah Cho+ + Ki Hop+ drops Coda+ cost from 6 to 0 and boosts Rhythm Strike+ to 4 hits
        wah_cho = _make_card("WAH_CHO", "Wah Cho+", ctype="Skill", cost=0, desc="Gain 6 Block.", idx=0, target_type="Self", is_upgraded=True)
        ki_hop = _make_card("KI_HOP", "Ki Hop+", ctype="Attack", cost=1, desc="Deal 9 damage.", idx=1, is_upgraded=True)
        coda = _make_card("CODA", "Coda+", ctype="Attack", cost=6, desc="Costs 2 less for each Melody you have. Deal 58 damage.", idx=2, is_upgraded=True)
        rhythm = _make_card("RHYTHM_STRIKE", "Rhythm Strike+", ctype="Attack", cost=0, desc="Deal 5 damage. Hits an additional time for each Melody you have. (Hits 1 times)", idx=3, is_upgraded=True)
        en_85 = _make_enemy("E85", "Aeonglass", hp=85, max_hp=500, dmg=20)
        adv_mel = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [en_85]},
            "player": {
                "character": "The Fool",
                "hp": 70,
                "max_hp": 80,
                "block": 0,
                "energy": 1,
                "hand": [coda, rhythm, wah_cho, ki_hop],
                "statuses": [],
                "relics": [],
            },
        })
        self.assertTrue(adv_mel["has_guaranteed_lethal"])
        mel_seq = [s["card_id"] for s in adv_mel["lethal_sequence"] if s["action"] == "play_card"]
        self.assertIn("CODA", mel_seq)
        self.assertLess(mel_seq.index("WAH_CHO"), mel_seq.index("CODA"))
        self.assertLess(mel_seq.index("KI_HOP"), mel_seq.index("CODA"))

        # 5. Crystalline Euphoria potion scoring (>70 tier)
        ce_score = evaluate_potion_quality({
            "id": "CRYSTALLINE_EUPHORIA",
            "name": "Crystalline Euphoria",
            "description": "Add 3 Joy into your Hand. Fill your Hand with Sadness.",
        }, character="The Fool")
        self.assertGreaterEqual(ce_score, 75)

        # 6. Apotheosis+ & Motif+ execute cleanly in a single TurnPlan without NEW_CARD_INFO or mismatch
        cache = SessionCache(cache_path=self.cache_path)
        cache.sync_seed("M8_FOOL_PLAN")
        apo = _make_card("APOTHEOSIS", "Apotheosis+", ctype="Skill", cost=1, desc="Innate. Upgrade ALL your cards. Exhaust.", idx=0, target_type="Self", is_upgraded=True)
        motif = _make_card("MOTIF", "Motif+", ctype="Power", cost=1, desc="Whenever you gain a Melody, draw 1 card.", idx=1, target_type="Self", is_upgraded=True)
        cho_base = _make_card("CHO_FIRM", "Cho Firm", ctype="Skill", cost=1, desc="Gain 6 Block. If you have an Arrow, gain Block an additional time.", idx=2, target_type="Self", is_upgraded=False)
        st_p1 = {
            "state_type": "monster",
            "act": 3,
            "floor": 48,
            "battle": {"round": 1, "is_play_phase": True, "enemies": [en_85]},
            "player": {"character": "The Fool", "hp": 70, "max_hp": 80, "block": 0, "energy": 3, "hand": [apo, motif, cho_base], "draw_pile": [strike_f], "discard_pile": []},
        }
        cache.set_combat_decision("combat_turn_plan", "active", {
            "round": 1,
            "steps": [
                {"action": "play_card", "card_id": "APOTHEOSIS", "upgraded": True},
                {"action": "play_card", "card_id": "MOTIF", "upgraded": True},
                {"action": "play_card", "card_id": "CHO_FIRM", "upgraded": False},
            ],
        })
        posted_p = []
        r1 = execute_turn_plan_step(st_p1, session_cache=cache, api_post_fn=lambda p: (posted_p.append(p), {"status": "ok"})[1])
        self.assertEqual(r1, {"kind": "STEP"})
        cho_upg_live = _make_card("CHO_FIRM", "Cho Firm+", ctype="Skill", cost=1, desc="Gain 8 Block. If you have an Arrow, gain Block an additional time.", idx=1, target_type="Self", is_upgraded=True)
        motif_live = dict(motif, index=0)
        st_p2 = {
            "state_type": "monster",
            "act": 3,
            "floor": 48,
            "battle": {"round": 1, "is_play_phase": True, "enemies": [en_85]},
            "player": {"character": "The Fool", "hp": 70, "max_hp": 80, "block": 0, "energy": 2, "hand": [motif_live, cho_upg_live], "draw_pile": [strike_f], "discard_pile": [apo]},
        }
        r2 = execute_turn_plan_step(st_p2, session_cache=cache, api_post_fn=lambda p: (posted_p.append(p), {"status": "ok"})[1])
        self.assertEqual(r2, {"kind": "STEP"})
        st_p3 = {
            "state_type": "monster",
            "act": 3,
            "floor": 48,
            "battle": {"round": 1, "is_play_phase": True, "enemies": [en_85]},
            "player": {"character": "The Fool", "hp": 70, "max_hp": 80, "block": 0, "energy": 1, "hand": [dict(cho_upg_live, index=0)], "draw_pile": [strike_f], "discard_pile": [apo]},
        }
        r3 = execute_turn_plan_step(st_p3, session_cache=cache, api_post_fn=lambda p: (posted_p.append(p), {"status": "ok"})[1])
        self.assertEqual(r3, {"kind": "STEP"})
        self.assertEqual([p["card_index"] for p in posted_p], [0, 0, 0])

        # 7. THE_ARCHITECT auto-clicks without yielding and RUN_COMPLETE preserves last_alive_hp
        reset_run_history()
        arch_posts = []
        arch_state = {
            "state_type": "event",
            "run": {"act": 3, "floor": 48},
            "player": {"character": "The Fool", "hp": 80, "max_hp": 84},
            "event": {
                "event_id": "THE_ARCHITECT",
                "title": "The Architect",
                "is_ancient": False,
                "options": [{"index": 0, "title": "Proceed", "is_locked": False}],
            },
        }
        ev_res = handle_event(arch_state, api_post_fn=lambda p: (arch_posts.append(p), {"status": "ok"})[1], yield_for_agent=True)
        self.assertIsNone(ev_res)
        self.assertEqual(arch_posts, [{"action": "choose_event_option", "index": 0}])

        arch_go = {
            "state_type": "game_over",
            "run": {"act": 3, "floor": 48, "seed": "ARCH_WIN_HP"},
            "player": {"character": "The Fool", "hp": 0, "max_hp": 84},
            "game_over": {"is_victory": True},
        }
        states = [arch_state, arch_go]
        go_posts = []
        with patch.object(state_mod, "get_latest_run_data", return_value=None):
            step_res = autoplay.step_autopilot(
                mode="full_auto",
                combat_mode="smart",
                max_steps=10,
                cache_path=self.cache_path,
                recap_dir=os.path.join(self.tmpdir.name, "arch_recaps"),
                api_get_fn=lambda: states.pop(0) if states else arch_go,
                api_post_fn=lambda p: (go_posts.append(p), {"status": "ok"})[1],
            )
        self.assertEqual(step_res["status"], "RUN_COMPLETE")
        self.assertTrue(step_res["victory"])
        self.assertEqual(step_res["final_hp"], 80)
        self.assertEqual(step_res["seed"], "ARCH_WIN_HP")
        self.assertIn({"action": "menu_select", "option": "main_menu"}, go_posts)

    def test_28_epic_retrieval_impaled_countdown_and_asleep_boss_penalty(self):
        reset_run_history()
        from sts2_auto.core import combat_engine as ce

        # 1. _card_dislodges_arrow only matches unconditional Dislodgers (WREST/UPROOT/RECALL), NOT EPIC_RETRIEVAL or YAH!
        epic_base = _make_card(
            "EPIC_RETRIEVAL", "Epic Retrieval", cost=2,
            desc="Deal 15 damage. If this Dislodges an Arrow, gain [fool_energy_icon.png][fool_energy_icon.png][fool_energy_icon.png].", idx=0
        )
        epic_upg = _make_card(
            "EPIC_RETRIEVAL", "Epic Retrieval+", cost=2,
            desc="Deal 20 damage. If this Dislodges an Arrow, gain [fool_energy_icon.png][fool_energy_icon.png][fool_energy_icon.png][fool_energy_icon.png].",
            idx=0, is_upgraded=True
        )
        wrest_card = _make_card("WREST", "Wrest", ctype="Skill", cost=0, desc="If the enemy is Impaled, Dislodge and draw 2 cards.", idx=1)
        yah_card = _make_card("YAH", "Yah!", ctype="Power", cost=1, desc="The first time you Dislodge an Arrow each turn, gain 1 Energy.", idx=2, target_type="Self")
        self.assertFalse(ce._card_dislodges_arrow(epic_base))
        self.assertFalse(ce._card_dislodges_arrow(yah_card))
        self.assertTrue(ce._card_dislodges_arrow(wrest_card))
        self.assertEqual(ce._epic_retrieval_energy_gain(epic_base), 3)
        self.assertEqual(ce._epic_retrieval_energy_gain(epic_upg), 4)

        # 2. IMPALED_POWER.amount=1 is only a presence flag in STS2 v0.115.0, not one hit remaining.
        eel_28 = _make_enemy("TERROR_EEL_0", "Terror Eel", hp=28, max_hp=140, dmg=15)
        eel_28["statuses"] = [{"id": "IMPALED_POWER", "name": "Impaled", "amount": 1}]
        steady = _make_card("STEADY_CADENCE", "Steady Cadence", cost=1, desc="Deal 10 damage. Draw 1 card for each Melody you have.", idx=1)
        strike = _make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=2)
        p_eel = {
            "character": "The Fool",
            "hp": 55,
            "max_hp": 77,
            "block": 0,
            "energy": 2,
            "arrows": 0,
            "hand": [steady, strike, epic_base],
            "statuses": [],
            "relics": [],
        }
        is_l_eel, first_eel, _, _, _ = solve_lethal_knapsack(
            [steady, strike, epic_base], 2, 0, eel_28, alive_enemy_count=1, alive_enemies=[eel_28], player=p_eel
        )
        self.assertFalse(is_l_eel)
        adv_eel = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 6, "is_play_phase": True, "enemies": [eel_28]},
            "player": p_eel,
        })
        self.assertFalse(adv_eel["has_guaranteed_lethal"])

        # Upgraded Epic Retrieval+ refunds 4 Energy on Dislodge (2E - 2 + 4 = 4E remaining)
        eel_40 = _make_enemy("TERROR_EEL_0", "Terror Eel", hp=40, max_hp=140, dmg=15)
        eel_40["statuses"] = [{"id": "IMPALED_POWER", "name": "Impaled", "amount": 1}]
        heavy_10 = _make_card("STRIKE_FOOL", "Strike+", cost=1, desc="Deal 10 damage.", idx=2, is_upgraded=True)
        adv_eel_upg = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 6, "is_play_phase": True, "enemies": [eel_40]},
            "player": {**p_eel, "hand": [steady, heavy_10, epic_upg]},
        })
        self.assertFalse(adv_eel_upg["has_guaranteed_lethal"])

        # Regression: audit_v2 Fool R1 must not report a false one-hit Dislodge lethal.
        tunneler = _make_enemy("TUNNELER_WEAK", "Tunneler", hp=72, max_hp=72, dmg=0)
        tunneler["statuses"] = [
            {"id": "IMPALED_POWER", "name": "Impaled", "amount": 1},
            {"id": "VULNERABLE", "name": "Vulnerable", "amount": 2},
        ]
        sky_shot = _make_card(
            "SKY_SHOT", "Sky Shot+", cost=1,
            desc="Shoot an Arrow to deal 40 damage.", idx=0, is_upgraded=True,
        )
        wah_cho = _make_card("WAH_CHO", "Wah Cho+", cost=1, desc="Deal 12 damage.", idx=1, is_upgraded=True)
        strike_fool = _make_card("STRIKE_FOOL", "Strike+", cost=1, desc="Deal 9 damage.", idx=2, is_upgraded=True)
        self.assertFalse(solve_lethal_knapsack(
            [sky_shot, wah_cho, strike_fool], 2, 0, tunneler,
            alive_enemy_count=1, alive_enemies=[tunneler],
            player={
                "character": "The Fool", "hp": 60, "max_hp": 77, "block": 0,
                "energy": 2, "arrows": 0, "hand": [sky_shot, wah_cho, strike_fool],
                "statuses": [], "relics": [],
            },
        )[0])
        # 3. Bug 2: Impaled is a 3-hit countdown! Foolish Shot -> Epic Retrieval drops 3 -> 2 (NO Dislodge, NO +3E, NO Arrow return)
        merc_40 = _make_enemy("GREMLIN_MERC_0", "Gremlin Merc", hp=40, max_hp=55, dmg=10)
        foolish_shot = _make_card("FOOLISH_SHOT", "Foolish Shot", cost=1, desc="Shoot an Arrow to deal 15 damage.", idx=0)
        epic_1 = _make_card(
            "EPIC_RETRIEVAL", "Epic Retrieval", cost=2,
            desc="Deal 15 damage. If this Dislodges an Arrow, gain [fool_energy_icon.png][fool_energy_icon.png][fool_energy_icon.png].", idx=1
        )
        quick_shot = _make_card("QUICK_SHOT", "Quick Shot", cost=0, desc="Shoot an Arrow to deal 10 damage.", idx=2)
        p_merc = {
            "character": "The Fool",
            "hp": 50,
            "max_hp": 77,
            "block": 0,
            "energy": 3,
            "arrows": 1,
            "hand": [foolish_shot, epic_1, quick_shot],
            "statuses": [],
            "relics": [],
        }
        is_l_merc, _, _, _, _ = solve_lethal_knapsack(
            [foolish_shot, epic_1, quick_shot], 3, 0, merc_40, alive_enemy_count=1, alive_enemies=[merc_40], player=p_merc
        )
        self.assertFalse(is_l_merc)
        adv_merc = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [merc_40]},
            "player": p_merc,
        })
        self.assertFalse(adv_merc["has_guaranteed_lethal"])
        rec_merc = [s["card_id"] for s in adv_merc["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(rec_merc.count("QUICK_SHOT") + rec_merc.count("FOOLISH_SHOT"), 1)

        # Natural 3-hit Dislodge chain: Impaled=3 -> Wah Ki (2 hits: 3->1) -> Epic Retrieval (1 hit: 1->0, +3E & +1 Arrow) -> Quick Shot (10 dmg)!
        eel_35 = _make_enemy("TERROR_EEL_0", "Terror Eel", hp=35, max_hp=140, dmg=15)
        eel_35["statuses"] = [{"id": "IMPALED_POWER", "name": "Impaled", "amount": 3}]
        wah_ki = _make_card("WAH_KI", "Wah Ki", cost=1, desc="Deal 5 damage 2 times. Next turn, gain 1 Energy and draw 1 card.", idx=0)
        adv_chain = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [eel_35]},
            "player": {
                "character": "The Fool",
                "hp": 60,
                "max_hp": 77,
                "block": 0,
                "energy": 3,
                "arrows": 0,
                "hand": [epic_1, quick_shot, wah_ki],
                "statuses": [],
                "relics": [],
            },
        })
        self.assertTrue(adv_chain["has_guaranteed_lethal"])
        self.assertEqual(
            [s["card_id"] for s in adv_chain["lethal_sequence"] if s["action"] == "play_card"],
            ["WAH_KI", "EPIC_RETRIEVAL", "QUICK_SHOT"],
        )

        # 4. Bug 3: Lagavulin Matriarch (ASLEEP_POWER amount=3, Block=12) avoids breaking Block to wake early, reports Asleep=3
        lagavulin_matriarch = {
            "entity_id": "LAGAVULIN_MATRIARCH_0",
            "id": "LAGAVULIN_MATRIARCH_BOSS",
            "name": "Lagavulin Matriarch",
            "hp": 233,
            "max_hp": 233,
            "block": 12,
            "statuses": [{"id": "ASLEEP_POWER", "name": "Asleep", "amount": 3}],
            "intents": [{"type": "Sleep"}],
        }
        fshot_21 = _make_card("FOOLISH_SHOT", "Foolish Shot", cost=1, desc="Shoot an Arrow to deal 21 damage.", idx=0)
        strike_6 = _make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=1)
        defend_5 = _make_card("DEFEND_FOOL", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=2, target_type="Self")
        honing = _make_card("HONING", "Honing", ctype="Power", cost=3, desc="Arrows deal double damage.", idx=3, target_type="Self")
        adv_laga = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [lagavulin_matriarch]},
            "player": {
                "character": "The Fool",
                "hp": 58,
                "max_hp": 77,
                "block": 0,
                "energy": 3,
                "arrows": 1,
                "hand": [fshot_21, strike_6, defend_5],
                "statuses": [{"id": "AIM_POWER", "name": "Aim", "amount": 6}],
                "relics": [{"id": "SONG_BOW", "name": "Song Bow"}],
            },
        })
        self.assertTrue(any("Asleep=3" in w for w in adv_laga["warnings"]), adv_laga["warnings"])
        rec_laga = [s["card_id"] for s in adv_laga["recommended_sequence"] if s["action"] == "play_card"]
        self.assertNotIn("FOOLISH_SHOT", rec_laga)
        # Chipping Block without dealing HP damage (6+6 <= 12 Block) is allowed and does NOT wake the Boss!
        self.assertIn("STRIKE_FOOL", rec_laga)

        # With Honing (Power) + Foolish Shot, advisor picks Honing setup and never wakes Boss early
        adv_laga_pwr = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [lagavulin_matriarch]},
            "player": {
                "character": "The Fool",
                "hp": 58,
                "max_hp": 77,
                "block": 0,
                "energy": 3,
                "arrows": 1,
                "hand": [fshot_21, honing],
                "statuses": [{"id": "AIM_POWER", "name": "Aim", "amount": 6}],
                "relics": [{"id": "SONG_BOW", "name": "Song Bow"}],
            },
        })
        rec_laga_pwr = [s["card_id"] for s in adv_laga_pwr["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(rec_laga_pwr, ["HONING"])

        # When Asleep=1 (waking naturally at EOT anyway), attacking through Block IS allowed!
        matriarch_asleep_1 = dict(lagavulin_matriarch, statuses=[{"id": "ASLEEP_POWER", "name": "Asleep", "amount": 1}])
        adv_laga_1 = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [matriarch_asleep_1]},
            "player": {
                "character": "The Fool",
                "hp": 58,
                "max_hp": 77,
                "block": 0,
                "energy": 3,
                "arrows": 1,
                "hand": [fshot_21],
                "statuses": [{"id": "AIM_POWER", "name": "Aim", "amount": 6}],
                "relics": [{"id": "SONG_BOW", "name": "Song Bow"}],
            },
        })
        self.assertIn("FOOLISH_SHOT", [s["card_id"] for s in adv_laga_1["recommended_sequence"] if s["action"] == "play_card"])

    def test_29_multi_enemy_turret_stock_respawn_and_weak_aim_lethal_fixes(self):
        reset_run_history()
        from sts2_auto.core import combat_engine as ce
        from sts2_auto.core.turn_planner import should_trigger_smart_turn_plan

        # 1. Living Shield + Turret Operator: Turret Operator must NOT be treated as a Minion!
        living_shield = _make_enemy("LIVING_SHIELD_0", "Living Shield", hp=55, max_hp=55, block=0, dmg=6)
        turret_op = _make_enemy("TURRET_OPERATOR_0", "Turret Operator", hp=41, max_hp=41, block=25, dmg=15)
        sky_54 = _make_card("SKY_SHOT", "Sky Shot+", cost=1, desc="Shoot an Arrow to deal 55 damage.", idx=0, is_upgraded=True)
        wrest_0 = _make_card("WREST", "Wrest", ctype="Skill", cost=0, desc="If the enemy is Impaled, Dislodge and draw 2 cards.", idx=1)
        adv_turret = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [living_shield, turret_op]},
            "player": {
                "character": "The Fool",
                "hp": 60,
                "max_hp": 77,
                "block": 0,
                "energy": 3,
                "arrows": 1,
                "hand": [sky_54, wrest_0],
            },
        })
        self.assertFalse(adv_turret["has_guaranteed_lethal"])
        self.assertEqual(adv_turret["lethal_sequence"], [])

        # Small standalone non-minion co-enemies (22 HP next to 78 HP) must also not be treated as minions
        axebot_plain = _make_enemy("AXEBOT_0", "Axebot", hp=78, max_hp=78, dmg=10)
        zapbot = _make_enemy("ZAPBOT_0", "Zapbot", hp=22, max_hp=22, dmg=14)
        big_shot = _make_card("SKY_SHOT", "Sky Shot+", cost=1, desc="Shoot an Arrow to deal 80 damage.", idx=0, is_upgraded=True)
        adv_pair = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [axebot_plain, zapbot]},
            "player": {
                "character": "The Fool",
                "hp": 60,
                "max_hp": 77,
                "block": 0,
                "energy": 3,
                "arrows": 1,
                "hand": [big_shot],
            },
        })
        self.assertFalse(adv_pair["has_guaranteed_lethal"])

        # Genuine MINION_POWER enemy still allows guaranteed lethal when leader dies
        queen = _make_enemy("QUEEN_0", "Queen", hp=50, max_hp=400, dmg=15)
        minion_amalgam = _make_enemy("TORCH_HEAD_AMALGAM_0", "Torch Head Amalgam", hp=199, max_hp=199, dmg=18)
        minion_amalgam["statuses"] = [{"id": "MINION_POWER", "name": "Minion", "amount": 1}]
        adv_minion = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 6, "is_play_phase": True, "enemies": [queen, minion_amalgam]},
            "player": {
                "character": "The Fool",
                "hp": 60,
                "max_hp": 77,
                "block": 35,
                "energy": 3,
                "arrows": 1,
                "hand": [big_shot],
            },
        })
        self.assertTrue(adv_minion["has_guaranteed_lethal"])

        # 2. Axebot STOCK_POWER: killing it summons a replacement Axebot, so never guaranteed lethal
        axebot_stock = _make_enemy("AXEBOT_0", "Axebot", hp=70, max_hp=78, dmg=0)
        axebot_stock["statuses"] = [{"id": "STOCK_POWER", "name": "Stock", "amount": 2}]
        sky_81 = _make_card("SKY_SHOT", "Sky Shot+", cost=1, desc="Shoot an Arrow to deal 81 damage.", idx=0, is_upgraded=True)
        song_path = _make_card("SONG_PATH", "Song Path", ctype="Power", cost=1, desc="Whenever you switch Melodies, gain 5 Block.", idx=1, target_type="Self")
        stock_state = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [axebot_stock]},
            "player": {
                "character": "The Fool",
                "hp": 70,
                "max_hp": 77,
                "block": 0,
                "energy": 3,
                "arrows": 1,
                "hand": [sky_81, song_path],
            },
        }
        adv_stock = build_combat_advisor(stock_state)
        self.assertFalse(adv_stock["has_guaranteed_lethal"])
        self.assertEqual(adv_stock["lethal_sequence"], [])
        self.assertTrue(any("Stock=2" in w for w in adv_stock["warnings"]), adv_stock["warnings"])
        should_yield, reasons = should_trigger_smart_turn_plan(stock_state, adv_stock)
        self.assertTrue(should_yield)
        self.assertIn("enemy_counter_mechanic", reasons)

        # Passive poison lethal also must not mark Stock enemy as guaranteed combat win
        axebot_poison_stock = dict(axebot_stock, hp=10, statuses=[
            {"id": "STOCK_POWER", "name": "Stock", "amount": 1},
            {"id": "POISON_POWER", "name": "Poison", "amount": 20},
        ])
        adv_stock_poison = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [axebot_poison_stock]},
            "player": {"character": "The Fool", "hp": 70, "max_hp": 77, "block": 0, "energy": 3, "hand": []},
        })
        self.assertFalse(adv_stock_poison["has_guaranteed_lethal"])

        # 3. Weak status scales mid-turn Aim bonus (Brace+ + Divine Shot+) and Strength gain
        soul_nexus = _make_enemy("SOUL_NEXUS_0", "Soul Nexus", hp=70, max_hp=254, dmg=0)
        brace_plus = _make_card("BRACE", "Brace+", ctype="Skill", cost="X", desc="Gain 11 Aim X times.", idx=0, target_type="Self", is_upgraded=True)
        divine_weak = _make_card("DIVINE_SHOT", "Divine Shot+", cost=0, desc="Shoot an Arrow to deal 37 damage.", idx=1, is_upgraded=True)
        weak_player = {
            "character": "The Fool",
            "hp": 60,
            "max_hp": 77,
            "block": 0,
            "energy": 3,
            "arrows": 1,
            "statuses": [{"id": "WEAK_POWER", "name": "Weak", "amount": 1}],
            "hand": [brace_plus, divine_weak],
        }
        self.assertEqual(
            ce.estimate_card_damage(divine_weak, current_energy=3, enemy=soul_nexus, player=weak_player, aim_bonus=33),
            61,
        )
        is_l_weak, _, _, _, _ = solve_lethal_knapsack([brace_plus, divine_weak], 3, 0, soul_nexus, player=weak_player)
        self.assertFalse(is_l_weak)
        adv_weak = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [soul_nexus]},
            "player": weak_player,
        })
        self.assertFalse(adv_weak["has_guaranteed_lethal"])

        # Without Weak, Brace+ (33 Aim) + Divine Shot+ (50 base) = 83 >= 70 IS guaranteed lethal
        divine_fresh = _make_card("DIVINE_SHOT", "Divine Shot+", cost=0, desc="Shoot an Arrow to deal 50 damage.", idx=1, is_upgraded=True)
        fresh_player = {
            "character": "The Fool",
            "hp": 60,
            "max_hp": 77,
            "block": 0,
            "energy": 3,
            "arrows": 1,
            "statuses": [],
            "hand": [brace_plus, divine_fresh],
        }
        adv_fresh = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [soul_nexus]},
            "player": fresh_player,
        })
        self.assertTrue(adv_fresh["has_guaranteed_lethal"])

        # Mid-turn Strength gain under Weak also scales by 0.75x (4 + int(2 * 0.75) = 5 < 6)
        en_6 = _make_enemy("E6", "Louse Progenitor", hp=6, max_hp=10, dmg=0)
        inflame = _make_card("INFLAME", "Inflame", ctype="Power", cost=1, desc="Gain 2 Strength.", idx=0, target_type="Self")
        strike_weak = _make_card("STRIKE_IRONCLAD", "Strike", cost=1, desc="Deal 4 damage.", idx=1)
        adv_str_weak = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [en_6]},
            "player": {
                "character": "Ironclad",
                "hp": 60,
                "max_hp": 80,
                "block": 0,
                "energy": 2,
                "statuses": [{"id": "WEAK_POWER", "name": "Weak", "amount": 1}],
                "hand": [inflame, strike_weak],
            },
        })
        self.assertFalse(adv_str_weak["has_guaranteed_lethal"])

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_30_transient_500_wrest_steady_aim_skittish_hive_and_fruit_juice(self):
        reset_run_history()
        from sts2_auto.core.event_engine import handle_rewards
        from sts2_auto.core.turn_planner import build_combat_turn_plan_yield

        # 1. Transient HTTP 500 during map -> fake_merchant transition retries and recovers
        calls = {"n": 0}
        opened_errs = []

        def fake_get_transient_500():
            calls["n"] += 1
            if calls["n"] <= 2:
                err = urllib.error.HTTPError(
                    url="http://127.0.0.1:15526/api/v1/singleplayer",
                    code=500,
                    msg="Internal Server Error",
                    hdrs=None,
                    fp=io.BytesIO(b'{"error": "Transient null during room load"}'),
                )
                opened_errs.append(err)
                raise err
            return {
                "state_type": "fake_merchant",
                "run": {"act": 2, "floor": 27, "seed": "M8_TRANSIENT_500"},
                "player": {"character": "FOOL", "hp": 72, "max_hp": 82, "gold": 118, "potions": []},
                "fake_merchant": {
                    "started_fight": False,
                    "shop": {
                        "is_open": True,
                        "can_proceed": True,
                        "items": [{"index": 0, "category": "relic", "price": 56, "is_stocked": True, "can_afford": True, "relic_id": "FAKE_MANGO", "relic_name": "Mango???"}],
                    },
                },
            }

        def fake_get_persistent_500():
            err = urllib.error.HTTPError(
                url="http://127.0.0.1:15526/api/v1/singleplayer",
                code=500,
                msg="Internal Server Error",
                hdrs=None,
                fp=io.BytesIO(b'{"error": "Persistent crash"}'),
            )
            opened_errs.append(err)
            raise err

        try:
            res_500 = autoplay.step_autopilot(
                mode="full_auto",
                combat_mode="smart",
                api_get_fn=fake_get_transient_500,
                api_post_fn=lambda p: {"status": "ok"},
                cache_path=self.cache_path,
            )
            self.assertEqual(res_500["status"], "YIELD_FOR_AGENT")
            self.assertEqual(res_500["screen_type"], "fake_merchant")
            self.assertEqual(calls["n"], 3)

            # Persistent HTTP 500 (>3 retries) still returns ERROR cleanly
            res_err = autoplay.step_autopilot(
                mode="full_auto",
                combat_mode="smart",
                api_get_fn=fake_get_persistent_500,
                api_post_fn=lambda p: {"status": "ok"},
                cache_path=self.cache_path,
            )
            self.assertEqual(res_err["status"], "ERROR")
        finally:
            for _e in opened_errs:
                _e.close()
        # 2. Wrest ordering: non-impaled target must play Shot BEFORE Wrest; un-impaled Wrest must NOT false-trigger NEW_CARD_INFO
        en_41 = _make_enemy("C0", "Calcified Sentry", hp=41, max_hp=41, dmg=0)
        fshot = _make_card("FOOLISH_SHOT", "Foolish Shot", cost=1, desc="Shoot an Arrow to deal 21 damage.", idx=0)
        wrest = _make_card("WREST", "Wrest", ctype="Skill", cost=0, desc="If the enemy is Impaled, Dislodge and draw 2 cards.", idx=1)
        strike = _make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=2)
        adv_wrest = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [en_41]},
            "player": {
                "character": "The Fool",
                "hp": 50,
                "max_hp": 80,
                "block": 0,
                "energy": 3,
                "arrows": 1,
                "hand": [wrest, fshot, strike],
                "draw_pile": [strike],
            },
        })
        seq_wrest = [s["card_id"] for s in adv_wrest["recommended_sequence"] if s["action"] == "play_card"]
        self.assertIn("FOOLISH_SHOT", seq_wrest)
        self.assertIn("WREST", seq_wrest)
        self.assertLess(seq_wrest.index("FOOLISH_SHOT"), seq_wrest.index("WREST"))

        # TurnPlanner does not mark un-impaled Wrest as NEW_CARD_INFO
        cache = SessionCache(self.cache_path)
        st_tp = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 9, "seed": "M8_WREST_TP"},
            "battle": {"round": 1, "is_play_phase": True, "enemies": [en_41]},
            "player": {
                "character": "The Fool",
                "hp": 50,
                "max_hp": 80,
                "block": 0,
                "energy": 3,
                "draw_pile": [strike],
                "hand": [wrest, strike],
            },
        }
        cache.set_combat_decision(
            "combat_turn_plan",
            "active",
            {
                "source": "agent",
                "steps": [
                    {"action": "play_card", "card_id": "WREST", "target_id": "C0"},
                    {"action": "play_card", "card_id": "STRIKE_FOOL", "target_id": "C0"},
                    {"action": "end_turn", "force": False},
                ],
                "snapshot": None,
            },
        )
        posted_tp = []
        execute_turn_plan_step(st_tp, api_post_fn=lambda p: (posted_tp.append(p), {"status": "ok"})[1], session_cache=cache, combat_mode="smart")
        # Next step with Strike still in hand and draw_pile unchanged proceeds to Strike without NEW_CARD_INFO
        st_tp2 = {
            **st_tp,
            "player": {**st_tp["player"], "hand": [strike]},
        }
        res_tp2 = execute_turn_plan_step(st_tp2, api_post_fn=lambda p: (posted_tp.append(p), {"status": "ok"})[1], session_cache=cache, combat_mode="smart")
        self.assertEqual(res_tp2, {"kind": "STEP"})
        self.assertEqual(posted_tp[-1]["action"], "play_card")

        # 3. Steady Cadence ordering: Wah Cho+ MUST be played before Steady Cadence so it draws 2 cards
        wah_cho_p = _make_card("WAH_CHO", "Wah Cho+", cost=0, desc="Gain 6 Block. Deal 5 damage.", idx=0, is_upgraded=True)
        steady = _make_card("STEADY_CADENCE", "Steady Cadence", cost=1, desc="Deal 10 damage. Draw 1 card for each Melody you have. (Draw 0 cards)", idx=1)
        en_60 = _make_enemy("E60", "Entomancer", hp=60, max_hp=145, dmg=0)
        adv_steady = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [en_60]},
            "player": {
                "character": "The Fool",
                "hp": 67,
                "max_hp": 82,
                "block": 0,
                "energy": 2,
                "hand": [steady, wah_cho_p],
                "draw_pile": [fshot, strike, strike],
            },
        })
        seq_steady = [s["card_id"] for s in adv_steady["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(seq_steady[:2], ["WAH_CHO", "STEADY_CADENCE"])

        # 4. Nock / Cho Ready+ Aim carryover and Ki Rest next-turn energy when no Shot in hand
        nock = _make_card("NOCK", "Nock", ctype="Skill", cost=0, desc="Gain 5 Aim.", idx=0, target_type="Self")
        cho_ready = _make_card("CHO_READY", "Cho Ready+", ctype="Skill", cost=1, desc="Gain 9 Block. Gain 4 Aim.", idx=1, target_type="Self", is_upgraded=True)
        ki_rest = _make_card("KI_REST", "Ki Rest", ctype="Skill", cost=2, desc="Next turn, gain 5[fool_energy_icon.png]. If you have a Wah or Cho, Retain your Hand this turn.", idx=2, target_type="Self")
        en_200 = _make_enemy("WG", "Waterfall Giant", hp=200, max_hp=240, dmg=0)
        adv_aim = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [en_200]},
            "player": {
                "character": "The Fool",
                "hp": 72,
                "max_hp": 82,
                "block": 0,
                "energy": 3,
                "hand": [nock, cho_ready, ki_rest],
            },
        })
        seq_aim = [s["card_id"] for s in adv_aim["recommended_sequence"] if s["action"] == "play_card"]
        self.assertIn("NOCK", seq_aim)
        self.assertIn("CHO_READY", seq_aim)
        self.assertIn("KI_REST", seq_aim)

        # 5. Skittish Hit-1 semantics on Phantasmal Gardener
        def _gardener(hp_val):
            g = _make_enemy("PG", "Phantasmal Gardener", hp=hp_val, max_hp=28, dmg=0)
            g["statuses"] = [{"id": "SKITTISH_POWER", "name": "Skittish", "amount": 6}]
            return g

        trick = _make_card("TRICK_SHOT", "Trick Shot", cost=1, desc="Shoot an Arrow to deal 12 damage and return this card to your Hand.", idx=0)
        wah_cho = _make_card("WAH_CHO", "Wah Cho", cost=0, desc="Gain 3 Block. Deal 3 damage.", idx=1)
        ki_whip = _make_card("KI_WHIP", "Ki Whip", cost=1, desc="Deal 5 damage. Next turn, gain [fool_energy_icon.png][fool_energy_icon.png].", idx=0)
        s1 = _make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=1)
        s2 = _make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=2)
        repeat_p = _make_card("REPEAT_SHOT", "Repeat Shot+", cost="X", desc="Shoot an Arrow to deal 20 damage X times.", idx=0, is_upgraded=True)

        # 10 HP Skittish 6: Trick Shot (12) alone kills on Hit 1 BEFORE Skittish adds Block
        adv_g10_solo = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [_gardener(10)]},
            "player": {"character": "The Fool", "hp": 50, "max_hp": 80, "block": 0, "energy": 1, "arrows": 1, "hand": [trick]},
        })
        self.assertTrue(adv_g10_solo["has_guaranteed_lethal"])

        # 13 HP Skittish 6: Wah Cho (3) + Trick Shot (12) nominal 15 >= 13, but neither order kills (12 then 3 -> 12; 3 then 12 -> 9)!
        is_l_wah_trick, _, _, _, _ = solve_lethal_knapsack([wah_cho, trick], 1, 0, _gardener(13), player={"character": "The Fool", "arrows": 1})
        self.assertFalse(is_l_wah_trick)
        adv_g10_pair = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [_gardener(10)]},
            "player": {"character": "The Fool", "hp": 50, "max_hp": 80, "block": 0, "energy": 1, "arrows": 1, "hand": [wah_cho, trick]},
        })
        self.assertTrue(adv_g10_pair["has_guaranteed_lethal"])
        self.assertEqual([s["card_id"] for s in adv_g10_pair["lethal_sequence"] if s["action"] == "play_card"], ["TRICK_SHOT"])

        # 13 HP Skittish 6: Ki Whip (5) + Strike (6) + Strike (6) = 5 + (12 - 6) = 11 < 13 (NOT lethal!)
        adv_g13 = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [_gardener(13)]},
            "player": {"character": "The Fool", "hp": 50, "max_hp": 80, "block": 0, "energy": 3, "hand": [ki_whip, s1, s2]},
        })
        self.assertFalse(adv_g13["has_guaranteed_lethal"])

        # 26 HP Skittish 6: Repeat Shot+ at 2E (20x2=40): 20 + (20-6) = 34 >= 26 (LETHAL!)
        adv_g26 = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [_gardener(26)]},
            "player": {"character": "The Fool", "hp": 50, "max_hp": 80, "block": 0, "energy": 2, "arrows": 1, "hand": [repeat_p]},
        })
        self.assertTrue(adv_g26["has_guaranteed_lethal"])

        # 6. Personal Hive Dazed penalty prevents pointless Strike vs Entomancer (0 incoming dmg), while still allowing high-dmg Shots
        ento = _make_enemy("ENT", "Entomancer", hp=51, max_hp=145, dmg=0)
        ento["statuses"] = [{"id": "PERSONAL_HIVE_POWER", "name": "Personal Hive", "amount": 2}]
        adv_hive = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [ento]},
            "player": {"character": "The Fool", "hp": 67, "max_hp": 82, "block": 0, "energy": 1, "hand": [s1]},
        })
        self.assertEqual([s for s in adv_hive["recommended_sequence"] if s["action"] == "play_card"], [])
        self.assertTrue(any("Personal Hive" in w for w in adv_hive["warnings"]))
        fshot_hive = _make_card("FOOLISH_SHOT", "Foolish Shot", cost=1, desc="Shoot an Arrow to deal 15 damage.", idx=0)
        adv_hive_shot = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [ento]},
            "player": {"character": "The Fool", "hp": 67, "max_hp": 82, "block": 0, "energy": 1, "arrows": 1, "hand": [fshot_hive]},
        })
        self.assertEqual([s["card_id"] for s in adv_hive_shot["recommended_sequence"] if s["action"] == "play_card"], ["FOOLISH_SHOT"])

        # 7. Auto-drink Fruit Juice immediately on rewards & OOC screens
        posted_fj = []
        handle_rewards(
            {
                "state_type": "rewards",
                "player": {
                    "character": "The Fool",
                    "hp": 60,
                    "max_hp": 80,
                    "potions": [{"id": "FRUIT_JUICE", "name": "Fruit Juice", "slot": 1}],
                    "max_potion_slots": 2,
                },
                "rewards": {"items": [{"index": 0, "type": "potion", "potion_id": "ENERGY_POTION"}], "can_proceed": True},
            },
            api_post_fn=lambda p: (posted_fj.append(p), {"status": "ok"})[1],
        )
        self.assertEqual(posted_fj, [{"action": "use_potion", "slot": 1}])

    def test_31_miniature_tent_and_campfire_relics(self):
        reset_run_history()
        from sts2_auto.core.route_shop_engine import evaluate_shop_relic
        from sts2_auto.core.session_cache import SessionCache

        # 1. Heuristic multi-option loop with Miniature Tent:
        # Even when can_proceed=True after 1st option, remaining enabled options (DIG/SMITH/HEAL) must be taken before proceed!
        posted = []
        api = lambda p: (posted.append(dict(p)), {"status": "ok"})[1]
        tent_state_1 = {
            "state_type": "rest_site",
            "player": {
                "character": "The Fool",
                "hp": 60,
                "max_hp": 80,
                "relics": [{"id": "MINIATURE_TENT", "name": "Miniature Tent"}],
                "deck": [_make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=0)],
            },
            "rest_site": {
                "can_proceed": False,
                "is_animating": False,
                "options": [
                    {"index": 0, "id": "HEAL", "name": "Rest", "is_enabled": True},
                    {"index": 1, "id": "SMITH", "name": "Smith", "is_enabled": True},
                    {"index": 2, "id": "DIG", "name": "Dig", "is_enabled": True},
                ],
            },
        }
        handle_rest_site(tent_state_1, api_post_fn=api, yield_for_agent=False)
        self.assertEqual(posted[-1], {"action": "choose_rest_option", "index": 2})  # DIG first

        # After DIG, game removes DIG and sets can_proceed=True while SMITH + HEAL remain!
        tent_state_2 = {
            "state_type": "rest_site",
            "player": tent_state_1["player"],
            "rest_site": {
                "can_proceed": True,
                "is_animating": False,
                "options": [
                    {"index": 0, "id": "HEAL", "name": "Rest", "is_enabled": True},
                    {"index": 1, "id": "SMITH", "name": "Smith", "is_enabled": True},
                ],
            },
        }
        handle_rest_site(tent_state_2, api_post_fn=api, yield_for_agent=False)
        self.assertEqual(posted[-1], {"action": "choose_rest_option", "index": 1})  # SMITH next, NOT proceed!

        # After SMITH, HEAL remains at 60/80 HP -> takes HEAL
        tent_state_3 = {
            "state_type": "rest_site",
            "player": tent_state_1["player"],
            "rest_site": {
                "can_proceed": True,
                "is_animating": False,
                "options": [{"index": 0, "id": "HEAL", "name": "Rest", "is_enabled": True}],
            },
        }
        handle_rest_site(tent_state_3, api_post_fn=api, yield_for_agent=False)
        self.assertEqual(posted[-1], {"action": "choose_rest_option", "index": 0})

        # At full HP (80/80) without Rest-trigger relics, useless HEAL is skipped and proceeds
        tent_full_no_relic = {
            "state_type": "rest_site",
            "player": {
                "character": "The Fool",
                "hp": 80,
                "max_hp": 80,
                "relics": [{"id": "MINIATURE_TENT", "name": "Miniature Tent"}],
            },
            "rest_site": {
                "can_proceed": True,
                "is_animating": False,
                "options": [{"index": 0, "id": "HEAL", "name": "Rest", "is_enabled": True}],
            },
        }
        handle_rest_site(tent_full_no_relic, api_post_fn=api, yield_for_agent=False)
        self.assertEqual(posted[-1], {"action": "proceed"})

        # At full HP (80/80) WITH Stone Humidifier (+5 Max HP), HEAL IS taken even when can_proceed=True!
        tent_full_humidifier = {
            "state_type": "rest_site",
            "player": {
                "character": "The Fool",
                "hp": 80,
                "max_hp": 80,
                "relics": [
                    {"id": "MINIATURE_TENT", "name": "Miniature Tent"},
                    {"id": "STONE_HUMIDIFIER", "name": "Stone Humidifier"},
                ],
            },
            "rest_site": {
                "can_proceed": True,
                "is_animating": False,
                "options": [{"index": 0, "id": "HEAL", "name": "Rest", "is_enabled": True}],
            },
        }
        handle_rest_site(tent_full_humidifier, api_post_fn=api, yield_for_agent=False)
        self.assertEqual(posted[-1], {"action": "choose_rest_option", "index": 0})

        # 2. is_animating guard does not click or yield mid-transition
        anim_posted = []
        anim_res = handle_rest_site(
            {
                "state_type": "rest_site",
                "player": tent_state_1["player"],
                "rest_site": {"can_proceed": False, "is_animating": True, "options": [{"index": 0, "id": "SMITH", "is_enabled": True}]},
            },
            api_post_fn=lambda p: (anim_posted.append(p), {"status": "ok"})[1],
            yield_for_agent=True,
        )
        self.assertIsNone(anim_res)
        self.assertEqual(anim_posted, [])

        # 3. yield_for_agent with Miniature Tent (can_proceed=True + remaining options) yields instead of proceeding!
        cache = SessionCache(os.path.join(self.tmpdir.name, "tent_cache.json"))
        y_tent = handle_rest_site(
            {
                "state_type": "rest_site",
                "player": {
                    "character": "The Fool",
                    "hp": 60,
                    "max_hp": 80,
                    "relics": [
                        {"id": "MINIATURE_TENT", "name": "Miniature Tent"},
                        {"id": "REGAL_PILLOW", "name": "Regal Pillow"},
                    ],
                    "deck": tent_state_1["player"]["deck"],
                },
                "rest_site": {
                    "can_proceed": True,
                    "is_animating": False,
                    "options": [{"index": 0, "id": "SMITH", "name": "Smith", "is_enabled": True}],
                },
            },
            api_post_fn=api,
            yield_for_agent=True,
            session_cache=cache,
        )
        self.assertIsInstance(y_tent, dict)
        self.assertEqual(y_tent["status"], "YIELD_FOR_AGENT")
        self.assertTrue(y_tent["can_proceed"])
        self.assertTrue(y_tent["has_miniature_tent"])
        self.assertEqual(y_tent["estimated_rest_heal"], 39)  # int(80*0.30) + 15

        # 4. Cook (Meat Cleaver): thin core deck skips auto-cook; injected cook with target_card_ids binds card_select
        core_deck = [
            _make_card("FOOLISH_SHOT", "Foolish Shot", cost=1, desc="Shoot an Arrow to deal 15 damage.", idx=0),
            _make_card("STEADY_CADENCE", "Steady Cadence", cost=1, desc="Draw 1 card for each Melody.", idx=1),
            _make_card("HARMONIC_SHIELD", "Harmonic Shield", ctype="Skill", cost=1, desc="Gain 8 Block.", idx=2),
        ]
        cook_posted = []
        handle_rest_site(
            {
                "state_type": "rest_site",
                "player": {"character": "The Fool", "hp": 80, "max_hp": 80, "relics": [{"id": "MEAT_CLEAVER"}, {"id": "MINIATURE_TENT"}], "deck": core_deck},
                "rest_site": {"can_proceed": True, "options": [{"index": 0, "id": "COOK", "name": "Cook", "is_enabled": True}]},
            },
            api_post_fn=lambda p: (cook_posted.append(dict(p)), {"status": "ok"})[1],
            yield_for_agent=False,
        )
        self.assertEqual(cook_posted, [{"action": "proceed"}])

        # Injected cook binds event_card_select for 2 removals
        strike_a = _make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=0)
        defend_b = _make_card("DEFEND_FOOL", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1)
        cache.set_combat_decision("rest_site", "active", {"decision": "cook", "target_card_ids": ["STRIKE_FOOL", "DEFEND_FOOL"]})
        cook_inj_posted = []
        handle_rest_site(
            {
                "state_type": "rest_site",
                "player": {"character": "The Fool", "hp": 80, "max_hp": 80, "relics": [{"id": "MEAT_CLEAVER"}], "deck": [strike_a, defend_b, core_deck[0]]},
                "rest_site": {"can_proceed": False, "options": [{"index": 0, "id": "COOK", "name": "Cook", "is_enabled": True}]},
            },
            api_post_fn=lambda p: (cook_inj_posted.append(dict(p)), {"status": "ok"})[1],
            yield_for_agent=True,
            session_cache=cache,
        )
        self.assertEqual(cook_inj_posted, [{"action": "choose_rest_option", "index": 0}])
        cs_cook_posted = []
        handle_card_select(
            {
                "state_type": "card_select",
                "player": {"character": "The Fool", "hp": 80, "max_hp": 80, "deck": [strike_a, defend_b, core_deck[0]]},
                "card_select": {"prompt": "Choose 2 cards to remove from your deck.", "screen_type": "remove", "target_count": 2, "cards": [strike_a, defend_b, core_deck[0]]},
            },
            api_post_fn=lambda p: (cs_cook_posted.append(dict(p)), {"status": "ok"})[1],
            yield_for_agent=True,
            session_cache=cache,
        )
        self.assertEqual(
            cs_cook_posted,
            [{"action": "select_card", "index": 0}, {"action": "select_card", "index": 1}, {"action": "confirm_selection"}],
        )

        # 5. Shop relic valuation for Miniature Tent & campfire relics
        tent_item = {"relic_id": "MINIATURE_TENT", "relic_description": "You may choose any number of options at Rest Sites."}
        self.assertGreaterEqual(evaluate_shop_relic(tent_item, deck=core_deck, held_relics=[]), 92)
        self.assertGreaterEqual(evaluate_shop_relic(tent_item, deck=core_deck, held_relics=[{"id": "SHOVEL"}]), 106)
        from sts2_auto.core.context_compiler import compile_shop_manifest
        from sts2_auto.core.event_engine import handle_relic_select
        from sts2_auto.core.route_shop_engine import handle_shop

        self.assertGreaterEqual(evaluate_shop_relic(tent_item, deck=core_deck, held_relics=[]), 250)
        tent_shop = {
            "state_type": "shop",
            "player": {"character": "The Fool", "hp": 25, "max_hp": 80, "gold": 210, "potions": [], "max_potion_slots": 2, "deck": core_deck, "relics": []},
            "shop": {
                "gold": 210,
                "items": [
                    {"index": 0, "category": "potion", "potion_id": "FRUIT_JUICE", "potion_name": "Fruit Juice", "price": 50, "is_stocked": True, "can_afford": True},
                    {"index": 1, "category": "relic", "relic_id": "MINIATURE_TENT", "relic_name": "Miniature Tent", "relic_description": "You may choose any number of options at Rest Sites.", "price": 195, "is_stocked": True, "can_afford": True},
                ],
            },
        }
        manifest = compile_shop_manifest(tent_shop)
        self.assertTrue(manifest["inventory"]["relics"][0]["must_buy"])
        # Even with yield_for_agent=True and low HP, Miniature Tent is auto-purchased immediately when affordable!
        tent_buy_yield = []
        r_tent_y = handle_shop(tent_shop, api_post_fn=lambda p: (tent_buy_yield.append(dict(p)), {"status": "ok"})[1], yield_for_agent=True)
        self.assertIsNone(r_tent_y)
        self.assertEqual(tent_buy_yield, [{"action": "shop_purchase", "index": 1}])
        # Heuristic mode also auto-purchases Miniature Tent first even ahead of low-HP potions!
        tent_buy_heur = []
        handle_shop(tent_shop, api_post_fn=lambda p: (tent_buy_heur.append(dict(p)), {"status": "ok"})[1], yield_for_agent=False)
        self.assertEqual(tent_buy_heur, [{"action": "shop_purchase", "index": 1}])
        # If unaffordable (can_afford=False), does NOT purchase
        tent_shop_poor = {
            "state_type": "shop",
            "player": {"character": "The Fool", "hp": 75, "max_hp": 80, "gold": 100, "potions": [], "max_potion_slots": 2, "deck": core_deck, "relics": []},
            "shop": {
                "gold": 100,
                "items": [
                    {"index": 1, "category": "relic", "relic_id": "MINIATURE_TENT", "relic_name": "Miniature Tent", "price": 195, "is_stocked": True, "can_afford": False},
                ],
            },
        }
        tent_poor_posted = []
        r_poor = handle_shop(tent_shop_poor, api_post_fn=lambda p: (tent_poor_posted.append(dict(p)), {"status": "ok"})[1], yield_for_agent=True)
        self.assertEqual(r_poor["status"], "YIELD_FOR_AGENT")
        self.assertEqual(tent_poor_posted, [])
        # relic_select also auto-picks Miniature Tent immediately
        rs_posted = []
        handle_relic_select(
            {
                "state_type": "relic_select",
                "player": {"character": "The Fool", "hp": 70, "max_hp": 80},
                "relic_select": {"relics": [{"index": 0, "id": "ANCHOR", "name": "Anchor"}, {"index": 1, "id": "MINIATURE_TENT", "name": "Miniature Tent"}]},
            },
            api_post_fn=lambda p: (rs_posted.append(dict(p)), {"status": "ok"})[1],
            yield_for_agent=True,
        )
        self.assertEqual(rs_posted, [{"action": "select_relic", "index": 1}])

    def test_32_foul_potion_merchant_and_fake_snecko_eye_exclusion(self):
        reset_run_history()
        from sts2_auto.core.context_compiler import compile_shop_manifest
        from sts2_auto.core.event_engine import handle_rewards
        from sts2_auto.core.route_shop_engine import (
            evaluate_shop_relic,
            handle_fake_merchant,
            handle_shop,
        )
        from sts2_auto.core.session_cache import SessionCache

        sc = SessionCache(self.cache_path)
        # 1. Shop manifest surfaces foul_potion_opportunity & avoids Fake Snecko Eye
        shop_state = {
            "state_type": "shop",
            "player": {
                "character": "The Fool",
                "hp": 65,
                "max_hp": 80,
                "gold": 90,
                "potions": [{"slot": 1, "id": "FOUL_POTION", "name": "Foul Potion"}],
                "max_potion_slots": 2,
                "deck": [],
                "relics": [],
            },
            "shop": {
                "gold": 90,
                "items": [
                    {"index": 0, "category": "relic", "relic_id": "LANTERN", "relic_name": "Lantern", "price": 160, "is_stocked": True, "can_afford": False},
                ],
            },
        }
        manifest_shop = compile_shop_manifest(shop_state)
        self.assertEqual(manifest_shop.get("foul_potion_opportunity", {}).get("target"), "merchant")
        self.assertEqual(manifest_shop["foul_potion_opportunity"]["slots"], [1])

        # 2. handle_shop auto-uses Foul Potion immediately without looking at items or yielding, then yields next tick with +100g
        shop_posted = []
        res_shop_foul = handle_shop(
            shop_state,
            api_post_fn=lambda p: (shop_posted.append(dict(p)), {"status": "ok"})[1],
            yield_for_agent=True,
            session_cache=sc,
        )
        self.assertIsNone(res_shop_foul)
        self.assertEqual(shop_posted, [{"action": "use_potion", "slot": 1}])

        shop_state_after = {
            **shop_state,
            "player": {**shop_state["player"], "gold": 190, "potions": []},
            "shop": {
                "gold": 190,
                "items": [
                    {"index": 0, "category": "relic", "relic_id": "LANTERN", "relic_name": "Lantern", "price": 160, "is_stocked": True, "can_afford": True},
                ],
            },
        }
        res_shop_after = handle_shop(
            shop_state_after,
            api_post_fn=lambda p: (shop_posted.append(dict(p)), {"status": "ok"})[1],
            yield_for_agent=True,
            session_cache=sc,
        )
        self.assertEqual(res_shop_after["status"], "YIELD_FOR_AGENT")
        self.assertEqual(res_shop_after["screen_type"], "shop")
        self.assertEqual(res_shop_after["shop_manifest"]["gold"], 190)

        # Heuristic mode at regular shop also auto-uses Foul Potion before evaluating/buying items
        shop_heur_posted = []
        handle_shop(
            {
                **shop_state,
                "player": {**shop_state["player"], "gold": 300},
                "shop": {
                    "gold": 300,
                    "items": [
                        {"index": 0, "category": "relic", "relic_id": "MINIATURE_TENT", "relic_name": "Miniature Tent", "price": 195, "is_stocked": True, "can_afford": True},
                    ],
                },
            },
            api_post_fn=lambda p: (shop_heur_posted.append(dict(p)), {"status": "ok"})[1],
            yield_for_agent=False,
            session_cache=sc,
        )
        self.assertEqual(shop_heur_posted, [{"action": "use_potion", "slot": 1}])

        # 3. Fake Merchant respects yield_for_agent and only auto-uses Foul Potion when autonomous and safe HP
        fm_poor_foul = {
            "state_type": "fake_merchant",
            "player": {
                "character": "The Fool",
                "hp": 60,
                "max_hp": 80,
                "gold": 0,
                "potions": [{"slot": 0, "id": "FOUL_POTION", "name": "Foul Potion"}],
                "deck": [],
                "relics": [],
            },
            "fake_merchant": {
                "started_fight": False,
                "shop": {
                    "is_open": True,
                    "can_proceed": True,
                    "items": [
                        {"index": 0, "category": "relic", "relic_id": "FAKE_ANCHOR", "relic_name": "Anchor???", "price": 50, "is_stocked": True, "can_afford": False},
                        {"index": 1, "category": "relic", "relic_id": "FAKE_SNECKO_EYE", "relic_name": "Snecko Eye???", "price": 50, "is_stocked": True, "can_afford": False},
                    ],
                },
            },
        }
        fm_posted = []
        res_fm_yield = handle_fake_merchant(fm_poor_foul, api_post_fn=lambda p: (fm_posted.append(dict(p)), {"status": "ok"})[1], yield_for_agent=True, session_cache=sc)
        self.assertEqual((res_fm_yield or {}).get("status"), "YIELD_FOR_AGENT")
        self.assertEqual(fm_posted, [])

        # When autonomous (yield_for_agent=False) and HP > 25 & > 40%, auto-uses Foul Potion
        fm_posted_auto = []
        handle_fake_merchant(fm_poor_foul, api_post_fn=lambda p: (fm_posted_auto.append(dict(p)), {"status": "ok"})[1], yield_for_agent=False, session_cache=sc)
        self.assertEqual(fm_posted_auto, [{"action": "use_potion", "slot": 0}])

        fm_posted_heur = []
        handle_fake_merchant(
            {
                **fm_poor_foul,
                "player": {**fm_poor_foul["player"], "gold": 500},
                "fake_merchant": {
                    "started_fight": False,
                    "shop": {
                        "is_open": True,
                        "can_proceed": True,
                        "items": [{"index": 0, "category": "relic", "relic_id": "FAKE_ANCHOR", "relic_name": "Anchor???", "price": 50, "is_stocked": True, "can_afford": True}],
                    },
                },
            },
            api_post_fn=lambda p: (fm_posted_heur.append(dict(p)), {"status": "ok"})[1],
            yield_for_agent=False,
            session_cache=sc,
        )
        self.assertEqual(fm_posted_heur, [{"action": "use_potion", "slot": 0}])
        # After fight already started, even if another Foul Potion exists, leave immediately
        fm_after_fight = {
            **fm_poor_foul,
            "fake_merchant": {"started_fight": True, "shop": {"items": [], "can_proceed": True}},
        }
        fm_done_posted = []
        res_after = handle_fake_merchant(fm_after_fight, api_post_fn=lambda p: (fm_done_posted.append(dict(p)), {"status": "ok"})[1], yield_for_agent=True, session_cache=sc)
        self.assertIsNone(res_after)
        self.assertEqual(fm_done_posted, [{"action": "proceed"}])

        # 4. Fake Snecko Eye is NEVER purchased at Fake Merchant (heuristic or injection) and scored -999
        fake_snecko_item = {"index": 0, "category": "relic", "relic_id": "FAKE_SNECKO_EYE", "relic_name": "Snecko Eye???", "price": 50, "is_stocked": True, "can_afford": True}
        real_snecko_item = {"index": 1, "category": "relic", "relic_id": "SNECKO_EYE", "relic_name": "Snecko Eye", "price": 150, "is_stocked": True, "can_afford": True}
        self.assertLess(evaluate_shop_relic(fake_snecko_item), -500)
        self.assertGreater(evaluate_shop_relic(real_snecko_item), 0)

        fm_only_fake_snecko = {
            "state_type": "fake_merchant",
            "player": {"character": "The Fool", "hp": 70, "max_hp": 80, "gold": 120, "potions": [], "deck": [], "relics": []},
            "fake_merchant": {
                "started_fight": False,
                "shop": {"is_open": True, "can_proceed": True, "items": [fake_snecko_item]},
            },
        }
        fm_skip_heur = []
        handle_fake_merchant(fm_only_fake_snecko, api_post_fn=lambda p: (fm_skip_heur.append(dict(p)), {"status": "ok"})[1], yield_for_agent=False)
        self.assertEqual(fm_skip_heur, [{"action": "proceed"}])
        fm_skip_yield = []
        res_skip_yield = handle_fake_merchant(fm_only_fake_snecko, api_post_fn=lambda p: (fm_skip_yield.append(dict(p)), {"status": "ok"})[1], yield_for_agent=True)
        self.assertIsNone(res_skip_yield)
        self.assertEqual(fm_skip_yield, [{"action": "proceed"}])

        # Even injected purchase of Fake Snecko Eye is blocked
        sc.set_combat_decision("fake_merchant", "active", {"index": 0})
        fm_block_inj = []
        handle_fake_merchant(fm_only_fake_snecko, api_post_fn=lambda p: (fm_block_inj.append(dict(p)), {"status": "ok"})[1], yield_for_agent=True, session_cache=sc)
        self.assertEqual(fm_block_inj, [{"action": "proceed"}])

        # 5. Post-combat rewards skip Fake Snecko Eye (by relic_id OR localized name/description), while still claiming other relics & real Snecko Eye!
        rew_posted = []
        rewards_fake_snecko = {
            "state_type": "rewards",
            "player": {"character": "The Fool", "hp": 70, "max_hp": 80, "potions": [], "max_potion_slots": 2, "deck": []},
            "rewards": {
                "can_proceed": True,
                "items": [
                    {"index": 0, "type": "relic", "relic_id": "FAKE_SNECKO_EYE", "relic_name": "Snecko Eye???", "description": "Snecko Eye???"},
                    {"index": 1, "type": "relic", "relic_id": "FAKE_MERCHANTS_RUG", "relic_name": "Merchant's Rug???", "description": "Merchant's Rug???"},
                    {"index": 2, "type": "relic", "description": "蛇眼？？？"},
                ],
            },
        }
        handle_rewards(rewards_fake_snecko, api_post_fn=lambda p: (rew_posted.append(dict(p)), {"status": "ok"})[1])
        self.assertEqual(rew_posted, [{"action": "claim_reward", "index": 1}])

        # Once only Fake Snecko Eye rewards remain, proceed without claiming them
        rew_proceed_posted = []
        rewards_only_fake_snecko = {
            "state_type": "rewards",
            "player": {"character": "The Fool", "hp": 70, "max_hp": 80, "potions": [], "max_potion_slots": 2, "deck": []},
            "rewards": {
                "can_proceed": True,
                "items": [
                    {"index": 0, "type": "relic", "relic_id": "FAKE_SNECKO_EYE", "relic_name": "Snecko Eye???", "description": "Snecko Eye???"},
                    {"index": 1, "type": "relic", "description": "蛇眼？？？"},
                ],
            },
        }
        handle_rewards(rewards_only_fake_snecko, api_post_fn=lambda p: (rew_proceed_posted.append(dict(p)), {"status": "ok"})[1])
        self.assertEqual(rew_proceed_posted, [{"action": "proceed"}])

        # Real Snecko Eye is NOT skipped
        rew_real_posted = []
        handle_rewards(
            {
                "state_type": "rewards",
                "player": {"character": "The Fool", "hp": 70, "max_hp": 80, "potions": [], "max_potion_slots": 2, "deck": []},
                "rewards": {"can_proceed": True, "items": [{"index": 0, "type": "relic", "relic_id": "SNECKO_EYE", "relic_name": "Snecko Eye", "description": "Snecko Eye"}]},
            },
            api_post_fn=lambda p: (rew_real_posted.append(dict(p)), {"status": "ok"})[1],
        )
        self.assertEqual(rew_real_posted, [{"action": "claim_reward", "index": 0}])

    def test_33_kaiser_sleep_intent_and_zero_arrow_quiver_kill_return(self):
        reset_run_history()
        from sts2_auto.core import combat_engine as ce
        from sts2_auto.core import monster_engine as me
        from sts2_auto.core.turn_planner import _is_enemy_asleep

        # 1. Kaiser Crab Rocket recharging with Sleep intent (no SLUMBER/ASLEEP status) must NOT be treated as sleeping
        rocket = {
            "entity_id": "ROCKET_0",
            "id": "ROCKET",
            "name": "Rocket",
            "hp": 62,
            "max_hp": 220,
            "block": 0,
            "statuses": [],
            "intents": [{"type": "Sleep"}],
        }
        crusher = _make_enemy("CRUSHER_0", "Crusher", hp=210, max_hp=240, dmg=16)
        self.assertFalse(me.is_enemy_asleep_state(rocket))
        self.assertFalse(_is_enemy_asleep(rocket))

        repeat_shot = _make_card(
            "REPEAT_SHOT", "Repeat Shot+", cost="X", desc="Shoot an Arrow to deal 21 damage X times.", idx=0, is_upgraded=True
        )
        adv_crab = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 5, "is_play_phase": True, "enemies": [crusher, rocket]},
            "player": {
                "character": "The Fool",
                "hp": 65,
                "max_hp": 85,
                "block": 0,
                "energy": 3,
                "arrows": 1,
                "hand": [repeat_shot],
                "statuses": [],
                "relics": [],
            },
        })
        self.assertFalse(any("Slumber:" in w for w in adv_crab["warnings"]), adv_crab["warnings"])
        self.assertEqual(
            [(s["card_id"], s.get("target_id")) for s in adv_crab["recommended_sequence"] if s["action"] == "play_card"],
            [("REPEAT_SHOT", "ROCKET_0")],
        )

        # Awakened Slumbering Beetle (SLUMBER == 0) must NOT emit Slumber warning or multi-enemy wake penalty
        awake_beetle = {
            "entity_id": "BEETLE_0",
            "id": "SLUMBERING_BEETLE",
            "name": "Slumbering Beetle",
            "hp": 20,
            "max_hp": 86,
            "block": 0,
            "statuses": [],
            "intents": [{"type": "Attack", "label": "16"}],
        }
        adv_awake_beetle = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [awake_beetle]},
            "player": {"character": "The Fool", "hp": 60, "max_hp": 77, "energy": 3, "arrows": 1, "hand": [repeat_shot]},
        })
        self.assertFalse(any("Slumber:" in w for w in adv_awake_beetle["warnings"]), adv_awake_beetle["warnings"])
        self.assertTrue(adv_awake_beetle["has_guaranteed_lethal"])

        # 2. 0 Arrows: Shot card (even with can_play=True & CORRUPTED) estimates 0 dmg and is never played in advisor or heuristic
        self.assertTrue(ce._card_shoots_arrow(_make_card("THE_SHOT", "The Shot", cost=1, desc="Shoot an Arrow to deal 10 damage.")))
        divine_corrupted = _make_card(
            "DIVINE_SHOT", "Divine Shot", cost=0,
            desc="Retain. Shoot an Arrow to deal 40 damage. Lose 2 HP.", idx=0
        )
        divine_corrupted["enchantment"] = "CORRUPTED"
        defend_4 = _make_card("DEFEND_FOOL", "Defend", ctype="Skill", cost=1, desc="Gain 4 Block.", idx=1, target_type="Self")
        sculptor = _make_enemy("DEVOTED_SCULPTOR_0", "Devoted Sculptor", hp=40, max_hp=120, dmg=10)
        sculptor["statuses"] = [{"id": "IMPALED_POWER", "name": "Impaled", "amount": 3}]
        p_zero_arrow = {
            "character": "The Fool",
            "hp": 50,
            "max_hp": 85,
            "block": 0,
            "energy": 1,
            "arrows": 0,
            "hand": [divine_corrupted, defend_4],
            "statuses": [],
            "relics": [],
        }
        self.assertEqual(ce.estimate_card_damage(divine_corrupted, 1, sculptor, player=p_zero_arrow), 0)
        self.assertEqual(ce.estimate_card_damage(divine_corrupted, 1, sculptor, player={**p_zero_arrow, "arrows": 1}), 40)

        adv_zero = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [sculptor]},
            "player": p_zero_arrow,
        })
        self.assertFalse(adv_zero["has_guaranteed_lethal"])
        self.assertEqual(
            [s["card_id"] for s in adv_zero["recommended_sequence"] if s["action"] == "play_card"],
            ["DEFEND_FOOL"],
        )
        self.assertTrue(any("0 Arrow(s)" in w and "deal 0 damage" in w for w in adv_zero["warnings"]), adv_zero["warnings"])

        # Heuristic fallback (0 Arrows, only DIVINE_SHOT playable) must end_turn instead of playing DIVINE_SHOT
        heur_posted = []
        orig_get_mp = ce.get_macro_param
        with unittest.mock.patch.object(
            ce, "get_macro_param",
            side_effect=lambda k, d=None: False if k == "beam_search_enabled" else orig_get_mp(k, d),
        ):
            ce.handle_combat(
                {
                    "state_type": "monster",
                    "battle": {"round": 4, "is_play_phase": True, "enemies": [sculptor]},
                    "player": {**p_zero_arrow, "energy": 0, "hand": [divine_corrupted]},
                },
                api_post_fn=lambda p: (heur_posted.append(dict(p)), {"status": "ok"})[1],
            )
        self.assertEqual(heur_posted, [{"action": "end_turn"}])

        # 3. Quiver unlocks Shot lethal in both solve_lethal_knapsack and build_combat_advisor
        divine_clean = _make_card(
            "DIVINE_SHOT", "Divine Shot", cost=0,
            desc="Retain. Shoot an Arrow to deal 40 damage.", idx=0
        )
        quiver = _make_card("QUIVER", "Quiver", ctype="Skill", cost=1, desc="Gain 1 additional Arrow.", idx=1, target_type="Self")
        p_quiver = {**p_zero_arrow, "energy": 1, "hand": [divine_clean, quiver]}
        is_l_q, first_q, _, _, _ = solve_lethal_knapsack(
            [divine_clean, quiver], 1, 0, sculptor, alive_enemy_count=1, alive_enemies=[sculptor], player=p_quiver
        )
        self.assertTrue(is_l_q)
        self.assertEqual(first_q["id"], "QUIVER")
        adv_q = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [sculptor]},
            "player": p_quiver,
        })
        self.assertTrue(adv_q["has_guaranteed_lethal"])
        self.assertEqual(
            [s["card_id"] for s in adv_q["lethal_sequence"] if s["action"] == "play_card"],
            ["QUIVER", "DIVINE_SHOT"],
        )

        # 4. Multi-enemy kill returns Impaled Arrow in beam search (even from non-Attack / Skill trigger or secondary kill)
        enemy_impaled = _make_enemy("IMP_0", "Impaled Beetle", hp=5, max_hp=50, dmg=8)
        enemy_impaled["statuses"] = [{"id": "IMPALED_POWER", "name": "Impaled", "amount": 3}]
        enemy_other = _make_enemy("OTHER_0", "Other Beetle", hp=40, max_hp=50, dmg=10)
        zap_dmg = _make_card("WAH_SYMPHONY", "Wah Symphony", ctype="Skill", cost=1, desc="Deal 6 damage to ALL enemies.", idx=1, target_type="AllEnemies")
        adv_multi = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [enemy_impaled, enemy_other]},
            "player": {**p_zero_arrow, "energy": 1, "hand": [divine_clean, zap_dmg]},
        })
        self.assertEqual(
            [(s["card_id"], s.get("target_id")) for s in adv_multi["recommended_sequence"] if s["action"] == "play_card"],
            [("WAH_SYMPHONY", None), ("DIVINE_SHOT", "OTHER_0")],
        )
        self.assertTrue(adv_multi["has_guaranteed_lethal"])

    def test_34_infinite_upgrade_dingy_dagger_and_is_upgradable(self):
        from sts2_auto.core import context_compiler, draft_engine, event_engine

        dagger_1 = {
            "index": 0,
            "id": "DINGY_DAGGER",
            "name": "Dingy Dagger+",
            "type": "Attack",
            "cost": "0",
            "description": "Deal 11 damage. Can be upgraded any number of times.",
            "is_upgraded": True,
            "is_upgradable": True,
            "current_upgrade_level": 1,
            "max_upgrade_level": 999999999,
        }
        dagger_2_inferred = {
            "index": 1,
            "id": "DINGY_DAGGER",
            "name": "Dingy Dagger+2",
            "type": "Attack",
            "cost": "0",
            "description": "Deal 15 damage. Can be upgraded any number of times.",
            "is_upgraded": True,
        }
        blade_dance_plus = {
            "index": 2,
            "id": "BLADE_DANCE",
            "name": "Blade Dance+",
            "type": "Skill",
            "cost": "1",
            "description": "Add 4 Shivs into your Hand. Exhaust.",
            "is_upgraded": True,
        }
        strike = {
            "index": 3,
            "id": "STRIKE_FOOL",
            "name": "Strike",
            "type": "Attack",
            "cost": "1",
            "description": "Deal 6 damage.",
            "is_upgraded": False,
        }

        self.assertTrue(draft_engine.is_infinite_upgrade_card(dagger_1))
        self.assertTrue(draft_engine.is_card_upgradable(dagger_1))
        self.assertTrue(draft_engine.is_card_upgradable(dagger_2_inferred))
        self.assertFalse(draft_engine.is_card_upgradable(blade_dance_plus))
        self.assertTrue(draft_engine.is_card_upgradable(strike))

        fake_wiki = {
            "DINGY_DAGGER": {
                "base": {"id": "DINGY_DAGGER", "cost": "0", "description": "Deal 7 damage. Can be upgraded any number of times."},
                "upgraded": {"id": "DINGY_DAGGER", "cost": "0", "description": "Deal 11 damage. Can be upgraded any number of times."},
            }
        }
        deck = [dagger_1, dagger_2_inferred, blade_dance_plus, strike]
        with unittest.mock.patch.object(context_compiler, "get_wiki_card", side_effect=lambda cid, cname="": fake_wiki.get(cid)):
            cands = context_compiler.compile_upgrade_candidates(deck)
        # Two separate Dingy Dagger levels + Strike; Blade Dance+ excluded
        self.assertEqual(len(cands), 3)
        dagger_cands = [c for c in cands if c["id"] == "DINGY_DAGGER"]
        self.assertEqual(len(dagger_cands), 2)
        self.assertTrue(all(c.get("is_upgradable") and c.get("is_infinite_upgrade") for c in dagger_cands))
        self.assertEqual([c.get("current_upgrade_level") for c in dagger_cands], [1, 2])
        self.assertTrue(all(c["atomic_diffs"].get("damage") == 4 for c in dagger_cands))

        with unittest.mock.patch.object(draft_engine, "get_wiki_card", side_effect=lambda cid, cname="": fake_wiki.get(cid)):
            s1 = draft_engine.evaluate_card_upgrade(dagger_1, deck=deck, character="The Fool")
            s2 = draft_engine.evaluate_card_upgrade(dagger_2_inferred, deck=deck, character="The Fool")
            ss = draft_engine.evaluate_card_upgrade(strike, deck=deck, character="The Fool")
            sb = draft_engine.evaluate_card_upgrade(blade_dance_plus, deck=deck, character="The Fool")
        self.assertGreater(s1, 60.0)
        self.assertGreater(s2, s1)
        self.assertGreater(s1, ss)
        self.assertEqual(sb, -1000)

        # Auto card_select upgrade screen picks Dingy Dagger+ over unupgraded Strike
        posted = []
        event_engine.handle_card_select(
            {
                "state_type": "card_select",
                "player": {"character": "The Fool", "deck": deck},
                "card_select": {
                    "screen_type": "upgrade",
                    "prompt": "Choose a card to Upgrade.",
                    "target_count": 1,
                    "can_confirm": False,
                    "cards": [strike, dagger_1, blade_dance_plus],
                },
            },
            api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1],
            yield_for_agent=False,
        )
        self.assertEqual(posted, [{"action": "select_card", "index": 0}, {"action": "confirm_selection"}])

    def test_35_yah_power_no_false_instant_energy_and_dislodge_trigger(self):
        reset_run_history()
        from sts2_auto.core.semantic_sieve import sieve_card_text

        yah_plus = _make_card(
            "YAH", "Yah!+", ctype="Power", cost=0,
            desc="Whenever you Dislodge an Arrow, gain [fool_energy_icon.png].",
            idx=0, target_type="Self", is_upgraded=True,
        )
        self.assertEqual(sieve_card_text(yah_plus, in_combat=True)["atomic"]["energy_gain"], 0)

        sky_shot = _make_card(
            "SKY_SHOT", "Sky Shot", cost=1,
            desc="Innate. Shoot an Arrow to deal 30 damage. Exhaust.", idx=1,
        )
        wah_ki = _make_card("WAH_KI", "Wah Ki", cost=1, desc="Deal 10 damage.", idx=2)
        wah_hammer = _make_card(
            "WAH_HAMMER", "Wah Hammer", cost=1,
            desc="Deal 9 damage. Deals double damage to Impaled enemies.", idx=3,
        )
        sculptor = _make_enemy("DEVOTED_SCULPTOR_0", "Devoted Sculptor", hp=120, max_hp=120, dmg=0)
        adv = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [sculptor]},
            "player": {
                "character": "The Fool", "hp": 70, "max_hp": 77, "block": 0, "energy": 3, "arrows": 1,
                "hand": [yah_plus, sky_shot, wah_ki, wah_hammer],
            },
        })
        played = [s for s in adv["recommended_sequence"] if s["action"] == "play_card"]
        self.assertLessEqual(sum(s.get("current_cost", 1) for s in played), 3, adv["recommended_sequence"])

        # Playing Yah!+ (0E, v0.115.0) before Recall+ (1E) on an Impaled enemy triggers +1 energy on Dislodge, enabling a 2-cost follow-up
        impaled_enemy = _make_enemy("SCULPTOR_1", "Devoted Sculptor", hp=60, max_hp=120, dmg=0)
        impaled_enemy["statuses"] = [{"id": "IMPALED_POWER", "name": "Impaled", "amount": 3}]
        recall_plus = _make_card(
            "RECALL", "Recall+", cost=1,
            desc="Dislodge an Arrow to put a card from your Discard Pile on top of your Draw Pile.",
            idx=1, is_upgraded=True,
        )
        heavy_nuke = _make_card("HEAVY_NUKE", "Heavy Blow", cost=2, desc="Deal 35 damage.", idx=2)
        adv_combo = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [impaled_enemy]},
            "player": {
                "character": "The Fool", "hp": 70, "max_hp": 77, "block": 0, "energy": 2, "arrows": 0,
                "hand": [yah_plus, recall_plus, heavy_nuke],
            },
        })
        combo_ids = [s["card_id"] for s in adv_combo["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(combo_ids, ["YAH", "RECALL", "HEAVY_NUKE"])

    def test_36_chemical_x_cost_x_hit_count_and_lethal(self):
        from sts2_auto.core import combat_engine as ce
        reset_run_history()
        repeat_shot = _make_card(
            "REPEAT_SHOT", "Repeat Shot+", cost="X",
            desc="Shoot an Arrow to deal 20 damage X times.", idx=0, is_upgraded=True,
        )
        wah_ki = _make_card("WAH_KI", "Wah Ki", cost=1, desc="Deal 30 damage.", idx=1)
        enemy_108 = _make_enemy("MECHA_KNIGHT_0", "Mecha Knight", hp=108, max_hp=120, dmg=15)
        player_cx = {
            "character": "The Fool", "hp": 70, "max_hp": 77, "block": 0, "energy": 3, "arrows": 2,
            "relics": [{"id": "CHEMICAL_X", "name": "Chemical X"}],
            "hand": [repeat_shot, wah_ki],
        }

        self.assertEqual(ce._estimate_card_hit_count(repeat_shot, current_energy=1, player=player_cx), 3)
        self.assertEqual(ce.estimate_card_damage(repeat_shot, current_energy=1, enemy=enemy_108, player=player_cx), 60)
        self.assertEqual(ce.estimate_card_damage(repeat_shot, current_energy=0, enemy=enemy_108, player=player_cx), 40)

        is_l, first_c, tot_dmg, _, _ = solve_lethal_knapsack(
            [repeat_shot, wah_ki], 3, 0, enemy_108, alive_enemy_count=1, alive_enemies=[enemy_108], player=player_cx
        )
        self.assertTrue(is_l)
        self.assertEqual(first_c["id"], "WAH_KI")
        self.assertGreaterEqual(tot_dmg, 108)

        adv = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [enemy_108]},
            "player": player_cx,
        })
        self.assertTrue(adv["has_guaranteed_lethal"])
        self.assertEqual(
            [s["card_id"] for s in adv["lethal_sequence"] if s["action"] == "play_card"],
            ["WAH_KI", "REPEAT_SHOT"],
        )

    def test_37_queen_boss_avoids_torch_head_amalgam_focus_and_kill(self):
        reset_run_history()
        amalgam = _make_enemy("TORCH_HEAD_AMALGAM_0", "Torch Head Amalgam", hp=36, max_hp=190, dmg=0)
        amalgam["statuses"] = [{"id": "MINION_POWER", "name": "Minion", "amount": 1}]
        queen = _make_enemy("QUEEN_0", "Queen", hp=80, max_hp=400, dmg=18)
        queen["block"] = 20

        repeat_shot = _make_card(
            "REPEAT_SHOT", "Repeat Shot+", cost="X",
            desc="Shoot an Arrow to deal 20 damage X times.", idx=0, is_upgraded=True,
        )
        adv = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 6, "is_play_phase": True, "enemies": [amalgam, queen]},
            "player": {
                "character": "The Fool", "hp": 59, "max_hp": 77, "block": 11, "energy": 3, "arrows": 1,
                "hand": [repeat_shot],
            },
        })
        played = [s for s in adv["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(len(played), 1)
        self.assertEqual(played[0]["target_id"], "QUEEN_0")

        # Even with 0 simulated damage (Quick Shot with 0 arrows), target defaults to QUEEN_0, never TORCH_HEAD_AMALGAM_0
        quick_shot = _make_card(
            "QUICK_SHOT", "Quick Shot", cost=0,
            desc="Shoot an Arrow to deal 10 damage.", idx=0,
        )
        adv_zero = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [amalgam, queen]},
            "player": {
                "character": "The Fool", "hp": 59, "max_hp": 77, "block": 0, "energy": 0, "arrows": 0,
                "hand": [quick_shot],
            },
        })
        played_zero = [s for s in adv_zero["recommended_sequence"] if s["action"] == "play_card"]
        if played_zero:
            self.assertEqual(played_zero[0]["target_id"], "QUEEN_0")

if __name__ == "__main__":
    unittest.main()

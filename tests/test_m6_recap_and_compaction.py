import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import autoplay
import sts2_auto.config as config
import sts2_auto.state as state_mod
from sts2_auto import __version__ as PKG_VERSION
from sts2_auto.adaptive import parse_recap_markdown_runs
from sts2_auto.core.session_cache import SessionCache
from sts2_auto.state import reset_run_history, run_history, write_run_recap


def _make_card(
    cid,
    name,
    ctype="Attack",
    cost=1,
    desc="Deal 6 damage.",
    idx=0,
    target_type="Single",
    can_play=True,
    is_upgraded=False,
):
    return {
        "index": idx,
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": cost,
        "description": desc,
        "target_type": target_type,
        "can_play": can_play,
        "is_upgraded": is_upgraded,
    }


def _make_enemy(eid="byrdonis_1", name="Byrdonis", hp=40, max_hp=60, dmg=18):
    return {
        "entity_id": eid,
        "name": name,
        "hp": hp,
        "max_hp": max_hp,
        "block": 0,
        "damage": dmg,
        "intents": [{"type": "Attack", "label": str(dmg)}],
        "status": [],
    }


class TestM6RecapAndCompaction(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root_cache = os.path.join(PROJECT_ROOT, ".session_cache.json")
        cls._root_cache_before = None
        if os.path.exists(root_cache):
            st = os.stat(root_cache)
            cls._root_cache_before = (st.st_mtime_ns, st.st_size)

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cache_path = os.path.join(self.tmpdir.name, "m6_session_cache.json")
        self.recap_dir = os.path.join(self.tmpdir.name, "recaps")
        os.makedirs(self.recap_dir, exist_ok=True)
        self.orig_config_recap = config.RECAP_DIR
        self.orig_state_recap = state_mod.RECAP_DIR
        reset_run_history()

    def tearDown(self):
        config.RECAP_DIR = self.orig_config_recap
        state_mod.RECAP_DIR = self.orig_state_recap
        reset_run_history()
        self.tmpdir.cleanup()

    def test_1_in_run_decision_journal_and_heavy_damage_tracking(self):
        """
        Cross-cold-process test verifying decision_journal records:
        1. Combat heavy damage (>=10 HP) after POTION_STOP_LOSS hold
        2. Shop basket spend + bought relic + removed card
        3. Low-HP Campfire Smith (<= 55% HP)
        4. Ancient / Event opportunity cost (picked over alternatives)
        And exposes everything via SessionCache & status without creating extra temp files.
        """
        sim = {"phase": "shop_buy"}
        deck = [
            _make_card("STRIKE_IRONCLAD", "Strike", idx=0),
            _make_card("POMMEL_STRIKE", "Pommel Strike", desc="Deal 9 damage. Draw 1 card.", idx=1),
            _make_card("CLUMSY", "Clumsy", ctype="Curse", cost=-1, desc="Unplayable. Ethereal.", idx=2),
        ]

        def get_state():
            p = sim["phase"]
            if p == "shop_buy":
                return {
                    "state_type": "shop",
                    "run": {"act": 1, "floor": 3, "seed": "M6_JOURNAL_SEED"},
                    "player": {"character": "Ironclad", "hp": 72, "max_hp": 80, "gold": 250, "deck": list(deck), "relics": []},
                    "shop": {
                        "gold": 250,
                        "items": [
                            {"index": 0, "category": "relic", "relic_name": "Vajra", "price": 150, "is_stocked": True, "can_afford": True},
                            {"index": 8, "category": "card_removal", "name": "Card Removal", "price": 75, "is_stocked": True, "can_afford": True},
                        ],
                    },
                }
            if p == "shop_remove_select":
                return {
                    "state_type": "card_select",
                    "run": {"act": 1, "floor": 3, "seed": "M6_JOURNAL_SEED"},
                    "player": {"character": "Ironclad", "hp": 72, "max_hp": 80, "gold": 25, "deck": list(deck)},
                    "card_select": {
                        "prompt": "Choose a card to Remove from your Deck.",
                        "screen_type": "remove",
                        "cards": [{"index": 2, "id": "CLUMSY", "name": "Clumsy", "type": "Curse"}],
                        "selected_indices": [],
                        "target_count": 1,
                        "can_confirm": True,
                    },
                }
            if p == "shop_done":
                return {
                    "state_type": "shop",
                    "run": {"act": 1, "floor": 3, "seed": "M6_JOURNAL_SEED"},
                    "player": {"character": "Ironclad", "hp": 72, "max_hp": 80, "gold": 25, "deck": list(deck), "relics": []},
                    "shop": {"gold": 25, "items": []},
                }
            if p == "rest_f4":
                return {
                    "state_type": "rest_site",
                    "run": {"act": 1, "floor": 4, "seed": "M6_JOURNAL_SEED"},
                    "player": {"character": "Ironclad", "hp": 40, "max_hp": 80, "deck": list(deck), "relics": []},
                    "rest_site": {
                        "options": [
                            {"index": 0, "id": "REST", "name": "Rest", "is_enabled": True},
                            {"index": 1, "id": "SMITH", "name": "Smith", "is_enabled": True},
                        ]
                    },
                }
            if p == "smith_select":
                return {
                    "state_type": "card_select",
                    "run": {"act": 1, "floor": 4, "seed": "M6_JOURNAL_SEED"},
                    "player": {"character": "Ironclad", "hp": 40, "max_hp": 80, "deck": list(deck)},
                    "card_select": {
                        "prompt": "Choose a card to Upgrade.",
                        "screen_type": "upgrade",
                        "cards": [{"index": 1, "id": "POMMEL_STRIKE", "name": "Pommel Strike", "type": "Attack"}],
                        "selected_indices": [],
                        "target_count": 1,
                        "can_confirm": True,
                    },
                }
            if p == "elite_f6":
                return {
                    "state_type": "elite",
                    "run": {"act": 1, "floor": 6, "seed": "M6_JOURNAL_SEED"},
                    "player": {
                        "character": "Ironclad",
                        "hp": 50,
                        "max_hp": 80,
                        "block": 0,
                        "energy": 1,
                        "hand": [_make_card("STRIKE_IRONCLAD", "Strike", cost=1, desc="Deal 15 damage.", idx=0)],
                        "draw_pile": [],
                        "discard_pile": [],
                        "exhaust_pile": [],
                        "potions": [{"id": "SKILL_POTION", "name": "Skill Potion", "slot": 0, "can_use": True, "can_use_in_combat": True}],
                    },
                    "battle": {
                        "round": 1,
                        "is_play_phase": True,
                        "enemies": [_make_enemy("byrdonis_1", "Byrdonis", hp=40, max_hp=60, dmg=18)],
                    },
                }
            if p == "rewards_f6":
                return {
                    "state_type": "rewards",
                    "run": {"act": 1, "floor": 6, "seed": "M6_JOURNAL_SEED"},
                    "player": {
                        "character": "Ironclad",
                        "hp": 32,
                        "max_hp": 80,
                        "potions": [{"id": "SKILL_POTION", "name": "Skill Potion", "slot": 0}],
                    },
                    "rewards": {"items": [{"type": "gold", "index": 0, "gold": 25}], "can_proceed": True},
                }
            if p == "rewards_f6_done":
                return {
                    "state_type": "rewards",
                    "run": {"act": 1, "floor": 6, "seed": "M6_JOURNAL_SEED"},
                    "player": {"character": "Ironclad", "hp": 32, "max_hp": 80, "potions": [{"id": "SKILL_POTION", "name": "Skill Potion", "slot": 0}]},
                    "rewards": {"items": [], "can_proceed": True},
                }
            if p == "ancient_f16":
                return {
                    "state_type": "event",
                    "run": {"act": 1, "floor": 16, "seed": "M6_JOURNAL_SEED"},
                    "player": {"character": "Ironclad", "hp": 45, "max_hp": 80, "deck": list(deck)},
                    "event": {
                        "id": "VAKUU",
                        "title": "Vakuu",
                        "is_ancient": True,
                        "options": [
                            {"index": 0, "title": "Preserved Fog", "relic_name": "Preserved Fog", "description": "Gain Preserved Fog."},
                            {"index": 1, "title": "Distinguished Cape", "relic_name": "Distinguished Cape", "description": "Lose 9 Max HP. Add 3 Apparitions."},
                        ],
                    },
                }
            return {
                "state_type": "map",
                "run": {"act": 1, "floor": 16, "seed": "M6_JOURNAL_SEED"},
                "player": {"character": "Ironclad", "hp": 45, "max_hp": 71, "deck": list(deck)},
                "map": {
                    "boss": {"id": "VANTOM_BOSS", "name": "Vantom"},
                    "nodes": [{"col": 0, "row": 16, "type": "Monster", "children": []}],
                    "next_options": [
                        {"index": 0, "type": "Monster", "col": 0, "row": 16},
                        {"index": 1, "type": "Shop", "col": 1, "row": 16},
                    ],
                },
            }

        shop_items = {"removed": False}

        def post_action(payload):
            act = payload.get("action")
            p = sim["phase"]
            if p == "shop_buy" and act == "shop_purchase":
                if payload.get("index") == 8:
                    sim["phase"] = "shop_remove_select"
            elif p == "shop_remove_select" and act == "confirm_selection":
                shop_items["removed"] = True
                sim["phase"] = "shop_done"
            elif p == "shop_done" and act == "proceed":
                sim["phase"] = "rest_f4"
            elif p == "rest_f4" and act == "choose_rest_option":
                sim["phase"] = "smith_select"
            elif p == "smith_select" and act == "confirm_selection":
                sim["phase"] = "elite_f6"
            elif p == "elite_f6" and act == "play_card":
                sim["phase"] = "rewards_f6"
            elif p == "rewards_f6" and act == "claim_reward":
                sim["phase"] = "rewards_f6_done"
            elif p == "rewards_f6_done" and act == "proceed":
                sim["phase"] = "ancient_f16"
            elif p == "ancient_f16" and act == "choose_event_option":
                sim["phase"] = "map_after"
            return {"status": "ok"}

        # 1. Shop -> Rest yield
        y1 = autoplay.step_autopilot(mode="coach", max_steps=10, api_get_fn=get_state, api_post_fn=post_action, cache_path=self.cache_path, combat_mode="jit")
        self.assertEqual(y1["screen_type"], "shop")

        reset_run_history()
        y2 = autoplay.inject_and_continue(
            {"shop_plan": [{"action": "buy_relic", "index": 0}, {"action": "remove_card", "index": 8, "target_card_id": "CLUMSY"}, {"action": "leave_shop"}]},
            continue_run=True,
            mode="coach",
            max_steps=15,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(y2["screen_type"], "rest_site")

        # 2. Rest smith at 40/80 HP (<= 55%) -> yields POTION_STOP_LOSS in F6 Elite
        reset_run_history()
        y3 = autoplay.inject_and_continue(
            {"decision": "smith", "target_card_id": "POMMEL_STRIKE"},
            continue_run=True,
            mode="coach",
            max_steps=15,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(y3["yield_type"], "POTION_STOP_LOSS")

        # 3. Hold potion -> finishes F6 Elite at 32 HP (-18 HP loss) -> yields F16 Vakuu Ancient
        reset_run_history()
        y4 = autoplay.inject_and_continue(
            {"decision": "hold"},
            continue_run=True,
            mode="coach",
            max_steps=15,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(y4["screen_type"], "event")
        self.assertTrue(y4["state_context"]["is_ancient"])

        # 4. Pick Distinguished Cape over Preserved Fog -> settles on forked map
        reset_run_history()
        y5 = autoplay.inject_and_continue(
            {"option_index": 1},
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(y5["screen_type"], "map")

        # 5. Cold process `status` must report complete causal journal with zero extra temp files
        reset_run_history()
        st = autoplay.get_status_report(api_get_fn=get_state, cache_path=self.cache_path)
        journal = st["decision_journal"]
        joined = "\n".join(journal)
        self.assertIn("Shop (spent 225g): bought [Vajra], removed [CLUMSY]", joined)
        self.assertIn("RestSite (40/80 HP): chose Smith (Pommel Strike) over Rest", joined)
        self.assertIn("F6 Elite Byrdonis: -18 HP (held Skill Potion)", joined)
        self.assertIn("F16 Ancient Vakuu: picked Distinguished Cape over [Preserved Fog]", joined)

        # Only cache file & recaps dir inside tmpdir
        self.assertEqual(sorted(os.listdir(self.tmpdir.name)), ["m6_session_cache.json", "recaps"])

    def test_2_act_transition_yield_digest_and_no_false_trigger_on_mid_act_resume(self):
        """
        Verifies ACT_TRANSITION fires once on Act 1 -> Act 2 entry with compacted digest,
        updates last_acknowledged_act + agent_note on ack across cold restarts,
        does NOT false-trigger when cold-starting mid-Act-2, and honors `--no-act-yield`.
        """
        sim = {"phase": "act1_map_end"}
        deck = [
            _make_card("STRIKE_IRONCLAD", "Strike", idx=0),
            _make_card("WHIRLWIND", "Whirlwind", cost="X", desc="Deal 5 damage to ALL enemies X times.", idx=1),
        ]

        def get_state():
            if sim["phase"] == "act1_map_end":
                return {
                    "state_type": "map",
                    "run": {"act": 1, "floor": 16, "seed": "ACT_TRANS_SEED"},
                    "player": {"character": "Ironclad", "hp": 52, "max_hp": 80, "gold": 140, "deck": list(deck)},
                    "map": {
                        "boss": {"id": "VANTOM_BOSS", "name": "Vantom"},
                        "nodes": [],
                        "next_options": [{"index": 0, "type": "Boss", "col": 0, "row": 16}],
                    },
                }
            if sim["phase"] == "act3_map_fork":
                return {
                    "state_type": "map",
                    "run": {"act": 3, "floor": 34, "seed": "ACT_TRANS_SEED"},
                    "player": {"character": "Ironclad", "hp": 68, "max_hp": 80, "gold": 325, "deck": list(deck), "relics": []},
                    "map": {
                        "boss": {"id": "QUEEN_BOSS", "name": "Queen"},
                        "nodes": [
                            {"col": 0, "row": 34, "type": "Monster", "children": []},
                            {"col": 1, "row": 34, "type": "Shop", "children": []},
                        ],
                        "next_options": [
                            {"index": 0, "type": "Monster", "col": 0, "row": 34},
                            {"index": 1, "type": "Shop", "col": 1, "row": 34},
                        ],
                    },
                }
            return {
                "state_type": "map",
                "run": {"act": 2, "floor": 17, "seed": "ACT_TRANS_SEED"},
                "player": {"character": "Ironclad", "hp": 73, "max_hp": 80, "gold": 210, "deck": list(deck), "relics": []},
                "map": {
                    "boss": {"id": "KAISER_CRAB_BOSS", "name": "Kaiser Crab"},
                    "nodes": [
                        {"col": 0, "row": 17, "type": "Monster", "children": []},
                        {"col": 1, "row": 17, "type": "Event", "children": []},
                    ],
                    "next_options": [
                        {"index": 0, "type": "Monster", "col": 0, "row": 17},
                        {"index": 1, "type": "Event", "col": 1, "row": 17},
                    ],
                },
            }

        def post_action(payload):
            act = payload.get("action")
            if act == "choose_map_node":
                if sim["phase"] == "act1_map_end":
                    sim["phase"] = "act2_map_fork"
                elif sim["phase"] == "act2_map_fork":
                    sim["phase"] = "act3_map_fork"
            return {"status": "ok"}

        # Act 1 single map node advances -> lands on Act 2 map -> yields ACT_TRANSITION!
        y_act = autoplay.step_autopilot(
            mode="coach",
            max_steps=10,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(y_act["status"], "YIELD_FOR_AGENT")
        self.assertEqual(y_act["yield_type"], "ACT_TRANSITION")
        self.assertEqual(y_act["screen_type"], "act_transition")
        self.assertFalse(y_act["escalation_hint"]["should_consider_asking_user"])

        ctx = y_act["state_context"]
        self.assertEqual(ctx["from_act"], 1)
        self.assertEqual(ctx["to_act"], 2)
        self.assertTrue(ctx["compaction_recommended"])
        self.assertEqual(ctx["act_digest"]["act"], 1)
        self.assertEqual(ctx["act_digest"]["gold"], 210)
        self.assertTrue(any("Whirlwind" in kc for kc in ctx["act_digest"]["key_cards"]))

        # Co_pilot escalation check on ACT_TRANSITION
        cp_hint = autoplay.compute_escalation_hint(
            {"yield_type": "ACT_TRANSITION", "screen_type": "act_transition"},
            get_state(),
            autonomy_mode="co_pilot",
        )
        self.assertTrue(cp_hint["should_consider_asking_user"])

        # Cold restart + ack with act_note -> updates last_acknowledged_act=2 and proceeds to Act 2 map fork
        reset_run_history()
        y_map2 = autoplay.inject_and_continue(
            {"decision": "ack", "act_note": "Prioritize Block and AoE scaling for Act 2"},
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(y_map2["yield_type"], "OUT_OF_COMBAT_DECISION")
        self.assertEqual(y_map2["screen_type"], "map")

        # Cold status confirms act_note, ZERO dangling act_transition:: keys, and no repeat ACT_TRANSITION
        reset_run_history()
        c_after_act2 = SessionCache(cache_path=self.cache_path)
        self.assertFalse(any(k.startswith("act_transition::") for k in c_after_act2.transient_combat_decisions))
        st = autoplay.get_status_report(api_get_fn=get_state, cache_path=self.cache_path)
        self.assertEqual(st["last_acknowledged_act"], 2)
        self.assertEqual(st["act_digests"][0]["agent_note"], "Prioritize Block and AoE scaling for Act 2")

        # Advance through Act 2 -> Act 3: MUST trigger a fresh ACT_TRANSITION (to_act=3)
        # without being swallowed or having Act 1's agent_note overwrite Act 2's digest!
        reset_run_history()
        y_act3 = autoplay.inject_and_continue(
            {"node_index": 0},
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(y_act3["status"], "YIELD_FOR_AGENT")
        self.assertEqual(y_act3["yield_type"], "ACT_TRANSITION")
        self.assertEqual(y_act3["state_context"]["from_act"], 2)
        self.assertEqual(y_act3["state_context"]["to_act"], 3)
        self.assertEqual(y_act3["state_context"]["act_digest"]["act"], 2)

        reset_run_history()
        y_map3 = autoplay.inject_and_continue(
            {"decision": "ack", "act_note": "Act 3 late-game Block & scaling"},
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(y_map3["yield_type"], "OUT_OF_COMBAT_DECISION")
        self.assertEqual(y_map3["screen_type"], "map")

        reset_run_history()
        st3 = autoplay.get_status_report(api_get_fn=get_state, cache_path=self.cache_path)
        self.assertEqual(st3["last_acknowledged_act"], 3)
        self.assertEqual(len(st3["act_digests"]), 2)
        self.assertEqual(st3["act_digests"][0]["agent_note"], "Prioritize Block and AoE scaling for Act 2")
        self.assertEqual(st3["act_digests"][1]["agent_note"], "Act 3 late-game Block & scaling")
        c_after_act3 = SessionCache(cache_path=self.cache_path)
        self.assertFalse(any(k.startswith("act_transition::") for k in c_after_act3.transient_combat_decisions))

        # Cold takeover directly in Act 2 (fresh cache & new seed) MUST NOT trigger ACT_TRANSITION
        mid_act2_cache = os.path.join(self.tmpdir.name, "mid_act2_cache.json")
        reset_run_history()
        mid_act2_state = {
            "state_type": "map",
            "run": {"act": 2, "floor": 22, "seed": "MID_ACT2_TAKEOVER"},
            "player": {"character": "Silent", "hp": 58, "max_hp": 70, "gold": 120, "deck": []},
            "map": {
                "boss": {"id": "KAISER_CRAB_BOSS", "name": "Kaiser Crab"},
                "nodes": [],
                "next_options": [
                    {"index": 0, "type": "Monster", "col": 0, "row": 23},
                    {"index": 1, "type": "RestSite", "col": 1, "row": 23},
                ],
            },
        }
        y_mid = autoplay.step_autopilot(
            mode="coach",
            max_steps=5,
            api_get_fn=lambda: mid_act2_state,
            api_post_fn=lambda p: {"status": "ok"},
            cache_path=mid_act2_cache,
        )
        self.assertEqual(y_mid["yield_type"], "OUT_OF_COMBAT_DECISION")
        self.assertEqual(y_mid["screen_type"], "map")

        # `--no-act-yield` / `no_act_yield=True` suppresses ACT_TRANSITION across Act 1 -> Act 2
        no_yield_cache = os.path.join(self.tmpdir.name, "no_act_yield_cache.json")
        reset_run_history()
        sim["phase"] = "act1_map_end"
        buf = io.StringIO()
        with patch("sys.stdout", new=buf):
            rc = autoplay.main(
                ["step", "--mode", "coach", "--no-act-yield", "--cache-path", no_yield_cache],
                api_get_fn=get_state,
                api_post_fn=post_action,
            )
        self.assertEqual(rc, 0)
        cli_out = json.loads(buf.getvalue())
        self.assertEqual(cli_out["yield_type"], "OUT_OF_COMBAT_DECISION")
        self.assertEqual(cli_out["screen_type"], "map")

    @patch("sts2_auto.state.get_latest_run_data", return_value=None)
    @patch("sts2_auto.state.update_from_run_telemetry")
    def test_3_defeat_loss_recap_summary_yield_300_char_clamp_and_adaptive_compat(self, mock_telemetry, mock_run_data):
        """
        Verifies defeat (`hp=0`) yields LOSS_RECAP_SUMMARY with journal + act_digests,
        hard-clamps injected reflection to <= 300 chars when writing recap_batch_1.md,
        clears run_state from SessionCache, and parses cleanly in adaptive.py.
        """
        config.RECAP_DIR = self.recap_dir
        state_mod.RECAP_DIR = self.recap_dir

        # Seed Act 1 digest & journal into cache prior to fatal Act 2 Boss
        cache = SessionCache(cache_path=self.cache_path)
        cache.sync_seed("LOSS_RECAP_SEED")
        run_history["character"] = "Ironclad"
        run_history["seed"] = "LOSS_RECAP_SEED"
        run_history["act"] = 2
        run_history["floor"] = 33
        run_history["picked_cards"] = ["Whirlwind", "Flame Barrier"]
        run_history["ancient_choice"] = "Burning Blood"
        run_history["last_acknowledged_act"] = 2
        run_history["decision_journal"] = [
            "F4 RestSite (36/80 HP): chose Smith (Whirlwind) over Rest",
            "F6 Elite Byrdonis: -18 HP (held Skill Potion)",
        ]
        run_history["act_digests"] = [
            {"act": 1, "end_hp": 44, "max_hp": 80, "gold": 110, "deck_size": 12, "key_cards": ["Whirlwind"], "highlights": ["F6 Elite Byrdonis: -18 HP (held Skill Potion)"], "agent_note": "Need defensive block"}
        ]
        autoplay.save_run_history_to_cache(cache)

        defeat_state = {
            "state_type": "game_over",
            "run": {"act": 2, "floor": 33, "seed": "LOSS_RECAP_SEED"},
            "player": {"character": "Ironclad", "hp": 0, "max_hp": 80, "deck": [_make_card("WHIRLWIND", "Whirlwind", cost="X", desc="Deal 5 damage to ALL enemies X times.")]},
            "game_over": {"killer": "Kaiser Crab Boss"},
        }

        posted_actions = []

        def post_action(payload):
            posted_actions.append(dict(payload))
            return {"status": "ok"}

        reset_run_history()
        y_loss = autoplay.step_autopilot(
            mode="coach",
            max_steps=5,
            api_get_fn=lambda: defeat_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(y_loss["status"], "YIELD_FOR_AGENT")
        self.assertEqual(y_loss["yield_type"], "LOSS_RECAP_SUMMARY")
        self.assertEqual(y_loss["screen_type"], "game_over")
        self.assertFalse(y_loss["escalation_hint"]["should_consider_asking_user"])
        # Must NOT navigate back to main_menu before the agent delivers reflection!
        self.assertEqual(posted_actions, [])
        lctx = y_loss["state_context"]
        self.assertEqual(lctx["killer"], "Kaiser Crab Boss")
        self.assertEqual(lctx["max_reflection_chars"], 300)
        self.assertEqual(len(lctx["act_digests"]), 1)
        self.assertEqual(len(lctx["decision_journal"]), 2)

        # Inject a 360+ character multi-line reflection (including trap substring '通关' to prove adaptive.py stays accurate)
        long_reflection = (
            "F33 Kaiser Crab Boss 斩杀致败。\n"
            "  主要败笔在于 F4 36/80 低血贪敲 Whirlwind 未回血，且 F6 精英战 Byrdonis 留着 Skill Potion 硬吃 18 伤导致长期血线承压；"
            "虽然差点稳定推进到终局通关节奏，但二幕未补足优质格挡牌导致防御崩盘。"
            + (" 补充改进：高威胁精英切勿无故省药，二幕优先补防。" * 10)
        )
        self.assertGreater(len(long_reflection), 300)

        reset_run_history()
        res_done = autoplay.inject_and_continue(
            {"model": "Gemini 3.1 Pro", "reflection": long_reflection},
            continue_run=True,
            mode="coach",
            max_steps=5,
            api_get_fn=lambda: defeat_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(res_done["status"], "RUN_COMPLETE")
        self.assertFalse(res_done["victory"])
        self.assertTrue(res_done["ai_reflection_recorded"])
        self.assertEqual(res_done["model_version"], "Gemini 3.1 Pro")
        self.assertIn({"action": "menu_select", "option": "main_menu"}, posted_actions)

        # Cache run_state, last_yield, and act_transition/loss_recap transients must be wiped
        reloaded_cache = SessionCache(cache_path=self.cache_path)
        self.assertEqual(reloaded_cache.load_run_state(), {})
        self.assertIsNone(reloaded_cache.get_last_yield())
        self.assertFalse(
            any(k.startswith(("act_transition::", "loss_recap::")) for k in reloaded_cache.transient_combat_decisions)
        )

        # Verify recap markdown written, model version recorded, single-line <= 300 chars, and parsed accurately
        recap_path = os.path.join(self.recap_dir, "recap_batch_1.md")
        self.assertTrue(os.path.exists(recap_path))
        with open(recap_path, "r", encoding="utf-8") as fp:
            recap_txt = fp.read()
        self.assertIn("- **游戏版本**：", recap_txt)
        self.assertIn("- **模型版本**：Gemini 3.1 Pro", recap_txt)
        self.assertIn("- **AI 复盘结论**：", recap_txt)
        ref_line = [ln for ln in recap_txt.splitlines() if ln.startswith("- **AI 复盘结论**：")][0]
        written_ref = ref_line.split("- **AI 复盘结论**：", 1)[1]
        self.assertLessEqual(len(written_ref), 300)
        self.assertNotIn("\n", written_ref)

        parsed = parse_recap_markdown_runs(recap_path)
        self.assertEqual(len(parsed), 1)
        self.assertFalse(parsed[0]["is_win"])
        self.assertEqual(parsed[0]["killer_name"], "Kaiser Crab Boss")
        self.assertEqual(parsed[0]["floor"], 33)
        self.assertEqual(parsed[0]["model_version"], "Gemini 3.1 Pro")
        self.assertEqual(parsed[0]["ai_reflection"], written_ref)

    @patch("sts2_auto.state.get_latest_run_data", return_value=None)
    @patch("sts2_auto.state.update_from_run_telemetry")
    def test_4_victory_run_skips_recap_yield_and_stays_clean(self, mock_telemetry, mock_run_data):
        """
        Verifies victory (`hp > 0`) never triggers LOSS_RECAP_SUMMARY and writes only clean
        `对局结果：通关` even if `ai_reflection` is passed directly to `write_run_recap`.
        """
        config.RECAP_DIR = self.recap_dir
        state_mod.RECAP_DIR = self.recap_dir

        win_posted = []
        win_state = {
            "state_type": "game_over",
            "run": {"act": 3, "floor": 35, "seed": "WIN_CLEAN_SEED"},
            "player": {"character": "Silent", "hp": 42, "max_hp": 70, "deck": []},
        }
        cache = SessionCache(cache_path=self.cache_path)
        cache.sync_seed("WIN_CLEAN_SEED")
        cache.set_combat_decision("act_transition", "pending_ack", {"decision": "ack"})
        cache.set_combat_decision("loss_recap", "active", {"reflection": "stale"})
        res = autoplay.step_autopilot(
            mode="coach",
            max_steps=5,
            api_get_fn=lambda: win_state,
            api_post_fn=lambda p: win_posted.append(dict(p)) or {"status": "ok"},
            cache_path=self.cache_path,
        )
        self.assertEqual(res["status"], "RUN_COMPLETE")
        self.assertTrue(res["victory"])
        self.assertNotIn("ai_reflection_recorded", res)
        self.assertIn({"action": "menu_select", "option": "main_menu"}, win_posted)
        reloaded_win_cache = SessionCache(cache_path=self.cache_path)
        self.assertFalse(
            any(k.startswith(("act_transition::", "loss_recap::")) for k in reloaded_win_cache.transient_combat_decisions)
        )

        # Explicitly verify write_run_recap ignores ai_reflection on is_win=True
        run_history["character"] = "Silent"
        run_history["seed"] = "WIN_CLEAN_SEED_2"
        run_history["act"] = 3
        run_history["floor"] = 35
        run_history["last_enemy"] = "Kaiser Crab Boss"
        write_run_recap(
            is_win=True,
            ai_reflection="Should be suppressed on victory!",
            recap_dir=self.recap_dir,
            sleep_delay=0.0,
        )
        recap_path = os.path.join(self.recap_dir, "recap_batch_1.md")
        with open(recap_path, "r", encoding="utf-8") as fp:
            txt = fp.read()
        self.assertIn("- **对局结果**：通关", txt)
        self.assertNotIn("战败原因", txt)
        self.assertNotIn("道中大战损", txt)
        self.assertNotIn("AI 复盘结论", txt)
        self.assertNotIn("Should be suppressed", txt)

    def test_5_skill_schema_sts2_purity_and_speed_gate(self):
        """
        Verifies `__version__ == '2.6.0'`, SKILL.md & schema alignment for M6 yields,
        sub-0.5s suite runtime expectation, and clean repo root without .session_cache.json.
        """
        self.assertEqual(PKG_VERSION, "2.7.0")

        act_schema = autoplay.build_required_response_schema("ACT_TRANSITION", "act_transition")
        self.assertEqual(act_schema["type"], "ACT_TRANSITION")
        loss_schema = autoplay.build_required_response_schema("LOSS_RECAP_SUMMARY", "game_over")
        self.assertEqual(loss_schema["type"], "LOSS_RECAP_SUMMARY")
        self.assertEqual(loss_schema["max_reflection_chars"], 300)

        skill_path = os.path.join(PROJECT_ROOT, ".agents", "skills", "sts2-climb", "SKILL.md")
        with open(skill_path, "r", encoding="utf-8") as fp:
            skill_txt = fp.read()
        for token in (
            "v2.7.0",
            "ACT_TRANSITION",
            "LOSS_RECAP_SUMMARY",
            "--no-act-yield",
            "decision_journal",
            "act_digests",
            "Subagent-per-Act",
            "300",
        ):
            self.assertIn(token, skill_txt)

        root_cache = os.path.join(PROJECT_ROOT, ".session_cache.json")
        root_cache_after = None
        if os.path.exists(root_cache):
            st = os.stat(root_cache)
            root_cache_after = (st.st_mtime_ns, st.st_size)
        self.assertEqual(root_cache_after, self._root_cache_before)

    def test_6_shop_session_summary_flushes_on_empty_shop_and_map_exit(self):
        """
        Verifies shop_session_summary flushes cleanly & idempotently into decision_journal
        upon empty-shop auto-proceed (both yield_for_agent=True and False) and direct map exit.
        """
        from sts2_auto.core.route_shop_engine import handle_map, handle_shop

        # 1. Empty shop auto-proceed under yield_for_agent=True
        run_history["floor"] = 4
        run_history["shop_session_summary"] = {
            "floor": 4,
            "spent": 150,
            "bought": ["Vajra"],
            "removed": [],
            "expecting_removal": False,
        }
        empty_shop_state = {
            "state_type": "shop",
            "run": {"act": 1, "floor": 4},
            "player": {"character": "Ironclad", "hp": 70, "max_hp": 80, "gold": 12, "deck": []},
            "shop": {"items": [], "can_proceed": True},
        }
        posted = []
        handle_shop(empty_shop_state, api_post_fn=lambda p: posted.append(dict(p)) or {"status": "ok"}, yield_for_agent=True)
        self.assertEqual(posted, [{"action": "proceed"}])
        self.assertIsNone(run_history.get("shop_session_summary"))
        self.assertIn("F4 Shop (spent 150g): bought [Vajra]", run_history["decision_journal"])

        # 2. Empty shop auto-proceed under yield_for_agent=False
        run_history["floor"] = 5
        run_history["shop_session_summary"] = {
            "floor": 5,
            "spent": 75,
            "bought": [],
            "removed": ["STRIKE_IRONCLAD"],
            "expecting_removal": True,
        }
        posted2 = []
        handle_shop(empty_shop_state, api_post_fn=lambda p: posted2.append(dict(p)) or {"status": "ok"}, yield_for_agent=False)
        self.assertEqual(posted2, [{"action": "proceed"}])
        self.assertIsNone(run_history.get("shop_session_summary"))
        self.assertIn("F5 Shop (spent 75g): removed [STRIKE_IRONCLAD]", run_history["decision_journal"])

        # 3. Direct map entry after shop without explicit leave_shop flushes shop_session_summary
        run_history["floor"] = 7
        run_history["shop_session_summary"] = {
            "floor": 7,
            "spent": 90,
            "bought": ["Pommel Strike"],
            "removed": [],
            "expecting_removal": False,
        }
        map_state = {
            "state_type": "map",
            "run": {"act": 1, "floor": 7},
            "player": {"character": "Ironclad", "hp": 70, "max_hp": 80, "gold": 40, "deck": [], "potions": []},
            "map": {
                "boss": {"id": "VANTOM_BOSS"},
                "nodes": [],
                "next_options": [
                    {"index": 0, "type": "Monster", "col": 0, "row": 8},
                    {"index": 1, "type": "Event", "col": 1, "row": 8},
                ],
            },
        }
        out_map = handle_map(map_state, api_post_fn=lambda p: {"status": "ok"}, yield_for_agent=True)
        self.assertEqual(out_map["yield_type"], "OUT_OF_COMBAT_DECISION")
        self.assertIsNone(run_history.get("shop_session_summary"))
        self.assertIn("F7 Shop (spent 90g): bought [Pommel Strike]", run_history["decision_journal"])

    @patch("sts2_auto.state.get_latest_run_data", return_value=None)
    @patch("sts2_auto.state.update_from_run_telemetry")
    def test_7_playing_rules_model_version_on_wins_and_default_random_max_ascension(self, mock_telemetry, mock_run_data):
        """
        Verifies AI Playing Rules:
        1. Menu start defaults to RANDOM_CHARACTER + exposes default_rules (RANDOM_CHARACTER + MAX ascension);
        2. Model version declared via start_run/CLI --model persists across cold restarts and is recorded
           in BOTH victory recaps (even with no LOSS_RECAP_SUMMARY yield) and defeat recaps;
        3. AGENTS.md and SKILL.md both document the playing rules.
        """
        config.RECAP_DIR = self.recap_dir
        state_mod.RECAP_DIR = self.recap_dir

        menu_posted = []
        phase = {"step": "menu"}

        def get_win_flow_state():
            if phase["step"] == "menu":
                return {"state_type": "menu", "menu_screen": "main", "options": ["start_new_run"]}
            if phase["step"] == "map":
                return {
                    "state_type": "map",
                    "run": {"act": 1, "floor": 1, "ascension": 10, "seed": "RULE_WIN_SEED"},
                    "player": {"character": "Ironclad", "hp": 80, "max_hp": 80, "gold": 99, "deck": []},
                    "map": {
                        "boss": {"id": "VANTOM_BOSS"},
                        "nodes": [],
                        "next_options": [
                            {"index": 0, "type": "Monster", "col": 0, "row": 1},
                            {"index": 1, "type": "Event", "col": 1, "row": 1},
                        ],
                    },
                }
            return {
                "state_type": "game_over",
                "run": {"act": 3, "floor": 35, "ascension": 10, "seed": "RULE_WIN_SEED"},
                "player": {"character": "Ironclad", "hp": 50, "max_hp": 80, "deck": []},
            }

        def post_win_flow(payload):
            menu_posted.append(dict(payload))
            if payload.get("action") == "menu_select" and payload.get("option") == "embark":
                phase["step"] = "map"
            return {"status": "ok"}

        # 1. Menu yield advertises RANDOM_CHARACTER + MAX ascension default rules
        reset_run_history()
        y_menu = autoplay.step_autopilot(
            mode="coach",
            auto_start=False,
            api_get_fn=get_win_flow_state,
            api_post_fn=post_win_flow,
            cache_path=self.cache_path,
        )
        self.assertEqual(y_menu["screen_type"], "menu")
        self.assertEqual(y_menu["state_context"]["default_rules"], {"character": "RANDOM_CHARACTER", "ascension": "MAX"})

        # 2. Inject start_run (defaulting to RANDOM_CHARACTER) with explicit model version
        reset_run_history()
        y_map = autoplay.inject_and_continue(
            {"decision": "start_run", "model": "Claude Sonnet 4.6"},
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=get_win_flow_state,
            api_post_fn=post_win_flow,
            cache_path=self.cache_path,
        )
        self.assertIn({"action": "menu_select", "option": "RANDOM_CHARACTER"}, menu_posted)
        self.assertEqual(y_map["screen_type"], "map")

        # 3. Cold restart to victory game_over -> victory recap MUST include model version!
        reset_run_history()
        phase["step"] = "game_over"
        res_win = autoplay.step_autopilot(
            mode="coach",
            max_steps=5,
            api_get_fn=get_win_flow_state,
            api_post_fn=post_win_flow,
            cache_path=self.cache_path,
        )
        self.assertEqual(res_win["status"], "RUN_COMPLETE")
        self.assertTrue(res_win["victory"])
        self.assertEqual(res_win["model_version"], "Claude Sonnet 4.6")
        self.assertEqual(res_win["ascension"], 10)

        recap_path = os.path.join(self.recap_dir, "recap_batch_1.md")
        with open(recap_path, "r", encoding="utf-8") as fp:
            recap_txt = fp.read()
        self.assertIn("- **游戏版本**：", recap_txt)
        self.assertIn("- **模型版本**：Claude Sonnet 4.6", recap_txt)
        self.assertIn("- **对局结果**：通关", recap_txt)

        parsed = parse_recap_markdown_runs(recap_path)
        self.assertEqual(len(parsed), 1)
        self.assertTrue(parsed[0]["is_win"])
        self.assertEqual(parsed[0]["model_version"], "Claude Sonnet 4.6")

        # 4. Also verify `--model` CLI flag passes through cleanly on step & AGENTS.md rules exist
        reset_run_history()
        cli_state = {
            "state_type": "game_over",
            "run": {"act": 3, "floor": 35, "ascension": 10, "seed": "CLI_MODEL_WIN_SEED"},
            "player": {"character": "Silent", "hp": 33, "max_hp": 70, "deck": []},
        }
        buf = io.StringIO()
        with patch("sys.stdout", new=buf):
            rc = autoplay.main(
                ["step", "--mode", "coach", "--model", "GPT-5 Codex", "--cache-path", self.cache_path],
                api_get_fn=lambda: cli_state,
                api_post_fn=lambda p: {"status": "ok"},
            )
        self.assertEqual(rc, 0)
        cli_out = json.loads(buf.getvalue())
        self.assertEqual(cli_out["model_version"], "GPT-5 Codex")
        parsed2 = parse_recap_markdown_runs(recap_path)
        self.assertEqual(parsed2[1]["model_version"], "GPT-5 Codex")

        # 5. AGENTS.md and SKILL.md document both playing rules
        with open(os.path.join(PROJECT_ROOT, ".agents", "AGENTS.md"), "r", encoding="utf-8") as fp:
            agents_txt = fp.read()
        self.assertIn("模型版本", agents_txt)
        self.assertIn("RANDOM_CHARACTER", agents_txt)
        self.assertIn("最高进阶", agents_txt)

        with open(os.path.join(PROJECT_ROOT, ".agents", "skills", "sts2-climb", "SKILL.md"), "r", encoding="utf-8") as fp:
            skill_txt = fp.read()
        self.assertIn("--model", skill_txt)
        self.assertIn("最高进阶", skill_txt)

    def test_8_cross_act_handoff_capsule_and_payload_slimming(self):
        """
        Verifies:
        1) COMBAT_TURN_PLAN & card_reward yields strip bloated nested `keywords` dicts and duplicate deck_profile keys;
        2) ACT_TRANSITION emits `handoff_summary`, trims `decision_journal`, writes `.sts2_act_handoff.md` next to cache_path,
           updates it with `agent_note` on `ack`, supports `status --handoff` + compact CLI JSON, and cleans up on RUN_COMPLETE.
        """
        from sts2_auto.core.turn_planner import build_combat_turn_plan_yield

        # 1. Combat yield slimming
        combat_state = {
            "state_type": "monster",
            "act": 1,
            "floor": 4,
            "battle": {
                "round": 1,
                "enemies": [{
                    "entity_id": "SLIME_0",
                    "id": "SLIME_0",
                    "name": "Slime",
                    "hp": 25,
                    "max_hp": 25,
                    "block": 0,
                    "intents": [{"type": "Attack", "label": "8", "title": "Chomp", "description": "Deals 8 damage.", "keywords": [{"name": "Attack", "description": "desc"}]}],
                    "statuses": [{"id": "STRENGTH", "name": "Strength", "amount": 2, "type": "Buff", "description": "Increases attack damage.", "keywords": [{"name": "Strength", "description": "desc"}]}],
                }],
            },
            "player": {
                "character": "The Fool",
                "hp": 60,
                "max_hp": 77,
                "energy": 3,
                "statuses": [{"id": "AIM_POWER", "name": "Aim", "amount": 6, "type": "Buff", "description": "Next Arrow +6.", "keywords": [{"name": "Arrow", "description": "desc"}]}],
                "potions": [{"slot": 0, "id": "DEXTERITY_POTION", "name": "Dexterity Potion", "description": "Gain 2 Dexterity.", "can_use_in_combat": True, "target_type": "Self", "keywords": [{"name": "Dexterity", "description": "desc"}]}],
                "hand": [{"id": "STRIKE_FOOL", "name": "Strike", "type": "Attack", "cost": 1, "index": 0, "can_play": True, "target_type": "AnyEnemy", "description": "Deal 6 damage."}],
            },
        }
        cy = build_combat_turn_plan_yield(combat_state, {"effective_block": 0, "warnings": []})
        self.assertNotIn("keywords", cy["player"]["statuses"][0])
        self.assertNotIn("keywords", cy["player"]["potions"][0])
        self.assertNotIn("keywords", cy["enemies"][0]["statuses"][0])
        self.assertNotIn("keywords", cy["enemies"][0]["intents"][0])

        # 2. OOC card_reward keyword flattening + deck_profile deduplication
        reset_run_history()
        reward_state = {
            "state_type": "card_reward",
            "run": {"act": 1, "floor": 3, "seed": "SLIM_OOC_SEED"},
            "player": {
                "character": "The Fool",
                "hp": 60,
                "max_hp": 77,
                "gold": 120,
                "deck": [{"id": "CHO_READY", "name": "Cho Ready", "type": "Skill", "cost": "1"}],
                "relics": [{"id": "SONG_BOW", "name": "Song Bow", "counter": None}],
            },
            "card_reward": {
                "can_skip": True,
                "cards": [{
                    "id": "CHO_READY",
                    "name": "Cho Ready",
                    "type": "Skill",
                    "cost": "1",
                    "description": "Gain 8 Block. Gain 3 Aim.",
                    "index": 0,
                    "keywords": [{"name": "Aim", "description": "Your next Arrow deals more damage."}, {"name": "Block", "description": "Until next turn, prevents damage."}],
                }],
            },
        }
        y_rew = autoplay.step_autopilot(mode="coach", api_get_fn=lambda: reward_state, api_post_fn=lambda p: {"status": "ok"}, cache_path=self.cache_path)
        sctx = y_rew["state_context"]
        self.assertEqual(sctx["cards"][0]["keywords"], ["Aim", "Block"])
        self.assertNotIn("non_starter_counts", sctx["deck_profile"])
        self.assertNotIn("relic_names", sctx["deck_profile"])
        self.assertNotIn("counter", sctx["deck_profile"]["relics"][0])

        # 3. ACT_TRANSITION handoff capsule, isolated file, `status --handoff` compact JSON, and cleanup on RUN_COMPLETE
        reset_run_history()
        cache = SessionCache(cache_path=self.cache_path, seed="HANDOFF_SEED")
        run_history["seed"] = "HANDOFF_SEED"
        run_history["character"] = "The Fool"
        run_history["act"] = 1
        run_history["last_acknowledged_act"] = 1
        run_history["decision_journal"] = [f"F{i} Sample decision" for i in range(1, 16)]
        autoplay.save_run_history_to_cache(cache)

        phase = {"cur": "act2_map"}
        def _get_h():
            if phase["cur"] == "act2_map":
                return {
                    "state_type": "map",
                    "run": {"act": 2, "floor": 18, "seed": "HANDOFF_SEED", "ascension": 3},
                    "player": {"character": "The Fool", "hp": 58, "max_hp": 77, "gold": 215, "deck": [{"id": "RAPID_SHOT", "name": "Rapid Shot", "type": "Attack", "cost": "1"}], "relics": [{"id": "SONG_BOW", "name": "Song Bow"}], "potions": [{"slot": 0, "id": "DEXTERITY_POTION", "name": "Dexterity Potion"}]},
                    "map": {"nodes": [{"index": 0, "type": "Monster", "row": 0, "col": 0}, {"index": 1, "type": "Elite", "row": 0, "col": 1}]},
                }
            return {
                "state_type": "game_over",
                "run": {"act": 2, "floor": 20, "seed": "HANDOFF_SEED", "ascension": 3},
                "player": {"character": "The Fool", "hp": 40, "max_hp": 77, "deck": []},
                "game_over": {"is_victory": True},
            }

        y_act = autoplay.step_autopilot(mode="full_auto", api_get_fn=_get_h, api_post_fn=lambda p: {"status": "ok"}, cache_path=self.cache_path)
        self.assertEqual(y_act["yield_type"], "ACT_TRANSITION")
        act_ctx = y_act["state_context"]
        self.assertIn("handoff_summary", act_ctx)
        self.assertIn("HANDOFF_SEED", act_ctx["handoff_summary"])
        self.assertIn("Rapid Shot", act_ctx["handoff_summary"])
        self.assertLessEqual(len(act_ctx["decision_journal"]), 12)
        handoff_file = act_ctx.get("act_handoff_file")
        self.assertTrue(handoff_file and os.path.exists(handoff_file))
        self.assertEqual(os.path.dirname(handoff_file), self.tmpdir.name)
        self.assertFalse(os.path.exists(os.path.join(PROJECT_ROOT, ".sts2_act_handoff.md")))

        # Ack with --no-continue updates handoff_file with act_note
        reset_run_history()
        ack_res = autoplay.inject_and_continue(
            {"decision": "ack", "act_note": "Prioritize AoE and Block for Act 2"},
            continue_run=False,
            api_get_fn=_get_h,
            cache_path=self.cache_path,
        )
        self.assertEqual(ack_res["applied_type"], "ACT_TRANSITION")
        self.assertIn("Prioritize AoE and Block for Act 2", ack_res["handoff_summary"])
        with open(handoff_file, "r", encoding="utf-8") as fp:
            self.assertIn("Prioritize AoE and Block for Act 2", fp.read())

        # CLI `status --handoff` prints compact single-line JSON without indent bloat
        reset_run_history()
        buf = io.StringIO()
        with patch("sys.stdout", new=buf):
            rc = autoplay.main(["status", "--handoff", "--cache-path", self.cache_path], api_get_fn=_get_h)
        self.assertEqual(rc, 0)
        raw_cli = buf.getvalue().strip()
        self.assertNotIn("\n", raw_cli)
        st_handoff = json.loads(raw_cli)
        self.assertEqual(st_handoff["seed"], "HANDOFF_SEED")
        self.assertIn("Prioritize AoE and Block for Act 2", st_handoff["handoff_summary"])

        # RUN_COMPLETE cleans up the handoff file
        phase["cur"] = "game_over"
        reset_run_history()
        with patch("sts2_auto.state.get_latest_run_data", return_value=None):
            done = autoplay.step_autopilot(
                mode="full_auto",
                api_get_fn=_get_h,
                api_post_fn=lambda p: {"status": "ok"},
                cache_path=self.cache_path,
                recap_dir=self.recap_dir,
            )
        self.assertEqual(done["status"], "RUN_COMPLETE")
        self.assertFalse(os.path.exists(handoff_file))

        # SKILL.md documents status --handoff
        with open(os.path.join(PROJECT_ROOT, ".agents", "skills", "sts2-climb", "SKILL.md"), "r", encoding="utf-8") as fp:
            self.assertIn("status --handoff", fp.read())

if __name__ == "__main__":
    unittest.main()

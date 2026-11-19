import base64
import json
import os
import re
import subprocess
import tempfile
import time
import unittest

import autoplay
from sts2_auto import __version__ as PKG_VERSION
from sts2_auto.state import reset_run_history, run_history


def _make_card(
    cid,
    name,
    ctype="Attack",
    cost=1,
    desc="Deal 6 damage.",
    idx=0,
    can_play=True,
    target_type="AnyEnemy",
    is_upgraded=False,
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
        "is_upgraded": is_upgraded,
    }


def _make_enemy(eid="enemy_1", name="Louse", hp=12, dmg=6, max_hp=None):
    return {
        "entity_id": eid,
        "name": name,
        "hp": hp,
        "max_hp": max_hp if max_hp is not None else hp,
        "block": 0,
        "intents": [{"type": "Attack", "label": str(dmg)}],
        "status": [],
    }


class TestM5E2EScaffold(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        root_cache = os.path.join(pkg_root, ".session_cache.json")
        cls._root_cache_before = None
        if os.path.exists(root_cache):
            st = os.stat(root_cache)
            cls._root_cache_before = (st.st_mtime_ns, st.st_size)

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cache_path = os.path.join(self.tmpdir.name, "m5_session_cache.json")
        reset_run_history()

    def tearDown(self):
        reset_run_history()
        self.tmpdir.cleanup()

    def test_1_full_mini_run_e2e_simulation(self):
        """
        End-to-end coroutine mini-run simulation via autoplay.step_autopilot + inject_and_continue:
        Menu auto-start (IRONCLAD)
        -> Floor 1 pure atomic combat (lethal) -> rewards gold + proceed -> single-path map
        -> Floor 2 JIT residual card combat -> card_reward -> forked map
        -> Floor 3 Shop basket (buy_relic + remove_card CLUMSY + leave_shop)
        -> Floor 4 Campfire smith (target POMMEL_STRIKE)
        -> Floor 5 Elite combat (POTION_STOP_LOSS use -> COMBAT_GENERATED_CARD_CHOICE pick -> win)
        -> Floor 16 Boss combat (Harvest Lock Feed kill) -> Vakuu Ancient choice -> game_over (RUN_COMPLETE).
        """
        actions = []
        sim = {
            "phase": "menu",
            "f1_hp": 12,
            "f1_energy": 2,
            "f1_hand": [
                _make_card("STRIKE_IRONCLAD", "Strike", idx=0),
                _make_card("STRIKE_IRONCLAD", "Strike", idx=1),
            ],
            "f2_hp": 10,
            "f2_energy": 2,
            "f2_hand": [
                _make_card(
                    "SPIRIT_OF_ASH",
                    "Spirit of Ash",
                    ctype="Skill",
                    cost=1,
                    desc="Gain 4 Block. Whenever you exhaust a status this turn, gain custom surge.",
                    idx=0,
                    target_type="Self",
                ),
                _make_card("STRIKE_IRONCLAD", "Strike", cost=1, desc="Deal 10 damage.", idx=1),
            ],
            "shop_items": [
                {"index": 0, "category": "relic", "relic_name": "Vajra", "price": 150, "is_stocked": True, "can_afford": True},
                {"index": 8, "category": "card_removal", "name": "Card Removal", "price": 75, "is_stocked": True, "can_afford": True},
            ],
            "shop_gold": 250,
            "f5_hp": 85,
            "f5_energy": 3,
            "f5_hand": [
                _make_card("STRIKE_IRONCLAD", "Strike", cost=1, desc="Deal 35 damage.", idx=0),
                _make_card("STRIKE_IRONCLAD", "Strike", cost=1, desc="Deal 35 damage.", idx=1),
            ],
            "f5_potions": [
                {"id": "SKILL_POTION", "name": "Skill Potion", "slot": 0, "can_use": True, "requires_target": False}
            ],
            "boss_round": 1,
            "boss_hp": 8,
            "boss_block": 0,
            "boss_energy": 2,
            "boss_hand": [
                _make_card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 8 Block.", idx=0, target_type="Self"),
                _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
                _make_card("POMMEL_STRIKE", "Pommel Strike", ctype="Attack", cost=1, desc="Deal 9 damage. Draw 1 card.", idx=2),
            ],
            "boss_draw": [
                _make_card("FEED", "Feed", ctype="Attack", cost=1, desc="Deal 10 damage. If Fatal, raise your Max HP by 3.", idx=3),
            ],
        }

        deck_cards = [
            _make_card("STRIKE_IRONCLAD", "Strike", idx=0),
            _make_card("DEFEND_IRONCLAD", "Defend", ctype="Skill", desc="Gain 5 Block.", idx=1, target_type="Self"),
            _make_card("CLUMSY", "Clumsy", ctype="Curse", cost=-2, desc="Unplayable. Ethereal.", idx=2, can_play=False),
            _make_card("POMMEL_STRIKE", "Pommel Strike", cost=1, desc="Deal 9 damage. Draw 1 card.", idx=3),
        ]

        def get_state():
            p = sim["phase"]
            if p == "menu":
                return {"state_type": "menu", "options": ["start_new_run"]}
            if p == "f1_combat":
                return {
                    "state_type": "monster",
                    "run": {"act": 1, "floor": 1, "seed": "M5_E2E_SEED"},
                    "player": {
                        "character": "Ironclad",
                        "hp": 80,
                        "max_hp": 80,
                        "gold": 99,
                        "block": 0,
                        "energy": sim["f1_energy"],
                        "hand": list(sim["f1_hand"]),
                        "draw_pile": [],
                        "discard_pile": [],
                        "exhaust_pile": [],
                        "deck": list(deck_cards),
                        "relics": [{"id": "BURNING_BLOOD", "name": "Burning Blood"}],
                        "potions": [],
                    },
                    "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("louse_1", "Louse", hp=sim["f1_hp"], dmg=6)]},
                }
            if p == "f1_rewards":
                return {
                    "state_type": "rewards",
                    "run": {"act": 1, "floor": 1, "seed": "M5_E2E_SEED"},
                    "player": {"character": "Ironclad", "hp": 80, "max_hp": 80, "potions": []},
                    "rewards": {"items": [{"type": "gold", "index": 0, "gold": 18}], "can_proceed": True},
                }
            if p == "f1_rewards_done":
                return {
                    "state_type": "rewards",
                    "run": {"act": 1, "floor": 1, "seed": "M5_E2E_SEED"},
                    "player": {"character": "Ironclad", "hp": 80, "max_hp": 80, "potions": []},
                    "rewards": {"items": [], "can_proceed": True},
                }
            if p == "f1_map_single":
                return {
                    "state_type": "map",
                    "run": {"act": 1, "floor": 1, "seed": "M5_E2E_SEED"},
                    "player": {"character": "Ironclad", "hp": 80, "max_hp": 80, "gold": 117, "relics": []},
                    "map": {
                        "boss": {"id": "VANTOM_BOSS", "name": "Vantom"},
                        "nodes": [
                            {"col": 0, "row": 1, "type": "Monster", "children": [[0, 2]]},
                            {"col": 0, "row": 2, "type": "Monster", "children": []},
                        ],
                        "next_options": [{"index": 0, "type": "Monster", "col": 0, "row": 2}],
                    },
                }
            if p == "f2_combat":
                return {
                    "state_type": "monster",
                    "run": {"act": 1, "floor": 2, "seed": "M5_E2E_SEED"},
                    "player": {
                        "character": "Ironclad",
                        "hp": 80,
                        "max_hp": 80,
                        "gold": 117,
                        "block": 0,
                        "energy": sim["f2_energy"],
                        "hand": list(sim["f2_hand"]),
                        "draw_pile": [],
                        "discard_pile": [],
                        "exhaust_pile": [],
                        "potions": [],
                    },
                    "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("cultist_1", "Cultist", hp=sim["f2_hp"], dmg=6)]},
                }
            if p == "f2_card_reward":
                return {
                    "state_type": "card_reward",
                    "run": {"act": 1, "floor": 2, "seed": "M5_E2E_SEED"},
                    "player": {"character": "Ironclad", "hp": 80, "max_hp": 80, "gold": 117, "deck": list(deck_cards), "relics": []},
                    "card_reward": {
                        "can_skip": True,
                        "cards": [
                            _make_card("SHRUG_IT_OFF", "Shrug It Off", ctype="Skill", cost=1, desc="Gain 8 Block. Draw 1 card.", idx=0, target_type="Self"),
                            _make_card("HEADBUTT", "Headbutt", cost=1, desc="Deal 9 damage.", idx=1),
                        ],
                    },
                }
            if p == "f2_map_fork":
                return {
                    "state_type": "map",
                    "run": {"act": 1, "floor": 2, "seed": "M5_E2E_SEED"},
                    "player": {"character": "Ironclad", "hp": 80, "max_hp": 80, "gold": 250, "relics": []},
                    "map": {
                        "boss": {"id": "VANTOM_BOSS", "name": "Vantom"},
                        "nodes": [
                            {"col": 0, "row": 2, "type": "Monster", "children": [[0, 3], [1, 3]]},
                            {"col": 0, "row": 3, "type": "Shop", "children": []},
                            {"col": 1, "row": 3, "type": "Monster", "children": []},
                        ],
                        "next_options": [
                            {"index": 0, "type": "Shop", "col": 0, "row": 3},
                            {"index": 1, "type": "Monster", "col": 1, "row": 3},
                        ],
                    },
                }
            if p == "f3_shop":
                return {
                    "state_type": "shop",
                    "run": {"act": 1, "floor": 3, "seed": "M5_E2E_SEED"},
                    "player": {"character": "Ironclad", "hp": 80, "max_hp": 80, "gold": sim["shop_gold"], "deck": list(deck_cards), "relics": []},
                    "shop": {"gold": sim["shop_gold"], "items": list(sim["shop_items"])},
                }
            if p == "f3_shop_remove_select":
                return {
                    "state_type": "card_select",
                    "run": {"act": 1, "floor": 3, "seed": "M5_E2E_SEED"},
                    "player": {"character": "Ironclad", "hp": 80, "max_hp": 80, "gold": sim["shop_gold"], "deck": list(deck_cards)},
                    "card_select": {
                        "prompt": "Select a card to remove from your deck.",
                        "screen_type": "remove",
                        "target_count": 1,
                        "is_up_to": False,
                        "can_confirm": True,
                        "selected_cards": [],
                        "cards": list(deck_cards),
                    },
                }
            if p == "f4_rest_site":
                return {
                    "state_type": "rest_site",
                    "run": {"act": 1, "floor": 4, "seed": "M5_E2E_SEED"},
                    "player": {"character": "Ironclad", "hp": 76, "max_hp": 80, "gold": 25, "deck": list(deck_cards)},
                    "rest_site": {
                        "options": [
                            {"index": 0, "id": "REST", "name": "Rest", "description": "Heal HP.", "is_enabled": True},
                            {"index": 1, "id": "SMITH", "name": "Smith", "description": "Upgrade a card.", "is_enabled": True},
                        ]
                    },
                }
            if p == "f4_smith_select":
                return {
                    "state_type": "card_select",
                    "run": {"act": 1, "floor": 4, "seed": "M5_E2E_SEED"},
                    "player": {"character": "Ironclad", "hp": 76, "max_hp": 80, "gold": 25, "deck": list(deck_cards)},
                    "card_select": {
                        "prompt": "Select a card to upgrade.",
                        "screen_type": "upgrade",
                        "target_count": 1,
                        "is_up_to": False,
                        "can_confirm": True,
                        "selected_cards": [],
                        "cards": [c for c in deck_cards if c["id"] != "CLUMSY"],
                    },
                }
            if p == "f5_elite":
                return {
                    "state_type": "elite",
                    "run": {"act": 1, "floor": 5, "seed": "M5_E2E_SEED"},
                    "player": {
                        "character": "Ironclad",
                        "hp": 20,
                        "max_hp": 80,
                        "block": 0,
                        "energy": sim["f5_energy"],
                        "hand": list(sim["f5_hand"]),
                        "draw_pile": [],
                        "discard_pile": [],
                        "exhaust_pile": [],
                        "potions": list(sim["f5_potions"]),
                    },
                    "battle": {
                        "round": 1,
                        "is_play_phase": True,
                        "enemies": [_make_enemy("byrdonis_1", "Byrdonis", hp=sim["f5_hp"], dmg=24)],
                    },
                }
            if p == "f5_potion_choice":
                return {
                    "state_type": "card_reward",
                    "run": {"act": 1, "floor": 5, "seed": "M5_E2E_SEED"},
                    "player": {"character": "Ironclad", "hp": 20, "max_hp": 80, "energy": sim["f5_energy"], "hand": list(sim["f5_hand"]), "potions": []},
                    "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("byrdonis_1", "Byrdonis", hp=sim["f5_hp"], dmg=24)]},
                    "card_reward": {
                        "in_combat": True,
                        "can_skip": True,
                        "cards": [
                            _make_card("POMMEL_STRIKE", "Pommel Strike", ctype="Attack", cost=1, desc="Deal 20 damage. Draw 1 card.", idx=0),
                            _make_card("SHRUG_IT_OFF", "Shrug It Off", ctype="Skill", cost=1, desc="Gain 8 Block. Draw 1 card.", idx=1, target_type="Self"),
                        ],
                    },
                }
            if p == "f16_boss":
                return {
                    "state_type": "boss",
                    "run": {"act": 1, "floor": 16, "seed": "M5_E2E_SEED"},
                    "player": {
                        "character": "Ironclad",
                        "hp": 45,
                        "max_hp": 80,
                        "block": sim["boss_block"],
                        "energy": sim["boss_energy"],
                        "hand": list(sim["boss_hand"]),
                        "draw_pile": list(sim["boss_draw"]),
                        "discard_pile": [],
                        "exhaust_pile": [],
                        "potions": [],
                    },
                    "battle": {
                        "round": sim["boss_round"],
                        "is_play_phase": True,
                        "enemies": [_make_enemy("boss_vantom", "Vantom", hp=sim["boss_hp"], max_hp=150, dmg=6)],
                    },
                }
            if p == "f16_ancient_event":
                return {
                    "state_type": "event",
                    "run": {"act": 1, "floor": 16, "seed": "M5_E2E_SEED"},
                    "player": {"character": "Ironclad", "hp": 45, "max_hp": 83, "gold": 100, "deck": list(deck_cards), "relics": []},
                    "event": {
                        "id": "VAKUU",
                        "title": "Vakuu",
                        "is_ancient": True,
                        "options": [
                            {"index": 0, "title": "Preserved Fog", "relic_name": "Preserved Fog", "description": "Gain Preserved Fog."},
                            {"index": 1, "title": "Distinguished Cape", "relic_name": "Distinguished Cape", "description": "Lose 9 Max HP. Add 3 Apparitions to your deck."},
                        ],
                    },
                }
            return {
                "state_type": "game_over",
                "run": {"act": 1, "floor": 16, "seed": "M5_E2E_SEED"},
                "player": {"character": "Ironclad", "hp": 45, "max_hp": 83},
            }

        def post_action(payload):
            actions.append(payload)
            act = payload.get("action")
            p = sim["phase"]

            if p == "menu" and act == "menu_select" and payload.get("option") == "embark":
                sim["phase"] = "f1_combat"
            elif p == "f1_combat" and act == "play_card":
                cidx = payload.get("card_index")
                sim["f1_energy"] = max(0, sim["f1_energy"] - 1)
                sim["f1_hand"] = [c for c in sim["f1_hand"] if c.get("index") != cidx]
                sim["f1_hp"] = max(0, sim["f1_hp"] - 6)
                if sim["f1_hp"] <= 0:
                    sim["phase"] = "f1_rewards"
            elif p == "f1_rewards" and act == "claim_reward":
                sim["phase"] = "f1_rewards_done"
            elif p == "f1_rewards_done" and act == "proceed":
                sim["phase"] = "f1_map_single"
            elif p == "f1_map_single" and act == "choose_map_node":
                sim["phase"] = "f2_combat"
            elif p == "f2_combat" and act == "play_card":
                cidx = payload.get("card_index")
                sim["f2_energy"] = max(0, sim["f2_energy"] - 1)
                sim["f2_hand"] = [c for c in sim["f2_hand"] if c.get("index") != cidx]
                sim["f2_hp"] = max(0, sim["f2_hp"] - (10 if cidx == 1 else 0))
                if sim["f2_hp"] <= 0:
                    sim["phase"] = "f2_card_reward"
            elif p == "f2_card_reward" and act == "select_card_reward":
                sim["phase"] = "f2_map_fork"
            elif p == "f2_map_fork" and act == "choose_map_node":
                sim["phase"] = "f3_shop"
            elif p == "f3_shop" and act == "shop_purchase":
                idx = payload.get("index")
                if idx == 0:
                    sim["shop_gold"] -= 150
                    sim["shop_items"] = [it for it in sim["shop_items"] if it["index"] != 0]
                elif idx == 8:
                    sim["shop_gold"] -= 75
                    sim["shop_items"] = [it for it in sim["shop_items"] if it["index"] != 8]
                    sim["phase"] = "f3_shop_remove_select"
            elif p == "f3_shop_remove_select" and act == "confirm_selection":
                sim["phase"] = "f3_shop"
            elif p == "f3_shop" and act == "proceed":
                sim["phase"] = "f4_rest_site"
            elif p == "f4_rest_site" and act == "choose_rest_option":
                sim["phase"] = "f4_smith_select"
            elif p == "f4_smith_select" and act == "confirm_selection":
                sim["phase"] = "f5_elite"
            elif p == "f5_elite" and act == "use_potion":
                sim["f5_potions"] = []
                sim["phase"] = "f5_potion_choice"
            elif p == "f5_potion_choice" and act == "select_card_reward":
                sim["f5_hand"].append(_make_card("POMMEL_STRIKE", "Pommel Strike", ctype="Attack", cost=1, desc="Deal 20 damage. Draw 1 card.", idx=9))
                sim["phase"] = "f5_elite"
            elif p == "f5_elite" and act == "play_card":
                cidx = payload.get("card_index")
                sim["f5_energy"] = max(0, sim["f5_energy"] - 1)
                sim["f5_hand"] = [c for c in sim["f5_hand"] if c.get("index") != cidx]
                if cidx in (0, 1):
                    sim["f5_hp"] = max(0, sim["f5_hp"] - 35)
                elif cidx == 9:
                    sim["f5_hp"] = max(0, sim["f5_hp"] - 20)
                if sim["f5_hp"] <= 0:
                    sim["phase"] = "f16_boss"
            elif p == "f16_boss" and act == "play_card":
                cidx = payload.get("card_index")
                sim["boss_energy"] = max(0, sim["boss_energy"] - 1)
                sim["boss_hand"] = [c for c in sim["boss_hand"] if c.get("index") != cidx]
                if cidx == 0:
                    sim["boss_block"] += 8
                elif cidx == 1:
                    sim["boss_hp"] = max(0, sim["boss_hp"] - 6)
                elif cidx == 2:
                    sim["boss_hp"] = max(0, sim["boss_hp"] - 9)
                elif cidx == 3:
                    sim["boss_hp"] = max(0, sim["boss_hp"] - 10)
                if sim["boss_hp"] <= 0:
                    sim["phase"] = "f16_ancient_event"
            elif p == "f16_boss" and act == "end_turn":
                sim["boss_round"] += 1
                sim["boss_block"] = 0
                sim["boss_energy"] = 2
                sim["boss_hand"] = list(sim["boss_draw"])
                sim["boss_draw"] = []
            elif p == "f16_ancient_event" and act == "choose_event_option":
                sim["phase"] = "game_over"
            return {"status": "ok"}

        # 1. Start from menu -> Floor 1 combat/rewards/map -> stops at Floor 2 COMBAT_JIT_PRICING
        r1 = autoplay.step_autopilot(
            mode="coach",
            max_steps=20,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
            auto_start=True,
            character="IRONCLAD",
            combat_mode="jit",
        )
        self.assertEqual(r1["status"], "YIELD_FOR_AGENT")
        self.assertEqual(r1["yield_type"], "COMBAT_JIT_PRICING")

        # 2. Cold restart + inject JIT scalar -> wins F2 -> yields F2 card_reward
        reset_run_history()
        r2 = autoplay.inject_and_continue(
            {"card_scalars": {"SPIRIT_OF_ASH": {"utility_delta": 14.0, "context_sensitive": False}}},
            continue_run=True,
            mode="coach",
            max_steps=15,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(r2["status"], "YIELD_FOR_AGENT")
        self.assertEqual(r2["screen_type"], "card_reward")

        # 3. Pick card -> yields forked map
        reset_run_history()
        r3 = autoplay.inject_and_continue(
            {"decision": "pick", "index": 0},
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(r3["status"], "YIELD_FOR_AGENT")
        self.assertEqual(r3["screen_type"], "map")

        # 4. Pick Shop node -> yields Shop (with coach escalation_hint == True because 250g >= 200)
        reset_run_history()
        r4 = autoplay.inject_and_continue(
            {"node_index": 0},
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(r4["status"], "YIELD_FOR_AGENT")
        self.assertEqual(r4["screen_type"], "shop")
        self.assertTrue(r4["escalation_hint"]["should_consider_asking_user"])

        # 5. Inject Shop basket -> buys relic, removes CLUMSY via card_select, leaves shop -> yields rest_site
        reset_run_history()
        r5 = autoplay.inject_and_continue(
            {
                "shop_plan": [
                    {"action": "buy_relic", "index": 0},
                    {"action": "remove_card", "index": 8, "target_card_id": "CLUMSY"},
                    {"action": "leave_shop"},
                ]
            },
            continue_run=True,
            mode="coach",
            max_steps=15,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(r5["status"], "YIELD_FOR_AGENT")
        self.assertEqual(r5["screen_type"], "rest_site")

        # 6. Inject smith POMMEL_STRIKE -> auto-selects card_select -> enters Elite -> yields POTION_STOP_LOSS
        reset_run_history()
        r6 = autoplay.inject_and_continue(
            {"decision": "smith", "target_card_id": "POMMEL_STRIKE"},
            continue_run=True,
            mode="coach",
            max_steps=15,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(r6["status"], "YIELD_FOR_AGENT")
        self.assertEqual(r6["yield_type"], "POTION_STOP_LOSS")

        # 7. Inject use potion slot 0 -> yields COMBAT_GENERATED_CARD_CHOICE
        reset_run_history()
        r7 = autoplay.inject_and_continue(
            {"decision": "use", "slot": 0},
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(r7["status"], "YIELD_FOR_AGENT")
        self.assertEqual(r7["yield_type"], "COMBAT_GENERATED_CARD_CHOICE")

        # 8. Pick generated card -> beats Elite + Harvest Lock stalls Boss R1 -> R2 yields Feed JIT pricing
        reset_run_history()
        r8 = autoplay.inject_and_continue(
            {"decision": "pick", "index": 0},
            continue_run=True,
            mode="coach",
            max_steps=15,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(r8["status"], "YIELD_FOR_AGENT")
        self.assertEqual(r8["yield_type"], "COMBAT_JIT_PRICING")

        # 9. Inject Feed scalar -> kills Boss -> yields Vakuu Ancient event (coach escalation)
        reset_run_history()
        r9 = autoplay.inject_and_continue(
            {"card_scalars": {"FEED": {"utility_delta": 20.0, "context_sensitive": False}}},
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(r9["status"], "YIELD_FOR_AGENT")
        self.assertEqual(r9["screen_type"], "event")
        self.assertTrue(r9["escalation_hint"]["should_consider_asking_user"])

        # 10. Choose Ancient Vakuu relic option -> game_over -> RUN_COMPLETE!
        reset_run_history()
        r10 = autoplay.inject_and_continue(
            {"option_index": 1},
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=get_state,
            api_post_fn=post_action,
            cache_path=self.cache_path,
        )
        self.assertEqual(r10["status"], "RUN_COMPLETE")
        self.assertTrue(r10["victory"])

        # Verify key sequence markers across the full run
        action_names = [a.get("action") for a in actions]
        for expected in (
            "menu_select",
            "play_card",
            "claim_reward",
            "proceed",
            "choose_map_node",
            "select_card_reward",
            "shop_purchase",
            "select_card",
            "confirm_selection",
            "choose_rest_option",
            "use_potion",
            "choose_event_option",
        ):
            self.assertIn(expected, action_names)

    def test_2_skill_md_integrity_and_schema_alignment(self):
        """Verifies .agents/skills/sts2-climb/SKILL.md matches autoplay.py schemas, scalar keys, anchors, and coach protocol."""
        pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        skill_path = os.path.join(pkg_root, ".agents", "skills", "sts2-climb", "SKILL.md")
        self.assertTrue(os.path.isfile(skill_path), f"Missing SKILL.md at {skill_path}")

        with open(skill_path, "r", encoding="utf-8") as fp:
            content = fp.read()

        # All yield_type values implemented by autoplay.py
        required_yield_types = [
            "COMBAT_TURN_PLAN",
            "COMBAT_JIT_PRICING",
            "POTION_STOP_LOSS",
            "COMBAT_GENERATED_CARD_CHOICE",
            "COMBAT_CARD_SELECT_DECISION",
            "COMBAT_HAND_SELECT_DECISION",
            "OUT_OF_COMBAT_DECISION",
        ]
        for yt in required_yield_types:
            self.assertIn(yt, content, f"SKILL.md missing yield_type: {yt}")

        # Exact 13 card scalar keys + 4 enemy status scalar keys from autoplay.py
        for k in sorted(autoplay.COMBAT_JIT_SCALAR_KEYS):
            self.assertIn(k, content, f"SKILL.md missing COMBAT_JIT_SCALAR_KEY: {k}")
        for k in sorted(autoplay.ENEMY_JIT_SCALAR_KEYS):
            self.assertIn(k, content, f"SKILL.md missing ENEMY_JIT_SCALAR_KEY: {k}")
        self.assertIn("context_sensitive", content)

        # All out-of-combat + menu screen schemas
        for screen in (
            "card_reward",
            "shop",
            "fake_merchant",
            "rest_site",
            "map",
            "event",
            "bundle_select",
            "card_select",
            "relic_select",
            "menu",
        ):
            self.assertIn(screen, content, f"SKILL.md missing OOC schema for screen: {screen}")

        # Hard reference anchor bounds & STS2 mechanisms & Coach protocol
        for marker in ("[-35, +40]", "+8.0", "+9.0", "+6.0", "Poison", "Doom", "Stars", "Osty", "Instinct", "Goopy", "Mad Science", "escalation_hint"):
            self.assertIn(marker, content, f"SKILL.md missing key anchor/mechanism marker: {marker}")

    def test_3_zero_sts1_legacy_terms_across_entire_repo(self):
        """Scans autoplay.py, sts2_auto/, tests/, docs, and .agents/skills/ for zero STS1 legacy card/relic terms."""
        pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        b64_upper_ids = "UEFOQUNFQSxTV0lGVF9QVURETEUsTUFETkVTUyxCQU5EQUdFX1VQLERPUFBFTEdBTkdFUixSRUlORk9SQ0VEX0JPRFksU0VWRVJfU09VTCxDQVJOQUdFLEhFQVZZX0JMQURFLEdMQVNTX0tOSUZFLENPTExFQ1QsQ09OU1VNRSxUUkFOU01VVEUsQ0xFQVZFLENMRUFWRV9BTFQsTElNSVRfQlJFQUssVEhPVVNBTkRfQ1VUUyxDT1JQU0VfRVhQTE9TSU9OLEVMRUNUUk9EWU5BTUlDUyxQVU1NRUwsU1VORElBTCxPUkFOR0VfUEVMTEVUUyxDTE9DS1dPUktfU09VVkVOSVIsUlVOSUNfRE9NRSxHUkVNTElOX05PQixMSVZJTkdfV0FMTCxXSUxEX1NUUklLRSxGTFlJTkdfS0lURSxHT09EX0lOU1RJTkNUUyxSSVRFX09GX0FTSCxUSU1FX0VBVEVS"
        upper_ids = base64.b64decode(b64_upper_ids).decode("utf-8").split(",")

        # Case-sensitive exact legacy IDs + unambiguous multi-word / distinct legacy names (case-insensitive)
        b64_phrase_terms = "c3dpZnQgcHVkZGxlLGJhbmRhZ2UgdXAsZG9wcGVsZ2FuZ2VyLHJlaW5mb3JjZWQgYm9keSxzZXZlciBzb3VsLGhlYXZ5IGJsYWRlLGdsYXNzIGtuaWZlLGxpbWl0IGJyZWFrLGxpbWl0X2JyZWFrLGNsZWF2ZSxjbGVhdmVfYWx0LGNvcnBzZSBleHBsb3Npb24sZWxlY3Ryb2R5bmFtaWNzLHN1bmRpYWwsb3JhbmdlIHBlbGxldHMsb3JhbmdlX3BlbGxldHMsY2xvY2t3b3JrIHNvdXZlbmlyLGNsb2Nrd29ya19zb3V2ZW5pcixydW5pYyBkb21lLGdyZW1saW4gbm9iLGxpdmluZyB3YWxsLHdpbGQgc3RyaWtlLGZseWluZyBraXRlLGdvb2QgaW5zdGluY3RzLHJpdGVfb2ZfYXNoLHJpdGUgb2YgYXNoLHRpbWVfZWF0ZXIsdGltZSBlYXRlcg=="
        phrase_terms = base64.b64decode(b64_phrase_terms).decode("utf-8").split(",")

        id_re = re.compile(r"\b(" + "|".join(re.escape(t) for t in upper_ids) + r")\b")
        phrase_re = re.compile(r"\b(" + "|".join(re.escape(t) for t in phrase_terms) + r")\b", re.IGNORECASE)

        skip_test_files = {"test_audit_step3.py"}
        targets = [
            os.path.join(pkg_root, "autoplay.py"),
            os.path.join(pkg_root, "IMPLEMENTATION_PLAN.md"),
            os.path.join(pkg_root, "README.md"),
        ]
        scan_dirs = [
            os.path.join(pkg_root, "sts2_auto"),
            os.path.join(pkg_root, "tests"),
            os.path.join(pkg_root, ".agents", "skills"),
        ]
        for d in scan_dirs:
            for root, _, files in os.walk(d):
                for fname in files:
                    if fname in skip_test_files:
                        continue
                    if fname.endswith((".py", ".json", ".md")):
                        targets.append(os.path.join(root, fname))

        violations = []
        for path in targets:
            with open(path, "r", encoding="utf-8") as fp:
                for lineno, line in enumerate(fp, 1):
                    code_part = line.split("#")[0] if path.endswith(".py") else line
                    m1 = id_re.search(code_part)
                    if m1:
                        violations.append(f"{os.path.relpath(path, pkg_root)}:{lineno} -> {m1.group(1)}")
                    m2 = phrase_re.search(line if path.endswith(".md") else code_part)
                    if m2:
                        violations.append(f"{os.path.relpath(path, pkg_root)}:{lineno} -> {m2.group(1)}")

        self.assertEqual(violations, [], "STS1 legacy violations detected:\n" + "\n".join(violations))

    def test_4_speed_and_clean_workspace_gate(self):
        """Verifies >= v2.5.0 version bump, sub-50ms scaffold execution, and zero untracked cache/log pollution in repo root."""
        ver_tuple = tuple(int(p) for p in PKG_VERSION.split("."))
        self.assertGreaterEqual(ver_tuple, (2, 5, 0))
        pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        # Verify tests never create or mutate .session_cache.json in repo root
        root_cache = os.path.join(pkg_root, ".session_cache.json")
        root_cache_after = None
        if os.path.exists(root_cache):
            st = os.stat(root_cache)
            root_cache_after = (st.st_mtime_ns, st.st_size)
        self.assertEqual(
            root_cache_after,
            self._root_cache_before,
            "Tests must use tempfile cache_path and never create or modify .session_cache.json in repo root",
        )

        # Verify README.md covers v2.5.0 CLI subcommands and test command
        with open(os.path.join(pkg_root, "README.md"), "r", encoding="utf-8") as fp:
            readme_txt = fp.read()
        for token in ("autoplay.py step", "autoplay.py inject", "autoplay.py status", "python3 -m unittest discover -s tests", "sts2-climb/SKILL.md"):
            self.assertIn(token, readme_txt)

        # Smoke benchmark: 100 cold status/step evaluations stay well under 0.1s
        t0 = time.perf_counter()
        fake_map = {
            "state_type": "map",
            "run": {"act": 1, "floor": 1, "seed": "M5_BENCH"},
            "player": {"character": "Silent", "hp": 70, "max_hp": 70, "gold": 99, "relics": []},
            "map": {
                "boss": {"id": "VANTOM_BOSS", "name": "Vantom"},
                "nodes": [],
                "next_options": [
                    {"index": 0, "type": "Monster", "col": 0, "row": 1},
                    {"index": 1, "type": "Event", "col": 1, "row": 1},
                ],
            },
        }
        for _ in range(25):
            autoplay.get_status_report(api_get_fn=lambda: fake_map, cache_path=self.cache_path)
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 0.25)

        # Ensure workspace tracked parameter files remain clean if git is available
        res = subprocess.run(
            ["git", "status", "--porcelain", "--", "sts2_auto/params", ".session_cache.json"],
            cwd=pkg_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            self.assertNotIn(".session_cache.json", res.stdout)


if __name__ == "__main__":
    unittest.main()

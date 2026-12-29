import io
import os
import tempfile
import unittest
from unittest.mock import patch

import autoplay
from sts2_auto import __version__ as PKG_VERSION
from sts2_auto.combat import (
    beam_search_best_turn_action,
    build_combat_advisor,
    get_enemy_thorns,
    handle_combat,
)
from sts2_auto.core.semantic_sieve import sieve_card_text
from sts2_auto.core.session_cache import SessionCache, compute_combat_state_bucket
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
    is_upgraded=False,
    keywords=None,
    enchantment=None,
):
    card = {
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
    if keywords is not None:
        card["keywords"] = keywords
    if enchantment is not None:
        card["enchantment"] = enchantment
    return card


def _make_enemy(eid="enemy_1", name="Louse Progenitor", hp=12, dmg=6, max_hp=None, statuses=None, intents=None):
    return {
        "entity_id": eid,
        "id": eid,
        "name": name,
        "hp": hp,
        "max_hp": max_hp if max_hp is not None else hp,
        "block": 0,
        "intents": intents if intents is not None else ([{"type": "Attack", "label": str(dmg)}] if dmg > 0 else [{"type": "Defend", "label": ""}]),
        "status": statuses or [],
    }


class TestM7CombatTurnPlanPartA(unittest.TestCase):
    def setUp(self):
        set_log_options(stream=io.StringIO(), write_files=False)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cache_path = os.path.join(self.tmpdir.name, "m7_session_cache.json")
        reset_run_history()
        self.assertEqual(PKG_VERSION, "2.7.0")

    def tearDown(self):
        reset_run_history()
        set_log_options(stream=io.StringIO(), write_files=False)
        self.tmpdir.cleanup()

    def test_1_zero_incoming_damage_blocks_piercing_wail_even_with_cached_jit_utility(self):
        """
        Floor 31 Spiny Toad Round 4 (HP: 9/81, Energy: 4, Incoming Dmg: 0):
        Even with PIERCING_WAIL cached at utility_delta=21.0 in SessionCache,
        beam_search_best_turn_action and handle_combat must NEVER play Piercing Wail.
        Conversely, permanent Strength loss (e.g. Malaise, no 'this turn') IS allowed at Incoming Dmg == 0.
        """
        spiny_toad = _make_enemy(
            eid="spiny_toad_0",
            name="Spiny Toad",
            hp=110,
            dmg=0,
            max_hp=120,
            statuses=[{"id": "SPINES", "name": "Spines", "amount": 5}],
            intents=[{"type": "Buff", "label": ""}],
        )
        self.assertEqual(get_enemy_thorns(spiny_toad), 5)

        piercing_wail = _make_card(
            "PIERCING_WAIL",
            "Piercing Wail",
            ctype="Skill",
            cost=1,
            desc="ALL enemies lose 6 Strength this turn. Exhaust.",
            idx=0,
            target_type="AllEnemies",
            keywords=[{"name": "Exhaust"}],
        )
        cloak_and_dagger = _make_card(
            "CLOAK_AND_DAGGER",
            "Cloak and Dagger",
            ctype="Skill",
            cost=1,
            desc="Gain 6 Block. Add 1 Shiv into your hand.",
            idx=1,
            target_type="Self",
        )
        neutralize = _make_card(
            "NEUTRALIZE",
            "Neutralize",
            ctype="Attack",
            cost=0,
            desc="Deal 3 damage. Apply 1 Weak.",
            idx=2,
            target_type="AnyEnemy",
        )

        hand = [piercing_wail, cloak_and_dagger, neutralize]
        player = {
            "character": "Silent",
            "hp": 9,
            "max_hp": 81,
            "block": 0,
            "energy": 4,
            "stars": 0,
            "hand": hand,
            "relics": [],
            "potions": [],
        }
        state = {
            "state_type": "monster",
            "seed": "M7A_WAIL",
            "battle": {
                "round": 4,
                "is_play_phase": True,
                "enemies": [spiny_toad],
            },
            "player": player,
        }

        cache = SessionCache(cache_path=self.cache_path, seed="M7A_WAIL")
        bucket = compute_combat_state_bucket(player, [spiny_toad])
        sv = sieve_card_text(piercing_wail, in_combat=True)
        res_key = "; ".join(sv.get("residual_clauses") or ())
        cache.set_combat_scalar(
            "PIERCING_WAIL",
            res_key or piercing_wail["description"],
            {"utility_delta": 21.0},
            context_sensitive=False,
            state_bucket=bucket,
        )
        cache.set_combat_scalar(
            "PIERCING_WAIL",
            piercing_wail["description"],
            {"utility_delta": 21.0},
            context_sensitive=False,
            state_bucket=bucket,
        )

        first_card, _, _, trace, _ = beam_search_best_turn_action(
            hand=hand,
            energy=4,
            stars=0,
            player=player,
            alive_enemies=[spiny_toad],
            enemy_threats={"spiny_toad_0": 0},
            enemy_priority_fn=lambda e: 100,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
            round_num=4,
            acceptable_chip=0,
            session_cache=cache,
            state_bucket=bucket,
        )
        self.assertIsNotNone(first_card)
        self.assertNotEqual(first_card["id"], "PIERCING_WAIL")
        self.assertFalse(any("Piercing Wail" in step for step in trace), f"Unexpected Piercing Wail in trace: {trace}")

        # Even if Piercing Wail is the only playable card left, handle_combat must end turn instead of burning it
        only_wail_state = {
            "state_type": "monster",
            "seed": "M7A_WAIL",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [spiny_toad]},
            "player": {
                "character": "Silent",
                "hp": 9,
                "max_hp": 81,
                "block": 6,
                "energy": 3,
                "stars": 0,
                "hand": [piercing_wail],
                "relics": [],
                "potions": [],
            },
        }
        posted = []
        handle_combat(only_wail_state, api_post_fn=lambda p: posted.append(p) or {"status": "ok"}, session_cache=cache)
        self.assertEqual(posted, [{"action": "end_turn"}])

        # Positive control: Malaise (permanent Strength loss, no 'this turn') is NOT blocked at Incoming Dmg == 0
        malaise = _make_card(
            "MALAISE",
            "Malaise",
            ctype="Skill",
            cost=1,
            desc="Enemy loses 2 Strength. Exhaust.",
            idx=0,
            target_type="AnyEnemy",
            keywords=[{"name": "Exhaust"}],
        )
        malaise_player = {
            "character": "Silent",
            "hp": 40,
            "max_hp": 80,
            "block": 0,
            "energy": 3,
            "stars": 0,
            "hand": [malaise],
            "relics": [],
            "potions": [],
        }
        malaise_sv = sieve_card_text(malaise, in_combat=True)
        malaise_res_key = "; ".join(malaise_sv.get("residual_clauses") or ())
        cache.set_combat_scalar(
            "MALAISE",
            malaise_res_key or malaise["description"],
            {"utility_delta": 21.0},
            context_sensitive=False,
            state_bucket=compute_combat_state_bucket(malaise_player, [spiny_toad]),
        )
        malaise_card, _, _, malaise_trace, _ = beam_search_best_turn_action(
            hand=[malaise],
            energy=3,
            stars=0,
            player=malaise_player,
            alive_enemies=[spiny_toad],
            enemy_threats={"spiny_toad_0": 0},
            enemy_priority_fn=lambda e: 100,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
            round_num=4,
            acceptable_chip=2,
            session_cache=cache,
        )
        self.assertIsNotNone(malaise_card)
        self.assertEqual(malaise_card["id"], "MALAISE")
        self.assertTrue(any("Malaise" in step for step in malaise_trace))

        malaise_posted = []
        handle_combat(
            {
                "state_type": "monster",
                "seed": "M7A_WAIL",
                "battle": {"round": 4, "is_play_phase": True, "enemies": [spiny_toad]},
                "player": malaise_player,
            },
            api_post_fn=lambda p: malaise_posted.append(p) or {"status": "ok"},
            session_cache=cache,
        )
        self.assertEqual(len(malaise_posted), 1)
        self.assertEqual(malaise_posted[0]["action"], "play_card")

    def test_2_cli_map_transition_anti_spam_guard(self):
        """
        Replicates logs/log_batch_1.log:929-939:
        After choosing Unknown at (0,9), 5 consecutive map transition frames exposing Monster at (1,9)
        on the same act/floor must NOT trigger duplicate choose_map_node posts.
        Entering event clears the lock, allowing subsequent map floors to advance normally.
        """
        initial_map = {
            "state_type": "map",
            "run": {"act": 1, "floor": 8, "seed": "M7A_MAP_GUARD"},
            "player": {"character": "Silent", "hp": 60, "max_hp": 70, "gold": 100, "relics": []},
            "map": {
                "boss": {"id": "VANTOM_BOSS", "name": "Vantom"},
                "nodes": [],
                "next_options": [
                    {"index": 0, "type": "Unknown", "col": 0, "row": 9},
                    {"index": 1, "type": "Monster", "col": 1, "row": 9},
                ],
            },
        }
        stale_transition_map = {
            "state_type": "map",
            "run": {"act": 1, "floor": 8, "seed": "M7A_MAP_GUARD"},
            "player": {"character": "Silent", "hp": 60, "max_hp": 70, "gold": 100, "relics": []},
            "map": {
                "boss": {"id": "VANTOM_BOSS", "name": "Vantom"},
                "nodes": [],
                "next_options": [
                    {"index": 1, "type": "Monster", "col": 1, "row": 9},
                ],
            },
        }
        event_state = {
            "state_type": "event",
            "run": {"act": 1, "floor": 9, "seed": "M7A_MAP_GUARD"},
            "player": {"character": "Silent", "hp": 60, "max_hp": 70, "gold": 100, "relics": []},
            "event": {
                "event_id": "MORPHIC_GROVE",
                "title": "Morphic Grove",
                "options": [{"index": 0, "title": "Leave", "description": "Leave."}],
            },
        }
        next_floor_map = {
            "state_type": "map",
            "run": {"act": 1, "floor": 9, "seed": "M7A_MAP_GUARD"},
            "player": {"character": "Silent", "hp": 60, "max_hp": 70, "gold": 100, "relics": []},
            "map": {
                "boss": {"id": "VANTOM_BOSS", "name": "Vantom"},
                "nodes": [],
                "next_options": [
                    {"index": 0, "type": "RestSite", "col": 0, "row": 10},
                ],
            },
        }

        posted = []

        def fake_post(payload):
            posted.append(dict(payload))
            return {"status": "ok"}

        # 1. Step hits map choice yield
        res1 = autoplay.step_autopilot(
            mode="coach",
            max_steps=5,
            api_get_fn=lambda: initial_map,
            api_post_fn=fake_post,
            cache_path=self.cache_path,
            no_act_yield=True,
        )
        self.assertEqual(res1["status"], "YIELD_FOR_AGENT")
        self.assertEqual(res1["screen_type"], "map")

        # 2. Inject choice index=0 (Unknown at (0,9)) on initial_map, then feed 5 stale transition frames + 1 event frame
        seq = [initial_map] + [stale_transition_map] * 5 + [event_state]
        idx_iter = {"i": 0}

        def seq_get():
            i = idx_iter["i"]
            idx_iter["i"] = min(i + 1, len(seq) - 1)
            return seq[i]

        res2 = autoplay.inject_and_continue(
            payload={"index": 0},
            mode="coach",
            max_steps=8,
            api_get_fn=seq_get,
            api_post_fn=fake_post,
            cache_path=self.cache_path,
            no_act_yield=True,
        )
        self.assertEqual(res2["status"], "YIELD_FOR_AGENT")
        self.assertEqual(res2["screen_type"], "event")

        map_posts = [p for p in posted if p.get("action") == "choose_map_node"]
        self.assertEqual(map_posts, [{"action": "choose_map_node", "index": 0}])
        self.assertIsNone(run_history.get("_pending_map_transition"))

        # 3. After leaving event, next floor single-path map advances cleanly
        res3 = autoplay.step_autopilot(
            mode="coach",
            max_steps=1,
            api_get_fn=lambda: next_floor_map,
            api_post_fn=fake_post,
            cache_path=self.cache_path,
            no_act_yield=True,
        )
        self.assertEqual(res3["status"], "MAX_STEPS_REACHED")
        map_posts_after = [p for p in posted if p.get("action") == "choose_map_node"]
        self.assertEqual(
            map_posts_after,
            [
                {"action": "choose_map_node", "index": 0},
                {"action": "choose_map_node", "index": 0},
            ],
        )

    def test_3_combat_advisor_lethal_thorns_and_harvest_warnings(self):
        """
        Verifies build_combat_advisor:
        A. Guaranteed lethal returns has_guaranteed_lethal=True + structured lethal_sequence ending with end_turn.
        B. Spiny Toad (5 Thorns) generates Thorns warning and multiplies Thorns by multi-hit attack count (Dagger Spray 2 hits = 10 Thorns).
        C. Active Feed Harvest Lock with zero-damage stall suppresses has_guaranteed_lethal=False and emits Harvest Lock warning.
        """
        # Case A: Guaranteed lethal
        progenitor_e = _make_enemy(eid="louse_progenitor_1", name="Louse Progenitor", hp=12, dmg=6)
        lethal_state = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [progenitor_e]},
            "player": {
                "character": "Ironclad",
                "hp": 70,
                "max_hp": 80,
                "block": 0,
                "energy": 2,
                "stars": 0,
                "hand": [
                    _make_card("STRIKE_IRONCLAD", "Strike", idx=0),
                    _make_card("STRIKE_IRONCLAD", "Strike", idx=1),
                ],
                "relics": [],
            },
        }
        adv_a = build_combat_advisor(lethal_state)
        self.assertTrue(adv_a["has_guaranteed_lethal"])
        self.assertGreaterEqual(len(adv_a["lethal_sequence"]), 3)
        self.assertEqual(adv_a["lethal_sequence"][-1]["action"], "end_turn")
        self.assertEqual(adv_a["est_unblocked"], 0)
        self.assertEqual(adv_a["incoming_damage"], 6)
        self.assertEqual(adv_a["recommended_sequence"], adv_a["lethal_sequence"])

        # Case B: Spiny Toad (5 Thorns) + multi-hit Dagger Spray (2 hits -> 10 Thorns)
        spiny_toad = _make_enemy(
            eid="toad_0",
            name="Spiny Toad",
            hp=8,
            dmg=0,
            max_hp=80,
            statuses=[{"id": "THORNS", "name": "Thorns", "amount": 5}],
            intents=[{"type": "Buff", "label": ""}],
        )
        dagger_spray = _make_card(
            "DAGGER_SPRAY",
            "Dagger Spray",
            ctype="Attack",
            cost=1,
            desc="Deal 4 damage to ALL enemies twice.",
            idx=0,
            target_type="AllEnemies",
        )
        # With HP=25, Block=0: Dagger Spray kills Toad (8 HP) but takes 5 * 2 = 10 unblocked Thorns -> NOT zero-loss guaranteed lethal
        thorns_state = {
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [spiny_toad]},
            "player": {
                "character": "Silent",
                "hp": 25,
                "max_hp": 70,
                "block": 0,
                "energy": 1,
                "stars": 0,
                "hand": [dagger_spray],
                "relics": [],
            },
        }
        adv_b = build_combat_advisor(thorns_state)
        self.assertFalse(adv_b["has_guaranteed_lethal"])
        self.assertEqual(adv_b["est_unblocked"], 10)
        self.assertTrue(
            any("Spiny Toad" in w and "5" in w and "Thorns" in w for w in adv_b["warnings"]),
            f"Missing Thorns warning in {adv_b['warnings']}",
        )

        # If HP=10, Block=0, Dagger Spray (10 Thorns) would be fatal suicide -> advisor must NOT recommend playing it
        suicide_thorns_state = {
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [spiny_toad]},
            "player": {
                "character": "Silent",
                "hp": 10,
                "max_hp": 70,
                "block": 0,
                "energy": 1,
                "stars": 0,
                "hand": [dagger_spray],
                "relics": [],
            },
        }
        adv_b_suicide = build_combat_advisor(suicide_thorns_state)
        self.assertFalse(adv_b_suicide["has_guaranteed_lethal"])
        self.assertEqual(adv_b_suicide["recommended_sequence"], [{"action": "end_turn", "force": False, "label": "End Turn"}])

        # Case C: Feed in draw_pile with zero-damage stall suppresses has_guaranteed_lethal + emits Harvest Lock warning
        harvest_progenitor = _make_enemy(eid="louse_progenitor_h", name="Louse Progenitor", hp=8, dmg=5)
        harvest_state = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [harvest_progenitor]},
            "player": {
                "character": "Ironclad",
                "hp": 70,
                "max_hp": 80,
                "block": 0,
                "energy": 2,
                "stars": 0,
                "hand": [
                    _make_card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self"),
                    _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
                    _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2),
                ],
                "draw_pile": [
                    _make_card("FEED", "Feed", ctype="Attack", cost=1, desc="Deal 10 damage. If Fatal, raise your Max HP by 3.", idx=3),
                ],
                "relics": [],
            },
        }
        adv_c = build_combat_advisor(harvest_state)
        self.assertFalse(adv_c["has_guaranteed_lethal"])
        self.assertEqual(adv_c["lethal_sequence"], [])
        self.assertEqual(adv_c["est_unblocked"], 0)
        self.assertTrue(
            any("Harvest Lock" in w and "Feed" in w for w in adv_c["warnings"]),
            f"Missing Harvest Lock warning in {adv_c['warnings']}",
        )

        # Case D: Calculated Gamble + Strike must NEVER claim [Calculated Gamble, Strike] as lethal
        gamble_enemy = _make_enemy(eid="louse_progenitor_g", name="Louse Progenitor", hp=12, dmg=0)
        gamble_state = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [gamble_enemy]},
            "player": {
                "character": "Silent",
                "hp": 60,
                "max_hp": 70,
                "block": 0,
                "energy": 2,
                "stars": 0,
                "hand": [
                    _make_card("CALCULATED_GAMBLE", "Calculated Gamble", ctype="Skill", cost=0, desc="Discard your hand, then draw that many cards. Exhaust.", idx=0, target_type="Self"),
                    _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
                ],
                "draw_pile": [
                    _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2),
                ],
                "discard_pile": [],
                "relics": [],
            },
        }
        adv_d = build_combat_advisor(gamble_state)
        self.assertFalse(adv_d["has_guaranteed_lethal"])
        self.assertEqual(adv_d["lethal_sequence"], [])

    def test_4_combat_modes_smart_gating_heuristic_and_full_ai_persistence(self):
        """
        Verifies:
        1. Simple lossless atomic monster turn fast-forwards with 0 yields in `smart` mode,
           but yields COMBAT_TURN_PLAN in `full_ai` mode.
        2. `smart` mode yields COMBAT_TURN_PLAN (never COMBAT_JIT_PRICING) for Elite/Boss,
           predicted HP loss > acceptable_chip, low HP <= 40%, complex residual or Exhaust Skill,
           and Thorns/Slumber enemy mechanics.
        3. `--combat-mode full_ai` persists across cold CLI restarts to `inject` without the flag.
        4. `heuristic` mode completes complex/Elite fights with zero combat yields.
        """
        import io
        import json
        from contextlib import redirect_stdout

        def make_simple_combat():
            return {
                "state_type": "monster",
                "run": {"act": 1, "floor": 1, "seed": "M7_MODE_SEED"},
                "player": {
                    "character": "Ironclad",
                    "hp": 75,
                    "max_hp": 80,
                    "block": 0,
                    "energy": 2,
                    "stars": 0,
                    "hand": [
                        _make_card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self"),
                        _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
                    ],
                    "draw_pile": [],
                    "discard_pile": [],
                    "potions": [],
                    "relics": [],
                },
                "battle": {
                    "round": 1,
                    "is_play_phase": True,
                    "enemies": [_make_enemy("louse_progenitor_1", "Louse Progenitor", hp=6, dmg=5)],
                },
            }

        # 1A. smart mode on lossless atomic turn -> zero combat yield, fast-forwards to map
        sim_smart = {"done": False, "state": make_simple_combat()}
        smart_posted = []

        def smart_get():
            if sim_smart["done"]:
                return {
                    "state_type": "map",
                    "run": {"act": 1, "floor": 1, "seed": "M7_MODE_SEED"},
                    "player": {"character": "Ironclad", "hp": 75, "max_hp": 80, "relics": []},
                    "map": {
                        "boss": {"id": "VANTOM_BOSS"},
                        "nodes": [],
                        "next_options": [
                            {"index": 0, "type": "Monster", "col": 0, "row": 2},
                            {"index": 1, "type": "Event", "col": 1, "row": 2},
                        ],
                    },
                }
            return sim_smart["state"]

        def smart_post(payload):
            smart_posted.append(dict(payload))
            if payload.get("action") == "play_card":
                idx = payload.get("card_index")
                st = sim_smart["state"]
                card = next(c for c in st["player"]["hand"] if c["index"] == idx)
                st["player"]["hand"] = [c for c in st["player"]["hand"] if c["index"] != idx]
                st["player"]["energy"] -= 1
                if card["id"] == "DEFEND_IRONCLAD":
                    st["player"]["block"] += 5
                else:
                    st["battle"]["enemies"][0]["hp"] -= 6
                    if st["battle"]["enemies"][0]["hp"] <= 0:
                        sim_smart["done"] = True
            return {"status": "ok"}

        res_smart = autoplay.step_autopilot(
            mode="coach",
            combat_mode="smart",
            max_steps=10,
            api_get_fn=smart_get,
            api_post_fn=smart_post,
            cache_path=self.cache_path,
        )
        self.assertEqual(res_smart["status"], "YIELD_FOR_AGENT")
        self.assertEqual(res_smart["screen_type"], "map")
        self.assertEqual(res_smart["combat_mode"], "smart")
        self.assertTrue(any(p.get("action") == "play_card" for p in smart_posted))

        # 1B. full_ai mode on same simple turn -> yields COMBAT_TURN_PLAN + persists across cold inject
        reset_run_history()
        full_cache = os.path.join(self.tmpdir.name, "full_ai_cache.json")
        sim_full = make_simple_combat()
        full_posted = []

        def full_post(payload):
            full_posted.append(dict(payload))
            if payload.get("action") == "play_card":
                idx = payload.get("card_index")
                card = next(c for c in sim_full["player"]["hand"] if c["index"] == idx)
                sim_full["player"]["hand"] = [c for c in sim_full["player"]["hand"] if c["index"] != idx]
                sim_full["player"]["energy"] -= 1
                if card["id"] == "STRIKE_IRONCLAD":
                    sim_full["battle"]["enemies"][0]["hp"] -= 6
            elif payload.get("action") == "end_turn":
                sim_full["battle"]["round"] = 2
                sim_full["player"]["energy"] = 2
                sim_full["player"]["hand"] = [
                    _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0)
                ]
            return {"status": "ok"}

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = autoplay.main(
                ["step", "--mode", "coach", "--combat-mode", "full_ai", "--cache-path", full_cache],
                api_get_fn=lambda: sim_full,
                api_post_fn=full_post,
            )
        self.assertEqual(rc, 0)
        y_full = json.loads(buf.getvalue())
        self.assertEqual(y_full["yield_type"], "COMBAT_TURN_PLAN")
        self.assertEqual(y_full["combat_mode"], "full_ai")
        self.assertFalse(y_full["escalation_hint"]["should_consider_asking_user"])

        # Cold process inject WITHOUT --combat-mode -> keeps persisted full_ai!
        reset_run_history()
        sim_full["battle"]["enemies"][0]["hp"] = 18  # survives 1 Strike so round 2 triggers full_ai again
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = autoplay.main(
                [
                    "inject",
                    "--payload",
                    json.dumps({"plan": [{"action": "play_card", "card_id": "STRIKE_IRONCLAD", "target_id": "louse_progenitor_1"}, {"action": "end_turn"}]}),
                    "--continue",
                    "--cache-path",
                    full_cache,
                ],
                api_get_fn=lambda: sim_full,
                api_post_fn=full_post,
            )
        self.assertEqual(rc2, 0)
        y_full_r2 = json.loads(buf2.getvalue())
        self.assertEqual(y_full_r2["yield_type"], "COMBAT_TURN_PLAN")
        self.assertEqual(y_full_r2["combat_mode"], "full_ai")
        self.assertEqual(y_full_r2["state_context"]["round"], 2)

        # 2. smart gating triggers on all 5 smart criteria (never COMBAT_JIT_PRICING)
        smart_cases = [
            ("elite_or_boss_combat", {
                "state_type": "elite",
                "run": {"act": 1, "floor": 5, "seed": "SG1"},
                "player": {"character": "Ironclad", "hp": 70, "max_hp": 80, "block": 0, "energy": 2, "hand": [_make_card("STRIKE_IRONCLAD", "Strike", idx=0)], "relics": []},
                "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("el_1", "Byrdonis", hp=40, dmg=0)]},
            }),
            ("predicted_hp_loss", {
                "state_type": "monster",
                "run": {"act": 1, "floor": 2, "seed": "SG2"},
                "player": {"character": "Ironclad", "hp": 70, "max_hp": 80, "block": 0, "energy": 1, "hand": [_make_card("STRIKE_IRONCLAD", "Strike", idx=0)], "relics": []},
                "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("m_2", "Grave Moth", hp=30, dmg=12)]},
            }),
            ("low_hp_danger", {
                "state_type": "monster",
                "run": {"act": 1, "floor": 2, "seed": "SG3"},
                "player": {"character": "Ironclad", "hp": 30, "max_hp": 80, "block": 0, "energy": 2, "hand": [_make_card("DEFEND_IRONCLAD", "Defend", ctype="Skill", desc="Gain 5 Block.", idx=0, target_type="Self")], "relics": []},
                "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("m_3", "Louse Progenitor", hp=12, dmg=5)]},
            }),
            ("complex_residual_card", {
                "state_type": "monster",
                "run": {"act": 1, "floor": 2, "seed": "SG4"},
                "player": {
                    "character": "Silent", "hp": 70, "max_hp": 70, "block": 0, "energy": 2,
                    "hand": [_make_card("DREDGE", "Dredge", ctype="Skill", cost=1, desc="Put 3 cards from your discard pile into your hand.", idx=0, target_type="Self")],
                    "relics": [],
                },
                "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("m_4", "Louse Progenitor", hp=12, dmg=0)]},
            }),
            ("tactical_exhaust_skill", {
                "state_type": "monster",
                "run": {"act": 1, "floor": 2, "seed": "SG5"},
                "player": {
                    "character": "Silent", "hp": 70, "max_hp": 70, "block": 0, "energy": 2,
                    "hand": [_make_card("PIERCING_WAIL", "Piercing Wail", ctype="Skill", cost=1, desc="ALL enemies lose 6 Strength this turn. Exhaust.", idx=0, target_type="AllEnemies")],
                    "relics": [],
                },
                "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("m_5", "Louse Progenitor", hp=12, dmg=0)]},
            }),
            ("enemy_counter_mechanic", {
                "state_type": "monster",
                "run": {"act": 1, "floor": 2, "seed": "SG6"},
                "player": {
                    "character": "Silent", "hp": 70, "max_hp": 70, "block": 0, "energy": 2,
                    "hand": [_make_card("STRIKE_SILENT", "Strike", idx=0)],
                    "relics": [],
                },
                "battle": {
                    "round": 1,
                    "is_play_phase": True,
                    "enemies": [_make_enemy("toad_1", "Spiny Toad", hp=40, dmg=0, statuses=[{"id": "SPINES", "name": "Spines", "amount": 5}])],
                },
            }),
        ]
        for expected_reason, st_case in smart_cases:
            reset_run_history()
            cpath = os.path.join(self.tmpdir.name, f"sg_{expected_reason}.json")
            y_sg = autoplay.step_autopilot(
                mode="coach",
                combat_mode="smart",
                max_steps=3,
                api_get_fn=lambda s=st_case: s,
                api_post_fn=lambda p: {"status": "ok"},
                cache_path=cpath,
            )
            self.assertEqual(y_sg["yield_type"], "COMBAT_TURN_PLAN", f"Failed smart yield on {expected_reason}")
            self.assertIn(expected_reason, y_sg["state_context"]["trigger_reasons"])

        # 3. heuristic mode in Elite + complex residual + Thorns -> zero combat yields
        reset_run_history()
        heur_cache = os.path.join(self.tmpdir.name, "heur_cache.json")
        heur_state = {
            "state_type": "elite",
            "run": {"act": 1, "floor": 7, "seed": "HEUR_SEED"},
            "player": {
                "character": "Silent", "hp": 70, "max_hp": 70, "block": 0, "energy": 1,
                "hand": [_make_card("STRIKE_SILENT", "Strike", cost=1, desc="Deal 15 damage.", idx=0)],
                "relics": [],
            },
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [_make_enemy("toad_h", "Spiny Toad", hp=12, dmg=10, statuses=[{"id": "SPINES", "name": "Spines", "amount": 3}])],
            },
        }
        heur_done = {"v": False}

        def heur_get():
            if heur_done["v"]:
                return {
                    "state_type": "map",
                    "run": {"act": 1, "floor": 7, "seed": "HEUR_SEED"},
                    "player": {"character": "Silent", "hp": 67, "max_hp": 70, "relics": []},
                    "map": {"boss": {"id": "VANTOM_BOSS"}, "nodes": [], "next_options": [{"index": 0, "type": "Monster", "col": 0, "row": 8}, {"index": 1, "type": "Event", "col": 1, "row": 8}]},
                }
            return heur_state

        def heur_post(p):
            if p.get("action") == "play_card":
                heur_done["v"] = True
            return {"status": "ok"}

        y_heur = autoplay.step_autopilot(
            mode="coach",
            combat_mode="heuristic",
            max_steps=10,
            api_get_fn=heur_get,
            api_post_fn=heur_post,
            cache_path=heur_cache,
        )
        self.assertEqual(y_heur["yield_type"], "OUT_OF_COMBAT_DECISION")
        self.assertEqual(y_heur["screen_type"], "map")

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_5_accept_advisor_and_dynamic_index_disambiguation(self):
        """
        Verifies:
        1. `{"accept_advisor": true}` executes advisor's recommended sequence + end_turn.
        2. Dynamic card resolution ignores static indices and disambiguates duplicate
           Dagger Spray copies by `upgraded` and `enchantment="VIGOROUS"` after hand shifts.
        """
        # Part A: accept_advisor
        adv_state = {
            "state_type": "elite",
            "run": {"act": 1, "floor": 5, "seed": "M7_ADV_SEED"},
            "player": {
                "character": "Silent",
                "hp": 60,
                "max_hp": 70,
                "block": 0,
                "energy": 2,
                "stars": 0,
                "hand": [
                    _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self"),
                    _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
                ],
                "draw_pile": [],
                "discard_pile": [],
                "relics": [],
            },
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [_make_enemy("e_adv", "Byrdonis", hp=20, dmg=5)],
            },
        }
        adv_posted = []
        adv_phase = {"step": "combat"}

        def adv_get():
            if adv_phase["step"] == "map":
                return {
                    "state_type": "map",
                    "run": {"act": 1, "floor": 5, "seed": "M7_ADV_SEED"},
                    "player": {"character": "Silent", "hp": 60, "max_hp": 70, "relics": []},
                    "map": {"boss": {"id": "VANTOM_BOSS"}, "nodes": [], "next_options": [{"index": 0, "type": "Monster", "col": 0, "row": 6}, {"index": 1, "type": "Shop", "col": 1, "row": 6}]},
                }
            return adv_state

        def adv_post(payload):
            adv_posted.append(dict(payload))
            if payload.get("action") == "play_card":
                idx = payload.get("card_index")
                adv_state["player"]["hand"] = [c for c in adv_state["player"]["hand"] if c["index"] != idx]
                for new_i, c in enumerate(adv_state["player"]["hand"]):
                    c["index"] = new_i
                adv_state["player"]["energy"] -= 1
            elif payload.get("action") == "end_turn":
                adv_phase["step"] = "map"
            return {"status": "ok"}

        y_adv = autoplay.step_autopilot(
            mode="coach",
            combat_mode="smart",
            max_steps=5,
            api_get_fn=adv_get,
            api_post_fn=adv_post,
            cache_path=self.cache_path,
        )
        self.assertEqual(y_adv["yield_type"], "COMBAT_TURN_PLAN")
        reset_run_history()
        y_after_adv = autoplay.inject_and_continue(
            {"accept_advisor": True},
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=adv_get,
            api_post_fn=adv_post,
            cache_path=self.cache_path,
        )
        self.assertEqual(y_after_adv["screen_type"], "map")
        self.assertEqual([p["action"] for p in adv_posted], ["play_card", "play_card", "end_turn"])

        # Part B: Dynamic index shift + VIGOROUS enchantment disambiguation
        reset_run_history()
        dis_cache = os.path.join(self.tmpdir.name, "disambig_cache.json")
        dis_state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 4, "seed": "M7_DISAMBIG_SEED"},
            "player": {
                "character": "Silent",
                "hp": 65,
                "max_hp": 70,
                "block": 0,
                "energy": 2,
                "stars": 0,
                "hand": [
                    _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self"),
                    _make_card("DAGGER_SPRAY", "Dagger Spray", ctype="Attack", cost=1, desc="Deal 4 damage to ALL enemies twice.", idx=1, target_type="AllEnemies", is_upgraded=False, enchantment=None),
                    _make_card("DAGGER_SPRAY", "Dagger Spray", ctype="Attack", cost=1, desc="Deal 4 damage to ALL enemies twice.", idx=2, target_type="AllEnemies", is_upgraded=False, enchantment={"id": "ENCHANTMENT.VIGOROUS", "name": "Vigorous"}),
                ],
                "draw_pile": [],
                "discard_pile": [],
                "relics": [],
            },
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [_make_enemy("e_dis", "Grave Moth", hp=50, dmg=0)],
            },
        }
        dis_posted = []
        dis_phase = {"step": "combat"}

        def dis_get():
            if dis_phase["step"] == "map":
                return {
                    "state_type": "map",
                    "run": {"act": 1, "floor": 4, "seed": "M7_DISAMBIG_SEED"},
                    "player": {"character": "Silent", "hp": 65, "max_hp": 70, "relics": []},
                    "map": {"boss": {"id": "VANTOM_BOSS"}, "nodes": [], "next_options": [{"index": 0, "type": "Monster", "col": 0, "row": 5}, {"index": 1, "type": "Event", "col": 1, "row": 5}]},
                }
            return dis_state

        def dis_post(payload):
            dis_posted.append(dict(payload))
            if payload.get("action") == "play_card":
                idx = payload.get("card_index")
                played = next(c for c in dis_state["player"]["hand"] if c["index"] == idx)
                dis_state["player"]["hand"] = [c for c in dis_state["player"]["hand"] if c["index"] != idx]
                for new_i, c in enumerate(dis_state["player"]["hand"]):
                    c["index"] = new_i
                dis_state["player"]["energy"] -= 1
                dis_posted[-1]["_resolved_enchantment"] = played.get("enchantment")
            elif payload.get("action") == "end_turn":
                dis_phase["step"] = "map"
            return {"status": "ok"}

        autoplay.step_autopilot(
            mode="coach",
            combat_mode="full_ai",
            max_steps=5,
            api_get_fn=dis_get,
            api_post_fn=dis_post,
            cache_path=dis_cache,
        )
        y_dis_after = autoplay.inject_and_continue(
            {
                "plan": [
                    {"action": "play_card", "card_id": "DEFEND_SILENT"},
                    {"action": "play_card", "card_id": "DAGGER_SPRAY", "upgraded": False, "enchantment": "VIGOROUS"},
                    {"action": "end_turn"},
                ]
            },
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=dis_get,
            api_post_fn=dis_post,
            cache_path=dis_cache,
        )
        self.assertEqual(y_dis_after["screen_type"], "map")
        self.assertEqual(dis_posted[0]["card_index"], 0)
        # After Defend (idx 0) was removed and remaining cards shifted left, VIGOROUS Dagger Spray moved from idx 2 -> idx 1!
        self.assertEqual(dis_posted[1]["card_index"], 1)
        self.assertEqual(dis_posted[1]["_resolved_enchantment"]["name"], "Vigorous")
        self.assertEqual(dis_posted[2]["action"], "end_turn")

    def test_6_interrupt_and_reyield_on_draw_popup_and_target_death(self):
        """
        Verifies CombatSequenceExecutor immediately clears the remaining queue and re-yields
        COMBAT_TURN_PLAN upon:
        1. Draw card adding new card info (`NEW_CARD_INFO`)
        2. Sub-interaction popup (`hand_select` -> `SUB_INTERACTION_POPUP:hand_select`)
        3. Early target death (`TARGET_ALREADY_DEAD`) & enemy split/spawn (`TARGET_SPLIT_OR_SPAWNED`)
        """
        # 1. Draw Interrupt (Pommel Strike draws a new card)
        draw_cache = os.path.join(self.tmpdir.name, "int_draw.json")
        draw_state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 2, "seed": "M7_INT_DRAW"},
            "player": {
                "character": "Ironclad", "hp": 70, "max_hp": 80, "block": 0, "energy": 3, "stars": 0,
                "hand": [
                    _make_card("POMMEL_STRIKE", "Pommel Strike", ctype="Attack", cost=1, desc="Deal 9 damage. Draw 1 card.", idx=0),
                    _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
                ],
                "draw_pile": [_make_card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=9, target_type="Self")],
                "discard_pile": [],
                "relics": [],
            },
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("e_d", "Louse Progenitor", hp=40, dmg=0)]},
        }
        draw_posted = []

        def draw_post(payload):
            draw_posted.append(dict(payload))
            if payload.get("action") == "play_card":
                draw_state["player"]["hand"].pop(0)
                drawn = draw_state["player"]["draw_pile"].pop(0)
                draw_state["player"]["hand"].append(drawn)
                for i, c in enumerate(draw_state["player"]["hand"]):
                    c["index"] = i
                draw_state["player"]["energy"] -= 1
            return {"status": "ok"}

        autoplay.step_autopilot(mode="coach", combat_mode="full_ai", max_steps=5, api_get_fn=lambda: draw_state, api_post_fn=draw_post, cache_path=draw_cache)
        y_draw_int = autoplay.inject_and_continue(
            {"plan": [
                {"action": "play_card", "card_id": "POMMEL_STRIKE", "target_id": "e_d"},
                {"action": "play_card", "card_id": "STRIKE_IRONCLAD", "target_id": "e_d"},
                {"action": "end_turn"},
            ]},
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=lambda: draw_state,
            api_post_fn=draw_post,
            cache_path=draw_cache,
        )
        self.assertEqual(y_draw_int["yield_type"], "COMBAT_TURN_PLAN")
        self.assertEqual(y_draw_int["state_context"]["interrupt_reason"], "NEW_CARD_INFO")
        self.assertEqual(len(draw_posted), 1)

        # 2. Sub-interaction popup Interrupt (Survivor -> hand_select -> back to combat)
        reset_run_history()
        pop_cache = os.path.join(self.tmpdir.name, "int_pop.json")
        pop_phase = {"s": "combat"}
        pop_combat = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 3, "seed": "M7_INT_POP"},
            "player": {
                "character": "Silent", "hp": 60, "max_hp": 70, "block": 0, "energy": 2, "stars": 0,
                "hand": [
                    _make_card("SURVIVOR", "Survivor", ctype="Skill", cost=1, desc="Gain 8 Block. Discard 1 card.", idx=0, target_type="Self"),
                    _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
                ],
                "draw_pile": [],
                "discard_pile": [],
                "relics": [],
            },
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("e_p", "Louse Progenitor", hp=40, dmg=0)]},
        }
        pop_hand_select = {
            "state_type": "hand_select",
            "run": {"act": 1, "floor": 3, "seed": "M7_INT_POP"},
            "player": pop_combat["player"],
            "hand_select": {
                "prompt": "Choose 1 card to discard.",
                "cards": [_make_card("STRIKE_SILENT", "Strike", idx=0)],
                "target_count": 1,
                "can_confirm": True,
            },
        }
        pop_posted = []

        def pop_get():
            return pop_hand_select if pop_phase["s"] == "hand_select" else pop_combat

        def pop_post(payload):
            pop_posted.append(dict(payload))
            if payload.get("action") == "play_card":
                pop_combat["player"]["hand"] = [c for c in pop_combat["player"]["hand"] if c["index"] != payload["card_index"]]
                pop_combat["player"]["energy"] -= 1
                pop_phase["s"] = "hand_select"
            elif payload.get("action") in ("confirm_selection", "combat_confirm_selection"):
                pop_phase["s"] = "combat"
            return {"status": "ok"}

        autoplay.step_autopilot(mode="coach", combat_mode="full_ai", max_steps=5, api_get_fn=pop_get, api_post_fn=pop_post, cache_path=pop_cache)
        y_pop_int = autoplay.inject_and_continue(
            {"plan": [
                {"action": "play_card", "card_id": "SURVIVOR"},
                {"action": "play_card", "card_id": "STRIKE_SILENT", "target_id": "e_p"},
                {"action": "end_turn"},
            ]},
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=pop_get,
            api_post_fn=pop_post,
            cache_path=pop_cache,
        )
        self.assertEqual(y_pop_int["yield_type"], "COMBAT_TURN_PLAN")
        self.assertEqual(y_pop_int["state_context"]["interrupt_reason"], "SUB_INTERACTION_POPUP:hand_select")
        self.assertEqual([p["action"] for p in pop_posted], ["play_card", "combat_select_card", "combat_confirm_selection"])

        # 3A. Target early death interrupt
        reset_run_history()
        dead_cache = os.path.join(self.tmpdir.name, "int_dead.json")
        dead_state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 4, "seed": "M7_INT_DEAD"},
            "player": {
                "character": "Ironclad", "hp": 70, "max_hp": 80, "block": 0, "energy": 3, "stars": 0,
                "hand": [
                    _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 10 damage.", idx=0),
                    _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
                ],
                "relics": [],
            },
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [
                    _make_enemy("enemy_A", "Louse Progenitor A", hp=8, dmg=0),
                    _make_enemy("enemy_B", "Louse Progenitor B", hp=20, dmg=0),
                ],
            },
        }
        dead_posted = []

        def dead_post(payload):
            dead_posted.append(dict(payload))
            if payload.get("action") == "play_card":
                dead_state["player"]["hand"].pop(0)
                for i, c in enumerate(dead_state["player"]["hand"]):
                    c["index"] = i
                dead_state["battle"]["enemies"][0]["hp"] = 0  # crit/killed enemy_A
            return {"status": "ok"}

        autoplay.step_autopilot(mode="coach", combat_mode="full_ai", max_steps=5, api_get_fn=lambda: dead_state, api_post_fn=dead_post, cache_path=dead_cache)
        y_dead_int = autoplay.inject_and_continue(
            {"plan": [
                {"action": "play_card", "card_id": "STRIKE_IRONCLAD", "target_id": "enemy_A"},
                {"action": "play_card", "card_id": "STRIKE_IRONCLAD", "target_id": "enemy_A"},
                {"action": "end_turn"},
            ]},
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=lambda: dead_state,
            api_post_fn=dead_post,
            cache_path=dead_cache,
        )
        self.assertEqual(y_dead_int["yield_type"], "COMBAT_TURN_PLAN")
        self.assertEqual(y_dead_int["state_context"]["interrupt_reason"], "TARGET_ALREADY_DEAD")
        self.assertEqual(len(dead_posted), 1)

        # 3B. Target split / spawn interrupt
        reset_run_history()
        split_cache = os.path.join(self.tmpdir.name, "int_split.json")
        split_state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 4, "seed": "M7_INT_SPLIT"},
            "player": {
                "character": "Ironclad", "hp": 70, "max_hp": 80, "block": 0, "energy": 3, "stars": 0,
                "hand": [
                    _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 10 damage.", idx=0),
                    _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
                ],
                "relics": [],
            },
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [_make_enemy("slime_parent", "Large Slime", hp=20, dmg=0)],
            },
        }
        split_posted = []

        def split_post(payload):
            split_posted.append(dict(payload))
            if payload.get("action") == "play_card":
                split_state["player"]["hand"].pop(0)
                for i, c in enumerate(split_state["player"]["hand"]):
                    c["index"] = i
                split_state["battle"]["enemies"] = [
                    _make_enemy("slime_child_1", "Medium Slime", hp=10, dmg=5),
                    _make_enemy("slime_child_2", "Medium Slime", hp=10, dmg=5),
                ]
            return {"status": "ok"}

        autoplay.step_autopilot(mode="coach", combat_mode="full_ai", max_steps=5, api_get_fn=lambda: split_state, api_post_fn=split_post, cache_path=split_cache)
        y_split_int = autoplay.inject_and_continue(
            {"plan": [
                {"action": "play_card", "card_id": "STRIKE_IRONCLAD", "target_id": "slime_parent"},
                {"action": "play_card", "card_id": "STRIKE_IRONCLAD", "target_id": "slime_parent"},
                {"action": "end_turn"},
            ]},
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=lambda: split_state,
            api_post_fn=split_post,
            cache_path=split_cache,
        )
        self.assertEqual(y_split_int["yield_type"], "COMBAT_TURN_PLAN")
        self.assertEqual(y_split_int["state_context"]["interrupt_reason"], "TARGET_SPLIT_OR_SPAWNED")
        self.assertEqual(len(split_posted), 1)

    def test_7_end_turn_guardrails_missed_lethal_thorns_suicide_and_valid_zero_cost_hold(self):
        """
        Verifies all 3 guardrail behaviors:
        1. Missed guaranteed lethal hard-intercepts `end_turn` (`force: false`), allows `force: true`.
        2. Fatal Thorns attack is hard-intercepted BEFORE sending `play_card`.
        3. Valid 0-cost/energy hold against Spiny Toad Thorns passes `end_turn` cleanly.
        """
        # 1. Missed guaranteed lethal intercept
        lethal_cache = os.path.join(self.tmpdir.name, "gr_lethal.json")
        lethal_state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 3, "seed": "M7_GR_LETHAL"},
            "player": {
                "character": "Ironclad", "hp": 70, "max_hp": 80, "block": 0, "energy": 2, "stars": 0,
                "hand": [
                    _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0),
                    _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
                ],
                "relics": [],
            },
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("louse_progenitor_1", "Louse Progenitor", hp=10, dmg=0)]},
        }
        lethal_posted = []
        lethal_phase = {"step": "combat"}

        def lethal_get():
            if lethal_phase["step"] == "map":
                return {
                    "state_type": "map",
                    "run": {"act": 1, "floor": 3, "seed": "M7_GR_LETHAL"},
                    "player": {"character": "Ironclad", "hp": 70, "max_hp": 80, "relics": []},
                    "map": {"boss": {"id": "VANTOM_BOSS"}, "nodes": [], "next_options": [{"index": 0, "type": "Monster", "col": 0, "row": 4}, {"index": 1, "type": "Event", "col": 1, "row": 4}]},
                }
            return lethal_state

        def lethal_post(payload):
            lethal_posted.append(dict(payload))
            if payload.get("action") == "end_turn":
                lethal_phase["step"] = "map"
            return {"status": "ok"}

        autoplay.step_autopilot(mode="coach", combat_mode="full_ai", max_steps=5, api_get_fn=lethal_get, api_post_fn=lethal_post, cache_path=lethal_cache)
        y_intercept = autoplay.inject_and_continue(
            {"plan": [{"action": "end_turn", "force": False}]},
            continue_run=True,
            mode="coach",
            max_steps=5,
            api_get_fn=lethal_get,
            api_post_fn=lethal_post,
            cache_path=lethal_cache,
        )
        self.assertEqual(y_intercept["yield_type"], "COMBAT_TURN_PLAN")
        self.assertTrue(y_intercept["state_context"]["guardrail_warning"].startswith("MISSED_GUARANTEED_LETHAL_INTERCEPTED"))
        self.assertTrue(y_intercept["state_context"]["combat_advisor"]["has_guaranteed_lethal"])
        self.assertEqual(lethal_posted, [])

        # force=True bypasses the intercept
        y_forced = autoplay.inject_and_continue(
            {"plan": [{"action": "end_turn", "force": True}]},
            continue_run=True,
            mode="coach",
            max_steps=5,
            api_get_fn=lethal_get,
            api_post_fn=lethal_post,
            cache_path=lethal_cache,
        )
        self.assertEqual(y_forced["screen_type"], "map")
        self.assertEqual(lethal_posted, [{"action": "end_turn"}])

        # 2. Fatal Thorns suicide intercept
        reset_run_history()
        thorns_cache = os.path.join(self.tmpdir.name, "gr_thorns.json")
        thorns_state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 8, "seed": "M7_GR_THORNS"},
            "player": {
                "character": "Silent", "hp": 4, "max_hp": 70, "block": 0, "energy": 1, "stars": 0,
                "hand": [_make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0)],
                "relics": [],
            },
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [_make_enemy("toad_0", "Spiny Toad", hp=50, dmg=0, statuses=[{"id": "SPINES", "name": "Spines", "amount": 5}])],
            },
        }
        thorns_posted = []
        autoplay.step_autopilot(mode="coach", combat_mode="smart", max_steps=5, api_get_fn=lambda: thorns_state, api_post_fn=lambda p: thorns_posted.append(dict(p)) or {"status": "ok"}, cache_path=thorns_cache)
        y_suicide = autoplay.inject_and_continue(
            {"plan": [{"action": "play_card", "card_id": "STRIKE_SILENT", "target_id": "toad_0"}]},
            continue_run=True,
            mode="coach",
            max_steps=5,
            api_get_fn=lambda: thorns_state,
            api_post_fn=lambda p: thorns_posted.append(dict(p)) or {"status": "ok"},
            cache_path=thorns_cache,
        )
        self.assertEqual(y_suicide["yield_type"], "COMBAT_TURN_PLAN")
        self.assertTrue(y_suicide["state_context"]["guardrail_warning"].startswith("FATAL_SELF_OR_THORNS_INTERCEPTED"))
        self.assertEqual(thorns_posted, [])

        # 3. Valid 0-cost hold against Spiny Toad Thorns passes end_turn cleanly
        reset_run_history()
        hold_cache = os.path.join(self.tmpdir.name, "gr_hold.json")
        hold_state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 8, "seed": "M7_GR_HOLD"},
            "player": {
                "character": "Silent", "hp": 9, "max_hp": 81, "block": 15, "energy": 1, "stars": 0,
                "hand": [
                    _make_card("BACKSTAB", "Backstab", ctype="Attack", cost=0, desc="Innate. Deal 11 damage. Exhaust.", idx=0),
                    _make_card("SHIV", "Shiv", ctype="Attack", cost=0, desc="Deal 4 damage. Exhaust.", idx=1),
                    _make_card("PIERCING_WAIL", "Piercing Wail", ctype="Skill", cost=1, desc="ALL enemies lose 6 Strength this turn. Exhaust.", idx=2, target_type="AllEnemies"),
                ],
                "relics": [],
            },
            "battle": {
                "round": 4,
                "is_play_phase": True,
                "enemies": [_make_enemy("toad_0", "Spiny Toad", hp=80, dmg=0, statuses=[{"id": "SPINES", "name": "Spines", "amount": 5}])],
            },
        }
        hold_posted = []
        hold_phase = {"step": "combat"}

        def hold_get():
            if hold_phase["step"] == "map":
                return {
                    "state_type": "map",
                    "run": {"act": 1, "floor": 8, "seed": "M7_GR_HOLD"},
                    "player": {"character": "Silent", "hp": 9, "max_hp": 81, "relics": []},
                    "map": {"boss": {"id": "VANTOM_BOSS"}, "nodes": [], "next_options": [{"index": 0, "type": "Monster", "col": 0, "row": 9}, {"index": 1, "type": "RestSite", "col": 1, "row": 9}]},
                }
            return hold_state

        def hold_post(payload):
            hold_posted.append(dict(payload))
            if payload.get("action") == "end_turn":
                hold_phase["step"] = "map"
            return {"status": "ok"}

        autoplay.step_autopilot(mode="coach", combat_mode="smart", max_steps=5, api_get_fn=hold_get, api_post_fn=hold_post, cache_path=hold_cache)
        y_hold = autoplay.inject_and_continue(
            {"plan": [{"action": "end_turn"}]},
            continue_run=True,
            mode="coach",
            max_steps=5,
            api_get_fn=hold_get,
            api_post_fn=hold_post,
            cache_path=hold_cache,
        )
        self.assertEqual(y_hold["screen_type"], "map")
        self.assertEqual(hold_posted, [{"action": "end_turn"}])

    def test_8_multi_step_potion_plan_and_harvest_stall_expiry(self):
        """
        Verifies:
        (a) Multi-step plan chaining use_potion -> play_card (DAGGER_SPRAY + VIGOROUS) -> end_turn
            executes all 3 steps cleanly without false interruption.
        (b) `{"accept_advisor": True}` on a Feed Harvest Lock turn increments `harvest_stall_turns`
            across rounds 1 -> 2 -> 3, and on Round 4 Harvest Lock expires so `has_guaranteed_lethal`
            becomes True.
        """
        # (a) use_potion -> play_card (DAGGER_SPRAY VIGOROUS) -> end_turn
        pot_cache = os.path.join(self.tmpdir.name, "pot_plan.json")
        pot_state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 5, "seed": "M7_POT_PLAN"},
            "player": {
                "character": "Silent",
                "hp": 60,
                "max_hp": 70,
                "block": 0,
                "energy": 2,
                "stars": 0,
                "potions": [
                    {
                        "slot": 0,
                        "id": "STRENGTH_POTION",
                        "name": "Strength Potion",
                        "description": "Gain 2 Strength.",
                        "can_use_in_combat": True,
                        "target_type": "Self",
                    }
                ],
                "hand": [
                    _make_card("DAGGER_SPRAY", "Dagger Spray", ctype="Attack", cost=1, desc="Deal 4 damage to ALL enemies twice.", idx=0, target_type="AllEnemies", is_upgraded=False, enchantment=None),
                    _make_card("DAGGER_SPRAY", "Dagger Spray", ctype="Attack", cost=1, desc="Deal 4 damage to ALL enemies twice.", idx=1, target_type="AllEnemies", is_upgraded=False, enchantment={"id": "ENCHANTMENT.VIGOROUS", "name": "Vigorous"}),
                ],
                "draw_pile": [],
                "discard_pile": [],
                "relics": [],
            },
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [_make_enemy("e_pot", "Grave Moth", hp=50, dmg=0)],
            },
        }
        pot_posted = []
        pot_phase = {"step": "combat"}

        def pot_get():
            if pot_phase["step"] == "map":
                return {
                    "state_type": "map",
                    "run": {"act": 1, "floor": 5, "seed": "M7_POT_PLAN"},
                    "player": {"character": "Silent", "hp": 60, "max_hp": 70, "relics": []},
                    "map": {"boss": {"id": "VANTOM_BOSS"}, "nodes": [], "next_options": [{"index": 0, "type": "Monster", "col": 0, "row": 6}, {"index": 1, "type": "Event", "col": 1, "row": 6}]},
                }
            return pot_state

        def pot_post(payload):
            pot_posted.append(dict(payload))
            act = payload.get("action")
            if act == "use_potion":
                pot_state["player"]["potions"] = []
            elif act == "play_card":
                idx = payload.get("card_index")
                played = next(c for c in pot_state["player"]["hand"] if c["index"] == idx)
                pot_posted[-1]["_played_enchant"] = played.get("enchantment")
                pot_state["player"]["hand"] = [c for c in pot_state["player"]["hand"] if c["index"] != idx]
                pot_state["player"]["energy"] -= 1
            elif act == "end_turn":
                pot_phase["step"] = "map"
            return {"status": "ok"}

        autoplay.step_autopilot(mode="coach", combat_mode="full_ai", max_steps=5, api_get_fn=pot_get, api_post_fn=pot_post, cache_path=pot_cache)
        y_pot_done = autoplay.inject_and_continue(
            {
                "plan": [
                    {"action": "use_potion", "slot": 0},
                    {"action": "play_card", "card_id": "DAGGER_SPRAY", "upgraded": False, "enchantment": "VIGOROUS"},
                    {"action": "end_turn"},
                ]
            },
            continue_run=True,
            mode="coach",
            max_steps=10,
            api_get_fn=pot_get,
            api_post_fn=pot_post,
            cache_path=pot_cache,
        )
        self.assertEqual(y_pot_done["screen_type"], "map")
        self.assertEqual([p["action"] for p in pot_posted], ["use_potion", "play_card", "end_turn"])
        self.assertEqual(pot_posted[0]["slot"], 0)
        self.assertEqual(pot_posted[1]["card_index"], 1)
        self.assertEqual(pot_posted[1]["_played_enchant"]["name"], "Vigorous")

        # (b) Feed Harvest Lock stalls across rounds 1 -> 2 -> 3 and expires on Round 4
        reset_run_history()
        harv_cache = os.path.join(self.tmpdir.name, "harv_expiry.json")

        def make_harv_hand():
            return [
                _make_card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self"),
                _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
                _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2),
            ]

        harv_state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 6, "seed": "M7_HARV_EXPIRY"},
            "player": {
                "character": "Ironclad",
                "hp": 70,
                "max_hp": 80,
                "block": 0,
                "energy": 2,
                "stars": 0,
                "hand": make_harv_hand(),
                "draw_pile": [
                    _make_card("FEED", "Feed", ctype="Attack", cost=1, desc="Deal 10 damage. If Fatal, raise your Max HP by 3.", idx=3),
                ],
                "discard_pile": [],
                "relics": [],
            },
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [_make_enemy("louse_progenitor_h", "Louse Progenitor", hp=8, dmg=5)],
            },
        }
        harv_posted = []

        def harv_post(payload):
            harv_posted.append(dict(payload))
            act = payload.get("action")
            if act == "play_card":
                idx = payload.get("card_index")
                card = next(c for c in harv_state["player"]["hand"] if c["index"] == idx)
                harv_state["player"]["hand"] = [c for c in harv_state["player"]["hand"] if c["index"] != idx]
                for ni, c in enumerate(harv_state["player"]["hand"]):
                    c["index"] = ni
                harv_state["player"]["energy"] -= 1
                if card["id"] == "DEFEND_IRONCLAD":
                    harv_state["player"]["block"] += 5
                elif card["id"] == "STRIKE_IRONCLAD":
                    harv_state["battle"]["enemies"][0]["hp"] = max(0, harv_state["battle"]["enemies"][0]["hp"] - 6)
            elif act == "end_turn":
                harv_state["battle"]["round"] += 1
                harv_state["player"]["energy"] = 2
                harv_state["player"]["block"] = 0
                harv_state["player"]["hand"] = make_harv_hand()
            return {"status": "ok"}

        y_r = autoplay.step_autopilot(
            mode="coach",
            combat_mode="full_ai",
            max_steps=5,
            api_get_fn=lambda: harv_state,
            api_post_fn=harv_post,
            cache_path=harv_cache,
        )
        for expected_round in (1, 2, 3):
            self.assertEqual(y_r["yield_type"], "COMBAT_TURN_PLAN")
            self.assertEqual(y_r["state_context"]["round"], expected_round)
            self.assertFalse(y_r["state_context"]["combat_advisor"]["has_guaranteed_lethal"])
            reset_run_history()
            y_r = autoplay.inject_and_continue(
                {"accept_advisor": True},
                continue_run=True,
                mode="coach",
                max_steps=10,
                api_get_fn=lambda: harv_state,
                api_post_fn=harv_post,
                cache_path=harv_cache,
            )
            self.assertEqual(run_history.get("harvest_stall_turns"), expected_round)

        # Round 4: harvest_stall_turns == 3 -> Harvest Lock expires -> has_guaranteed_lethal == True!
        self.assertEqual(y_r["yield_type"], "COMBAT_TURN_PLAN")
        self.assertEqual(y_r["state_context"]["round"], 4)
        self.assertTrue(y_r["state_context"]["combat_advisor"]["has_guaranteed_lethal"])
        self.assertGreater(len(y_r["state_context"]["combat_advisor"]["lethal_sequence"]), 1)


if __name__ == "__main__":
    unittest.main()

import io
import os
import tempfile
import unittest
from unittest.mock import patch

import sts2_auto.state as state_mod
from sts2_auto.core import monster_engine
from sts2_auto.core.combat_engine import (
    build_combat_advisor,
    estimate_card_damage,
    handle_combat,
    solve_lethal_knapsack,
)
from sts2_auto.core.draft_engine import evaluate_potion_quality
from sts2_auto.core.event_engine import handle_event, handle_hand_select
from sts2_auto.core.semantic_sieve import sieve_card_text
from sts2_auto.core.session_cache import SessionCache
from sts2_auto.core.turn_planner import execute_turn_plan_step
from sts2_auto.state import reset_run_history, set_log_options


def _make_card(
    cid,
    name,
    ctype="Attack",
    cost=1,
    desc="",
    idx=0,
    can_play=True,
    target_type="AnyEnemy",
    is_upgraded=False,
    tags=None,
):
    c = {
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
    if tags is not None:
        c["tags"] = list(tags)
    return c


def _make_enemy(eid="e1", name="Louse Progenitor", hp=20, max_hp=20, block=0, dmg=0, hits=1, statuses=None):
    if dmg > 0:
        intents = [{"type": "Attack", "damage": dmg, "hits": hits, "label": f"{dmg}x{hits}" if hits > 1 else str(dmg)}]
    else:
        intents = [{"type": "Buff", "label": "Buff"}]
    return {
        "entity_id": eid,
        "id": eid,
        "name": name,
        "hp": hp,
        "max_hp": max_hp,
        "block": block,
        "is_dead": False,
        "intents": intents,
        "statuses": list(statuses or []),
    }


class TestV28Bugfixes(unittest.TestCase):
    def setUp(self):
        set_log_options(stream=io.StringIO(), write_files=False)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cache_path = os.path.join(self.tmpdir.name, "v28_cache.json")
        reset_run_history()

    def tearDown(self):
        reset_run_history()
        self.tmpdir.cleanup()

    # ------------------------------------------------------------------
    # #1: Glowwater Potion retention, combat guard, and advisor warning
    # ------------------------------------------------------------------
    def test_1_glowwater_potion_retention_guard_and_warning(self):
        glowwater = {
            "slot": 0,
            "id": "GLOWWATER_POTION",
            "name": "Glowwater Potion",
            "description": "Exhaust your Hand. Draw 10 cards.",
            "can_use_in_combat": True,
            "target_type": "Self",
        }
        energy_pot = {
            "slot": 1,
            "id": "ENERGY_POTION",
            "name": "Energy Potion",
            "description": "Gain 2 Energy.",
            "can_use_in_combat": True,
            "target_type": "Self",
        }
        self.assertEqual(evaluate_potion_quality(glowwater, character="FOOL"), 85)
        self.assertGreater(evaluate_potion_quality(glowwater), evaluate_potion_quality(energy_pot))
        self.assertGreaterEqual(evaluate_potion_quality(glowwater), 80)

        strike = _make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=0)
        defend = _make_card("DEFEND_FOOL", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self")

        # Elite/Boss opener without emergency must NOT burn Glowwater Potion
        posted_opener = []
        opener_state = {
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("BOSS_0", "Boss", hp=200, max_hp=200, dmg=8)]},
            "player": {
                "character": "The Fool",
                "hp": 70,
                "max_hp": 80,
                "block": 0,
                "energy": 3,
                "hand": [strike, defend],
                "potions": [glowwater],
            },
        }
        handle_combat(opener_state, api_post_fn=lambda p: (posted_opener.append(p), {"status": "ok"})[1])
        self.assertFalse(any(p.get("action") == "use_potion" for p in posted_opener))

        # NO_DRAW blocks both auto-use and Glowwater advisor warning even in heavy incoming damage
        posted_nodraw = []
        nodraw_state = {
            "state_type": "monster",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [_make_enemy("E1", "Knight", hp=120, max_hp=120, dmg=35)]},
            "player": {
                "character": "The Fool",
                "hp": 25,
                "max_hp": 80,
                "block": 0,
                "energy": 3,
                "statuses": [{"id": "NO_DRAW_POWER", "name": "No Draw", "amount": 1}],
                "hand": [strike, _make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=1)],
                "potions": [glowwater],
            },
        }
        adv_nodraw = build_combat_advisor(nodraw_state)
        self.assertFalse(any("Glowwater Potion" in w for w in adv_nodraw["warnings"]))
        handle_combat(nodraw_state, api_post_fn=lambda p: (posted_nodraw.append(p), {"status": "ok"})[1])
        self.assertFalse(any(p.get("action") == "use_potion" for p in posted_nodraw))

        # Genuine unblocked emergency with NO_DRAW == 0 triggers warning and allows auto-use
        posted_emerg = []
        emerg_state = {
            "state_type": "monster",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [_make_enemy("E1", "Knight", hp=120, max_hp=120, dmg=35)]},
            "player": {
                "character": "The Fool",
                "hp": 25,
                "max_hp": 80,
                "block": 0,
                "energy": 3,
                "statuses": [],
                "hand": [strike, _make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=1)],
                "potions": [glowwater],
            },
        }
        adv_emerg = build_combat_advisor(emerg_state)
        self.assertTrue(any("Glowwater Potion available" in w for w in adv_emerg["warnings"]))
        handle_combat(emerg_state, api_post_fn=lambda p: (posted_emerg.append(p), {"status": "ok"})[1])
        self.assertEqual(posted_emerg[0], {"action": "use_potion", "slot": 0})

    # ------------------------------------------------------------------
    # #2 & #8: Bounce / Stretch / Vambrace / Cho Ki / Arrow Stab order
    # ------------------------------------------------------------------
    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_2_and_8_stretch_bounce_vambrace_cho_ki_and_arrow_stab(self):
        bounce = _make_card(
            "BOUNCE", "Bounce", ctype="Skill", cost=1,
            desc="Gain 10 Stretch. Next turn, return this card to your hand.",
            idx=0, target_type="Self",
        )
        cho_ki = _make_card(
            "CHO_KI", "Cho Ki", ctype="Skill", cost=1,
            desc="Gain 6 Block. Gain 8 Stretch. Stretch is not consumed by this card.",
            idx=1, target_type="Self",
        )

        sieve_bounce_in = sieve_card_text(bounce, in_combat=True)
        self.assertTrue(sieve_bounce_in["is_pure_atomic"])
        self.assertEqual(sieve_bounce_in["atomic"]["stretch"], 10)
        self.assertTrue(sieve_bounce_in["atomic"]["bounce_return"])
        self.assertFalse(sieve_card_text(bounce, in_combat=False)["is_pure_atomic"])

        sieve_ck_in = sieve_card_text(cho_ki, in_combat=True)
        self.assertTrue(sieve_ck_in["is_pure_atomic"])
        self.assertEqual(sieve_ck_in["atomic"]["block"], 6)
        self.assertEqual(sieve_ck_in["atomic"]["stretch"], 8)
        self.assertTrue(sieve_ck_in["atomic"]["retain_stretch"])
        self.assertFalse(sieve_card_text(cho_ki, in_combat=False)["is_pure_atomic"])

        # Bounce -> Defend with active Vambrace: client description already shows Defend doubled (10);
        # Bounce adds 10 Stretch (doubled to 20 by Vambrace) -> (10 + 20) = 30 Block vs 28 incoming -> 0 unblocked
        defend_vamb_on = _make_card("DEFEND_FOOL", "Defend", ctype="Skill", cost=1, desc="Gain 10 Block.", idx=1, target_type="Self")
        defend = _make_card("DEFEND_FOOL", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self")
        enemy_28 = _make_enemy("E28", "Brute", hp=80, max_hp=80, dmg=28)
        adv_vamb_on = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy_28]},
            "player": {
                "character": "The Fool", "hp": 60, "max_hp": 80, "block": 0, "energy": 2,
                "relics": [{"id": "VAMBRACE", "name": "Vambrace", "active": True}],
                "hand": [bounce, defend_vamb_on],
            },
        })
        seq_vamb_on = [s["card_id"] for s in adv_vamb_on["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(seq_vamb_on, ["BOUNCE", "DEFEND_FOOL"])
        self.assertEqual(adv_vamb_on["est_unblocked"], 0)

        # Inactive Vambrace (active: False) does NOT double -> 15 Block vs 28 incoming -> 13 unblocked
        adv_vamb_off = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [enemy_28]},
            "player": {
                "character": "The Fool", "hp": 60, "max_hp": 80, "block": 0, "energy": 2,
                "relics": [{"id": "VAMBRACE", "name": "Vambrace", "active": False}],
                "hand": [bounce, defend],
            },
        })
        self.assertEqual(adv_vamb_off["est_unblocked"], 13)

        # F48 R8: Stretch 13 is consumed after Cho Ready+ (25 Block), so Defend only gives 6 -> est_unblocked == 14 vs 45
        cho_ready_p = _make_card(
            "CHO_READY", "Cho Ready+", ctype="Skill", cost=1,
            desc="Gain 12 Block. (Gain 25 Block)\nGain 5 Aim.",
            idx=0, target_type="Self", is_upgraded=True,
        )
        defend_st = _make_card(
            "DEFEND_FOOL", "Defend", ctype="Skill", cost=1,
            desc="Gain 6 Block. (Gain 19 Block)",
            idx=1, target_type="Self",
        )
        enemy_45 = _make_enemy("TEST_SUBJECT_0", "Test Subject", hp=200, max_hp=300, dmg=45)
        adv_f48 = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 8, "is_play_phase": True, "enemies": [enemy_45]},
            "player": {
                "character": "The Fool", "hp": 50, "max_hp": 80, "block": 0, "energy": 2,
                "statuses": [{"id": "STRETCH_POWER", "name": "Stretch", "amount": 13}],
                "hand": [cho_ready_p, defend_st],
            },
        })
        self.assertEqual(adv_f48["est_unblocked"], 14)

        # Cho Ki preserves existing Stretch and adds +8 Stretch for Defend (6 + 8 + 5 = 19 Block vs 19 dmg)
        cho_ki_2 = _make_card(
            "CHO_KI", "Cho Ki", ctype="Skill", cost=1,
            desc="Gain 6 Block. Gain 8 Stretch. Stretch is not consumed by this card.",
            idx=0, target_type="Self",
        )
        enemy_19 = _make_enemy("E19", "Sentinel", hp=90, max_hp=90, dmg=19)
        adv_ck = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy_19]},
            "player": {
                "character": "The Fool", "hp": 60, "max_hp": 80, "block": 0, "energy": 2,
                "hand": [cho_ki_2, defend],
            },
        })
        seq_ck = [s["card_id"] for s in adv_ck["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(seq_ck, ["CHO_KI", "DEFEND_FOOL"])
        self.assertEqual(adv_ck["est_unblocked"], 0)

        # F46 R7: 0 Arrows + IMPALED: 1 + Foolish Shot in discard -> Strike precedes Arrow Stab
        arrow_stab = _make_card(
            "ARROW_STAB", "Arrow Stab", cost=1,
            desc="Deal 6 damage. If you have an Arrow, put a Shot card from your Discard Pile into your Hand.",
            idx=0,
        )
        strike = _make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=1)
        foolish_shot = _make_card(
            "FOOLISH_SHOT", "Foolish Shot", cost=1,
            desc="Shoot an Arrow to deal 12 damage.", idx=0,
        )
        mecha = _make_enemy(
            "MECHA_KNIGHT_0", "Mecha Knight", hp=80, max_hp=120, dmg=0,
            statuses=[{"id": "IMPALED_POWER", "name": "Impaled", "amount": 1}],
        )
        adv_as = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 7, "is_play_phase": True, "enemies": [mecha]},
            "player": {
                "character": "The Fool", "hp": 60, "max_hp": 80, "block": 0, "energy": 3, "arrows": 0,
                "hand": [arrow_stab, strike],
                "discard_pile": [foolish_shot],
            },
        })
        seq_as = [s["card_id"] for s in adv_as["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(seq_as[:2], ["STRIKE_FOOL", "ARROW_STAB"])

    # ------------------------------------------------------------------
    # #3: Flutter 50% attack reduction + turn_planner NEW_CARD_INFO guards
    # ------------------------------------------------------------------
    def test_3_flutter_damage_stun_and_turn_planner_no_false_new_info(self):
        for sid in ("FLUTTER", "BACK_ATTACK_LEFT", "BACK_ATTACK_RIGHT", "CRAB_RAGE"):
            self.assertIn(sid, monster_engine.KNOWN_ENEMY_STATUS_IDS)

        # F19 R3: Thieving Hopper 6 HP with Flutter -> Steady Cadence (10) deals 5 -> not lethal
        hopper = _make_enemy(
            "THIEVING_HOPPER_0", "Thieving Hopper", hp=6, max_hp=70, dmg=14,
            statuses=[{"id": "FLUTTER_POWER", "name": "Flutter", "amount": 1}],
        )
        steady_0 = _make_card(
            "STEADY_CADENCE", "Steady Cadence", cost=1,
            desc="Deal 10 damage. Draw 1 card for each Melody you have. (Draw 0 cards)",
            idx=0,
        )
        self.assertEqual(
            estimate_card_damage(steady_0, current_energy=1, enemy=hopper, player={"character": "The Fool"}),
            5,
        )
        adv_hopper = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [hopper]},
            "player": {
                "character": "The Fool", "hp": 50, "max_hp": 77, "block": 0, "energy": 1,
                "melodies_this_turn": 0, "melodies_played_this_turn": [],
                "hand": [steady_0],
            },
        })
        self.assertFalse(adv_hopper["has_guaranteed_lethal"])

        # Hitting Flutter: 1 enemy with an Attack decrements Flutter to 0 and stuns threat -> 0 unblocked
        hopper_15 = _make_enemy(
            "THIEVING_HOPPER_0", "Thieving Hopper", hp=15, max_hp=70, dmg=14,
            statuses=[{"id": "FLUTTER_POWER", "name": "Flutter", "amount": 1}],
        )
        strike = _make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=0)
        adv_stun = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [hopper_15]},
            "player": {"character": "The Fool", "hp": 50, "max_hp": 77, "block": 0, "energy": 1, "hand": [strike]},
        })
        self.assertEqual(adv_stun["est_unblocked"], 0)

        # TurnPlanner NEW_CARD_INFO guards:
        # (a) Steady Cadence (Draw 0 cards) / melodies_this_turn == 0 -> no NEW_CARD_INFO
        cache_a = SessionCache(self.cache_path + ".a")
        st_a1 = {
            "state_type": "monster",
            "run": {"act": 2, "floor": 19, "seed": "V28_SC0"},
            "battle": {"round": 3, "is_play_phase": True, "enemies": [_make_enemy("E1", "Louse Progenitor", hp=30, max_hp=30, dmg=0)]},
            "player": {
                "character": "The Fool", "hp": 50, "max_hp": 77, "block": 0, "energy": 2,
                "melodies_this_turn": 0, "melodies_played_this_turn": [],
                "draw_pile": [strike],
                "hand": [steady_0, _make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=1)],
            },
        }
        cache_a.set_combat_decision(
            "combat_turn_plan", "active",
            {"source": "agent", "steps": [
                {"action": "play_card", "card_id": "STEADY_CADENCE", "target_id": "E1"},
                {"action": "play_card", "card_id": "STRIKE_FOOL", "target_id": "E1"},
                {"action": "end_turn", "force": False},
            ]},
        )
        posted_a = []
        execute_turn_plan_step(st_a1, api_post_fn=lambda p: (posted_a.append(p), {"status": "ok"})[1], session_cache=cache_a, combat_mode="smart")
        st_a2 = {**st_a1, "player": {**st_a1["player"], "hand": [_make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=0)]}}
        res_a2 = execute_turn_plan_step(st_a2, api_post_fn=lambda p: (posted_a.append(p), {"status": "ok"})[1], session_cache=cache_a, combat_mode="smart")
        self.assertEqual(res_a2, {"kind": "STEP"})
        self.assertEqual(posted_a[-1]["action"], "play_card")

        # (b) Empty draw_pile + discard_pile suppresses NEW_CARD_INFO
        cache_b = SessionCache(self.cache_path + ".b")
        pommel = _make_card("POMMEL_STRIKE", "Pommel Strike", cost=1, desc="Deal 9 damage. Draw 1 card.", idx=0)
        st_b1 = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 3, "seed": "V28_EMPTY_PILES"},
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("E1", "Louse Progenitor", hp=30, max_hp=30, dmg=0)]},
            "player": {
                "character": "Ironclad", "hp": 70, "max_hp": 80, "block": 0, "energy": 2,
                "draw_pile": [], "discard_pile": [],
                "hand": [pommel, _make_card("STRIKE_IRONCLAD", "Strike", cost=1, desc="Deal 6 damage.", idx=1)],
            },
        }
        cache_b.set_combat_decision(
            "combat_turn_plan", "active",
            {"source": "agent", "steps": [
                {"action": "play_card", "card_id": "POMMEL_STRIKE", "target_id": "E1"},
                {"action": "play_card", "card_id": "STRIKE_IRONCLAD", "target_id": "E1"},
                {"action": "end_turn", "force": False},
            ]},
        )
        posted_b = []
        execute_turn_plan_step(st_b1, api_post_fn=lambda p: (posted_b.append(p), {"status": "ok"})[1], session_cache=cache_b, combat_mode="smart")
        st_b2 = {**st_b1, "player": {**st_b1["player"], "hand": [_make_card("STRIKE_IRONCLAD", "Strike", cost=1, desc="Deal 6 damage.", idx=0)]}}
        res_b2 = execute_turn_plan_step(st_b2, api_post_fn=lambda p: (posted_b.append(p), {"status": "ok"})[1], session_cache=cache_b, combat_mode="smart")
        self.assertEqual(res_b2, {"kind": "STEP"})

        # (c) Full hand (len >= 11, or >= 10 when returning self) suppresses NEW_CARD_INFO
        cache_c = SessionCache(self.cache_path + ".c")
        full_hand = [pommel] + [_make_card("STRIKE_IRONCLAD", "Strike", cost=1, desc="Deal 6 damage.", idx=i) for i in range(1, 11)]
        st_c1 = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 4, "seed": "V28_FULL_HAND"},
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("E1", "Louse Progenitor", hp=30, max_hp=30, dmg=0)]},
            "player": {
                "character": "Ironclad", "hp": 70, "max_hp": 80, "block": 0, "energy": 2,
                "draw_pile": [_make_card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", target_type="Self")],
                "hand": full_hand,
            },
        }
        cache_c.set_combat_decision(
            "combat_turn_plan", "active",
            {"source": "agent", "steps": [
                {"action": "play_card", "card_id": "POMMEL_STRIKE", "target_id": "E1"},
                {"action": "play_card", "card_id": "STRIKE_IRONCLAD", "target_id": "E1"},
                {"action": "end_turn", "force": False},
            ]},
        )
        posted_c = []
        execute_turn_plan_step(st_c1, api_post_fn=lambda p: (posted_c.append(p), {"status": "ok"})[1], session_cache=cache_c, combat_mode="smart")
        st_c2 = {**st_c1, "player": {**st_c1["player"], "hand": full_hand[1:]}}
        res_c2 = execute_turn_plan_step(st_c2, api_post_fn=lambda p: (posted_c.append(p), {"status": "ok"})[1], session_cache=cache_c, combat_mode="smart")
        self.assertEqual(res_c2, {"kind": "STEP"})

        # (d) Arrow Stab with 0 post-attack arrows or empty Shot discard suppresses NEW_CARD_INFO
        cache_d = SessionCache(self.cache_path + ".d")
        arrow_stab = _make_card(
            "ARROW_STAB", "Arrow Stab", cost=1,
            desc="Deal 6 damage. Dislodge an Arrow to return a Shot card from your Discard Pile to your Hand.",
            idx=0,
        )
        st_d1 = {
            "state_type": "monster",
            "run": {"act": 2, "floor": 22, "seed": "V28_ARROW_STAB_0"},
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("E1", "Louse Progenitor", hp=30, max_hp=30, dmg=0)]},
            "player": {
                "character": "The Fool", "hp": 60, "max_hp": 77, "block": 0, "energy": 2, "arrows": 0,
                "discard_pile": [],
                "hand": [arrow_stab, _make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=1)],
            },
        }
        cache_d.set_combat_decision(
            "combat_turn_plan", "active",
            {"source": "agent", "steps": [
                {"action": "play_card", "card_id": "ARROW_STAB", "target_id": "E1"},
                {"action": "play_card", "card_id": "STRIKE_FOOL", "target_id": "E1"},
                {"action": "end_turn", "force": False},
            ]},
        )
        posted_d = []
        execute_turn_plan_step(st_d1, api_post_fn=lambda p: (posted_d.append(p), {"status": "ok"})[1], session_cache=cache_d, combat_mode="smart")
        st_d2 = {**st_d1, "player": {**st_d1["player"], "hand": [_make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=0)]}}
        res_d2 = execute_turn_plan_step(st_d2, api_post_fn=lambda p: (posted_d.append(p), {"status": "ok"})[1], session_cache=cache_d, combat_mode="smart")
        self.assertEqual(res_d2, {"kind": "STEP"})

    # ------------------------------------------------------------------
    # #4: Drowning Beacon (Climb / Fresnel Lens vs Bottle)
    # ------------------------------------------------------------------
    def test_4_drowning_beacon_prefers_climb_fresnel_lens(self):
        beacon_state = {
            "state_type": "event",
            "event": {
                "id": "DROWNING_BEACON",
                "title": "Drowning Beacon",
                "options": [
                    {
                        "index": 0,
                        "title": "Bottle",
                        "description": "Obtain Glowwater Potion.",
                        "is_locked": False,
                    },
                    {
                        "index": 1,
                        "title": "Climb",
                        "description": "Lose 13 Max HP. Obtain Fresnel Lens.",
                        "is_locked": False,
                    },
                ],
            },
            "player": {
                "character": "The Fool",
                "hp": 70,
                "max_hp": 77,
                "gold": 99,
                "deck": [
                    {"id": "STRIKE_FOOL", "name": "Strike", "type": "Attack"},
                    {"id": "DEFEND_FOOL", "name": "Defend", "type": "Skill", "description": "Gain 5 Block."},
                ],
                "relics": [],
                "potions": [],
            },
            "run": {"act": 1, "floor": 3},
        }
        yield_res = handle_event(beacon_state, yield_for_agent=True)
        self.assertEqual(yield_res["yield_type"], "OUT_OF_COMBAT_DECISION")
        self.assertIn("Fresnel Lens", yield_res.get("event_advisory", ""))

        posted = []
        handle_event(beacon_state, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1], yield_for_agent=False)
        self.assertEqual(posted, [{"action": "choose_event_option", "index": 1}])

    # ------------------------------------------------------------------
    # #5: Gambler's Brew / Gambling Chip multi-select hand_select
    # ------------------------------------------------------------------
    def test_5_multi_select_hand_select_descending_and_heuristic_batch(self):
        cards = [
            _make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=0),
            _make_card("WAH_SYMPHONY", "Wah Symphony+", cost=2, desc="Deal 72 damage to ALL enemies.", idx=1, is_upgraded=True),
            _make_card("FOOLISH_SHOT", "Foolish Shot", cost=1, desc="Shoot an Arrow to deal 12 damage.", idx=2),
            _make_card("DAZED", "Dazed", ctype="Status", cost=-1, desc="Unplayable. Ethereal.", idx=3, can_play=False),
        ]

        # 5a. can_confirm=True with only 1 selected card when max_select=999999999 does NOT prematurely confirm
        state_partial = {
            "state_type": "hand_select",
            "battle": {"round": 1, "enemies": [_make_enemy("E1", "Louse Progenitor", hp=40, max_hp=40, dmg=0)]},
            "player": {"character": "The Fool", "hp": 70, "max_hp": 77, "energy": 3, "arrows": 0, "hand": cards},
            "hand_select": {
                "prompt": "Select any number of cards to replace.",
                "mode": "simple",
                "min_select": 0,
                "max_select": 999999999,
                "selected_cards": [cards[3]],
                "can_confirm": True,
                "cards": cards[:3],
            },
        }
        y_partial = handle_hand_select(state_partial, yield_for_agent=True, session_cache=SessionCache(self.cache_path + ".p"))
        self.assertEqual(y_partial["yield_type"], "COMBAT_HAND_SELECT_DECISION")
        self.assertTrue(y_partial["is_multi_select"])
        self.assertEqual(y_partial["min_select"], 0)
        self.assertEqual(y_partial["max_select"], 999999999)

        # 5b. Injected multi-select submits descending card_index order then confirms
        state_multi = {
            "state_type": "hand_select",
            "battle": {"round": 1, "enemies": [_make_enemy("E1", "Louse Progenitor", hp=40, max_hp=40, dmg=0)]},
            "player": {"character": "The Fool", "hp": 70, "max_hp": 77, "energy": 3, "arrows": 0, "hand": cards},
            "hand_select": {
                "prompt": "Select any number of cards to discard.",
                "mode": "simple",
                "min_select": 0,
                "max_select": 999999999,
                "selected_cards": [],
                "can_confirm": True,
                "cards": cards,
            },
        }
        cache_inj = SessionCache(self.cache_path + ".inj")
        cache_inj.set_combat_decision("combat_hand_select", "active", {"indices": [0, 2, 3]})
        posted_inj = []
        handle_hand_select(
            state_multi,
            api_post_fn=lambda p: (posted_inj.append(p), {"status": "ok"})[1],
            yield_for_agent=True,
            session_cache=cache_inj,
        )
        self.assertEqual(
            posted_inj,
            [
                {"action": "combat_select_card", "card_index": 3},
                {"action": "combat_select_card", "card_index": 2},
                {"action": "combat_select_card", "card_index": 0},
                {"action": "combat_confirm_selection"},
            ],
        )

        # 5c. Empty indices: [] confirms immediately with 0 cards selected
        cache_empty = SessionCache(self.cache_path + ".empty")
        cache_empty.set_combat_decision("combat_hand_select", "active", {"indices": []})
        posted_empty = []
        handle_hand_select(
            state_multi,
            api_post_fn=lambda p: (posted_empty.append(p), {"status": "ok"})[1],
            yield_for_agent=True,
            session_cache=cache_empty,
        )
        self.assertEqual(posted_empty, [{"action": "combat_confirm_selection"}])

        # 5d. Heuristic multi-discard picks all junk/Strike/0-ammo Shot cards in descending order, keeping Wah Symphony+
        posted_heur = []
        handle_hand_select(
            state_multi,
            api_post_fn=lambda p: (posted_heur.append(p), {"status": "ok"})[1],
            yield_for_agent=False,
        )
        self.assertEqual(
            posted_heur,
            [
                {"action": "combat_select_card", "card_index": 3},
                {"action": "combat_select_card", "card_index": 2},
                {"action": "combat_select_card", "card_index": 0},
                {"action": "combat_confirm_selection"},
            ],
        )

    # ------------------------------------------------------------------
    # #6: Kaiser Crab Surrounded / Back Attack facing & AoE & Weak & death
    # ------------------------------------------------------------------
    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_6_kaiser_crab_surrounded_facing_aoe_weak_and_ally_death(self):
        crusher = _make_enemy(
            "CRUSHER_0", "Crusher", hp=100, max_hp=120, dmg=0,
            statuses=[{"id": "BACK_ATTACK_LEFT", "name": "Back Attack", "amount": 1}],
        )
        rocket = _make_enemy(
            "ROCKET_0", "Rocket", hp=100, max_hp=120, dmg=36,
            statuses=[{"id": "BACK_ATTACK_RIGHT", "name": "Back Attack", "amount": 1}],
        )
        # Single-target Strike on ROCKET_0 flips facing left -> right, cutting 36 -> 24; with Weak -> 18
        strike = _make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=0)
        weak_skill = _make_card(
            "NEUTRALIZE_LIKE", "Disorient", ctype="Skill", cost=0,
            desc="Apply 2 Weak.", idx=1, target_type="AnyEnemy",
        )
        adv_flip = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [crusher, rocket]},
            "player": {
                "character": "The Fool", "hp": 60, "max_hp": 80, "block": 0, "energy": 1,
                "facing": "left",
                "statuses": [{"id": "SURROUNDED_POWER", "name": "Surrounded", "amount": 1, "facing": "left"}],
                "hand": [strike, weak_skill],
            },
        })
        self.assertEqual(adv_flip["est_unblocked"], 18)
        played_flip = [s for s in adv_flip["recommended_sequence"] if s["action"] == "play_card"]
        self.assertTrue(all(s["target_id"] == "ROCKET_0" for s in played_flip))

        # AoE card does NOT flip facing away from left -> Rocket stays at 36
        aoe_skill = _make_card(
            "SWEEPING_GAZE", "Sweeping Gaze", ctype="Skill", cost=1,
            desc="Deal 5 damage to ALL enemies.", idx=0, target_type="AllEnemies",
        )
        adv_aoe = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [crusher, rocket]},
            "player": {
                "character": "The Fool", "hp": 60, "max_hp": 80, "block": 0, "energy": 1,
                "facing": "left",
                "statuses": [{"id": "SURROUNDED_POWER", "name": "Surrounded", "amount": 1, "facing": "left"}],
                "hand": [aoe_skill],
            },
        })
        self.assertEqual(adv_aoe["est_unblocked"], 36)

        # Killing Crusher (4 HP) causes Rocket to lose back-attack 1.5x (36 -> 24)
        crusher_low = _make_enemy(
            "CRUSHER_0", "Crusher", hp=4, max_hp=120, dmg=0,
            statuses=[{"id": "BACK_ATTACK_LEFT", "name": "Back Attack", "amount": 1}],
        )
        adv_death = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 5, "is_play_phase": True, "enemies": [crusher_low, rocket]},
            "player": {
                "character": "The Fool", "hp": 60, "max_hp": 80, "block": 0, "energy": 1,
                "facing": "left",
                "statuses": [{"id": "SURROUNDED_POWER", "name": "Surrounded", "amount": 1, "facing": "left"}],
                "hand": [strike],
            },
        })
        seq_death = [s for s in adv_death["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(seq_death[0]["target_id"], "CRUSHER_0")
        self.assertEqual(adv_death["est_unblocked"], 24)

    # ------------------------------------------------------------------
    # #7: Pseudo-lethal fixes: CrabRage+ViolentChord, MelodicShot, WahSymphony
    # ------------------------------------------------------------------
    def test_7_pseudo_lethal_crab_rage_melodic_shot_and_wah_symphony(self):
        # F33 R13: ViolentChord 9 + Crusher (4 HP) + Rocket (24 HP, CrabRage) -> NOT lethal!
        crusher = _make_enemy("CRUSHER_0", "Crusher", hp=4, max_hp=120, dmg=0)
        rocket = _make_enemy(
            "ROCKET_0", "Rocket", hp=24, max_hp=120, dmg=18,
            statuses=[{"id": "CRAB_RAGE", "name": "Crab Rage", "amount": 1}],
        )
        wah_touch = _make_card("WAH_TOUCH", "Wah Touch", cost=1, desc="Deal 10 damage.", idx=0)
        player_vc = {
            "character": "The Fool", "hp": 45, "max_hp": 77, "block": 0, "energy": 1,
            "melodies_this_turn": 0, "melodies_played_this_turn": [],
            "statuses": [{"id": "VIOLENT_CHORD_POWER", "name": "Violent Chord", "amount": 9}],
            "hand": [wah_touch],
        }
        adv_vc = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 13, "is_play_phase": True, "enemies": [crusher, rocket]},
            "player": player_vc,
        })
        self.assertFalse(adv_vc["has_guaranteed_lethal"])
        self.assertEqual(adv_vc["est_unblocked"], 24)
        rocket_18 = _make_enemy(
            "ROCKET_0", "Rocket", hp=18, max_hp=120, dmg=18,
            statuses=[{"id": "CRAB_RAGE", "name": "Crab Rage", "amount": 1}],
        )
        is_l_k, _, _, _, _ = solve_lethal_knapsack(
            [wah_touch], 1, 0, rocket_18, alive_enemy_count=2, alive_enemies=[crusher, rocket_18], player=player_vc
        )
        self.assertFalse(is_l_k)

        # F48 R10: Melodic Shot (Hits 4 times) with 3 melodies already played -> cap new_melodies_cnt at 0
        boss_173 = _make_enemy(
            "TEST_SUBJECT_0", "Test Subject", hp=173, max_hp=300, dmg=0,
            statuses=[{"id": "VULNERABLE_POWER", "name": "Vulnerable", "amount": 1}],
        )
        ki_whip = _make_card("KI_WHIP", "Ki Whip", cost=1, desc="Deal 11 damage.", idx=0)
        melodic_shot = _make_card(
            "MELODIC_SHOT", "Melodic Shot", cost=2,
            desc="Shoot an Arrow to deal 22 damage. Hits 1 additional time for each Melody you have. (Hits 4 times)",
            idx=1,
        )
        adv_ms = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 10, "is_play_phase": True, "enemies": [boss_173]},
            "player": {
                "character": "The Fool", "hp": 50, "max_hp": 80, "block": 0, "energy": 3, "arrows": 1,
                "melodies_this_turn": 3, "melodies_played_this_turn": ["WAH", "CHO", "KI"],
                "hand": [ki_whip, melodic_shot],
            },
        })
        self.assertFalse(adv_ms["has_guaranteed_lethal"])

        # Uncertain melody bonus guard: melodies_this_turn=1 without melodies_played_this_turn must not certify lethal
        melodic_2 = _make_card(
            "MELODIC_SHOT", "Melodic Shot", cost=1,
            desc="Shoot an Arrow to deal 10 damage. Hits 1 additional time for each Melody you have. (Hits 2 times)",
            idx=1,
        )
        boss_36 = _make_enemy("E36", "Test Subject", hp=36, max_hp=300, dmg=0)
        adv_unc = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 10, "is_play_phase": True, "enemies": [boss_36]},
            "player": {
                "character": "The Fool", "hp": 50, "max_hp": 80, "block": 0, "energy": 2, "arrows": 1,
                "melodies_this_turn": 1,
                "hand": [ki_whip, melodic_2],
            },
        })
        self.assertFalse(adv_unc["has_guaranteed_lethal"])

        # Explicit melodies_played_this_turn=['WAH'] counts accurately and Steady Cadence draws 2 after Cho
        steady_c = _make_card(
            "STEADY_CADENCE", "Steady Cadence", cost=1,
            desc="Deal 10 damage. Draw 1 card for each Melody you have. (Draw 1 card)",
            idx=1,
        )
        cho_card = _make_card("CHO_WHIP", "Cho Whip", cost=0, desc="Deal 3 damage.", idx=0)
        adv_mel = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [_make_enemy("E50", "Knight", hp=50, max_hp=50, dmg=0)]},
            "player": {
                "character": "The Fool", "hp": 60, "max_hp": 80, "block": 0, "energy": 2,
                "melodies_this_turn": 1, "melodies_played_this_turn": ["WAH"],
                "hand": [cho_card, steady_c],
            },
        })
        self.assertEqual(
            [s["card_id"] for s in adv_mel["recommended_sequence"] if s["action"] == "play_card"],
            ["CHO_WHIP", "STEADY_CADENCE"],
        )

        # F43 R1: Wah Symphony+ (Deals 80 damage) against 101 / 93 / 82 HP knights -> NOT lethal!
        knights = [
            _make_enemy("SPECTRAL_KNIGHT_0", "Spectral Knight", hp=101, max_hp=101, dmg=10),
            _make_enemy("MAGI_KNIGHT_0", "Magi Knight", hp=93, max_hp=93, dmg=10),
            _make_enemy("FLAIL_KNIGHT_0", "Flail Knight", hp=82, max_hp=82, dmg=10),
        ]
        wah_symp = _make_card(
            "WAH_SYMPHONY", "Wah Symphony+", cost=2,
            desc="Deal 72 damage to ALL enemies. (Deals 80 damage)",
            idx=0, target_type="AllEnemies", is_upgraded=True,
        )
        self.assertEqual(estimate_card_damage(wah_symp, current_energy=2, enemy=knights[0], player={"character": "The Fool"}), 80)
        adv_knights = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 1, "is_play_phase": True, "enemies": knights},
            "player": {
                "character": "The Fool", "hp": 65, "max_hp": 77, "block": 0, "energy": 2,
                "hand": [wah_symp],
            },
        })
        self.assertFalse(adv_knights["has_guaranteed_lethal"])


if __name__ == "__main__":
    unittest.main()

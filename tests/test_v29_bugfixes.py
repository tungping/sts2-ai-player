import io
import os
import tempfile
import unittest
from unittest.mock import patch

import sts2_auto.state as state_mod
from sts2_auto.core.combat_engine import (
    _estimate_stretch_gain,
    beam_search_best_turn_action,
    build_combat_advisor,
    estimate_card_block,
    extract_card_self_take_damage,
    handle_combat,
)
from sts2_auto.core.draft_engine import evaluate_retain_target
from sts2_auto.core.route_shop_engine import handle_rest_site
from sts2_auto.core.session_cache import SessionCache, compute_combat_state_bucket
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
    keywords=None,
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
    if keywords is not None:
        c["keywords"] = list(keywords)
    return c


def _make_enemy(eid="e1", name="Enemy", hp=50, max_hp=50, block=0, dmg=0, hits=1, statuses=None, intents=None):
    if intents is None:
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
        "intents": list(intents),
        "statuses": list(statuses or []),
    }


class TestV29Bugfixes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        reset_run_history()
        set_log_options(stream=io.StringIO(), write_files=False)
        self.sleep_patcher = patch("time.sleep", return_value=None)
        self.sleep_patcher.start()

    def tearDown(self):
        self.sleep_patcher.stop()
        set_log_options(stream=None, write_files=False)
        self.tmpdir.cleanup()

    def test_1_blossom_shot_stretch_sequencing(self):
        blossom = _make_card(
            "BLOSSOM_SHOT",
            "Blossom Shot",
            ctype="Attack",
            cost=1,
            desc="Shoot an Arrow to deal 14 damage and gain Stretch equal to the damage dealt.",
            idx=0,
        )
        self.assertEqual(_estimate_stretch_gain(blossom), 0)
        self.assertEqual(_estimate_stretch_gain(blossom, dmg_dealt=14), 14)

        defend = _make_card("DEFEND_FOOL", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self")
        enemy = _make_enemy("SOUL_FYSH_0", "Soul Fysh", hp=80, max_hp=80, dmg=16)
        state = {
            "state_type": "boss",
            "battle": {"round": 2, "enemies": [enemy]},
            "player": {
                "character": "The Fool",
                "hp": 45,
                "max_hp": 77,
                "block": 0,
                "energy": 2,
                "arrows": 1,
                "hand": [defend, blossom],
                "statuses": [],
                "relics": [],
            },
        }
        adv = build_combat_advisor(state)
        seq_ids = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(seq_ids[:2], ["BLOSSOM_SHOT", "DEFEND_FOOL"])
        self.assertEqual(adv["est_unblocked"], 0)

    def test_2_cho_limbs_dual_block_discount_and_motif_steady_cadence(self):
        cho_limbs = _make_card(
            "CHO_LIMBS",
            "Cho Limbs",
            ctype="Skill",
            cost=2,
            desc="Gain 5 Block twice. Costs 2 less if you have a Wah or Ki.",
            idx=0,
            target_type="Self",
        )
        self.assertEqual(estimate_card_block(cho_limbs), 10)
        cho_limbs_baked = _make_card(
            "CHO_LIMBS",
            "Cho Limbs",
            ctype="Skill",
            cost=0,
            desc="(Gain 16 Block) twice. Costs 2 less if you have a Wah or Ki.",
            idx=0,
            target_type="Self",
        )
        self.assertEqual(estimate_card_block(cho_limbs_baked), 32)

        # Beam search: 1 energy, Bounce (1e -> +10 Stretch) + Wah Cho (0e -> Wah) + Cho Limbs (2e -> 0e after Wah)
        bounce = _make_card(
            "BOUNCE",
            "Bounce",
            ctype="Skill",
            cost=1,
            desc="Gain 10 Stretch. Next turn, return this card to your hand.",
            idx=1,
            target_type="Self",
        )
        wah_cho = _make_card("WAH_CHO", "Wah Cho", ctype="Attack", cost=0, desc="Deal 3 damage. Gain Wah and Cho.", idx=2)
        enemy = _make_enemy("E1", "Enemy", hp=50, dmg=30)
        player = {
            "character": "The Fool",
            "hp": 50,
            "max_hp": 77,
            "block": 0,
            "energy": 1,
            "hand": [cho_limbs, bounce, wah_cho],
            "statuses": [],
            "melodies_played_this_turn": [],
            "melodies_this_turn": 0,
        }
        _, _, _, trace, unblk = beam_search_best_turn_action(
            hand=player["hand"],
            energy=1,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"E1": 30},
            enemy_priority_fn=lambda e: 100,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertEqual(unblk, 0)
        self.assertIn("Cho Limbs", " | ".join(trace))
        self.assertLess(trace.index("Bounce"), trace.index("Cho Limbs"))
        self.assertLess(trace.index("Wah Cho->Enemy"), trace.index("Cho Limbs"))

        # MOTIF active + WAH_CHO (0e) + STEADY_CADENCE (1e) -> WAH_CHO first so Steady Cadence draws 2!
        steady = _make_card(
            "STEADY_CADENCE",
            "Steady Cadence",
            ctype="Attack",
            cost=1,
            desc="Deal 10 damage. Draw 1 card for each Melody you have. (Draw 0 cards)",
            idx=1,
        )
        wah_cho_0 = _make_card("WAH_CHO", "Wah Cho", ctype="Attack", cost=0, desc="Deal 3 damage.", idx=0)
        player_motif = {
            "character": "The Fool",
            "hp": 60,
            "max_hp": 77,
            "block": 0,
            "energy": 1,
            "hand": [steady, wah_cho_0],
            "statuses": [{"id": "MOTIF_POWER", "name": "Motif", "amount": 1}],
            "melodies_played_this_turn": [],
            "melodies_this_turn": 0,
        }
        best_c, _, _, m_trace, _ = beam_search_best_turn_action(
            hand=player_motif["hand"],
            energy=1,
            stars=0,
            player=player_motif,
            alive_enemies=[_make_enemy("E1", "Enemy", hp=50, dmg=0)],
            enemy_threats={"E1": 0},
            enemy_priority_fn=lambda e: 100,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNotNone(best_c)
        self.assertEqual(best_c["id"], "WAH_CHO")
        self.assertEqual([t.split("->")[0] for t in m_trace], ["Wah Cho", "Steady Cadence"])

    def test_3_status_card_intent_beckon_cleansing_and_intangible_shot(self):
        # 3a. StatusCard intent label="2" must NOT be parsed as incoming damage
        fysh_status = _make_enemy(
            "SOUL_FYSH_0",
            "Soul Fysh",
            hp=90,
            max_hp=120,
            intents=[{"type": "StatusCard", "label": "2"}],
        )
        defend = _make_card("DEFEND_FOOL", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self")
        st_state = {
            "state_type": "boss",
            "battle": {"round": 6, "enemies": [fysh_status]},
            "player": {"character": "The Fool", "hp": 50, "max_hp": 77, "block": 0, "energy": 3, "hand": [defend]},
        }
        adv = build_combat_advisor(st_state)
        self.assertEqual(adv["incoming_damage"], 0)
        self.assertEqual(adv["est_unblocked"], 0)
        self.assertEqual([s["action"] for s in adv["recommended_sequence"]], ["end_turn"])
        self.assertIn("THREAT_SAFE", compute_combat_state_bucket(st_state["player"], [fysh_status]))
        # Retain target shouldn't think we are taking 2 unblocked damage (safe state gives +28 over attacking state)
        safe_state = {
            "state_type": "boss",
            "battle": {"round": 6, "enemies": [_make_enemy("SOUL_FYSH_0", "Soul Fysh", hp=90, max_hp=120, intents=[])]},
            "player": {"character": "The Fool", "hp": 50, "max_hp": 77, "block": 0, "energy": 3, "hand": [defend]},
        }
        self.assertEqual(evaluate_retain_target(defend, state=st_state), evaluate_retain_target(defend, state=safe_state))
        self.assertGreater(evaluate_retain_target(defend, state=st_state), evaluate_retain_target(defend, state=None))

        # 3b. BECKON in hand ("At the end of your turn, if this is in your Hand, lose 6 HP."):
        # Beam search must play BECKON (1e, save 6 HP) instead of a 1e 8-dmg Strike when energy=1.
        beckon = _make_card(
            "BECKON",
            "Beckon",
            ctype="Status",
            cost=1,
            desc="At the end of your turn, if this is in your Hand, lose 6 HP.",
            idx=0,
            target_type="Self",
        )
        strike = _make_card("STRIKE_FOOL", "Strike", ctype="Attack", cost=1, desc="Deal 8 damage.", idx=1)
        adv_beckon = build_combat_advisor(
            {
                "state_type": "boss",
                "battle": {"round": 6, "enemies": [_make_enemy("SOUL_FYSH_0", "Soul Fysh", hp=80, dmg=0)]},
                "player": {"character": "The Fool", "hp": 40, "max_hp": 77, "block": 0, "energy": 1, "hand": [beckon, strike]},
            }
        )
        self.assertEqual(adv_beckon["recommended_sequence"][0].get("card_id"), "BECKON")
        self.assertEqual(adv_beckon["est_unblocked"], 0)

        # TurnPlanner must NOT intercept BECKON as fatal self-harm when HP <= 6
        cache = SessionCache(cache_path=os.path.join(self.tmpdir.name, "tp_beckon.json"))
        cache.set_combat_decision(
            "combat_turn_plan",
            "active",
            {"steps": [{"action": "play_card", "card_id": "BECKON", "index": 0}, {"action": "end_turn"}], "source": "agent", "round": 6},
        )
        posted = []
        tp_res = execute_turn_plan_step(
            {
                "state_type": "boss",
                "run": {"act": 1, "floor": 17},
                "battle": {"round": 6, "is_play_phase": True, "enemies": [_make_enemy("SOUL_FYSH_0", "Soul Fysh", hp=80, dmg=0)]},
                "player": {"character": "The Fool", "hp": 5, "max_hp": 77, "block": 0, "energy": 1, "hand": [beckon]},
            },
            api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1],
            session_cache=cache,
            combat_mode="full_ai",
        )
        self.assertEqual(tp_res["kind"], "STEP")
        self.assertEqual(posted[0]["action"], "play_card")

        # 3c. INTANGIBLE target: do not waste Foolish Shot (1 dmg) + sole Arrow on surviving enemy
        foolish_shot = _make_card("FOOLISH_SHOT", "Foolish Shot", ctype="Attack", cost=0, desc="Shoot an Arrow to deal 9 damage.", idx=0)
        intangible_fysh = _make_enemy(
            "SOUL_FYSH_0",
            "Soul Fysh",
            hp=50,
            max_hp=120,
            dmg=0,
            statuses=[{"id": "INTANGIBLE_POWER", "name": "Intangible", "amount": 1}],
        )
        adv_int = build_combat_advisor(
            {
                "state_type": "boss",
                "battle": {"round": 5, "enemies": [intangible_fysh]},
                "player": {
                    "character": "The Fool",
                    "hp": 45,
                    "max_hp": 77,
                    "block": 0,
                    "energy": 0,
                    "arrows": 1,
                    "hand": [foolish_shot],
                },
            }
        )
        self.assertEqual([s["action"] for s in adv_int["recommended_sequence"]], ["end_turn"])

    def test_4_turn_planner_next_turn_draw_and_zero_energy_no_playable_suppression(self):
        # 4a. WAH_KI ("Next turn, gain [E] and draw 1 card.") must not trigger NEW_CARD_INFO
        cache = SessionCache(cache_path=os.path.join(self.tmpdir.name, "tp_wah_ki.json"))
        wah_ki = _make_card("WAH_KI", "Wah Ki", ctype="Attack", cost=1, desc="Deal 5 damage twice. Next turn, gain [E] and draw 1 card.", idx=0)
        strike = _make_card("STRIKE_FOOL", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1)
        state = {
            "state_type": "boss",
            "run": {"act": 1, "floor": 17},
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("SOUL_FYSH_0", "Soul Fysh", hp=120, dmg=0)]},
            "player": {
                "character": "The Fool",
                "hp": 60,
                "max_hp": 77,
                "block": 0,
                "energy": 2,
                "hand": [wah_ki, strike],
                "draw_pile": [_make_card("DEFEND_FOOL", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=9)],
                "discard_pile": [],
            },
        }
        cache.set_combat_decision(
            "combat_turn_plan",
            "active",
            {
                "steps": [
                    {"action": "play_card", "card_id": "WAH_KI", "target_id": "SOUL_FYSH_0"},
                    {"action": "play_card", "card_id": "STRIKE_FOOL", "target_id": "SOUL_FYSH_0"},
                    {"action": "end_turn"},
                ],
                "source": "agent",
                "round": 1,
            },
        )
        posted = []

        def fake_post(p):
            posted.append(dict(p))
            if p["action"] == "play_card":
                state["player"]["hand"].pop(0)
                for i, c in enumerate(state["player"]["hand"]):
                    c["index"] = i
                state["player"]["energy"] -= 1
            return {"status": "ok"}

        r1 = execute_turn_plan_step(state, api_post_fn=fake_post, session_cache=cache, combat_mode="full_ai")
        self.assertEqual(r1["kind"], "STEP")
        r2 = execute_turn_plan_step(state, api_post_fn=fake_post, session_cache=cache, combat_mode="full_ai")
        self.assertEqual(r2["kind"], "STEP")
        self.assertEqual(len(posted), 2)

        # 4b. After drawing a 1-cost unplayable card at energy=0 with only [end_turn] left, skip NEW_CARD_INFO
        cache2 = SessionCache(cache_path=os.path.join(self.tmpdir.name, "tp_zero_e.json"))
        steady = _make_card("STEADY_CADENCE", "Steady Cadence", ctype="Attack", cost=1, desc="Deal 10 damage. Draw 1 card.", idx=0)
        drawn_unplayable = _make_card("STRIKE_FOOL", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1, can_play=False)
        state2 = {
            "state_type": "elite",
            "run": {"act": 1, "floor": 15},
            "battle": {"round": 2, "is_play_phase": True, "enemies": [_make_enemy("E1", "Terror Eel", hp=80, dmg=0)]},
            "player": {
                "character": "The Fool",
                "hp": 50,
                "max_hp": 77,
                "block": 0,
                "energy": 1,
                "hand": [steady],
                "draw_pile": [drawn_unplayable],
                "discard_pile": [],
            },
        }
        cache2.set_combat_decision(
            "combat_turn_plan",
            "active",
            {
                "steps": [
                    {"action": "play_card", "card_id": "STEADY_CADENCE", "target_id": "E1"},
                    {"action": "end_turn"},
                ],
                "source": "agent",
                "round": 2,
            },
        )
        posted2 = []

        def fake_post2(p):
            posted2.append(dict(p))
            if p["action"] == "play_card":
                state2["player"]["hand"] = [state2["player"]["draw_pile"].pop(0)]
                state2["player"]["hand"][0]["index"] = 0
                state2["player"]["energy"] = 0
            return {"status": "ok"}

        s1 = execute_turn_plan_step(state2, api_post_fn=fake_post2, session_cache=cache2, combat_mode="full_ai")
        self.assertEqual(s1["kind"], "STEP")
        s2 = execute_turn_plan_step(state2, api_post_fn=fake_post2, session_cache=cache2, combat_mode="full_ai")
        self.assertEqual(s2["kind"], "STEP")
        self.assertEqual([p["action"] for p in posted2], ["play_card", "end_turn"])

    def test_5_campfire_start_of_combat_hp_relics_and_multi_act_boss_ahead(self):
        # 5a. Act 1 F16 with PANTOGRAPH: 34/77 -> +25 = 59/77 (76.6% >= 72%) -> Smiths instead of Resting
        state_mod.run_history["act"] = 1
        state_mod.run_history["floor"] = 16
        state_mod.run_history["next_node_is_boss"] = False
        state_panto = {
            "run": {"act": 1, "floor": 16},
            "player": {
                "character": "The Fool",
                "hp": 34,
                "max_hp": 77,
                "relics": [{"id": "PANTOGRAPH", "name": "Pantograph"}],
                "deck": [_make_card("STRIKE_FOOL", "Strike", idx=0, is_upgraded=False)],
            },
            "rest_site": {
                "can_proceed": False,
                "options": [
                    {"id": "HEAL", "name": "Rest", "is_enabled": True, "index": 0},
                    {"id": "SMITH", "name": "Smith", "is_enabled": True, "index": 1},
                ],
            },
        }
        y_panto = handle_rest_site(state_panto, yield_for_agent=True)
        self.assertTrue(y_panto["boss_ahead"])
        self.assertEqual(y_panto["estimated_combat_entry_hp"], 59)
        self.assertTrue(any("PANTOGRAPH" in note for note in y_panto["rest_relics"]))

        posted = []
        handle_rest_site(state_panto, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1], yield_for_agent=False)
        self.assertEqual(posted, [{"action": "choose_rest_option", "index": 1}])

        # 5b. Act 2 F32 (multi-act floor detection without next_node_is_boss) + ROYAL_POISON (-4 HP)
        state_mod.run_history["act"] = 2
        state_mod.run_history["floor"] = 32
        state_mod.run_history["next_node_is_boss"] = False
        state_rp = {
            "run": {"act": 2, "floor": 32},
            "player": {
                "character": "The Fool",
                "hp": 57,
                "max_hp": 77,
                "relics": [{"id": "ROYAL_POISON", "name": "Royal Poison"}],
                "deck": [_make_card("STRIKE_FOOL", "Strike", idx=0, is_upgraded=False)],
            },
            "rest_site": {
                "can_proceed": False,
                "options": [
                    {"id": "HEAL", "name": "Rest", "is_enabled": True, "index": 0},
                    {"id": "SMITH", "name": "Smith", "is_enabled": True, "index": 1},
                ],
            },
        }
        y_rp = handle_rest_site(state_rp, yield_for_agent=True)
        self.assertTrue(y_rp["boss_ahead"])
        self.assertEqual(y_rp["estimated_combat_entry_hp"], 53)  # 53/77 = 68.8% < 72% -> Rest
        posted_rp = []
        handle_rest_site(state_rp, api_post_fn=lambda p: (posted_rp.append(p), {"status": "ok"})[1], yield_for_agent=False)
        self.assertEqual(posted_rp, [{"action": "choose_rest_option", "index": 0}])

        # 5c. BLOOD_VIAL (+2) + FAKE_BLOOD_VIAL (+1) push 34/77 -> 37/77 in non-boss Act 1 F8
        state_mod.run_history["act"] = 1
        state_mod.run_history["floor"] = 8
        state_bv = {
            "run": {"act": 1, "floor": 8},
            "player": {
                "character": "The Fool",
                "hp": 35,
                "max_hp": 77,
                "relics": [{"id": "BLOOD_VIAL"}, {"id": "FAKE_BLOOD_VIAL"}],
                "deck": [_make_card("STRIKE_FOOL", "Strike", idx=0)],
            },
            "rest_site": {
                "can_proceed": False,
                "options": [
                    {"id": "HEAL", "name": "Rest", "is_enabled": True, "index": 0},
                    {"id": "SMITH", "name": "Smith", "is_enabled": True, "index": 1},
                ],
            },
        }
        y_bv = handle_rest_site(state_bv, yield_for_agent=True)
        self.assertEqual(y_bv["estimated_combat_entry_hp"], 38)  # 35 + 2 + 1 = 38/77 (49.4% >= 48%) -> Smiths
        posted_bv = []
        handle_rest_site(state_bv, api_post_fn=lambda p: (posted_bv.append(p), {"status": "ok"})[1], yield_for_agent=False)
        self.assertEqual(posted_bv, [{"action": "choose_rest_option", "index": 1}])

    def test_6_stone_cracker_skips_redundant_smith(self):
        state_mod.run_history["act"] = 1
        state_mod.run_history["floor"] = 8
        state_mod.run_history["next_node_is_boss"] = False
        deck_2_non_innate = [
            _make_card("STRIKE_FOOL", "Strike", idx=0, is_upgraded=False),
            _make_card("DEFEND_FOOL", "Defend", idx=1, is_upgraded=False),
            _make_card("SKY_SHOT", "Sky Shot", idx=2, desc="Innate. Shoot an Arrow.", is_upgraded=False, keywords=[{"name": "Innate"}]),
            _make_card("BOUNCE", "Bounce+", idx=3, is_upgraded=True),
        ]
        state_sc = {
            "run": {"act": 1, "floor": 8},
            "player": {
                "character": "The Fool",
                "hp": 60,
                "max_hp": 77,
                "relics": [{"id": "STONE_CRACKER", "name": "Stone Cracker"}],
                "deck": deck_2_non_innate,
            },
            "rest_site": {
                "can_proceed": False,
                "options": [
                    {"id": "HEAL", "name": "Rest", "is_enabled": True, "index": 0},
                    {"id": "SMITH", "name": "Smith", "is_enabled": True, "index": 1},
                ],
            },
        }
        y_sc = handle_rest_site(state_sc, yield_for_agent=True)
        self.assertTrue(any("STONE_CRACKER" in n and "2 upgradable non-Innate" in n for n in y_sc["rest_relics"]))
        posted = []
        handle_rest_site(state_sc, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1], yield_for_agent=False)
        self.assertEqual(posted, [{"action": "choose_rest_option", "index": 0}])

        # With 3 upgradable non-Innate cards, Smith is NOT skipped
        state_sc["player"]["deck"] = deck_2_non_innate + [_make_card("DEFEND_FOOL", "Defend", idx=4, is_upgraded=False)]
        posted3 = []
        handle_rest_site(state_sc, api_post_fn=lambda p: (posted3.append(p), {"status": "ok"})[1], yield_for_agent=False)
        self.assertEqual(posted3, [{"action": "choose_rest_option", "index": 1}])

    def test_7_regen_potion_gating_and_advisor_hint(self):
        regen_pot = {"slot": 0, "id": "REGEN_POTION", "name": "Regen Potion", "description": "Gain 5 Regen.", "can_use_in_combat": True}
        defend = _make_card("DEFEND_FOOL", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, can_play=False, target_type="Self")

        # 7a. Do NOT use when missing_hp < 12 (68/77) even in Boss R1
        posted_low_missing = []
        handle_combat(
            {
                "state_type": "boss",
                "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("B1", "Boss", hp=200, dmg=10)]},
                "player": {"character": "The Fool", "hp": 68, "max_hp": 77, "block": 0, "energy": 0, "hand": [defend], "potions": [regen_pot]},
            },
            api_post_fn=lambda p: (posted_low_missing.append(p), {"status": "ok"})[1],
            allow_proactive_potions=True,
        )
        self.assertFalse(any(p.get("action") == "use_potion" for p in posted_low_missing))

        # 7b. Do NOT use in late normal hallway cleanup (40/77, total_enemy_hp=20, round=4)
        posted_short = []
        handle_combat(
            {
                "state_type": "monster",
                "battle": {"round": 4, "is_play_phase": True, "enemies": [_make_enemy("M1", "Louse Progenitor", hp=20, dmg=20)]},
                "player": {"character": "The Fool", "hp": 40, "max_hp": 77, "block": 0, "energy": 0, "hand": [defend], "potions": [regen_pot]},
            },
            api_post_fn=lambda p: (posted_short.append(p), {"status": "ok"})[1],
            allow_proactive_potions=True,
        )
        self.assertFalse(any(p.get("action") == "use_potion" for p in posted_short))

        # 7c. DO use in Boss opener when missing_hp >= 12 (60/77 -> missing 17 >= 12, even though hp_pct=0.78 > 0.65)
        posted_boss = []
        handle_combat(
            {
                "state_type": "boss",
                "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("B1", "Boss", hp=200, dmg=15)]},
                "player": {"character": "The Fool", "hp": 60, "max_hp": 77, "block": 0, "energy": 0, "hand": [defend], "potions": [regen_pot]},
            },
            api_post_fn=lambda p: (posted_boss.append(p), {"status": "ok"})[1],
            allow_proactive_potions=True,
        )
        self.assertEqual(posted_boss, [{"action": "use_potion", "slot": 0}])

        # 7d. DO use for emergency lethal-save (hp=10, unblocked=12 -> +5 EOT Regen saves life!)
        posted_save = []
        handle_combat(
            {
                "state_type": "monster",
                "battle": {"round": 4, "is_play_phase": True, "enemies": [_make_enemy("M1", "Louse Progenitor", hp=20, dmg=12)]},
                "player": {"character": "The Fool", "hp": 10, "max_hp": 77, "block": 0, "energy": 0, "hand": [defend], "potions": [regen_pot]},
            },
            api_post_fn=lambda p: (posted_save.append(p), {"status": "ok"})[1],
            allow_proactive_potions=False,
        )
        self.assertEqual(posted_save, [{"action": "use_potion", "slot": 0}])

        # 7e. Advisor emits optimal timing vs hold advisory
        adv_opt = build_combat_advisor(
            {
                "state_type": "boss",
                "battle": {"round": 1, "enemies": [_make_enemy("B1", "Boss", hp=200, dmg=10)]},
                "player": {"character": "The Fool", "hp": 60, "max_hp": 77, "block": 0, "energy": 0, "hand": [defend], "potions": [regen_pot]},
            }
        )
        self.assertTrue(any("optimal timing" in w for w in adv_opt["warnings"]))
        adv_hold = build_combat_advisor(
            {
                "state_type": "monster",
                "battle": {"round": 4, "enemies": [_make_enemy("M1", "Louse Progenitor", hp=20, dmg=10)]},
                "player": {"character": "The Fool", "hp": 60, "max_hp": 77, "block": 0, "energy": 0, "hand": [defend], "potions": [regen_pot]},
            }
        )
        self.assertTrue(any("hold advisory" in w for w in adv_hold["warnings"]))

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_8_galvanic_power_self_damage_penalty_and_guardrail(self):
        globe_head = _make_enemy(
            "GLOBE_HEAD_0", "Globe Head", hp=124, max_hp=158, dmg=6, hits=3,
            statuses=[{"id": "GALVANIC_POWER", "name": "Galvanic", "amount": 6, "description": "Powers are afflicted with Galvanized."}],
        )
        quiver_galv = _make_card(
            "QUIVER", "Quiver+", ctype="Power", cost=1,
            desc="Gain 2 additional Arrows. Take 6 damage.",
            idx=0, target_type="Self", is_upgraded=True,
        )
        serrated_galv = _make_card(
            "SERRATED_ARROWS", "Serrated Arrows", ctype="Power", cost=1,
            desc="Retain. Impaled enemies take 25% more damage from your Attacks. Take 6 damage.",
            idx=1, target_type="Self",
        )
        beckon = _make_card(
            "BECKON", "Beckon", ctype="Status", cost=1,
            desc="Take 6 damage at the end of your turn.",
            idx=2, target_type="None",
        )
        # 8a. Extraction excludes EOT hazards and enemy-damage clauses
        self.assertEqual(extract_card_self_take_damage(quiver_galv, [globe_head]), 6)
        self.assertEqual(extract_card_self_take_damage(serrated_galv, [globe_head]), 6)
        self.assertEqual(extract_card_self_take_damage(beckon, [globe_head]), 0)
        # Fallback via GALVANIC_POWER when description omits Take X damage
        quiver_plain = _make_card("QUIVER", "Quiver", ctype="Power", cost=1, desc="Gain 1 additional Arrow.", idx=0, target_type="Self")
        self.assertEqual(extract_card_self_take_damage(quiver_plain, [globe_head]), 6)

        # 8b. Low HP (19/75) with incoming 18 and 11 block available: skip Galvanized Quiver+ (would cost 6 HP)
        cho_ready = _make_card("CHO_READY", "Cho Ready", ctype="Skill", cost=1, desc="Gain 7 Block. Gain 3 Aim.", idx=1, target_type="Self")
        defend = _make_card("DEFEND_FOOL", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=2, target_type="Self")
        adv_low = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [globe_head]},
            "player": {
                "character": "The Fool", "hp": 19, "max_hp": 75, "block": 0, "energy": 3,
                "hand": [quiver_galv, cho_ready, defend],
            },
        })
        played_low = [s["card_id"] for s in adv_low["recommended_sequence"] if s["action"] == "play_card"]
        self.assertNotIn("QUIVER", played_low)

        # 8c. Safe turn (70/75 HP, enemy buffing 0 dmg) with Spiral Defend+ (16 block): plays Defend+ BEFORE Quiver+ so 0 HP lost
        globe_buff = _make_enemy(
            "GLOBE_HEAD_0", "Globe Head", hp=124, max_hp=158, dmg=0,
            statuses=[{"id": "GALVANIC_POWER", "name": "Galvanic", "amount": 6, "description": "Powers are afflicted with Galvanized."}],
        )
        defend_spiral = _make_card(
            "DEFEND_FOOL", "Defend+", ctype="Skill", cost=1,
            desc="Gain 8 Block. Replay 1.", idx=1, target_type="Self", is_upgraded=True,
            keywords=[{"name": "Replay 1"}],
        )
        adv_safe = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [globe_buff]},
            "player": {
                "character": "The Fool", "hp": 70, "max_hp": 75, "block": 0, "energy": 2,
                "hand": [quiver_galv, defend_spiral],
            },
        })
        played_safe = [s["card_id"] for s in adv_safe["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(played_safe, ["DEFEND_FOOL", "QUIVER"])
        self.assertEqual(adv_safe["est_unblocked"], 0)

        # 8d. Hard Guardrail 3A intercepts lethal Galvanized Power at 6 HP with 0 Block
        cache = SessionCache(os.path.join(self.tmpdir.name, "galv_guard.json"))
        fatal_state = {
            "state_type": "monster",
            "run": {"act": 3, "floor": 46, "seed": "GALV_FATAL"},
            "player": {
                "character": "The Fool", "hp": 6, "max_hp": 75, "block": 0, "energy": 1, "stars": 0,
                "hand": [quiver_galv],
                "relics": [],
            },
            "battle": {"round": 4, "is_play_phase": True, "enemies": [globe_buff]},
        }
        import autoplay
        fatal_cache_path = os.path.join(self.tmpdir.name, "galv_guard.json")
        posted_fatal = []
        autoplay.step_autopilot(
            mode="coach",
            combat_mode="smart",
            max_steps=5,
            api_get_fn=lambda: fatal_state,
            api_post_fn=lambda p: (posted_fatal.append(dict(p)), {"status": "ok"})[1],
            cache_path=fatal_cache_path,
        )
        res_fatal = autoplay.inject_and_continue(
            {"plan": [{"action": "play_card", "card_id": "QUIVER", "upgraded": True}]},
            continue_run=True,
            mode="coach",
            max_steps=5,
            api_get_fn=lambda: fatal_state,
            api_post_fn=lambda p: (posted_fatal.append(dict(p)), {"status": "ok"})[1],
            cache_path=fatal_cache_path,
        )
        self.assertEqual(res_fatal["yield_type"], "COMBAT_TURN_PLAN")
        self.assertTrue(res_fatal["state_context"]["guardrail_warning"].startswith("FATAL_SELF_OR_THORNS_INTERCEPTED"))
        self.assertEqual(posted_fatal, [])


    def test_9_multi_hit_intent_parenthetical_total_parsed_accurately(self):
        from sts2_auto.core.combat_engine import _parse_attack_intent_label, should_trigger_potion_stop_loss
        self.assertEqual(_parse_attack_intent_label("21x3 (63)"), (63, 21, 3))
        self.assertEqual(_parse_attack_intent_label("7×5 (35)"), (35, 7, 5))
        self.assertEqual(_parse_attack_intent_label("10x5 (50)"), (50, 10, 5))
        self.assertEqual(_parse_attack_intent_label("13"), (13, 13, 1))

        amalgam = {
            "entity_id": "TORCH_HEAD_AMALGAM_0",
            "id": "TORCH_HEAD_AMALGAM_0",
            "name": "Torch Head Amalgam",
            "hp": 104,
            "max_hp": 211,
            "block": 0,
            "intents": [{"type": "Attack", "label": "21x3 (63)", "title": "Aggressive"}],
            "statuses": [],
        }
        queen = {
            "entity_id": "QUEEN_0",
            "id": "QUEEN_0",
            "name": "Queen",
            "hp": 196,
            "max_hp": 419,
            "block": 0,
            "intents": [{"type": "Attack", "label": "7x5 (35)", "title": "Aggressive"}],
            "statuses": [],
        }
        adv = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 9, "is_play_phase": True, "enemies": [amalgam, queen]},
            "player": {"character": "The Fool", "hp": 60, "max_hp": 77, "block": 0, "energy": 3, "hand": []},
        })
        self.assertEqual(adv["incoming_damage"], 98)
        self.assertEqual(adv["est_unblocked"], 98)

        stop_loss = should_trigger_potion_stop_loss({
            "state_type": "boss",
            "battle": {"round": 9, "enemies": [amalgam]},
            "player": {
                "character": "The Fool", "hp": 60, "max_hp": 77, "block": 0,
                "potions": [{"slot": 0, "id": "BLOCK_POTION", "name": "Block Potion", "can_use_in_combat": True}],
            },
        })
        self.assertEqual(stop_loss["predicted_unblocked"], 63)
        self.assertTrue(stop_loss["should_yield"])

    def test_10_in_combat_card_select_neows_fury_does_not_early_confirm_draft_guard(self):
        from sts2_auto.core.event_engine import handle_card_select
        wah_cho_ki = _make_card(
            "WAH_CHO_KI", "Wah Cho Ki+", ctype="Attack", cost=1,
            desc="Gain 10 Block. Deal 9 damage. Draw 2 cards.", idx=0, is_upgraded=True,
        )
        prepared = _make_card(
            "PREPARED", "Prepared+", ctype="Skill", cost=0,
            desc="Draw 2 cards. Discard 2 cards.", idx=1, target_type="Self", is_upgraded=True,
        )
        state = {
            "state_type": "card_select",
            "player": {
                "character": "The Fool", "hp": 60, "max_hp": 77, "energy": 3,
                "hand": [],
                "deck": [wah_cho_ki, wah_cho_ki, wah_cho_ki, prepared, prepared],
                "discard_pile": [wah_cho_ki, prepared],
            },
            "battle": {
                "round": 9,
                "enemies": [_make_enemy("QUEEN_0", "Queen", hp=196, max_hp=419, dmg=21)],
            },
            "card_select": {
                "prompt": "Choose up to 2 cards from your Discard Pile to put into your Hand.",
                "screen_type": "choose_card",
                "target_count": 2,
                "can_confirm": True,
                "selected_cards": [],
                "cards": [wah_cho_ki, prepared],
            },
        }
        posted = []
        handle_card_select(state, api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1], yield_for_agent=False)
        self.assertTrue(any(p.get("action") == "select_card" for p in posted), f"Expected card selection instead of early confirm: {posted}")
        self.assertNotEqual(posted, [{"action": "confirm_selection"}])

        # Under yield_for_agent=True, target_count >= 2 must yield COMBAT_CARD_SELECT_DECISION instead of early confirming
        posted_y = []
        y_res = handle_card_select(state, api_post_fn=lambda p: (posted_y.append(dict(p)), {"status": "ok"})[1], yield_for_agent=True)
        self.assertIsInstance(y_res, dict)
        self.assertEqual(y_res.get("yield_type"), "COMBAT_CARD_SELECT_DECISION")
        self.assertEqual(posted_y, [])

    def test_11_delicate_frond_tiered_potion_protection_and_expendable_cycling(self):
        from sts2_auto.core.combat_engine import _is_delicate_frond_protected_potion
        from sts2_auto.core.draft_engine import evaluate_potion_quality
        from sts2_auto.core.event_engine import try_auto_drink_fruit_juice

        ambergris = {"id": "AMBERGRIS", "name": "Ambergris", "description": "Heal for 50% of your max HP. If used in combat, take an extra turn.", "can_use_in_combat": True, "slot": 0}
        ghost = {"id": "GHOST_IN_A_JAR", "name": "Ghost in a Jar", "description": "Gain 1 Intangible.", "can_use_in_combat": True, "slot": 1}
        fairy = {"id": "FAIRY_IN_A_BOTTLE", "name": "Fairy in a Bottle", "description": "When your HP would be reduced to 0, revive to 30% Max HP.", "can_use_in_combat": False, "slot": 2}
        fire_pot = {"id": "FIRE_POTION", "name": "Fire Potion", "description": "Deal 20 damage.", "can_use_in_combat": True, "target_type": "SingleEnemy", "slot": 0}
        snecko = {"id": "SNECKO_OIL", "name": "Snecko Oil", "description": "Draw 7 cards. Randomize the cost of cards in your Hand.", "can_use_in_combat": True, "slot": 1}

        self.assertGreaterEqual(evaluate_potion_quality(ambergris, "The Fool"), 95)
        self.assertGreaterEqual(evaluate_potion_quality(ghost, "The Fool"), 95)
        self.assertTrue(_is_delicate_frond_protected_potion(ambergris, player={"hp": 50, "max_hp": 77}))
        self.assertTrue(_is_delicate_frond_protected_potion(ghost, player={"hp": 50, "max_hp": 77}))
        self.assertTrue(_is_delicate_frond_protected_potion(fairy, player={"hp": 50, "max_hp": 77}))
        self.assertFalse(_is_delicate_frond_protected_potion(fire_pot, player={"hp": 50, "max_hp": 77}))

        # Protected S-tier Ambergris is NOT burned in trivial hallway fight even with Delicate Frond
        posted_s = []
        handle_combat(
            {
                "state_type": "monster",
                "floor": 36,
                "act": 3,
                "player": {
                    "character": "The Fool", "hp": 68, "max_hp": 77, "block": 0, "energy": 3,
                    "relics": [{"id": "DELICATE_FROND", "name": "Delicate Frond"}],
                    "potions": [ambergris],
                    "hand": [_make_card("STRIKE_FOOL", "Strike", cost=1, desc="Deal 6 damage.", idx=0)],
                },
                "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("LOUSE_PROGENITOR_0", "Louse Progenitor", hp=35, max_hp=35, dmg=6)]},
            },
            api_post_fn=lambda p: (posted_s.append(dict(p)), {"status": "ok"})[1],
            yield_for_agent=False,
        )
        self.assertFalse(any(p.get("action") == "use_potion" for p in posted_s))

        # Expendable Fire Potion IS proactively used near boss (floor 30) when holding Delicate Frond so slot refills next combat
        posted_exp = []
        handle_combat(
            {
                "state_type": "monster",
                "floor": 30,
                "act": 2,
                "player": {
                    "character": "The Fool", "hp": 70, "max_hp": 77, "block": 0, "energy": 3,
                    "relics": [{"id": "DELICATE_FROND", "name": "Delicate Frond"}],
                    "potions": [fire_pot],
                    "hand": [_make_card("DEFEND_FOOL", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self")],
                },
                "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("SPINY_TOAD_0", "Spiny Toad", hp=44, max_hp=44, dmg=11)]},
            },
            api_post_fn=lambda p: (posted_exp.append(dict(p)), {"status": "ok"})[1],
            yield_for_agent=False,
        )
        self.assertTrue(any(p.get("action") == "use_potion" and p.get("slot") == 0 for p in posted_exp))

        # OOC Delicate Frond cleanup: discards Snecko Oil (q=20 <= 25) to reroll slot, keeps Ghost in a Jar
        posted_ooc = []
        state_mod.run_history["floor"] = 36
        did_ooc = try_auto_drink_fruit_juice(
            {
                "state_type": "rewards",
                "player": {
                    "character": "The Fool", "hp": 75, "max_hp": 77,
                    "relics": [{"id": "DELICATE_FROND", "name": "Delicate Frond"}],
                    "potions": [ghost, snecko],
                },
                "rewards": {"items": []},
            },
            api_post_fn=lambda p: (posted_ooc.append(dict(p)), {"status": "ok"})[1],
        )
        self.assertTrue(did_ooc)
        self.assertEqual(posted_ooc, [{"action": "discard_potion", "slot": 1}])

    def test_12_secret_technique_tutor_scored_by_best_affordable_draw_pile_skill(self):
        secret_tech = _make_card(
            "SECRET_TECHNIQUE", "Secret Technique", ctype="Skill", cost=0,
            desc="Put a Skill from your Draw Pile into your Hand. Exhaust.", idx=0, target_type="Self",
            keywords=[{"name": "Exhaust"}],
        )
        strike = _make_card("STRIKE_FOOL", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1)
        cho_limbs = _make_card(
            "CHO_LIMBS", "Cho Limbs", ctype="Skill", cost=2,
            desc="Gain 5 Block twice. Costs 2 less Energy if you have a Wah or Ki.", idx=0, target_type="Self",
        )
        # With Wah active, Cho Limbs in draw_pile costs 0 and grants 10+ Block vs 20 incoming!
        adv = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [_make_enemy("SPINY_TOAD_0", "Spiny Toad", hp=50, max_hp=50, dmg=20)]},
            "player": {
                "character": "The Fool", "hp": 40, "max_hp": 77, "block": 0, "energy": 1,
                "melodies_played_this_turn": ["WAH"],
                "statuses": [{"id": "MOTIF_POWER", "name": "Motif", "amount": 1}],
                "hand": [secret_tech, strike],
                "draw_pile": [cho_limbs],
            },
        })
        played = [s["card_id"] for s in adv["recommended_sequence"] if s["action"] == "play_card"]
        self.assertIn("SECRET_TECHNIQUE", played)

        # With 0 Skills in draw_pile, Secret Technique is NOT wasted
        adv_empty = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [_make_enemy("SPINY_TOAD_0", "Spiny Toad", hp=50, max_hp=50, dmg=20)]},
            "player": {
                "character": "The Fool", "hp": 40, "max_hp": 77, "block": 0, "energy": 1,
                "hand": [secret_tech, strike],
                "draw_pile": [strike],
            },
        })
        played_empty = [s["card_id"] for s in adv_empty["recommended_sequence"] if s["action"] == "play_card"]
        self.assertNotIn("SECRET_TECHNIQUE", played_empty)


if __name__ == "__main__":
    unittest.main()

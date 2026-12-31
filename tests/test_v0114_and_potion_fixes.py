import io
import os
import tempfile
import unittest
from unittest import mock

import autoplay
import sts2_auto
from sts2_auto.core import monster_engine
from sts2_auto.core.combat_engine import (
    _card_shoots_arrow,
    _decide_combat_potions,
    build_combat_advisor,
    handle_combat,
    solve_lethal_knapsack,
)
from sts2_auto.core.draft_engine import evaluate_card
from sts2_auto.core.event_engine import handle_card_reward, handle_hand_select, handle_rewards
from sts2_auto.core.session_cache import SessionCache
from sts2_auto.core.turn_planner import execute_turn_plan_step
from sts2_auto.state import get_game_version, reset_run_history, run_history, set_log_options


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
):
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


def _make_enemy(eid="e1", name="Enemy", hp=30, max_hp=30, block=0, dmg=0, hits=1, statuses=None):
    intents = (
        [{"type": "Attack", "damage": dmg, "hits": hits, "label": f"{dmg}x{hits}" if hits > 1 else str(dmg)}]
        if dmg > 0
        else [{"type": "Buff", "label": "Buff"}]
    )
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


class TestV0114AndPotionFixes(unittest.TestCase):
    def setUp(self):
        set_log_options(stream=io.StringIO(), write_files=False)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cache_path = os.path.join(self.tmpdir.name, "test_cache.json")
        reset_run_history()

    def tearDown(self):
        reset_run_history()
        self.tmpdir.cleanup()

    def test_1_potion_not_emergency_when_playable_hand_block_covers_damage(self):
        """
        Regression for Necrobinder F6 Colorless Potion bug:
        hp=28/66 (42.4% <= 45%), unblocked=8, energy=3, and Bodyguard + Defend in hand
        cover all 8 incoming damage (effective_unblocked_after_hand == 0), so is_emergency
        must be False and neither Colorless Potion nor Ghost in a Jar should be consumed.
        """
        colorless_pot = {
            "slot": 0,
            "id": "COLORLESS_POTION",
            "name": "Colorless Potion",
            "description": "Choose 1 of 3 random Colorless cards to add into your Hand.",
            "can_use_in_combat": True,
            "target_type": "Self",
        }
        ghost_pot = {
            "slot": 1,
            "id": "GHOST_IN_A_JAR",
            "name": "Ghost in a Jar",
            "description": "Gain 1 Intangible.",
            "can_use_in_combat": True,
            "target_type": "Self",
        }
        bodyguard = _make_card(
            "BODYGUARD",
            "Bodyguard",
            ctype="Skill",
            cost=1,
            desc="Summon 5.",
            idx=0,
            target_type="Self",
        )
        defend = _make_card(
            "DEFEND_NECROBINDER",
            "Defend",
            ctype="Skill",
            cost=1,
            desc="Gain 5 Block.",
            idx=1,
            target_type="Self",
        )
        strike = _make_card(
            "STRIKE_NECROBINDER",
            "Strike",
            ctype="Attack",
            cost=1,
            desc="Deal 6 damage.",
            idx=2,
        )
        posted = []
        state = {
            "state_type": "monster",
            "battle": {
                "round": 3,
                "is_play_phase": True,
                "enemies": [_make_enemy("E1", "Seapunk", hp=30, max_hp=40, dmg=9)],
            },
            "player": {
                "character": "The Necrobinder",
                "hp": 28,
                "max_hp": 66,
                "block": 0,
                "osty_hp": 1,
                "energy": 3,
                "stars": 0,
                "hand": [bodyguard, defend, strike],
                "potions": [colorless_pot, ghost_pot],
            },
        }
        handle_combat(state, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1])
        self.assertFalse(
            any(p.get("action") == "use_potion" for p in posted),
            f"Expected no potion use when hand covers incoming damage, got: {posted}",
        )

    def test_2_potion_is_emergency_when_energy_caps_hand_block(self):
        """
        With energy=1 and four 1-cost Defends in hand (only 5 block achievable),
        18 unblocked damage at 15/66 HP still leaves effective_unblocked_after_hand=13 >= hp - 4,
        so is_emergency must be True and Ghost in a Jar should be used.
        """
        ghost_pot = {
            "slot": 0,
            "id": "GHOST_IN_A_JAR",
            "name": "Ghost in a Jar",
            "description": "Gain 1 Intangible.",
            "can_use_in_combat": True,
            "target_type": "Self",
        }
        hand = [
            _make_card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=i, target_type="Self")
            for i in range(4)
        ]
        posted = []
        state = {
            "state_type": "monster",
            "battle": {
                "round": 2,
                "is_play_phase": True,
                "enemies": [_make_enemy("E1", "Terror Eel", hp=80, max_hp=80, dmg=18)],
            },
            "player": {
                "character": "Ironclad",
                "hp": 15,
                "max_hp": 66,
                "block": 0,
                "energy": 1,
                "stars": 0,
                "hand": hand,
                "potions": [ghost_pot],
            },
        }
        res = _decide_combat_potions(
            state=state,
            player=state["player"],
            alive_enemies=state["battle"]["enemies"],
            attack_target=state["battle"]["enemies"][0],
            target_id="E1",
            hand=hand,
            energy=1,
            stars=0,
            unblocked=18,
            effective_block=0,
            hand_status_dmg=0,
            round_num=2,
            is_dps_race=True,
            has_enrage_enemy=False,
            has_fogmog_alive=False,
            can_attack=True,
            is_lethal_primary=False,
            yield_for_agent=False,
            allow_proactive_potions=False,
            session_cache=None,
            api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
            enemy_priority_fn=lambda e: 10,
            is_minion_fn=lambda e: False,
            enemy_threats={"E1": 18},
            enemy_will_die_before_attack_fn=lambda e: False,
            _should_sleep=False,
        )
        self.assertTrue(res)
        self.assertEqual(posted, [{"action": "use_potion", "slot": 0}])

    def test_3_map_required_response_schema_enumerates_route_outlook_options(self):
        schema_dyn = autoplay.build_required_response_schema(
            "OUT_OF_COMBAT_DECISION",
            "map",
            raw_yield={"route_outlook": [{"option_idx": 0}, {"option_idx": 2}]},
        )
        self.assertEqual(schema_dyn["type"], "OUT_OF_COMBAT_DECISION")
        self.assertEqual(schema_dyn["screen_type"], "map")
        self.assertEqual(schema_dyn["options"], [{"node_index": 0}, {"node_index": 2}])

        schema_fallback = autoplay.build_required_response_schema("OUT_OF_COMBAT_DECISION", "map")
        self.assertEqual(schema_fallback["options"], [{"node_index": 0}])

    def test_4_v0114_baseline_and_reworked_mechanics(self):
        self.assertEqual(monster_engine.VERIFIED_MODEL_BUILD_ID, "v0.115.0")
        self.assertEqual(sts2_auto.GAME_VERSION, "v0.115.0")
        self.assertEqual(sts2_auto.DEFAULT_GAME_VERSION, "v0.115.0")
        with mock.patch("sts2_auto.state.get_latest_run_data", return_value=None):
            self.assertEqual(get_game_version({}), "v0.115.0")

        twin_shot = _make_card(
            "TWIN_SHOT",
            "Twin Shot",
            ctype="Attack",
            cost=1,
            desc="Shoot an Arrow to deal 7 damage twice.",
            idx=0,
        )
        self.assertTrue(_card_shoots_arrow(twin_shot))

        # Reworked v0.114.0 Trick Shot ("draw 2 cards") no longer returns itself to hand;
        # Reworked v0.114.0 Arrow Stab ("Deal 13 damage. Gain 6 Aim.") does not fetch from discard.
        trick_shot = _make_card(
            "TRICK_SHOT",
            "Trick Shot",
            ctype="Attack",
            cost=1,
            desc="Shoot an Arrow to deal 12 damage and draw 2 cards.",
            idx=0,
        )
        arrow_stab = _make_card(
            "ARROW_STAB",
            "Arrow Stab",
            ctype="Attack",
            cost=2,
            desc="Deal 13 damage. Gain 6 Aim.",
            idx=1,
        )
        cache = SessionCache(self.cache_path)
        cache.set_combat_decision(
            "combat_turn_plan",
            "active",
            {
                "steps": [
                    {"action": "play_card", "card_id": "TRICK_SHOT", "target_id": "E1"},
                    {"action": "play_card", "card_id": "ARROW_STAB", "target_id": "E1"},
                ],
                "source": "agent",
                "round": 1,
                "expected_snapshot": None,
            },
        )
        fool_state = {
            "state_type": "monster",
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [_make_enemy("E1", "Seapunk", hp=50, max_hp=50, dmg=6)],
            },
            "player": {
                "character": "The Fool",
                "hp": 70,
                "max_hp": 77,
                "block": 0,
                "energy": 3,
                "arrows": 2,
                "hand": [trick_shot, arrow_stab],
                "draw_pile": [],
                "discard_pile": [],
            },
        }
        posted_fool = []
        res_trick = execute_turn_plan_step(
            fool_state,
            api_post_fn=lambda p: (posted_fool.append(p), {"status": "ok"})[1],
            session_cache=cache,
        )
        self.assertEqual(res_trick, {"kind": "STEP"})
        active_plan = cache.get_combat_decision("combat_turn_plan", "active")
        exp_counts = active_plan["expected_snapshot"]["expected_hand_counts"]
        self.assertEqual(exp_counts.get("TRICK_SHOT|0|", 0), 0)

        # Next step: Arrow Stab with Quick Shot in discard must NOT trigger discard-fetch interrupt
        fool_state_step2 = {
            "state_type": "monster",
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [_make_enemy("E1", "Seapunk", hp=38, max_hp=50, dmg=6)],
            },
            "player": {
                "character": "The Fool",
                "hp": 70,
                "max_hp": 77,
                "block": 0,
                "energy": 2,
                "arrows": 1,
                "hand": [dict(arrow_stab, index=0)],
                "draw_pile": [],
                "discard_pile": [
                    trick_shot,
                    _make_card("QUICK_SHOT", "Quick Shot", ctype="Attack", cost=1, desc="Shoot an Arrow to deal 8 damage.", idx=9),
                ],
            },
        }
        res_stab = execute_turn_plan_step(
            fool_state_step2,
            api_post_fn=lambda p: (posted_fool.append(p), {"status": "ok"})[1],
            session_cache=cache,
        )
        self.assertEqual(res_stab, {"kind": "STEP"})
        active_plan_2 = cache.get_combat_decision("combat_turn_plan", "active")
        self.assertFalse(active_plan_2["expected_snapshot"]["step_triggers_new_info"])

        # Hard to Kill (9) in v0.114.0 only caps HP loss, not Block damage:
        # 19 damage against 10 Block + 9 HP -> 10 Block broken + 9 HP loss (<= cap 9) => lethal!
        htk_enemy = _make_enemy(
            "EXO_0",
            "Exoskeleton",
            hp=9,
            max_hp=40,
            block=10,
            statuses=[{"id": "HARD_TO_KILL_POWER", "name": "Hard to Kill", "amount": 9}],
        )
        heavy_hit = _make_card("HEAVY_STRIKE", "Heavy Strike", ctype="Attack", cost=1, desc="Deal 19 damage.", idx=0)
        htk_state = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [htk_enemy]},
            "player": {
                "character": "Ironclad",
                "hp": 70,
                "max_hp": 80,
                "block": 0,
                "energy": 3,
                "hand": [heavy_hit],
            },
        }
        adv_htk = build_combat_advisor(htk_state)
        self.assertTrue(adv_htk["has_guaranteed_lethal"])

    def test_6_colorless_potion_not_consumed_on_low_chip_hallway_fight(self):
        """
        Regression for Act 1 F4 Fuzzy Wurm Crawler:
        At 43/70 HP against 6 incoming damage (DPS Race: False) in a normal hallway fight
        with belt not full, Colorless Potion must NOT be proactively consumed.
        """
        colorless_pot = {
            "slot": 0,
            "id": "COLORLESS_POTION",
            "name": "Colorless Potion",
            "description": "Choose 1 of 3 random Colorless cards to add into your Hand.",
            "can_use_in_combat": True,
            "target_type": "Self",
        }
        enemy = _make_enemy("FUZZY_WURM_CRAWLER_0", "Fuzzy Wurm Crawler", hp=48, max_hp=48, dmg=6)
        hand = [
            _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0),
            _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
            _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2),
        ]
        state = {
            "state_type": "monster",
            "act": 1,
            "floor": 4,
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy]},
            "player": {
                "character": "The Silent",
                "hp": 43,
                "max_hp": 70,
                "block": 0,
                "energy": 3,
                "stars": 0,
                "max_potions": 3,
                "hand": hand,
                "potions": [colorless_pot],
            },
        }
        posted = []
        res = _decide_combat_potions(
            state=state,
            player=state["player"],
            alive_enemies=[enemy],
            attack_target=enemy,
            target_id="FUZZY_WURM_CRAWLER_0",
            hand=hand,
            energy=3,
            stars=0,
            unblocked=6,
            effective_block=0,
            hand_status_dmg=0,
            round_num=1,
            is_dps_race=False,
            has_enrage_enemy=False,
            has_fogmog_alive=False,
            can_attack=True,
            is_lethal_primary=False,
            yield_for_agent=False,
            allow_proactive_potions=True,
            session_cache=None,
            api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
            enemy_priority_fn=lambda _e: 10,
            is_minion_fn=lambda _e: False,
            enemy_threats={"FUZZY_WURM_CRAWLER_0": 6},
            enemy_will_die_before_attack_fn=lambda _e: False,
        )
        self.assertIsNone(res)
        self.assertEqual(posted, [])

        # Elite opener still uses Colorless Potion proactively
        elite_state = dict(state, state_type="elite")
        posted_elite = []
        res_elite = _decide_combat_potions(
            state=elite_state,
            player=elite_state["player"],
            alive_enemies=[enemy],
            attack_target=enemy,
            target_id="FUZZY_WURM_CRAWLER_0",
            hand=hand,
            energy=3,
            stars=0,
            unblocked=6,
            effective_block=0,
            hand_status_dmg=0,
            round_num=1,
            is_dps_race=False,
            has_enrage_enemy=False,
            has_fogmog_alive=False,
            can_attack=True,
            is_lethal_primary=False,
            yield_for_agent=False,
            allow_proactive_potions=True,
            session_cache=None,
            api_post_fn=lambda p: (posted_elite.append(p), {"status": "ok"})[1],
            enemy_priority_fn=lambda _e: 10,
            is_minion_fn=lambda _e: False,
            enemy_threats={"FUZZY_WURM_CRAWLER_0": 6},
            enemy_will_die_before_attack_fn=lambda _e: False,
        )
        self.assertTrue(res_elite)
        self.assertEqual(posted_elite[0]["action"], "use_potion")

    def test_7_infested_power_prevents_false_guaranteed_lethal(self):
        """
        Regression for INFESTED_POWER (summons Wrigglers on death):
        Killing an enemy with INFESTED_POWER does not end combat, so both active
        and passive guaranteed lethal must be False and an advisory warning emitted.
        """
        infested_enemy = _make_enemy(
            "PHROG_0",
            "Infested Host",
            hp=6,
            max_hp=60,
            dmg=0,
            statuses=[
                {"id": "INFESTED_POWER", "name": "Infested", "amount": 4},
                {"id": "POISON_POWER", "name": "Poison", "amount": 8},
            ],
        )
        self.assertTrue(monster_engine.does_enemy_respawn_on_death(infested_enemy))
        state = {
            "state_type": "elite",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [infested_enemy]},
            "player": {
                "character": "The Silent",
                "hp": 45,
                "max_hp": 70,
                "block": 0,
                "energy": 3,
                "hand": [_make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0)],
            },
        }
        adv = build_combat_advisor(state)
        self.assertFalse(adv["has_guaranteed_lethal"])
        self.assertTrue(any("Infested" in w for w in adv.get("warnings") or []))

    def test_8_guardrail_allows_end_turn_when_lethal_sequence_is_end_turn(self):
        """
        Regression for Act 1 F13 Bygone Effigy passive Poison lethal:
        When lethal_sequence consists solely of End Turn, submitting end_turn(force=False)
        must execute cleanly instead of triggering MISSED_GUARANTEED_LETHAL_INTERCEPTED.
        """
        poisoned_enemy = _make_enemy(
            "BYGONE_EFFIGY_0",
            "Bygone Effigy",
            hp=6,
            max_hp=127,
            dmg=0,
            statuses=[{"id": "POISON_POWER", "name": "Poison", "amount": 8}],
        )
        state = {
            "state_type": "event",
            "battle": {"round": 7, "is_play_phase": True, "enemies": [poisoned_enemy]},
            "player": {
                "character": "The Silent",
                "hp": 40,
                "max_hp": 70,
                "block": 0,
                "energy": 3,
                "hand": [_make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0)],
            },
        }
        adv = build_combat_advisor(state)
        self.assertTrue(adv["has_guaranteed_lethal"])
        self.assertEqual([s["action"] for s in adv["lethal_sequence"]], ["end_turn"])

        cache = SessionCache(self.cache_path)
        cache.set_combat_decision(
            "combat_turn_plan",
            "active",
            {
                "source": "agent",
                "round": 7,
                "steps": [{"action": "end_turn", "force": False}],
            },
        )
        posted = []
        res = execute_turn_plan_step(
            state,
            api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
            session_cache=cache,
        )
        self.assertEqual(res, {"kind": "STEP"})
        self.assertEqual(posted, [{"action": "end_turn"}])

    def test_9_tender_power_orders_attacks_before_poison_skills_and_bounds_lethal(self):
        """
        Regression for Act 2 F25 Hunter Killer TENDER_POWER (-1 Str & -1 Dex per card played):
        - Against 28 HP with Tender(1), Strike(6) -> Memento Mori(14->13) -> Deadly Poison(5P) -> Accelerant
          deals 6 + 13 + (5 + 4) = 28 exact lethal, whereas Poison/Accelerant first loses 5 damage (23 < 28).
        - Against 29 HP with Tender(1), even optimal order only deals 28 < 29, so both beam search
          and solve_lethal_knapsack must report NOT lethal.
        """
        deadly_poison = _make_card(
            "DEADLY_POISON",
            "Deadly Poison",
            ctype="Skill",
            cost=1,
            desc="Apply 5 Poison.",
            idx=0,
            target_type="AnyEnemy",
        )
        accelerant = _make_card(
            "ACCELERANT",
            "Accelerant",
            ctype="Power",
            cost=1,
            desc="Poison is triggered 1 additional time.",
            idx=1,
            target_type="Self",
        )
        strike = _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2)
        memento = _make_card(
            "MEMENTO_MORI",
            "Memento Mori",
            ctype="Attack",
            cost=1,
            desc="Deal 14 damage.",
            idx=3,
        )
        hand = [deadly_poison, accelerant, strike, memento]
        tender_status = [{"id": "TENDER_POWER", "name": "Tender", "amount": 1}]

        enemy_28 = _make_enemy("HUNTER_KILLER_0", "Hunter Killer", hp=28, max_hp=120, dmg=0)
        state_28 = {
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [enemy_28]},
            "player": {
                "character": "The Silent",
                "hp": 45,
                "max_hp": 70,
                "block": 0,
                "energy": 4,
                "statuses": tender_status,
                "hand": hand,
            },
        }
        adv_28 = build_combat_advisor(state_28)
        self.assertTrue(adv_28["has_guaranteed_lethal"])
        play_ids = [s["card_id"] for s in adv_28["lethal_sequence"] if s["action"] == "play_card"]
        self.assertEqual(set(play_ids), {"STRIKE_SILENT", "MEMENTO_MORI", "DEADLY_POISON", "ACCELERANT"})
        self.assertLess(max(play_ids.index("STRIKE_SILENT"), play_ids.index("MEMENTO_MORI")), min(play_ids.index("DEADLY_POISON"), play_ids.index("ACCELERANT")))
        self.assertTrue(any("Tender" in w for w in adv_28.get("warnings") or []))

        # 29 HP is NOT lethal under Tender(1) because the 2nd Attack loses 1 Strength (6 + 13 + 9 = 28 < 29)
        enemy_29 = _make_enemy("HUNTER_KILLER_0", "Hunter Killer", hp=29, max_hp=120, dmg=0)
        state_29 = dict(state_28, battle={"round": 2, "is_play_phase": True, "enemies": [enemy_29]})
        adv_29 = build_combat_advisor(state_29)
        self.assertFalse(adv_29["has_guaranteed_lethal"])
        knap_lethal, _, _, _, _ = solve_lethal_knapsack(
            hand=hand,
            energy=4,
            stars=0,
            enemy=enemy_29,
            alive_enemies=[enemy_29],
            player=state_29["player"],
            round_num=2,
        )
        self.assertFalse(knap_lethal)

        # Also verify Tender(1) reduces Block from a 2nd Defend (5 + 4 = 9 Block vs 10 dmg -> 1 unblocked)
        defend_a = _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self")
        defend_b = _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self")
        atk_enemy = _make_enemy("HUNTER_KILLER_0", "Hunter Killer", hp=100, max_hp=120, dmg=10)
        dex_state = {
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [atk_enemy]},
            "player": {
                "character": "The Silent",
                "hp": 45,
                "max_hp": 70,
                "block": 0,
                "energy": 2,
                "statuses": tender_status,
                "hand": [defend_a, defend_b],
            },
        }
        adv_dex = build_combat_advisor(dex_state)
        self.assertEqual(adv_dex["est_unblocked"], 1)

    def test_10_hyperbeam_not_penalized_or_discarded_on_silent(self):
        """
        Regression for Act 2 F27/F30 hand_select discarding Hyperbeam on Silent:
        'Lose 3 Focus this turn' is a drawback, not an Orb payoff, so evaluate_card
        must not return -500.0 and hand_select must discard Strike over Hyperbeam.
        """
        hyperbeam = _make_card(
            "HYPERBEAM",
            "Hyperbeam",
            ctype="Attack",
            cost=2,
            desc="Deal 24 damage to ALL enemies. Lose 3 Focus this turn.",
            idx=0,
            target_type="AllEnemies",
        )
        hyperbeam["rarity"] = "Rare"
        defragment = _make_card(
            "DEFRAGMENT",
            "Defragment",
            ctype="Power",
            cost=1,
            desc="Gain 1 Focus.",
            idx=2,
            target_type="Self",
        )
        strike = _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1)
        defend = _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=2, target_type="Self")

        hb_score = evaluate_card(hyperbeam, deck=[strike, defend], character="The Silent", include_duplicate_penalty=False)
        self.assertGreater(hb_score, 60.0)
        def_score = evaluate_card(defragment, deck=[strike, defend], character="The Silent", include_duplicate_penalty=False)
        self.assertEqual(def_score, -500.0)

        hs_state = {
            "state_type": "hand_select",
            "player": {"character": "The Silent", "hp": 50, "max_hp": 70, "energy": 3, "deck": [hyperbeam, strike, defend]},
            "battle": {"enemies": [_make_enemy("E1", "Ovicopter", hp=20, max_hp=90, dmg=0)]},
            "hand_select": {
                "mode": "discard",
                "prompt": "Choose a card to discard.",
                "min_select": 1,
                "max_select": 1,
                "can_confirm": False,
                "selected_cards": [],
                "cards": [hyperbeam, strike, defend],
            },
        }
        posted = []
        handle_hand_select(hs_state, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1])
        select_actions = [p for p in posted if p.get("action") in ("combat_select_card", "select_card")]
        self.assertTrue(select_actions, f"Expected a combat_select_card call, got: {posted}")
        self.assertEqual(select_actions[0].get("card_index", select_actions[0].get("index")), 1)

    def test_11_continue_and_cold_cache_do_not_skip_card_reward(self):
        """
        Regression for F12 saved-run reload skipping card reward:
        1) When a prior process entered card_reward on floor 12 and exited before resolving it,
           restoring cache into a fresh process starting at rewards must NOT increment
           skipped_card_rewards_count or proceed without claiming the card reward.
        2) Clicking Continue on menu must clear per-floor skip flags, while an explicit
           injected skip on pack 1 of 2 must still advance cleanly to pack 2.
        """
        cache = SessionCache(self.cache_path)
        cache.sync_seed("QK5KDFJD2L75")
        run_history["seed"] = "QK5KDFJD2L75"
        run_history["character"] = "The Silent"
        run_history["floor"] = 12
        run_history["skipped_card_rewards_floor"] = 12
        run_history["skipped_card_rewards_count"] = 0
        run_history["last_claimed_card_items_count"] = 1
        run_history["entered_card_reward_screen"] = True
        autoplay.save_run_history_to_cache(cache, save=True)

        # Simulate cold CLI startup after save reload directly onto floor 12 rewards
        reset_run_history()
        autoplay.restore_run_history_from_cache(cache)
        self.assertIsNone(run_history.get("last_claimed_card_items_count"))
        self.assertFalse(bool(run_history.get("entered_card_reward_screen")))

        rewards_state = {
            "state_type": "rewards",
            "floor": 12,
            "player": {"character": "The Silent", "hp": 36, "max_hp": 70, "potions": [], "relics": []},
            "rewards": {
                "can_proceed": True,
                "items": [{"type": "card", "index": 0, "name": "Card Reward"}],
            },
        }
        posted = []
        handle_rewards(rewards_state, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1])
        self.assertEqual(posted, [{"action": "claim_reward", "index": 0}])

        # Genuine injected skip on pack 1 of 2 increments skipped_card_rewards_count without double counting
        run_history["skipped_card_rewards_count"] = 0
        run_history["skipped_card_rewards_floor"] = 12
        card_state = {
            "state_type": "card_reward",
            "floor": 12,
            "player": {"character": "The Silent", "hp": 36, "max_hp": 70, "relics": []},
            "card_reward": {
                "can_skip": True,
                "cards": [_make_card("POISONED_STAB", "Poisoned Stab", idx=0, desc="Deal 6 damage. Apply 3 Poison.")],
            },
        }
        cache.set_combat_decision("card_reward", "active", {"decision": "skip"})
        posted_skip = []
        handle_card_reward(card_state, api_post_fn=lambda p: (posted_skip.append(p), {"status": "ok"})[1], yield_for_agent=True, session_cache=cache)
        self.assertEqual(posted_skip[0]["action"], "skip_card_reward")
        self.assertEqual(run_history["skipped_card_rewards_count"], 1)
        self.assertIsNone(run_history.get("last_claimed_card_items_count"))

        # Next rewards poll with 2 packs claims pack 2 (index 1), not pack 1 and not proceed
        two_pack_rewards = {
            "state_type": "rewards",
            "floor": 12,
            "player": {"character": "The Silent", "hp": 36, "max_hp": 70, "potions": [], "relics": []},
            "rewards": {
                "can_proceed": True,
                "items": [
                    {"type": "card", "index": 0, "name": "Card Reward 1"},
                    {"type": "card", "index": 1, "name": "Card Reward 2"},
                ],
            },
        }
        posted_two = []
        handle_rewards(two_pack_rewards, api_post_fn=lambda p: (posted_two.append(p), {"status": "ok"})[1])
        self.assertEqual(posted_two, [{"action": "claim_reward", "index": 1}])

        # Menu Continue clears prior floor skip counter so reloading a skipped pack re-prompts cleanly
        menu_state = {
            "state_type": "menu",
            "menu_screen": "main",
            "options": ["continue", "quit"],
            "seed": "QK5KDFJD2L75",
            "act": 1,
            "floor": 12,
        }
        cache.set_combat_decision("menu", "active", {"decision": "continue", "model": "Gemini 4"})
        posted_menu = []
        autoplay.dispatch_state(
            menu_state,
            api_post_fn=lambda p: (posted_menu.append(p), {"status": "ok"})[1],
            session_cache=cache,
            yield_for_agent=True,
            autonomy_mode="full_auto",
            combat_mode="smart",
            api_get_fn=lambda _p="": menu_state,
        )
        self.assertEqual(posted_menu, [{"action": "menu_select", "option": "continue"}])
        self.assertEqual(run_history.get("skipped_card_rewards_count"), 0)
        self.assertEqual(run_history.get("skipped_card_rewards_floor"), -1)

    def test_12_shiv_generators_emit_shiv_steps_and_respect_hand_cap(self):
        """
        Regression for combat_advisor Shiv generation omission & 10-card hand cap:
        1) Blade Dance+ on a 9-card hand must free space first, then emit SHIV play_card steps;
        2) Fan of Knives emits AoE SHIV play_card steps with target_id=None and counts damage.
        """
        enemy = _make_enemy("SPINY_TOAD_0", "Spiny Toad", hp=40, max_hp=80, dmg=0)
        blade_dance = _make_card(
            "BLADE_DANCE",
            "Blade Dance+",
            ctype="Skill",
            cost=1,
            desc="Add 4 Shivs into your Hand. Exhaust.",
            idx=0,
            target_type="Self",
            is_upgraded=True,
        )
        slice_card = _make_card("SLICE", "Slice", ctype="Attack", cost=0, desc="Deal 6 damage.", idx=1)
        neut = _make_card("NEUTRALIZE", "Neutralize", ctype="Attack", cost=0, desc="Deal 4 damage. Apply 1 Weak.", idx=2)
        defends = [
            _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=3 + i, target_type="Self")
            for i in range(6)
        ]
        hand9 = [blade_dance, slice_card, neut] + defends
        state9 = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy]},
            "player": {"character": "The Silent", "hp": 60, "max_hp": 70, "block": 0, "energy": 1, "hand": hand9},
        }
        adv9 = build_combat_advisor(state9)
        card_ids = [s.get("card_id") for s in adv9["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("BLADE_DANCE", card_ids)
        bd_idx = card_ids.index("BLADE_DANCE")
        # Both 0-cost cards must be played before Blade Dance+ so all 4 Shivs fit under the 10-card limit (9 -> 7 -> 6 + 4 = 10)
        self.assertLess(card_ids.index("SLICE"), bd_idx)
        self.assertLess(card_ids.index("NEUTRALIZE"), bd_idx)
        shiv_steps = [s for s in adv9["recommended_sequence"] if s.get("card_id") == "SHIV"]
        self.assertEqual(len(shiv_steps), 4)
        self.assertTrue(all(s.get("target_id") == "SPINY_TOAD_0" for s in shiv_steps))

        # Fan of Knives grants AoE Shivs and emits 4 untargeted (AllEnemies) SHIV steps
        boss = _make_enemy("THE_INSATIABLE_0", "The Insatiable", hp=200, max_hp=341, dmg=0)
        fan = _make_card(
            "FAN_OF_KNIVES",
            "Fan of Knives",
            ctype="Power",
            cost=0,
            desc="Shivs now hit ALL enemies. Add 4 Shivs into your Hand.",
            idx=0,
            target_type="Self",
        )
        state_fan = {
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [boss]},
            "player": {"character": "The Silent", "hp": 49, "max_hp": 70, "block": 0, "energy": 0, "hand": [fan]},
        }
        adv_fan = build_combat_advisor(state_fan)
        fan_steps = [s for s in adv_fan["recommended_sequence"] if s.get("card_id") == "SHIV"]
        self.assertEqual(len(fan_steps), 4)
        self.assertTrue(all(s.get("target_id") is None for s in fan_steps))

    def test_13_vital_spark_tainted_models_skill_damage_penalty(self):
        """
        Regression for Act 2 F30 Infested Prism (VITAL_SPARK_POWER=3 + WEAK_POWER):
        Every Skill adds 3 Tainted (+2 dmg per weakened hit -> +6 per Skill on x3 multi-hit!).
        Double Defend + Blade Dance+ gives est_unblocked=20 (NOT false 2!), avoiding suicidal Skill spam.
        """
        prism = _make_enemy(
            "INFESTED_PRISM_0",
            "Infested Prism",
            hp=73,
            max_hp=171,
            dmg=4,
            hits=3,
            statuses=[
                {"id": "VITAL_SPARK_POWER", "name": "Vital Spark", "amount": 3},
                {"id": "WEAK_POWER", "name": "Weak", "amount": 1},
            ],
        )
        hand = [
            _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block. Gain 3 Tainted.", idx=0, target_type="Self"),
            _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block. Gain 3 Tainted.", idx=1, target_type="Self"),
            _make_card("BLADE_DANCE", "Blade Dance+", ctype="Skill", cost=1, desc="Add 4 Shivs into your Hand. Gain 3 Tainted. Exhaust.", idx=2, target_type="Self", is_upgraded=True),
            _make_card("TRACKING", "Tracking+", ctype="Power", cost=1, desc="Weak enemies take 50% more damage from your Attacks.", idx=3, target_type="Self", is_upgraded=True),
            _make_card("NOXIOUS_FUMES", "Noxious Fumes", ctype="Power", cost=1, desc="At the start of your turn, apply 2 Poison to ALL enemies.", idx=4, target_type="Self"),
        ]
        adv = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [prism]},
            "player": {"character": "The Silent", "hp": 31, "max_hp": 70, "block": 0, "energy": 3, "hand": hand},
        })
        rec_cids = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertLess(rec_cids.count("DEFEND_SILENT"), 2)
        self.assertGreaterEqual(adv["est_unblocked"], 12)
        self.assertTrue(any("Vital Spark" in w for w in adv["warnings"]))

    def test_14_insatiable_sandpit_1_forces_frantic_escape(self):
        """
        Regression for Act 2 F33 The Insatiable (SANDPIT_POWER=1):
        If the boss survives the turn with Sandpit=1, ending turn without playing Frantic Escape is fatal,
        so recommended_sequence must include FRANTIC_ESCAPE and emit a Sandpit=1 CRITICAL warning.
        """
        boss = _make_enemy(
            "THE_INSATIABLE_0",
            "The Insatiable",
            hp=79,
            max_hp=341,
            dmg=12,
            hits=2,
            statuses=[{"id": "SANDPIT_POWER", "name": "Sandpit", "amount": 1}],
        )
        hand = [
            _make_card("DEFEND_SILENT", "Defend+", ctype="Skill", cost=1, desc="Gain 10 Block.", idx=0, target_type="Self", is_upgraded=True),
            _make_card("FRANTIC_ESCAPE", "Frantic Escape", ctype="Status", cost=1, desc="Get farther away. Increase Sandpit by 1. Increase the cost of this card by 1.", idx=1, target_type="Self"),
            _make_card("SUCKER_PUNCH", "Sucker Punch+", ctype="Attack", cost=1, desc="Deal 14 damage. Apply 2 Weak.", idx=2, is_upgraded=True),
            _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 7 Block.", idx=3, target_type="Self"),
            _make_card("DEFLECT", "Deflect", ctype="Skill", cost=0, desc="Gain 6 Block.", idx=4, target_type="Self"),
        ]
        adv = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 6, "is_play_phase": True, "enemies": [boss]},
            "player": {
                "character": "The Silent",
                "hp": 16,
                "max_hp": 70,
                "block": 0,
                "energy": 3,
                "statuses": [{"id": "DEXTERITY_POWER", "name": "Dexterity", "amount": 2}],
                "hand": hand,
            },
        })
        rec_cids = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("FRANTIC_ESCAPE", rec_cids)
        self.assertLess(adv["est_unblocked"], 16)
        self.assertTrue(any("Sandpit=1 CRITICAL" in w for w in adv["warnings"]))

    def test_15_ovicopter_minion_leader_kill_grants_guaranteed_lethal(self):
        """
        Regression for Act 2 F29 Ovicopter + Hatchling x3 (MINION_POWER):
        Killing non-minion leader Ovicopter immediately ends combat before minions act,
        even with block=0; must report has_guaranteed_lethal=True, est_unblocked=0, and target OVICOPTER_0.
        """
        ovi = _make_enemy("OVICOPTER_0", "Ovicopter", hp=48, max_hp=132, dmg=6)
        eggs = [
            _make_enemy(
                f"TOUGH_EGG_{i}",
                "Hatchling",
                hp=20,
                max_hp=20,
                dmg=5,
                statuses=[{"id": "MINION_POWER", "name": "Minion", "amount": 1}],
            )
            for i in range(3)
        ]
        hand = [
            _make_card("SKEWER", "Skewer+", ctype="Attack", cost="X", desc="Deal 15 damage X times.", idx=0, is_upgraded=True),
            _make_card("SLICE", "Slice", ctype="Attack", cost=0, desc="Deal 7 damage.", idx=1),
            _make_card("PREDATOR", "Predator", ctype="Attack", cost=2, desc="Deal 16 damage. Next turn, draw 2 cards.", idx=2),
        ]
        adv = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [ovi] + eggs},
            "player": {"character": "The Silent", "hp": 59, "max_hp": 70, "block": 0, "energy": 3, "hand": hand},
        })
        self.assertTrue(adv["has_guaranteed_lethal"])
        self.assertEqual(adv["est_unblocked"], 0)
        targets = [s.get("target_id") for s in adv["lethal_sequence"] if s.get("action") == "play_card"]
        self.assertTrue(targets and all(t == "OVICOPTER_0" for t in targets))

    def test_16_full_potion_belt_does_not_waste_swift_potion_on_zero_incoming_hallway(self):
        """
        Regression for Act 2 F21 Spiny Toad:
        With potion belt full (2/2), normal hallway combat at 54/70 HP with Incoming=0 and
        DPS Race=False must NOT consume Swift Potion (q=70).
        """
        gamblers = {
            "slot": 0,
            "id": "GAMBLERS_BREW",
            "name": "Gambler's Brew",
            "description": "Discard any number of cards, then draw that many.",
            "can_use_in_combat": True,
            "target_type": "Self",
        }
        swift = {
            "slot": 1,
            "id": "SWIFT_POTION",
            "name": "Swift Potion",
            "description": "Draw 3 cards.",
            "can_use_in_combat": True,
            "target_type": "Self",
        }
        enemy = _make_enemy("SPINY_TOAD_0", "Spiny Toad", hp=124, max_hp=124, dmg=0)
        hand = [_make_card("LEG_SWEEP", "Leg Sweep", ctype="Skill", cost=2, desc="Apply 2 Weak. Gain 11 Block.", idx=0)]
        state = {
            "state_type": "monster",
            "act": 2,
            "floor": 21,
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy]},
            "player": {
                "character": "The Silent",
                "hp": 54,
                "max_hp": 70,
                "block": 0,
                "energy": 4,
                "stars": 0,
                "max_potions": 2,
                "hand": hand,
                "potions": [gamblers, swift],
            },
        }
        posted = []
        res = _decide_combat_potions(
            state=state,
            player=state["player"],
            alive_enemies=[enemy],
            attack_target=enemy,
            target_id="SPINY_TOAD_0",
            hand=hand,
            energy=4,
            stars=0,
            unblocked=0,
            effective_block=0,
            hand_status_dmg=0,
            round_num=1,
            is_dps_race=False,
            has_enrage_enemy=False,
            has_fogmog_alive=False,
            can_attack=True,
            is_lethal_primary=False,
            yield_for_agent=False,
            allow_proactive_potions=True,
            session_cache=None,
            api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
            enemy_priority_fn=lambda _e: 10,
            is_minion_fn=lambda _e: False,
            enemy_threats={"SPINY_TOAD_0": 0},
            enemy_will_die_before_attack_fn=lambda _e: False,
        )
        self.assertIsNone(res)
        self.assertEqual(posted, [])

    def test_17_poison_lethal_skips_overkill_attacks(self):
        """
        Regression for overkill attacks when enemy Poison already guarantees pre-attack lethal:
        1) With leader Poison >= HP (even with Shuriken or MINION_POWER ally alive), advisor and
           beam search return [End Turn] without playing Blade Dance+ / Strike / Shivs;
        2) handle_combat ends turn directly even on an 8-card hand with free 0-cost Attacks;
        3) In a 2-enemy fight, extra Shivs from Blade Dance+ do not spill onto a Poison-doomed ally.
        """
        from sts2_auto.core.combat_engine import beam_search_best_turn_action

        # Case 1: Leader dying to Poison + MINION_POWER Hatchling + Shuriken(counter=2) + Blade Dance+ / Strike
        leader_poisoned = _make_enemy(
            "OVICOPTER_0",
            "Ovicopter",
            hp=6,
            max_hp=132,
            dmg=12,
            statuses=[{"id": "POISON_POWER", "name": "Poison", "amount": 8}],
        )
        minion = _make_enemy(
            "TOUGH_EGG_0",
            "Hatchling",
            hp=20,
            max_hp=20,
            dmg=5,
            statuses=[{"id": "MINION_POWER", "name": "Minion", "amount": 1}],
        )
        bd_plus = _make_card(
            "BLADE_DANCE",
            "Blade Dance+",
            ctype="Skill",
            cost=1,
            desc="Add 4 Shivs into your Hand. Exhaust.",
            idx=0,
            target_type="Self",
            is_upgraded=True,
        )
        strike = _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 7 damage.", idx=1)
        slice_c = _make_card("SLICE", "Slice", ctype="Attack", cost=0, desc="Deal 7 damage.", idx=2)
        adv = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [leader_poisoned, minion]},
            "player": {
                "character": "The Silent",
                "hp": 40,
                "max_hp": 70,
                "block": 5,
                "energy": 3,
                "relics": [{"id": "SHURIKEN", "name": "Shuriken", "counter": 2}],
                "hand": [bd_plus, strike, slice_c],
            },
        })
        self.assertTrue(adv["has_guaranteed_lethal"])
        self.assertEqual([s["action"] for s in adv["recommended_sequence"]], ["end_turn"])
        self.assertEqual([s["action"] for s in adv["lethal_sequence"]], ["end_turn"])

        # Direct beam search must also hold (0 card plays) rather than farming Shuriken/minion kills
        bs_card, _, _, bs_trace, _ = beam_search_best_turn_action(
            hand=[bd_plus, strike, slice_c],
            energy=3,
            stars=0,
            player={
                "character": "The Silent",
                "hp": 40,
                "max_hp": 70,
                "block": 5,
                "relics": [{"id": "SHURIKEN", "name": "Shuriken", "counter": 2}],
            },
            alive_enemies=[leader_poisoned, minion],
            enemy_threats={"OVICOPTER_0": 0, "TOUGH_EGG_0": 5},
            enemy_priority_fn=lambda e: 100 if e.get("entity_id") == "OVICOPTER_0" else 10,
            is_minion_fn=lambda e: e.get("entity_id") == "TOUGH_EGG_0",
            effective_block=5,
            hand_status_dmg=0,
        )
        self.assertIsNone(bs_card)
        self.assertEqual(bs_trace, [])

        # Case 2: handle_combat with 8-card hand (including Blade Dance+ & Shiv) must still end_turn immediately
        hand8 = [bd_plus, _make_card("SHIV", "Shiv", ctype="Attack", cost=0, desc="Deal 4 damage. Exhaust.", idx=1)] + [
            _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 7 damage.", idx=2 + i)
            for i in range(6)
        ]
        posted_hc = []
        handle_combat(
            {
                "state_type": "monster",
                "battle": {"round": 3, "is_play_phase": True, "enemies": [leader_poisoned]},
                "player": {"character": "The Silent", "hp": 50, "max_hp": 70, "block": 0, "energy": 3, "hand": hand8},
            },
            api_post_fn=lambda p: (posted_hc.append(p), {"status": "ok"})[1],
            yield_for_agent=False,
        )
        self.assertEqual(posted_hc, [{"action": "end_turn"}])

        # Case 3: 2-enemy fight where Enemy A (hp=8) dies in 2 Shivs and Enemy B (hp=5, poison=8) is Poison-doomed:
        # Blade Dance+ must stop emitting Shivs after Enemy A dies rather than spilling onto Enemy B.
        enemy_a = _make_enemy("EXOSKELETON_0", "Exoskeleton", hp=8, max_hp=24, dmg=6)
        enemy_b = _make_enemy(
            "EXOSKELETON_1",
            "Exoskeleton",
            hp=5,
            max_hp=24,
            dmg=6,
            statuses=[{"id": "POISON_POWER", "name": "Poison", "amount": 8}],
        )
        adv2 = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [enemy_a, enemy_b]},
            "player": {"character": "The Silent", "hp": 50, "max_hp": 70, "block": 0, "energy": 1, "hand": [bd_plus]},
        })
        self.assertTrue(adv2["has_guaranteed_lethal"])
        shiv_targets = [s.get("target_id") for s in adv2["lethal_sequence"] if s.get("card_id") == "SHIV"]
        self.assertEqual(len(shiv_targets), 2)
        self.assertTrue(all(tid == "EXOSKELETON_0" for tid in shiv_targets))

    def test_18_touch_of_insanity_make_free_yield_and_heuristic_cost_priority(self):
        """
        Regression for Act 2 F24 Touch of Insanity ('choose a card to make free.'):
        1) yield_for_agent=True must yield COMBAT_HAND_SELECT_DECISION when >=2 non-starter functional cards exist.
        2) yield_for_agent=False heuristic fallback must prioritize high-cost Pinpoint (3E) over 1E Noxious Fumes+.
        """
        from sts2_auto.core.event_engine import handle_hand_select

        cards = [
            _make_card("PINPOINT", "Pinpoint", ctype="Attack", cost=3, desc="Deal 15 damage. Costs 1 less for each Skill played this turn.", idx=0),
            _make_card("NOXIOUS_FUMES", "Noxious Fumes+", ctype="Power", cost=1, desc="At the start of your turn, apply 3 Poison to ALL enemies.", idx=1, is_upgraded=True),
            _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2),
        ]
        state = {
            "state_type": "hand_select",
            "player": {"character": "The Silent", "hp": 40, "max_hp": 70, "energy": 3, "deck": cards},
            "hand_select": {
                "prompt": "Choose a card to make free.",
                "mode": "select",
                "min_select": 1,
                "max_select": 1,
                "cards": cards,
                "selected_cards": [],
            },
        }
        yielded = handle_hand_select(state, api_post_fn=lambda p: {"status": "ok"}, yield_for_agent=True)
        self.assertIsInstance(yielded, dict)
        self.assertEqual(yielded.get("status"), "YIELD_FOR_AGENT")
        self.assertEqual(yielded.get("yield_type"), "COMBAT_HAND_SELECT_DECISION")

        posted = []
        handle_hand_select(state, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1], yield_for_agent=False)
        select_calls = [p for p in posted if p.get("action") == "combat_select_card"]
        self.assertEqual(len(select_calls), 1)
        self.assertEqual(select_calls[0].get("card_index"), 0)

    def test_sly_detection_does_not_treat_temporary_sly_granters_as_intrinsic(self):
        cards = [
            _make_card("HAND_TRICK", "Hand Trick", ctype="Skill", desc="Gain 7 Block. Add Sly to a Skill in your Hand this turn.", idx=0),
            _make_card("MASTER_PLANNER", "Master Planner", ctype="Power", desc="When you play a Skill, it gains Sly.", idx=1),
            _make_card("STRIKE_SILENT", "Strike", desc="Deal 6 damage.", idx=2),
        ]
        for card in cards[:2]:
            card["keywords"] = [{"name": "Sly"}]

        def select_one(pool):
            posted = []
            handle_hand_select(
                {
                    "state_type": "hand_select",
                    "player": {"character": "The Silent", "hp": 40, "max_hp": 70, "hand": pool},
                    "hand_select": {
                        "prompt": "Discard a card.",
                        "mode": "select",
                        "min_select": 1,
                        "max_select": 1,
                        "cards": pool,
                        "selected_cards": [],
                    },
                },
                api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
                yield_for_agent=False,
            )
            return next(p["card_index"] for p in posted if p.get("action") == "combat_select_card")

        self.assertEqual(select_one(cards), 2)

        reflex = _make_card("REFLEX", "Reflex", ctype="Skill", desc="Discard this card.", idx=0)
        granted_sly = _make_card("DEFLECT", "Deflect", ctype="Skill", desc="Sly. Gain 5 Block.", idx=0)
        strike = _make_card("STRIKE_SILENT", "Strike", desc="Deal 6 damage.", idx=1)
        self.assertEqual(select_one([reflex, strike]), 0)
        self.assertEqual(select_one([granted_sly, strike]), 0)

    def test_19_pinpoint_dynamic_cost_reduction_in_advisor_and_executor(self):
        """
        Regression for Act 1 F14 & Act 2 F19 Pinpoint:
        1) Beam Search models Skill-based dynamic cost reduction for Pinpoint (Bubble Bubble + Pinpoint double kill).
        2) CombatSequenceExecutor accepts dynamically reduced cost (2 <= 3) without ACTION_OR_RESOURCE_MISMATCH.
        """
        from sts2_auto.core.session_cache import SessionCache
        from sts2_auto.core.turn_planner import execute_turn_plan_step
        import tempfile

        enemies = [
            _make_enemy("INKLET_0", "Inklet", hp=17, max_hp=18, dmg=9),
            _make_enemy("INKLET_1", "Inklet", hp=8, max_hp=14, dmg=4, statuses=[{"id": "POISON_POWER", "name": "Poison", "amount": 4}]),
            _make_enemy("INKLET_2", "Inklet", hp=14, max_hp=15, dmg=9),
        ]
        hand = [
            _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0),
            _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
            _make_card("BUBBLE_BUBBLE", "Bubble Bubble", ctype="Skill", cost=1, desc="If the enemy has Poison, apply 9 Poison.", idx=2),
            _make_card("PINPOINT", "Pinpoint", ctype="Attack", cost=3, desc="Deal 15 damage. Costs 1 less [silent_energy_icon.png] for each Skill played this turn.", idx=3),
            _make_card("NOXIOUS_FUMES", "Noxious Fumes", ctype="Power", cost=1, desc="At the start of your turn, apply 2 Poison to ALL enemies.", idx=4),
        ]
        adv = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": enemies},
            "player": {"character": "The Silent", "hp": 65, "max_hp": 70, "block": 0, "energy": 3, "hand": hand},
        })
        rec_cids = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(rec_cids, ["BUBBLE_BUBBLE", "PINPOINT"])
        self.assertEqual(adv["est_unblocked"], 9)

        with tempfile.TemporaryDirectory() as td:
            sc = SessionCache(cache_path=os.path.join(td, "cache.json"))
            sc.set_combat_decision("combat_turn_plan", "active", {
                "steps": [{"action": "play_card", "card_id": "PINPOINT", "current_cost": 3, "target_id": "INKLET_2"}],
                "source": "advisor",
                "round": 2,
            })
            live_pinpoint = _make_card("PINPOINT", "Pinpoint", ctype="Attack", cost=2, desc="Deal 15 damage. Costs 1 less for each Skill played this turn.", idx=0)
            state_live = {
                "battle": {"is_play_phase": True, "in_card_play": False, "round": 2, "enemies": [enemies[2]]},
                "player": {"hp": 65, "max_hp": 70, "block": 0, "energy": 2, "stars": 0, "hand": [live_pinpoint]},
            }
            calls = []
            res = execute_turn_plan_step(state_live, api_post_fn=lambda p: (calls.append(p), {"status": "ok"})[1], session_cache=sc)
            self.assertEqual(res, {"kind": "STEP"})
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0].get("action"), "play_card")

    def test_20_noxious_fumes_no_immediate_poison_and_targeted_block_vs_eot_hazards(self):
        """
        Regression for Act 2 F24 Noxious Fumes+ immediate-poison miscalculation & Act 1 F8 R10 Leg Sweep vs Infections:
        1) Noxious Fumes+ must return (0, 0, False) from estimate_card_poison.
        2) When all enemies are Poison-doomed but hand holds end-of-turn Infections, targeted Block (Leg Sweep) must still play.
        """
        from sts2_auto.core.combat_engine import estimate_card_poison

        nf_plus = _make_card("NOXIOUS_FUMES", "Noxious Fumes+", ctype="Power", cost=0, desc="At the start of your turn, apply 3 Poison to ALL enemies.", idx=0, is_upgraded=True)
        self.assertEqual(estimate_card_poison(nf_plus), (0, 0, False))

        doomed_wriggler = _make_enemy("WRIGGLER_0", "Wriggler", hp=1, max_hp=22, dmg=11, statuses=[{"id": "POISON_POWER", "name": "Poison", "amount": 9}])
        hand_inf = [
            _make_card("INFECTION", "Infection", ctype="Status", cost=0, desc="Unplayable. At the end of your turn, if this is in your Hand, take 3 damage.", idx=0, can_play=False),
            _make_card("INFECTION", "Infection", ctype="Status", cost=0, desc="Unplayable. At the end of your turn, if this is in your Hand, take 3 damage.", idx=1, can_play=False),
            _make_card("INFECTION", "Infection", ctype="Status", cost=0, desc="Unplayable. At the end of your turn, if this is in your Hand, take 3 damage.", idx=2, can_play=False),
            _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 7 Block.", idx=3),
            _make_card("LEG_SWEEP", "Leg Sweep", ctype="Skill", cost=2, desc="Apply 2 Weak. Gain 13 Block.", idx=4),
        ]
        adv = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 10, "is_play_phase": True, "enemies": [doomed_wriggler]},
            "player": {"character": "The Silent", "hp": 34, "max_hp": 70, "block": 0, "energy": 3, "statuses": [{"id": "DEXTERITY_POWER", "name": "Dexterity", "amount": 2}], "hand": hand_inf},
        })
        rec_cids = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("LEG_SWEEP", rec_cids)
        self.assertEqual(adv["est_unblocked"], 0)

    def test_live_r25_foul_potion_weak_emergency_and_vuln_no_atk(self):
        """Regressions from live log_batch_1.log (2026-12-30):
        1) FOUL_POTION must NEVER be thrown proactively (12 self-damage & loses +100G / Fake Merchant trade).
        2) Playable Neutralize Weak + Defends must tighten effective_unblocked_after_hand via pure-Beam check,
           preventing false lethal panic dumps of Entropic Brew (e.g. Waterfall Giant R8: 35 -> 26 - 20 = 6 < 14 HP).
        3) Pure Vulnerable Potion must NOT fire on a 0-playable-Attack hand (e.g. Tunneler R4 after Deadly Poison+).
        """
        # 1) Thieving Hopper R1: HP 49/76, Incoming 19, Foul Potion must stay held
        foul_pot = {
            "slot": 0, "id": "FOUL_POTION", "name": "Foul Potion",
            "can_use_in_combat": True, "target_type": "TargetedNoCreature",
            "description": "Deal 12 damage to ALL players and enemies. Can be thrown at the Merchant for 100 Gold instead.",
        }
        hopper = _make_enemy("THIEVING_HOPPER_0", "Thieving Hopper", hp=80, max_hp=80, dmg=19)
        posted_foul = []
        handle_combat(
            {
                "state_type": "monster",
                "battle": {"round": 1, "is_play_phase": True, "enemies": [hopper]},
                "player": {
                    "character": "The Silent", "hp": 49, "max_hp": 76, "block": 0, "energy": 3,
                    "hand": [
                        _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0),
                        _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1),
                    ],
                    "potions": [foul_pot],
                },
            },
            api_post_fn=lambda p: (posted_foul.append(p), {"status": "ok"})[1],
            allow_proactive_potions=True,
        )
        self.assertFalse(any(p.get("action") == "use_potion" for p in posted_foul))

        # 2) Waterfall Giant R8: HP 14/76, Incoming 35, Defend(10)+Defend(10)+Neutralize(Weak: 35->26) => 6 unblk (<14 HP)
        #    Must NOT falsely panic-fire Entropic Brew when allow_proactive_potions=False!
        entropic_pot = {
            "slot": 0, "id": "ENTROPIC_BREW", "name": "Entropic Brew",
            "can_use_in_combat": True, "target_type": "Self",
            "description": "Fill all your empty potion slots with random potions.",
        }
        wf_boss = _make_enemy("WATERFALL_GIANT_0", "Waterfall Giant", hp=120, max_hp=250, dmg=35)
        posted_wf = []
        handle_combat(
            {
                "state_type": "boss",
                "battle": {"round": 8, "is_play_phase": True, "enemies": [wf_boss]},
                "player": {
                    "character": "The Silent", "hp": 14, "max_hp": 76, "block": 0, "energy": 2,
                    "statuses": [{"id": "DEXTERITY_POWER", "name": "Dexterity", "amount": 5}],
                    "hand": [
                        _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 10 Block.", idx=0),
                        _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 10 Block.", idx=1),
                        _make_card("NEUTRALIZE", "Neutralize", ctype="Attack", cost=0, desc="Deal 3 damage. Apply 1 Weak.", idx=2, target_type="AnyEnemy"),
                    ],
                    "potions": [entropic_pot],
                },
            },
            api_post_fn=lambda p: (posted_wf.append(p), {"status": "ok"})[1],
            allow_proactive_potions=False,
        )
        self.assertFalse(any(p.get("action") == "use_potion" for p in posted_wf))

        # 3) Tunneler R4: 0 playable Attacks in hand -> Vulnerable Potion must NOT be wasted
        vuln_pot = {
            "slot": 0, "id": "VULNERABLE_POTION", "name": "Vulnerable Potion",
            "can_use_in_combat": True, "target_type": "AnyEnemy",
            "description": "Apply 3 Vulnerable.",
        }
        tunneler = _make_enemy("TUNNELER_0", "Tunneler", hp=67, max_hp=90, dmg=28)
        posted_vuln = []
        handle_combat(
            {
                "state_type": "monster",
                "battle": {"round": 4, "is_play_phase": True, "enemies": [tunneler]},
                "player": {
                    "character": "The Silent", "hp": 61, "max_hp": 76, "block": 0, "energy": 2,
                    "hand": [
                        _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 8 Block.", idx=0),
                        _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 8 Block.", idx=1),
                    ],
                    "potions": [vuln_pot],
                },
            },
            api_post_fn=lambda p: (posted_vuln.append(p), {"status": "ok"})[1],
            allow_proactive_potions=True,
        )
        self.assertFalse(any(p.get("action") == "use_potion" for p in posted_vuln))

    def test_shiv_strength_and_atk3_relic_no_double_counting(self):
        """Regressions from headless_sampler --audit-anomalies (2026-12-30):
        1) silent_a10_p3_0004 F29 R3 (TENDER_POWER): Shiv in hand already bakes Strength (-5)
           and Accuracy (+6) into 'Deal 5 damage.'; estimate_card_damage must NOT add Strength again.
        2) silent_a10_p3_0003 F17 R3/R6/R10 (ORNAMENTAL_FAN): mid-turn replan with counter=2 and
           attacks_played_this_turn=2 must NOT double-count (2+2+1=5%3!=0); playing 1 more Attack
           must trigger Ornamental Fan (+4 Block) -> est_unblocked drops 20 -> 16!
        """
        from sts2_auto.core.combat_engine import beam_search_best_turn_action, estimate_card_damage

        shiv = _make_card("SHIV", "Shiv", ctype="Attack", cost=0, desc="Deal 5 damage. Exhaust.", idx=0)
        p_tender = {
            "character": "The Silent", "hp": 45, "max_hp": 70, "block": 0, "energy": 2,
            "statuses": [
                {"id": "TENDER_POWER", "name": "Tender", "amount": 1},
                {"id": "ACCURACY_POWER", "name": "Accuracy", "amount": 6},
                {"id": "STRENGTH_POWER", "name": "Strength", "amount": -5},
            ],
        }
        self.assertEqual(estimate_card_damage(shiv, current_energy=2, player=p_tender), 5)

        vantom = _make_enemy("VANTOM_0", "Vantom", hp=174, max_hp=200, dmg=30)
        p_fan = {
            "character": "The Silent", "hp": 74, "max_hp": 74, "block": 10, "energy": 0,
            "attacks_played_this_turn": 2,
            "relics": [{"id": "ORNAMENTAL_FAN", "name": "Ornamental Fan", "counter": 2}],
        }
        bs_card, _, _, bs_trace, bs_unblk = beam_search_best_turn_action(
            hand=[_make_card("SHIV", "Shiv", ctype="Attack", cost=0, desc="Deal 4 damage. Exhaust.", idx=0)],
            energy=0,
            stars=0,
            player=p_fan,
            alive_enemies=[vantom],
            enemy_threats={"VANTOM_0": 30},
            enemy_priority_fn=lambda e: 0,
            is_minion_fn=lambda e: False,
            effective_block=10,
            hand_status_dmg=0,
            combat_state={"state_type": "boss", "battle": {"round": 3, "enemies": [vantom]}, "player": p_fan},
            _disable_crn=True,
        )
        self.assertIsNotNone(bs_card)
        self.assertEqual(bs_unblk, 16)

    def test_audit_v1_slow_putrefy_xcost_and_midturn_potion_cap(self):
        """Regressions from GCP 4,932-combat audit (2026-12-30):
        1) get_enemy_slow_stacks must use cards_played_this_turn when headless keeps static '10%' + amount=1.
        2) Regent X star_cost card in pool must not crash beam search with ValueError: int('X').
        3) PUTREFY against ARTIFACT=1 must strip Artifact with Weak and land Vulnerable (not Weak).
        4) Mid-turn enemy death changing _enc_sig must NOT wipe _potions_used_by_round cap.
        """
        from sts2_auto.core.combat_engine import beam_search_best_turn_action, get_enemy_slow_stacks

        # 1) Static headless SLOW template
        bygone = _make_enemy(
            "BYGONE_EFFIGY_0", "Bygone Effigy", hp=18, max_hp=120, dmg=25,
            statuses=[{"id": "SLOW", "name": "Slow", "amount": 1, "description": "Whenever you play a card, this enemy receives 10% more damage from Attacks this turn."}],
        )
        self.assertEqual(get_enemy_slow_stacks(bygone, {"cards_played_this_turn": 0}), 0)
        self.assertEqual(get_enemy_slow_stacks(bygone, {"cards_played_this_turn": 2}), 2)

        # 2) Regent X star_cost in hand/discard pool (Hidden Cache branch) must not crash
        p_rg = {
            "character": "The Regent", "hp": 50, "max_hp": 70, "block": 0, "energy": 3, "stars": 3,
            "draw_pile": [{"id": "STAR_X", "name": "StarX", "type": "Attack", "cost": "0", "star_cost": "X", "description": "Deal 5 damage X times."}],
        }
        en_rg = _make_enemy("E0", "Enemy", hp=80, max_hp=80, dmg=10)
        beam_search_best_turn_action(
            hand=[_make_card("HIDDEN_CACHE", "Hidden Cache", ctype="Skill", cost=1, desc="Gain 1 Star. Next turn gain 3 Stars.", idx=0, target_type="Self")],
            energy=3, stars=3, player=p_rg, alive_enemies=[en_rg], enemy_threats={"E0": 10},
            enemy_priority_fn=lambda e: 0, is_minion_fn=lambda e: False, effective_block=0, hand_status_dmg=0,
            _disable_crn=True,
        )

        # 3) PUTREFY against ARTIFACT=1: Weak is blocked by Artifact, Vulnerable lands -> incoming stays 17 (fatal at 5 HP, unblk=5)
        mk = _make_enemy(
            "MECHA_KNIGHT_0", "Mecha Knight", hp=51, max_hp=150, dmg=17,
            statuses=[{"id": "ARTIFACT", "name": "Artifact", "amount": 1}],
        )
        p_nb = {"character": "The Necrobinder", "hp": 5, "max_hp": 66, "block": 6, "energy": 3}
        _, _, _, _, nb_unblk = beam_search_best_turn_action(
            hand=[
                _make_card("PUTREFY", "Putrefy", ctype="Skill", cost=1, desc="Apply 2 Weak. Apply 2 Vulnerable. Exhaust.", idx=0),
                _make_card("DEFEND_NECROBINDER", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self"),
            ],
            energy=3, stars=0, player=p_nb, alive_enemies=[mk], enemy_threats={"MECHA_KNIGHT_0": 17},
            enemy_priority_fn=lambda e: 0, is_minion_fn=lambda e: False, effective_block=6, hand_status_dmg=0,
            _disable_crn=True,
        )
        self.assertEqual(nb_unblk, 6)  # 17 - (6 + 5) = 6 (NOT 12 - 11 = 1!)

        # 4) Mid-turn enemy death must NOT wipe per-round potion cap
        reset_run_history()
        run_history["_harvest_prev_round"] = 2
        run_history["_harvest_encounter_sig"] = "TWIG_M:27|LEAF_M:33|TWIG_S:8"
        run_history["_potions_used_by_round"] = {2: 1}
        posted_pots = []
        handle_combat(
            {
                "state_type": "monster",
                "battle": {
                    "round": 2, "is_play_phase": True,
                    "enemies": [
                        _make_enemy("TWIG_M", "Twig M", hp=27, max_hp=27, dmg=12),
                        _make_enemy("LEAF_M", "Leaf M", hp=33, max_hp=33, dmg=9),
                    ],
                },
                "player": {
                    "character": "Ironclad", "hp": 18, "max_hp": 80, "block": 0, "energy": 2,
                    "hand": [
                        _make_card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self"),
                        _make_card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self"),
                    ],
                    "potions": [{
                        "slot": 0, "id": "HEART_OF_IRON", "name": "Heart of Iron",
                        "can_use_in_combat": True, "target_type": "Self", "description": "Gain 7 Plating.",
                    }],
                },
            },
            api_post_fn=lambda p: (posted_pots.append(p), {"status": "ok"})[1],
            allow_proactive_potions=True,
        )
        self.assertFalse(any(p.get("action") == "use_potion" for p in posted_pots))

    def test_live_silent_fool_five_bugfixes(self):
        """
        Regressions from Silent A10 (HKKBL3CNRDFL) & Fool A10 (J14M7VN1QX78) live runs:
        1) _wait_for_live_state_after_action waits for Cho Firm block, Backflip block+draw & Prepared+ modal;
        2) --combat-mode heuristic auto-handles combat hand_select (no COMBAT_HAND_SELECT_DECISION yield);
        3) match_card_indices_by_id(..., prefer_plain=True) picks unupgraded/unenchanted Strike first;
        4) Weak Potion & Gambler's Brew held when unblocked==0 (not emergency);
        5) get_card_replay_count returns 0 for spent live GLAM while keeping active GLAM & permanent SPIRAL.
        """
        from sts2_auto.core.combat_engine import _wait_for_live_state_after_action
        from sts2_auto.core.context_compiler import match_card_indices_by_id
        from sts2_auto.core.draft_engine import get_card_replay_count

        # 1) Live state wait: Cho Firm ignores energy-only drop until block changes
        base_s = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("M_0", "Mawler", 70, 70, dmg=10)]},
            "player": {"hp": 54, "max_hp": 69, "block": 0, "energy": 3, "hand": [_make_card("CHO_FIRM", "Cho Firm", ctype="Skill", cost=1, desc="Gain 5 Block. If you have an Arrow, gain Block an additional time.", idx=0, target_type="Self")]},
        }
        polls_cf = iter([
            {"state_type": "monster", "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("M_0", "Mawler", 70, 70, dmg=10)]}, "player": {"hp": 54, "max_hp": 69, "block": 0, "energy": 2, "hand": []}},
            {"state_type": "monster", "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("M_0", "Mawler", 70, 70, dmg=10)]}, "player": {"hp": 54, "max_hp": 69, "block": 24, "energy": 2, "hand": []}},
        ])
        cf_calls = [0]

        def _cf_get():
            cf_calls[0] += 1
            return next(polls_cf)

        _wait_for_live_state_after_action(base_s, "play_card", base_s["player"]["hand"][0], timeout=0.95, poll_interval=0.01, api_get_fn=_cf_get)
        self.assertEqual(cf_calls[0], 2)

        # Backflip (block AND draw): waits until BOTH block and draw have updated
        bf_card = _make_card("BACKFLIP", "Backflip", ctype="Skill", cost=1, desc="Gain 5 Block. Draw 2 cards.", idx=0, target_type="Self")
        bf_s = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("M_0", "Mawler", 70, 70, dmg=10)]},
            "player": {"hp": 54, "max_hp": 69, "block": 0, "energy": 3, "draw_pile_count": 10, "hand": [bf_card]},
        }
        polls_bf = iter([
            {"state_type": "monster", "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("M_0", "Mawler", 70, 70, dmg=10)]}, "player": {"hp": 54, "max_hp": 69, "block": 0, "energy": 2, "draw_pile_count": 8, "hand": [bf_card, bf_card]}},
            {"state_type": "monster", "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("M_0", "Mawler", 70, 70, dmg=10)]}, "player": {"hp": 54, "max_hp": 69, "block": 5, "energy": 2, "draw_pile_count": 8, "hand": [bf_card, bf_card]}},
        ])
        bf_calls = [0]

        def _bf_get():
            bf_calls[0] += 1
            return next(polls_bf)

        _wait_for_live_state_after_action(bf_s, "play_card", bf_card, timeout=0.95, poll_interval=0.01, api_get_fn=_bf_get)
        self.assertEqual(bf_calls[0], 2)

        # Prepared+ (discard modal): does NOT exit merely because hand changed before hand_select opened
        prep_card = _make_card("PREPARED", "Prepared+", ctype="Skill", cost=0, desc="Draw 2 cards. Discard 2 cards.", idx=0, target_type="Self", is_upgraded=True)
        prep_s = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("M_0", "Hopper", 50, 50, dmg=10)]},
            "player": {"hp": 49, "max_hp": 76, "block": 0, "energy": 3, "draw_pile_count": 10, "hand": [prep_card]},
        }
        polls_prep = iter([
            {"state_type": "monster", "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("M_0", "Hopper", 50, 50, dmg=10)]}, "player": {"hp": 49, "max_hp": 76, "block": 0, "energy": 3, "draw_pile_count": 8, "hand": []}},
            {"state_type": "hand_select", "hand_select": {"cards": []}, "battle": {"round": 1, "is_play_phase": True, "enemies": []}, "player": {"hp": 49, "max_hp": 76, "block": 0, "energy": 3, "hand": []}},
        ])
        prep_calls = [0]

        def _prep_get():
            prep_calls[0] += 1
            return next(polls_prep)

        _wait_for_live_state_after_action(prep_s, "play_card", prep_card, timeout=0.95, poll_interval=0.01, api_get_fn=_prep_get)
        self.assertEqual(prep_calls[0], 2)

        # 2) heuristic combat mode auto-handles multi-select hand_select without yielding
        hs_state = {
            "state_type": "hand_select",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [_make_enemy("TH_0", "Thieving Hopper", 40, 40, dmg=10)]},
            "player": {"character": "The Silent", "hp": 49, "max_hp": 76, "block": 0, "energy": 3, "hand": []},
            "hand_select": {
                "prompt": "Choose 2 cards to Discard.",
                "mode": "simple_select",
                "min_select": 2,
                "max_select": 2,
                "is_multi_select": True,
                "cards": [
                    _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0),
                    _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
                    _make_card("LEG_SWEEP", "Leg Sweep", ctype="Skill", cost=2, desc="Apply 2 Weak. Gain 11 Block.", idx=2),
                ],
            },
        }
        hs_posted = []
        hs_tmp = os.path.join(tempfile.gettempdir(), f"sts2_hs_{os.getpid()}.json")
        try:
            hs_res = autoplay.dispatch_state(
                hs_state,
                api_post_fn=lambda p: (hs_posted.append(p), {"status": "ok"})[1],
                session_cache=SessionCache(hs_tmp),
                yield_for_agent=True,
                autonomy_mode="full_auto",
                combat_mode="heuristic",
                api_get_fn=lambda _p="": hs_state,
            )
        finally:
            if os.path.exists(hs_tmp):
                os.unlink(hs_tmp)
        self.assertNotEqual((hs_res or {}).get("kind"), "YIELD")
        self.assertTrue(any(p.get("action") == "combat_confirm_selection" for p in hs_posted))

        # 3) match_card_indices_by_id prefer_plain picks unupgraded/unenchanted Strike over Strike+ / enchanted Strike
        pool = [
            {"index": 0, "id": "STRIKE_SILENT", "name": "Strike+", "is_upgraded": True},
            {"index": 1, "id": "STRIKE_SILENT", "name": "Strike", "is_upgraded": False, "enchantment": "INSTINCT"},
            {"index": 2, "id": "STRIKE_SILENT", "name": "Strike", "is_upgraded": False},
        ]
        self.assertEqual(match_card_indices_by_id(pool, ["STRIKE_SILENT"], prefer_plain=True), [2])
        self.assertEqual(match_card_indices_by_id(pool, ["STRIKE_SILENT"], prefer_plain=False), [0])

        # 4) Potion guards: Weak Potion held when unblocked==0 (sleeping elite); Gambler's Brew held at unblocked==0
        reset_run_history()
        effigy = _make_enemy("BYGONE_EFFIGY_0", "Bygone Effigy", hp=127, max_hp=127, dmg=0)
        pot_posted = []
        handle_combat(
            {
                "state_type": "elite",
                "battle": {"round": 1, "is_play_phase": True, "enemies": [effigy]},
                "player": {
                    "character": "The Fool", "hp": 46, "max_hp": 69, "block": 0, "energy": 3,
                    "hand": [_make_card("STRIKE_FOOL", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0)],
                    "potions": [
                        {"slot": 0, "id": "WEAK_POTION", "name": "Weak Potion", "can_use_in_combat": True, "target_type": "AnyEnemy", "description": "Apply 3 Weak."},
                        {"slot": 1, "id": "GAMBLERS_BREW", "name": "Gambler's Brew", "can_use_in_combat": True, "target_type": "Self", "description": "Discard any number of cards, then draw that many."},
                    ],
                },
            },
            api_post_fn=lambda p: (pot_posted.append(p), {"status": "ok"})[1],
            allow_proactive_potions=True,
        )
        self.assertFalse(any(p.get("action") == "use_potion" for p in pot_posted))

        # 5) Spent live GLAM card returns 0 replay; active GLAM, draft GLAM & SPIRAL return 1
        spent_glam = {"id": "DEADLY_POISON", "enchantment": "GLAM", "can_play": True, "description": "Apply 7 Poison.", "keywords": [{"name": "Glam"}, {"name": "Replay"}]}
        active_glam = {"id": "DEADLY_POISON", "enchantment": "GLAM", "can_play": True, "description": "Apply 7 Poison. Replay 1.", "keywords": [{"name": "Glam"}, {"name": "Replay"}]}
        draft_glam = {"id": "DEADLY_POISON", "enchantment": "GLAM", "description": "Apply 7 Poison.", "keywords": [{"name": "Glam"}, {"name": "Replay"}]}
        spiral_card = {"id": "DEFEND_SILENT", "enchantment": "SPIRAL", "can_play": True, "description": "Gain 5 Block.", "keywords": [{"name": "Spiral"}, {"name": "Replay"}]}
        self.assertEqual(get_card_replay_count(spent_glam), 0)
        self.assertEqual(get_card_replay_count(active_glam), 1)
        self.assertEqual(get_card_replay_count(draft_glam), 1)
        self.assertEqual(get_card_replay_count(spiral_card), 1)

        # 6) Non-zero-cost attack card waits until energy drops even if enemy HP already changed
        sp_card = _make_card("SUCKER_PUNCH", "Sucker Punch", ctype="Attack", cost=1, desc="Deal 8 damage. Apply 1 Weak.", idx=0)
        sp_s = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("N_0", "Nibbit", 42, 42, dmg=13)]},
            "player": {"hp": 56, "max_hp": 70, "block": 10, "energy": 1, "hand": [sp_card]},
        }
        polls_sp = iter([
            {"state_type": "monster", "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("N_0", "Nibbit", 34, 42, dmg=9)]}, "player": {"hp": 56, "max_hp": 70, "block": 10, "energy": 1, "hand": []}},
            {"state_type": "monster", "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("N_0", "Nibbit", 34, 42, dmg=9)]}, "player": {"hp": 56, "max_hp": 70, "block": 10, "energy": 0, "hand": []}},
        ])
        sp_calls = [0]

        def _sp_get():
            sp_calls[0] += 1
            return next(polls_sp)

        _wait_for_live_state_after_action(sp_s, "play_card", sp_card, timeout=0.95, poll_interval=0.01, api_get_fn=_sp_get)
        self.assertEqual(sp_calls[0], 2)

    def test_r1_renumber_preserves_potion_cap_and_impaled_fifo(self):
        from sts2_auto.core import combat_engine as ce

        reset_run_history()
        # 1) Killing INKLET_1:13 renumbers INKLET_2:14 -> INKLET_1:14 on R1; must NOT wipe _potions_used_by_round!
        s1 = {
            "state_type": "monster",
            "floor": 15,
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [
                    _make_enemy("INKLET_0", "Inklet", 17, 17, dmg=6),
                    _make_enemy("INKLET_1", "Inklet", 13, 13, dmg=6),
                    _make_enemy("INKLET_2", "Inklet", 14, 14, dmg=6),
                ],
            },
            "player": {
                "character": "Regent",
                "hp": 7,
                "max_hp": 75,
                "block": 0,
                "energy": 3,
                "stars": 3,
                "hand": [_make_card("STRIKE_REGENT", "Strike", cost=1, desc="Deal 6 damage.", idx=0)],
                "potions": [
                    {"slot": 0, "id": "POWER_POTION", "name": "Power Potion", "description": "Choose 1 of 3 Power cards to add to your Hand.", "can_use_in_combat": True, "target_type": "Self"},
                    {"slot": 1, "id": "ENTROPIC_BREW", "name": "Entropic Brew", "description": "Fill all empty Potion slots with random Potions.", "can_use_in_combat": True, "target_type": "Self"},
                ],
            },
        }
        actions = []
        handle_combat(s1, api_post_fn=lambda p: (actions.append(p), {"status": "ok"})[1], allow_proactive_potions=True)
        self.assertEqual(ce.run_history.get("_potions_used_by_round"), {1: 1})
        s2 = {
            "state_type": "monster",
            "floor": 15,
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [
                    _make_enemy("INKLET_0", "Inklet", 17, 17, dmg=0),
                    _make_enemy("INKLET_1", "Inklet", 14, 14, dmg=6),
                ],
            },
            "player": {
                "character": "Regent",
                "hp": 7,
                "max_hp": 75,
                "block": 0,
                "energy": 0,
                "stars": 4,
                "hand": [],
                "potions": [
                    {"slot": 0, "id": "ENTROPIC_BREW", "name": "Entropic Brew", "description": "Fill all empty Potion slots with random Potions.", "can_use_in_combat": True, "target_type": "Self"},
                ],
            },
        }
        actions2 = []
        handle_combat(s2, api_post_fn=lambda p: (actions2.append(p), {"status": "ok"})[1], allow_proactive_potions=True)
        self.assertFalse(any(a.get("action") == "use_potion" for a in actions2))
        self.assertEqual(ce.run_history.get("_potions_used_by_round"), {1: 1})

        # 2) Impaled FIFO queue: shoot (3) -> Wah Ki 2 hits (1) -> 1-hit Dislodge visible; multi-enemy death clears safely!
        reset_run_history()
        t_en = _make_enemy("TUNNELER_0", "Tunneler", 72, 72, dmg=0)
        fshot = _make_card("FOOLISH_SHOT", "Foolish Shot", cost=1, desc="Shoot an Arrow to deal 15 damage.", idx=0)
        wah_ki = _make_card("WAH_KI", "Wah Ki", cost=1, desc="Deal 5 damage 2 times.", idx=1)
        ce._record_impaled_card_play(fshot, "TUNNELER_0", [t_en], energy=3)
        t_en["statuses"] = [{"id": "IMPALED_POWER", "name": "Impaled", "amount": 1}]
        self.assertEqual(ce._get_initial_impaled_countdown(t_en), 3)
        ce._record_impaled_card_play(wah_ki, "TUNNELER_0", [t_en], energy=2)
        self.assertEqual(ce._get_initial_impaled_countdown(t_en), 1)
        # Shooting a 2nd arrow onto [1] dislodges arrow #1 and queues [3]
        ce._record_impaled_card_play(fshot, "TUNNELER_0", [t_en], energy=2)
        self.assertEqual(ce._get_initial_impaled_countdown(t_en), 3)
        # Unknown enemy falls back safely to 3
        self.assertEqual(ce._get_initial_impaled_countdown(_make_enemy("OTHER_0", "Other", 50, 50, statuses=[{"id": "IMPALED_POWER", "amount": 1}])), 3)
        # Multi-enemy death clears tracked queues to guard against index renumbering
        s_m1 = {
            "state_type": "monster", "floor": 10,
            "battle": {"round": 1, "is_play_phase": True, "enemies": [
                _make_enemy("E_0", "A", 10, 10, dmg=0),
                _make_enemy("E_1", "B", 30, 30, dmg=0, statuses=[{"id": "IMPALED_POWER", "amount": 1}]),
                _make_enemy("E_2", "C", 30, 30, dmg=0, statuses=[{"id": "IMPALED_POWER", "amount": 1}]),
            ]},
            "player": {"character": "Fool", "hp": 60, "max_hp": 77, "block": 0, "energy": 0, "hand": []},
        }
        handle_combat(s_m1, api_post_fn=lambda p: {"status": "ok"})
        ce.run_history["_impaled_arrow_hits"] = {"E_1": [1], "E_2": [2]}
        s_m2 = {
            "state_type": "monster", "floor": 10,
            "battle": {"round": 1, "is_play_phase": True, "enemies": [
                _make_enemy("E_0", "B", 30, 30, dmg=0, statuses=[{"id": "IMPALED_POWER", "amount": 1}]),
                _make_enemy("E_1", "C", 30, 30, dmg=0, statuses=[{"id": "IMPALED_POWER", "amount": 1}]),
            ]},
            "player": {"character": "Fool", "hp": 60, "max_hp": 77, "block": 0, "energy": 0, "hand": []},
        }
        handle_combat(s_m2, api_post_fn=lambda p: {"status": "ok"})
        self.assertEqual(ce.run_history.get("_impaled_arrow_hits"), {})

    def test_wait_for_live_state_hand_add_and_zero_cost_attack_races(self):
        """
        Regressions from Silent A10 live run (ND496LDRRH5N):
        1) Blade Dance waits until generated Shivs actually enter hand (not just energy drop / Blade Dance removal);
        2) 0-cost Neutralize/Shiv waits for targeted enemy hp/block/status change (ignores unrelated stale block change);
        3) Attack into Thorns target waits until player block/hp also reflects Thorns self-damage.
        """
        from sts2_auto.core.combat_engine import _wait_for_live_state_after_action

        # 1) Blade Dance (Add 3 Shivs into your Hand. Exhaust.) ignores delayed Thorns block change + energy 1->0
        bd_card = _make_card("BLADE_DANCE", "Blade Dance", ctype="Skill", cost=1, desc="Add 3 Shivs into your Hand. Exhaust.", idx=0, target_type="Self")
        shiv_card = _make_card("SHIV", "Shiv", ctype="Attack", cost=0, desc="Deal 4 damage. Exhaust.", idx=1, target_type="AnyEnemy")
        strike_card = _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2, target_type="AnyEnemy")
        tp = _make_enemy("TOADPOLE_0", "Toadpole", 14, 20, dmg=8, statuses=[{"id": "THORNS", "amount": 2}])
        bd_before = {
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [tp]},
            "player": {"hp": 50, "max_hp": 70, "block": 5, "energy": 1, "hand": [bd_card, strike_card]},
        }
        polls_bd = iter([
            # Poll 1: Blade Dance spent energy (1->0), left hand, prior Strike thorns dropped block (5->3), 0 Shivs in hand yet
            {"state_type": "monster", "battle": {"round": 2, "is_play_phase": True, "enemies": [tp]}, "player": {"hp": 50, "max_hp": 70, "block": 3, "energy": 0, "hand": [strike_card]}},
            # Poll 2: Only 1 Shiv populated so far
            {"state_type": "monster", "battle": {"round": 2, "is_play_phase": True, "enemies": [tp]}, "player": {"hp": 50, "max_hp": 70, "block": 3, "energy": 0, "hand": [strike_card, shiv_card]}},
            # Poll 3: All 3 Shivs populated
            {"state_type": "monster", "battle": {"round": 2, "is_play_phase": True, "enemies": [tp]}, "player": {"hp": 50, "max_hp": 70, "block": 3, "energy": 0, "hand": [strike_card, shiv_card, shiv_card, shiv_card]}},
        ])
        bd_calls = [0]

        def _bd_get():
            bd_calls[0] += 1
            return next(polls_bd)

        _wait_for_live_state_after_action(bd_before, "play_card", bd_card, timeout=0.95, poll_interval=0.01, api_get_fn=_bd_get)
        self.assertEqual(bd_calls[0], 3)

        # 2) 0-cost Neutralize ignores unrelated player block change until target enemy changes (hp or Weak status)
        neut_card = _make_card("NEUTRALIZE", "Neutralize", ctype="Attack", cost=0, desc="Deal 3 damage. Apply 1 Weak.", idx=0, target_type="AnyEnemy")
        gm_before = _make_enemy("GREMLIN_MERC_0", "Gremlin Merc", 40, 40, dmg=9, statuses=[])
        gm_weak = _make_enemy("GREMLIN_MERC_0", "Gremlin Merc", 37, 40, dmg=6, statuses=[{"id": "WEAK", "amount": 1}])
        neut_before = {
            "state_type": "monster",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [gm_before]},
            "player": {"hp": 38, "max_hp": 70, "block": 0, "energy": 2, "hand": [neut_card]},
        }
        polls_neut = iter([
            # Poll 1: Stale Backflip block=5 arrived, Neutralize hit not yet reflected on GREMLIN_MERC_0
            {"state_type": "monster", "battle": {"round": 3, "is_play_phase": True, "enemies": [gm_before]}, "player": {"hp": 38, "max_hp": 70, "block": 5, "energy": 2, "hand": [neut_card]}},
            # Poll 2: Neutralize damage + Weak landed on target
            {"state_type": "monster", "battle": {"round": 3, "is_play_phase": True, "enemies": [gm_weak]}, "player": {"hp": 38, "max_hp": 70, "block": 5, "energy": 2, "hand": []}},
        ])
        neut_calls = [0]

        def _neut_get():
            neut_calls[0] += 1
            return next(polls_neut)

        _wait_for_live_state_after_action(neut_before, "play_card", neut_card, timeout=0.95, poll_interval=0.01, api_get_fn=_neut_get, target_id="GREMLIN_MERC_0")
        self.assertEqual(neut_calls[0], 2)

        # 3) Attack into Thorns target waits until player block/hp also changes
        tp_hit = _make_enemy("TOADPOLE_0", "Toadpole", 8, 20, dmg=8, statuses=[{"id": "THORNS", "amount": 2}])
        th_before = {
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [tp]},
            "player": {"hp": 50, "max_hp": 70, "block": 5, "energy": 2, "hand": [strike_card]},
        }
        polls_th = iter([
            # Poll 1: Enemy HP dropped, but Thorns (block 5->3) lagged
            {"state_type": "monster", "battle": {"round": 2, "is_play_phase": True, "enemies": [tp_hit]}, "player": {"hp": 50, "max_hp": 70, "block": 5, "energy": 1, "hand": []}},
            # Poll 2: Thorns resolved (block 5->3)
            {"state_type": "monster", "battle": {"round": 2, "is_play_phase": True, "enemies": [tp_hit]}, "player": {"hp": 50, "max_hp": 70, "block": 3, "energy": 1, "hand": []}},
        ])
        th_calls = [0]

        def _th_get():
            th_calls[0] += 1
            return next(polls_th)

        _wait_for_live_state_after_action(th_before, "play_card", strike_card, timeout=0.95, poll_interval=0.01, api_get_fn=_th_get, target_id="TOADPOLE_0")
        self.assertEqual(th_calls[0], 2)

    def test_regent_luminesce_slow_conqueror_guard_and_potion_gates(self):
        """
        Regressions from Regent A10 (1XYVNSHAV3VX), Silent A10 (ND496LDRRH5N, K34QV1NVYH3Q):
        1) 0-cost Luminesce waits until player energy increases (0 -> 2) before returning;
        2) Static SlowPower template with DisplayAmount=0 at turn start returns 0 stacks (not 1),
           preventing Bygone Effigy R5 false Venerate KNAPSACK LETHAL;
        3) Deterministic Conqueror -> Sovereign Blade CRN guard blocks equal/worse overrides;
        4) Normal-combat Snecko Oil (q=20) and Stable Serum (q=64, Energy 0) are not wasted.
        """
        from unittest.mock import patch
        from sts2_auto.core import combat_engine as ce
        from sts2_auto.core.combat_engine import _wait_for_live_state_after_action, beam_search_best_turn_action, get_enemy_slow_stacks, solve_lethal_knapsack

        # 1) Luminesce waits for energy gain 0 -> 2
        lum = _make_card("LUMINESCE", "Luminesce", ctype="Skill", cost=0, desc="Retain. Gain [colorless_energy_icon.png][colorless_energy_icon.png]. Exhaust.", idx=0, target_type="Self")
        glit = _make_card("GLITTERSTREAM", "Glitterstream", ctype="Skill", cost=2, desc="Gain 11 Block.", idx=1, target_type="Self")
        ent = _make_enemy("ENTOMANCER_0", "Entomancer", 140, 140, dmg=16)
        lum_before = {
            "state_type": "elite",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [ent]},
            "player": {"hp": 59, "max_hp": 75, "block": 0, "energy": 0, "stars": 5, "hand": [lum, glit]},
        }
        polls_lum = iter([
            # Poll 1: Luminesce left hand, energy still stale at 0
            {"state_type": "elite", "battle": {"round": 1, "is_play_phase": True, "enemies": [ent]}, "player": {"hp": 59, "max_hp": 75, "block": 0, "energy": 0, "stars": 5, "hand": [glit]}},
            # Poll 2: Energy ticked to 2
            {"state_type": "elite", "battle": {"round": 1, "is_play_phase": True, "enemies": [ent]}, "player": {"hp": 59, "max_hp": 75, "block": 0, "energy": 2, "stars": 5, "hand": [glit]}},
        ])
        lum_calls = [0]

        def _lum_get():
            lum_calls[0] += 1
            return next(polls_lum)

        _wait_for_live_state_after_action(lum_before, "play_card", lum, timeout=0.95, poll_interval=0.01, api_get_fn=_lum_get)
        self.assertEqual(lum_calls[0], 2)

        # 2) Live SlowPower DisplayAmount=0 with static "10% more damage" text returns 0 stacks
        effigy_s0 = _make_enemy(
            "BYGONE_EFFIGY_0", "Bygone Effigy", 67, 130, dmg=18,
            statuses=[
                {"id": "VULNERABLE_POWER", "name": "Vulnerable", "amount": 2},
                {"id": "SLOW_POWER", "name": "Slow", "amount": 0, "description": "Whenever you play a card this turn, the enemy receives 10% more damage from Attacks this turn."},
            ],
        )
        self.assertEqual(get_enemy_slow_stacks(effigy_s0, player={"cards_played_this_turn": 0}), 0)
        self.assertEqual(get_enemy_slow_stacks(effigy_s0, player={}), 0)
        self.assertEqual(get_enemy_slow_stacks(effigy_s0, player={"cards_played_this_turn": 1}), 1)
        ven = _make_card("VENERATE", "Venerate", ctype="Skill", cost=1, desc="Gain [star_icon.png][star_icon.png].", idx=0, target_type="Self")
        sb = _make_card("SOVEREIGN_BLADE", "Sovereign Blade", ctype="Attack", cost=2, desc="Retain. Deal 40 damage.", idx=1, target_type="AnyEnemy")
        is_l, l_card, l_dmg, _, _ = solve_lethal_knapsack([ven, sb], 3, 3, effigy_s0, player={"hp": 23, "block": 0, "stars": 3, "cards_played_this_turn": 0, "status": []})
        self.assertFalse(is_l, f"Expected non-lethal (40*1.5*1.1=66 < 67), got {(is_l, l_card, l_dmg)}")

        # 3) Deterministic Conqueror -> Sovereign Blade guard blocks equal/worse CRN overrides
        effigy_conq = _make_enemy(
            "BYGONE_EFFIGY_0", "Bygone Effigy", 100, 130, dmg=0,
            statuses=[{"id": "CONQUEROR_POWER", "name": "Conqueror", "amount": 1}],
        )
        sol = _make_card("SOLAR_STRIKE", "Solar Strike", ctype="Attack", cost=1, desc="Deal 9 damage. Gain [star_icon.png].", idx=0, target_type="AnyEnemy")
        sb2 = _make_card("SOVEREIGN_BLADE", "Sovereign Blade", ctype="Attack", cost=2, desc="Retain. Deal 25 damage.", idx=1, target_type="AnyEnemy")

        class _FlipAwayFromSB:
            needs_obs_state = True
            needs_turn_snapshot = False
            trees = None

            def pick_best_index(self, candidates, **kwargs):
                for idx, cd in enumerate(candidates):
                    if cd.get("card_id") != "SOVEREIGN_BLADE":
                        return idx, 3.0
                return 0, 0.0

        conq_state = {
            "state_type": "elite",
            "run": {"act": 1, "floor": 8},
            "battle": {"round": 2, "is_play_phase": True, "enemies": [effigy_conq]},
            "player": {"character": "The Regent", "character_id": "REGENT", "hp": 49, "max_hp": 75, "block": 0, "energy": 2, "stars": 3, "hand": [sol, sb2], "status": []},
        }
        details = {}
        with patch("sts2_auto.core.crn_reranker.load_active_crn_reranker", return_value=_FlipAwayFromSB()):
            best_c, _, _, _, _ = beam_search_best_turn_action(
                hand=[sol, sb2], energy=2, stars=3,
                player=conq_state["player"], alive_enemies=[effigy_conq],
                enemy_threats={"BYGONE_EFFIGY_0": 0},
                enemy_priority_fn=lambda e: 0.0, is_minion_fn=lambda e: False,
                effective_block=0, hand_status_dmg=0, orbs=[], orb_empty_slots=0,
                round_num=2, is_dps_race=True, has_enrage=False, acceptable_chip=0,
                has_fogmog_alive=False, session_cache=None, state_bucket="test",
                combat_state=conq_state, _out_details=details,
            )
        self.assertIsNotNone(best_c)
        self.assertEqual(best_c.get("id"), "SOVEREIGN_BLADE")
        self.assertFalse(details.get("crn_diag", {}).get("flipped"))

        # 4) Normal-combat potion gates block Snecko Oil (Gremlin Merc R2) and Stable Serum (Inklet R1, Energy 0)
        reset_run_history()
        snecko_pot = {"slot": 0, "id": "SNECKO_OIL", "name": "Snecko Oil", "description": "Draw 7 cards. Randomize the cost of cards in your Hand this turn.", "can_use_in_combat": True, "target_type": "Self"}
        sn_posted = []
        handle_combat(
            {
                "state_type": "monster", "floor": 4,
                "battle": {"round": 2, "is_play_phase": True, "enemies": [_make_enemy("GREMLIN_MERC_0", "Gremlin Merc", 42, 50, dmg=14)]},
                "player": {
                    "character": "The Silent", "hp": 38, "max_hp": 70, "block": 0, "energy": 3,
                    "potions": [snecko_pot],
                    "hand": [
                        _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self"),
                        _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1, target_type="AnyEnemy"),
                    ],
                },
            },
            api_post_fn=lambda p: (sn_posted.append(p), {"status": "ok"})[1],
            allow_proactive_potions=True,
        )
        self.assertFalse(any(p.get("action") == "use_potion" for p in sn_posted))

        reset_run_history()
        serum_pot = {"slot": 0, "id": "STABLE_SERUM", "name": "Stable Serum", "description": "Retain your Hand for 2 turns.", "can_use_in_combat": True, "target_type": "Self"}
        sr_posted = []
        handle_combat(
            {
                "state_type": "monster", "floor": 5,
                "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("INKLET_0", "Inklet", 30, 30, dmg=13)]},
                "player": {
                    "character": "The Silent", "hp": 27, "max_hp": 70, "block": 0, "energy": 0,
                    "potions": [serum_pot],
                    "hand": [
                        _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self"),
                        _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self"),
                    ],
                },
            },
            api_post_fn=lambda p: (sr_posted.append(p), {"status": "ok"})[1],
            allow_proactive_potions=True,
        )
        self.assertFalse(any(p.get("action") == "use_potion" for p in sr_posted))

    def test_audit_batch1_batch3_runtime_and_compliance_fixes(self):
        """
        Regressions from HEAD 4225720 code & docs audit:
        1) Live is_upgraded=True propagates as upgraded=True in CRN candidates;
        2) Conqueror guard checks full plan_steps (step #2+ plays) and sets vetoed_by;
        3) is_aoe wait waits for expects_energy_gain;
        4) Snecko Oil / Stable Serum stay held on elite/boss opener when unblocked == 0;
        5) watch_combat_only trips CIRCUIT_BREAKER at 30 repeated active combat states;
        6) sync_run_history_from_state logs model_warnings once;
        7) sts1_compliance allows Phrog Para + site and still flags standalone word;
        8) route_shop_engine aborts purchase if discard_potion fails; event_engine aborts confirm if combat_select_card fails.
        """
        import tempfile
        from unittest.mock import patch
        import autoplay
        from sts2_auto.core import combat_engine as ce, event_engine as ee, route_shop_engine as rse
        from sts2_auto.core.session_cache import SessionCache
        import sts1_compliance

        # 1) & 2) Live is_upgraded propagation + Conqueror full-plan guard + vetoed_by
        effigy_conq = _make_enemy("BYGONE_EFFIGY_0", "Bygone Effigy", 100, 130, dmg=0, statuses=[{"id": "CONQUEROR_POWER", "name": "Conqueror", "amount": 1}])
        sol_u = _make_card("SOLAR_STRIKE", "Solar Strike+", ctype="Attack", cost=2, desc="Deal 12 damage. Gain [star_icon.png].", idx=0, target_type="AnyEnemy")
        sol_u["is_upgraded"] = True
        sol_u.pop("upgraded", None)
        sb_u = _make_card("SOVEREIGN_BLADE", "Sovereign Blade+", ctype="Attack", cost=1, desc="Retain. Deal 25 damage.", idx=1, target_type="AnyEnemy")
        sb_u["is_upgraded"] = True
        sb_u.pop("upgraded", None)
        captured_cands = []

        class _CheckUpgAndFlip:
            needs_obs_state = True
            needs_turn_snapshot = False
            trees = None

            def pick_best_index(self, candidates, **kwargs):
                captured_cands.extend(candidates)
                for idx, cd in enumerate(candidates):
                    if cd.get("card_id") != "SOVEREIGN_BLADE":
                        return idx, 2.5
                return 0, 0.0

        st_conq = {
            "state_type": "elite", "run": {"act": 1, "floor": 8},
            "battle": {"round": 2, "is_play_phase": True, "enemies": [effigy_conq]},
            "player": {"character": "The Regent", "character_id": "REGENT", "hp": 49, "max_hp": 75, "block": 0, "energy": 2, "stars": 3, "hand": [sol_u, sb_u], "status": []},
        }
        details = {}
        with patch("sts2_auto.core.crn_reranker.load_active_crn_reranker", return_value=_CheckUpgAndFlip()):
            ce.beam_search_best_turn_action(
                hand=[sol_u, sb_u], energy=2, stars=3,
                player=st_conq["player"], alive_enemies=[effigy_conq],
                enemy_threats={"BYGONE_EFFIGY_0": 0},
                enemy_priority_fn=lambda e: 0.0, is_minion_fn=lambda e: False,
                effective_block=0, hand_status_dmg=0, orbs=[], orb_empty_slots=0,
                round_num=2, is_dps_race=True, has_enrage=False, acceptable_chip=0,
                has_fogmog_alive=False, session_cache=None, state_bucket="test",
                combat_state=st_conq, _out_details=details,
            )
        self.assertTrue(captured_cands and all(cd.get("upgraded") is True for cd in captured_cands))
        self.assertEqual(details.get("crn_reranker_diag", {}).get("vetoed_by"), "conqueror")
        # Harmless reorder/buff ([DEFEND(1E), SOVEREIGN_BLADE(1E)] still hits CONQUEROR on step #2) is allowed
        # Use incoming dmg=10 and a 1E Skill (Defend) so Beam keeps both [SB, DEF] and [DEF, SB] or checks step #2
        patter = _make_card("PATTER", "Patter", ctype="Skill", cost=1, desc="Gain 8 Block. Gain 2 Vigor.", idx=0, target_type="Self")
        effigy_atk = dict(effigy_conq, intents=[{"type": "Attack", "label": "10"}])
        st_conq_reorder = {
            "state_type": "elite", "run": {"act": 1, "floor": 8},
            "battle": {"round": 2, "is_play_phase": True, "enemies": [effigy_atk]},
            "player": {"character": "The Regent", "character_id": "REGENT", "hp": 49, "max_hp": 75, "block": 0, "energy": 2, "stars": 3, "hand": [patter, sb_u], "status": []},
        }
        seen_r = []

        class _PickPatterWithSB:
            needs_obs_state = True
            needs_turn_snapshot = False
            trees = None

            def pick_best_index(self, candidates, **kwargs):
                seen_r.extend(candidates)
                for idx, cd in enumerate(candidates):
                    if idx > 0 and any(st.get("card_id") == "SOVEREIGN_BLADE" for st in (cd.get("plan_steps") or [])):
                        return idx, 2.5
                return 0, 0.0

        details_r = {}
        with patch("sts2_auto.core.crn_reranker.load_active_crn_reranker", return_value=_PickPatterWithSB()):
            ce.beam_search_best_turn_action(
                hand=[patter, sb_u], energy=2, stars=3,
                player=st_conq_reorder["player"], alive_enemies=[effigy_atk],
                enemy_threats={"BYGONE_EFFIGY_0": 10},
                enemy_priority_fn=lambda e: 0.0, is_minion_fn=lambda e: False,
                effective_block=0, hand_status_dmg=0, orbs=[], orb_empty_slots=0,
                round_num=2, is_dps_race=True, has_enrage=False, acceptable_chip=0,
                has_fogmog_alive=False, session_cache=None, state_bucket="test",
                combat_state=st_conq_reorder, _out_details=details_r,
            )
        if any(i > 0 and any(st.get("card_id") == "SOVEREIGN_BLADE" for st in (cd.get("plan_steps") or [])) for i, cd in enumerate(seen_r)):
            self.assertIsNone(details_r.get("crn_reranker_diag", {}).get("vetoed_by"))
            self.assertTrue(details_r.get("crn_reranker_diag", {}).get("flipped"))

        # 3) is_aoe waits for expects_energy_gain
        aoe_e = _make_card("AOE_SPARK", "AoE Spark", ctype="Attack", cost=0, desc="Deal 3 damage to ALL enemies. Gain 2 Energy.", idx=0, target_type="AllEnemies")
        en0 = _make_enemy("E_0", "Slime", 20, 20, dmg=0)
        en1 = _make_enemy("E_0", "Slime", 17, 20, dmg=0)
        aoe_before = {"state_type": "monster", "battle": {"round": 1, "is_play_phase": True, "enemies": [en0]}, "player": {"hp": 50, "max_hp": 70, "block": 0, "energy": 0, "hand": [aoe_e]}}
        polls_aoe = iter([
            {"state_type": "monster", "battle": {"round": 1, "is_play_phase": True, "enemies": [en1]}, "player": {"hp": 50, "max_hp": 70, "block": 0, "energy": 0, "hand": []}},
            {"state_type": "monster", "battle": {"round": 1, "is_play_phase": True, "enemies": [en1]}, "player": {"hp": 50, "max_hp": 70, "block": 0, "energy": 2, "hand": []}},
        ])
        aoe_calls = [0]
        ce._wait_for_live_state_after_action(aoe_before, "play_card", aoe_e, timeout=0.95, poll_interval=0.01, api_get_fn=lambda: (aoe_calls.__setitem__(0, aoe_calls[0] + 1) or next(polls_aoe)))
        self.assertEqual(aoe_calls[0], 2)

        # 4) Elite/boss opener with unblocked==0 does not burn Snecko Oil or Stable Serum
        for pot in (
            {"slot": 0, "id": "SNECKO_OIL", "name": "Snecko Oil", "description": "Draw 7 cards. Randomize the cost of cards in your Hand.", "can_use_in_combat": True, "target_type": "Self"},
            {"slot": 0, "id": "STABLE_SERUM", "name": "Stable Serum", "description": "Retain your Hand for 2 turns.", "can_use_in_combat": True, "target_type": "Self"},
        ):
            reset_run_history()
            posts = []
            handle_combat(
                {
                    "state_type": "elite", "floor": 6,
                    "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("BYGONE_EFFIGY_0", "Bygone Effigy", 120, 120, dmg=0)]},
                    "player": {
                        "character": "The Silent", "hp": 60, "max_hp": 70, "block": 0, "energy": 2 if pot["id"] == "SNECKO_OIL" else 1,
                        "potions": [pot],
                        "hand": [_make_card("STRIKE_SILENT", "Strike", cost=1, desc="Deal 6 damage.", idx=0), _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self")],
                    },
                },
                api_post_fn=lambda p: (posts.append(p), {"status": "ok"})[1],
                allow_proactive_potions=True,
            )
            self.assertFalse(any(p.get("action") == "use_potion" for p in posts), f"{pot['id']} fired with unblocked==0")

        # 5) watch_combat_only trips CIRCUIT_BREAKER at 30 repeated active states
        stuck_state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 2, "seed": "STUCKSEED"},
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("N_0", "Nibbit", 30, 30, dmg=6)]},
            "player": {"character": "Silent", "hp": 60, "max_hp": 70, "block": 0, "energy": 1, "hand": [_make_card("STRIKE_SILENT", "Strike", cost=1, desc="Deal 6 damage.", idx=0)]},
        }
        with tempfile.TemporaryDirectory() as td:
            sc = SessionCache(cache_path=f"{td}/c.json")
            res_w = autoplay.watch_combat_only(
                api_get_fn=lambda: stuck_state,
                api_post_fn=lambda p: {"status": "ok"},
                session_cache=sc,
                max_cycles=40,
            )
            self.assertEqual(res_w["status"], "CIRCUIT_BREAKER")
            self.assertEqual(res_w["stuck_counter"], 30)

        # 6) sync_run_history_from_state logs model_warnings once
        reset_run_history()
        logged = []
        with patch.object(autoplay, "log", side_effect=lambda m: logged.append(m)), \
             patch.object(autoplay.monster_engine, "compile_upcoming_pool_profile", return_value={"model_warnings": ["build_id mismatch test"]}):
            drift_st = {"state_type": "map", "run": {"act": 1, "floor": 2, "build_id": "v9.9.9", "act_encounter_model": {"act": 1}}}
            autoplay.sync_run_history_from_state(drift_st)
            autoplay.sync_run_history_from_state(drift_st)
        self.assertEqual(sum("[MODEL WARNING]" in m for m in logged), 1)

        # 7) sts1_compliance allows Phrog Para+site and flags standalone word
        _pw = "para" + "site"
        self.assertIsNone(sts1_compliance._PARASITE_RE.search(f"Phrog {_pw.capitalize()} elite"))
        self.assertIsNone(sts1_compliance._PARASITE_RE.search(f"PHROG_{_pw.upper()}_0"))
        self.assertIsNotNone(sts1_compliance._PARASITE_RE.search(f"Writhing Mass {_pw}"))

        # 8) Shop aborts purchase on discard_potion error; hand_select aborts confirm on combat_select_card error
        from sts2_auto.core.context_compiler import set_ooc_binding
        shop_acts = []
        with tempfile.TemporaryDirectory() as td:
            sc_s = SessionCache(cache_path=f"{td}/s.json")
            set_ooc_binding(sc_s, "shop_plan_queue", [{"action": "buy_potion", "index": 0, "replace_slot": 0}])
            rse.handle_shop(
                {
                    "state_type": "shop", "run": {"act": 1, "floor": 4},
                    "player": {"character": "Silent", "hp": 60, "max_hp": 70, "gold": 120, "potions": [{"slot": 0, "id": "WEAK_POTION", "name": "Weak Potion"}], "max_potions": 2},
                    "shop": {"items": [{"index": 0, "category": "potion", "potion_id": "FIRE_POTION", "name": "Fire Potion", "price": 50, "is_stocked": True, "can_afford": True}]},
                },
                api_post_fn=lambda p: (shop_acts.append(p), {"status": "error", "error": "boom"} if p.get("action") == "discard_potion" else {"status": "ok"})[1],
                session_cache=sc_s,
                yield_for_agent=False,
            )
        self.assertEqual([a.get("action") for a in shop_acts], ["discard_potion"])

        hs_acts = []
        with patch.object(ee, "_consume_injected_popup_decision", return_value={"indices": [0]}):
            ee.handle_hand_select(
                {
                    "state_type": "hand_select",
                    "hand_select": {"prompt": "Choose 1 card.", "min_select": 1, "max_select": 1, "cards": [{"index": 0, "id": "STRIKE_SILENT", "name": "Strike"}], "selected_cards": []},
                },
                api_post_fn=lambda p: (hs_acts.append(p), {"status": "error", "error": "fail"})[1],
                yield_for_agent=False,
            )
        self.assertEqual([a.get("action") for a in hs_acts], ["combat_select_card"])

    def test_beam_opt_in_enrage_withering_and_vital_spark_flags(self):
        import os
        from unittest.mock import patch
        from sts2_auto.core import combat_engine as ce

        def _run_beam(hand, en, env, energy=1):
            player = {"hp": 60, "max_hp": 70, "block": 0, "energy": energy, "stars": 0, "status": []}
            threats = {en["entity_id"]: sum(int(i.get("damage", 0)) * int(i.get("hits", 1)) for i in (en.get("intents") or []) if i.get("type") == "Attack")}
            out = {}
            with patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0", "STS2_COMBAT_VALUE_ENABLED": "0", **env}, clear=False):
                fc, _, sc, _, _ = ce.beam_search_best_turn_action(
                    hand=hand, energy=energy, stars=0, player=player,
                    alive_enemies=[en], enemy_threats=threats,
                    enemy_priority_fn=lambda _: 0.0, is_minion_fn=lambda _: False,
                    effective_block=0, hand_status_dmg=0, round_num=1,
                    _out_details=out,
                    combat_state={"battle": {"round": 1, "room_type": "boss"}, "run": {"act": 3}},
                    _disable_crn=True,
                )
            return fc, sc, out

        # 1) ENRAGE scaling: Defend (0E, 0 inc dmg) into TEST_SUBJECT ENRAGE=3
        skill_def0 = {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": 0, "description": "Gain 1 Block.", "can_play": True, "index": 0, "target_type": "Self"}
        ts_en = {"entity_id": "ts_0", "id": "TEST_SUBJECT", "name": "Test Subject", "hp": 180, "max_hp": 180, "block": 0, "intents": [{"type": "Buff"}], "status": [{"id": "ENRAGE", "amount": 3}]}
        fc_off, sc_off, _ = _run_beam([skill_def0], ts_en, {"STS2_BEAM_ENRAGE_SCALING": "0"})
        fc_on, _, _ = _run_beam([skill_def0], ts_en, {"STS2_BEAM_ENRAGE_SCALING": "1"})
        self.assertIsNone(fc_on)
        self.assertTrue(fc_off is None or sc_off < 0.0)

        # Verify strictly larger score drop on ENRAGE_SCALING=1 with a rewarding Skill (Gain 5 Block, 0 inc dmg vs 1E Defend)
        skill_def5 = {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": 1, "description": "Gain 5 Block.", "can_play": True, "index": 0, "target_type": "Self"}
        ts_atk = {"entity_id": "ts_0", "id": "TEST_SUBJECT", "name": "Test Subject", "hp": 180, "max_hp": 180, "block": 0, "intents": [{"type": "Attack", "damage": 5, "hits": 3}], "status": [{"id": "ENRAGE", "amount": 3}]}
        fc_e_off, _, _ = _run_beam([skill_def5], ts_atk, {"STS2_BEAM_ENRAGE_SCALING": "0"})
        fc_e_on, _, _ = _run_beam([skill_def5], ts_atk, {"STS2_BEAM_ENRAGE_SCALING": "1"})
        self.assertIsNotNone(fc_e_off)
        self.assertIsNone(fc_e_on)

        # 2) VITAL_SPARK extra penalty: Backflip (5 Block + Draw 2) into 10x1 INFESTED_PRISM VITAL_SPARK=3
        vs_en = {"entity_id": "vs_0", "id": "INFESTED_PRISM", "name": "Infested Prism", "hp": 150, "max_hp": 150, "block": 0, "intents": [{"type": "Attack", "label": "10", "damage": 10, "hits": 1}], "status": [{"id": "VITAL_SPARK", "amount": 3}]}
        skill_draw = {"id": "BACKFLIP", "name": "Backflip", "type": "Skill", "cost": 1, "description": "Gain 5 Block. Draw 2 cards.", "can_play": True, "index": 0, "target_type": "Self"}
        fc_v_off, sc_v_off, out_v_off = _run_beam([skill_draw], vs_en, {"STS2_BEAM_VITAL_SPARK_PENALTY": "0"})
        fc_v_on, sc_v_on, out_v_on = _run_beam([skill_draw], vs_en, {"STS2_BEAM_VITAL_SPARK_PENALTY": "1"})
        self.assertIsNotNone(fc_v_off)
        if fc_v_on is not None:
            self.assertLess(sc_v_on, sc_v_off - 9.0)
        else:
            self.assertLess(out_v_on["best_score"], out_v_off["best_score"])

        # 3) WITHERING_PRESENCE=1 holds non-lethal Defend (0 inc dmg) when flag ON, but never blocks lethal Attack
        wp_en = {"entity_id": "aeon_0", "id": "AEONGLASS", "name": "Aeonglass", "hp": 300, "max_hp": 300, "block": 0, "intents": [{"type": "Buff"}], "status": [{"id": "WITHERING_PRESENCE", "amount": 1}]}
        fc_w_on, _, _ = _run_beam([skill_def5], wp_en, {"STS2_BEAM_WITHERING_PRESENCE": "1"})
        self.assertIsNone(fc_w_on)
        wp_lethal = {"entity_id": "aeon_0", "id": "AEONGLASS", "name": "Aeonglass", "hp": 6, "max_hp": 300, "block": 0, "intents": [{"type": "Buff"}], "status": [{"id": "WITHERING_PRESENCE", "amount": 1}]}
        stk = {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1, "description": "Deal 6 damage.", "can_play": True, "index": 0, "target_type": "AnyEnemy"}
        fc_wl, _, out_wl = _run_beam([stk], wp_lethal, {"STS2_BEAM_WITHERING_PRESENCE": "1"})
        self.assertIsNotNone(fc_wl)
        self.assertTrue(out_wl["has_guaranteed_lethal"])


if __name__ == "__main__":
    unittest.main()

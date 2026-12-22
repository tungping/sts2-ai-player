"""Isolated regression tests for recent repository audit fixes.

Strictly uses synthetic in-memory states and STS2-native mechanics only.
Does NOT write to real logs/, STS2 Recap/, or .session_cache.json.
"""
import io
import unittest

import autoplay
from sts2_auto.core import combat_engine, turn_planner
from sts2_auto.core.session_cache import SessionCache
from sts2_auto.state import reset_run_history, set_log_options


def _card(
    cid,
    name=None,
    ctype="Attack",
    cost=1,
    desc="",
    idx=0,
    target_type="AnyEnemy",
    is_upgraded=False,
    can_play=True,
    enchantment=None,
    keywords=None,
):
    c = {
        "id": cid,
        "name": name or cid.replace("_", " ").title() + ("+" if is_upgraded else ""),
        "type": ctype,
        "cost": str(cost),
        "description": desc,
        "index": idx,
        "target_type": target_type,
        "is_upgraded": is_upgraded,
        "can_play": can_play,
    }
    if enchantment is not None:
        c["enchantment"] = enchantment
    if keywords is not None:
        c["keywords"] = keywords
    return c


def _enemy(eid, name=None, hp=50, max_hp=None, block=0, dmg=0, hits=1, statuses=None, combat_id=None, raw_id=None):
    intents = (
        [{"type": "Attack", "label": f"{dmg}x{hits}" if hits > 1 else str(dmg)}]
        if dmg > 0
        else [{"type": "Buff", "label": "Buff"}]
    )
    e = {
        "entity_id": eid,
        "id": raw_id if raw_id is not None else eid,
        "name": name or eid,
        "hp": hp,
        "max_hp": max_hp if max_hp is not None else hp,
        "block": block,
        "intents": intents,
        "statuses": list(statuses or []),
    }
    if combat_id is not None:
        e["combat_id"] = combat_id
    return e


def _player(hand, energy=3, hp=50, max_hp=75, block=0, statuses=None, relics=None, potions=None, draw_pile=None, discard_pile=None):
    p = {
        "character": "The Silent",
        "hp": hp,
        "max_hp": max_hp,
        "block": block,
        "energy": energy,
        "stars": 0,
        "hand": list(hand),
        "statuses": list(statuses or []),
        "relics": list(relics or []),
        "potions": list(potions or []),
    }
    if draw_pile is not None:
        p["draw_pile"] = list(draw_pile)
    if discard_pile is not None:
        p["discard_pile"] = list(discard_pile)
    return p


class TestAuditRecentFixes(unittest.TestCase):
    def setUp(self):
        set_log_options(stream=io.StringIO(), write_files=False)
        reset_run_history()

    def test_01_poison_replay_not_squared_and_burst_artifact_strip(self):
        # Spiral (Replay 1) Deadly Poison applies 10 Poison total, NOT 20 (squared).
        dp_replay = _card(
            "DEADLY_POISON",
            "Deadly Poison",
            ctype="Skill",
            cost=1,
            desc="Apply 5 Poison.",
            idx=0,
            enchantment={"id": "SPIRAL", "name": "Spiral", "amount": 1},
        )
        enemy_18 = _enemy("BOWLBUG_0", "Bowlbug", hp=18, dmg=0)
        adv_18 = combat_engine.build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy_18]},
            "player": _player([dp_replay], energy=1),
        })
        self.assertFalse(adv_18["has_guaranteed_lethal"])

        # True lethal at 10 HP with Replay 1 Deadly Poison (5 * 2 = 10)
        enemy_10 = _enemy("BOWLBUG_0", "Bowlbug", hp=10, dmg=0)
        adv_10 = combat_engine.build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy_10]},
            "player": _player([dp_replay], energy=1),
        })
        self.assertTrue(adv_10["has_guaranteed_lethal"])

        # Burst + Deadly Poison against Artifact 1 strips Artifact on cast 1 and lands 5 Poison on cast 2
        burst = _card("BURST", "Burst", ctype="Skill", cost=1, desc="This turn, your next Skill is played twice.", idx=0, target_type="Self")
        dp_plain = _card("DEADLY_POISON", "Deadly Poison", ctype="Skill", cost=1, desc="Apply 5 Poison.", idx=1)
        enemy_art = _enemy("AEONGLASS_0", "Aeonglass", hp=5, max_hp=200, dmg=0, statuses=[{"id": "ARTIFACT_POWER", "amount": 1}])
        adv_art = combat_engine.build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy_art]},
            "player": _player([burst, dp_plain], energy=2),
        })
        self.assertTrue(adv_art["has_guaranteed_lethal"])

    def test_02_random_multihit_valued_in_non_lethal_and_respects_intangible_pigeonhole(self):
        # 2A: Non-lethal 2x30 HP enemies -> Sword Boomerang must still be played (not zeroed to end_turn)
        e1 = _enemy("BOWLBUG_0", "Bowlbug A", hp=30, dmg=0)
        e2 = _enemy("BOWLBUG_1", "Bowlbug B", hp=30, dmg=0)
        sb = _card("SWORD_BOOMERANG", "Sword Boomerang", ctype="Attack", cost=1, desc="Deal 3 damage to a random enemy 3 times.", idx=0, target_type="RandomEnemy")
        adv = combat_engine.build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [e1, e2]},
            "player": _player([sb], energy=1),
        })
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played, ["SWORD_BOOMERANG"])
        self.assertFalse(adv["has_guaranteed_lethal"])

        # 2B: 10 HP Vuln + 5 HP Intangible (each dealing 10 dmg) vs Sword Boomerang+ (4x4):
        # Intangible enemy needs 5 hits > 4 total -> NOT guaranteed kill, est_unblocked stays 20!
        e_vuln = _enemy("BOWLBUG_0", "Bowlbug A", hp=10, dmg=10, statuses=[{"id": "VULNERABLE_POWER", "amount": 2}])
        e_intan = _enemy("BOWLBUG_1", "Bowlbug B", hp=5, dmg=10, statuses=[{"id": "INTANGIBLE_POWER", "amount": 1}])
        sb_upg = _card("SWORD_BOOMERANG", "Sword Boomerang+", ctype="Attack", cost=1, desc="Deal 4 damage to a random enemy 4 times.", idx=0, target_type="RandomEnemy", is_upgraded=True)
        d = {}
        combat_engine.beam_search_best_turn_action(
            [sb_upg], 1, 0, _player([sb_upg], energy=1), [e_vuln, e_intan],
            {"BOWLBUG_0": 10, "BOWLBUG_1": 10},
            lambda e: 0, lambda e: False, 0, 0, _out_details=d,
        )
        self.assertFalse(d.get("has_guaranteed_lethal"))
        self.assertEqual(d.get("best_unblocked"), 20)

        # 2C: True Pigeonhole lethal in beam search (4 HP + 4 HP vs 4x4 Sword Boomerang+) zeros BOTH enemies!
        e_l1 = _enemy("BOWLBUG_0", "Bowlbug A", hp=4, dmg=10)
        e_l2 = _enemy("BOWLBUG_1", "Bowlbug B", hp=4, dmg=10)
        d_l = {}
        combat_engine.beam_search_best_turn_action(
            [sb_upg], 1, 0, _player([sb_upg], energy=1), [e_l1, e_l2],
            {"BOWLBUG_0": 10, "BOWLBUG_1": 10},
            lambda e: 0, lambda e: False, 0, 0, _out_details=d_l,
        )
        self.assertTrue(d_l.get("has_guaranteed_lethal"))
        self.assertEqual(d_l.get("best_unblocked"), 0)

    def test_03_tender_high_stack_reduces_by_1_per_card_not_stack_amount(self):
        # Tender=4 means -4 already applied this turn; each NEXT card reduces Str/Dex by 1 (6 + 5 + 4 = 15 lethal!)
        player = _player(
            [],
            energy=3,
            statuses=[{"id": "TENDER_POWER", "amount": 4}, {"id": "STRENGTH_POWER", "amount": 0}],
        )
        strikes = [
            _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=i)
            for i in range(3)
        ]
        enemy = _enemy("HUNTER_0", "Hunter Killer", hp=15, dmg=10)
        adv = combat_engine.build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [enemy]},
            "player": dict(player, hand=strikes),
        })
        self.assertTrue(adv["has_guaranteed_lethal"])

        # Knapsack lethal must also recognize 6 + 5 + 4 = 15 under Tender=4
        is_l, _, _, _, _ = combat_engine.solve_lethal_knapsack(
            strikes, 3, 0, enemy, player=player, alive_enemies=[enemy]
        )
        self.assertTrue(is_l)

    def test_04_zero_energy_popup_interrupt_and_auto_end_turn(self):
        cache = SessionCache(cache_path=None)
        enemy = _enemy("BOWLBUG_0", "Bowlbug", hp=50, dmg=0)
        unplayable = _card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0, can_play=False)

        # 4A: card_select (e.g. Abundance+) at 0E MUST still set popup_interrupt (can add 0-cost Power!)
        cache.set_combat_decision("combat_turn_plan", "active", {"steps": [{"action": "end_turn"}], "source": "agent", "round": 1})
        cs_ab = {
            "state_type": "card_select",
            "run": {"act": 1, "floor": 5},
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy]},
            "player": _player([unplayable], energy=0),
            "card_select": {
                "screen_type": "choose",
                "prompt": "Choose a card.",
                "cards": [_card("FOOTWORK", "Footwork+", ctype="Power", cost=0, desc="Gain 3 Dexterity.", idx=0, target_type="Self")],
                "target_count": 1,
            },
        }
        autoplay.dispatch_state(cs_ab, yield_for_agent=True, session_cache=cache, api_post_fn=lambda p: {"status": "ok"})
        self.assertEqual(cache.get_combat_decision("combat_turn_plan_meta", "popup_interrupt"), "SUB_INTERACTION_POPUP:card_select")

        # 4B: Returning from popup at 0E with a new 0-cost playable Power yields SUB_INTERACTION_POPUP
        exec_tp = turn_planner.CombatSequenceExecutor()
        free_power = _card("FOOTWORK", "Footwork+", ctype="Power", cost=0, desc="Gain 3 Dexterity.", idx=1, target_type="Self", can_play=True)
        res_play = exec_tp.execute_step(
            {
                "state_type": "monster",
                "run": {"act": 1, "floor": 5},
                "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy]},
                "player": _player([unplayable, free_power], energy=0),
            },
            api_post_fn=lambda p: {"status": "ok"},
            session_cache=cache,
            combat_mode="smart",
        )
        self.assertEqual(res_play["status"], "YIELD_FOR_AGENT")
        self.assertEqual(res_play["interrupt_reason"], "SUB_INTERACTION_POPUP:card_select")

        # 4C: Returning from popup at 0E with NO playable cards and NO potions auto-ends turn (no redundant yield)
        cache.set_combat_decision("combat_turn_plan_meta", "popup_interrupt", "SUB_INTERACTION_POPUP:card_select")
        posted_end = []
        res_end = exec_tp.execute_step(
            {
                "state_type": "monster",
                "run": {"act": 1, "floor": 5},
                "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy]},
                "player": _player([unplayable], energy=0),
            },
            api_post_fn=lambda p: (posted_end.append(p), {"status": "ok"})[1],
            session_cache=cache,
            combat_mode="smart",
        )
        self.assertEqual(res_end, {"kind": "STEP"})
        self.assertEqual(posted_end, [{"action": "end_turn"}])

        # 4D: hand_select at 0E containing Tactician MUST still set popup_interrupt
        cache.set_combat_decision("combat_turn_plan", "active", {"steps": [{"action": "end_turn"}], "source": "agent", "round": 1})
        tactician = _card("TACTICIAN", "Tactician", ctype="Skill", cost=-2, desc="Unplayable. If this card is discarded, gain 1 Energy.", idx=1, can_play=False)
        hs_tac = {
            "state_type": "hand_select",
            "run": {"act": 1, "floor": 5},
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy]},
            "player": _player([unplayable, tactician], energy=0),
            "hand_select": {"prompt": "Choose a card to discard.", "cards": [unplayable, tactician], "min_select": 1, "max_select": 1},
        }
        autoplay.dispatch_state(hs_tac, yield_for_agent=True, session_cache=cache, api_post_fn=lambda p: {"status": "ok"})
        self.assertEqual(cache.get_combat_decision("combat_turn_plan_meta", "popup_interrupt"), "SUB_INTERACTION_POPUP:hand_select")

        # 4E: Empty turn-plan steps at 0E WITH a usable potion still yields PLAN_COMPLETED_AWAITING_NEXT_ACTION
        cache.consume_combat_decision("combat_turn_plan_meta", "popup_interrupt")
        cache.set_combat_decision("combat_turn_plan", "active", {"steps": [], "source": "agent", "round": 1})
        res_pot = exec_tp.execute_step(
            {
                "state_type": "monster",
                "run": {"act": 1, "floor": 5},
                "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy]},
                "player": _player([unplayable], energy=0, potions=[{"slot": 0, "id": "ENERGY_POTION", "name": "Energy Potion", "can_use_in_combat": True}]),
            },
            api_post_fn=lambda p: {"status": "ok"},
            session_cache=cache,
            combat_mode="smart",
        )
        self.assertEqual(res_pot["status"], "YIELD_FOR_AGENT")
        self.assertEqual(res_pot["interrupt_reason"], "PLAN_COMPLETED_AWAITING_NEXT_ACTION")

    def test_05_shrink_applied_in_fiend_fire_and_shiv_beam_sim(self):
        # Fiend Fire (7 base dmg * 2 cards exhausted = 14) with SHRINK_POWER (0.7x -> 4 per hit -> 8 total) must NOT falsely kill 12 HP enemy
        player_shrink = _player(
            [],
            energy=2,
            statuses=[{"id": "SHRINK_POWER", "amount": 1}],
        )
        ff = _card("FIEND_FIRE", "Fiend Fire", ctype="Attack", cost=2, desc="Exhaust your Hand. Deal 7 damage for each card Exhausted. Exhaust.", idx=0)
        fodder1 = _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1)
        fodder2 = _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=2, target_type="Self")
        enemy_12 = _enemy("BEETLE_0", "Shrinker Beetle", hp=12, dmg=0)
        adv_ff = combat_engine.build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy_12]},
            "player": dict(player_shrink, hand=[ff, fodder1, fodder2]),
        })
        self.assertFalse(adv_ff["has_guaranteed_lethal"])

        # Blade Dance (3 Shivs * 4 base = 12) with SHRINK_POWER (0.7x -> 2 per Shiv -> 6 total) must NOT falsely kill 10 HP enemy
        bd = _card("BLADE_DANCE", "Blade Dance", ctype="Skill", cost=1, desc="Add 3 Shivs to your Hand.", idx=0, target_type="Self")
        enemy_10 = _enemy("BEETLE_0", "Shrinker Beetle", hp=10, dmg=0)
        adv_bd = combat_engine.build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy_10]},
            "player": dict(player_shrink, hand=[bd]),
        })
        self.assertFalse(adv_bd["has_guaranteed_lethal"])

    def test_06_draw_ev_extra_block_paper_krane_and_unique_alias_map(self):
        # 6A: evaluate_draw_action_expected_value uses extra_block_from_card to prevent false lethal-hazard penalty
        wither = _card("WITHER", "Wither+2", ctype="Status", cost=-2, desc="Unplayable. At the end of your turn, take 9 damage.", idx=10, can_play=False)
        player = _player([], energy=0, hp=6, max_hp=68, block=0, draw_pile=[wither, wither])
        sim_base = {"energy": 0, "stars": 0, "block": 0, "hand_count": 2, "enemies": []}
        ev_no_blk = combat_engine.evaluate_draw_action_expected_value(1, sim_base, player, [], extra_block_from_card=0)
        ev_with_blk = combat_engine.evaluate_draw_action_expected_value(1, sim_base, player, [], extra_block_from_card=10)
        self.assertLess(ev_no_blk, -200.0)
        self.assertGreater(ev_with_blk, ev_no_blk + 200.0)

        # 6B: Duplicate raw `id` among same-species enemies is NOT mapped ambiguously in target_alias_map
        cache = SessionCache(cache_path=None)
        e_a = _enemy("BOWLBUG_0", "Bowlbug A", hp=30, dmg=0, combat_id=10, raw_id="BOWLBUG")
        e_b = _enemy("BOWLBUG_1", "Bowlbug B", hp=30, dmg=0, combat_id=11, raw_id="BOWLBUG")
        strike = _card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0)
        cache.set_combat_decision(
            "combat_turn_plan",
            "active",
            {
                "round": 1,
                "source": "agent",
                "steps": [
                    {"action": "play_card", "card_id": "STRIKE_SILENT", "target_id": "BOWLBUG_0"},
                    {"action": "end_turn"},
                ],
            },
        )
        exec_tp = turn_planner.CombatSequenceExecutor()
        exec_tp.execute_step(
            {
                "state_type": "monster",
                "run": {"act": 1, "floor": 1},
                "battle": {"round": 1, "is_play_phase": True, "enemies": [e_a, e_b]},
                "player": _player([strike], energy=1),
            },
            api_post_fn=lambda p: {"status": "ok"},
            session_cache=cache,
        )
        q = cache.get_combat_decision("combat_turn_plan", "active")
        alias_map = q["expected_snapshot"]["entity_to_combat_id"]
        self.assertEqual(alias_map.get("BOWLBUG_0"), "10")
        self.assertEqual(alias_map.get("BOWLBUG_1"), "11")
        self.assertNotIn("BOWLBUG", alias_map)


if __name__ == "__main__":
    unittest.main()

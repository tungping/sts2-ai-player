"""Isolated regression tests for all 17 Silent A10 (v0.115.0) live run bugs in handover.md.

Strictly uses synthetic in-memory states and STS2-native mechanics only.
Does NOT write to real logs/, STS2 Recap/, or .session_cache.json.
"""
import os
import unittest
from unittest.mock import patch

import autoplay
from sts2_auto.core import combat_engine, event_engine, turn_planner
from sts2_auto.core.session_cache import SessionCache


def _card(
    cid,
    name=None,
    ctype="Skill",
    cost=1,
    desc="",
    idx=0,
    target_type="Self",
    upgraded=False,
    can_play=True,
    enchantment=None,
    keywords=None,
):
    c = {
        "id": cid,
        "name": name or cid.replace("_", " ").title() + ("+" if upgraded else ""),
        "type": ctype,
        "cost": str(cost),
        "description": desc,
        "index": idx,
        "target_type": target_type,
        "is_upgraded": upgraded,
        "can_play": can_play,
    }
    if enchantment is not None:
        c["enchantment"] = enchantment
    if keywords is not None:
        c["keywords"] = keywords
    return c


def _enemy(eid, name=None, hp=50, max_hp=50, block=0, dmg=0, hits=1, statuses=None, is_minion=None):
    intents = (
        [{"type": "Attack", "label": f"{dmg}x{hits}" if hits > 1 else str(dmg)}]
        if dmg > 0
        else [{"type": "Buff", "label": "Buff"}]
    )
    e = {
        "entity_id": eid,
        "id": eid,
        "name": name or eid,
        "hp": hp,
        "max_hp": max_hp,
        "block": block,
        "intents": intents,
        "status": list(statuses or []),
    }
    if is_minion is not None:
        e["is_minion"] = is_minion
    return e


def _player(hand, energy=3, hp=50, max_hp=70, block=0, status=None, relics=None, draw_pile=None, discard_pile=None):
    p = {
        "character": "The Silent",
        "hp": hp,
        "max_hp": max_hp,
        "block": block,
        "energy": energy,
        "stars": 0,
        "hand": hand,
        "status": list(status or []),
        "relics": list(relics or []),
    }
    if draw_pile is not None:
        p["draw_pile"] = list(draw_pile)
    if discard_pile is not None:
        p["discard_pile"] = list(discard_pile)
    return p


class TestHandoverSilentFixes(unittest.TestCase):
    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_01_the_hunt_in_harvest_ids_and_held_when_non_lethal(self):
        self.assertIn("THE_HUNT", combat_engine._HARVEST_CARD_IDS)

        # Case A: un-killable high-HP target -> beam search should NOT waste Exhaust The Hunt
        hunt = _card(
            "THE_HUNT",
            "The Hunt",
            ctype="Attack",
            cost=1,
            desc="Deal 10 damage. If Fatal, gain an additional card reward. Exhaust.",
            idx=0,
            target_type="AnyEnemy",
        )
        strike = _card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1, target_type="AnyEnemy")
        boss = _enemy("THE_INSATIABLE_0", "The Insatiable", hp=120, max_hp=341, dmg=0)
        state = {
            "state_type": "boss",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [boss]},
            "player": _player([hunt, strike], energy=1, hp=50, max_hp=70),
        }
        adv = combat_engine.build_combat_advisor(state)
        played_ids = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertNotIn("THE_HUNT", played_ids)

        # Case B: low-HP target where zero-damage stall is available -> Harvest Lock active & not false lethal without The Hunt
        enemy_low = _enemy("SOUL_NEXUS_0", "Soul Nexus", hp=10, max_hp=80, dmg=0, statuses=[{"id": "POISON", "amount": 12}])
        state_lock = {
            "state_type": "monster",
            "battle": {"round": 8, "is_play_phase": True, "enemies": [enemy_low]},
            "player": _player([hunt], energy=1, hp=40, max_hp=70),
        }
        adv_lock = combat_engine.build_combat_advisor(state_lock)
        self.assertTrue(adv_lock.get("harvest_lock_active"))
        self.assertTrue(any("The Hunt" in w for w in adv_lock.get("warnings", [])))
        # Kills with THE_HUNT instead of letting Poison steal
        seq_ids = [s.get("card_id") for s in adv_lock["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(seq_ids, ["THE_HUNT"])

    def test_01b_turn_planner_does_not_guardrail_intercept_harvest_stall(self):
        cache = SessionCache(cache_path=None)
        enemy = _enemy("SOUL_NEXUS_0", "Soul Nexus", hp=12, max_hp=80, dmg=0)
        strike = _card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 12 damage.", idx=0, target_type="AnyEnemy")
        hunt_in_draw = _card(
            "THE_HUNT",
            "The Hunt",
            ctype="Attack",
            cost=1,
            desc="Deal 10 damage. If Fatal, gain an additional card reward. Exhaust.",
            idx=1,
            target_type="AnyEnemy",
        )
        state = {
            "state_type": "monster",
            "run": {"act": 3, "floor": 46},
            "battle": {"round": 8, "is_play_phase": True, "enemies": [enemy]},
            "player": _player([strike], energy=1, hp=45, max_hp=70, draw_pile=[hunt_in_draw]),
        }
        cache.set_combat_decision(
            "combat_turn_plan",
            "active",
            {"steps": [{"action": "end_turn"}], "source": "agent", "round": 8},
        )
        posted = []
        exec_tp = turn_planner.CombatSequenceExecutor()
        with patch.object(
            turn_planner,
            "build_combat_advisor",
            return_value={
                "has_guaranteed_lethal": True,
                "harvest_lock_active": True,
                "lethal_sequence": [{"action": "play_card", "card_id": "STRIKE_SILENT", "label": "Strike"}],
            },
        ):
            res = exec_tp.execute_step(
                state,
                api_post_fn=lambda p: posted.append(p) or {"status": "ok"},
                session_cache=cache,
                combat_mode="smart",
            )
        self.assertEqual(res, {"kind": "STEP"})
        self.assertEqual(posted, [{"action": "end_turn"}])

    def test_02_noxious_fumes_swift_draw_first_priority(self):
        nf = _card(
            "NOXIOUS_FUMES",
            "Noxious Fumes+",
            ctype="Power",
            cost=1,
            desc="At the start of your turn, apply 3 Poison to ALL enemies.",
            idx=0,
            upgraded=True,
            enchantment={"id": "SWIFT", "name": "Swift"},
        )
        strike = _card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1, target_type="AnyEnemy")
        enemy = _enemy("BOWLBUG_0", "Bowlbug", hp=60, max_hp=60, dmg=0)
        dp = [
            _card("BACKFLIP", "Backflip", cost=1, desc="Gain 5 Block. Draw 2 cards.", idx=10),
            _card("DEFLECT", "Deflect+", cost=0, desc="Gain 7 Block.", idx=11, upgraded=True),
        ]
        state = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy]},
            "player": _player([strike, nf], energy=2, draw_pile=dp),
        }
        adv = combat_engine.build_combat_advisor(state)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("NOXIOUS_FUMES", played)
        self.assertEqual(played[0], "NOXIOUS_FUMES")

    def test_03_constrict_eot_triggers_before_enemy_poison_kill(self):
        strangler = _enemy(
            "STRANGLER_0",
            "Strangler",
            hp=10,
            max_hp=60,
            dmg=0,
            statuses=[{"id": "POISON", "amount": 15}],
        )
        defend = _card("DEFEND_SILENT", "Defend", cost=1, desc="Gain 5 Block.", idx=0)
        state = {
            "state_type": "monster",
            "battle": {"round": 6, "is_play_phase": True, "enemies": [strangler]},
            "player": _player(
                [defend],
                energy=1,
                hp=20,
                max_hp=70,
                block=2,
                status=[{"id": "CONSTRICT", "amount": 9}],
            ),
        }
        adv = combat_engine.build_combat_advisor(state)
        # Without playing Defend, player takes 9 - 2 = 7 Constrict damage BEFORE Strangler's Poison ticks!
        # So either Defend is played (block=7 -> unblocked 2) or unblocked is NOT falsely 0!
        self.assertGreater(adv["est_unblocked"], 0)
        self.assertFalse(adv["has_guaranteed_lethal"])

    def test_04_abundance_plus_high_priority_zero_cost(self):
        ab = _card(
            "ABUNDANCE",
            "Abundance+",
            ctype="Skill",
            cost=0,
            desc="Choose 1 of 3 Upgraded Powers to add into your Hand. It costs 0 this turn. Exhaust.",
            idx=0,
            upgraded=True,
        )
        strike = _card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1, target_type="AnyEnemy")
        enemy = _enemy("ENEMY_0", "Enemy", hp=80, max_hp=80, dmg=0)
        state = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy]},
            "player": _player([strike, ab], energy=1),
        }
        adv = combat_engine.build_combat_advisor(state)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played[0], "ABUNDANCE")

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_05_dex_buffs_ordered_before_block_and_toric_toughness_snapshot(self):
        anticipate = _card(
            "ANTICIPATE",
            "Anticipate+",
            ctype="Skill",
            cost=0,
            desc="Gain 4 Dexterity this turn.",
            idx=0,
            upgraded=True,
        )
        toric = _card(
            "TORIC_TOUGHNESS",
            "Toric Toughness+",
            ctype="Skill",
            cost=2,
            desc="Gain 7 Block. Gain 7 Block at the start of the next 2 turns.",
            idx=1,
            upgraded=True,
        )
        backflip = _card(
            "BACKFLIP",
            "Backflip",
            ctype="Skill",
            cost=1,
            desc="Gain 5 Block. Draw 2 cards.",
            idx=2,
        )
        enemy = _enemy("BOSS_0", "Queen", hp=200, max_hp=400, dmg=20)
        state = {
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy]},
            "player": _player([backflip, toric, anticipate], energy=3, hp=50, max_hp=70),
        }
        adv = combat_engine.build_combat_advisor(state)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("ANTICIPATE", played)
        self.assertIn("TORIC_TOUGHNESS", played)
        self.assertLess(played.index("ANTICIPATE"), played.index("TORIC_TOUGHNESS"))
        self.assertLess(played.index("ANTICIPATE"), played.index("BACKFLIP"))

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_06_deadly_poison_targets_leader_and_leg_sweep_targets_attacker(self):
        # 6A: Deadly Poison targets Kin Priest (leader), NOT fleeing Kin Follower (minion)
        priest = _enemy("KIN_PRIEST_0", "Kin Priest", hp=120, max_hp=120, dmg=0)
        follower = _enemy(
            "KIN_FOLLOWER_1",
            "Kin Follower",
            hp=10,
            max_hp=30,
            dmg=0,
            statuses=[{"id": "MINION_POWER", "amount": 1}],
            is_minion=True,
        )
        dp_card = _card(
            "DEADLY_POISON",
            "Deadly Poison",
            ctype="Skill",
            cost=1,
            desc="Apply 5 Poison.",
            idx=0,
            target_type="AnyEnemy",
        )
        adv_p = combat_engine.build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [follower, priest]},
            "player": _player([dp_card], energy=1),
        })
        dp_steps = [s for s in adv_p["recommended_sequence"] if s.get("card_id") == "DEADLY_POISON"]
        self.assertEqual(len(dp_steps), 1)
        self.assertEqual(dp_steps[0]["target_id"], "KIN_PRIEST_0")

        # 6B: Leg Sweep targets attacking Torch Head Amalgam instead of non-attacking Queen
        queen = _enemy("QUEEN_0", "Queen", hp=300, max_hp=400, dmg=0)
        amalgam = _enemy(
            "TORCH_HEAD_AMALGAM_0",
            "Torch Head Amalgam",
            hp=80,
            max_hp=100,
            dmg=24,
            statuses=[{"id": "MINION_POWER", "amount": 1}],
            is_minion=True,
        )
        leg_sweep = _card(
            "LEG_SWEEP",
            "Leg Sweep",
            ctype="Skill",
            cost=2,
            desc="Apply 2 Weak. Gain 11 Block.",
            idx=0,
            target_type="AnyEnemy",
        )
        adv_w = combat_engine.build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 5, "is_play_phase": True, "enemies": [queen, amalgam]},
            "player": _player([leg_sweep], energy=2),
        })
        ls_steps = [s for s in adv_w["recommended_sequence"] if s.get("card_id") == "LEG_SWEEP"]
        self.assertEqual(len(ls_steps), 1)
        self.assertEqual(ls_steps[0]["target_id"], "TORCH_HEAD_AMALGAM_0")

    def test_07_fan_of_knives_plus_allows_5_shivs(self):
        spec_base = combat_engine._get_shiv_generator_spec(
            _card("FAN_OF_KNIVES", "Fan of Knives", ctype="Power", cost=2, desc="Shivs hit ALL enemies.", upgraded=False)
        )
        spec_upg = combat_engine._get_shiv_generator_spec(
            _card("FAN_OF_KNIVES", "Fan of Knives+", ctype="Power", cost=2, desc="Shivs hit ALL enemies.", upgraded=True)
        )
        self.assertEqual(spec_base[0], 4)
        self.assertEqual(spec_upg[0], 5)

        cache = SessionCache(cache_path=None)
        fok_upg = _card("FAN_OF_KNIVES", "Fan of Knives+", ctype="Power", cost=2, desc="Shivs hit ALL enemies.", idx=0, upgraded=True)
        enemy = _enemy("ENEMY_0", "Enemy", hp=100, max_hp=100, dmg=0)
        state = {
            "state_type": "monster",
            "run": {"act": 2, "floor": 19},
            "battle": {"round": 3, "is_play_phase": True, "enemies": [enemy]},
            "player": _player([fok_upg], energy=2),
        }
        cache.set_combat_decision(
            "combat_turn_plan",
            "active",
            {"steps": [{"action": "play_card", "card_id": "FAN_OF_KNIVES"}, {"action": "end_turn"}], "source": "agent", "round": 3},
        )
        exec_tp = turn_planner.CombatSequenceExecutor()
        exec_tp.execute_step(state, api_post_fn=lambda p: {"status": "ok"}, session_cache=cache, combat_mode="smart")
        q = cache.get_combat_decision("combat_turn_plan", "active")
        self.assertEqual(q["expected_snapshot"]["allow_shiv_add"], 5)

    def test_08_zero_energy_no_playable_cards_suppresses_reyield(self):
        cache = SessionCache(cache_path=None)
        strike = _card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0, can_play=False)
        enemy = _enemy("ENEMY_0", "Enemy", hp=40, max_hp=40, dmg=0)
        # 8A: TurnPlan NEW_CARD_INFO suppressed when energy == 0 and no playable cards (even with empty steps!)
        cache.set_combat_decision(
            "combat_turn_plan",
            "active",
            {
                "steps": [],
                "source": "agent",
                "round": 1,
                "expected_snapshot": {
                    "act": 1,
                    "floor": 5,
                    "round": 1,
                    "enc_sig": "ENEMY_0:40",
                    "alive_enemy_ids": ["ENEMY_0"],
                    "draw_pile_len": 4,
                    "expected_hand_counts": {},
                    "step_triggers_new_info": True,
                },
            },
        )
        state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 5},
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy]},
            "player": _player([strike], energy=0, draw_pile=[strike]),
        }
        exec_tp = turn_planner.CombatSequenceExecutor()
        posted_end = []
        res = exec_tp.execute_step(
            state,
            api_post_fn=lambda p: (posted_end.append(p), {"status": "ok"})[1],
            session_cache=cache,
            combat_mode="smart",
        )
        self.assertEqual(res, {"kind": "STEP"})
        self.assertEqual(posted_end, [{"action": "end_turn"}])

        # 8B: autoplay does not set popup_interrupt for hand_select when energy == 0 and no playable cards
        cache.set_combat_decision("combat_turn_plan", "active", {"steps": [{"action": "end_turn"}], "source": "agent", "round": 1})
        hs_state = {
            "state_type": "hand_select",
            "run": {"act": 1, "floor": 5},
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy]},
            "player": _player([strike], energy=0),
            "hand_select": {"prompt": "Choose a card to discard.", "cards": [strike], "min_select": 1, "max_select": 1},
        }
        autoplay.dispatch_state(hs_state, yield_for_agent=True, session_cache=cache, api_post_fn=lambda p: {"status": "ok"})
        self.assertIsNone(cache.get_combat_decision("combat_turn_plan_meta", "popup_interrupt"))

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_09_burst_plus_synergy_and_zero_cost_played(self):
        burst = _card(
            "BURST",
            "Burst+",
            ctype="Skill",
            cost=0,
            desc="This turn, your next 2 Skills are played twice.",
            idx=0,
            upgraded=True,
        )
        dp_card = _card(
            "DEADLY_POISON",
            "Deadly Poison",
            ctype="Skill",
            cost=1,
            desc="Apply 5 Poison.",
            idx=1,
            target_type="AnyEnemy",
        )
        defend = _card("DEFEND_SILENT", "Defend", cost=1, desc="Gain 5 Block.", idx=2)
        enemy = _enemy("BOSS_0", "Enemy", hp=150, max_hp=150, dmg=10)
        state = {
            "state_type": "elite",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [enemy]},
            "player": _player([dp_card, defend, burst], energy=2),
        }
        adv = combat_engine.build_combat_advisor(state)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("BURST", played)
        self.assertEqual(played[0], "BURST")

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_10_snakebite_avoids_reviving_illusion_minion(self):
        obscura = _enemy("THE_OBSCURA_0", "The Obscura", hp=120, max_hp=120, dmg=0)
        parafright = _enemy(
            "PARAFRIGHT_1",
            "Parafright",
            hp=30,
            max_hp=30,
            dmg=0,
            statuses=[{"id": "ILLUSION_POWER", "amount": 1}],
            is_minion=True,
        )
        snakebite = _card(
            "SNAKEBITE",
            "Snakebite+",
            ctype="Skill",
            cost=2,
            desc="Retain. Apply 10 Poison.",
            idx=0,
            target_type="AnyEnemy",
            upgraded=True,
            keywords=[{"name": "Retain"}],
        )
        adv = combat_engine.build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [parafright, obscura]},
            "player": _player([snakebite], energy=2),
        })
        sb_steps = [s for s in adv["recommended_sequence"] if s.get("card_id") == "SNAKEBITE"]
        if sb_steps:
            self.assertEqual(sb_steps[0]["target_id"], "THE_OBSCURA_0")

    def test_11_backflip_at_1e_clean_draw_pile_is_played(self):
        backflip = _card("BACKFLIP", "Backflip", cost=1, desc="Gain 5 Block. Draw 2 cards.", idx=0)
        dp = [
            _card("DEFEND_SILENT", "Defend", cost=1, desc="Gain 5 Block.", idx=10),
            _card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=11, target_type="AnyEnemy"),
            _card("LEG_SWEEP", "Leg Sweep", cost=2, desc="Apply 2 Weak. Gain 11 Block.", idx=12, target_type="AnyEnemy"),
        ]
        enemy = _enemy("THE_INSATIABLE_0", "The Insatiable", hp=250, max_hp=341, dmg=0)
        state = {
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy]},
            "player": _player([backflip], energy=1, draw_pile=dp),
        }
        adv = combat_engine.build_combat_advisor(state)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played, ["BACKFLIP"])

    def test_12_sandpit_1_warning_matches_poison_lethal(self):
        insatiable = _enemy(
            "THE_INSATIABLE_0",
            "The Insatiable",
            hp=10,
            max_hp=341,
            dmg=0,
            statuses=[{"id": "SANDPIT", "amount": 1}, {"id": "POISON", "amount": 20}],
        )
        state = {
            "state_type": "boss",
            "battle": {"round": 11, "is_play_phase": True, "enemies": [insatiable]},
            "player": _player([], energy=0, hp=30, max_hp=70),
        }
        adv = combat_engine.build_combat_advisor(state)
        self.assertTrue(adv["has_guaranteed_lethal"])
        self.assertFalse(any("Sandpit=1 CRITICAL" in w for w in adv["warnings"]))
        self.assertTrue(any("Sandpit=1 (resolved)" in w for w in adv["warnings"]))

    def test_13_wish_yields_in_smart_mode_and_held_at_0e(self):
        # 13A: Wish card_select yields COMBAT_GENERATED_CARD_CHOICE
        cands = [
            _card("BACKFLIP", "Backflip", cost=1, desc="Gain 5 Block. Draw 2 cards.", idx=0),
            _card("DEADLY_POISON", "Deadly Poison", cost=1, desc="Apply 5 Poison.", idx=1),
        ]
        enemy = _enemy("ENEMY_0", "Enemy", hp=100, max_hp=100, dmg=0)
        cs_state = {
            "state_type": "card_select",
            "in_combat": True,
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy]},
            "player": _player([], energy=1, draw_pile=cands),
            "card_select": {
                "screen_type": "simple",
                "prompt": "Choose a card to put into your hand.",
                "cards": cands,
                "target_count": 1,
            },
        }
        res = event_engine.handle_card_select(cs_state, api_post_fn=lambda p: {"status": "ok"}, yield_for_agent=True)
        self.assertIsInstance(res, dict)
        self.assertEqual(res.get("yield_type"), "COMBAT_GENERATED_CARD_CHOICE")
        self.assertTrue(res.get("is_from_draw_pile"))

        # 13B: Wish held at 0E when draw pile only contains unplayable 1+/2-cost cards
        wish = _card("WISH", "Wish", cost=0, desc="Put a card from your Draw Pile into your Hand. Exhaust.", idx=0)
        state_wish = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [enemy]},
            "player": _player([wish], energy=0, draw_pile=cands),
        }
        adv_w = combat_engine.build_combat_advisor(state_wish)
        played = [s.get("card_id") for s in adv_w["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertNotIn("WISH", played)

    def test_14_ice_cream_banks_energy_instead_of_hitting_block(self):
        strike = _card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0, target_type="AnyEnemy")
        enemy = _enemy("ENEMY_0", "Enemy", hp=100, max_hp=100, block=20, dmg=0)
        state = {
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [enemy]},
            "player": _player([strike], energy=1, relics=[{"id": "ICE_CREAM", "name": "Ice Cream"}]),
        }
        adv = combat_engine.build_combat_advisor(state)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played, [])

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_15_survivor_ordered_after_needed_defends(self):
        survivor = _card("SURVIVOR", "Survivor", cost=1, desc="Gain 8 Block. Discard 1 card.", idx=0)
        d1 = _card("DEFEND_SILENT", "Defend", cost=1, desc="Gain 5 Block.", idx=1)
        d2 = _card("DEFEND_SILENT", "Defend", cost=1, desc="Gain 5 Block.", idx=2)
        enemy = _enemy("OWL_0", "Owl Magistrate", hp=120, max_hp=120, dmg=18)
        state = {
            "state_type": "monster",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [enemy]},
            "player": _player([survivor, d1, d2], energy=3, hp=40, max_hp=70),
        }
        adv = combat_engine.build_combat_advisor(state)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played, ["DEFEND_SILENT", "DEFEND_SILENT", "SURVIVOR"])
        self.assertEqual(adv["est_unblocked"], 0)

    def test_16_nightmare_hand_select_yields_in_smart_mode(self):
        outbreak = _card("OUTBREAK", "Outbreak", cost=3, desc="Apply 9 Poison to ALL enemies. Poison triggers immediately.", idx=0)
        dp_card = _card("DEADLY_POISON", "Deadly Poison", cost=1, desc="Apply 5 Poison.", idx=1)
        hs_state = {
            "state_type": "hand_select",
            "hand_select": {
                "prompt": "Choose a card.",
                "mode": "simple",
                "cards": [outbreak, dp_card],
                "min_select": 1,
                "max_select": 1,
            },
        }
        res = event_engine.handle_hand_select(hs_state, api_post_fn=lambda p: {"status": "ok"}, yield_for_agent=True)
        self.assertIsInstance(res, dict)
        self.assertEqual(res.get("yield_type"), "COMBAT_HAND_SELECT_DECISION")

    def test_17_aeonglass_wither_plus_2_draw_risk_avoids_backflip(self):
        wither = _card(
            "WITHER",
            "Wither+2",
            ctype="Status",
            cost=-2,
            desc="Unplayable. At the end of your turn, if this is in your Hand, take 9 damage.",
            idx=10,
            can_play=False,
        )
        dp = [
            dict(wither, index=10),
            dict(wither, index=11),
            _card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=12),
            _card("DEFEND_SILENT", "Defend", cost=1, desc="Gain 5 Block.", idx=13),
            _card("DEFEND_SILENT", "Defend", cost=1, desc="Gain 5 Block.", idx=14),
            _card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=15),
            _card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=16),
        ]
        backflip = _card("BACKFLIP", "Backflip", cost=1, desc="Gain 5 Block. Draw 2 cards.", idx=0)
        aeonglass = _enemy("AEONGLASS_0", "Aeonglass", hp=150, max_hp=450, dmg=44)
        state = {
            "state_type": "boss",
            "battle": {"round": 7, "is_play_phase": True, "enemies": [aeonglass]},
            "player": _player([backflip], energy=1, hp=6, max_hp=68, block=45, draw_pile=dp),
        }
        adv = combat_engine.build_combat_advisor(state)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played, [])
        self.assertEqual(adv["est_unblocked"], 0)


if __name__ == "__main__":
    unittest.main()

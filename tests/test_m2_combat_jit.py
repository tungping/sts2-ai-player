import os
import shutil
import tempfile
import unittest
from unittest import mock

import sts2_auto
from sts2_auto import combat as combat_facade
from sts2_auto.core import combat_engine, event_engine, monster_engine
from sts2_auto.core.session_cache import SessionCache, compute_combat_state_bucket
from sts2_auto.state import run_history


def _prio_fn(e):
    return float(e.get("threat") or 0) + monster_engine.get_monster_combat_focus_bonus(e, 1)


def _is_minion_fn(e):
    return any(
        "MINION" in str(st.get("id") or "").upper()
        for st in (e.get("status") or e.get("statuses") or e.get("powers") or [])
    )


class TestM2CombatJitAndTactics(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="sts2_m2_test_")
        self.cache_path = os.path.join(self.tmpdir, ".session_cache.json")
        self.cache = SessionCache(cache_path=self.cache_path, seed="M2_SEED_001")
        self._sleep_patch = mock.patch("time.sleep", return_value=None)
        self._sleep_patch.start()
        self._saved_history = {
            "seed": run_history.get("seed"),
            "character": run_history.get("character"),
            "act": run_history.get("act"),
            "floor": run_history.get("floor"),
            "next_node_is_boss": run_history.get("next_node_is_boss"),
            "last_combat_state": run_history.get("last_combat_state"),
            "tracked_deck": list(run_history.get("tracked_deck") or []),
            "current_room_type": run_history.get("current_room_type"),
            "harvest_stall_turns": run_history.get("harvest_stall_turns", 0),
            "_harvest_last_stall_round": run_history.get("_harvest_last_stall_round", 0),
            "_harvest_prev_round": run_history.get("_harvest_prev_round", 0),
            "_harvest_encounter_sig": run_history.get("_harvest_encounter_sig"),
        }
        run_history["seed"] = "M2_SEED_001"
        run_history["act"] = 1
        run_history["next_node_is_boss"] = False
        run_history["last_combat_state"] = {}
        run_history["harvest_stall_turns"] = 0
        run_history["_harvest_last_stall_round"] = 0
        run_history["_harvest_prev_round"] = 0
        run_history["_harvest_encounter_sig"] = None

    def tearDown(self):
        self._sleep_patch.stop()
        for k, v in self._saved_history.items():
            run_history[k] = v
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_1_live_draw_pile_hypergeometric_and_reshuffle(self):
        enemy = {
            "entity_id": "e1",
            "name": "Spiny Toad",
            "hp": 40,
            "max_hp": 40,
            "block": 0,
            "threat": 14,
            "intents": [{"type": "Attack", "label": "14"}],
            "status": [],
        }
        acrobatics = {
            "id": "ACROBATICS",
            "name": "Acrobatics",
            "cost": 1,
            "type": "Skill",
            "target_type": "Self",
            "can_play": True,
            "description": "Draw 3 cards. Discard 1 card.",
        }
        leap_dp = {
            "id": "LEAP",
            "name": "Leap",
            "cost": 1,
            "type": "Skill",
            "description": "Gain 9 Block.",
        }
        shrug_dp = {
            "id": "SHRUG_IT_OFF",
            "name": "Shrug It Off",
            "cost": 1,
            "type": "Skill",
            "description": "Gain 8 Block. Draw 1 card.",
        }
        burn_dp = {
            "id": "BURN",
            "name": "Burn",
            "cost": -2,
            "type": "Status",
            "description": "Unplayable. At the end of your turn, take 2 damage.",
        }
        slimed_dp = {
            "id": "SLIMED",
            "name": "Slimed",
            "cost": 1,
            "type": "Status",
            "description": "Exhaust.",
        }

        # Case A: Draw pile holds two high-block cards when facing 14 incoming threat
        player_good = {
            "hp": 50,
            "max_hp": 70,
            "block": 0,
            "energy": 2,
            "stars": 0,
            "character": "Silent",
            "hand": [dict(acrobatics, index=0)],
            "draw_pile": [dict(leap_dp), dict(shrug_dp)],
            "discard_pile": [],
            "status": [],
            "relics": [],
        }
        ev_good = combat_engine.evaluate_draw_action_expected_value(
            2, {"energy": 1, "stars": 0, "block": 0}, player_good, [enemy]
        )
        self.assertGreater(ev_good, 25.0)

        card_good, _, score_good, _, _ = combat_engine.beam_search_best_turn_action(
            hand=player_good["hand"],
            energy=2,
            stars=0,
            player=player_good,
            alive_enemies=[enemy],
            enemy_threats={"e1": 14},
            enemy_priority_fn=_prio_fn,
            is_minion_fn=_is_minion_fn,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNotNone(card_good)
        self.assertEqual(card_good["id"], "ACROBATICS")

        # Case B: Toxic draw pile (only Burn & Slimed) -> negative EV -> Beam Search refuses draw
        player_toxic = {
            "hp": 50,
            "max_hp": 70,
            "block": 0,
            "energy": 2,
            "stars": 0,
            "character": "Silent",
            "hand": [dict(acrobatics, index=0)],
            "draw_pile": [dict(burn_dp), dict(slimed_dp)],
            "discard_pile": [],
            "status": [],
            "relics": [],
        }
        ev_toxic = combat_engine.evaluate_draw_action_expected_value(
            2, {"energy": 1, "stars": 0, "block": 0}, player_toxic, [enemy]
        )
        self.assertLess(ev_toxic, 0.0)

        card_toxic, _, _, _, _ = combat_engine.beam_search_best_turn_action(
            hand=player_toxic["hand"],
            energy=2,
            stars=0,
            player=player_toxic,
            alive_enemies=[enemy],
            enemy_threats={"e1": 14},
            enemy_priority_fn=_prio_fn,
            is_minion_fn=_is_minion_fn,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNone(card_toxic)

        # Case B Reshuffle Boundary: draw_count=3 pulls 1 good top-of-draw card + 2 toxic discards
        player_reshuffle = {
            "hp": 50,
            "max_hp": 70,
            "block": 0,
            "energy": 2,
            "stars": 0,
            "character": "Silent",
            "hand": [dict(acrobatics, index=0)],
            "draw_pile": [dict(leap_dp)],
            "discard_pile": [dict(burn_dp), dict(slimed_dp)],
            "status": [],
            "relics": [],
        }
        ev_clean_reshuffle = combat_engine.evaluate_draw_action_expected_value(
            3,
            {"energy": 1, "stars": 0, "block": 0},
            dict(player_reshuffle, discard_pile=[dict(shrug_dp), dict(leap_dp)]),
            [enemy],
        )
        ev_dirty_reshuffle = combat_engine.evaluate_draw_action_expected_value(
            3, {"energy": 1, "stars": 0, "block": 0}, player_reshuffle, [enemy]
        )
        self.assertGreater(ev_clean_reshuffle, ev_dirty_reshuffle + 25.0)
        # Baseline idle turn against 14 incoming threat scores -168.4; playing Acrobatics into good draw_pile beats idle & toxic draw!
        self.assertGreater(score_good, -150.0)
        self.assertGreater(ev_good, ev_toxic + 50.0)

    def test_2_jit_slope_and_sequence_hooks_in_beam_search(self):
        enemy = {
            "entity_id": "e_jit",
            "name": "Spiny Toad",
            "hp": 60,
            "max_hp": 60,
            "block": 0,
            "threat": 10,
            "intents": [{"type": "Attack", "label": "10"}],
            "status": [{"id": "VOLATILE_SHELL", "name": "Volatile Shell", "description": "Penalize unblocked hits", "amount": 1}],
        }
        # Part A: post_card_dmg_proc hook card vs 0-cost cards -> proc card MUST be played first!
        choke_proc = {
            "id": "SPIRIT_OF_ASH",
            "name": "Spirit of Ash",
            "cost": 1,
            "type": "Skill",
            "target_type": "AnyEnemy",
            "can_play": True,
            "index": 0,
            "description": "Until end of turn, each card played shocks the target.",
        }
        free_slice = {
            "id": "FLASH_OF_STEEL",
            "name": "Flash of Steel",
            "cost": 0,
            "type": "Attack",
            "target_type": "AnyEnemy",
            "can_play": True,
            "index": 1,
            "description": "Deal 5 damage.",
        }
        free_defend = {
            "id": "DEFLECT",
            "name": "Deflect",
            "cost": 0,
            "type": "Skill",
            "target_type": "Self",
            "can_play": True,
            "index": 2,
            "description": "Gain 6 Block.",
        }
        player_a = {
            "hp": 50,
            "max_hp": 70,
            "block": 0,
            "energy": 1,
            "stars": 0,
            "character": "Silent",
            "hand": [free_slice, free_defend, choke_proc],
            "status": [],
            "relics": [],
        }
        bucket_a = compute_combat_state_bucket(player_a, [enemy])
        self.cache.set_combat_scalar(
            "SPIRIT_OF_ASH",
            "Until end of turn, each card played shocks the target",
            {"post_card_dmg_proc": 6.0, "utility_delta": 2.0},
            state_bucket=bucket_a,
        )
        self.cache.set_combat_scalar(
            "ENEMY_STATUS::VOLATILE_SHELL",
            "Penalize unblocked hits",
            {"per_unblocked_hit_penalty": 0.0, "target_priority_delta": 10.0},
            state_bucket=bucket_a,
        )
        first_a, _, _, trace_a, _ = combat_engine.beam_search_best_turn_action(
            hand=player_a["hand"],
            energy=1,
            stars=0,
            player=player_a,
            alive_enemies=[enemy],
            enemy_threats={"e_jit": 10},
            enemy_priority_fn=_prio_fn,
            is_minion_fn=_is_minion_fn,
            effective_block=0,
            hand_status_dmg=0,
            session_cache=self.cache,
            state_bucket=bucket_a,
        )
        self.assertIsNotNone(first_a)
        self.assertEqual(first_a["id"], "SPIRIT_OF_ASH", f"Expected proc starter first, got trace={trace_a}")

        # Part B: blk_per_rem_non_atk slope + consumes_rem_hand -> Attack plays first BEFORE burning hand!
        ash_wall = {
            "id": "BURNING_PACT",
            "name": "Burning Pact",
            "cost": 1,
            "type": "Skill",
            "target_type": "Self",
            "can_play": True,
            "index": 0,
            "description": "Turn leftover non-attack options into armor.",
        }
        heavy_atk = {
            "id": "UPPERCUT",
            "name": "Uppercut",
            "cost": 1,
            "type": "Attack",
            "target_type": "AnyEnemy",
            "can_play": True,
            "index": 1,
            "description": "Deal 14 damage.",
        }
        filler_skill = {
            "id": "SHRUG_IT_OFF",
            "name": "Shrug It Off",
            "cost": 2,
            "type": "Skill",
            "target_type": "Self",
            "can_play": False,
            "index": 2,
            "description": "Expensive setup.",
        }
        player_b = {
            "hp": 50,
            "max_hp": 70,
            "block": 0,
            "energy": 2,
            "stars": 0,
            "character": "Ironclad",
            "hand": [ash_wall, heavy_atk, filler_skill],
            "status": [],
            "relics": [],
        }
        bucket_b = compute_combat_state_bucket(player_b, [enemy])
        self.cache.set_combat_scalar(
            "BURNING_PACT",
            "Turn leftover non-attack options into armor",
            {"blk_per_rem_non_atk": 5.0, "consumes_rem_hand": True, "utility_delta": 999.0},
            state_bucket=bucket_b,
        )
        first_b, _, _, trace_b, unblk_b = combat_engine.beam_search_best_turn_action(
            hand=player_b["hand"],
            energy=2,
            stars=0,
            player=player_b,
            alive_enemies=[enemy],
            enemy_threats={"e_jit": 10},
            enemy_priority_fn=_prio_fn,
            is_minion_fn=_is_minion_fn,
            effective_block=0,
            hand_status_dmg=0,
            session_cache=self.cache,
            state_bucket=bucket_b,
        )
        self.assertIsNotNone(first_b)
        self.assertEqual(first_b["id"], "UPPERCUT", f"Attack must fire before consumes_rem_hand, got {trace_b}")
        self.assertEqual(unblk_b, 5)  # 10 threat absorbed by 5 block from remaining non-attack filler

    def test_3_information_first_rng_card_generation(self):
        enemy = {
            "entity_id": "e1",
            "name": "Louse Progenitor",
            "hp": 45,
            "max_hp": 45,
            "block": 0,
            "threat": 6,
            "intents": [{"type": "Attack", "label": "6"}],
            "status": [],
        }
        strike = {
            "id": "STRIKE_DEFECT",
            "name": "Strike",
            "cost": 1,
            "type": "Attack",
            "target_type": "AnyEnemy",
            "can_play": True,
            "index": 0,
            "description": "Deal 6 damage.",
        }
        defend = {
            "id": "DEFEND_DEFECT",
            "name": "Defend",
            "cost": 1,
            "type": "Skill",
            "target_type": "Self",
            "can_play": True,
            "index": 1,
            "description": "Gain 5 Block.",
        }
        white_noise = {
            "id": "WHITE_NOISE",
            "name": "White Noise",
            "cost": 1,
            "type": "Skill",
            "target_type": "Self",
            "can_play": True,
            "index": 2,
            "description": "Add a random Power card into your hand. It costs 0 this turn.",
        }
        player = {
            "hp": 60,
            "max_hp": 70,
            "block": 0,
            "energy": 2,
            "stars": 0,
            "character": "Defect",
            "hand": [strike, defend, white_noise],
            "status": [],
            "relics": [],
        }
        # Pre-play JIT check must NOT hang on White Noise itself so we open RNG first
        jit_req = combat_engine.check_combat_jit_requirements(
            {"battle": {"enemies": [enemy], "round": 1}, "player": player},
            session_cache=self.cache,
        )
        self.assertIsNone(jit_req)

        first_card, _, _, trace, _ = combat_engine.beam_search_best_turn_action(
            hand=player["hand"],
            energy=2,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"e1": 6},
            enemy_priority_fn=_prio_fn,
            is_minion_fn=_is_minion_fn,
            effective_block=0,
            hand_status_dmg=0,
            session_cache=self.cache,
        )
        self.assertIsNotNone(first_card)
        self.assertEqual(first_card["id"], "WHITE_NOISE", f"Expected White Noise first, got {trace}")

        # Once the 3-choose-1 generated card popup opens in combat, yield_for_agent must trigger
        popup_state = {
            "state_type": "card_reward",
            "battle": {"is_play_phase": False, "round": 1, "enemies": [enemy]},
            "player": player,
            "card_reward": {
                "cards": [
                    {"id": "DEFRAGMENT", "name": "Defragment", "cost": 0, "index": 0},
                    {"id": "ECHO_FORM", "name": "Echo Form", "cost": 0, "index": 1},
                    {"id": "LOOP", "name": "Loop", "cost": 0, "index": 2},
                ]
            },
        }
        res_yield = event_engine.handle_card_reward(popup_state, yield_for_agent=True)
        self.assertIsInstance(res_yield, dict)
        self.assertEqual(res_yield["status"], "YIELD_FOR_AGENT")
        self.assertEqual(res_yield["yield_type"], "COMBAT_GENERATED_CARD_CHOICE")

    def test_4_combat_popup_sly_and_hologram_sim(self):
        enemy = {
            "entity_id": "e1",
            "name": "Grave Moth",
            "hp": 45,
            "max_hp": 45,
            "block": 0,
            "threat": 8,
            "intents": [{"type": "Attack", "label": "8"}],
            "status": [],
        }
        # Part A: Combat Discard popup auto-picks Sly Reflex immediately with 0 yield
        reflex = {
            "id": "REFLEX",
            "name": "Reflex",
            "cost": -2,
            "type": "Skill",
            "index": 0,
            "keywords": [{"name": "Sly"}],
            "description": "Sly. Draw 2 cards.",
        }
        strike = {"id": "STRIKE_SILENT", "name": "Strike", "cost": 1, "type": "Attack", "index": 1, "description": "Deal 6 damage."}
        defend = {"id": "DEFEND_SILENT", "name": "Defend", "cost": 1, "type": "Skill", "index": 2, "description": "Gain 5 Block."}

        posted_a = []
        hand_sel_state = {
            "state_type": "hand_select",
            "battle": {"enemies": [enemy]},
            "player": {"hp": 50, "max_hp": 70, "block": 0},
            "hand_select": {
                "prompt": "Discard 1 card.",
                "mode": "discard",
                "cards": [strike, defend, reflex],
            },
        }
        event_engine.handle_hand_select(
            hand_sel_state,
            api_post_fn=lambda p: (posted_a.append(p), {"status": "ok"})[1],
            yield_for_agent=True,
        )
        self.assertEqual(posted_a[0], {"action": "combat_select_card", "card_index": 0})
        self.assertEqual(posted_a[-1], {"action": "combat_confirm_selection"})

        # Part B: Hologram discard retrieval simulation picks affordable lifesaving Leap (1 cost, 9 block)
        bludgeon = {
            "id": "BLUDGEON",
            "name": "Bludgeon",
            "cost": 3,
            "type": "Attack",
            "target_type": "AnyEnemy",
            "index": 0,
            "description": "Deal 32 damage.",
        }
        leap = {
            "id": "LEAP",
            "name": "Leap",
            "cost": 1,
            "type": "Skill",
            "target_type": "Self",
            "index": 1,
            "description": "Gain 9 Block.",
        }
        posted_b = []
        holo_state = {
            "state_type": "card_select",
            "unblocked": 8,
            "battle": {"round": 1, "enemies": [enemy]},
            "player": {"hp": 25, "max_hp": 70, "block": 0, "energy": 1, "stars": 0, "hand": [], "character": "Defect"},
            "card_select": {
                "prompt": "Choose 1 card from your discard pile to put into your hand.",
                "screen_type": "discard_pile",
                "target_count": 1,
                "cards": [bludgeon, leap],
            },
        }
        res_holo = event_engine.handle_card_select(
            holo_state,
            api_post_fn=lambda p: (posted_b.append(p), {"status": "ok"})[1],
            yield_for_agent=True,
        )
        self.assertIsNone(res_holo)
        self.assertEqual(posted_b[0], {"action": "select_card", "index": 1})

        # Part C: Multi-card Dredge retrieval yields to AI when yield_for_agent=True
        dredge_state = dict(
            holo_state,
            card_select={
                "prompt": "Select 3 cards from your discard pile.",
                "screen_type": "discard_pile",
                "target_count": 3,
                "cards": [bludgeon, leap, dict(strike, index=2)],
            },
        )
        res_dredge = event_engine.handle_card_select(dredge_state, yield_for_agent=True)
        self.assertIsInstance(res_dredge, dict)
        self.assertEqual(res_dredge["status"], "YIELD_FOR_AGENT")
        self.assertEqual(res_dredge["yield_type"], "COMBAT_CARD_SELECT_DECISION")

    def test_5_cross_turn_star_and_osty_preservation(self):
        # Part A: Regent hoards 3 Stars when Big Bang (5 Stars) awaits in draw_pile and enemy is non-threatening
        chilling_enemy = {
            "entity_id": "e1",
            "name": "Dung Beetle",
            "hp": 50,
            "max_hp": 50,
            "block": 0,
            "threat": 0,
            "intents": [{"type": "Buff", "label": ""}],
            "status": [],
        }
        weak_star_atk = {
            "id": "CONQUEROR",
            "name": "Conqueror",
            "cost": 0,
            "star_cost": 2,
            "type": "Attack",
            "target_type": "AnyEnemy",
            "can_play": True,
            "index": 0,
            "description": "Spend 2 Stars. Deal 4 damage.",
        }
        big_bang = {
            "id": "BIG_BANG",
            "name": "Big Bang",
            "cost": 1,
            "star_cost": 5,
            "type": "Attack",
            "description": "Deal 35 damage to ALL enemies.",
        }
        regent_player = {
            "hp": 65,
            "max_hp": 75,
            "block": 0,
            "energy": 1,
            "stars": 3,
            "character": "Regent",
            "hand": [weak_star_atk],
            "draw_pile": [big_bang],
            "status": [],
            "relics": [],
        }
        first_r, _, _, _, _ = combat_engine.beam_search_best_turn_action(
            hand=regent_player["hand"],
            energy=1,
            stars=3,
            player=regent_player,
            alive_enemies=[chilling_enemy],
            enemy_threats={"e1": 0},
            enemy_priority_fn=_prio_fn,
            is_minion_fn=_is_minion_fn,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNone(first_r, "Should preserve 3 Stars for Big Bang instead of burning 2 Stars for 4 chip damage")

        # Part B: Necrobinder refuses Bone Shards sacrifice of 25 HP Osty when fight is non-lethal
        bulky_enemy = {
            "entity_id": "e2",
            "name": "Byrdonis",
            "hp": 60,
            "max_hp": 60,
            "block": 0,
            "threat": 0,
            "intents": [{"type": "Buff", "label": ""}],
            "status": [],
        }
        bone_shards = {
            "id": "BONE_SHARDS",
            "name": "Bone Shards",
            "cost": 1,
            "type": "Attack",
            "target_type": "AllEnemies",
            "can_play": True,
            "index": 0,
            "description": "Deal 12 damage to ALL enemies. Osty dies.",
        }
        necro_player = {
            "hp": 55,
            "max_hp": 70,
            "block": 0,
            "energy": 3,
            "stars": 0,
            "character": "Necrobinder",
            "pets": [{"name": "Osty", "alive": True, "hp": 25, "block": 0}],
            "hand": [bone_shards],
            "status": [],
            "relics": [],
        }
        first_n, _, _, _, _ = combat_engine.beam_search_best_turn_action(
            hand=necro_player["hand"],
            energy=3,
            stars=0,
            player=necro_player,
            alive_enemies=[bulky_enemy],
            enemy_threats={"e2": 0},
            enemy_priority_fn=_prio_fn,
            is_minion_fn=_is_minion_fn,
            effective_block=25,
            hand_status_dmg=0,
        )
        self.assertIsNone(first_n, "Must NOT sacrifice 25 HP Osty via Bone Shards when enemy survives")

    def test_6_harvest_lock_stalling_for_feed_and_hand_of_greed(self):
        enemy = {
            "entity_id": "e_stall",
            "name": "Grave Moth",
            "hp": 8,
            "max_hp": 50,
            "block": 0,
            "threat": 6,
            "intents": [{"type": "Attack", "label": "6"}],
            "status": [],
        }
        defend = {
            "id": "DEFEND_IRONCLAD",
            "name": "Defend",
            "cost": 1,
            "type": "Skill",
            "target_type": "Self",
            "can_play": True,
            "index": 0,
            "description": "Gain 8 Block.",
        }
        strike = {
            "id": "STRIKE_IRONCLAD",
            "name": "Strike",
            "cost": 1,
            "type": "Attack",
            "target_type": "AnyEnemy",
            "can_play": True,
            "index": 1,
            "description": "Deal 6 damage.",
        }
        pommel = {
            "id": "POMMEL_STRIKE",
            "name": "Pommel Strike",
            "cost": 1,
            "type": "Attack",
            "target_type": "AnyEnemy",
            "can_play": True,
            "index": 2,
            "description": "Deal 9 damage. Draw 1 card.",
        }
        feed = {
            "id": "FEED",
            "name": "Feed",
            "cost": 1,
            "type": "Attack",
            "target_type": "AnyEnemy",
            "can_play": True,
            "index": 3,
            "description": "Deal 10 damage. If Fatal, raise your Max HP by 3.",
        }
        player = {
            "hp": 60,
            "max_hp": 80,
            "block": 0,
            "energy": 3,
            "stars": 0,
            "character": "Ironclad",
            "hand": [pommel, defend, strike],
            "draw_pile": [feed],
            "discard_pile": [],
            "status": [],
            "relics": [],
        }

        first_card, _, _, trace, unblk = combat_engine.beam_search_best_turn_action(
            hand=player["hand"],
            energy=3,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"e_stall": 6},
            enemy_priority_fn=_prio_fn,
            is_minion_fn=_is_minion_fn,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNotNone(first_card)
        self.assertEqual(unblk, 0)
        self.assertFalse(any("Pommel" in step for step in trace), f"Pommel Strike stole Feed kill: {trace}")
        self.assertIn(first_card["id"], {"DEFEND_IRONCLAD", "STRIKE_IRONCLAD"})

        # Also verify end-to-end handle_combat refuses Stage-2 lethal steal and uses Defend/Strike stall
        posted = []
        state = {
            "state_type": "monster",
            "battle": {"is_play_phase": True, "round": 3, "enemies": [enemy]},
            "player": player,
        }
        combat_facade.handle_combat(
            state, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1]
        )
        self.assertTrue(posted)
        self.assertIn(posted[0]["card_index"], (0, 1))

        # When Feed IS in hand, Feed takes top priority for the harvest kill
        player_with_feed = dict(player, hand=[pommel, defend, feed], draw_pile=[])
        feed_first, _, _, feed_trace, _ = combat_engine.beam_search_best_turn_action(
            hand=player_with_feed["hand"],
            energy=3,
            stars=0,
            player=player_with_feed,
            alive_enemies=[enemy],
            enemy_threats={"e_stall": 6},
            enemy_priority_fn=_prio_fn,
            is_minion_fn=_is_minion_fn,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNotNone(feed_first)
        self.assertEqual(feed_first["id"], "FEED", f"Feed must take kill priority, got {feed_trace}")

    def test_7_tactic5_potion_stop_loss_and_jit_yield_payload(self):
        self.assertGreaterEqual(sts2_auto.__version__, "2.2.0")
        # Verify stop-loss triggers cleanly on all 4 M2 conditions
        pot = {"id": "FIRE_POTION", "name": "Fire Potion", "slot": 0, "can_use_in_combat": True, "description": "Deal 20 damage."}
        base_state = {
            "state_type": "monster",
            "battle": {"round": 2, "enemies": [{"entity_id": "e1", "name": "Spiny Toad", "hp": 30, "block": 0, "threat": 10}]},
            "player": {"hp": 45, "max_hp": 80, "block": 0, "max_potion_slots": 3, "potions": [pot]},
        }
        res_unblk = combat_engine.should_trigger_potion_stop_loss(base_state, predicted_unblocked=9, best_attack_dmg=0)
        self.assertTrue(res_unblk["should_yield"])
        self.assertIn("unblocked_9>=8", res_unblk["reasons"])

        with mock.patch.object(combat_engine, "get_macro_param", side_effect=lambda k, d=None, character="": {"rest_hp_threshold": 0.48, "act2_rest_hp_threshold": 0.58, "boss_rest_hp_threshold": 0.72}.get(k, d)):
            res_smith = combat_engine.should_trigger_potion_stop_loss(
                {
                    "state_type": "monster",
                    "act": 1,
                    "battle": {"round": 2, "enemies": [{"entity_id": "e1", "name": "Slime", "hp": 40, "block": 0, "threat": 6}]},
                    "player": {"hp": 40, "max_hp": 80, "block": 0, "max_potion_slots": 3, "potions": [pot]},
                },
                predicted_unblocked=4,
                best_attack_dmg=6,
            )
            self.assertTrue(res_smith["should_yield"])
            self.assertIn("smith_to_rest_degradation", res_smith["reasons"])
            self.assertAlmostEqual(res_smith["rest_hp_threshold"], 38.4, places=1)

            res_act2_smith = combat_engine.should_trigger_potion_stop_loss(
                {
                    "state_type": "monster",
                    "act": 2,
                    "battle": {"round": 2, "enemies": [{"entity_id": "e1", "name": "Slime", "hp": 40, "block": 0, "threat": 6}]},
                    "player": {"hp": 48, "max_hp": 80, "block": 0, "max_potion_slots": 3, "potions": [pot]},
                },
                predicted_unblocked=4,
                best_attack_dmg=6,
            )
            self.assertTrue(res_act2_smith["should_yield"])
            self.assertAlmostEqual(res_act2_smith["rest_hp_threshold"], 46.4, places=1)

        res_full_belt = combat_engine.should_trigger_potion_stop_loss(
            {
                "state_type": "monster",
                "battle": {"round": 2, "enemies": [{"entity_id": "e1", "name": "Fungi", "hp": 40, "block": 0, "threat": 4}]},
                "player": {"hp": 70, "max_hp": 80, "block": 0, "max_potion_slots": 3, "potions": [pot, pot, pot]},
            },
            predicted_unblocked=4,
            best_attack_dmg=6,
        )
        self.assertTrue(res_full_belt["should_yield"])

        res_elite = combat_engine.should_trigger_potion_stop_loss(
            {
                "state_type": "elite",
                "battle": {"round": 1, "enemies": [{"entity_id": "e1", "name": "Gremlin Merc", "hp": 85, "block": 0, "threat": 14}]},
                "player": {"hp": 70, "max_hp": 80, "block": 0, "max_potion_slots": 3, "potions": [pot]},
            },
            predicted_unblocked=0,
            best_attack_dmg=6,
        )
        self.assertTrue(res_elite["should_yield"])
        self.assertIn("elite_turn_1", res_elite["reasons"])

        # Verify handle_combat(yield_for_agent=True) emits full JIT pricing payload with draw/discard/exhaust lists
        jit_state = {
            "state_type": "monster",
            "battle": {"is_play_phase": True, "round": 1, "enemies": [{"entity_id": "e1", "name": "Grave Moth", "hp": 50, "block": 0, "intents": [{"type": "Buff"}]}]},
            "player": {
                "hp": 65,
                "max_hp": 80,
                "energy": 3,
                "stars": 0,
                "hand": [
                    {
                        "id": "SPIRIT_OF_ASH",
                        "name": "Spirit of Ash",
                        "cost": 1,
                        "type": "Skill",
                        "can_play": True,
                        "description": "Channel your remaining focus into prismatic resonance.",
                    }
                ],
                "draw_pile": [{"id": "DEFEND", "name": "Defend"}],
                "discard_pile": [{"id": "STRIKE", "name": "Strike"}],
                "exhaust_pile": [{"id": "ASCENDERS_BANE", "name": "Ascender's Bane"}],
                "status": [],
                "relics": [],
            },
        }
        yield_payload = combat_facade.handle_combat(jit_state, session_cache=self.cache, yield_for_agent=True)
        self.assertEqual(yield_payload["status"], "YIELD_FOR_AGENT")
        self.assertEqual(yield_payload["yield_type"], "COMBAT_JIT_PRICING")
        self.assertEqual(yield_payload["unknown_cards"][0]["card_id"], "SPIRIT_OF_ASH")
        self.assertEqual(yield_payload["combat_context"]["draw_pile"], ["Defend"])
        self.assertEqual(yield_payload["combat_context"]["discard_pile"], ["Strike"])
        self.assertEqual(yield_payload["combat_context"]["exhaust_pile"], ["Ascender's Bane"])

    def test_8_enemy_jit_scalars_goopy_and_handle_combat_potion_yield(self):
        # 1. Unknown enemy status scalars: avoid_kill_until_clear shifts focus away from protected target
        protected_en = {
            "entity_id": "e_prot",
            "name": "Soul Vessel",
            "hp": 10,
            "max_hp": 10,
            "block": 0,
            "threat": 0,
            "intents": [{"type": "Buff"}],
            "status": [{"id": "SOUL_BOND", "name": "Soul Bond", "description": "Punishes early kill.", "amount": 1}],
        }
        other_en = {
            "entity_id": "e_main",
            "name": "Dark Attacker",
            "hp": 15,
            "max_hp": 15,
            "block": 0,
            "threat": 8,
            "intents": [{"type": "Attack", "label": "8"}],
            "status": [],
        }
        strike = {
            "id": "STRIKE_DEFECT",
            "name": "Strike",
            "cost": 1,
            "type": "Attack",
            "target_type": "AnyEnemy",
            "can_play": True,
            "index": 0,
            "description": "Deal 12 damage.",
        }
        player_en = {
            "hp": 50,
            "max_hp": 70,
            "block": 0,
            "energy": 1,
            "stars": 0,
            "character": "Defect",
            "hand": [strike],
            "status": [],
            "relics": [],
        }
        bucket_en = compute_combat_state_bucket(player_en, [protected_en, other_en])
        self.cache.set_combat_scalar(
            "ENEMY_STATUS::SOUL_BOND",
            "Punishes early kill.",
            {"avoid_kill_until_clear": True, "target_priority_delta": -50.0},
            state_bucket=bucket_en,
        )
        _, chosen_tgt, _, _, _ = combat_engine.beam_search_best_turn_action(
            hand=player_en["hand"],
            energy=1,
            stars=0,
            player=player_en,
            alive_enemies=[protected_en, other_en],
            enemy_threats={"e_prot": 0, "e_main": 8},
            enemy_priority_fn=_prio_fn,
            is_minion_fn=_is_minion_fn,
            effective_block=0,
            hand_status_dmg=0,
            session_cache=self.cache,
            state_bucket=bucket_en,
        )
        self.assertEqual(chosen_tgt, "e_main")

        # 2. Goopy block enchantment priority during low-HP harvest stall window
        goopy_defend = {
            "id": "DEFEND_IRONCLAD",
            "name": "Defend",
            "cost": 1,
            "type": "Skill",
            "target_type": "Self",
            "can_play": True,
            "index": 0,
            "enchantment": {"id": "GOOPY", "name": "Goopy"},
            "description": "Gain 5 Block.",
        }
        alt_defend = {
            "id": "SHRUG_PLAIN",
            "name": "Armor Step",
            "cost": 1,
            "type": "Skill",
            "target_type": "Self",
            "can_play": True,
            "index": 1,
            "description": "Gain 5 Block.",
        }
        low_enemy = {
            "entity_id": "e_goopy",
            "name": "Louse Progenitor",
            "hp": 12,
            "max_hp": 30,
            "block": 0,
            "threat": 5,
            "intents": [{"type": "Attack", "label": "5"}],
            "status": [],
        }
        first_g, _, _, _, _ = combat_engine.beam_search_best_turn_action(
            hand=[alt_defend, goopy_defend],
            energy=1,
            stars=0,
            player={"hp": 50, "max_hp": 70, "block": 0, "energy": 1, "character": "Ironclad", "status": [], "relics": []},
            alive_enemies=[low_enemy],
            enemy_threats={"e_goopy": 5},
            enemy_priority_fn=_prio_fn,
            is_minion_fn=_is_minion_fn,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNotNone(first_g)
        self.assertEqual(first_g["id"], "DEFEND_IRONCLAD")

        # 3. handle_combat(yield_for_agent=True) emits POTION_STOP_LOSS when unblocked >= 8
        pot_state = {
            "state_type": "monster",
            "battle": {
                "is_play_phase": True,
                "round": 2,
                "enemies": [{"entity_id": "e1", "name": "Shell", "hp": 50, "block": 0, "intents": [{"type": "Attack", "label": "16"}]}],
            },
            "player": {
                "hp": 40,
                "max_hp": 80,
                "block": 0,
                "energy": 1,
                "stars": 0,
                "max_potion_slots": 3,
                "potions": [{"id": "BLOCK_POTION", "name": "Block Potion", "slot": 0, "can_use_in_combat": True, "description": "Gain 12 Block."}],
                "hand": [{"id": "DEFEND", "name": "Defend", "cost": 1, "type": "Skill", "can_play": True, "index": 0, "description": "Gain 5 Block."}],
                "status": [],
                "relics": [],
            },
        }
        pot_yield = combat_facade.handle_combat(pot_state, session_cache=self.cache, yield_for_agent=True)
        self.assertEqual(pot_yield["status"], "YIELD_FOR_AGENT")
        self.assertEqual(pot_yield["yield_type"], "POTION_STOP_LOSS")
        self.assertGreaterEqual(pot_yield["predicted_unblocked"], 8)

    def test_9_e2e_handle_combat_respects_beam_search_intentional_holds(self):
        # 1. Pure toxic draw_pile -> top-level handle_combat refuses Acrobatics / 0-cost draw and emits end_turn
        toxic_enemy = {"entity_id": "e1", "name": "Shell", "hp": 45, "max_hp": 45, "block": 0, "intents": [], "status": []}
        toxic_state = {
            "state_type": "monster",
            "battle": {"is_play_phase": True, "round": 1, "enemies": [toxic_enemy]},
            "player": {
                "hp": 60,
                "max_hp": 70,
                "block": 0,
                "energy": 3,
                "stars": 0,
                "hand": [
                    {
                        "id": "ACROBATICS",
                        "name": "Acrobatics",
                        "cost": 1,
                        "type": "Skill",
                        "target_type": "Self",
                        "can_play": True,
                        "index": 0,
                        "description": "Draw 3 cards. Discard 1 card.",
                    },
                    {
                        "id": "OVERCLOCK",
                        "name": "Overclock",
                        "cost": 0,
                        "type": "Skill",
                        "target_type": "Self",
                        "can_play": True,
                        "index": 1,
                        "description": "Draw 2 cards. Put a Burn into your discard pile.",
                    },
                ],
                "draw_pile": [
                    {"id": "BURN", "name": "Burn", "type": "Status", "description": "At the end of your turn, take 2 damage."},
                    {"id": "SLIMED", "name": "Slimed", "type": "Status", "cost": 1, "description": "Exhaust."},
                ],
                "discard_pile": [],
                "status": [],
                "relics": [],
            },
        }
        posted_toxic = []
        combat_facade.handle_combat(
            toxic_state, api_post_fn=lambda p: (posted_toxic.append(p), {"status": "ok"})[1]
        )
        self.assertEqual(posted_toxic, [{"action": "end_turn"}])

        # 2. Regent Star saving -> top-level handle_combat preserves Stars for Big Bang and emits end_turn
        regent_state = {
            "state_type": "monster",
            "battle": {"is_play_phase": True, "round": 1, "enemies": [toxic_enemy]},
            "player": {
                "hp": 60,
                "max_hp": 70,
                "block": 0,
                "energy": 0,
                "stars": 3,
                "character": "Regent",
                "hand": [
                    {
                        "id": "STAR_POKE",
                        "name": "Star Poke",
                        "cost": 0,
                        "star_cost": 2,
                        "type": "Attack",
                        "target_type": "AnyEnemy",
                        "can_play": True,
                        "index": 0,
                        "description": "Deal 4 damage.",
                    }
                ],
                "draw_pile": [
                    {
                        "id": "BIG_BANG",
                        "name": "Big Bang",
                        "cost": 0,
                        "star_cost": 5,
                        "type": "Attack",
                        "target_type": "AnyEnemy",
                        "description": "Deal 35 damage.",
                    }
                ],
                "discard_pile": [],
                "status": [],
                "relics": [],
            },
        }
        posted_regent = []
        combat_facade.handle_combat(
            regent_state, api_post_fn=lambda p: (posted_regent.append(p), {"status": "ok"})[1]
        )
        self.assertEqual(posted_regent, [{"action": "end_turn"}])

        # 3. Necrobinder 25 HP Osty vs 60 HP Byrdonis (0 threat) -> top-level handle_combat refuses Bone Shards sacrifice
        byrdonis = {"entity_id": "e_byrd", "name": "Byrdonis", "hp": 60, "max_hp": 60, "block": 0, "intents": [], "status": []}
        osty_state = {
            "state_type": "monster",
            "battle": {"is_play_phase": True, "round": 1, "enemies": [byrdonis]},
            "player": {
                "hp": 55,
                "max_hp": 70,
                "block": 0,
                "energy": 1,
                "stars": 0,
                "character": "Necrobinder",
                "pets": [{"name": "Osty", "alive": True, "hp": 25, "block": 0}],
                "hand": [
                    {
                        "id": "BONE_SHARDS",
                        "name": "Bone Shards",
                        "cost": 1,
                        "type": "Attack",
                        "target_type": "AllEnemies",
                        "can_play": True,
                        "index": 0,
                        "description": "Deal 12 damage to ALL enemies. Osty dies.",
                    }
                ],
                "status": [],
                "relics": [],
            },
        }
        posted_osty = []
        combat_facade.handle_combat(
            osty_state, api_post_fn=lambda p: (posted_osty.append(p), {"status": "ok"})[1]
        )
        self.assertEqual(posted_osty, [{"action": "end_turn"}])

    def test_10_e2e_battle_trance_and_dark_orb_preservation(self):
        # 1. Battle Trance plays cleanly when draw_pile holds lifesaving Block cards (despite setting no_draw lock for later cards)
        attacker = {
            "entity_id": "e1",
            "name": "Shell",
            "hp": 50,
            "max_hp": 50,
            "block": 0,
            "intents": [{"type": "Attack", "label": "14"}],
            "status": [],
        }
        battle_trance = {
            "id": "BATTLE_TRANCE",
            "name": "Battle Trance",
            "cost": 0,
            "type": "Skill",
            "target_type": "Self",
            "can_play": True,
            "index": 0,
            "description": "Draw 3 cards. You cannot draw additional cards this turn.",
        }
        leap_dp = {"id": "LEAP", "name": "Leap", "cost": 1, "type": "Skill", "description": "Gain 9 Block."}
        bt_good_state = {
            "state_type": "monster",
            "battle": {"is_play_phase": True, "round": 1, "enemies": [attacker]},
            "player": {
                "hp": 30,
                "max_hp": 70,
                "block": 0,
                "energy": 2,
                "stars": 0,
                "hand": [battle_trance],
                "draw_pile": [dict(leap_dp), dict(leap_dp), dict(leap_dp)],
                "discard_pile": [],
                "status": [],
                "relics": [],
            },
        }
        posted_bt_good = []
        combat_facade.handle_combat(
            bt_good_state, api_post_fn=lambda p: (posted_bt_good.append(p), {"status": "ok"})[1]
        )
        self.assertEqual(posted_bt_good[0]["action"], "play_card")
        self.assertEqual(posted_bt_good[0]["card_index"], 0)

        # 2. Battle Trance refuses pure toxic draw_pile on a zero-threat turn and emits end_turn
        bt_toxic_state = {
            "state_type": "monster",
            "battle": {"is_play_phase": True, "round": 1, "enemies": [dict(attacker, intents=[])]},
            "player": {
                "hp": 50,
                "max_hp": 70,
                "block": 0,
                "energy": 2,
                "stars": 0,
                "hand": [battle_trance],
                "draw_pile": [
                    {"id": "BURN", "name": "Burn", "type": "Status", "description": "At the end of your turn, take 2 damage."},
                    {"id": "SLIMED", "name": "Slimed", "type": "Status", "cost": 1, "description": "Exhaust."},
                ],
                "discard_pile": [],
                "status": [],
                "relics": [],
            },
        }
        posted_bt_toxic = []
        combat_facade.handle_combat(
            bt_toxic_state, api_post_fn=lambda p: (posted_bt_toxic.append(p), {"status": "ok"})[1]
        )
        self.assertEqual(posted_bt_toxic, [{"action": "end_turn"}])

        # 3. Defect 24 evoke_val Dark orb is NOT squeezed out on non-lethal turn by low-value Channel card
        boss_e = {"entity_id": "e_boss", "name": "Grave Moth", "hp": 80, "max_hp": 80, "block": 0, "intents": [{"type": "Attack", "label": "10"}], "status": []}
        slime_e = {"entity_id": "e_slime", "name": "Slime", "hp": 50, "max_hp": 50, "block": 0, "intents": [], "status": []}
        dark_state = {
            "state_type": "monster",
            "battle": {"is_play_phase": True, "round": 2, "enemies": [boss_e, slime_e]},
            "player": {
                "hp": 60,
                "max_hp": 70,
                "block": 10,
                "energy": 1,
                "stars": 0,
                "character": "Defect",
                "orb_slots": 3,
                "orbs": [
                    {"id": "DARK", "name": "Dark", "passive_val": 6, "evoke_val": 24},
                    {"id": "FROST", "name": "Frost", "passive_val": 2, "evoke_val": 5},
                    {"id": "FROST", "name": "Frost", "passive_val": 2, "evoke_val": 5},
                ],
                "hand": [
                    {
                        "id": "ZAP",
                        "name": "Zap",
                        "cost": 0,
                        "type": "Skill",
                        "target_type": "Self",
                        "can_play": True,
                        "index": 0,
                        "description": "Channel 1 Lightning.",
                    }
                ],
                "status": [],
                "relics": [],
            },
        }
        posted_dark = []
        combat_facade.handle_combat(
            dark_state, api_post_fn=lambda p: (posted_dark.append(p), {"status": "ok"})[1]
        )
        self.assertEqual(posted_dark, [{"action": "end_turn"}])

    def test_11_e2e_harvest_lock_secondary_guard_and_3_turn_timeout(self):
        grave_moth = {"entity_id": "e_moth", "name": "Grave Moth", "hp": 25, "max_hp": 45, "block": 0, "intents": [{"type": "Attack", "label": "5"}], "status": []}
        progenitor_e = {"entity_id": "e_progenitor", "name": "Louse Progenitor", "hp": 6, "max_hp": 24, "block": 0, "intents": [{"type": "Attack", "label": "5"}], "status": []}
        strike = {"id": "STRIKE_IRONCLAD", "name": "Strike", "cost": 1, "type": "Attack", "target_type": "AnyEnemy", "can_play": True, "index": 0, "description": "Deal 6 damage."}
        defend = {"id": "DEFEND_IRONCLAD", "name": "Defend", "cost": 1, "type": "Skill", "target_type": "Self", "can_play": True, "index": 1, "description": "Gain 5 Block."}
        defend2 = {"id": "DEFEND_IRONCLAD", "name": "Defend", "cost": 1, "type": "Skill", "target_type": "Self", "can_play": True, "index": 2, "description": "Gain 5 Block."}
        feed_card = {"id": "FEED", "name": "Feed", "cost": 1, "type": "Attack", "target_type": "AnyEnemy", "description": "Deal 10 damage. If Fatal, raise your Max HP by 3. Exhaust."}

        def _make_harvest_state(rnd):
            return {
                "state_type": "monster",
                "battle": {"is_play_phase": True, "round": rnd, "enemies": [dict(grave_moth), dict(progenitor_e)]},
                "player": {
                    "hp": 60,
                    "max_hp": 80,
                    "block": 0,
                    "energy": 2,
                    "stars": 0,
                    "character": "Ironclad",
                    "hand": [dict(strike), dict(defend), dict(defend2)],
                    "draw_pile": [dict(feed_card)],
                    "discard_pile": [],
                    "status": [],
                    "relics": [],
                },
            }

        # Rounds 1..3: Must NEVER snipe secondary 6 HP Louse Progenitor with Strike (defends & stalls up to 3 turns)
        for rnd in (1, 2, 3):
            posted_r = []
            combat_facade.handle_combat(
                _make_harvest_state(rnd), api_post_fn=lambda p, arr=posted_r: (arr.append(p), {"status": "ok"})[1]
            )
            self.assertNotEqual(
                (posted_r[0].get("action"), posted_r[0].get("card_index")),
                ("play_card", 0),
                f"Round {rnd} illegally sniped Louse Progenitor via Strike: {posted_r}",
            )

        # Round 4 (after 3 stalled turns): Harvest Lock auto-unlocks and executes Strike lethal on Louse Progenitor!
        self.assertGreaterEqual(run_history.get("harvest_stall_turns", 0), 3)
        posted_r4 = []
        combat_facade.handle_combat(
            _make_harvest_state(4), api_post_fn=lambda p: (posted_r4.append(p), {"status": "ok"})[1]
        )
        self.assertEqual(posted_r4[0], {"action": "play_card", "card_index": 0, "target": "e_progenitor"})

    def test_12_e2e_potion_and_popup_yield_consume_resume(self):
        # 1. POTION_STOP_LOSS yields once, then injecting 'hold' in SessionCache resumes turn without re-yielding
        pot_state = {
            "state_type": "monster",
            "battle": {
                "is_play_phase": True,
                "round": 2,
                "enemies": [{"entity_id": "e1", "name": "Shell", "hp": 50, "block": 0, "intents": [{"type": "Attack", "label": "16"}]}],
            },
            "player": {
                "hp": 40,
                "max_hp": 80,
                "block": 0,
                "energy": 1,
                "stars": 0,
                "max_potion_slots": 3,
                "potions": [{"id": "BLOCK_POTION", "name": "Block Potion", "slot": 0, "can_use_in_combat": True, "description": "Gain 12 Block."}],
                "hand": [{"id": "DEFEND", "name": "Defend", "cost": 1, "type": "Skill", "can_play": True, "index": 0, "description": "Gain 5 Block."}],
                "status": [],
                "relics": [],
            },
        }
        y1 = combat_facade.handle_combat(pot_state, session_cache=self.cache, yield_for_agent=True)
        self.assertEqual(y1["status"], "YIELD_FOR_AGENT")
        self.assertEqual(y1["yield_type"], "POTION_STOP_LOSS")

        self.cache.set_combat_decision("potion", f"2::{y1['state_bucket']}", "hold")
        posted_hold = []
        res_hold = combat_facade.handle_combat(
            pot_state,
            api_post_fn=lambda p: (posted_hold.append(p), {"status": "ok"})[1],
            session_cache=self.cache,
            yield_for_agent=True,
        )
        self.assertIsNone(res_hold)
        self.assertEqual(posted_hold[0], {"action": "play_card", "card_index": 0})

        # Second call in same round+bucket must not re-yield infinitely
        posted_hold2 = []
        res_hold2 = combat_facade.handle_combat(
            pot_state,
            api_post_fn=lambda p: (posted_hold2.append(p), {"status": "ok"})[1],
            session_cache=self.cache,
            yield_for_agent=True,
        )
        self.assertIsNone(res_hold2)

        # Injecting explicit potion use executes api_post and consumes the transient decision
        self.cache.set_combat_decision("potion", f"3::{y1['state_bucket']}", {"decision": "use", "slot": 0})
        pot_r3 = dict(pot_state, battle=dict(pot_state["battle"], round=3))
        posted_use = []
        res_use = combat_facade.handle_combat(
            pot_r3,
            api_post_fn=lambda p: (posted_use.append(p), {"status": "ok"})[1],
            session_cache=self.cache,
            yield_for_agent=True,
        )
        self.assertIsNone(res_use)
        self.assertEqual(posted_use[0], {"action": "use_potion", "slot": 0})
        self.assertIsNone(self.cache.get_combat_decision("potion", f"3::{y1['state_bucket']}"))

        # 2. Combat card_reward yield + inject resume
        cr_state = {
            "state_type": "card_reward",
            "battle": {"is_play_phase": False, "round": 1, "enemies": [{"entity_id": "e1", "hp": 40}]},
            "player": {"hp": 60, "max_hp": 80},
            "card_reward": {
                "cards": [
                    {"id": "DEFRAGMENT", "name": "Defragment", "cost": 1, "index": 0},
                    {"id": "ECHO_FORM", "name": "Echo Form", "cost": 3, "index": 1},
                ]
            },
        }
        cr_y = event_engine.handle_card_reward(cr_state, yield_for_agent=True, session_cache=self.cache)
        self.assertEqual(cr_y["yield_type"], "COMBAT_GENERATED_CARD_CHOICE")
        self.cache.set_combat_decision("combat_card_reward", "active", {"index": 1})
        posted_cr = []
        res_cr = event_engine.handle_card_reward(
            cr_state,
            api_post_fn=lambda p: (posted_cr.append(p), {"status": "ok"})[1],
            yield_for_agent=True,
            session_cache=self.cache,
        )
        self.assertIsNone(res_cr)
        self.assertEqual(posted_cr, [{"action": "select_card_reward", "card_index": 1, "index": 1}])

        # 3. Combat card_select yield + inject indices resume
        cs_state = {
            "state_type": "card_select",
            "battle": {"round": 1, "enemies": [{"entity_id": "e1", "hp": 40}]},
            "player": {"hp": 60, "max_hp": 80, "hand": []},
            "card_select": {
                "prompt": "Choose 2 cards to put on top of your draw pile.",
                "screen_type": "discard_pile",
                "target_count": 2,
                "cards": [
                    {"id": "BASH", "name": "Bash", "index": 0},
                    {"id": "LEAP", "name": "Leap", "index": 1},
                    {"id": "BLUDGEON", "name": "Bludgeon", "index": 2},
                ],
            },
        }
        cs_y = event_engine.handle_card_select(cs_state, yield_for_agent=True, session_cache=self.cache)
        self.assertEqual(cs_y["yield_type"], "COMBAT_CARD_SELECT_DECISION")
        self.cache.set_combat_decision("combat_card_select", "active", {"indices": [0, 2]})
        posted_cs = []
        res_cs = event_engine.handle_card_select(
            cs_state,
            api_post_fn=lambda p: (posted_cs.append(p), {"status": "ok"})[1],
            yield_for_agent=True,
            session_cache=self.cache,
        )
        self.assertIsNone(res_cs)
        self.assertEqual(
            posted_cs,
            [
                {"action": "select_card", "index": 0},
                {"action": "select_card", "index": 2},
                {"action": "confirm_selection"},
            ],
        )

        # 4. Combat hand_select yields on Retain / top-of-draw competition (>= 2 functional cards) and resumes cleanly
        hs_state = {
            "state_type": "hand_select",
            "battle": {"round": 1, "enemies": [{"entity_id": "e1", "hp": 40}]},
            "player": {"hp": 60, "max_hp": 80},
            "hand_select": {
                "prompt": "Choose 1 card to Retain.",
                "mode": "retain",
                "cards": [
                    {"id": "STRIKE_SILENT", "name": "Strike", "type": "Attack", "index": 0},
                    {"id": "WRAITH_FORM", "name": "Wraith Form", "type": "Power", "index": 1},
                    {"id": "LEG_SWEEP", "name": "Leg Sweep", "type": "Skill", "index": 2},
                ],
            },
        }
        hs_y = event_engine.handle_hand_select(hs_state, yield_for_agent=True, session_cache=self.cache)
        self.assertEqual(hs_y["yield_type"], "COMBAT_HAND_SELECT_DECISION")
        self.cache.set_combat_decision("combat_hand_select", "active", {"card_index": 1})
        posted_hs = []
        res_hs = event_engine.handle_hand_select(
            hs_state,
            api_post_fn=lambda p: (posted_hs.append(p), {"status": "ok"})[1],
            yield_for_agent=True,
            session_cache=self.cache,
        )
        self.assertIsNone(res_hs)
        self.assertEqual(
            posted_hs,
            [{"action": "combat_select_card", "card_index": 1}, {"action": "combat_confirm_selection"}],
        )


if __name__ == "__main__":
    unittest.main()

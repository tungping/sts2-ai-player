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
)
from sts2_auto.core.session_cache import SessionCache
from sts2_auto.core.turn_planner import execute_turn_plan_step
from sts2_auto.state import get_game_version, reset_run_history, set_log_options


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
        self.assertEqual(monster_engine.VERIFIED_MODEL_BUILD_ID, "v0.114.0")
        self.assertEqual(sts2_auto.GAME_VERSION, "v0.114.0")
        self.assertEqual(sts2_auto.DEFAULT_GAME_VERSION, "v0.114.0")
        with mock.patch("sts2_auto.state.get_latest_run_data", return_value=None):
            self.assertEqual(get_game_version({}), "v0.114.0")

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


if __name__ == "__main__":
    unittest.main()

import io
import os
import tempfile
import unittest
from unittest.mock import patch

from sts2_auto.core.combat_engine import (
    _is_bound_card,
    build_combat_advisor,
)
from sts2_auto.core.session_cache import SessionCache
from sts2_auto.core.turn_planner import execute_turn_plan_step
from sts2_auto.state import reset_run_history, set_log_options


def _make_card(
    cid,
    name,
    ctype="Attack",
    cost=1,
    star_cost=None,
    desc="",
    idx=0,
    can_play=True,
    target_type="AnyEnemy",
    is_upgraded=False,
    affliction=None,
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
    if star_cost is not None:
        c["star_cost"] = star_cost
    if affliction is not None:
        c["affliction"] = affliction
    return c


def _make_enemy(eid="1", name="Enemy", hp=100, max_hp=100, block=0, dmg=0, hits=1, statuses=None):
    if dmg > 0:
        intents = [{"type": "Attack", "damage": dmg, "hits": hits, "label": f"{dmg}x{hits}" if hits > 1 else str(dmg)}]
    else:
        intents = [{"type": "Buff", "label": "Buff"}]
    return {
        "entity_id": eid,
        "combat_id": eid,
        "id": eid,
        "name": name,
        "hp": hp,
        "max_hp": max_hp,
        "block": block,
        "is_dead": False,
        "intents": intents,
        "statuses": list(statuses or []),
    }


class TestCombatBoundVambraceRegentPowers(unittest.TestCase):
    def setUp(self):
        set_log_options(stream=io.StringIO(), write_files=False)
        reset_run_history()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.cache_path = f"{self._tmpdir.name}/session_cache.json"

    def tearDown(self):
        self._tmpdir.cleanup()

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_1_bound_duplicate_card_distinction_and_execution(self):
        """
        F48 Queen R2 repro:
        - Hand has Defend (Bound, idx=0), Spoils of Battle (Bound, idx=2), and Spoils of Battle (unbound, idx=4).
        - Advisor preserves distinct c_sig for Bound vs unbound copies and tags steps with `bound`.
        - turn_planner plays unbound Spoils (idx=4) first, leaving Defend (Bound, idx=0) playable next,
          and manual play_card defaults to unbound copy or respects explicit `bound` / `hand_index`.
        """
        defend_bound = _make_card(
            "DEFEND_REGENT", "Defend", ctype="Skill", cost=1,
            desc="Gain 5 Block. Bound", idx=0, target_type="Self", affliction="BOUND",
        )
        spoils_bound = _make_card(
            "SPOILS_OF_BATTLE", "Spoils of Battle", ctype="Skill", cost=1,
            desc="Forge 6. Draw 2 cards.", idx=2, target_type="Self", affliction="BOUND",
        )
        spoils_unbound = _make_card(
            "SPOILS_OF_BATTLE", "Spoils of Battle", ctype="Skill", cost=1,
            desc="Forge 6. Draw 2 cards.", idx=4, target_type="Self",
        )
        self.assertTrue(_is_bound_card(defend_bound))
        self.assertTrue(_is_bound_card(spoils_bound))
        self.assertFalse(_is_bound_card(spoils_unbound))

        amalgam = _make_enemy("1", "Torch Head Amalgam", hp=197, max_hp=211, dmg=22)
        state = {
            "act": 3,
            "floor": 48,
            "state_type": "boss",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [amalgam]},
            "player": {
                "character": "The Regent",
                "hp": 64,
                "max_hp": 82,
                "block": 0,
                "energy": 2,
                "stars": 0,
                "statuses": [{"id": "CHAINS_OF_BINDING_POWER", "name": "Chains of Binding", "amount": 3}],
                "hand": [defend_bound, spoils_bound, spoils_unbound],
                "draw_pile": [
                    _make_card("STRIKE_REGENT", "Strike", cost=1, desc="Deal 6 damage.", idx=10),
                    _make_card("STRIKE_REGENT", "Strike", cost=1, desc="Deal 6 damage.", idx=11),
                ],
                "discard_pile": [],
            },
        }
        adv = build_combat_advisor(state)
        play_steps = [s for s in adv["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual([s["card_id"] for s in play_steps], ["SPOILS_OF_BATTLE", "DEFEND_REGENT"])
        self.assertFalse(play_steps[0]["bound"])
        self.assertTrue(play_steps[1]["bound"])

        # Execute plan step 1: unbound Spoils of Battle (idx=4) must be selected, NOT Bound idx=2
        cache = SessionCache(cache_path=self.cache_path)
        cache.set_combat_decision("combat_turn_plan", "active", {
            "steps": [
                {"action": "play_card", "card_id": "SPOILS_OF_BATTLE", "bound": False},
                {"action": "play_card", "card_id": "DEFEND_REGENT", "bound": True},
            ],
            "source": "agent",
            "round": 2,
            "expected_snapshot": None,
        })
        posted = []
        res1 = execute_turn_plan_step(state, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1], session_cache=cache)
        self.assertEqual(res1, {"kind": "STEP"})
        self.assertEqual(posted[-1], {"action": "play_card", "card_index": 4})

        # Step 2: Defend (Bound, idx=0) can still be played (disable Bound idx=2 Spoils after Bound limit or advance cleanly)
        state_step2 = dict(state, player=dict(state["player"], energy=1, block=0, hand=[defend_bound, dict(spoils_bound, index=1)], draw_pile=[]))
        # Clear expected_snapshot draw-count/new-info interrupt on synthetic state_step2 without actual draw
        active_entry = cache.get_combat_decision("combat_turn_plan", "active")
        active_entry["expected_snapshot"]["step_triggers_new_info"] = False
        active_entry["expected_snapshot"]["draw_pile_len"] = 0
        active_entry["expected_snapshot"]["expected_hand_counts"] = {"DEFEND_REGENT|0|": 1, "SPOILS_OF_BATTLE|0|": 1}
        res2 = execute_turn_plan_step(state_step2, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1], session_cache=cache)
        self.assertEqual(res2, {"kind": "STEP"})
        self.assertEqual(posted[-1], {"action": "play_card", "card_index": 0})

        # Default ranking without `bound` field also prefers unbound idx=4 over Bound idx=2
        cache_default = SessionCache(cache_path=self.cache_path + ".def")
        cache_default.set_combat_decision("combat_turn_plan", "active", {
            "steps": [{"action": "play_card", "card_id": "SPOILS_OF_BATTLE"}],
            "source": "agent",
            "round": 2,
            "expected_snapshot": None,
        })
        posted_def = []
        execute_turn_plan_step(state, api_post_fn=lambda p: (posted_def.append(p), {"status": "ok"})[1], session_cache=cache_default)
        self.assertEqual(posted_def[-1]["card_index"], 4)

        # Explicit hand_index / bound=True targets idx=2
        cache_idx = SessionCache(cache_path=self.cache_path + ".idx")
        cache_idx.set_combat_decision("combat_turn_plan", "active", {
            "steps": [{"action": "play_card", "card_id": "SPOILS_OF_BATTLE", "hand_index": 2}],
            "source": "agent",
            "round": 2,
            "expected_snapshot": None,
        })
        posted_idx = []
        execute_turn_plan_step(state, api_post_fn=lambda p: (posted_idx.append(p), {"status": "ok"})[1], session_cache=cache_idx)
        self.assertEqual(posted_idx[-1]["card_index"], 2)

    def test_2_vambrace_baked_in_block_halves_secondary_block_cards(self):
        """
        F45 Soul Nexus R1 repro:
        - With Vambrace active=True, client shows doubled Block on ALL Block cards in hand.
        - Only the first Block card gets 2x; subsequent Block cards get 1x (half of shown description).
        """
        nexus = _make_enemy("1", "Soul Nexus", hp=254, max_hp=254, dmg=31)
        patter_vamb = _make_card("PATTER", "Patter", ctype="Skill", cost=1, desc="Gain 16 Block. Gain 2 Vigor.", idx=0, target_type="Self")
        defend_vamb = _make_card("DEFEND_REGENT", "Defend", ctype="Skill", cost=1, desc="Gain 10 Block.", idx=1, target_type="Self")
        defend_vamb2 = _make_card("DEFEND_REGENT", "Defend", ctype="Skill", cost=1, desc="Gain 10 Block.", idx=2, target_type="Self")

        base_player = {
            "character": "The Regent",
            "hp": 80,
            "max_hp": 82,
            "block": 0,
            "energy": 2,
            "stars": 0,
            "statuses": [{"id": "PLATING_POWER", "name": "Plating", "amount": 4}],
            "relics": [{"id": "VAMBRACE", "name": "Vambrace", "active": True}],
        }

        # Case A: Patter(16) + Defend(10 -> 5 after Vambrace consumed) + Plating(4) = 25 vs 31 -> est_unblocked == 6
        adv_a = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [nexus]},
            "player": dict(base_player, hand=[patter_vamb, defend_vamb]),
        })
        self.assertEqual(adv_a["est_unblocked"], 6)

        # Case B: Defend(10) + Defend(10 -> 5) + Plating(4) = 19 vs 31 -> est_unblocked == 12
        adv_b = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [nexus]},
            "player": dict(base_player, hand=[defend_vamb, defend_vamb2]),
        })
        self.assertEqual(adv_b["est_unblocked"], 12)

        # Case C: Patter(16) alone + Plating(4) = 20 vs 31 -> est_unblocked == 11
        adv_c = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [nexus]},
            "player": dict(base_player, energy=1, hand=[patter_vamb]),
        })
        self.assertEqual(adv_c["est_unblocked"], 11)

    def test_3_black_hole_orders_before_star_cards_and_triggers_per_event(self):
        """
        F40 Owl Magistrate R1 repro + per-event Black Hole check:
        - BLACK_HOLE (Power, 1E) must be played BEFORE Guiding Star / Particle Wall+ / Venerate.
        - BLACK_HOLE triggers ONCE per Star-spend or Star-gain event (3 dmg), not 3*N per Star count.
        """
        owl = _make_enemy("1", "Owl Magistrate", hp=247, max_hp=247, dmg=17)
        defend = _make_card("DEFEND_REGENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self")
        black_hole = _make_card(
            "BLACK_HOLE", "Black Hole", ctype="Power", cost=1,
            desc="Whenever you spend or gain [star_icon.png], deal 3 damage to ALL enemies.",
            idx=1, target_type="Self",
        )
        particle_wall = _make_card(
            "PARTICLE_WALL", "Particle Wall+", ctype="Skill", cost=0, star_cost=2,
            desc="Gain 12 Block. Return this card to your Hand.", idx=2, target_type="Self", is_upgraded=True,
        )
        guiding_star = _make_card(
            "GUIDING_STAR", "Guiding Star", ctype="Attack", cost=1, star_cost=1,
            desc="Deal 12 damage. Next turn, draw 2 cards.", idx=3, target_type="AnyEnemy",
        )
        adv_f40 = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [owl]},
            "player": {
                "character": "The Regent",
                "hp": 73,
                "max_hp": 82,
                "block": 0,
                "energy": 6,
                "stars": 3,
                "statuses": [{"id": "PLATING_POWER", "name": "Plating", "amount": 4}],
                "hand": [defend, black_hole, particle_wall, guiding_star],
            },
        })
        seq_f40 = [s["card_id"] for s in adv_f40["recommended_sequence"] if s["action"] == "play_card"]
        self.assertIn("BLACK_HOLE", seq_f40)
        self.assertLess(seq_f40.index("BLACK_HOLE"), seq_f40.index("PARTICLE_WALL"))
        self.assertLess(seq_f40.index("BLACK_HOLE"), seq_f40.index("GUIDING_STAR"))

        # Verify per-event damage (Venerate +2 Stars triggers Black Hole ONCE -> 3 dmg, NOT 6 dmg)
        venerate = _make_card(
            "VENERATE", "Venerate", ctype="Skill", cost=1,
            desc="Gain [star_icon.png][star_icon.png].", idx=2, target_type="Self",
        )
        adv_3hp = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("1", "Bug", hp=3, max_hp=3, dmg=10)]},
            "player": {"character": "The Regent", "hp": 50, "max_hp": 80, "block": 0, "energy": 2, "stars": 0, "hand": [black_hole, venerate]},
        })
        self.assertTrue(adv_3hp["has_guaranteed_lethal"])

        adv_6hp = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("1", "Bug", hp=6, max_hp=6, dmg=10)]},
            "player": {"character": "The Regent", "hp": 50, "max_hp": 80, "block": 0, "energy": 2, "stars": 0, "hand": [black_hole, venerate]},
        })
        self.assertFalse(adv_6hp["has_guaranteed_lethal"])

    def test_4_child_of_the_stars_and_eternal_armor_plating(self):
        """
        - Child of the Stars orders before Star spenders (Particle Wall+) and adds 2 Block per Star spent.
        - F33 Boss R1: Eternal Armor+ grants 12 Plating EOT Block (with 4 Plating + 5 Defend = 21 >= 20 -> 0 unblocked).
        """
        child_power = _make_card(
            "CHILD_OF_THE_STARS", "Child of the Stars", ctype="Power", cost=1,
            desc="Whenever you spend [star_icon.png], gain 2 Block for each [star_icon.png] spent.",
            idx=0, target_type="Self",
        )
        particle_wall = _make_card(
            "PARTICLE_WALL", "Particle Wall+", ctype="Skill", cost=0, star_cost=2,
            desc="Gain 12 Block. Return this card to your Hand.", idx=1, target_type="Self", is_upgraded=True,
        )
        adv_child = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_make_enemy("1", "Hitter", hp=50, max_hp=50, dmg=16)]},
            "player": {
                "character": "The Regent",
                "hp": 60,
                "max_hp": 80,
                "block": 0,
                "energy": 1,
                "stars": 2,
                "hand": [particle_wall, child_power],
            },
        })
        seq_child = [s["card_id"] for s in adv_child["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(seq_child, ["CHILD_OF_THE_STARS", "PARTICLE_WALL"])
        self.assertEqual(adv_child["est_unblocked"], 0)

        # F33 Kaiser Crab R1: Crusher (21, left) + Rocket (4, right), facing right -> targeting Crusher flips facing (14+6=20)
        crusher = _make_enemy(
            "1", "Crusher", hp=219, max_hp=219, dmg=21,
            statuses=[{"id": "BACK_ATTACK_LEFT_POWER", "name": "Back Attack", "amount": 1}],
        )
        rocket = _make_enemy(
            "2", "Rocket", hp=209, max_hp=209, dmg=4,
            statuses=[{"id": "BACK_ATTACK_RIGHT_POWER", "name": "Back Attack", "amount": 1}],
        )
        eternal_armor_p = _make_card(
            "ETERNAL_ARMOR", "Eternal Armor+", ctype="Power", cost=3,
            desc="Gain 12 Plating.", idx=1, target_type="Self", is_upgraded=True,
        )
        ultimate_strike = _make_card("ULTIMATE_STRIKE", "Ultimate Strike", ctype="Attack", cost=1, desc="Deal 14 damage.", idx=2)
        defend1 = _make_card("DEFEND_REGENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=3, target_type="Self")
        defend2 = _make_card("DEFEND_REGENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=4, target_type="Self")
        adv_boss = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [crusher, rocket]},
            "player": {
                "character": "The Regent",
                "hp": 77,
                "max_hp": 82,
                "block": 0,
                "energy": 6,
                "stars": 3,
                "facing": "right",
                "statuses": [
                    {"id": "PLATING_POWER", "name": "Plating", "amount": 4},
                    {"id": "SURROUNDED_POWER", "name": "Surrounded", "amount": 1},
                ],
                "hand": [child_power, eternal_armor_p, ultimate_strike, defend1, defend2],
            },
        })
        seq_boss = [s["card_id"] for s in adv_boss["recommended_sequence"] if s["action"] == "play_card"]
        self.assertIn("ETERNAL_ARMOR", seq_boss)
        self.assertEqual(adv_boss["est_unblocked"], 0)


if __name__ == "__main__":
    unittest.main()

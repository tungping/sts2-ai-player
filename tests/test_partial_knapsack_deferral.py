"""Regression tests for multi-enemy partial Knapsack Lethal deferral.

Covers:
1. Combat-ending single-enemy (or last non-minion leader) Knapsack Lethal NEVER defers,
   preserving instant kill execution.
2. Multi-enemy partial Knapsack Lethal defers to Beam Search + CRN when other enemies
   survive and:
   - Mode 1 (surgical): hand has playable Apotheosis / whole-hand accelerator, lethal card
     discards/exhausts hand cards (e.g. Hidden Daggers discarding Defend), or surviving
     enemies still deal unblocked damage while playable Block/AoE cards exist.
   - Mode 2 (full multi-enemy deferral): any non-minion enemy survives after killing target
     (or target splits/respawns).
3. Reproduces Scroll of Biting x3 Round 1 from live Silent run V73F0GJSWDVN:
   with Apotheosis (2E) + Suppress + Hidden Daggers + Blade Dance + Defend in hand (3E),
   handle_combat plays Apotheosis FIRST instead of letting KNAPSACK LETHAL greedily burn
   unupgraded cards on 1 of 3 enemies while discarding Defend.
"""

import os
import unittest
from unittest import mock

from sts2_auto.core import combat_engine


def _enemy(eid, name, hp=33, dmg=10, is_minion=False, statuses=None):
    return {
        "entity_id": eid,
        "id": eid,
        "name": name,
        "hp": hp,
        "max_hp": hp,
        "block": 0,
        "is_minion": is_minion,
        "intents": [{"type": "Attack", "label": str(dmg)}],
        "status": list(statuses or []),
    }


def _card(cid, name, ctype, cost, desc, *, target_type="AnyEnemy", idx=0, is_upgraded=False):
    return {
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": str(cost),
        "description": desc,
        "target_type": target_type,
        "is_upgraded": is_upgraded,
        "can_play": True,
        "index": idx,
    }


class TestPartialKnapsackDeferral(unittest.TestCase):
    def test_never_defers_combat_ending_single_enemy_lethal(self):
        solo = _enemy("SCROLL_0", "Scroll of Biting", hp=12, dmg=8)
        apo = _card("APOTHEOSIS", "Apotheosis", "Skill", 2, "Upgrade ALL of your cards for the rest of combat. Exhaust.", target_type="Self", idx=0)
        strike = _card("STRIKE_SILENT", "Strike+", "Attack", 1, "Deal 12 damage.", idx=1, is_upgraded=True)
        for mode in (1, 2):
            self.assertFalse(
                combat_engine._should_defer_partial_knapsack_to_beam(
                    target_enemy=solo,
                    lethal_card=strike,
                    hand=[apo, strike],
                    energy=3,
                    effective_block=0,
                    hand_status_dmg=0,
                    alive_enemies=[solo],
                    enemy_threats={"SCROLL_0": 8},
                    is_minion_fn=lambda e: bool(e.get("is_minion")),
                    mode_override=mode,
                )
            )

    def test_never_defers_when_killing_sole_leader_ends_combat_with_minions(self):
        leader = _enemy("LEADER_0", "Leader", hp=10, dmg=10, is_minion=False)
        minion = _enemy("MINION_1", "Minion", hp=30, dmg=12, is_minion=True)
        strike = _card("STRIKE_SILENT", "Strike+", "Attack", 1, "Deal 12 damage.", idx=0, is_upgraded=True)
        defend = _card("DEFEND_SILENT", "Defend", "Skill", 1, "Gain 5 Block.", target_type="Self", idx=1)
        for mode in (1, 2):
            self.assertFalse(
                combat_engine._should_defer_partial_knapsack_to_beam(
                    target_enemy=leader,
                    lethal_card=strike,
                    hand=[strike, defend],
                    energy=2,
                    effective_block=0,
                    hand_status_dmg=0,
                    alive_enemies=[leader, minion],
                    enemy_threats={"LEADER_0": 10, "MINION_1": 12},
                    is_minion_fn=lambda e: bool(e.get("is_minion")),
                    mode_override=mode,
                )
            )

    def test_mode1_and_mode2_defer_multi_enemy_when_apotheosis_or_discard_or_unblocked_block_present(self):
        e1 = _enemy("SCROLL_0", "Scroll of Biting", hp=33, dmg=10)
        e2 = _enemy("SCROLL_1", "Scroll of Biting", hp=33, dmg=8)
        e3 = _enemy("SCROLL_2", "Scroll of Biting", hp=33, dmg=8)
        apo = _card("APOTHEOSIS", "Apotheosis", "Skill", 2, "Upgrade ALL of your cards for the rest of combat. Exhaust.", target_type="Self", idx=0)
        hd = _card("HIDDEN_DAGGERS", "Hidden Daggers", "Skill", 0, "Discard 2 cards. Add 2 Shivs into your Hand.", target_type="Self", idx=1)
        strike = _card("STRIKE_SILENT", "Strike", "Attack", 1, "Deal 6 damage.", idx=2)
        defend = _card("DEFEND_SILENT", "Defend", "Skill", 1, "Gain 5 Block.", target_type="Self", idx=3)
        threats = {"SCROLL_0": 10, "SCROLL_1": 8, "SCROLL_2": 8}

        # Mode 0 never defers
        self.assertFalse(
            combat_engine._should_defer_partial_knapsack_to_beam(
                target_enemy=e1, lethal_card=strike, hand=[apo, strike], energy=3,
                effective_block=0, hand_status_dmg=0, alive_enemies=[e1, e2, e3],
                enemy_threats=threats, is_minion_fn=lambda e: False, mode_override=0,
            )
        )
        # Mode 1 defers on playable Apotheosis
        self.assertTrue(
            combat_engine._should_defer_partial_knapsack_to_beam(
                target_enemy=e1, lethal_card=strike, hand=[apo, strike], energy=3,
                effective_block=0, hand_status_dmg=0, alive_enemies=[e1, e2, e3],
                enemy_threats={"SCROLL_0": 10, "SCROLL_1": 0, "SCROLL_2": 0},
                is_minion_fn=lambda e: False, mode_override=1,
            )
        )
        # Mode 1 defers on hand-discarding lethal card (Hidden Daggers)
        self.assertTrue(
            combat_engine._should_defer_partial_knapsack_to_beam(
                target_enemy=e1, lethal_card=hd, hand=[hd, strike], energy=1,
                effective_block=20, hand_status_dmg=0, alive_enemies=[e1, e2, e3],
                enemy_threats=threats, is_minion_fn=lambda e: False, mode_override=1,
            )
        )
        # Mode 1 defers when surviving enemies deal unblocked damage and hand has playable Block
        self.assertTrue(
            combat_engine._should_defer_partial_knapsack_to_beam(
                target_enemy=e1, lethal_card=strike, hand=[strike, defend], energy=2,
                effective_block=0, hand_status_dmg=0, alive_enemies=[e1, e2, e3],
                enemy_threats=threats, is_minion_fn=lambda e: False, mode_override=1,
            )
        )
        # Mode 1 does NOT defer when no accelerator, no discard, and surviving enemies deal 0 unblocked dmg
        self.assertFalse(
            combat_engine._should_defer_partial_knapsack_to_beam(
                target_enemy=e1, lethal_card=strike, hand=[strike], energy=1,
                effective_block=20, hand_status_dmg=0, alive_enemies=[e1, e2, e3],
                enemy_threats=threats, is_minion_fn=lambda e: False, mode_override=1,
            )
        )
        # Mode 2 ALWAYS defers when other non-minion enemies survive
        self.assertTrue(
            combat_engine._should_defer_partial_knapsack_to_beam(
                target_enemy=e1, lethal_card=strike, hand=[strike], energy=1,
                effective_block=20, hand_status_dmg=0, alive_enemies=[e1, e2, e3],
                enemy_threats=threats, is_minion_fn=lambda e: False, mode_override=2,
            )
        )

    def test_scroll_of_biting_r1_plays_apotheosis_instead_of_greedy_partial_knapsack(self):
        # Exact reproduction of Scroll of Biting x3 Round 1 from live run V73F0GJSWDVN:
        # 3E in hand with Apotheosis (2E) + Suppress (0E, 11 dmg + 3 Weak) + Hidden Daggers (0E) +
        # Blade Dance (1E, 3 Shivs) + Defend (1E, 5 Block) + Strike (1E, 6 dmg).
        # With deferral enabled, handle_combat MUST NOT let KNAPSACK LETHAL fire Suppress/Hidden Daggers
        # ahead of Apotheosis!
        e0 = _enemy("SCROLL_OF_BITING_0", "Scroll of Biting", hp=33, dmg=8)
        e1 = _enemy("SCROLL_OF_BITING_1", "Scroll of Biting", hp=33, dmg=12)
        e2 = _enemy("SCROLL_OF_BITING_2", "Scroll of Biting", hp=33, dmg=8)
        hand = [
            _card("APOTHEOSIS", "Apotheosis", "Skill", 2, "Upgrade ALL of your cards for the rest of combat. Exhaust.", target_type="Self", idx=0),
            _card("SUPPRESS", "Suppress", "Attack", 0, "Deal 11 damage. Apply 3 Weak.", idx=1),
            _card("HIDDEN_DAGGERS", "Hidden Daggers", "Skill", 0, "Discard 2 cards. Add 2 Shivs into your Hand.", target_type="Self", idx=2),
            _card("BLADE_DANCE", "Blade Dance", "Skill", 1, "Add 3 Shivs into your Hand.", target_type="Self", idx=3),
            _card("DEFEND_SILENT", "Defend", "Skill", 1, "Gain 5 Block.", target_type="Self", idx=4),
            _card("STRIKE_SILENT", "Strike", "Attack", 1, "Deal 6 damage.", idx=5),
        ]
        state = {
            "state_type": "monster",
            "battle": {"is_play_phase": True, "round": 1, "enemies": [e0, e1, e2]},
            "player": {
                "character": "SILENT",
                "hp": 55,
                "max_hp": 77,
                "block": 0,
                "energy": 3,
                "stars": 0,
                "hand": hand,
                "draw_pile": [
                    _card("DEFEND_SILENT", "Defend", "Skill", 1, "Gain 5 Block.", target_type="Self"),
                    _card("STRIKE_SILENT", "Strike", "Attack", 1, "Deal 6 damage."),
                ] * 6,
                "discard_pile": [],
                "exhaust_pile": [],
                "status": [],
                "relics": [],
                "potions": [],
            },
        }
        for mode in (None, "1", "2"):
            posted = []
            env_patch = {"STS2_CRN_RERANKER_ENABLED": "0"}
            if mode is not None:
                env_patch["STS2_DEFER_PARTIAL_KNAPSACK"] = mode
            with (
                mock.patch.dict(os.environ, env_patch),
                mock.patch.object(combat_engine, "log"),
            ):
                if mode is None:
                    os.environ.pop("STS2_DEFER_PARTIAL_KNAPSACK", None)
                combat_engine.handle_combat(
                    state,
                    api_post_fn=lambda p, arr=posted: (arr.append(p), {"status": "ok"})[1],
                )
            self.assertTrue(posted, f"mode={mode} produced no action")
            self.assertEqual(
                posted[0].get("card_index"),
                0,
                f"mode={mode}: expected Apotheosis (idx 0) first instead of greedy partial lethal: {posted}",
            )


if __name__ == "__main__":
    unittest.main()

"""Regression tests for R20 Wave 1A Fool fixes and advantage_head floor gating."""

import os
import unittest
from unittest.mock import patch

from sts2_auto.core import advantage_head as ah
from sts2_auto.core import combat_engine as ce
from sts2_auto.core import draft_engine as de


def _card(cid, name, ctype="Attack", cost=1, desc="", idx=0, target_type="AnyEnemy", is_upgraded=False, rarity="Uncommon"):
    return {
        "id": cid,
        "name": name,
        "type": ctype,
        "rarity": rarity,
        "cost": cost,
        "description": desc,
        "index": idx,
        "target_type": target_type,
        "is_upgraded": is_upgraded,
        "can_play": True,
        "is_playable": True,
    }


def _fool_player(hand=None, energy=3, arrows=1, draw_pile=None):
    return {
        "character": "FOOL",
        "hp": 60,
        "max_hp": 77,
        "block": 0,
        "energy": energy,
        "max_energy": 3,
        "arrows": arrows,
        "total_arrows": arrows,
        "hand": hand or [],
        "draw_pile": draw_pile or [],
        "discard_pile": [],
        "status": [],
        "powers": [],
        "relics": [],
    }


def _enemy(eid, hp, dmg=8):
    return {
        "entity_id": eid,
        "id": eid,
        "name": eid,
        "hp": hp,
        "max_hp": hp,
        "block": 0,
        "status": [],
        "powers": [],
        "intents": [{"type": "Attack", "damage": dmg, "hits": 1}],
        "intends_attack": True,
    }


class TestR20FoolFixes(unittest.TestCase):
    def test_whistling_arrows_not_treated_as_shot_in_combat_or_draft(self):
        whist = _card(
            "WHISTLING_ARROWS", "Whistling Arrows", ctype="Skill", cost=0,
            desc="Gain 3 Block. Whenever you Shoot an Arrow, return this to your Hand from the Discard Pile.",
            target_type="Self",
        )
        fshot = _card("FOOLISH_SHOT", "Foolish Shot", desc="Shoot an Arrow to deal 10 damage.")
        self.assertFalse(ce._card_shoots_arrow(whist))
        self.assertTrue(ce._card_shoots_arrow(fshot))

        deck = [fshot, fshot, whist]
        arch = de.analyze_deck_archetype(deck, character="FOOL")
        self.assertEqual(arch["fool_shots"], 2)
        with patch.dict(de.run_history, {"act": 1, "floor": 12}, clear=False):
            sc_whist = de.evaluate_card(whist, deck=[fshot, fshot], character="FOOL")
        self.assertGreater(sc_whist, 55.0)

    def test_hidden_roots_no_immediate_stretch_but_bounce_keeps_immediate(self):
        hr = _card("HIDDEN_ROOTS", "Hidden Roots", ctype="Power", cost=1,
                   desc="At the start of your turn, gain 3 Stretch.", target_type="Self")
        bounce = _card("BOUNCE", "Bounce", ctype="Skill", cost=1,
                       desc="Gain 8 Stretch. At the start of your next turn, return this to your Hand.",
                       target_type="Self")
        self.assertEqual(ce._estimate_stretch_gain(hr), 0)
        self.assertEqual(ce._estimate_stretch_gain(bounce), 8)

    def test_timber_kill_splash_clears_second_enemy_in_beam_search(self):
        timber = _card("TIMBER", "Timber", cost=3,
                       desc="Deal 22 damage. If this kills an enemy, deal 30 damage to ALL enemies.", idx=0)
        e1 = _enemy("E1", 20, dmg=8)
        e2 = _enemy("E2", 28, dmg=8)
        card, target, _score, trace, est_unblocked = ce.beam_search_best_turn_action(
            hand=[timber],
            energy=3,
            stars=0,
            player=_fool_player([timber], energy=3, arrows=0),
            alive_enemies=[e1, e2],
            enemy_threats={"E1": 8, "E2": 8},
            enemy_priority_fn=lambda e: 1.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        # Targeting E1 (hp=20) triggers Timber's 30-dmg kill-splash, killing E2 (hp=28) -> 0 unblocked dmg
        self.assertEqual(card["id"], "TIMBER")
        self.assertEqual(target, "E1")
        self.assertEqual(trace, ["Timber->E1"])
        self.assertEqual(est_unblocked, 0)

    def test_locked_in_detects_shoot_tutor_and_ignores_whistling_arrows(self):
        locked = _card("LOCKED_IN", "Locked In", ctype="Skill", cost=0,
                       desc="Put a card that can Shoot from your Draw Pile into your Hand. Exhaust.",
                       target_type="Self")
        whist = _card("WHISTLING_ARROWS", "Whistling Arrows", ctype="Skill", cost=0,
                      desc="Gain 3 Block. Whenever you Shoot an Arrow, return this to your Hand from the Discard Pile.",
                      target_type="Self")
        fshot = _card("FOOLISH_SHOT", "Foolish Shot", desc="Shoot an Arrow to deal 10 damage.")
        self.assertEqual(ce._detect_draw_pile_tutor_mode(locked), "Shoot")
        enemies = [_enemy("E1", 40, dmg=6)]
        cnt, _, best = ce._evaluate_tutor_candidates(
            "Shoot", [whist, fshot], {"energy": 2, "stars": 0, "enemies": enemies, "melodies": frozenset()},
            _fool_player([locked]), enemies,
        )
        self.assertEqual(cnt, 1)
        self.assertEqual(best["id"], "FOOLISH_SHOT")

    def test_advantage_head_min_floor_gate(self):
        m = ah.load_advantage_head(build_id="v0.115.0")
        if m is None:
            self.skipTest("advantage_head_v0.115.0.json archived (combat-only cleanup)")
        deck = [_card("STRIKE_FOOL", "Strike", desc="Deal 6 damage.")]
        cand = [_card("FOOLISH_SHOT", "Foolish Shot", desc="Shoot an Arrow to deal 10 damage.", idx=0)]
        with patch.dict(os.environ, {"STS2_ADV_MIN_FLOOR": "9", "STS2_ADV_CHARS": "FOOL"}, clear=False):
            self.assertEqual(
                ah.score_card_reward_advantage_adjustment(
                    m, base_deck=deck, candidate_cards=cand, character="FOOL", act=1, floor=5,
                ),
                {},
            )
            res = ah.score_card_reward_advantage_adjustment(
                m, base_deck=deck, candidate_cards=cand, character="FOOL", act=1, floor=10,
            )
            self.assertIn(0, res)


if __name__ == "__main__":
    unittest.main()

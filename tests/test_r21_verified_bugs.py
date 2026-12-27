"""Regression tests for R21 IL-verified bugfixes (Replay hover-tip, SWORD_SAGE, SIC_EM, EXPLOSIVE_ARROWS, VOID_FORM)."""

import unittest
from unittest.mock import patch

from sts2_auto.core import combat_engine as ce
from sts2_auto.core import draft_engine as de


def _card(cid, name, ctype="Attack", cost=1, desc="", idx=0, target_type="AnyEnemy",
          is_upgraded=False, keywords=None, rarity="Rare"):
    return {
        "id": cid, "name": name, "type": ctype, "rarity": rarity, "cost": cost,
        "description": desc, "index": idx, "target_type": target_type,
        "is_upgraded": is_upgraded, "keywords": keywords or [],
        "can_play": True, "is_playable": True,
    }


def _enemy(eid="E1", hp=40, dmg=8, statuses=None):
    st = list(statuses or [])
    return {
        "entity_id": eid, "id": eid, "name": eid, "hp": hp, "max_hp": hp, "block": 0,
        "status": st, "powers": st,
        "intents": [{"type": "Attack", "damage": dmg, "hits": 1}],
        "intends_attack": True,
    }


class TestR21VerifiedBugs(unittest.TestCase):
    def test_replay_granting_cards_not_treated_as_self_replay(self):
        sword_sage = _card(
            "SWORD_SAGE", "Sword Sage", ctype="Power", cost=2,
            desc="Sovereign Blade gains Replay 1.", target_type="Self",
            keywords=[{"name": "Replay"}],
        )
        transfigure = _card(
            "TRANSFIGURE", "Transfigure", ctype="Skill", cost=1,
            desc="Add Replay to a card in your Hand. It costs an extra [necrobinder_energy_icon.png]. Exhaust.",
            target_type="Self", keywords=[{"name": "Replay"}],
        )
        hidden_gem = _card(
            "HIDDEN_GEM", "Hidden Gem", ctype="Skill", cost=1,
            desc="A random Attack in your Draw Pile gains Replay 2.",
            target_type="Self", keywords=[{"name": "Replay"}],
        )
        for c in (sword_sage, transfigure, hidden_gem):
            self.assertEqual(de.get_card_replay_count(c), 0, c["id"])
            self.assertEqual(de.get_card_enchantment_bonus(c), 0.0, c["id"])
            self.assertLess(de.evaluate_card(c, deck=[], character="REGENT"), 75.0, c["id"])

        # SWORD_SAGE must take the Forge=0 guard (-60) when deck has no Forge cards
        strike_r = _card("STRIKE_REGENT", "Strike", rarity="Basic", desc="Deal 6 damage.")
        self.assertLess(de.evaluate_card(sword_sage, deck=[strike_r], character="REGENT"), 30.0)

        # True self-Replay card must still count Replay
        self_rep = _card("REAL_REP", "Real", desc="Deal 6 damage.", keywords=[{"name": "Replay 1"}])
        self.assertEqual(de.get_card_replay_count(self_rep), 1)

    def test_void_form_end_turn_downside_reduces_flat_bonus(self):
        vf = _card(
            "VOID_FORM", "Void Form", ctype="Power", cost=3,
            desc="Ethereal. End your turn. The first 2 cards you play each turn are free to play.",
            target_type="Self",
        )
        strike_r = _card("STRIKE_REGENT", "Strike", rarity="Basic", desc="Deal 6 damage.")
        with patch.dict(de.run_history, {"act": 1, "floor": 12}, clear=False):
            sc = de.evaluate_card(vf, deck=[strike_r] * 5, character="REGENT")
        self.assertLess(sc, 65.0)

    def test_sic_em_exact_upgrade_summon_4_and_per_target_tracking(self):
        sic_upg = _card(
            "SIC_EM", "Sic 'Em+", cost=1,
            desc="Osty deals 6 damage. Whenever Osty hits this enemy this turn, Summon 4.",
            is_upgraded=True, idx=0,
        )
        poke = _card("POKE", "Poke", cost=0, desc="Osty deals 6 damage.", idx=1)
        e1 = _enemy("E1", hp=40, dmg=0)
        e2 = _enemy("E2", hp=40, dmg=0)
        p = {
            "character": "NECROBINDER", "hp": 50, "max_hp": 66, "block": 0, "energy": 3,
            "max_energy": 3, "osty_hp": 1, "osty": {"hp": 1, "max_hp": 1},
            "status": [], "powers": [], "relics": [],
        }
        captured = []
        orig = ce._expand_sim_beam_candidates

        def _spy(*args, **kwargs):
            res = orig(*args, **kwargs)
            captured.extend(res)
            return res

        ce._expand_sim_beam_candidates = _spy
        try:
            ce.beam_search_best_turn_action(
                hand=[sic_upg, poke], energy=3, stars=0, player=p,
                alive_enemies=[e1, e2], enemy_threats={"E1": 0, "E2": 0},
                enemy_priority_fn=lambda e: 1.0, is_minion_fn=lambda e: False,
                effective_block=0, hand_status_dmg=0,
            )
        finally:
            ce._expand_sim_beam_candidates = orig

        # After SIC_EM+ on E1, osty gains +4 (not +5) and only E1 gets sic_em=4
        after_sic_e1 = [
            c for c in captured
            if c.get("trace") == ["Sic 'Em+->E1"]
        ]
        self.assertTrue(after_sic_e1)
        e1_st = {e["id"]: e for e in after_sic_e1[0]["enemies"]}
        self.assertEqual(e1_st["E1"]["sic_em"], 4)
        self.assertEqual(e1_st["E2"]["sic_em"], 0)
        self.assertEqual(after_sic_e1[0]["osty_hp"], 5)

        # Follow-up unupgraded POKE on E1 adds SIC_EM+'s 4 (not 3), on E2 adds 0
        after_poke_e1 = [c for c in captured if c.get("trace") == ["Sic 'Em+->E1", "Poke->E1"]]
        after_poke_e2 = [c for c in captured if c.get("trace") == ["Sic 'Em+->E1", "Poke->E2"]]
        self.assertTrue(after_poke_e1 and after_poke_e2)
        self.assertEqual(after_poke_e1[0]["osty_hp"], 9)
        self.assertEqual(after_poke_e2[0]["osty_hp"], 5)

    def test_explosive_arrows_triggers_aoe_even_on_already_impaled_enemy(self):
        shot = _card("FOOLISH_SHOT", "Foolish Shot", cost=1, desc="Shoot an Arrow to deal 10 damage.", idx=0)
        e1 = _enemy("E1", hp=18, dmg=8, statuses=[{"id": "IMPALED", "amount": 3}])
        e2 = _enemy("E2", hp=8, dmg=8)
        p = {
            "character": "FOOL", "hp": 60, "max_hp": 77, "block": 0, "energy": 3,
            "max_energy": 3, "arrows": 1, "total_arrows": 1,
            "status": [{"id": "EXPLOSIVE_ARROWS", "amount": 8}],
            "powers": [{"id": "EXPLOSIVE_ARROWS", "amount": 8}],
            "relics": [],
        }
        card, target, _score, _trace, est_unblocked = ce.beam_search_best_turn_action(
            hand=[shot], energy=3, stars=0, player=p,
            alive_enemies=[e1, e2], enemy_threats={"E1": 8, "E2": 8},
            enemy_priority_fn=lambda e: 1.0, is_minion_fn=lambda e: False,
            effective_block=0, hand_status_dmg=0,
        )
        # Shooting already-Impaled E1 (18hp): 10 dmg + 8 Explosive Arrows AoE kills E1 (18<=18) AND E2 (8<=8) -> 0 unblocked!
        self.assertEqual(card["id"], "FOOLISH_SHOT")
        self.assertEqual(target, "E1")
        self.assertEqual(est_unblocked, 0)


if __name__ == "__main__":
    unittest.main()

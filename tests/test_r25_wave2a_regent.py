"""Regression tests for R25 Wave 2A: Regent RESONANCE, self-Forge/FENCING_MANUAL, and SEEKING_EDGE."""

import unittest

from sts2_auto.core import combat_engine as ce
from sts2_auto.core import draft_engine as de


def _card(cid, name, ctype, cost, desc, *, star_cost=None, rarity="Uncommon", index=0):
    return {
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": cost,
        "star_cost": star_cost,
        "rarity": rarity,
        "description": desc,
        "keywords": [],
        "can_play": True,
        "index": index,
    }


class TestR25Wave2ARegent(unittest.TestCase):
    def test_resonance_scores_perm_aoe_str_down_and_beam_grants_player_str(self):
        res = _card("RESONANCE", "Resonance", "Skill", 1, "Gain 1 Strength. ALL enemies lose 1 Strength.", star_cost=2)
        base_score = de.evaluate_card_dynamic_semantics(res, character="REGENT")
        # Must include both +1 Strength (player) and permanent AoE -1 Strength (enemy), exceeding old 40.3.
        self.assertGreater(base_score, 44.0)

        enemy = {
            "entity_id": "e1", "id": "e1", "name": "E1", "hp": 40, "max_hp": 40, "block": 0,
            "intent": "Attack", "intent_damage": 8, "intent_hits": 1, "status": [],
        }
        player = {"hp": 60, "max_hp": 70, "block": 0, "energy": 3, "stars": 2, "status": [], "relics": []}
        strike = _card("STRIKE_REGENT", "Strike", "Attack", 1, "Deal 6 damage.", rarity="Basic", index=1)
        details = {}
        ce.beam_search_best_turn_action(
            hand=[res, strike], energy=3, stars=2, player=player, alive_enemies=[enemy],
            enemy_threats={"e1": 8}, enemy_priority_fn=lambda e: 1.0, is_minion_fn=lambda e: False,
            effective_block=0, hand_status_dmg=0, _out_details=details,
        )
        # Verify beam search picks RESONANCE (gaining player Strength + reducing enemy Strength)
        steps = [s.get("card_id") for s in details.get("best_plan_steps", []) if s.get("action") == "play_card"]
        self.assertIn("RESONANCE", steps)

    def test_summon_forth_and_conqueror_not_penalized_without_other_forge(self):
        starter = [_card("STRIKE_REGENT", "Strike", "Attack", 1, "Deal 6 damage.", rarity="Basic")] * 4 + [
            _card("DEFEND_REGENT", "Defend", "Skill", 1, "Gain 5 Block.", rarity="Basic")
        ] * 4
        sf = _card("SUMMON_FORTH", "Summon Forth", "Skill", 1, "Put Sovereign Blade into your Hand from anywhere. Forge 8.")
        conq = _card("CONQUEROR", "Conqueror", "Skill", 1, "Forge 3. Sovereign Blade deals double damage to the enemy this turn.")
        parry = _card("PARRY", "Parry", "Power", 1, "Sovereign Blade now gains 10 Block.")
        ss_card = _card("SWORD_SAGE", "Sword Sage", "Power", 2, "Sovereign Blade gains Replay 1.")

        # Keep CONQUEROR/SUMMON_FORTH/PARRY/SWORD_SAGE gated without Forge card or FENCING_MANUAL (telemetry: CONQUEROR exp=-2.05),
        # and unlock all four cleanly when FENCING_MANUAL is held.
        self.assertLess(de.evaluate_card(sf, deck=starter, character="REGENT", include_duplicate_penalty=False), 25.0)
        self.assertLess(de.evaluate_card(conq, deck=starter, character="REGENT", include_duplicate_penalty=False), 25.0)
        self.assertLess(de.evaluate_card(parry, deck=starter, character="REGENT", include_duplicate_penalty=False), 25.0)
        self.assertGreater(
            de.evaluate_card(sf, deck=starter, character="REGENT", relics=[{"id": "FENCING_MANUAL"}], include_duplicate_penalty=False),
            60.0,
        )
        self.assertGreater(
            de.evaluate_card(conq, deck=starter, character="REGENT", relics=[{"id": "FENCING_MANUAL"}], include_duplicate_penalty=False),
            60.0,
        )
        self.assertGreater(
            de.evaluate_card(parry, deck=starter, character="REGENT", relics=[{"id": "FENCING_MANUAL"}], include_duplicate_penalty=False),
            60.0,
        )
        self.assertLess(de.evaluate_card(ss_card, deck=starter, character="REGENT", include_duplicate_penalty=False), 0.0)
        self.assertGreater(
            de.evaluate_card(ss_card, deck=starter, character="REGENT", relics=[{"id": "FENCING_MANUAL"}], include_duplicate_penalty=False),
            30.0,
        )

    def test_seeking_edge_grants_forge_bonus_in_beam_search(self):
        se = _card("SEEKING_EDGE", "Seeking Edge", "Power", 1, "Forge 7. Sovereign Blade now deals damage to ALL enemies.", index=0)
        sb = _card("SOVEREIGN_BLADE", "Sovereign Blade", "Attack", 2, "Retain. Deal 10 damage.", index=1)
        enemies = [
            {"entity_id": "e1", "id": "e1", "name": "E1", "hp": 20, "max_hp": 20, "block": 0, "intent": "Attack", "intent_damage": 6, "intent_hits": 1, "status": []},
            {"entity_id": "e2", "id": "e2", "name": "E2", "hp": 20, "max_hp": 20, "block": 0, "intent": "Attack", "intent_damage": 6, "intent_hits": 1, "status": []},
        ]
        player = {"hp": 60, "max_hp": 70, "block": 0, "energy": 3, "stars": 0, "status": [], "relics": []}
        details = {}
        ce.beam_search_best_turn_action(
            hand=[se, sb], energy=3, stars=0, player=player, alive_enemies=enemies,
            enemy_threats={"e1": 6, "e2": 6}, enemy_priority_fn=lambda e: 1.0, is_minion_fn=lambda e: False,
            effective_block=0, hand_status_dmg=0, _out_details=details,
        )
        steps = [s.get("card_id") for s in details.get("best_plan_steps", []) if s.get("action") == "play_card"]
        self.assertEqual(steps[:2], ["SEEKING_EDGE", "SOVEREIGN_BLADE"])


if __name__ == "__main__":
    unittest.main()

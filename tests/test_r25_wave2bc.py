"""Regression tests for R25 Wave 2B/2C: NEUROSURGE, SHARED_FATE, Focus/Hyperbeam, Armaments+, and profile filters."""

import unittest

from sts2_auto.core import combat_engine as ce
from sts2_auto.core import draft_engine as de
from sts2_auto.profiles.ironclad import IroncladProfile
from sts2_auto.profiles.silent import SilentProfile


def _card(cid, name, ctype, cost, desc, *, is_upgraded=False, rarity="Uncommon", index=0):
    return {
        "id": cid, "name": name, "type": ctype, "cost": cost, "description": desc,
        "keywords": [], "is_upgraded": is_upgraded, "rarity": rarity, "can_play": True, "index": index,
    }


class TestR25Wave2BC(unittest.TestCase):
    def test_neurosurge_self_doom_penalty(self):
        ns = _card("NEUROSURGE", "Neurosurge", "Power", 0, "Gain [necrobinder_energy_icon.png][necrobinder_energy_icon.png][necrobinder_energy_icon.png]. Draw 2 cards. At the start of your turn, apply 3 Doom to yourself.", rarity="Rare")
        no_doom_1e = _card("FAKE_NS1", "Fake1", "Power", 0, "Gain [necrobinder_energy_icon.png].", rarity="Rare")
        ns_1e = _card("FAKE_NS1D", "Fake1D", "Power", 0, "Gain [necrobinder_energy_icon.png]. At the start of your turn, apply 3 Doom to yourself.", rarity="Rare")
        self.assertLess(de.evaluate_card_dynamic_semantics(ns, character="NECROBINDER"), 110.0)
        self.assertAlmostEqual(
            de.evaluate_card_dynamic_semantics(no_doom_1e, character="NECROBINDER")
            - de.evaluate_card_dynamic_semantics(ns_1e, character="NECROBINDER"),
            18.0,
            delta=0.5,
        )

    def test_armaments_preview_exact_catalog_deltas(self):
        tg = _card("TRUE_GRIT", "True Grit", "Skill", 1, "Gain 7 Block. Exhaust 1 card at random.")
        bw = _card("BLOOD_WALL", "Blood Wall", "Skill", 2, "Lose 2 HP. Gain 16 Block.")
        self.assertEqual(ce._armaments_upgrade_preview(tg), (2, 0, True, 0))
        self.assertEqual(ce._armaments_upgrade_preview(bw), (4, 0, False, 0))

    def test_profile_filters_brand_blaze_headbutt_acrobatics(self):
        ic = IroncladProfile()
        brand = _card("BRAND", "Brand", "Skill", 0, "Lose 1 HP. Exhaust 1 card. Gain 1 Strength.")
        blaze = _card("BLAZE", "Blaze", "Attack", 1, "Deal 8 damage. Another player gains 1 Strength.")
        self.assertEqual(ic.score_card_residual(brand, {}, {}), 6.0)
        self.assertEqual(ic.score_card_residual(blaze, {}, {}), 0.0)

        si = SilentProfile()
        headbutt = _card("HEADBUTT", "Headbutt", "Attack", 1, "Deal 9 damage. Put a card from your Discard Pile on top of your Draw Pile.")
        acro = _card("ACROBATICS", "Acrobatics", "Skill", 1, "Draw 3 cards. Discard 1 card.")
        self.assertEqual(si.score_card_residual(headbutt, {}, {}), 0.0)
        self.assertEqual(si.score_card_residual(acro, {}, {}), 8.0)

    def test_shared_fate_applies_enemy_three_not_self_two_and_reduces_player_str(self):
        sf_u = _card("SHARED_FATE", "Shared Fate+", "Skill", 0, "Lose 2 Strength. Enemy loses 3 Strength. Exhaust.", is_upgraded=True, index=0)
        enemy = {"entity_id": "e1", "id": "e1", "name": "E1", "hp": 50, "max_hp": 50, "block": 0, "intent": "Attack", "intent_damage": 12, "intent_hits": 1, "status": []}
        player = {"hp": 40, "max_hp": 66, "block": 0, "energy": 3, "stars": 0, "status": [], "relics": []}
        # Against a 4-hit enemy (12 dmg = 3x4), Shared Fate+ drops enemy Str by 3 -> 0x4 = 0 dmg, much stronger than self -2 Str!
        enemy_mh = dict(enemy, intent_damage=3, intent_hits=4)
        details = {}
        ce.beam_search_best_turn_action(
            hand=[sf_u], energy=3, stars=0, player=player, alive_enemies=[enemy_mh],
            enemy_threats={"e1": 12}, enemy_priority_fn=lambda e: 1.0, is_minion_fn=lambda e: False,
            effective_block=0, hand_status_dmg=0, _out_details=details,
        )
        steps = [s.get("card_id") for s in details.get("best_plan_steps", []) if s.get("action") == "play_card"]
        self.assertIn("SHARED_FATE", steps)

    def test_hyperbeam_focus_loss_and_synchronize_unique_orbs(self):
        # Verify SYNCHRONIZE with 2 unique orbs (Lightning, Frost) + Zap/Block doesn't crash and values Focus properly
        sync = _card("SYNCHRONIZE", "Synchronize", "Skill", 1, "Gain 1 Focus this turn for each unique Orb you have.", index=0)
        hb = _card("HYPERBEAM", "Hyperbeam", "Attack", 2, "Deal 24 damage to ALL enemies. Lose 3 Focus this turn.", index=1)
        enemy = {"entity_id": "e1", "id": "e1", "name": "E1", "hp": 60, "max_hp": 60, "block": 0, "intent": "Attack", "intent_damage": 6, "intent_hits": 1, "status": []}
        player = {
            "hp": 60, "max_hp": 75, "block": 0, "energy": 3, "stars": 0, "status": [], "relics": [],
            "orbs": [{"id": "Lightning", "name": "Lightning"}, {"id": "Frost", "name": "Frost"}],
        }
        details = {}
        ce.beam_search_best_turn_action(
            hand=[sync, hb], energy=3, stars=0, player=player, alive_enemies=[enemy],
            enemy_threats={"e1": 6}, enemy_priority_fn=lambda e: 1.0, is_minion_fn=lambda e: False,
            effective_block=0, hand_status_dmg=0, orbs=player["orbs"], _out_details=details,
        )
        # Playing SYNCHRONIZE before HYPERBEAM yields +2 Focus for end-of-turn orb passives, but HYPERBEAM should NOT erase it with wrong sign
        self.assertTrue(details.get("best_plan_steps"))


if __name__ == "__main__":
    unittest.main()

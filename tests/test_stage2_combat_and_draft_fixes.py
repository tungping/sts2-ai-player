"""Regression tests for Stage 2 P0 combat & draft engine fixes (STS2 v0.115.0)."""

from __future__ import annotations

import os
import sys
import unittest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import sts2_auto.state as st  # noqa: E402
from sts2_auto.core import combat_engine as ce  # noqa: E402
from sts2_auto.core import draft_engine as de  # noqa: E402


class TestStage2CombatFixes(unittest.TestCase):
    def _make_stardust(self, index: int = 0) -> dict:
        return {
            "id": "STARDUST",
            "name": "Stardust",
            "type": "Attack",
            "cost": 0,
            "star_cost": "X",
            "target_type": "RandomEnemy",
            "can_play": True,
            "index": index,
            "description": "Deal 5 damage to a random enemy X times.",
        }

    def test_stardust_damage_scales_with_stars_and_zero_at_zero_stars(self):
        sd = self._make_stardust()
        enemy = {"id": "e1", "name": "Nibbit", "hp": 40, "max_hp": 40, "block": 0, "status": []}
        self.assertEqual(ce.estimate_card_damage(sd, current_energy=3, enemy=enemy, current_stars=0), 0)
        self.assertEqual(ce.estimate_card_damage(sd, current_energy=3, enemy=enemy, current_stars=3), 15)
        self.assertEqual(ce.estimate_card_damage(sd, current_energy=0, enemy=enemy, current_stars=5), 25)

    def test_stardust_not_played_at_zero_stars_and_consumes_all_stars_in_beam(self):
        sd = self._make_stardust(index=0)
        gamma = {
            "id": "GAMMA_BLAST",
            "name": "Gamma Blast",
            "type": "Attack",
            "cost": 0,
            "star_cost": 3,
            "target_type": "AnyEnemy",
            "can_play": True,
            "index": 1,
            "description": "Deal 13 damage. Apply 2 Weak. Apply 2 Vulnerable.",
        }
        enemy = {
            "entity_id": "e1",
            "id": "e1",
            "name": "Nibbit",
            "hp": 50,
            "max_hp": 50,
            "block": 0,
            "intent": "Attack",
            "intent_damage": 12,
            "intent_hits": 1,
            "intents": [{"type": "Attack", "damage": 12, "hits": 1}],
            "status": [],
        }
        _prio = lambda _e: 20
        _is_m = lambda _e: False

        # 0 stars: Beam Search must NOT play Stardust
        player_0 = {"character": "REGENT", "hp": 60, "max_hp": 75, "block": 0, "energy": 0, "stars": 0, "draw_pile": [], "relics": []}
        first_0, _, _, _, _ = ce.beam_search_best_turn_action(
            hand=[sd], energy=0, stars=0, player=player_0, alive_enemies=[enemy],
            enemy_threats={"e1": 12}, enemy_priority_fn=_prio, is_minion_fn=_is_m,
            effective_block=0, hand_status_dmg=0,
        )
        self.assertIsNone(first_0)

        # 3 stars with BOTH Stardust and Gamma Blast: Beam Search cannot spend 3 stars twice!
        player_3 = {"character": "REGENT", "hp": 60, "max_hp": 75, "block": 0, "energy": 0, "stars": 3, "draw_pile": [], "relics": []}
        first_3, _, _, trace_3, _ = ce.beam_search_best_turn_action(
            hand=[sd, gamma], energy=0, stars=3, player=player_3, alive_enemies=[enemy],
            enemy_threats={"e1": 12}, enemy_priority_fn=_prio, is_minion_fn=_is_m,
            effective_block=0, hand_status_dmg=0,
        )
        self.assertIsNotNone(first_3)
        self.assertEqual(len(trace_3), 1, f"Expected only 1 star spender with 3 stars, got trace={trace_3}")

    def test_stardust_lethal_knapsack_recognizes_star_scaled_lethal(self):
        sd = self._make_stardust(index=0)
        enemy = {"entity_id": "e1", "id": "e1", "name": "Nibbit", "hp": 20, "max_hp": 40, "block": 0, "status": []}
        player_4 = {"character": "REGENT", "hp": 60, "max_hp": 75, "block": 0, "energy": 0, "stars": 4, "relics": []}
        ok4, first4, dmg4, _, _ = ce.solve_lethal_knapsack([sd], energy=0, stars=4, enemy=enemy, player=player_4, alive_enemy_count=1)
        self.assertTrue(ok4)
        self.assertIsNotNone(first4)
        self.assertEqual(first4["id"], "STARDUST")
        self.assertGreaterEqual(dmg4, 20)

        player_0 = dict(player_4, stars=0)
        ok0, first0, _, _, _ = ce.solve_lethal_knapsack([sd], energy=0, stars=0, enemy=enemy, player=player_0, alive_enemy_count=1)
        self.assertFalse(ok0)
        self.assertIsNone(first0)

    def test_regent_spends_stars_on_real_payoff_even_with_big_bang_in_draw(self):
        sd = self._make_stardust(index=0)
        big_bang = {"id": "BIG_BANG", "name": "Big Bang", "type": "Skill", "cost": 0, "star_cost": 0, "description": "Forge 5. Gain 2 Stars."}
        enemy = {
            "entity_id": "e1",
            "id": "e1",
            "name": "Vantom",
            "hp": 120,
            "max_hp": 180,
            "block": 0,
            "intent": "Attack",
            "intent_damage": 14,
            "intent_hits": 1,
            "intents": [{"type": "Attack", "damage": 14, "hits": 1}],
            "status": [],
        }
        player = {
            "character": "REGENT",
            "hp": 65,
            "max_hp": 75,
            "block": 0,
            "energy": 0,
            "stars": 4,
            "draw_pile": [big_bang],
            "relics": [],
        }
        first_c, _, _, _, _ = ce.beam_search_best_turn_action(
            hand=[sd], energy=0, stars=4, player=player, alive_enemies=[enemy],
            enemy_threats={"e1": 14}, enemy_priority_fn=lambda _e: 25, is_minion_fn=lambda _e: False,
            effective_block=0, hand_status_dmg=0,
        )
        self.assertIsNotNone(first_c, "Regent should spend 4 stars on 20-dmg Stardust instead of hoarding indefinitely")
        self.assertEqual(first_c["id"], "STARDUST")

    def test_spur_heals_damaged_osty_in_beam_search(self):
        spur = {
            "id": "SPUR",
            "name": "Spur",
            "type": "Skill",
            "cost": 1,
            "target_type": "Self",
            "can_play": True,
            "index": 0,
            "description": "Retain. Summon 3. Osty heals 5 HP.",
        }
        enemy = {
            "entity_id": "e1",
            "id": "e1",
            "name": "Byrdonis",
            "hp": 80,
            "max_hp": 80,
            "block": 0,
            "intent": "Attack",
            "intent_damage": 10,
            "intent_hits": 1,
            "intents": [{"type": "Attack", "damage": 10, "hits": 1}],
            "status": [],
        }
        # Osty is alive at 2/10 HP -> Spur summons +3 (5/13) and heals +5 (10/13), fully absorbing 10 dmg!
        player = {
            "character": "NECROBINDER",
            "hp": 40,
            "max_hp": 70,
            "block": 0,
            "energy": 1,
            "stars": 0,
            "pets": [{"id": "OSTY", "name": "Osty", "hp": 2, "max_hp": 10, "block": 0, "alive": True}],
            "draw_pile": [],
            "relics": [],
        }
        first_c, _, _, trace_s, unblk = ce.beam_search_best_turn_action(
            hand=[spur], energy=1, stars=0, player=player, alive_enemies=[enemy],
            enemy_threats={"e1": 10}, enemy_priority_fn=lambda _e: 25, is_minion_fn=lambda _e: False,
            effective_block=0, hand_status_dmg=0,
        )
        self.assertIsNotNone(first_c)
        self.assertEqual(first_c["id"], "SPUR")
        self.assertEqual(trace_s, ["Spur"])
        self.assertEqual(unblk, 0)


class TestStage2DraftFixes(unittest.TestCase):
    def setUp(self):
        self._old_act = st.run_history.get("act")
        self._old_floor = st.run_history.get("floor")
        st.run_history["act"] = 1
        st.run_history["floor"] = 8

    def tearDown(self):
        st.run_history["act"] = self._old_act
        st.run_history["floor"] = self._old_floor

    def test_semantic_scoring_rescues_high_value_zero_pick_cards(self):
        silent_deck = [{"id": "STRIKE_SILENT"}] * 5 + [{"id": "DEFEND_SILENT"}] * 5 + [{"id": "DAGGER_THROW"}, {"id": "SNAKEBITE"}]
        pw_score = de.evaluate_card(
            {"id": "PIERCING_WAIL", "name": "Piercing Wail", "type": "Skill", "rarity": "Common", "cost": 1, "description": "ALL enemies lose 6 Strength this turn. Exhaust."},
            deck=silent_deck, relics=[], character="SILENT",
        )
        self.assertGreaterEqual(pw_score, 65.0)

        defect_deck = [{"id": "STRIKE_DEFECT"}] * 4 + [{"id": "DEFEND_DEFECT"}] * 4 + [{"id": "BALL_LIGHTNING"}, {"id": "COLD_SNAP"}]
        ef_score = de.evaluate_card(
            {"id": "ECHO_FORM", "name": "Echo Form", "type": "Power", "rarity": "Rare", "cost": 3, "description": "Ethereal. The first card you play each turn is played an extra time."},
            deck=defect_deck, relics=[], character="DEFECT",
        )
        wn_score = de.evaluate_card(
            {"id": "WHITE_NOISE", "name": "White Noise", "type": "Skill", "rarity": "Uncommon", "cost": 1, "description": "Add a random Power into your Hand. It's free to play this turn. Exhaust."},
            deck=defect_deck, relics=[], character="DEFECT",
        )
        self.assertGreaterEqual(ef_score, 60.0)
        self.assertGreaterEqual(wn_score, 65.0)

        ic_deck = (
            [{"id": "STRIKE_IRONCLAD", "type": "Attack"}] * 5
            + [{"id": "DEFEND_IRONCLAD", "type": "Skill"}] * 4
            + [
                {"id": "BASH", "type": "Attack"},
                {"id": "POMMEL_STRIKE", "type": "Attack"},
                {"id": "ANGER", "type": "Attack"},
            ]
        )
        sa_score = de.evaluate_card(
            {"id": "STONE_ARMOR", "name": "Stone Armor", "type": "Power", "rarity": "Uncommon", "cost": 1, "description": "Gain 4 Plating."},
            deck=ic_deck, relics=[], character="IRONCLAD",
        )
        sw_score = de.evaluate_card(
            {"id": "SECOND_WIND", "name": "Second Wind", "type": "Skill", "rarity": "Uncommon", "cost": 1, "description": "Exhaust all non-Attack cards in your Hand. Gain 5 Block for each card Exhausted."},
            deck=ic_deck, relics=[], character="IRONCLAD",
        )
        eaf_score = de.evaluate_card(
            {"id": "EXPECT_A_FIGHT", "name": "Expect a Fight", "type": "Skill", "rarity": "Uncommon", "cost": 3, "description": "Gain 15 Block. Attacks in your Hand cost 1 less [ironclad_energy_icon.png]."},
            deck=ic_deck, relics=[], character="IRONCLAD",
        )
        self.assertGreaterEqual(sa_score, 70.0)
        self.assertGreaterEqual(sw_score, 60.0)
        self.assertGreaterEqual(eaf_score, 50.0)

        necro_deck = [{"id": "STRIKE_NECROBINDER"}] * 4 + [{"id": "DEFEND_NECROBINDER"}] * 4 + [{"id": "BODYGUARD"}, {"id": "UNLEASH"}, {"id": "REAVE"}, {"id": "SNAP"}]
        et_score = de.evaluate_card(
            {"id": "ENFEEBLING_TOUCH", "name": "Enfeebling Touch", "type": "Skill", "rarity": "Uncommon", "cost": 1, "description": "Ethereal. Enemy loses 8 Strength this turn."},
            deck=necro_deck, relics=[], character="NECROBINDER",
        )
        leth_score = de.evaluate_card(
            {"id": "LETHALITY", "name": "Lethality", "type": "Power", "rarity": "Uncommon", "cost": 1, "description": "Ethereal. The first Attack each turn deals 50% additional damage."},
            deck=necro_deck, relics=[], character="NECROBINDER",
        )
        self.assertGreaterEqual(et_score, 60.0)
        self.assertLess(et_score, 68.0)
        self.assertGreaterEqual(leth_score, 65.0)

    def test_scrape_and_prophesize_overvaluation_traps_fixed(self):
        # Scrape without 0-cost cards should be low (< 60), but strong with 4 zero-cost cards (> 80)
        scrape = {
            "id": "SCRAPE", "name": "Scrape", "type": "Attack", "rarity": "Uncommon", "cost": 1,
            "description": "Deal 7 damage. Draw 4 cards. Discard all cards drawn this way that do not cost 0 [defect_energy_icon.png].",
        }
        no_zero_deck = [{"id": "STRIKE_DEFECT", "cost": 1}] * 4 + [{"id": "DEFEND_DEFECT", "cost": 1}] * 4 + [{"id": "BALL_LIGHTNING", "cost": 1}, {"id": "COLD_SNAP", "cost": 1}]
        zero_deck = no_zero_deck + [{"id": "CLAW", "cost": 0}, {"id": "FTL", "cost": 0}, {"id": "BEAM_CELL", "cost": 0}, {"id": "ZAP", "cost": 0}]
        sc_low = de.evaluate_card(scrape, deck=no_zero_deck, relics=[], character="DEFECT")
        sc_high = de.evaluate_card(scrape, deck=zero_deck, relics=[], character="DEFECT")
        self.assertLess(sc_low, 60.0)
        self.assertGreater(sc_high, 80.0)

        # Prophesize (2-cost Draw 6) in 3-energy Act 1 should rank well below Gamma Blast & Kingly Kick
        regent_deck = [{"id": "STRIKE_REGENT"}] * 4 + [{"id": "DEFEND_REGENT"}] * 4 + [{"id": "SOLAR_STRIKE"}, {"id": "WROUGHT_IN_WAR"}]
        prop_sc = de.evaluate_card(
            {"id": "PROPHESIZE", "name": "Prophesize", "type": "Skill", "rarity": "Uncommon", "cost": 2, "description": "Draw 6 cards."},
            deck=regent_deck, relics=[], character="REGENT",
        )
        gb_sc = de.evaluate_card(
            {"id": "GAMMA_BLAST", "name": "Gamma Blast", "type": "Attack", "rarity": "Uncommon", "cost": 0, "star_cost": 3, "description": "Deal 13 damage. Apply 2 Weak. Apply 2 Vulnerable."},
            deck=regent_deck, relics=[], character="REGENT",
        )
        self.assertLess(prop_sc, 72.0)
        self.assertGreater(gb_sc, prop_sc + 15.0)

    def test_necrobinder_osty_attacks_keep_synergy_with_bound_phylactery(self):
        # Bound Phylactery summons Osty every turn start; early core Osty attacks (High Five, Fetch)
        # must keep full NECRO_MINION synergy instead of dropping off after 1 Osty attack.
        high_five = {
            "id": "HIGH_FIVE", "name": "High Five", "type": "Attack", "rarity": "Uncommon", "cost": 2,
            "description": "Osty deals 11 damage and applies 2 Vulnerable to ALL enemies.",
        }
        poke = {
            "id": "POKE", "name": "Poke", "type": "Attack", "rarity": "Common", "cost": 0,
            "description": "Osty deals 6 damage.",
        }
        early_deck = [
            {"id": "STRIKE_NECROBINDER"}, {"id": "DEFEND_NECROBINDER"},
            {"id": "BODYGUARD", "description": "Summon 5."},
            {"id": "UNLEASH", "description": "Osty deals 6 damage."},
            {"id": "FLATTEN", "description": "Osty deals 12 damage."},
        ]
        flooded_deck = early_deck + [
            {"id": "SNAP", "description": "Osty deals 7 damage."},
            {"id": "RATTLE", "description": "Osty deals 7 damage."},
            {"id": "POKE", "description": "Osty deals 6 damage."},
        ]
        sc_hf = de.evaluate_card(high_five, deck=early_deck, relics=[], character="NECROBINDER")
        self.assertGreaterEqual(sc_hf, 85.0)
        sc_poke_early = de.evaluate_card(poke, deck=early_deck, relics=[], character="NECROBINDER")
        sc_poke_flood = de.evaluate_card(poke, deck=flooded_deck, relics=[], character="NECROBINDER")
        self.assertGreater(sc_poke_early, sc_poke_flood)


if __name__ == "__main__":
    unittest.main()

import unittest

from sts2_auto.core import draft_engine as de


class TestDraftWave1Fixes(unittest.TestCase):
    def _ironclad_mid_act1_deck(self):
        return (
            [{"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."}] * 5
            + [{"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block."}] * 4
            + [
                {"id": "BASH", "name": "Bash", "type": "Attack", "cost": "2", "description": "Deal 8 damage. Apply 2 Vulnerable."},
                {"id": "ASCENDERS_BANE", "name": "Ascender's Bane", "type": "Curse", "cost": "-2", "description": "Unplayable. Ethereal. Eternal."},
                {"id": "POMMEL_STRIKE", "name": "Pommel Strike", "type": "Attack", "cost": "1", "description": "Deal 9 damage. Draw 1 card."},
                {"id": "SHRUG_IT_OFF", "name": "Shrug It Off", "type": "Skill", "cost": "1", "description": "Gain 8 Block. Draw 1 card."},
                {"id": "SETUP_STRIKE", "name": "Setup Strike", "type": "Attack", "cost": "1", "description": "Deal 7 damage. Gain 2 Strength this turn."},
                {"id": "HEADBUTT", "name": "Headbutt", "type": "Attack", "cost": "1", "description": "Deal 9 damage. Put a card from your Discard Pile on top of your Draw Pile."},
                {"id": "ANGER", "name": "Anger", "type": "Attack", "cost": "0", "description": "Deal 6 damage. Add a copy of this card into your Discard Pile."},
            ]
        )

    def _silent_early_deck(self):
        return (
            [{"id": "STRIKE_SILENT", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."}] * 5
            + [{"id": "DEFEND_SILENT", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block."}] * 5
            + [
                {"id": "NEUTRALIZE", "name": "Neutralize", "type": "Attack", "cost": "0", "description": "Deal 3 damage. Apply 1 Weak."},
                {"id": "SURVIVOR", "name": "Survivor", "type": "Skill", "cost": "1", "description": "Gain 8 Block. Discard 1 card."},
            ]
        )

    def test_strategic_attacks_not_crushed_by_tempo_saturation(self):
        deck = self._ironclad_mid_act1_deck()
        thunderclap = {"id": "THUNDERCLAP", "name": "Thunderclap", "type": "Attack", "rarity": "Common", "cost": "1", "description": "Deal 4 damage and apply 1 Vulnerable to ALL enemies."}
        cinder = {"id": "CINDER", "name": "Cinder", "type": "Attack", "rarity": "Common", "cost": "2", "description": "Deal 18 damage. Exhaust 1 card at random."}
        sc_tc = de.evaluate_card(thunderclap, deck=deck, character="IRONCLAD")
        sc_ci = de.evaluate_card(cinder, deck=deck, character="IRONCLAD")
        self.assertGreaterEqual(sc_tc, 58.0)
        self.assertGreaterEqual(sc_ci, 58.0)

    def test_flick_flack_playable_sly_not_banned_while_reflex_remains_gated(self):
        deck = self._silent_early_deck()
        flick_flack = {
            "id": "FLICK_FLACK",
            "name": "Flick-Flack",
            "type": "Attack",
            "rarity": "Common",
            "cost": "1",
            "description": "Sly. Deal 7 damage to ALL enemies.",
            "keywords": [{"name": "Sly"}],
        }
        reflex = {
            "id": "REFLEX",
            "name": "Reflex",
            "type": "Skill",
            "rarity": "Uncommon",
            "cost": "3",
            "description": "Sly. Draw 2 cards.",
            "keywords": [{"name": "Sly"}],
        }
        self.assertGreaterEqual(de.evaluate_card(flick_flack, deck=deck, character="SILENT"), 58.0)
        self.assertEqual(de.evaluate_card(reflex, deck=deck, character="SILENT"), -200)

    def test_shiv_fetch_upgrade_and_feel_no_pain_valued(self):
        blade_dance = {"id": "BLADE_DANCE", "name": "Blade Dance", "type": "Skill", "rarity": "Common", "cost": "1", "description": "Add 3 Shivs into your Hand. Exhaust."}
        hologram = {"id": "HOLOGRAM", "name": "Hologram", "type": "Skill", "rarity": "Common", "cost": "1", "description": "Gain 3 Block. Put a card from your Discard Pile into your Hand. Exhaust."}
        armaments = {"id": "ARMAMENTS", "name": "Armaments", "type": "Skill", "rarity": "Common", "cost": "1", "description": "Gain 5 Block. Upgrade a card in your Hand."}
        fnp = {"id": "FEEL_NO_PAIN", "name": "Feel No Pain", "type": "Power", "rarity": "Uncommon", "cost": "1", "description": "Whenever a card is Exhausted, gain 3 Block."}
        blood_wall = {"id": "BLOOD_WALL", "name": "Blood Wall", "type": "Skill", "rarity": "Common", "cost": "2", "description": "Lose 2 HP. Gain 16 Block."}

        self.assertGreaterEqual(de.evaluate_card_dynamic_semantics(blade_dance), 64.0)
        self.assertGreaterEqual(de.evaluate_card_dynamic_semantics(hologram), 58.0)
        self.assertGreaterEqual(de.evaluate_card_dynamic_semantics(armaments), 60.0)
        self.assertGreaterEqual(de.evaluate_card_dynamic_semantics(fnp), 65.0)
        self.assertGreaterEqual(de.evaluate_card_dynamic_semantics(blood_wall), 52.0)

    def test_no_severe_deck_size_double_penalty_at_24_cards(self):
        deck24 = self._ironclad_mid_act1_deck() + [
            {"id": f"FILLER_{i}", "name": f"Filler {i}", "type": "Skill", "cost": "1", "description": "Gain 6 Block."}
            for i in range(8)
        ]
        self.assertEqual(len(deck24), 24)
        shrug = {"id": "SHRUG_IT_OFF", "name": "Shrug It Off", "type": "Skill", "rarity": "Common", "cost": "1", "description": "Gain 8 Block. Draw 1 card."}
        # Only one copy exists in deck24 (duplicate penalty applies), no extra -21 bloat penalty on top!
        sc_24 = de.evaluate_card(shrug, deck=deck24, character="IRONCLAD", include_duplicate_penalty=False)
        sc_16 = de.evaluate_card(shrug, deck=self._ironclad_mid_act1_deck(), character="IRONCLAD", include_duplicate_penalty=False)
        self.assertAlmostEqual(sc_24, sc_16, delta=2.0)


if __name__ == "__main__":
    unittest.main()

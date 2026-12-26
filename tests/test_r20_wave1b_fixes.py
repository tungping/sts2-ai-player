"""Regression tests for R20 Wave 1B deterministic IC/NB/RG/sieve bugfixes."""

import unittest
from unittest.mock import patch

from sts2_auto.core import draft_engine as de
from sts2_auto.core import semantic_sieve as ss
from sts2_auto.profiles.necrobinder import NecrobinderProfile


class TestR20Wave1BFixes(unittest.TestCase):
    def test_cost3_exemption_and_no_act1_tempo_boost_for_expensive_attacks(self):
        stomp = {
            "id": "STOMP", "name": "Stomp", "type": "Attack", "rarity": "Uncommon", "cost": 3,
            "description": "Deal 12 damage to ALL enemies. Costs 1 less [ironclad_energy_icon.png] for each Attack played this turn.",
        }
        eaf = {
            "id": "EXPECT_A_FIGHT", "name": "Expect a Fight", "type": "Skill", "rarity": "Uncommon", "cost": 3,
            "description": "Gain 15 Block. Attacks in your Hand cost 1 less [ironclad_energy_icon.png] until played.",
        }
        corruption = {
            "id": "CORRUPTION", "name": "Corruption", "type": "Power", "rarity": "Ancient", "cost": 3,
            "description": "Skills cost 0 [ironclad_energy_icon.png]. Whenever you play a Skill, Exhaust it.",
        }
        strike = {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "rarity": "Basic", "cost": 1, "description": "Deal 6 damage."}
        with patch.dict(de.run_history, {"act": 1, "floor": 3}, clear=False):
            s_stomp = de.evaluate_card(stomp, deck=[strike], character="IRONCLAD")
            s_eaf = de.evaluate_card(eaf, deck=[strike], character="IRONCLAD")
            s_corr = de.evaluate_card(corruption, deck=[strike], character="IRONCLAD")
        # Stomp gets exempt from -8 cost penalty, AND must not get Act 1 tempo_atks boost (+25)
        self.assertLess(s_stomp, 70.0)
        self.assertGreater(s_stomp, 55.0)
        self.assertGreater(s_eaf, 45.0)
        self.assertGreater(s_corr, 20.0)

    def test_necro_mastery_not_penalized_as_self_harm(self):
        prof = NecrobinderProfile()
        nm = {
            "id": "NECRO_MASTERY", "name": "Necro Mastery", "type": "Power", "rarity": "Rare", "cost": 2,
            "description": "Summon 5. Whenever Osty loses HP, ALL enemies lose that much HP as well.",
        }
        self.assertGreaterEqual(prof.score_card_residual(nm, {}, {"max_hp": 45}), 0.0)

    def test_friendship_penalizes_player_strength_loss(self):
        fr = {
            "id": "FRIENDSHIP", "name": "Friendship", "type": "Power", "rarity": "Uncommon", "cost": 1,
            "description": "Lose 2 Strength. Gain [necrobinder_energy_icon.png] at the start of each turn.",
        }
        plain = {
            "id": "DUMMY_PWR", "name": "Dummy", "type": "Power", "rarity": "Uncommon", "cost": 1,
            "description": "Gain [necrobinder_energy_icon.png] at the start of each turn.",
        }
        self.assertLess(
            de.evaluate_card(fr, deck=[], character="NECROBINDER"),
            de.evaluate_card(plain, deck=[], character="NECROBINDER") - 8.0,
        )

    def test_sieve_orbit_deathbringer_and_hover_tip_guards(self):
        orbit = ss.sieve_card_text({
            "id": "ORBIT", "name": "Orbit", "type": "Power", "cost": 2,
            "description": "Every [regent_energy_icon.png][regent_energy_icon.png][regent_energy_icon.png][regent_energy_icon.png] you spend, gain [regent_energy_icon.png].",
        }, in_combat=False)
        self.assertEqual(orbit["atomic"]["energy_gain"], 0)

        db = ss.sieve_card_text({
            "id": "DEATHBRINGER", "name": "Deathbringer", "type": "Skill", "cost": 2,
            "description": "Apply 21 Doom and 1 Weak to ALL enemies.",
        }, in_combat=False)
        self.assertEqual(db["atomic"]["doom"], 21)
        self.assertEqual(db["atomic"]["weak"], 1)

        forge = ss.sieve_card_text({
            "id": "BULWARK", "name": "Bulwark", "type": "Skill", "cost": 2,
            "description": "Gain 13 Block. Forge 10.",
            "keywords": [{"name": "Retain"}],
        }, in_combat=False)
        self.assertFalse(forge["atomic"]["retain"])

        pagestorm = ss.sieve_card_text({
            "id": "PAGESTORM", "name": "Pagestorm", "type": "Power", "cost": 1,
            "description": "Whenever you draw an Ethereal card, draw 1 card.",
            "keywords": [{"name": "Ethereal"}],
        }, in_combat=False)
        self.assertFalse(pagestorm["atomic"]["ethereal"])
        arch = de.analyze_deck_archetype([{
            "id": "PAGESTORM", "name": "Pagestorm", "type": "Power", "cost": 1,
            "description": "Whenever you draw an Ethereal card, draw 1 card.",
        }], character="NECROBINDER")
        self.assertEqual(arch["ethereal_cards"], 0)


if __name__ == "__main__":
    unittest.main()

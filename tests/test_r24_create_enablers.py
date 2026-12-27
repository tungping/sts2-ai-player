"""Regression tests for R24 Wave A: IL-verified create_enablers, ASCENDERS_BANE, and RANDOM_GENERATION_PATTERNS."""

import unittest

from sts2_auto.core import draft_engine as de
from sts2_auto.core import semantic_sieve as ss


def _card(cid, name, ctype, cost, desc, *, keywords=None, rarity="Common"):
    return {
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": cost,
        "description": desc,
        "keywords": list(keywords or []),
        "rarity": rarity,
    }


class TestR24CreateEnablersAndRandomGen(unittest.TestCase):
    def test_true_colorless_and_regent_creators_counted(self):
        creators = [
            _card("BUNDLE_OF_JOY", "Bundle of Joy", "Skill", 1, "Add 3 random Colorless cards into your Hand. Exhaust.", rarity="Rare"),
            _card("JACK_OF_ALL_TRADES", "Jack of All Trades", "Skill", 0, "Add 1 random Colorless card into your Hand. Exhaust.", rarity="Uncommon"),
            _card("JACKPOT", "Jackpot", "Attack", 3, "Deal 25 damage. Add 3 random 0[colorless_energy_icon.png] cards into your Hand.", rarity="Rare"),
            _card("DISCOVERY", "Discovery", "Skill", 1, "Choose 1 of 3 random cards to add into your Hand. It's free to play this turn. Exhaust.", rarity="Uncommon"),
            _card("SPLASH", "Splash", "Skill", 1, "Choose 1 of 3 random Attacks from another character to add into your Hand. It's free to play this turn.", rarity="Rare"),
            _card("MANIFEST_AUTHORITY", "Manifest Authority", "Skill", 1, "Gain 7 Block. Add 1 random Colorless card into your Hand.", rarity="Uncommon"),
            _card("QUASAR", "Quasar", "Skill", 0, "Choose 1 of 3 random Colorless cards to add into your Hand.", rarity="Uncommon"),
            _card("SPECTRUM_SHIFT", "Spectrum Shift", "Power", 2, "At the start of your turn, add 1 random Colorless card into your Hand.", rarity="Uncommon"),
            _card("COLLISION_COURSE", "Collision Course", "Attack", 0, "Deal 10 damage. Add a Debris into your Hand.", rarity="Common"),
            _card("CRASH_LANDING", "Crash Landing", "Attack", 1, "Deal 21 damage to ALL enemies. Fill your Hand with Debris.", rarity="Uncommon"),
            _card("HEIRLOOM_HAMMER", "Heirloom Hammer", "Attack", 2, "Deal 20 damage. Choose a Colorless card in your Hand. Add a copy of it into your Hand.", rarity="Rare"),
        ]
        for c in creators:
            arch = de.analyze_deck_archetype([c], character="REGENT")
            self.assertEqual(arch["create_enablers"], 1, msg=f"Missed creator: {c['id']}")

    def test_pure_payoffs_tutors_and_blade_symphony_excluded(self):
        non_creators = [
            _card("ARSENAL", "Arsenal", "Power", 1, "Whenever you create a card, gain 1 Strength.", rarity="Rare"),
            _card("PILLAR_OF_CREATION", "Pillar of Creation", "Power", 1, "Whenever you create a card, gain 2 Block.", rarity="Uncommon"),
            _card("SMOKESTACK", "Smokestack", "Power", 1, "Whenever you create a Status card, deal 5 damage to ALL enemies.", rarity="Uncommon"),
            _card("ROCKET_PUNCH", "Rocket Punch", "Attack", 2, "Deal 13 damage. Whenever you create a Status card, reduce this card's cost.", rarity="Uncommon"),
            _card("TRASH_TO_TREASURE", "Trash to Treasure", "Power", 1, "Whenever you create a Status card, Channel 1 random Orb.", rarity="Rare"),
            _card("ALL_IS_WELL", "All Is Well", "Skill", 1, "Gain 5 Block for each card you created this turn.", rarity="Uncommon"),
            _card("SEEKER_STRIKE", "Seeker Strike", "Attack", 1, "Deal 7 damage. Choose 1 of 3 cards in your Draw Pile to add into your Hand.", rarity="Common"),
            _card("TUTOR", "Tutor", "Skill", 1, "Another player chooses a card in their Draw Pile to add into their Hand.", rarity="Uncommon"),
            _card("BLADE_SYMPHONY", "Blade Symphony", "Skill", 1, "All teammates add 2 Shivs into their Hand.", rarity="Uncommon"),
        ]
        for c in non_creators:
            arch = de.analyze_deck_archetype([c], character="REGENT")
            self.assertEqual(arch["create_enablers"], 0, msg=f"False positive: {c['id']}")
        self.assertEqual(de.analyze_deck_archetype([non_creators[0], non_creators[1]], character="REGENT")["create_payoffs"], 2)

    def test_forge_cards_capped_at_one_creator_total(self):
        f1 = _card("REFINE_BLADE", "Refine Blade", "Skill", 1, "Forge 5.")
        f2 = _card("SUMMON_FORTH", "Summon Forth", "Skill", 1, "Forge 8.")
        arch = de.analyze_deck_archetype([f1, f2], character="REGENT")
        self.assertEqual(arch["create_enablers"], 1)

    def test_ascenders_bane_excluded_from_zero_cost_cards(self):
        ab = _card("ASCENDERS_BANE", "Ascender's Bane", "Curse", 0, "Unplayable. Ethereal. Eternal.", keywords=["Unplayable", "Ethereal", "Eternal"])
        fs = _card("FALLING_STAR", "Falling Star", "Attack", 0, "Deal 7 damage. Apply 1 Weak. Apply 1 Vulnerable.")
        arch = de.analyze_deck_archetype([ab, fs], character="REGENT")
        self.assertEqual(arch["zero_cost_cards"], 1)
        # With ARSENAL no longer a false-positive create_enabler, PALE_BLUE_DOT must stay gated on starter Regent deck.
        ars = _card("ARSENAL", "Arsenal", "Power", 1, "Whenever you create a card, gain 1 Strength.", rarity="Rare")
        boj = _card("BUNDLE_OF_JOY", "Bundle of Joy", "Skill", 1, "Add 3 random Colorless cards into your Hand. Exhaust.", rarity="Rare")
        pbd = _card("PALE_BLUE_DOT", "Pale Blue Dot", "Power", 1, "If you play 5 cards in a turn, draw 1 additional card next turn.", rarity="Uncommon")
        deck_ab = [ab, fs, ars, boj]
        # zero_cost_cards=1 (fs only) + create_enablers=1 (boj only) = 2 < 3
        self.assertEqual(de.evaluate_card(pbd, deck=deck_ab, character="REGENT", player={"floor": 5, "act": 1}), -120.0)

    def test_random_generation_patterns_cover_colorless_and_keep_r23_power_guard(self):
        boj = _card("BUNDLE_OF_JOY", "Bundle of Joy", "Skill", 1, "Add 3 random Colorless cards into your Hand. Exhaust.")
        qua = _card("QUASAR", "Quasar", "Skill", 0, "Choose 1 of 3 random Colorless cards to add into your Hand.")
        man = _card("MANIFEST_AUTHORITY", "Manifest Authority", "Skill", 1, "Gain 7 Block. Add 1 random Upgraded Colorless card into your Hand.")
        jpt = _card("JACKPOT", "Jackpot", "Attack", 3, "Deal 25 damage. Add 3 random Upgraded 0[colorless_energy_icon.png] cards into your Hand.")
        joat = _card("JACK_OF_ALL_TRADES", "Jack of All Trades", "Skill", 0, "Add 1 random Colorless card into your Hand. Exhaust.")
        spec = _card("SPECTRUM_SHIFT", "Spectrum Shift", "Power", 2, "At the start of your turn, add 1 random Colorless card into your Hand.")
        for c in (boj, qua, man, jpt, joat):
            self.assertTrue(ss.sieve_card_text(c, in_combat=True)["creates_random_card"], msg=c["id"])
            self.assertTrue(ss.sieve_card_text(c, in_combat=False)["creates_random_card"], msg=c["id"])
        # Delayed Power must stay False in combat (R23 contract), True out-of-combat.
        self.assertFalse(ss.sieve_card_text(spec, in_combat=True)["creates_random_card"])
        self.assertTrue(ss.sieve_card_text(spec, in_combat=False)["creates_random_card"])


if __name__ == "__main__":
    unittest.main()

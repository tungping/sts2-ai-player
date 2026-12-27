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
            _card("CRASH_LANDING", "Crash Landing", "Attack", 1, "Deal 21 damage to ALL enemies. Fill your Hand with Debris.", rarity="Rare"),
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
            _card("SEEKER_STRIKE", "Seeker Strike", "Attack", 1, "Deal 7 damage. Choose 1 of 3 cards in your Draw Pile to add into your Hand.", rarity="Uncommon"),
            _card("TUTOR", "Tutor", "Skill", 1, "Another player chooses a card in their Draw Pile to add into their Hand.", rarity="Rare"),
            _card("BLADE_SYMPHONY", "Blade Symphony", "Skill", 1, "All teammates add 2 Shivs into their Hand.", rarity="Uncommon"),
        ]
        for c in non_creators:
            arch = de.analyze_deck_archetype([c], character="REGENT")
            self.assertEqual(arch["create_enablers"], 0, msg=f"False positive: {c['id']}")
        self.assertEqual(de.analyze_deck_archetype([non_creators[0], non_creators[1]], character="REGENT")["create_payoffs"], 2)

    def test_forge_cards_capped_at_one_creator_total(self):
        f1 = _card("REFINE_BLADE", "Refine Blade", "Skill", 1, "Forge 8. Next turn, gain [regent_energy_icon.png].")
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
        # Non-creation "random" cards must NEVER trigger creates_random_card.
        non_gen = [
            _card("DRAIN_POWER", "Drain Power", "Attack", 1, "Deal 10 damage. Upgrade 2 random cards in your Discard Pile."),
            _card("BEAT_DOWN", "Beat Down", "Skill", 3, "Play 3 random Attacks from your Discard Pile."),
            _card("CATASTROPHE", "Catastrophe", "Skill", 2, "Play 2 random cards from your Draw Pile."),
            _card("THRASH", "Thrash", "Attack", 1, "Deal 4 damage twice. Exhaust a random Attack in your Hand and add its damage to this card."),
            _card("UPROAR", "Uproar", "Attack", 2, "Deal 6 damage twice. Play a random Attack from your Draw Pile."),
            _card("HIDDEN_GEM", "Hidden Gem", "Skill", 1, "A random card without Replay in your Draw Pile gains Replay 2."),
        ]
        for c in non_gen:
            self.assertFalse(ss.sieve_card_text(c, in_combat=True)["creates_random_card"], msg=f"FP in combat: {c['id']}")
            self.assertFalse(ss.sieve_card_text(c, in_combat=False)["creates_random_card"], msg=f"FP OOC: {c['id']}")

    def test_unplayable_bloat_creators_excluded_from_panache_gate(self):
        sad1 = _card("JEST", "Jest", "Skill", 1, "Add 1 Sadness into your Hand.")
        sad2 = _card("SORROWFUL_STRIKE", "Sorrowful Strike", "Attack", 1, "Deal 10 damage. Add 1 Sadness into your Hand.")
        sad3 = _card("VITRIOL", "Vitriol", "Skill", 1, "Add 2 Sadness into your Hand.")
        pan = _card("PANACHE", "Panache", "Power", 0, "Every time you play 5 cards in a single turn, deal 10 damage to ALL enemies.", rarity="Uncommon")
        arch = de.analyze_deck_archetype([sad1, sad2, sad3], character="FOOL")
        self.assertEqual(arch["create_enablers"], 3)
        self.assertEqual(arch["playable_create_enablers"], 0)
        self.assertEqual(de.evaluate_card(pan, deck=[sad1, sad2, sad3], character="FOOL", player={"floor": 5, "act": 1}), -120.0)

    def test_wave_b_weighted_create_triggers_and_reverse_payoff_synergy(self):
        boj = _card("BUNDLE_OF_JOY", "Bundle of Joy", "Skill", 1, "Add 3 random Colorless cards into your Hand. Exhaust.", rarity="Rare")
        spec = _card("SPECTRUM_SHIFT", "Spectrum Shift", "Power", 2, "At the start of your turn, add 1 random Colorless card into your Hand.", rarity="Uncommon")
        ma = _card("MANIFEST_AUTHORITY", "Manifest Authority", "Skill", 1, "Gain 7 Block. Add 1 random Colorless card into your Hand.", rarity="Uncommon")
        ars = _card("ARSENAL", "Arsenal", "Power", 1, "Whenever you create a card, gain 1 Strength.", rarity="Rare")
        pbd = _card("PALE_BLUE_DOT", "Pale Blue Dot", "Power", 1, "If you play 5 cards in a turn, draw 1 additional card next turn.", rarity="Uncommon")
        larg = _card("LARGESSE", "Largesse", "Skill", 0, "Another player adds 1 random Colorless card to their Hand.", rarity="Uncommon")

        # Multi-trigger creator unlocks ARSENAL/PILLAR_OF_CREATION/SUPERMASSIVE via create_triggers >= 2,
        # while keeping create_enablers=1 so AfterCardPlayed-based PALE_BLUE_DOT stays gated.
        arch_boj = de.analyze_deck_archetype([boj], character="REGENT")
        self.assertEqual(arch_boj["create_enablers"], 1)
        self.assertEqual(arch_boj["create_triggers"], 3)
        self.assertGreater(de.evaluate_card(ars, deck=[boj], character="REGENT", player={"floor": 5, "act": 1}), 0.0)
        self.assertEqual(de.evaluate_card(pbd, deck=[boj], character="REGENT", player={"floor": 5, "act": 1}), -120.0)

        arch_ss = de.analyze_deck_archetype([spec], character="REGENT")
        self.assertEqual(arch_ss["create_triggers"], 2)
        self.assertGreater(de.evaluate_card(ars, deck=[spec], character="REGENT", player={"floor": 5, "act": 1}), 0.0)

        # Single-trigger creator still keeps ARSENAL gated.
        arch_ma = de.analyze_deck_archetype([ma], character="REGENT")
        self.assertEqual(arch_ma["create_triggers"], 1)
        self.assertEqual(de.evaluate_card(ars, deck=[ma], character="REGENT", player={"floor": 5, "act": 1}), -150.0)

        # Reverse synergy: holding ARSENAL boosts true solo creators by IL trigger weight (capped at +28).
        d_base = [_card("DEFEND_REGENT", "Defend", "Skill", 1, "Gain 5 Block.")]
        base_ma = de.evaluate_card(ma, deck=d_base, character="REGENT", player={"floor": 5, "act": 1})
        ars_ma = de.evaluate_card(ma, deck=d_base + [ars], character="REGENT", player={"floor": 5, "act": 1})
        self.assertAlmostEqual(ars_ma - base_ma, 10.0, delta=0.1)

        base_boj = de.evaluate_card(boj, deck=d_base, character="REGENT", player={"floor": 5, "act": 1})
        ars_boj = de.evaluate_card(boj, deck=d_base + [ars], character="REGENT", player={"floor": 5, "act": 1})
        self.assertAlmostEqual(ars_boj - base_boj, 28.0, delta=0.1)

        # Co-op LARGESSE is excluded from solo create_enablers and reverse synergy.
        self.assertEqual(de.analyze_deck_archetype([larg], character="REGENT")["create_enablers"], 0)
        base_larg = de.evaluate_card(larg, deck=d_base, character="REGENT", player={"floor": 5, "act": 1})
        ars_larg = de.evaluate_card(larg, deck=d_base + [ars], character="REGENT", player={"floor": 5, "act": 1})
        self.assertAlmostEqual(ars_larg - base_larg, 0.0, delta=0.1)


if __name__ == "__main__":
    unittest.main()

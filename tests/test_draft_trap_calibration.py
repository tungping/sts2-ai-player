import unittest

from sts2_auto.core import draft_engine as de


class TestDraftTrapCalibration(unittest.TestCase):
    def setUp(self):
        self._old_act = de.run_history.get("act")
        self._old_floor = de.run_history.get("floor")
        de.run_history["act"] = 1
        de.run_history["floor"] = 5

    def tearDown(self):
        de.run_history["act"] = self._old_act
        de.run_history["floor"] = self._old_floor

    def _starter(self, char):
        if char == "SILENT":
            return (
                [{"id": "STRIKE_SILENT", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."}] * 5
                + [{"id": "DEFEND_SILENT", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block."}] * 5
                + [
                    {"id": "NEUTRALIZE", "name": "Neutralize", "type": "Attack", "cost": "0", "description": "Deal 3 damage. Apply 1 Weak."},
                    {"id": "SURVIVOR", "name": "Survivor", "type": "Skill", "cost": "1", "description": "Gain 8 Block. Discard 1 card."},
                ]
            )
        if char == "DEFECT":
            return (
                [{"id": "STRIKE_DEFECT", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."}] * 4
                + [{"id": "DEFEND_DEFECT", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block."}] * 4
                + [
                    {"id": "ZAP", "name": "Zap", "type": "Skill", "cost": "1", "description": "Channel 1 Lightning."},
                    {"id": "DUALCAST", "name": "Dualcast", "type": "Skill", "cost": "1", "description": "Evoke your rightmost Orb twice."},
                ]
            )
        if char == "IRONCLAD":
            return (
                [{"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."}] * 5
                + [{"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block."}] * 4
                + [{"id": "BASH", "name": "Bash", "type": "Attack", "cost": "2", "description": "Deal 8 damage. Apply 2 Vulnerable."}]
            )
        if char == "REGENT":
            return (
                [{"id": "STRIKE_REGENT", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."}] * 4
                + [{"id": "DEFEND_REGENT", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block."}] * 4
                + [
                    {"id": "FALLING_STAR", "name": "Falling Star", "type": "Attack", "cost": "0", "star_cost": "2", "description": "Deal 7 damage. Apply 1 Weak. Apply 1 Vulnerable."},
                    {"id": "VENERATE", "name": "Venerate", "type": "Skill", "cost": "1", "description": "Gain [star_icon.png][star_icon.png]."},
                ]
            )
        if char == "NECROBINDER":
            return (
                [{"id": "STRIKE_NECROBINDER", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."}] * 4
                + [{"id": "DEFEND_NECROBINDER", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block."}] * 4
                + [
                    {"id": "BODYGUARD", "name": "Bodyguard", "type": "Skill", "cost": "1", "description": "Summon 5."},
                    {"id": "UNLEASH", "name": "Unleash", "type": "Attack", "cost": "1", "description": "Osty deals 6 damage plus Osty's current HP."},
                ]
            )
        raise ValueError(char)

    def test_up_my_sleeve_below_blade_dance(self):
        deck = self._starter("SILENT")
        ums = {"id": "UP_MY_SLEEVE", "name": "Up My Sleeve", "type": "Skill", "rarity": "Uncommon", "cost": "2", "description": "Add 3 Shivs into your Hand. Reduce this card's cost by 1."}
        bd = {"id": "BLADE_DANCE", "name": "Blade Dance", "type": "Skill", "rarity": "Common", "cost": "1", "description": "Add 3 Shivs into your Hand. Exhaust."}
        self.assertLess(
            de.evaluate_card(ums, deck=deck, character="SILENT", relics=[]),
            de.evaluate_card(bd, deck=deck, character="SILENT", relics=[]),
        )

    def test_dagger_throw_and_glimmer_net_draw_adjusted(self):
        s_deck = self._starter("SILENT")
        dt = {"id": "DAGGER_THROW", "name": "Dagger Throw", "type": "Attack", "rarity": "Common", "cost": "1", "description": "Deal 9 damage. Draw 1 card. Discard 1 card."}
        self.assertLess(de.evaluate_card(dt, deck=s_deck, character="SILENT", relics=[]), 90.0)

        r_deck = self._starter("REGENT")
        gl = {"id": "GLIMMER", "name": "Glimmer", "type": "Skill", "rarity": "Uncommon", "cost": "1", "description": "Draw 3 cards. Put 1 card from your Hand on top of your Draw Pile."}
        self.assertLess(de.evaluate_card(gl, deck=r_deck, character="REGENT", relics=[]), 73.0)

    def test_scrape_requires_zero_cost_density_not_flat_count(self):
        scrape = {"id": "SCRAPE", "name": "Scrape", "type": "Attack", "rarity": "Uncommon", "cost": "1", "description": "Deal 7 damage. Draw 4 cards. Discard all cards drawn this way that do not cost 0 [defect_energy_icon.png]."}
        zero_card = {"id": "BEAM_CELL", "name": "Beam Cell", "type": "Attack", "cost": "0", "description": "Deal 3 damage. Apply 1 Vulnerable."}
        filler = {"id": "BALL_LIGHTNING", "name": "Ball Lightning", "type": "Attack", "cost": "1", "description": "Deal 7 damage. Channel 1 Lightning."}
        diluted = self._starter("DEFECT") + [zero_card] * 3 + [filler] * 5  # 3/18 = 16.7%
        dense = self._starter("DEFECT") + [zero_card] * 4  # 4/14 = 28.6%
        sc_dil = de.evaluate_card(scrape, deck=diluted, character="DEFECT", relics=[])
        sc_den = de.evaluate_card(scrape, deck=dense, character="DEFECT", relics=[])
        self.assertGreater(sc_den, sc_dil + 30.0)

    def test_chill_and_lightning_rod_conditional_orb_clauses_scored(self):
        deck = self._starter("DEFECT")
        chill = {"id": "CHILL", "name": "Chill", "type": "Skill", "rarity": "Uncommon", "cost": "0", "description": "Channel 1 Frost for each enemy. Exhaust."}
        lrod = {"id": "LIGHTNING_ROD", "name": "Lightning Rod", "type": "Skill", "rarity": "Common", "cost": "1", "description": "Gain 4 Block. At the start of the next 2 turns, Channel 1 Lightning."}
        self.assertGreater(de.evaluate_card(chill, deck=deck, character="DEFECT", relics=[]), 70.0)
        self.assertGreater(de.evaluate_card(lrod, deck=deck, character="DEFECT", relics=[]), 64.0)

    def test_hidden_cache_and_convergence_gated_by_star_spenders(self):
        hc = {"id": "HIDDEN_CACHE", "name": "Hidden Cache", "type": "Skill", "rarity": "Common", "cost": "1", "description": "Gain [star_icon.png]. Next turn, gain [star_icon.png][star_icon.png][star_icon.png]."}
        conv = {"id": "CONVERGENCE", "name": "Convergence", "type": "Skill", "rarity": "Uncommon", "cost": "1", "description": "Next turn, gain [regent_energy_icon.png] and [star_icon.png]. Retain your Hand this turn."}
        starter = self._starter("REGENT")
        with_spender = starter + [{"id": "GUIDING_STAR", "name": "Guiding Star", "type": "Attack", "cost": "1", "star_cost": "2", "description": "Deal 12 damage. Next turn, draw 2 cards."}]
        self.assertLess(de.evaluate_card(hc, deck=starter, character="REGENT", relics=[]), 78.0)
        self.assertGreater(de.evaluate_card(hc, deck=with_spender, character="REGENT", relics=[]), 95.0)
        self.assertLess(de.evaluate_card(conv, deck=starter, character="REGENT", relics=[]), 85.0)
        self.assertGreater(de.evaluate_card(conv, deck=with_spender, character="REGENT", relics=[]), 100.0)

    def test_snap_below_high_value_osty_attacks_and_taunt_not_penalized(self):
        n_deck = self._starter("NECROBINDER")
        snap = {"id": "SNAP", "name": "Snap", "type": "Attack", "rarity": "Common", "cost": "1", "description": "Osty deals 7 damage. Add Retain to a card in your Hand."}
        poke = {"id": "POKE", "name": "Poke", "type": "Attack", "rarity": "Common", "cost": "0", "description": "Osty deals 6 damage."}
        self.assertLess(
            de.evaluate_card(snap, deck=n_deck, character="NECROBINDER", relics=[]),
            de.evaluate_card(poke, deck=n_deck, character="NECROBINDER", relics=[]),
        )

        i_deck = self._starter("IRONCLAD")
        taunt = {"id": "TAUNT", "name": "Taunt", "type": "Skill", "rarity": "Common", "cost": "1", "description": "Gain 6 Block. Apply 1 Vulnerable."}
        self.assertGreaterEqual(de.evaluate_card(taunt, deck=i_deck, character="IRONCLAD", relics=[]), 58.0)


if __name__ == "__main__":
    unittest.main()

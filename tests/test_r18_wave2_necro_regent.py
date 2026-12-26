import unittest

from sts2_auto.core import combat_engine as ce
from sts2_auto.core import draft_engine as de
from sts2_auto.state import reset_run_history, run_history


def _card(cid, desc="", ctype="Attack", cost=1, star_cost=None, rarity="Common", is_upgraded=False):
    c = {
        "id": cid,
        "name": cid.replace("_", " ").title() + ("+" if is_upgraded else ""),
        "type": ctype,
        "cost": cost,
        "rarity": rarity,
        "description": desc,
        "is_upgraded": is_upgraded,
    }
    if star_cost is not None:
        c["star_cost"] = star_cost
    return c


class TestR18Wave2NecroRegent(unittest.TestCase):
    def setUp(self):
        reset_run_history()
        run_history["act"] = 1
        run_history["floor"] = 3

    def test_necro_starter_no_longer_overstacks_osty_synergy(self):
        starter = (
            [_card("STRIKE_NECROBINDER", "Deal 6 damage.")] * 4
            + [_card("DEFEND_NECROBINDER", "Gain 5 Block.", ctype="Skill")] * 4
            + [
                _card("BODYGUARD", "Summon 5.", ctype="Skill"),
                _card("UNLEASH", "Osty deals 6 damage. Deals additional damage equal to Osty's current HP."),
            ]
        )
        one_oatk = starter + [_card("POKE", "Osty deals 6 damage.", cost=0)]
        invested = one_oatk + [_card("AFTERLIFE", "Summon 6. Exhaust.", ctype="Skill")]
        sic_em = _card("SIC_EM", "Osty deals 5 damage. Whenever Osty hits this enemy this turn, Summon 3.", rarity="Uncommon")
        spur = _card("SPUR", "Retain. Summon 3. Osty heals 5 HP.", ctype="Skill", rarity="Uncommon")
        self.assertLess(de.evaluate_card(sic_em, starter, "NECROBINDER", []), 90.0)
        self.assertLess(de.evaluate_card(spur, starter, "NECROBINDER", []), 80.0)
        self.assertGreater(
            de.evaluate_card(sic_em, invested, "NECROBINDER", []),
            de.evaluate_card(sic_em, one_oatk, "NECROBINDER", []),
        )

    def test_regent_shining_beats_solar_and_patter_particle_wall_fixed(self):
        starter = (
            [_card("STRIKE_REGENT", "Deal 6 damage.")] * 4
            + [_card("DEFEND_REGENT", "Gain 5 Block.", ctype="Skill")] * 4
            + [
                _card("FALLING_STAR", "Deal 8 damage. Apply 1 Weak. Apply 1 Vulnerable.", cost=0, star_cost=2),
                _card("VENERATE", "Gain [star_icon.png][star_icon.png].", ctype="Skill"),
            ]
        )
        solar = _card("SOLAR_STRIKE", "Deal 9 damage. Gain [star_icon.png].")
        shining = _card("SHINING_STRIKE", "Deal 8 damage. Gain [star_icon.png][star_icon.png]. Put this card on top of your Draw Pile.", rarity="Uncommon")
        self.assertGreater(
            de.evaluate_card(shining, starter, "REGENT", []),
            de.evaluate_card(solar, starter, "REGENT", []),
        )
        self.assertLess(de.evaluate_card(solar, starter, "REGENT", []), 110.0)

        patter = _card("PATTER", "Gain 8 Block. Gain 2 Vigor.", ctype="Skill")
        self.assertGreaterEqual(de.evaluate_card(patter, starter, "REGENT", []), 60.0)

        pwall = _card("PARTICLE_WALL", "Gain 9 Block. Return this card to your Hand.", ctype="Skill", cost=0, star_cost=2, rarity="Uncommon")
        self.assertGreaterEqual(de.evaluate_card(pwall, starter, "REGENT", []), 62.0)

    def test_regent_combat_fallbacks_upgraded_sovereign_solar_alignment(self):
        conq = _card("CONQUEROR", "Forge 3. Sovereign Blade deals double damage to the enemy this turn.", ctype="Skill", cost=1)
        sf = _card("SUMMON_FORTH", "Forge 5. Put Sovereign Blade into your Hand.", ctype="Skill", cost=1)
        sb_upg = _card("SOVEREIGN_BLADE", "Retain. Deal 10 damage.", cost=1, is_upgraded=True)
        sb_base = _card("SOVEREIGN_BLADE", "Retain. Deal 10 damage.", cost=2, is_upgraded=False)
        self.assertTrue(ce.is_scaling_or_engine_skill(conq, hand=[conq, sb_upg], energy=2))
        self.assertFalse(ce.is_scaling_or_engine_skill(conq, hand=[conq, sb_base], energy=2))
        self.assertTrue(ce.is_scaling_or_engine_skill(sf, hand=[sf, sb_upg], energy=2))
        self.assertFalse(ce.is_scaling_or_engine_skill(sf, hand=[sf, sb_base], energy=2))

        self.assertEqual(ce._estimate_card_instant_star_gain(_card("SOLAR_STRIKE", "", is_upgraded=False)), 1)
        self.assertEqual(ce._estimate_card_instant_star_gain(_card("SOLAR_STRIKE", "", is_upgraded=True)), 2)


if __name__ == "__main__":
    unittest.main()

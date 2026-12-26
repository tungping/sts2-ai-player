import unittest

from sts2_auto.core import draft_engine as de
from sts2_auto.core.semantic_sieve import sieve_card_text
from sts2_auto.state import init_tracked_deck, reset_run_history, run_history


def _card(cid, desc="", ctype="Attack", cost=1, rarity="Common", is_upgraded=False):
    return {
        "id": cid,
        "name": cid.replace("_", " ").title() + ("+" if is_upgraded else ""),
        "type": ctype,
        "cost": cost,
        "rarity": rarity,
        "description": desc,
        "is_upgraded": is_upgraded,
    }


class TestR18Wave3DefectIcSilent(unittest.TestCase):
    def setUp(self):
        reset_run_history()
        run_history["act"] = 1
        run_history["floor"] = 3

    def test_evoke_sieve_and_draft_consumption(self):
        init_tracked_deck("Defect")
        dualcast = next(c for c in run_history["tracked_deck"] if c["id"] == "DUALCAST")
        self.assertIn("rightmost", dualcast["description"].lower())

        shatter = _card("SHATTER", "Deal 7 damage to ALL enemies. Evoke all of your Orbs twice. Exhaust.", cost=1, rarity="Rare")
        sa = sieve_card_text(shatter, in_combat=False)["atomic"]
        self.assertTrue(sa["evoke_all"])
        self.assertEqual(sa["evoke_count"], 2)

        quad = _card("QUADCAST", "Evoke your rightmost Orb 4 times.", ctype="Skill", cost=1, rarity="Ancient")
        qa = sieve_card_text(quad, in_combat=False)["atomic"]
        self.assertEqual(qa["evoke_count"], 4)

        d_start = run_history["tracked_deck"]
        self.assertGreater(de.evaluate_card(quad, d_start, "DEFECT", []), 70.0)

        cap = _card("CAPACITOR", "Gain 2 Orb Slots.", ctype="Power", cost=1, rarity="Uncommon")
        d_orb = d_start + [_card("BALL_LIGHTNING", "Deal 7 damage. Channel 1 Lightning.")]
        self.assertGreater(
            de.evaluate_card(cap, d_orb, "DEFECT", []),
            de.evaluate_card(cap, d_start, "DEFECT", []) + 15.0,
        )

        mc_base = _card("MULTI_CAST", "Evoke your rightmost Orb X times.", ctype="Skill", cost="X", rarity="Rare")
        mc_upg = _card("MULTI_CAST", "Evoke your rightmost Orb X+1 times.", ctype="Skill", cost="X", rarity="Rare", is_upgraded=True)
        self.assertGreater(de.evaluate_card(mc_upg, d_start, "DEFECT", []), de.evaluate_card(mc_base, d_start, "DEFECT", []))

    def test_defect_orbs_and_signal_boost_gating(self):
        d_start = [_card("STRIKE_DEFECT")] * 4 + [_card("DEFEND_DEFECT", ctype="Skill")] * 4 + [
            _card("ZAP", "Channel 1 Lightning.", ctype="Skill"),
            _card("DUALCAST", "Evoke your rightmost Orb twice.", ctype="Skill"),
        ]
        sig = _card("SIGNAL_BOOST", "The next Power you play is played an extra time. Exhaust.", ctype="Skill", rarity="Uncommon")
        d_pow = d_start + [
            _card("DEFRAGMENT", "Gain 1 Focus.", ctype="Power", rarity="Uncommon"),
            _card("CAPACITOR", "Gain 2 Orb Slots.", ctype="Power", rarity="Uncommon"),
        ]
        self.assertGreater(de.evaluate_card(sig, d_pow, "DEFECT", []), de.evaluate_card(sig, d_start, "DEFECT", []) + 15.0)

    def test_expect_a_fight_starter_gate_and_noxious_fumes_scaling(self):
        ic_start = [_card("STRIKE_IRONCLAD", "Deal 6 damage.")] * 5 + [
            _card("DEFEND_IRONCLAD", "Gain 5 Block.", ctype="Skill")
        ] * 4 + [_card("BASH", "Deal 8 damage. Apply 2 Vulnerable.", cost=2)]
        ic_7atk = ic_start + [_card("POMMEL_STRIKE", "Deal 9 damage. Draw 1 card.")]
        eaf = _card("EXPECT_A_FIGHT", "Gain 15 Block. Attacks in your Hand cost 1 less [ironclad_energy_icon.png] until played.", ctype="Skill", cost=3, rarity="Uncommon")
        self.assertLess(de.evaluate_card(eaf, ic_start, "IRONCLAD", []), 55.0)
        self.assertGreater(de.evaluate_card(eaf, ic_7atk, "IRONCLAD", []), de.evaluate_card(eaf, ic_start, "IRONCLAD", []) + 20.0)

        si_start = [_card("STRIKE_SILENT", "Deal 6 damage.")] * 5 + [
            _card("DEFEND_SILENT", "Gain 5 Block.", ctype="Skill")
        ] * 5 + [
            _card("NEUTRALIZE", "Deal 3 damage. Apply 1 Weak.", cost=0),
            _card("SURVIVOR", "Gain 8 Block. Discard 1 card.", ctype="Skill"),
        ]
        fumes = _card("NOXIOUS_FUMES", "At the start of your turn, apply 2 Poison to ALL enemies.", ctype="Power", cost=1, rarity="Uncommon")
        self.assertGreater(de.evaluate_card(fumes, si_start, "SILENT", []), 75.0)


if __name__ == "__main__":
    unittest.main()

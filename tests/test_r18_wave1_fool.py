import unittest

from sts2_auto.config import is_status_or_curse_id
from sts2_auto.core.combat_engine import (
    _ARROW_SHOT_CARD_IDS,
    _card_aim_multiplier,
    _estimate_stretch_gain,
    estimate_card_damage,
)
from sts2_auto.core.draft_engine import evaluate_card
from sts2_auto.core.semantic_sieve import sieve_card_text
from sts2_auto.state import init_tracked_deck, reset_run_history, run_history


def _card(cid, desc="", ctype="Attack", cost=1, rarity="Common", is_upgraded=False):
    return {
        "id": cid,
        "name": cid.replace("_", " ").title(),
        "type": ctype,
        "cost": cost,
        "rarity": rarity,
        "description": desc,
        "is_upgraded": is_upgraded,
    }


class TestR18Wave1Fool(unittest.TestCase):
    def setUp(self):
        reset_run_history()
        run_history["character"] = "FOOL"
        run_history["act"] = 1
        run_history["floor"] = 3

    def test_starter_deck_has_10_cards_and_sadness_is_status(self):
        init_tracked_deck("The Fool")
        ids = [c["id"] for c in run_history["tracked_deck"]]
        self.assertEqual(len(ids), 10)
        self.assertEqual(ids.count("STRIKE_FOOL"), 5)
        self.assertEqual(ids.count("DEFEND_FOOL"), 4)
        self.assertEqual(ids.count("FOOLISH_SHOT"), 1)
        self.assertTrue(is_status_or_curse_id("SADNESS"))

    def test_heavy_shot_aim_multiplier_and_repeat_shot_id(self):
        hs_base = _card("HEAVY_SHOT", "Shoot an Arrow to deal 16 damage. Aim affects this card 3 times.", cost=2)
        hs_upg = _card("HEAVY_SHOT", "Shoot an Arrow to deal 17 damage. Aim affects this card 4 times.", cost=2, is_upgraded=True)
        hs_stub = _card("HEAVY_SHOT", "", cost=2)
        hs_stub_upg = _card("HEAVY_SHOT", "", cost=2, is_upgraded=True)
        self.assertEqual(_card_aim_multiplier(hs_base), 3)
        self.assertEqual(_card_aim_multiplier(hs_upg), 4)
        self.assertEqual(_card_aim_multiplier(hs_stub), 3)
        self.assertEqual(_card_aim_multiplier(hs_stub_upg), 4)
        self.assertIn("REPEAT_SHOT", _ARROW_SHOT_CARD_IDS)

        # Aim=6 consumed by prior Shot subtracts 3*6=18 (base) rather than 2*6=12
        player = {"hp": 70, "max_hp": 77, "arrows": 2, "statuses": [{"id": "AIM", "amount": 6}]}
        enemy = {"id": "E", "hp": 100, "max_hp": 100, "statuses": []}
        hs_live = _card("HEAVY_SHOT", "Shoot an Arrow to deal 34 damage. Aim affects this card 3 times.", cost=2)
        dmg_fresh = estimate_card_damage(hs_live, player=player, enemy=enemy, aim_consumed=False)
        dmg_spent = estimate_card_damage(hs_live, player=player, enemy=enemy, aim_consumed=True)
        self.assertEqual(dmg_fresh - dmg_spent, 18)

    def test_bounce_and_cho_ki_stretch_fallback_and_sieve(self):
        self.assertEqual(_estimate_stretch_gain(_card("BOUNCE", "Gain Stretch.", ctype="Skill")), 8)
        self.assertEqual(_estimate_stretch_gain(_card("BOUNCE", "Gain Stretch.", ctype="Skill", is_upgraded=True)), 11)
        self.assertEqual(_estimate_stretch_gain(_card("CHO_KI", "Gain 8 Block. Regain any spent Stretch.", ctype="Skill")), 0)

        b = _card("BOUNCE", "Gain 8 Stretch. At the start of your next turn, return this to your Hand.", ctype="Skill", cost=1)
        self.assertTrue(sieve_card_text(b, in_combat=True)["atomic"]["bounce_return"])

        hob = _card("HOBBLING_SHOT", "Shoot an Arrow to deal 12 damage and apply 1 Weak and Vulnerable.", cost=1)
        ha = sieve_card_text(hob, in_combat=False)["atomic"]
        self.assertEqual(ha["weak"], 1)
        self.assertEqual(ha["vulnerable"], 1)

        cl = _card("CHO_LIMBS", "Gain 5 Block twice. Costs 2 less [fool_energy_icon.png] if you have a “Wah” or “Ki” Melody.", ctype="Skill", cost=2)
        self.assertEqual(sieve_card_text(cl, in_combat=False)["atomic"]["block"], 10)

    def test_draft_stretch_melody_arrow_saturation_and_sadness(self):
        starter = [_card("STRIKE_FOOL")] * 5 + [_card("DEFEND_FOOL", ctype="Skill")] * 4 + [
            _card("FOOLISH_SHOT", "Shoot an Arrow to deal 15 damage.")
        ]
        two_shot = starter + [_card("TWIN_SHOT", "Shoot an Arrow to deal 8 damage twice.")]
        three_shot = two_shot + [_card("QUICK_SHOT", "Shoot an Arrow to deal 10 damage.", cost=0)]
        rain = _card("RAIN_SHOT", "Shoot an Arrow to deal 12 damage. Damage ALL other enemies equal to the damage dealt.")
        self.assertGreater(evaluate_card(rain, starter, "FOOL", []), evaluate_card(rain, two_shot, "FOOL", []))
        self.assertGreater(evaluate_card(rain, two_shot, "FOOL", []), evaluate_card(rain, three_shot, "FOOL", []))

        blossom = _card("BLOSSOM_SHOT", "Shoot an Arrow to deal 14 damage and gain Stretch equal to the damage dealt.", cost=2, rarity="Uncommon")
        self.assertGreater(evaluate_card(blossom, starter, "FOOL", []), 85.0)

        deep_stretch = _card("DEEP_STRETCH", "Gain 7 Stretch. Draw 1 card.", ctype="Skill", cost=1)
        self.assertGreater(evaluate_card(deep_stretch, starter, "FOOL", []), 62.0)

        mel_deck = starter + [_card("WAH_TOUCH", "Deal 6 damage. Apply 1 Vulnerable."), _card("CHO_READY", "Gain 7 Block. Gain 3 Aim.", ctype="Skill")]
        rhythm = _card("RHYTHM_STRIKE", "Deal 4 damage. Hits an additional time for each Melody you have.", cost=0, rarity="Uncommon")
        self.assertGreater(evaluate_card(rhythm, mel_deck, "FOOL", []), evaluate_card(rhythm, starter, "FOOL", []) + 2.0)

        hs = _card("HARMONIC_SHIELD", "Gain 5 Block. Gain Block an additional time for each Melody you have.", ctype="Skill", cost=1, rarity="Uncommon")
        self.assertGreater(evaluate_card(hs, mel_deck, "FOOL", []), evaluate_card(hs, starter, "FOOL", []) + 20.0)

        # Sadness penalty is waived when deck holds a Sadness payoff
        payoff_deck = starter + [_card("ALL_IS_WELL", "Whenever you create a Sadness, gain 4 Block.", ctype="Power", rarity="Uncommon")]
        rummage = _card("RUMMAGE", "Draw 3 cards. Add a Sadness into your Hand.", ctype="Skill", cost=1, rarity="Uncommon")
        self.assertGreater(evaluate_card(rummage, payoff_deck, "FOOL", []), evaluate_card(rummage, starter, "FOOL", []))


if __name__ == "__main__":
    unittest.main()

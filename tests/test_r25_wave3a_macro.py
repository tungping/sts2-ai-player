"""Regression tests for R25 Wave 3A: ASCENDERS_BANE removal/smith, skip_veto clamping, Vakuu relic swap, and shop pricing/SOZU."""

import unittest

from sts2_auto.core import advantage_head as ah
from sts2_auto.core import event_engine as ee
from sts2_auto.core import risk_gate as rg
from sts2_auto.core import route_shop_engine as rse
from sts2_auto.core import synergy_head as sh


class _DummyRiskModel:
    build_id = "v0.115.0"
    character = "IRONCLAD"
    def evaluate_upcoming_pool(self, *, deck, **kwargs):
        # Penalize decks containing Strike more than Bane so we can confirm Bane is skipped, not picked.
        has_ab = any(str(c.get("id", "")).upper() == "ASCENDERS_BANE" for c in deck)
        p90 = 10.0 if has_ab else 5.0
        return {"weighted_p50_loss": p90, "weighted_p90_loss": p90, "worst_rem_hp_p90": 70.0 - p90, "max_lethal_prob": 0.1, "veto": False, "veto_reason": ""}

    def predict_combat_risk(self, *, deck, **kwargs):
        upgraded_names = [c.get("id") for c in deck if c.get("is_upgraded")]
        return {"rem_hp_p90": 40.0 + 5.0 * len(upgraded_names), "lethal_prob": 0.1, "upgraded": upgraded_names}


class _DummySynModel:
    upside_scale = 1.0
    def evaluate_card_candidates_upside(self, *, candidate_cards, **kwargs):
        return {
            "available": True,
            "candidates": [{"delta_upside_score": 1.0, "delta_upside_p80": 2.0, "delta_next_act_prob": 0.05} for _ in candidate_cards],
        }


class _DummyAdvModel:
    adv_scale = 5.0
    def evaluate_card_candidates_advantage(self, *, candidate_cards, **kwargs):
        return {
            "available": True,
            "candidates": [{"delta_adv": 1.0, "adv": 1.0, "skip_adv": 0.0} for _ in candidate_cards],
        }


class TestR25Wave3AMacro(unittest.TestCase):
    def test_p1_04_ascenders_bane_excluded_from_removal_and_smith(self):
        deck = [
            {"id": "ASCENDERS_BANE", "name": "Ascender's Bane", "type": "Curse", "description": "Unplayable. Ethereal. Eternal.", "is_upgraded": False, "is_upgradable": False},
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "description": "Deal 6 damage.", "is_upgraded": False},
            {"id": "BASH", "name": "Bash", "type": "Attack", "description": "Deal 8 damage. Apply 2 Vulnerable.", "is_upgraded": False},
        ] + [{"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "description": "Gain 5 Block.", "is_upgraded": False}] * 4
        # Verify smith picks BASH, never ASCENDERS_BANE
        res = rg.evaluate_rest_vs_smith(_DummyRiskModel(), deck=deck, hp=40, max_hp=80)
        self.assertEqual(res["smith_sample_card"], "Bash")

        # Verify evaluate_removal_candidates skips ASCENDERS_BANE
        rm_res = rg.RiskGateModel.evaluate_removal_candidates(_DummyRiskModel(), base_deck=deck, removal_price=75)
        rm_ids = [c.get("id") for c in rm_res.get("candidates", [])]
        self.assertNotIn("ASCENDERS_BANE", rm_ids)
        self.assertIn("STRIKE_IRONCLAD", rm_ids)

    def test_p1_01_veto_clamp_stays_conservative_even_when_skip_vetoed(self):
        # Confirmed via R25 bisect: un-clamping R6 synergy_head when SKIP is vetoed caused Defect -0.870 (11W/21L).
        cards = [{"id": "IMPERVIOUS", "name": "Impervious", "type": "Skill", "index": 0}]
        rg_vetoed = {0: {"veto": True, "delta_p90_loss": -1.0, "delta_lethal_prob": -0.02}}
        s_v = sh.score_card_reward_upside_adjustment(_DummySynModel(), base_deck=[], candidate_cards=cards, rg_adjustments=rg_vetoed)
        a_v = ah.score_card_reward_advantage_adjustment(_DummyAdvModel(), base_deck=[], candidate_cards=cards, rg_adjustments=rg_vetoed)
        self.assertEqual(s_v[0]["bonus"], 0.0)
        self.assertEqual(a_v[0]["bonus"], 0.0)

    def test_p1_08_vakuu_distinguished_cape_and_sere_talon_unswapped(self):
        cape = {"relic_name": "DISTINGUISHED_CAPE", "title": "Distinguished Cape"}
        talon = {"relic_name": "SERE_TALON", "title": "Sere Talon"}
        low_hp_player = {"max_hp": 42, "hp": 30}
        high_hp_player = {"max_hp": 70, "hp": 60}
        self.assertEqual(ee.evaluate_ancient_option(cape, "VAKUU", act=3, character="Necrobinder", player=low_hp_player), 65)
        self.assertEqual(ee.evaluate_ancient_option(talon, "VAKUU", act=3, character="Necrobinder", player=low_hp_player), -80.0)
        self.assertEqual(ee.evaluate_ancient_option(talon, "VAKUU", act=3, character="Necrobinder", player=high_hp_player), 122.0)

    def test_p1_09_shop_relic_default_and_economy_relics(self):
        self.assertEqual(rse.evaluate_shop_relic({"id": "GENERIC_RELIC", "description": "Nothing special."}), 64)
        self.assertEqual(rse.evaluate_shop_relic({"id": "MEMBERSHIP_CARD", "description": "50% discount."}), 92)
        self.assertEqual(rse.evaluate_shop_relic({"id": "THE_COURIER", "description": "20% discount."}), 92)


if __name__ == "__main__":
    unittest.main()

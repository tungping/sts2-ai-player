import unittest

from scripts.headless_auditor import (
    audit_beam_transition,
    audit_crn_flip,
    audit_discard_choice,
    audit_potion_events,
    audit_turn_end,
    summarize_findings,
)


class HeadlessAuditorTests(unittest.TestCase):
    def test_beam_transition_findings_and_guards(self):
        findings = audit_beam_transition(
            {"round": 2, "score": 1, "unblocked": 2},
            {"round": 2, "score": -50000, "unblocked": 3},
        )
        self.assertEqual({f["code"] for f in findings}, {"BEAM_SCORE_CLIFF", "BEAM_UNBLOCKED_REGRESSION"})
        self.assertEqual(audit_beam_transition({"round": 1, "score": 1, "unblocked": 2}, {"round": 2, "score": -50000, "unblocked": 3}), [])
        self.assertEqual(audit_beam_transition({"round": 2, "score": 1, "unblocked": 2, "random_draw": True}, {"round": 2, "score": -50000, "unblocked": 3}), [])

    def test_crn_findings_and_negative(self):
        hand = [{"id": "CARD.NEUTRALIZE", "cost": 0, "can_play": True}]
        findings = audit_crn_flip(1, 2, hand, [], hand)
        self.assertEqual({f["code"] for f in findings}, {"CRN_UNBLOCKED_REGRESSION", "CRN_DROPPED_PLAYABLE_ZERO_COST"})
        self.assertTrue(next(f for f in findings if f["code"] == "CRN_DROPPED_PLAYABLE_ZERO_COST")["neutralize"])
        self.assertEqual(audit_crn_flip(2, 1, hand, hand, hand), [])

    def test_turn_end_findings_and_negative(self):
        findings = audit_turn_end(3, 2, lethal_claimed=True, enemy_alive_after=True)
        self.assertEqual({f["code"] for f in findings}, {"EST_UNBLOCKED_HP_MISMATCH", "KNAPSACK_LETHAL_MISMATCH"})
        self.assertEqual(audit_turn_end(None, 2), [])
        self.assertEqual(audit_turn_end(2, 2, lethal_claimed=True, enemy_alive_after=False), [])

    def test_potion_red_lines_and_negative(self):
        events = [
            {"id": "FOUL_POTION", "round": 1, "lethal": False},
            {"id": "VULNERABLE_POTION", "round": 1, "attacks_played": 0, "lethal": False},
        ]
        self.assertEqual(len(audit_potion_events(events)), 3)
        self.assertEqual(audit_potion_events([{ "id": "FOUL_POTION", "round": 1, "lethal": True }]), [])
        self.assertEqual(audit_potion_events([{ "id": "VULNERABLE_POTION", "round": 1, "attacks_played": 1 }]), [])

    def test_bad_sly_discard_uses_real_sly_predicate(self):
        selected = {"id": "HAND_TRICK"}
        self.assertEqual(audit_discard_choice(selected, [{"id": "STRIKE_SILENT"}])[0]["code"], "BAD_SLY_DISCARD")
        self.assertEqual(audit_discard_choice(selected, [{"id": "REFLEX"}])[0]["code"], "BAD_SLY_DISCARD")
        self.assertEqual(audit_discard_choice(selected, [{"id": "HAND_TRICK"}]), [])
        self.assertEqual(audit_discard_choice({"id": "REFLEX"}, [{"id": "STRIKE_SILENT"}]), [])

    def test_summarize_findings(self):
        findings = audit_turn_end(1, 2, lethal_claimed=True, enemy_alive_after=True)
        findings += audit_beam_transition({"round": 1, "score": 1}, {"round": 1, "score": -50000})
        self.assertEqual(summarize_findings(findings), {
            "EST_UNBLOCKED_HP_MISMATCH": 1,
            "KNAPSACK_LETHAL_MISMATCH": 1,
            "BEAM_SCORE_CLIFF": 1,
            "total": 3,
        })


if __name__ == "__main__":
    unittest.main()

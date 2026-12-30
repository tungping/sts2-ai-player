import unittest

from scripts.headless_auditor import (
    CombatAuditTracker,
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

    def test_strict_lethal_incoming_allows_two_potions(self):
        emergency_events = [
            {"id": "DEX_POTION", "round": 1, "lethal": False, "strict_lethal_incoming": True},
            {"id": "BLOCK_POTION", "round": 1, "lethal": False, "strict_lethal_incoming": True},
        ]
        self.assertEqual(
            [f for f in audit_potion_events(emergency_events) if f["code"] == "POTION_RED_LINE"],
            [],
        )

        non_emergency_events = [
            {"id": "DEX_POTION", "round": 1, "lethal": False, "strict_lethal_incoming": False},
            {"id": "BLOCK_POTION", "round": 1, "lethal": False, "strict_lethal_incoming": False},
        ]
        self.assertEqual(
            len([f for f in audit_potion_events(non_emergency_events) if f["code"] == "POTION_RED_LINE"]),
            1,
        )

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

    def test_combat_audit_tracker_end_to_end(self):
        tr = CombatAuditTracker(context={"scenario_id": "s1", "character": "SILENT"})
        hand = [
            {"id": "NEUTRALIZE", "cost": 0, "can_play": True},
            {"id": "DEADLY_POISON", "cost": 1, "can_play": True},
            {"id": "STRIKE_SILENT", "cost": 1, "can_play": True},
        ]
        # Beam step 1: CRN flips unblk 7 -> 13 and drops 0E Neutralize
        tr.record_beam_step(
            5,
            {
                "best_score": -33.5,
                "best_unblocked": 13,
                "has_guaranteed_lethal": False,
                "crn_reranker_diag": {
                    "applied": True,
                    "flipped": True,
                    "chosen_idx": 1,
                    "pred": 0.42,
                    "beam0_unblk": 7,
                    "chosen_unblk": 13,
                    "beam0_card_ids": ["NEUTRALIZE", "DEADLY_POISON", "STRIKE_SILENT"],
                    "chosen_card_ids": ["DEADLY_POISON", "STRIKE_SILENT"],
                },
            },
            hand,
            "play_card",
            card_played={"id": "DEADLY_POISON", "description": "Apply 7 Poison."},
        )
        # End turn with mismatch (estimated 13, actual 7)
        tr.record_beam_step(
            5,
            {"best_score": 10.0, "best_unblocked": 13, "has_guaranteed_lethal": False},
            hand,
            "end_turn",
            hp_before=23,
            hp_after=16,
            next_decision="combat_play",
        )
        # Vulnerable potion used BEFORE attacking in the same round must NOT trigger POTION_RED_LINE
        tr.record_potion_use(1, "VULNERABLE_POTION", lethal=False)
        tr.note_attack_played(1)
        # Foul potion non-lethal MUST trigger POTION_RED_LINE
        tr.record_potion_use(2, "FOUL_POTION", lethal=False)
        summary = summarize_findings(tr.finalize())
        self.assertEqual(summary["CRN_UNBLOCKED_REGRESSION"], 1)
        self.assertEqual(summary["CRN_DROPPED_PLAYABLE_ZERO_COST"], 1)
        self.assertEqual(summary["EST_UNBLOCKED_HP_MISMATCH"], 1)
        self.assertEqual(summary["POTION_RED_LINE"], 1)
        self.assertEqual(summary["total"], 4)


if __name__ == "__main__":
    unittest.main()

"""Regression tests for R14 Wave 1: Silent Sly discard-only visibility and Well-Laid Plans STS2 semantics."""

import unittest

from sts2_auto.core import combat_engine


def _card(cid, ctype="Skill", cost=1, desc="", idx=0, target_type="Self", upgraded=False, can_play=True, keywords=None):
    c = {
        "id": cid,
        "name": cid.replace("_", " ").title() + ("+" if upgraded else ""),
        "type": ctype,
        "cost": str(cost),
        "description": desc,
        "index": idx,
        "target_type": target_type,
        "is_upgraded": upgraded,
        "can_play": can_play,
    }
    if keywords is not None:
        c["keywords"] = keywords
    return c


def _enemy(eid="JAW_WORM_0", hp=60, dmg=10):
    return {
        "entity_id": eid,
        "id": eid,
        "name": eid,
        "hp": hp,
        "max_hp": hp,
        "block": 0,
        "intents": [{"type": "Attack", "label": str(dmg)}],
        "status": [],
    }


def _player(hand, energy=1, hp=40, max_hp=70, status=None, draw_pile=None):
    p = {
        "character": "The Silent",
        "hp": hp,
        "max_hp": max_hp,
        "block": 0,
        "energy": energy,
        "stars": 0,
        "hand": hand,
        "status": list(status or []),
        "relics": [],
    }
    if draw_pile is not None:
        p["draw_pile"] = list(draw_pile)
    return p


class TestR14Wave1SilentSlyWlp(unittest.TestCase):
    def test_unplayable_sly_untouchable_visible_as_discard_only(self):
        # At 1 Energy, Untouchable (2E, can_play=False) MUST be visible to Beam Search when Survivor is playable,
        # and MUST NOT ever be directly recommended as play_card.
        survivor = _card("SURVIVOR", cost=1, desc="Gain 8 Block. Discard 1 card.", idx=0)
        untouchable = _card(
            "UNTOUCHABLE",
            cost=2,
            desc="Sly. Gain 6 Block.",
            idx=1,
            can_play=False,
            keywords=[{"name": "Sly", "description": "If this card is discarded from your Hand before the end of your turn, play it for free."}],
        )
        defend = _card("DEFEND_SILENT", cost=1, desc="Gain 5 Block.", idx=2)
        player = _player([survivor, untouchable, defend], energy=1, draw_pile=[defend])
        enemies = [_enemy(hp=60, dmg=14)]
        ctx = combat_engine._init_turn_action_state(
            player["hand"], 1, 0, player, enemies, {"JAW_WORM_0": 14}, lambda e: 1.0, lambda e: False, 0, 0
        )
        # Verify via build_combat_advisor that Survivor beats Defend (8+6=14 vs 5 Block).
        self.assertIsNotNone(ctx)
        self.assertIn("UNTOUCHABLE", [c["id"] for c in ctx["playable_cards"]])

        # Beam Search credits Untouchable (+6 Block) so Survivor beats Defend (8+6=14 vs 5 Block).
        state = {
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": enemies},
            "player": player,
        }
        adv = combat_engine.build_combat_advisor(state)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played[0], "SURVIVOR")
        self.assertNotIn("UNTOUCHABLE", played)

    def test_well_laid_plans_retains_entire_hand_no_extra_retain_credit(self):
        # In STS2 v0.115.0, Well-Laid Plans stops discarding your entire hand at EOT;
        # so retaining hand with Expertise adds zero marginal retain credit when WLP is active,
        # and ending turn with >5 non-Ethereal cards incurs hand-clog penalty.
        strikes = [
            _card(f"STRIKE_SILENT", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=i, target_type="AnyEnemy", can_play=False)
            for i in range(6)
        ]
        fumes = _card("NOXIOUS_FUMES", ctype="Power", cost=1, desc="At the start of your turn, apply 2 Poison to ALL enemies.", idx=6)
        expertise = _card("EXPERTISE", ctype="Skill", cost=1, desc="Draw 2 cards. Retain your Hand this turn.", idx=7)
        enemies = [_enemy(hp=80, dmg=0)]
        p_wlp = _player(strikes + [fumes, expertise], energy=1, status=[{"id": "WELL_LAID_PLANS", "amount": 1}], draw_pile=strikes[:3])
        p_no = _player(strikes + [fumes, expertise], energy=1, status=[], draw_pile=strikes[:3])

        # With WLP active, Expertise's retain clause gets zero bonus; Noxious Fumes (Power) reduces hand clog & adds scaling.
        ctx_wlp = combat_engine._init_turn_action_state(
            p_wlp["hand"], 1, 0, p_wlp, enemies, {"JAW_WORM_0": 0}, lambda e: 1.0, lambda e: False, 0, 0
        )
        ctx_no = combat_engine._init_turn_action_state(
            p_no["hand"], 1, 0, p_no, enemies, {"JAW_WORM_0": 0}, lambda e: 1.0, lambda e: False, 0, 0
        )
        self.assertIsNotNone(ctx_wlp)
        self.assertIsNotNone(ctx_no)
        # Direct leaf check: same remaining hand, retain_hand=True gives higher bonus WITHOUT WLP than WITH WLP.
        def _sim(remaining, retain):
            return {
                "remaining": remaining,
                "unplayable_all_cnt": 6,
                "energy": 0,
                "stars": 0,
                "orbs": (),
                "enemies": [{
                    "id": "JAW_WORM_0", "name": "J", "raw_ref": enemies[0],
                    "hp": 80, "init_hp": 80, "block": 0, "init_block": 0,
                    "is_minion": False, "is_eye": False, "is_dying": False,
                    "poison": 0, "doom": 0, "init_poison": 0, "init_doom": 0,
                    "weak": 0, "init_weak": 0, "vuln": 0, "init_vuln": 0,
                    "strength": 0, "init_strength": 0, "threat": 0, "prio": 0.0,
                    "next_atk_prob": 0.0, "next_exp_dmg": 0.0,
                }],
                "bonus_accel": 0, "self_hp_loss": 0, "block": 0, "osty_hp": 0,
                "osty_alive": False, "utility_bonus": 0.0, "trace": [],
                "bad_statuses": (), "retain_hand": retain, "next_turn_energy": 0,
                "aim_bonus": 0, "dazed_added": 0, "stretch": 0, "bounce_returned": 0,
                "arrows": 0, "new_melodies_cnt": 0, "eot_hp_loss": 0, "paper_cuts_risk": 0,
                "enemy_unblk_raw": 0, "focus": 0, "bonus_focus": 0, "orb_slots": 0,
                "dex_delta": 0, "str_delta": 0, "buffer_added": 0, "plating_added": 0,
                "intangible_added": 0, "frost_bonus": 0, "energy_spent": 0,
                "next_turn_block": 0, "next_turn_draw": 0,
            }
        # Populate minimal helper callbacks on ctx
        def _noop_dead(en, acc, sim_node=None): return False
        def _noop_loss(en, acc, sim_node=None): return 0
        for cx in (ctx_wlp, ctx_no):
            cx["is_enemy_dead_pre_attack_fn"] = _noop_dead
            cx["is_enemy_doomed_post_attack_fn"] = _noop_dead
            cx["sim_pre_attack_hp_loss_fn"] = _noop_loss
            cx["osty_hp"] = 0
        sc_wlp_ret, _ = combat_engine._evaluate_turn_sim_state(_sim((0,), True), ctx_wlp)
        sc_wlp_noret, _ = combat_engine._evaluate_turn_sim_state(_sim((0,), False), ctx_wlp)
        sc_no_ret, _ = combat_engine._evaluate_turn_sim_state(_sim((0,), True), ctx_no)
        # Under WLP, Retain-Hand adds 0 marginal credit; without WLP, it adds positive credit.
        self.assertAlmostEqual(sc_wlp_ret, sc_wlp_noret, places=4)
        self.assertGreater(sc_no_ret, sc_wlp_ret)
        # Under WLP, fewer remaining cards at EOT (6 vs 7) scores higher by +3.5 (avoiding burning a draw).
        sim_full = _sim((0,), False)
        sim_less = _sim((), False)
        sc_full, _ = combat_engine._evaluate_turn_sim_state(sim_full, ctx_wlp)
        sc_less, _ = combat_engine._evaluate_turn_sim_state(sim_less, ctx_wlp)
        self.assertAlmostEqual(sc_less - sc_full, 3.5, places=4)


if __name__ == "__main__":
    unittest.main()

"""Regression tests for R25 Wave 1: deterministic combat, lethal, beam, CV, sieve, and turn-planner fixes."""

import unittest

from sts2_auto.core import combat_engine as ce
from sts2_auto.core import combat_value as cv
from sts2_auto.core import draft_engine as de
from sts2_auto.core import semantic_sieve as ss
from sts2_auto.core.turn_planner import CombatSequenceExecutor


def _card(cid, name, ctype, cost, desc, *, keywords=None, is_upgraded=False, index=0):
    return {
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": cost,
        "description": desc,
        "keywords": list(keywords or []),
        "is_upgraded": is_upgraded,
        "can_play": True,
        "index": index,
    }


def _enemy(hp=30, block=0, status=None, eid="jaw_worm_1"):
    return {
        "entity_id": eid,
        "id": eid,
        "name": "Test Enemy",
        "hp": hp,
        "max_hp": hp,
        "block": block,
        "intent": "Attack",
        "intent_damage": 6,
        "intent_hits": 1,
        "status": list(status or []),
    }


class TestR25Wave1CombatBugs(unittest.TestCase):
    def test_p0_04_afterimage_not_double_counted_in_cv_projection(self):
        player = {
            "hp": 60, "max_hp": 70, "block": 0, "energy": 3, "stars": 0,
            "powers": [{"id": "AFTERIMAGE", "name": "Afterimage", "amount": 1}],
            "deck": [],
        }
        state = {"run": {"act": 1, "floor": 5, "ascension": 10, "character": "Silent"}, "battle": {"room_type": "monster"}}
        sim = {
            "hp": 60, "block": 0, "energy": 2, "stars": 0, "str": 0, "dex": 0, "focus": 0,
            "afterimage": 1, "plating_delta": 0, "plan_steps": (), "enemies": [_enemy(hp=40)],
            "orbs": (), "remaining": (), "bad_statuses": (),
        }
        feats = cv.project_sim_leaf_to_turn_features(sim, state=state, player=player, round_num=1)
        self.assertAlmostEqual(feats["pw_after_image"], 1.0, places=4)

    def test_p0_05_dismantle_spite_darkness_conditional_hits(self):
        dismantle = _card("DISMANTLE", "Dismantle", "Attack", 1, "Deal 8 damage. If the enemy is Vulnerable, hits twice.")
        spite_p = _card("SPITE", "Spite+", "Attack", 0, "Deal 5 damage. If you lost HP this turn, hits 3 times.", is_upgraded=True)
        darkness_p = _card("DARKNESS", "Darkness+", "Skill", 1, "Channel 1 Dark. Trigger the passive ability of all Dark Orbs twice.", is_upgraded=True)
        # Non-vulnerable 16 HP enemy must NOT be lethal for Dismantle (real dmg = 8).
        is_l, _, _, _, _ = ce.solve_lethal_knapsack([dismantle], 3, 0, _enemy(hp=16), player={"hp": 50, "block": 0, "status": []})
        self.assertFalse(is_l)
        # Vulnerable 16 HP enemy IS lethal for Dismantle (real dmg = 8*1.5*2 = 24).
        is_lv, _, _, _, _ = ce.solve_lethal_knapsack(
            [dismantle], 3, 0, _enemy(hp=16, status=[{"id": "VULNERABLE_POWER", "amount": 2}]),
            player={"hp": 50, "block": 0, "status": []},
        )
        self.assertTrue(is_lv)
        # Spite+ without HP loss must NOT claim 15 dmg lethal (real dmg = 5).
        is_ls, _, _, _, _ = ce.solve_lethal_knapsack([spite_p], 3, 0, _enemy(hp=15), player={"hp": 50, "block": 0, "status": []})
        self.assertFalse(is_ls)
        # Darkness+ hit count stays 1.
        self.assertEqual(ce._estimate_card_hit_count(darkness_p), 1)

    def test_p0_06_applies_vulnerable_and_weak_strict(self):
        non_vuln = [
            _card("BULLY", "Bully", "Attack", 0, "Deal 4 damage. Deals 2 additional damage for each Vulnerable on the enemy."),
            _card("COLOSSUS", "Colossus", "Skill", 1, "Gain 4 Block. You receive 50% less damage from Vulnerable enemies this turn."),
            _card("CRUELTY", "Cruelty", "Power", 1, "Vulnerable enemies take an additional 25% damage."),
            _card("DISMANTLE", "Dismantle", "Attack", 1, "Deal 8 damage. If the enemy is Vulnerable, hits twice."),
            _card("VICIOUS", "Vicious", "Power", 1, "Whenever you apply Vulnerable, draw 1 card."),
        ]
        for c in non_vuln:
            self.assertFalse(de.applies_vulnerable(c), msg=f"FP vuln: {c['id']}")

        true_vuln = [
            _card("BASH", "Bash", "Attack", 2, "Deal 8 damage. Apply 2 Vulnerable."),
            _card("MOLTEN_FIST", "Molten Fist", "Attack", 1, "Deal 10 damage. Double the enemy's Vulnerable. Exhaust."),
            _card("HIGH_FIVE", "High Five", "Attack", 2, "Osty deals 11 damage and applies 2 Vulnerable to ALL enemies."),
            _card("HOBBLING_SHOT", "Hobbling Shot", "Attack", 1, "Shoot an Arrow to deal 12 damage and apply 1 Weak and Vulnerable."),
        ]
        for c in true_vuln:
            self.assertTrue(de.applies_vulnerable(c), msg=f"FN vuln: {c['id']}")

        non_weak = [
            _card("BRAND", "Brand", "Skill", 0, "Lose 1 HP. Exhaust 1 card. Gain 1 Strength."),
            _card("BULK_UP", "Bulk Up", "Power", 2, "Lose 1 Orb Slot. Gain 2 Strength. Gain 2 Dexterity."),
            _card("TRACKING", "Tracking", "Power", 2, "Weak enemies take 50% more damage from your Attacks."),
            _card("DOUBT", "Doubt", "Curse", 0, "Unplayable. At the end of your turn, if this is in your Hand, gain 1 Weak."),
        ]
        for c in non_weak:
            self.assertFalse(de.applies_weak_or_str_down(c), msg=f"FP weak: {c['id']}")

        true_weak = [
            _card("LEG_SWEEP", "Leg Sweep", "Skill", 2, "Apply 2 Weak. Gain 11 Block."),
            _card("DARK_SHACKLES", "Dark Shackles", "Skill", 0, "Enemy loses 9 Strength this turn. Exhaust."),
            _card("CRUSH_UNDER", "Crush Under", "Attack", 1, "Deal 8 damage to ALL enemies. All enemies lose 1 Strength this turn."),
        ]
        for c in true_weak:
            self.assertTrue(de.applies_weak_or_str_down(c), msg=f"FN weak: {c['id']}")

        # COLOSSUS + Strike must NOT claim lethal on non-vulnerable 9 HP enemy (real dmg = 6).
        col = _card("COLOSSUS", "Colossus", "Skill", 1, "Gain 4 Block. You receive 50% less damage from Vulnerable enemies this turn.", index=0)
        strike = _card("STRIKE_IRONCLAD", "Strike", "Attack", 1, "Deal 6 damage.", index=1)
        is_l, _, _, _, _ = ce.solve_lethal_knapsack([col, strike], 3, 0, _enemy(hp=9), player={"hp": 50, "block": 0, "status": []})
        self.assertFalse(is_l)

    def test_p0_07_escape_plan_and_sly_hover_tip_guards(self):
        esc = _card("ESCAPE_PLAN", "Escape Plan", "Skill", 0, "Draw 1 card. If you draw a Skill, gain 3 Block.", keywords=[{"name": "Block"}])
        self.assertFalse(de.is_block_card(esc))
        self.assertEqual(ce.estimate_card_block(esc, player={"block": 0, "status": []}), 0)

        hand_trick = _card("HAND_TRICK", "Hand Trick", "Skill", 1, "Gain 7 Block. Add Sly to a Skill in your Hand this turn.", keywords=[{"name": "Sly"}, {"name": "Block"}])
        master_planner = _card("MASTER_PLANNER", "Master Planner", "Power", 2, "When you play a Skill, it gains Sly.", keywords=[{"name": "Sly"}])
        flick = _card("FLICK_FLACK", "Flick-Flack", "Attack", 1, "Sly. Deal 7 damage to ALL enemies.", keywords=[{"name": "Sly"}])
        self.assertFalse(ce._is_sly_card(hand_trick))
        self.assertFalse(ce._is_sly_card(master_planner))
        self.assertTrue(ce._is_sly_card(flick))

    def test_p0_08_semantic_sieve_hover_tip_leaks_fixed(self):
        fnp = _card("FEEL_NO_PAIN", "Feel No Pain", "Power", 1, "Whenever a card is Exhausted, gain 3 Block.", keywords=[{"name": "Exhaust"}])
        bp = _card("BURNING_PACT", "Burning Pact", "Skill", 1, "Exhaust 1 card. Draw 2 cards.", keywords=[{"name": "Exhaust"}])
        hg = _card("HIDDEN_GEM", "Hidden Gem", "Skill", 1, "A random card without Replay in your Draw Pile gains Replay 2.", keywords=[{"name": "Replay"}])
        ss_card = _card("SWORD_SAGE", "Sword Sage", "Skill", 1, "Sovereign Blade gains Replay 1.", keywords=[{"name": "Sovereign Blade"}, {"name": "Retain"}, {"name": "Replay"}])
        sun = _card("THE_SUN", "The Sun", "Skill", 0, "Draw 2 cards. Gain [colorless_energy_icon.png][colorless_energy_icon.png]. Add 2 Soot into your Draw Pile. Exhaust.", keywords=[{"name": "Soot"}, {"name": "Unplayable"}, {"name": "Exhaust"}])
        eq = _card("EQUILIBRIUM", "Equilibrium", "Skill", 2, "Gain 13 Block. Retain your Hand this turn.", keywords=[{"name": "Block"}, {"name": "Retain"}])

        self.assertFalse(ss.sieve_card_text(fnp)["atomic"]["exhaust"])
        self.assertFalse(ss.sieve_card_text(bp)["atomic"]["exhaust"])
        self.assertEqual(ss.sieve_card_text(hg)["atomic"]["replay"], 0)
        self.assertEqual(ss.sieve_card_text(ss_card)["atomic"]["replay"], 0)
        self.assertFalse(ss.sieve_card_text(ss_card)["atomic"]["retain"])
        self.assertFalse(ss.sieve_card_text(sun)["atomic"]["unplayable"])
        self.assertTrue(ss.sieve_card_text(sun)["atomic"]["exhaust"])
        self.assertFalse(ss.sieve_card_text(eq)["atomic"]["retain"])

    def test_p0_03_solve_lethal_knapsack_respects_battle_cards_played(self):
        strikes = [_card(f"STRIKE_IRONCLAD", "Strike", "Attack", 1, "Deal 6 damage.", index=i) for i in range(3)]
        player = {"hp": 50, "block": 0, "status": [{"id": "SLOTH_POWER", "amount": 3}]}
        # With cards_played_this_turn=2 in battle, only 1 play remains (max 6 dmg, not 12).
        is_l, _, _, _, _ = ce.solve_lethal_knapsack(
            strikes, 3, 0, _enemy(hp=12), player=player, battle={"cards_played_this_turn": 2}
        )
        self.assertFalse(is_l)
        is_l2, _, _, _, _ = ce.solve_lethal_knapsack(
            strikes, 3, 0, _enemy(hp=12), player=player, battle={"cards_played_this_turn": 1}
        )
        self.assertTrue(is_l2)

    def test_p1_17_slippery_block_before_cap(self):
        # Enemy has 10 HP, 6 Block, 3 Slippery; attack deals 8 raw per hit.
        # Hit 1: 8 - 6 block = 2 unblocked -> capped to 1 HP loss (rem_hp=9, rem_blk=0, rem_slip=2).
        # Hit 2: 8 -> 1 (rem_hp=8, rem_slip=1).
        # Hit 3: 8 -> 1 (rem_hp=7, rem_slip=0).
        # Hit 4: 8 -> 8 -> dead! (Total = 4 hits, not 4 with wrong block reduction).
        hits = ce._hits_needed_to_kill_single_enemy(ehp=10, eblk=6, per_hit_raw=8, curl_blk=0, has_hs=False, hs_rem=0, htk_cap=0, is_intan=False, slip_rem=3, flutter_rem=0, max_hits=10)
        self.assertEqual(hits, 4)
        # If raw hit is completely absorbed by block (6 raw vs 6 block), Slippery MUST NOT decrement.
        hits_blocked = ce._hits_needed_to_kill_single_enemy(ehp=2, eblk=6, per_hit_raw=6, curl_blk=0, has_hs=False, hs_rem=0, htk_cap=0, is_intan=False, slip_rem=1, flutter_rem=0, max_hits=10)
        # Hit 1 breaks 6 block (slip stays 1); Hit 2 capped to 1 (hp=1, slip=0); Hit 3 kills -> 3 hits!
        self.assertEqual(hits_blocked, 3)

    def test_p1_18_turn_planner_heavy_shot_hits_not_three(self):
        hs = _card("HEAVY_SHOT", "Heavy Shot", "Attack", 2, "Shoot an Arrow to deal 16 damage. Aim affects this card 3 times.")
        self.assertEqual(CombatSequenceExecutor()._compute_card_hits(hs, energy=3, player={}, attacks_played_this_turn=0), 1)


if __name__ == "__main__":
    unittest.main()

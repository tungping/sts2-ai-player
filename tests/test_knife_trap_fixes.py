"""Regression tests for Knife Trap and Phantom Blades (STS2 v0.115.0).

Covers:
1. `estimate_card_damage` and `_estimate_card_hit_count` for `KNIFE_TRAP` (base vs `+`,
   Exhaust Pile Shiv upgrades, Accuracy, Strength, Vulnerable, Phantom Blades).
2. Beam Search sequencing: `Blade Dance` / `Hidden Daggers+` before `Knife Trap`,
   holding `Knife Trap` on empty Exhaust Pile, `Knife Trap+` before `Knife Trap`
   (permanent Exhaust Shiv upgrade), `Fan of Knives` AoE vs fixed-target no-retarget
   (matching `sts2.dll` `KnifeTrap` + `AttackCommand.ExecuteInternal`), Thorns pruning,
   and `Phantom Blades` first-Shiv-only accounting.
3. `solve_lethal_knapsack` recognizing `KNIFE_TRAP` lethal and accurate `lethal_atk_hits`.
4. `event_engine.handle_hand_select` protecting `KNIFE_TRAP` during `Hidden Daggers+`
   discard modals and Exhaust Pile scaling.
5. `draft_engine.evaluate_card` gating `KNIFE_TRAP` on `SILENT_SHIV` synergy.
"""

import os
import unittest
from unittest import mock

from sts2_auto.core import combat_engine, draft_engine, event_engine


def _make_enemy(eid="ENEMY_0", name="Magi Knight", hp=50, block=0, dmg=10, statuses=None):
    return {
        "id": eid,
        "name": name,
        "hp": hp,
        "max_hp": hp,
        "block": block,
        "intents": [{"type": "Attack", "label": str(dmg)}],
        "status": list(statuses or []),
    }


def _make_player(
    hp=60,
    max_hp=70,
    block=0,
    energy=3,
    statuses=None,
    relics=None,
    exhaust_pile=None,
    draw_pile=None,
    discard_pile=None,
    attacks_played_this_turn=0,
    exhausted_this_turn=0,
):
    return {
        "character": "SILENT",
        "hp": hp,
        "max_hp": max_hp,
        "block": block,
        "energy": energy,
        "max_energy": max(3, energy),
        "status": list(statuses or []),
        "powers": list(statuses or []),
        "relics": list(relics or []),
        "exhaust_pile": list(exhaust_pile or []),
        "draw_pile": list(draw_pile or []),
        "discard_pile": list(discard_pile or []),
        "attacks_played_this_turn": attacks_played_this_turn,
        "exhausted_this_turn": exhausted_this_turn,
    }


def _card(cid, name, ctype, cost, desc, *, target_type="AnyEnemy", is_upgraded=False, idx=0, can_play=True):
    return {
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": str(cost),
        "description": desc,
        "target_type": target_type,
        "is_upgraded": is_upgraded,
        "can_play": can_play,
        "index": idx,
    }


def _shiv_exh(upgraded=False):
    return {
        "id": "SHIV",
        "name": "Shiv+" if upgraded else "Shiv",
        "type": "Attack",
        "cost": "0",
        "description": "Deal 6 damage. Exhaust." if upgraded else "Deal 4 damage. Exhaust.",
        "is_upgraded": upgraded,
    }


class TestKnifeTrapDamageEstimation(unittest.TestCase):
    def test_estimate_damage_and_hits_base_upgraded_and_buffs(self):
        kt_base = _card(
            "KNIFE_TRAP", "Knife Trap", "Skill", 2,
            "Play every Shiv in your Exhaust Pile on the enemy.",
            target_type="AnyEnemy", is_upgraded=False,
        )
        kt_upg = _card(
            "KNIFE_TRAP", "Knife Trap+", "Skill", 2,
            "Upgrade and play every Shiv in your Exhaust Pile on the enemy.",
            target_type="AnyEnemy", is_upgraded=True,
        )
        enemy = _make_enemy(hp=80)
        p_empty = _make_player(exhaust_pile=[])
        self.assertEqual(combat_engine._estimate_card_hit_count(kt_base, player=p_empty), 0)
        self.assertEqual(combat_engine.estimate_card_damage(kt_base, enemy=enemy, player=p_empty), 0)
        self.assertEqual(combat_engine.estimate_card_damage(kt_upg, enemy=enemy, player=p_empty), 0)

        p_mixed = _make_player(exhaust_pile=[_shiv_exh(False), _shiv_exh(False), _shiv_exh(True)])
        self.assertEqual(combat_engine._estimate_card_hit_count(kt_base, player=p_mixed), 3)
        # Base Knife Trap: 4 + 4 + 6 = 14
        self.assertEqual(combat_engine.estimate_card_damage(kt_base, enemy=enemy, player=p_mixed), 14)
        # Knife Trap+: upgrades all 3 to Shiv+ -> 6 + 6 + 6 = 18
        self.assertEqual(combat_engine.estimate_card_damage(kt_upg, enemy=enemy, player=p_mixed), 18)

        # Accuracy (4) + Strength (2) + Phantom Blades (8) + Vulnerable (1.5x) on 2 Exhaust Shivs
        p_buffed = _make_player(
            exhaust_pile=[_shiv_exh(False), _shiv_exh(False)],
            statuses=[
                {"id": "ACCURACY", "amount": 4},
                {"id": "STRENGTH", "amount": 2},
                {"id": "PHANTOM_BLADES", "amount": 8},
            ],
        )
        enemy_vuln = _make_enemy(hp=80, statuses=[{"id": "VULNERABLE", "amount": 2}])
        # First Shiv: 4+2+4+8 = 18; Second Shiv: 4+2+4 = 10 -> 28 * 1.5 = 42
        self.assertEqual(
            combat_engine.estimate_card_damage(kt_base, enemy=enemy_vuln, player=p_buffed, shiv_played_this_turn=False),
            42,
        )
        # If a Shiv was already played this turn, Phantom Blades does not apply again: (10 + 10) * 1.5 = 30
        self.assertEqual(
            combat_engine.estimate_card_damage(kt_base, enemy=enemy_vuln, player=p_buffed, shiv_played_this_turn=True),
            30,
        )


class TestKnifeTrapBeamSearch(unittest.TestCase):
    def _run_beam(self, hand, energy, player, enemies, round_num=1):
        threats = {}
        for e in enemies:
            t_val = 0
            for it in (e.get("intents") or []):
                if str(it.get("type", "")).lower() == "attack":
                    try:
                        t_val += int(it.get("label") or 0)
                    except (TypeError, ValueError):
                        pass
            threats[e["id"]] = t_val
        details = {}
        with mock.patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"}):
            first_card, first_target, score, trace, unblk = combat_engine.beam_search_best_turn_action(
                hand=hand,
                energy=energy,
                stars=0,
                player=player,
                alive_enemies=enemies,
                enemy_threats=threats,
                enemy_priority_fn=lambda e: 1.0,
                is_minion_fn=lambda e: False,
                effective_block=player.get("block", 0),
                hand_status_dmg=0,
                round_num=round_num,
                _out_details=details,
                _disable_crn=True,
            )
        return first_card, first_target, score, trace, unblk, details

    def test_sequences_blade_dance_before_knife_trap_from_empty_exhaust(self):
        kt = _card(
            "KNIFE_TRAP", "Knife Trap+", "Skill", 2,
            "Upgrade and play every Shiv in your Exhaust Pile on the enemy.",
            target_type="AnyEnemy", is_upgraded=True, idx=0,
        )
        bd = _card(
            "BLADE_DANCE", "Blade Dance", "Skill", 1,
            "Add 3 Shivs into your Hand.",
            target_type="Self", is_upgraded=False, idx=1,
        )
        player = _make_player(energy=3, exhaust_pile=[])
        enemy = _make_enemy(hp=45, dmg=0)
        first_card, _, _, trace, _, _ = self._run_beam([kt, bd], 3, player, [enemy])
        self.assertIsNotNone(first_card)
        self.assertEqual(first_card["id"], "BLADE_DANCE", f"Expected Blade Dance first, got trace={trace}")
        self.assertTrue(any("Knife Trap+" in t for t in trace), f"Expected Knife Trap+ in trace={trace}")

    def test_sequences_hidden_daggers_then_knife_trap_preserving_knife_trap_in_discard(self):
        hd = _card(
            "HIDDEN_DAGGERS", "Hidden Daggers+", "Skill", 1,
            "Discard 2 cards. Add 2 Shiv+ into your Hand.",
            target_type="Self", is_upgraded=True, idx=0,
        )
        kt = _card(
            "KNIFE_TRAP", "Knife Trap+", "Skill", 2,
            "Upgrade and play every Shiv in your Exhaust Pile on the enemy.",
            target_type="AnyEnemy", is_upgraded=True, idx=1,
        )
        surv = _card(
            "SURVIVOR", "Survivor+", "Skill", 1,
            "Gain 11 Block. Discard 1 card.",
            target_type="Self", is_upgraded=True, idx=2,
        )
        defend = _card(
            "DEFEND_SILENT", "Defend+", "Skill", 1,
            "Gain 8 Block.",
            target_type="Self", is_upgraded=True, idx=3,
        )
        player = _make_player(energy=3, exhaust_pile=[])
        enemy = _make_enemy(hp=35, dmg=0)
        first_card, _, _, trace, _, _ = self._run_beam([hd, kt, surv, defend], 3, player, [enemy])
        self.assertIsNotNone(first_card)
        self.assertEqual(first_card["id"], "HIDDEN_DAGGERS", f"Expected Hidden Daggers+ first, got trace={trace}")
        self.assertTrue(any("Knife Trap+" in t for t in trace), f"Expected Knife Trap+ after Hidden Daggers+, trace={trace}")

    def test_holds_knife_trap_when_no_exhaust_shivs_and_no_generators(self):
        kt = _card(
            "KNIFE_TRAP", "Knife Trap", "Skill", 2,
            "Play every Shiv in your Exhaust Pile on the enemy.",
            target_type="AnyEnemy", is_upgraded=False, idx=0,
        )
        defend = _card("DEFEND_SILENT", "Defend", "Skill", 1, "Gain 5 Block.", target_type="Self", idx=1)
        strike = _card("STRIKE_SILENT", "Strike", "Attack", 1, "Deal 6 damage.", target_type="AnyEnemy", idx=2)
        player = _make_player(energy=3, exhaust_pile=[])
        enemy = _make_enemy(hp=40, dmg=10)
        _, _, _, trace, _, _ = self._run_beam([kt, defend, strike], 3, player, [enemy])
        self.assertFalse(any("Knife Trap" in t for t in trace), f"Should not waste 2E on empty Knife Trap: {trace}")

    def test_upgrades_exhaust_shivs_with_knife_trap_plus_before_unupgraded_knife_trap(self):
        kt_base = _card(
            "KNIFE_TRAP", "Knife Trap", "Skill", 2,
            "Play every Shiv in your Exhaust Pile on the enemy.",
            target_type="AnyEnemy", is_upgraded=False, idx=0,
        )
        kt_upg = _card(
            "KNIFE_TRAP", "Knife Trap+", "Skill", 2,
            "Upgrade and play every Shiv in your Exhaust Pile on the enemy.",
            target_type="AnyEnemy", is_upgraded=True, idx=1,
        )
        player = _make_player(
            energy=4,
            exhaust_pile=[_shiv_exh(False), _shiv_exh(False), _shiv_exh(False)],
            statuses=[{"id": "AFTERIMAGE", "amount": 1}],
            relics=[{"id": "ORNAMENTAL_FAN", "counter": 0}, {"id": "SHURIKEN", "counter": 0}],
        )
        enemy = _make_enemy(hp=70, dmg=12)
        first_card, _, _, trace, unblk, _ = self._run_beam([kt_base, kt_upg], 4, player, [enemy])
        self.assertIsNotNone(first_card)
        self.assertTrue(first_card["is_upgraded"], f"Should play Knife Trap+ before Knife Trap so 2nd Knife Trap replays Shiv+s: {trace}")
        self.assertEqual(len(trace), 2, trace)
        # 2 Knife Traps replay 6 Shivs -> Afterimage (6 + 2 = 8? 6 Shivs + 2 Knife Traps = 8) + 2x Ornamental Fan (8) = 16 >= 12 dmg!
        self.assertEqual(unblk, 0, f"Expected Afterimage + Ornamental Fan block to cover 12 dmg, trace={trace}")

    def test_no_retarget_on_dead_enemy_without_fan_vs_aoe_with_fan(self):
        kt_upg = _card(
            "KNIFE_TRAP", "Knife Trap+", "Skill", 2,
            "Upgrade and play every Shiv in your Exhaust Pile on the enemy.",
            target_type="AnyEnemy", is_upgraded=True, idx=0,
        )
        # Without Fan of Knives, Knife Trap+ (4 Shiv+ = 24 dmg) targets ONE fixed enemy and does NOT
        # retarget remaining Shivs after that enemy dies: cannot kill both 10-HP and 12-HP enemies!
        e_low = _make_enemy(eid="LOW_0", name="Leaf Slime (M)", hp=10, dmg=10)
        e_high = _make_enemy(eid="HIGH_1", name="Magi Knight", hp=12, dmg=10)
        p_no_fan = _make_player(energy=2, exhaust_pile=[_shiv_exh(False)] * 4)
        _, first_target, _, _, unblk_no_fan, det_no_fan = self._run_beam([kt_upg], 2, p_no_fan, [e_low, e_high])
        self.assertFalse(det_no_fan.get("has_guaranteed_lethal"), "Fixed-target Knife Trap must not retarget overflow onto 2nd enemy")
        self.assertEqual(unblk_no_fan, 10)
        self.assertEqual(first_target, "HIGH_1", "Should focus the 12-HP enemy rather than wasting more overkill on 10-HP")

        # With Fan of Knives, Knife Trap+ hits ALL enemies (24 AoE -> kills BOTH 10-HP and 12-HP -> guaranteed lethal!).
        p_fan = _make_player(
            energy=2,
            exhaust_pile=[_shiv_exh(False)] * 4,
            statuses=[{"id": "FAN_OF_KNIVES", "amount": 1}],
        )
        e_low2 = _make_enemy(eid="LOW_0", name="Leaf Slime (M)", hp=10, dmg=10)
        e_high2 = _make_enemy(eid="HIGH_1", name="Magi Knight", hp=12, dmg=10)
        first_card, _, _, _, unblk_fan, det_fan = self._run_beam([kt_upg], 2, p_fan, [e_low2, e_high2])
        self.assertIsNotNone(first_card)
        self.assertEqual(first_card["id"], "KNIFE_TRAP")
        self.assertEqual(unblk_fan, 0)
        self.assertTrue(det_fan.get("has_guaranteed_lethal"))

    def test_prunes_lethal_thorns_suicide(self):
        kt = _card(
            "KNIFE_TRAP", "Knife Trap", "Skill", 2,
            "Play every Shiv in your Exhaust Pile on the enemy.",
            target_type="AnyEnemy", is_upgraded=False, idx=0,
        )
        player = _make_player(hp=8, max_hp=70, block=0, energy=2, exhaust_pile=[_shiv_exh(False)] * 4)
        enemy = _make_enemy(hp=50, dmg=0, statuses=[{"id": "THORNS", "amount": 3}])
        first_card, _, _, trace, _, _ = self._run_beam([kt], 2, player, [enemy])
        self.assertIsNone(first_card, f"Knife Trap into lethal 4x3 Thorns must be pruned, got trace={trace}")

    def test_phantom_blades_order_and_single_shiv_consumption(self):
        pb = _card(
            "PHANTOM_BLADES", "Phantom Blades", "Power", 1,
            "Shivs gain Retain. The first Shiv you play each turn deals 8 additional damage.",
            target_type="Self", is_upgraded=False, idx=0,
        )
        bd = _card(
            "BLADE_DANCE", "Blade Dance", "Skill", 1,
            "Add 3 Shivs into your Hand.",
            target_type="Self", is_upgraded=False, idx=1,
        )
        player = _make_player(energy=2, exhaust_pile=[])
        enemy = _make_enemy(hp=40, dmg=0)
        first_card, _, _, trace, _, _ = self._run_beam([bd, pb], 2, player, [enemy])
        self.assertIsNotNone(first_card)
        self.assertEqual(first_card["id"], "PHANTOM_BLADES", f"Should play Phantom Blades before Blade Dance: {trace}")

        # Two rendered "Deal 12 damage." Shivs with active Phantom Blades (8):
        # 1st deals 12, 2nd deals 4 -> total 16 < 20 HP (MUST NOT claim guaranteed lethal!).
        sh1 = _card("SHIV", "Shiv", "Attack", 0, "Deal 12 damage. Exhaust.", target_type="AnyEnemy", idx=0)
        sh2 = _card("SHIV", "Shiv", "Attack", 0, "Deal 12 damage. Exhaust.", target_type="AnyEnemy", idx=1)
        p_active_pb = _make_player(
            energy=1,
            statuses=[{"id": "PHANTOM_BLADES", "amount": 8}],
            attacks_played_this_turn=0,
            exhausted_this_turn=0,
        )
        e20 = _make_enemy(hp=20, dmg=10)
        _, _, _, _, _, details = self._run_beam([sh1, sh2], 1, p_active_pb, [e20])
        self.assertFalse(details.get("has_guaranteed_lethal"), "Second Shiv must drop Phantom Blades +8 bonus")


class TestKnifeTrapKnapsackLethal(unittest.TestCase):
    def test_knapsack_lethal_triggers_and_reports_attack_hits_for_thorns(self):
        kt_upg = _card(
            "KNIFE_TRAP", "Knife Trap+", "Skill", 2,
            "Upgrade and play every Shiv in your Exhaust Pile on the enemy.",
            target_type="AnyEnemy", is_upgraded=True, idx=0,
        )
        player = _make_player(energy=2, exhaust_pile=[_shiv_exh(False)] * 4)
        enemy = _make_enemy(hp=22, dmg=15)
        is_lethal, best_card, max_dmg, spent_e, atk_hits = combat_engine.solve_lethal_knapsack(
            hand=[kt_upg],
            energy=2,
            stars=0,
            enemy=enemy,
            alive_enemy_count=1,
            alive_enemies=[enemy],
            player=player,
        )
        self.assertTrue(is_lethal)
        self.assertIsNotNone(best_card)
        self.assertEqual(best_card["id"], "KNIFE_TRAP")
        self.assertEqual(max_dmg, 24)
        self.assertEqual(spent_e, 2)
        self.assertEqual(atk_hits, 4)


class TestKnifeTrapHandSelectAndDraft(unittest.TestCase):
    def test_hand_select_hidden_daggers_keeps_knife_trap_plus(self):
        # Reproduces Battle Friend V1.0 R1 from live Silent run V73F0GJSWDVN:
        # Hidden Daggers+ played with 4 Energy left, Exhaust Pile empty, discard 2 of 4 cards.
        cards = [
            _card("SUPPRESS", "Suppress+", "Attack", 0, "Deal 15 damage. Apply 5 Weak.", idx=0, is_upgraded=True),
            _card("KNIFE_TRAP", "Knife Trap+", "Skill", 2, "Upgrade and play every Shiv in your Exhaust Pile on the enemy.", idx=1, is_upgraded=True),
            _card("SURVIVOR", "Survivor+", "Skill", 1, "Gain 11 Block. Discard 1 card.", target_type="Self", idx=2, is_upgraded=True),
            _card("DEFEND_SILENT", "Defend+", "Skill", 1, "Gain 8 Block.", target_type="Self", idx=3, is_upgraded=True),
        ]
        deck = list(cards) + [
            _card("HIDDEN_DAGGERS", "Hidden Daggers+", "Skill", 1, "Discard 2 cards. Add 2 Shiv+ into your Hand.", target_type="Self", is_upgraded=True),
            _card("BLADE_DANCE", "Blade Dance", "Skill", 1, "Add 3 Shivs into your Hand.", target_type="Self"),
        ]
        state = {
            "state_type": "hand_select",
            "player": {
                "character": "SILENT",
                "hp": 62,
                "max_hp": 70,
                "block": 0,
                "energy": 4,
                "deck": deck,
                "exhaust_pile": [],
                "draw_pile": [],
                "discard_pile": [],
            },
            "battle": {"enemies": [_make_enemy(hp=90, dmg=0)]},
            "hand_select": {
                "prompt": "Choose 2 cards to discard.",
                "mode": "discard",
                "min_select": 2,
                "max_select": 2,
                "is_multi_select": True,
                "cards": cards,
                "selected_cards": [],
            },
        }
        posted = []

        def fake_post(payload):
            posted.append(payload)
            return {"status": "ok"}

        with mock.patch.object(event_engine, "log"):
            event_engine.handle_hand_select(state, api_post_fn=fake_post)

        picked_indices = [p["card_index"] for p in posted if p.get("action") == "combat_select_card"]
        self.assertEqual(len(picked_indices), 2, posted)
        self.assertNotIn(1, picked_indices, f"Must NOT discard Knife Trap+ (idx 1), posted={posted}")
        self.assertEqual(set(picked_indices), {2, 3}, f"Expected discarding Defend+ & Survivor+, posted={posted}")

    def test_draft_gates_knife_trap_by_shiv_synergy(self):
        kt = _card(
            "KNIFE_TRAP", "Knife Trap", "Skill", 2,
            "Play every Shiv in your Exhaust Pile on the enemy.",
            target_type="AnyEnemy", is_upgraded=False,
        )
        kt["rarity"] = "Rare"
        deck_no_shiv = [
            _card("STRIKE_SILENT", "Strike", "Attack", 1, "Deal 6 damage."),
            _card("DEFEND_SILENT", "Defend", "Skill", 1, "Gain 5 Block.", target_type="Self"),
        ] * 4
        deck_with_shiv = deck_no_shiv + [
            _card("BLADE_DANCE", "Blade Dance", "Skill", 1, "Add 3 Shivs into your Hand.", target_type="Self"),
        ]
        self.assertLess(draft_engine.evaluate_card(kt, deck=deck_no_shiv, character="SILENT"), 0)
        self.assertGreater(draft_engine.evaluate_card(kt, deck=deck_with_shiv, character="SILENT"), 80)


if __name__ == "__main__":
    unittest.main()

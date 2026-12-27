import json
import os
import re
import unittest

from sts2_auto.core import combat_engine as ce
from sts2_auto.core import combat_value as cv
from sts2_auto.core import feature_encoder as fe
from sts2_auto.core import monster_engine as me
from sts2_auto.core import risk_gate as rg
from sts2_auto.core import route_shop_engine as rse
from sts2_auto.core import synergy_head as sh


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_mech(pool: str) -> dict:
    path = os.path.join(PROJECT_ROOT, "sts2_auto", "data", f"mechanisms_v0.115.0_{pool}.json")
    with open(path, "r", encoding="utf-8") as fp:
        return json.load(fp)


class TestR26Phase1Foundation(unittest.TestCase):
    def test_p001_pool_target_normalization_and_risk_gate_live_keys(self):
        act_model = me.build_read_only_act_encounter_model(
            "OVERGROWTH",
            normal_encounters=[],
            elite_encounters=[],
            boss_encounters=[],
            build_id="v0.115.0",
        )
        self.assertIsNotNone(act_model)
        self.assertEqual(act_model["act_id"], "OVERGROWTH")
        rh = {"act": 1, "act_boss": "CEREMONIAL_BEAST_BOSS", "act_encounter_model": act_model}
        pool = me.resolve_risk_gate_pool_profile({}, rh)
        self.assertEqual(pool["normal_phase"], "weak")
        self.assertTrue(pool["next_normal_candidates"])
        self.assertTrue(pool["next_elite_candidates"])
        self.assertEqual(pool["act_boss"], "CEREMONIAL_BEAST_BOSS")

        norm_m = rg._normalize_pool_targets(pool, "monster")
        self.assertAlmostEqual(sum(w for w, _, _ in norm_m), 1.0, places=6)
        self.assertTrue(all(rt == "weak" for _, rt, _ in norm_m))
        self.assertTrue(all(ep.get("encounter_id") for _, _, ep in norm_m))

        norm_e = rg._normalize_pool_targets(pool, "elite")
        self.assertAlmostEqual(sum(w for w, _, _ in norm_e), 1.0, places=6)
        self.assertTrue(all(ep.get("encounter_id") for _, _, ep in norm_e))

        norm_b = rg._normalize_pool_targets(pool, "boss")
        self.assertTrue(any(ep.get("encounter_id") == "CEREMONIAL_BEAST_BOSS" for _, _, ep in norm_b))

        model = rg.load_risk_gate("IRONCLAD", build_id="v0.115.0")
        if model is not None:
            deck = [{"id": "STRIKE_IRONCLAD", "type": "Attack", "cost": "1", "description": "Deal 6 damage."}] * 5 + [
                {"id": "DEFEND_IRONCLAD", "type": "Skill", "cost": "1", "description": "Gain 5 Block."}
            ] * 4 + [{"id": "BASH", "type": "Attack", "cost": "2", "description": "Deal 8 damage. Apply 2 Vulnerable."}]
            res_live = model.evaluate_upcoming_pool(
                deck=deck, hp=60, max_hp=80, gold=99, act=1, floor=3, ascension=10,
                upcoming_pool_profile=pool,
            )
            res_empty = model.evaluate_upcoming_pool(
                deck=deck, hp=60, max_hp=80, gold=99, act=1, floor=3, ascension=10,
                upcoming_pool_profile={},
            )
            self.assertNotEqual(res_live["worst_target"], "")
            self.assertNotEqual(res_live["by_room"]["monster"], res_empty["by_room"]["monster"])

    def test_p207_boss_ahead_floor_and_act_transition_reset(self):
        self.assertFalse(me.is_boss_ahead_by_floor(3, 34))
        self.assertTrue(me.is_boss_ahead_by_floor(2, 31))
        self.assertTrue(me.is_boss_ahead_by_floor(3, 48))
        self.assertFalse(me.is_boss_ahead_by_floor(1, 14))
        self.assertTrue(me.is_boss_ahead_by_floor(1, 15))

        # Act transition in handle_map resets stale next_node_is_boss and next_node_forced_elite
        old_rh = dict(rse.run_history)
        try:
            rse.run_history.update({
                "_last_seen_map_act": 1,
                "act": 1,
                "next_node_is_boss": True,
                "next_node_forced_elite": True,
                "act_boss": "THE_KIN_BOSS",
            })
            state = {
                "state_type": "map",
                "run": {"act": 2, "floor": 18, "build_id": "v0.115.0"},
                "player": {"character": "IRONCLAD", "hp": 60, "max_hp": 80, "gold": 100, "deck": [], "relics": []},
                "map": {"boss": {"id": "KAISER_CRAB_BOSS"}, "next_options": []},
            }
            rse.handle_map(state, api_post_fn=lambda p: {"status": "ok"}, yield_for_agent=False)
            self.assertFalse(rse.run_history["next_node_is_boss"])
            self.assertFalse(rse.run_history["next_node_forced_elite"])
        finally:
            rse.run_history.clear()
            rse.run_history.update(old_rh)

    def test_mechanisms_v0115_key_fixes_and_zero_hover_leaks(self):
        pools = ("ironclad", "silent", "defect", "regent", "necrobinder", "fool")
        tabs = {p: _load_mech(p) for p in pools}

        # ORBIT must not be ON_PLAY
        orbit_mechs = tabs["regent"]["cards"]["ORBIT::base"]["mechanisms"]
        self.assertEqual([m["trigger"] for m in orbit_mechs], ["ON_ENERGY_SPENT"])

        # NEUROSURGE self-doom must target SELF on ON_TURN_START
        ns_mechs = tabs["necrobinder"]["cards"]["NEUROSURGE::base"]["mechanisms"]
        doom_effs = [
            (m["trigger"], e["target"], e["amount"])
            for m in ns_mechs for e in m["effects"] if e["action"] == "APPLY_DOOM"
        ]
        self.assertEqual(doom_effs, [("ON_TURN_START", "SELF", 3)])

        # Guardrails: self-Doom must NOT contribute to offensive doom_density in feature_encoder or synergy_head
        ns_card = {"id": "NEUROSURGE", "type": "Power", "cost": "0", "description": "Gain 3 Energy. Draw 2 cards. At the start of your turn, apply 3 Doom to yourself."}
        f_ns = fe.encode_state_features(deck=[ns_card], mech_table=tabs["necrobinder"])
        self.assertEqual(f_ns["doom_density"], 0.0)
        vec_ns = sh.encode_card_base_token(ns_card, tabs["necrobinder"])
        self.assertEqual(vec_ns[32], 0.0)

        # WRAITH_FORM / BIASED_COGNITION negative turn-start ticks must NOT add positive Dex/Focus in synergy_head
        wf_card = {"id": "WRAITH_FORM", "type": "Power", "cost": "3", "description": "Gain 2 Intangible. At the start of your turn, lose 1 Dexterity."}
        vec_wf = sh.encode_card_base_token(wf_card, tabs["silent"])
        bc_card = {"id": "BIASED_COGNITION", "type": "Power", "cost": "1", "description": "Gain 5 Focus. At the start of your turn, lose 1 Focus."}
        vec_bc = sh.encode_card_base_token(bc_card, tabs["defect"])
        self.assertEqual(vec_wf[34], 0.0)  # dex slot must ignore -1/turn
        self.assertEqual(vec_bc[35], 2.0)  # min(5.0, 4.0)/2.0 = 2.0 (focus ignores -1/turn)

        # All 12 Osty deals cards emit OSTY_ATTACK
        osty_cnt = 0
        for k, v in tabs["necrobinder"]["cards"].items():
            if k.endswith("::base") and "osty deals" in v["fallback"]["raw_text"].lower():
                osty_cnt += 1
                self.assertTrue(any(e["action"] == "OSTY_ATTACK" for m in v["mechanisms"] for e in m["effects"]), msg=k)
        self.assertEqual(osty_cnt, 12)

        # HIGH_FIVE / CRUSH_UNDER / DYING_STAR / RESONANCE / PIERCING_WAIL / TORIC_TOUGHNESS / SPINNER+ / CALCIFY / BORROWED_TIME
        hf_acts = [e["action"] for m in tabs["necrobinder"]["cards"]["HIGH_FIVE::base"]["mechanisms"] for e in m["effects"]]
        self.assertIn("OSTY_ATTACK", hf_acts)
        self.assertIn("APPLY_VULNERABLE", hf_acts)
        for p, k in (("regent", "CRUSH_UNDER::base"), ("regent", "DYING_STAR::base"), ("regent", "RESONANCE::base"), ("silent", "PIERCING_WAIL::base")):
            self.assertTrue(
                any(e["action"] == "GAIN_STRENGTH" and e["target"] == "ALL_ENEMIES" and e["amount"] < 0 for m in tabs[p]["cards"][k]["mechanisms"] for e in m["effects"]),
                msg=k,
            )
        tt_mechs = tabs["regent"]["cards"]["TORIC_TOUGHNESS::base"]["mechanisms"]
        self.assertEqual(tt_mechs[0]["effects"][0]["amount"], 5)
        self.assertEqual(tt_mechs[1]["trigger"], "ON_TURN_START")
        self.assertEqual(tt_mechs[1]["effects"][0]["amount"], 5)
        sp_mechs = tabs["defect"]["cards"]["SPINNER::upgraded"]["mechanisms"]
        self.assertEqual([m["trigger"] for m in sp_mechs], ["ON_PLAY", "ON_TURN_START"])
        self.assertEqual(tabs["necrobinder"]["cards"]["CALCIFY::base"]["mechanisms"][0]["trigger"], "PASSIVE_AURA")
        bt_mechs = tabs["necrobinder"]["cards"]["BORROWED_TIME::base"]["mechanisms"]
        self.assertTrue(any(e["action"] == "MODIFY_CARD_COST" and e["amount"] == 1 for m in bt_mechs for e in m["effects"]))
        self.assertEqual(tabs["fool"]["cards"]["CHO_LIMBS::base"]["mechanisms"][0]["effects"][0]["amount"], 10)
        self.assertEqual(tabs["fool"]["cards"]["CHO_LIMBS::upgraded"]["mechanisms"][0]["effects"][0]["amount"], 14)

        # FEEDING_FRENZY identical across all 6 tables
        ff_ref = tabs["ironclad"]["cards"]["FEEDING_FRENZY::base"]["mechanisms"]
        for p in pools:
            self.assertEqual(tabs[p]["cards"]["FEEDING_FRENZY::base"]["mechanisms"], ff_ref, msg=p)

        # BLESSED_ANTLER relic: 1 Energy ON_TURN_START + 3 Dazed ON_COMBAT_START
        ba = tabs["ironclad"]["relics"]["BLESSED_ANTLER"]
        self.assertFalse(ba["fallback"]["has_unmodeled_mechanic"])
        self.assertEqual(ba["mechanisms"][0]["trigger"], "ON_TURN_START")
        self.assertEqual(ba["mechanisms"][1]["trigger"], "ON_COMBAT_START")
        self.assertEqual(ba["mechanisms"][1]["effects"][0]["amount"], 3)

        # BLADE_SYMPHONY & ONE_FOR_ALL / OUTRAGE multiplayer flags
        self.assertIn("MULTIPLAYER_ALLY", tabs["silent"]["cards"]["BLADE_SYMPHONY::base"]["mechanisms"][0]["conditions"])
        self.assertTrue(tabs["defect"]["cards"]["ONE_FOR_ALL::base"]["meta"]["is_multiplayer"])
        self.assertTrue(tabs["ironclad"]["cards"]["OUTRAGE::base"]["meta"]["is_multiplayer"])

        # Zero hover-term keyword / replay leaks across all 6 tables
        for p, tab in tabs.items():
            for k, v in tab["cards"].items():
                desc = v["fallback"]["raw_text"].lower()
                for kw in ("EXHAUST", "RETAIN", "ETHEREAL", "SLY", "UNPLAYABLE", "INNATE", "ETERNAL"):
                    if kw in v["meta"]["keywords"]:
                        ok = bool(re.search(rf"(?:^|[.\n]\s*){kw.lower()}\s*(?:$|[.\n,])", desc))
                        if not ok and kw == "RETAIN":
                            ok = ("retain" in desc and "add retain" not in desc and "gains retain" not in desc)
                        self.assertTrue(ok, msg=f"Hover leak {p}:{k}:{kw}")
                if v["meta"].get("replay", 0) > 0:
                    self.assertNotIn("gains replay", desc, msg=f"Replay leak {p}:{k}")
                    self.assertNotIn("add replay", desc, msg=f"Replay leak {p}:{k}")

    def test_p118_combat_value_powers_and_leaf_projection(self):
        # Debuffs must NOT inflate pw_other_buff_count
        fdict = cv.encode_turn_state_features(
            act=1, floor=5, ascension=10, round_num=2, room_type="monster", encounter_id="E",
            hp=50, max_hp=70, potions_count=0,
            player_powers={"RINGING": 1, "NO_BLOCK": 1, "TANGLED": 1, "SURROUNDED": 1, "SHRINK": 1, "DOOM": 3},
            enemies=[],
        )
        self.assertEqual(fdict["pw_other_buff_count"], 0.0)
        self.assertGreaterEqual(fdict["player_debuff_stacks"], 8.0)

        # Updated STS2 next-turn power IDs
        fdict2 = cv.encode_turn_state_features(
            act=1, floor=5, ascension=10, round_num=2, room_type="monster", encounter_id="E",
            hp=50, max_hp=70, potions_count=0,
            player_powers={"BLOCK_NEXT_TURN": 6, "ENERGY_NEXT_TURN": 2, "DRAW_CARDS_NEXT_TURN": 1, "CLARITY": 3},
            enemies=[],
        )
        self.assertEqual(fdict2["next_turn_block"], 6.0)
        self.assertEqual(fdict2["next_turn_energy_bonus"], 2.0)
        self.assertEqual(fdict2["next_turn_draw_bonus"], 2.0)  # 1 + min(1, CLARITY=3)

        # Blur/Barricade carries leftover _post_hit_block, Osty carries _post_hit_osty_hp, and pre_attack_hp_loss_fn kills enemy
        sim = {
            "block": 20,
            "_post_hit_block": 8,
            "_unblk": 0,
            "osty_alive": True,
            "osty_hp": 10,
            "_post_hit_osty_hp": 3,
            "str": 0, "dex": 0, "focus": 0, "afterimage": 0, "plating_delta": 0,
            "energy": 0, "stars": 0, "orbs": (), "bonus_accel": 0, "sandpit_delta": 0,
            "plan_steps": [{"action": "play_card", "card_id": "BLUR", "upgraded": False}],
            "enemies": [{"id": "E1", "hp": 10, "init_hp": 10, "poison": 0, "doom": 0, "init_strength": 0, "str_up": 0, "weak": 0, "vuln": 0}],
        }
        player = {"hp": 50, "max_hp": 70, "status": [{"id": "RINGING", "amount": 1}], "relics": [], "potions": []}
        proj = cv.project_sim_leaf_to_turn_features(
            sim, state={"run": {"act": 1, "floor": 5, "ascension": 10}},
            player=player, round_num=1,
            pre_attack_hp_loss_fn=lambda en, acc, sim_node=None: 10,
        )
        self.assertEqual(proj["next_turn_block"], 8.0)
        self.assertEqual(proj["osty_hp"], 3.0)
        self.assertEqual(proj["enemies_alive"], 0.0)
        self.assertEqual(proj["player_debuff_stacks"], 0.0)  # RINGING decayed by 1

    def test_p213_feeding_frenzy_temp_strength_utility(self):
        frenzy = {"id": "FEEDING_FRENZY", "name": "Feeding Frenzy", "type": "Skill", "cost": "0", "description": "Gain 5 Strength this turn.", "can_play": True}
        strike = {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage.", "can_play": True}
        enemy = {"id": "e1", "name": "Enemy", "hp": 30, "max_hp": 30, "block": 0, "intents": []}
        player = {"hp": 70, "max_hp": 80, "block": 0, "powers": [], "relics": []}
        ctx = ce._init_turn_action_state([frenzy, strike], 1, 0, player, [enemy], {"e1": 0}, lambda e: 1.0, lambda e: False, 0, 0)
        self.assertIsNotNone(ctx)
        # Verify beam search still plays Feeding Frenzy before Strike when killing 11 HP enemy
        enemy11 = {"id": "e1", "name": "Enemy", "hp": 11, "max_hp": 11, "block": 0, "intents": []}
        card, _, _, trace, _ = ce.beam_search_best_turn_action(
            hand=[frenzy, strike], energy=1, stars=0, player=player,
            alive_enemies=[enemy11], enemy_threats={"e1": 0},
            enemy_priority_fn=lambda e: 10.0, is_minion_fn=lambda e: False,
            effective_block=0, hand_status_dmg=0,
        )
        self.assertIsNotNone(card)
        self.assertEqual(card["id"], "FEEDING_FRENZY")
        self.assertIn("Strike", trace)


if __name__ == "__main__":
    unittest.main()

import unittest

from sts2_auto.core import combat_engine as ce


def _card(cid, name, ctype, cost, desc, *, target="AnyEnemy", index=0, upg=False, keywords=None):
    return {
        "index": index,
        "id": cid,
        "name": name + ("+" if upg and "+" not in name else ""),
        "type": ctype,
        "cost": cost,
        "description": desc,
        "target_type": target,
        "can_play": True,
        "is_upgraded": upg,
        "keywords": keywords or [],
    }


def _enemy(hp=60, block=0, statuses=None, eid="DUMMY", dmg=10):
    st = list(statuses or [])
    return {
        "entity_id": eid,
        "id": eid,
        "name": eid,
        "hp": hp,
        "max_hp": hp,
        "block": block,
        "status": st,
        "powers": st,
        "intents": [{"type": "Attack", "damage": dmg, "hits": 1}],
        "intends_attack": True,
    }


def _fool(arrows=2, melodies=None, statuses=None):
    st = list(statuses or [])
    mels = list(melodies or [])
    return {
        "character": "FOOL",
        "hp": 60,
        "max_hp": 70,
        "block": 0,
        "energy": 3,
        "max_energy": 3,
        "arrows": arrows,
        "total_arrows": arrows,
        "melodies_this_turn": len(mels),
        "melodies_played_this_turn": mels,
        "status": st,
        "powers": st,
        "relics": [],
    }


def _run_beam(hand, energy, player, enemy, dmg=15):
    return ce.beam_search_best_turn_action(
        hand=hand,
        energy=energy,
        stars=0,
        player=player,
        alive_enemies=[enemy],
        enemy_threats={enemy["entity_id"]: dmg},
        enemy_priority_fn=lambda e: 1.0,
        is_minion_fn=lambda e: False,
        effective_block=0,
        hand_status_dmg=0,
    )


class TestR19FoolCombat(unittest.TestCase):
    def _capture_children(self, hand, energy, player, enemy, dmg=15):
        captured = []
        orig = ce._expand_sim_beam_candidates

        def _spy(*args, **kwargs):
            res = orig(*args, **kwargs)
            captured.extend(res)
            return res

        ce._expand_sim_beam_candidates = _spy
        try:
            _run_beam(hand, energy=energy, player=player, enemy=enemy, dmg=dmg)
        finally:
            ce._expand_sim_beam_candidates = orig
        return captured

    def test_wah_blast_conditional_double_hit(self):
        wb = _card(
            "WAH_BLAST",
            "Wah Blast",
            "Attack",
            2,
            "Deal 14 damage to ALL enemies. If you have a \u201cCho\u201d or \u201cKi\u201d Melody, hits twice.",
            target="AllEnemies",
        )
        en = _enemy(hp=50)
        self.assertEqual(ce._estimate_card_hit_count(wb, player=_fool(melodies=[])), 1)
        self.assertEqual(ce.estimate_card_damage(wb, enemy=en, player=_fool(melodies=[])), 14)
        self.assertEqual(ce._estimate_card_hit_count(wb, player=_fool(melodies=["WAH"])), 1)
        self.assertEqual(ce.estimate_card_damage(wb, enemy=en, player=_fool(melodies=["WAH"])), 14)
        self.assertEqual(ce._estimate_card_hit_count(wb, player=_fool(melodies=["CHO"])), 2)
        self.assertEqual(ce.estimate_card_damage(wb, enemy=en, player=_fool(melodies=["CHO"])), 28)
        self.assertEqual(ce._estimate_card_hit_count(wb, player=_fool(melodies=["KI"])), 2)
        self.assertEqual(ce.estimate_card_damage(wb, enemy=en, player=_fool(melodies=["KI"])), 28)

        wb["index"] = 0
        en2 = _enemy(hp=27, dmg=20)
        p = _fool(melodies=[])
        p["hand"] = [wb]
        ok_solo, _, _, _, _ = ce.solve_lethal_knapsack(
            hand=[wb], energy=3, stars=0, enemy=en2, alive_enemies=[en2], player=p,
        )
        self.assertFalse(ok_solo)

        cho_ki = _card("CHO_KI", "Cho Ki", "Skill", 1, "Gain 8 Block. Regain any spent Stretch.", target="Self", index=1)
        p["hand"] = [wb, cho_ki]
        ok, first_card, dmg, _, _ = ce.solve_lethal_knapsack(
            hand=[wb, cho_ki], energy=3, stars=0, enemy=en2, alive_enemies=[en2], player=p,
        )
        self.assertTrue(ok)
        self.assertEqual(first_card["id"], "CHO_KI")
        self.assertGreaterEqual(dmg, 28)

    def test_nail_requires_impaled(self):
        nail = _card(
            "NAIL",
            "Nail",
            "Attack",
            1,
            "If the enemy is Impaled, deal 25 damage and apply 2 Weak and Vulnerable.",
        )
        clean = _enemy(hp=60)
        imp = _enemy(hp=60, statuses=[{"id": "IMPALED", "amount": 3}])
        p = _fool()
        self.assertEqual(ce.estimate_card_damage(nail, enemy=clean, player=p), 0)
        self.assertEqual(ce.estimate_card_damage(nail, enemy=imp, player=p, force_impaled=True), 25)

    def test_serrated_honing_quietus_dislike_you_multipliers(self):
        shot = _card(
            "FOOLISH_SHOT",
            "Foolish Shot",
            "Attack",
            1,
            "Shoot an Arrow to deal 15 damage.",
            keywords=[{"name": "Arrow"}],
        )
        strike = _card("STRIKE_FOOL", "Strike", "Attack", 1, "Deal 6 damage.")
        clean = _enemy(hp=80)
        imp = _enemy(hp=80, statuses=[{"id": "IMPALED", "amount": 3}])

        p_ser = _fool(statuses=[{"id": "SERRATED_ARROWS", "amount": 50}])
        self.assertEqual(ce.estimate_card_damage(strike, enemy=clean, player=p_ser), 6)
        self.assertEqual(ce.estimate_card_damage(strike, enemy=imp, player=p_ser, force_impaled=True), 9)

        self.assertEqual(ce.estimate_card_damage(shot, enemy=clean, player=_fool(), honing_bonus_pct=100), 30)
        self.assertEqual(ce.estimate_card_damage(strike, enemy=clean, player=_fool(), honing_bonus_pct=100), 6)

        self.assertEqual(ce.estimate_card_damage(shot, enemy=clean, player=_fool(), quietus_bonus_mult=2), 30)
        self.assertEqual(ce.estimate_card_damage(shot, enemy=clean, player=_fool(), quietus_bonus_mult=3), 45)
        self.assertEqual(ce.estimate_card_damage(shot, enemy=clean, player=_fool(), dislike_you_pct=50), 22)

        qui = _card("QUIETUS", "Quietus", "Skill", 1, "This turn, your next Shot deals double damage. Exhaust.", target="Self", index=0)
        s1 = dict(shot, index=1)
        ok_q, first_q, dmg_q, _, _ = ce.solve_lethal_knapsack(
            hand=[s1, qui], energy=2, stars=0, enemy=_enemy(hp=30), alive_enemies=[_enemy(hp=30)], player=_fool(arrows=1),
        )
        self.assertTrue(ok_q)
        self.assertEqual(first_q["id"], "QUIETUS")
        self.assertGreaterEqual(dmg_q, 30)

        s2 = dict(shot, index=2)
        ok_q2, _, _, _, _ = ce.solve_lethal_knapsack(
            hand=[qui, s1, s2], energy=3, stars=0, enemy=_enemy(hp=50), alive_enemies=[_enemy(hp=50)], player=_fool(arrows=2),
        )
        self.assertFalse(ok_q2)

        dis = _card("DISLIKE_YOU", "Dislike You", "Attack", 1, "Deal 8 damage. The enemy takes 50% additional damage from the next Shot.", index=0)
        ok_d, first_d, dmg_d, _, _ = ce.solve_lethal_knapsack(
            hand=[s1, dis], energy=2, stars=0, enemy=_enemy(hp=30), alive_enemies=[_enemy(hp=30)], player=_fool(arrows=1),
        )
        self.assertTrue(ok_d)
        self.assertEqual(first_d["id"], "DISLIKE_YOU")
        self.assertGreaterEqual(dmg_d, 30)

        p_bs = _fool(arrows=2)
        p_bs["hand"] = [qui, s1, s2]
        res = _run_beam([qui, s1, s2], energy=3, player=p_bs, enemy=_enemy(hp=60, dmg=15))
        self.assertIsNotNone(res)
        first_bs = res[0] if isinstance(res, tuple) else res
        self.assertEqual(first_bs["id"], "QUIETUS")

        # Verify QUIETUS is consumed on the first Shot in beam search
        children = self._capture_children([qui, s1, s2], energy=3, player=p_bs, enemy=_enemy(hp=80, dmg=15))
        q_s = [c for c in children if list(c["trace"]) == ["Quietus", "Foolish Shot->DUMMY"]]
        self.assertTrue(q_s)
        self.assertEqual(q_s[0]["quietus_bonus_mult"], 1)
        self.assertEqual(q_s[0]["enemies"][0]["hp"], 50)
        q_s_s = [c for c in children if list(c["trace"]) == ["Quietus", "Foolish Shot->DUMMY", "Foolish Shot->DUMMY"]]
        self.assertTrue(q_s_s)
        self.assertEqual(q_s_s[0]["enemies"][0]["hp"], 35)

    def test_cho_ki_preserves_current_stretch_without_fake_refund(self):
        # sts2.dll IL: there is NO SpentStretch field in STS2; Cho Ki only preserves Stretch active when played.
        df = _card("DEFEND_FOOL", "Defend", "Skill", 1, "Gain 5 Block.", target="Self", index=0)
        ck = _card("CHO_KI", "Cho Ki", "Skill", 1, "Gain 8 Block. Regain any spent Stretch.", target="Self", index=1)
        p = _fool(statuses=[{"id": "STRETCH", "amount": 6}])
        p["hand"] = [df, ck]
        en = _enemy(hp=100, dmg=20)
        children = self._capture_children([df, ck], energy=2, player=p, enemy=en, dmg=20)
        df_first = [c for c in children if list(c["trace"]) == ["Defend"]]
        self.assertTrue(df_first)
        self.assertEqual(df_first[0]["stretch"], 0)
        df_then_ck = [c for c in children if list(c["trace"]) == ["Defend", "Cho Ki"]]
        self.assertTrue(df_then_ck)
        self.assertEqual(df_then_ck[0]["stretch"], 0)
        ck_first = [c for c in children if list(c["trace"]) == ["Cho Ki"]]
        self.assertTrue(ck_first)
        self.assertEqual(ck_first[0]["stretch"], 6)
        ck_then_df = [c for c in children if list(c["trace"]) == ["Cho Ki", "Defend"]]
        self.assertTrue(ck_then_df)
        self.assertEqual(ck_then_df[0]["stretch"], 0)

    def test_harmonic_shield_scales_with_melodies(self):
        hs = _card(
            "HARMONIC_SHIELD",
            "Harmonic Shield",
            "Skill",
            1,
            "Gain 5 Block. Gain Block an additional time for each Melody you have.",
            target="Self",
        )
        self.assertEqual(ce.estimate_card_block(hs, player=_fool(melodies=[])), 5)
        self.assertEqual(ce.estimate_card_block(hs, player=_fool(melodies=["CHO"])), 10)
        self.assertEqual(ce.estimate_card_block(hs, player=_fool(melodies=["WAH", "CHO"])), 15)

    def test_ki_rest_and_yah_exact_energy(self):
        kr_base = _card("KI_REST", "Ki Rest", "Skill", 1, "Next turn, gain 4 Energy.", target="Self", index=0)
        kr_upg = _card("KI_REST", "Ki Rest+", "Skill", 1, "Next turn, gain 5 Energy.", target="Self", index=0, upg=True)
        yah_upg = _card("YAH", "Yah+", "Skill", 0, "Gain 1 Energy whenever you Dislodge an Arrow this turn.", target="Self", index=0, upg=True)
        en = _enemy(hp=60, dmg=10)
        p = _fool()
        c_base = self._capture_children([kr_base], energy=3, player=dict(p, hand=[kr_base]), enemy=en, dmg=10)
        c_upg = self._capture_children([kr_upg], energy=3, player=dict(p, hand=[kr_upg]), enemy=en, dmg=10)
        c_yah = self._capture_children([yah_upg], energy=3, player=dict(p, hand=[yah_upg]), enemy=en, dmg=10)
        self.assertEqual(c_base[0]["next_turn_energy"], 4)
        self.assertEqual(c_upg[0]["next_turn_energy"], 5)
        self.assertEqual(c_yah[0]["yah_pending"], 1)


if __name__ == "__main__":
    unittest.main()

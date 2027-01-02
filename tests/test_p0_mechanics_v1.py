import os
import unittest

import sts2_auto.core.combat_engine as ce
import sts2_auto.core.draft_engine as de
import sts2_auto.core.potion_engine as pe
import sts2_auto.core.route_shop_engine as rse


def _card(cid, name, ctype="Skill", cost=1, desc="", idx=0, target_type="Self", star_cost=0, is_upg=False, keywords=None, enchantment=None):
    c = {
        "index": idx,
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": str(cost),
        "star_cost": star_cost,
        "can_play": True,
        "is_upgraded": is_upg,
        "target_type": target_type,
        "description": desc,
        "keywords": keywords or [],
    }
    if enchantment is not None:
        c["enchantment"] = enchantment
    return c


def _enemy(eid="E0", name="Mob", hp=60, dmg=15, hits=1, block=0, statuses=None):
    lbl = f"{dmg}x{hits}" if hits > 1 else str(dmg)
    return {
        "entity_id": eid,
        "name": name,
        "hp": hp,
        "max_hp": hp,
        "block": block,
        "intents": ([{"type": "attack", "label": lbl, "hits": hits}] if dmg > 0 else [{"type": "buff", "label": ""}]),
        "status": statuses or [],
    }


def _beam(hand, player, enemies, energy=3, stars=0, threats=None):
    if threats is None:
        threats = {}
        for e in enemies:
            its = e.get("intents") or []
            if its and its[0].get("type") == "attack":
                lbl = str(its[0].get("label") or "0")
                if "x" in lbl:
                    a, b = lbl.split("x")
                    threats[e["entity_id"]] = int(a) * int(b)
                else:
                    threats[e["entity_id"]] = int(lbl)
            else:
                threats[e["entity_id"]] = 0
    det = {}
    act = ce.beam_search_best_turn_action(
        hand=hand,
        energy=energy,
        stars=stars,
        player=player,
        alive_enemies=enemies,
        enemy_threats=threats,
        enemy_priority_fn=lambda e: 50.0,
        is_minion_fn=lambda e: False,
        effective_block=int(player.get("block") or 0),
        hand_status_dmg=0,
        _out_details=det,
        _disable_crn=True,
    )
    return act, det


class TestP0MechanicsV1(unittest.TestCase):
    def setUp(self):
        self._prev_p0 = os.environ.get("STS2_P0_MECHANICS_V1")
        os.environ["STS2_P0_MECHANICS_V1"] = "1"

    def tearDown(self):
        if self._prev_p0 is None:
            os.environ.pop("STS2_P0_MECHANICS_V1", None)
        else:
            os.environ["STS2_P0_MECHANICS_V1"] = self._prev_p0

    def test_01_eidolon_skips_empty_replays_ethereals_and_howl_not_false_positive(self):
        eidolon = _card(
            "EIDOLON", "Eidolon", ctype="Skill", cost=2,
            desc="Play ALL Ethereal cards in your Exhaust Pile. Exhaust.",
            keywords=[{"name": "Exhaust"}],
        )
        # Must NOT be misclassified as Howl from Beyond (fixes Ripple Basin bug!)
        self.assertFalse(ce._is_exhaust_pile_replay_card_ce(eidolon))
        self.assertFalse(ce._is_exhaust_pile_replay_card_ce(_card("KNIFE_TRAP", "Knife Trap", desc="Play every Shiv in your Exhaust Pile on the enemy.")))
        self.assertTrue(ce._is_exhaust_pile_replay_card_ce(_card("HOWL_FROM_BEYOND", "Howl from Beyond", desc="Deal 18 damage to ALL enemies. At the end of your turn, if this is in your Exhaust Pile, play it.")))

        # Empty exhaust pile -> MUST skip Eidolon (do not waste 2E + Exhaust!)
        p_empty = {"hp": 50, "max_hp": 70, "block": 0, "status": [], "relics": [], "exhaust_pile": []}
        act_e, _ = _beam([eidolon], p_empty, [_enemy(hp=50, dmg=0)], energy=3)
        self.assertEqual(act_e[3], [], "Eidolon must NOT be played with empty Exhaust Pile")

        # 2 playable Ethereal cards in Exhaust Pile (plus unplayable Dazed which must be ignored) -> MUST play Eidolon!
        p_full = {
            "hp": 50, "max_hp": 70, "block": 0, "status": [], "relics": [],
            "exhaust_pile": [
                _card("DAZED", "Dazed", ctype="Status", cost=-2, desc="Unplayable. Ethereal.", keywords=[{"name": "Unplayable"}, {"name": "Ethereal"}]),
                _card("DEFILE", "Defile", ctype="Attack", cost=1, desc="Ethereal. Deal 13 damage.", target_type="AnyEnemy", keywords=[{"name": "Ethereal"}]),
                _card("DEFY", "Defy", ctype="Skill", cost=1, desc="Ethereal. Gain 6 Block. Apply 1 Weak.", target_type="AnyEnemy", keywords=[{"name": "Ethereal"}]),
            ],
        }
        act_f, _ = _beam([eidolon], p_full, [_enemy(hp=50, dmg=10)], energy=3)
        self.assertIn("Eidolon", act_f[3], "Eidolon must play when playable Ethereals are in Exhaust Pile")

    def test_02_sacrifice_grants_triple_osty_max_hp_block_and_saves_lethal(self):
        sac = _card("SACRIFICE", "Sacrifice", ctype="Skill", cost=1, desc="Retain. If Osty is alive, he dies and you gain Block equal to triple his Max HP.")
        p = {"hp": 25, "max_hp": 70, "block": 0, "osty_hp": 12, "osty_max_hp": 12, "osty_alive": True, "status": [], "relics": []}
        self.assertEqual(ce.estimate_card_block(sac, player=p), 36)
        act, det = _beam([sac], p, [_enemy(hp=80, dmg=35)], energy=1)
        self.assertIn("Sacrifice", act[3], "Sacrifice must fire to gain 36 Block and survive 35 lethal damage")
        self.assertEqual(det.get("best_unblocked"), 0)

    def test_03_apparition_grants_player_intangible_and_survives_lethal(self):
        app = _card("APPARITION", "Apparition", ctype="Skill", cost=1, desc="Ethereal. Gain 1 Intangible. Exhaust.", keywords=[{"name": "Ethereal"}, {"name": "Exhaust"}])
        p = {"hp": 10, "max_hp": 70, "block": 0, "status": [], "relics": []}
        act, det = _beam([app], p, [_enemy(hp=90, dmg=45, hits=1)], energy=1)
        self.assertIn("Apparition", act[3], "Apparition must play to cap 45 lethal hit to 1")
        self.assertEqual(det.get("best_unblocked"), 1)

        # Upgraded non-Ethereal Apparition+ stays in deck if unplayed: hold on tiny 6-dmg chip, play on 45-dmg nuke!
        app_p = _card("APPARITION", "Apparition+", ctype="Skill", cost=1, desc="Gain 1 Intangible. Exhaust.", idx=0, keywords=[{"name": "Exhaust"}])
        p_hi = {"hp": 90, "max_hp": 95, "block": 0, "status": [], "relics": []}
        act_chip, _ = _beam([app_p], p_hi, [_enemy(hp=90, dmg=6, hits=1)], energy=1)
        self.assertEqual(act_chip[3], [], "Non-Ethereal Apparition+ must NOT be burned on tiny 6-dmg chip")
        act_nuke, _ = _beam([app_p], p_hi, [_enemy(hp=90, dmg=45, hits=1)], energy=1)
        self.assertIn("Apparition+", act_nuke[3], "Non-Ethereal Apparition+ MUST play on 45-dmg nuke")

    def test_04_one_two_punch_plays_before_heavy_attack(self):
        otp = _card("ONE_TWO_PUNCH", "One-Two Punch", ctype="Skill", cost=1, desc="This turn, your next Attack is played an extra time.", idx=0)
        heavy = _card("BLUDGEON", "Bludgeon", ctype="Attack", cost=2, desc="Deal 32 damage.", idx=1, target_type="AnyEnemy")
        p = {"hp": 60, "max_hp": 80, "block": 0, "status": [], "relics": []}
        act, _ = _beam([otp, heavy], p, [_enemy(hp=60, dmg=15)], energy=3)
        self.assertTrue(act[3] and act[3][0].startswith("One-Two Punch"), f"Expected One-Two Punch first, got {act[3]}")
        self.assertEqual(len(act[3]), 2)

    def test_05_not_yet_alchemize_stack_prolong_the_smith_and_scrawl(self):
        # Not Yet heals 10 HP to survive lethal
        ny = _card("NOT_YET", "Not Yet", ctype="Skill", cost=2, desc="Heal 10 HP. Exhaust.", keywords=[{"name": "Exhaust"}])
        p_ny = {"hp": 15, "max_hp": 80, "block": 0, "status": [], "relics": []}
        act_ny, _ = _beam([ny], p_ny, [_enemy(hp=90, dmg=20)], energy=2)
        self.assertIn("Not Yet", act_ny[3])

        # Alchemize plays when belt has open slot, skips when Sozu held
        alc = _card("ALCHEMIZE", "Alchemize", ctype="Skill", cost=1, desc="Procure a random potion. Exhaust.", keywords=[{"name": "Exhaust"}])
        p_open = {"hp": 60, "max_hp": 70, "block": 0, "status": [], "relics": [], "potions": [], "max_potion_slots": 3}
        p_sozu = {"hp": 60, "max_hp": 70, "block": 0, "status": [], "relics": [{"id": "SOZU"}], "potions": [], "max_potion_slots": 3}
        self.assertIn("Alchemize", _beam([alc], p_open, [_enemy(hp=50, dmg=0)], energy=1)[0][3])
        self.assertEqual(_beam([alc], p_sozu, [_enemy(hp=50, dmg=0)], energy=1)[0][3], [])

        # Stack scales with discard pile count
        stk = _card("STACK", "Stack", ctype="Skill", cost=1, desc="Gain Block equal to the number of cards in your Discard Pile.")
        p_stk = {"hp": 50, "max_hp": 70, "block": 0, "status": [], "relics": [], "discard_pile": [{}] * 12}
        self.assertEqual(ce.estimate_card_block(stk, player=p_stk), 12)
        act_stk, det_stk = _beam([stk], p_stk, [_enemy(hp=50, dmg=12)], energy=1)
        self.assertIn("Stack", act_stk[3])
        self.assertEqual(det_stk.get("best_unblocked"), 0)

        # Prolong plays AFTER Defend (block > 0)
        dfn = _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 10 Block.", idx=0)
        pro = _card("PROLONG", "Prolong", ctype="Skill", cost=0, desc="Next turn, gain Block equal to your current Block. Exhaust.", idx=1, keywords=[{"name": "Exhaust"}])
        act_pr, _ = _beam([pro, dfn], {"hp": 50, "max_hp": 70, "block": 0, "status": [], "relics": []}, [_enemy(hp=50, dmg=10)], energy=1)
        self.assertEqual(act_pr[3], ["Defend", "Prolong"])

        # The Smith (1E + 4★ -> Forge 30) casts in long fight even without Sovereign Blade in hand!
        smith = _card("THE_SMITH", "The Smith", ctype="Skill", cost=1, star_cost=4, desc="Forge 30.")
        p_sm = {"hp": 60, "max_hp": 75, "block": 0, "status": [], "relics": [], "draw_pile": [_card("BIG_BANG", "Big Bang", cost=0, star_cost=2)]}
        act_sm, _ = _beam([smith], p_sm, [_enemy(hp=120, dmg=0)], energy=2, stars=4)
        self.assertIn("The Smith", act_sm[3])

        # Scrawl draws to fill hand
        scr = _card("SCRAWL", "Scrawl", ctype="Skill", cost=1, desc="Draw cards until your Hand is full. Exhaust.", keywords=[{"name": "Exhaust"}])
        p_scr = {"hp": 50, "max_hp": 70, "block": 0, "status": [], "relics": [], "draw_pile": [_card("DEFEND_IRONCLAD", "Defend", desc="Gain 5 Block.")] * 8}
        act_scr, _ = _beam([scr], p_scr, [_enemy(hp=50, dmg=10)], energy=3)
        self.assertIn("Scrawl", act_scr[3])

    def test_06_pacts_end_flechettes_ashen_strike_and_banshees_cry_ordering(self):
        # Pact's End deals 0 damage when Exhaust Pile has < 3 cards!
        pe_card = _card("PACTS_END", "Pact's End", ctype="Attack", cost=0, desc="If you have 3 or more cards in your Exhaust Pile, deal 18 damage to ALL enemies.", target_type="AllEnemies")
        p_exh2 = {"hp": 50, "max_hp": 80, "block": 0, "status": [], "relics": [], "exhaust_pile": [{}, {}]}
        self.assertEqual(ce.estimate_card_damage(pe_card, player=p_exh2, enemy=_enemy(hp=18)), 0)
        p_exh3 = {"hp": 50, "max_hp": 80, "block": 0, "status": [], "relics": [], "exhaust_pile": [{}, {}, {}]}
        self.assertEqual(ce.estimate_card_damage(pe_card, player=p_exh3, enemy=_enemy(hp=18)), 18)

        # Flechettes MUST play BEFORE Defend so it gets 1 hit instead of 0 hits!
        fl = _card("FLECHETTES", "Flechettes", ctype="Attack", cost=1, desc="Deal 5 damage for each Skill in your Hand. (Hits 1 times)", idx=0, target_type="AnyEnemy")
        df = _card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1)
        act_fl, _ = _beam([df, fl], {"hp": 50, "max_hp": 70, "block": 0, "status": [], "relics": []}, [_enemy(hp=5, dmg=10)], energy=2)
        self.assertTrue(act_fl[3] and act_fl[3][0].startswith("Flechettes"), f"Expected Flechettes before Defend, got {act_fl[3]}")

        # Banshee's Cry cost drops by 2 after playing an Ethereal card earlier in same turn!
        eth_atk = _card("DEFILE", "Defile", ctype="Attack", cost=1, desc="Ethereal. Deal 13 damage.", idx=0, target_type="AnyEnemy", keywords=[{"name": "Ethereal"}])
        bcry = _card("BANSHEES_CRY", "Banshee's Cry", ctype="Attack", cost=3, desc="Deal 33 damage to ALL enemies. Costs 2 less for each Ethereal card played this combat.", idx=1, target_type="AllEnemies")
        act_bc, _ = _beam([eth_atk, bcry], {"hp": 50, "max_hp": 70, "block": 0, "status": [], "relics": []}, [_enemy(hp=45, dmg=10)], energy=2)
        self.assertEqual(len(act_bc[3]), 2, f"Expected Defile -> Banshee's Cry (cost 3->1) with 2E, got {act_bc[3]}")
        self.assertTrue(act_bc[3][0].startswith("Defile"))

    def test_07_tarot_tokens_judgement_hanged_man_and_the_moon(self):
        # Judgement kills 30-HP enemy through 99 Block!
        jdg = _card("JUDGEMENT", "Judgement", ctype="Skill", cost=0, desc="If the enemy has 30 or less HP, set their HP to 0. Exhaust.", target_type="AnyEnemy", keywords=[{"name": "Exhaust"}])
        act_j, det_j = _beam([jdg], {"hp": 50, "max_hp": 70, "block": 0, "status": [], "relics": []}, [_enemy(hp=30, dmg=20, block=99)], energy=1)
        self.assertTrue(act_j[3] and act_j[3][0].startswith("Judgement"))
        self.assertTrue(det_j.get("has_guaranteed_lethal"))

        # The Hanged Man plays when safe (>6 HP), skips at <=6 HP (anti-suicide!)
        hm = _card("THE_HANGED_MAN", "The Hanged Man", ctype="Skill", cost=0, desc="Lose 6 HP. Take an extra turn after this one. Exhaust.", keywords=[{"name": "Exhaust"}])
        self.assertIn("The Hanged Man", _beam([hm], {"hp": 40, "max_hp": 70, "block": 0, "status": [], "relics": []}, [_enemy(hp=80, dmg=0)], energy=1)[0][3])
        self.assertEqual(_beam([hm], {"hp": 6, "max_hp": 70, "block": 0, "status": [], "relics": []}, [_enemy(hp=80, dmg=0)], energy=1)[0][3], [])

        # The Moon fills hand with Shivs and kills 32-HP enemy!
        moon = _card("THE_MOON", "The Moon", ctype="Skill", cost=0, desc="Fill your Hand with Shivs. Exhaust.", keywords=[{"name": "Exhaust"}])
        act_m, det_m = _beam([moon], {"hp": 50, "max_hp": 70, "block": 0, "status": [], "relics": []}, [_enemy(hp=32, dmg=15)], energy=0)
        self.assertIn("The Moon", act_m[3])
        self.assertTrue(det_m.get("has_guaranteed_lethal"))

    def test_08_enchantments_corrupted_suicide_guard_and_inky_weak(self):
        # Corrupted Strike at 2 HP with 0 incoming dmg MUST NOT commit suicide!
        c_str = _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 9 damage.", target_type="AnyEnemy", enchantment="CORRUPTED")
        act_c, _ = _beam([c_str], {"hp": 2, "max_hp": 80, "block": 0, "status": [], "relics": []}, [_enemy(hp=50, dmg=0)], energy=1)
        self.assertEqual(act_c[3], [], "Corrupted attack must not kill player at 2 HP")

        # Inky enchantment applies 1 Weak -> cuts 20 incoming dmg to 15!
        i_str = _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", target_type="AnyEnemy", enchantment="INKY")
        act_i, det_i = _beam([i_str], {"hp": 50, "max_hp": 80, "block": 0, "status": [], "relics": []}, [_enemy(hp=50, dmg=20)], energy=1)
        self.assertTrue(act_i[3] and act_i[3][0].startswith("Strike"))
        self.assertEqual(det_i.get("best_unblocked"), 15)

    def test_09_active_relics_fiddle_potion_hand_drill_and_screaming_flagon(self):
        # Fiddle disables mid-turn draw -> Swift Potion blocked in potion_engine!
        from sts2_auto.core import potion_engine as pe
        en_f = _enemy(hp=50, dmg=20)
        pot_sw = {"id": "POTION.SWIFT_POTION", "name": "Swift Potion", "can_use_in_combat": True, "slot": 0}
        p_fid = {"hp": 25, "max_hp": 70, "block": 0, "status": [], "relics": [{"id": "FIDDLE"}], "draw_pile": [_card("DEFEND_IRONCLAD", "Defend", desc="Gain 5 Block.")] * 6, "potions": [pot_sw]}
        st_fid = {"player": p_fid, "battle": {"hand": [], "enemies": [en_f], "round": 1}, "room_type": "boss", "act": 3, "floor": 48}
        res_fid = pe.choose_combat_potion_dbeam(
            state=st_fid, player=p_fid, alive_enemies=[en_f], attack_target=en_f, target_id="e0",
            hand=[], energy=3, stars=0, unblocked=20, effective_block=0, hand_status_dmg=0,
            round_num=1, is_dps_race=False, has_enrage_enemy=False, has_fogmog_alive=False,
            allow_proactive_potions=True, enemy_priority_fn=lambda e: 100, is_minion_fn=lambda e: False,
            enemy_threats={"e0": 20}, enemy_will_die_before_attack_fn=lambda e: False,
            potions=[pot_sw], orbs=[], orb_empty_slots=0, rem_card_plays_pot=None,
            playable_hand_block=0, effective_unblocked_after_hand=20,
            is_strict_lethal_incoming=False, is_near_lethal_incoming=True, is_emergency=True,
            enemy_already_doomed_post_attack_fn=lambda e: False, ce=ce,
        )
        self.assertIsNone(res_fid)

        # Hand Drill: break 5 Block with Strike first to apply 2 Vuln before heavy attack (32 -> 48 dmg)!
        s_brk = _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0, target_type="AnyEnemy")
        s_big = _card("BLUDGEON", "Bludgeon", ctype="Attack", cost=3, desc="Deal 32 damage.", idx=1, target_type="AnyEnemy")
        p_hd = {"hp": 50, "max_hp": 80, "block": 0, "status": [], "relics": [{"id": "HAND_DRILL"}]}
        act_hd, _ = _beam([s_big, s_brk], p_hd, [_enemy(hp=48, dmg=10, block=5)], energy=4)
        self.assertTrue(act_hd[3] and act_hd[3][0].startswith("Strike"), f"Hand Drill must break block with Strike first, got {act_hd[3]}")

        # Screaming Flagon: empty hand for 20 AoE -> plays 0-cost Defend even at 0 incoming dmg!
        d0 = _card("DEFLECT", "Deflect", ctype="Skill", cost=0, desc="Gain 4 Block.", idx=0)
        p_sf = {"hp": 50, "max_hp": 70, "block": 0, "status": [], "relics": [{"id": "SCREAMING_FLAGON"}]}
        self.assertIn("Deflect", _beam([d0], p_sf, [_enemy(hp=50, dmg=0)], energy=0)[0][3])

    def test_10_ooc_relics_bath_robes_lords_parasol_and_eidolon_draft(self):
        # Bath Robes active -> full HP entering Boss room!
        p_br = {"relics": [{"id": "BATH_ROBES", "used_up": False}]}
        rf_br = rse._get_rest_site_relic_flags(p_br)
        self.assertTrue(rf_br["has_bath_robes"])
        self.assertEqual(rse._compute_combat_entry_hp(20, 80, rf_br, boss_ahead=True), 80)
        # Used-up Bath Robes -> does NOT heal
        p_br_used = {"relics": [{"id": "BATH_ROBES", "used_up": True}]}
        rf_bru = rse._get_rest_site_relic_flags(p_br_used)
        self.assertFalse(rf_bru["has_bath_robes"])
        self.assertEqual(rse._compute_combat_entry_hp(20, 80, rf_bru, boss_ahead=True), 20)

        # Eidolon draft scoring rises with Ethereal density
        eid = _card("EIDOLON", "Eidolon", ctype="Skill", cost=2, desc="Play ALL Ethereal cards in your Exhaust Pile. Exhaust.")
        deck_0 = [_card("STRIKE_NECROBINDER", "Strike", ctype="Attack", desc="Deal 6 damage.")] * 8
        deck_4 = deck_0 + [_card("DEFILE", "Defile", ctype="Attack", desc="Ethereal. Deal 13 damage.", keywords=[{"name": "Ethereal"}])] * 4
        sc0 = de.evaluate_card(eid, deck=deck_0, character="Necrobinder")
        sc4 = de.evaluate_card(eid, deck=deck_4, character="Necrobinder")
        self.assertGreater(sc4, sc0 + 25.0)

    def test_11_permanent_scaling_genetic_algorithm_the_scythe_and_goopy(self):
        # Genetic Algorithm must NOT be penalized on 0-dmg turn AND should play before lethal!
        ga = _card("GENETIC_ALGORITHM", "Genetic Algorithm", ctype="Skill", cost=1, desc="Gain 1 Block. Permanently increase this card's Block by 3. Exhaust.", idx=0, keywords=[{"name": "Exhaust"}])
        self.assertFalse(ce._is_pure_temp_mitigation_exhaust_skill(ga, {}))
        p = {"hp": 60, "max_hp": 75, "block": 0, "status": [], "relics": []}
        act0, _ = _beam([ga], p, [_enemy(hp=50, dmg=0)], energy=2)
        self.assertIn("Genetic Algorithm", act0[3])

        # Lethal turn with spare energy: play Genetic Algorithm BEFORE lethal Strike!
        stk = _card("STRIKE_DEFECT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1, target_type="AnyEnemy")
        act_l, _ = _beam([stk, ga], p, [_enemy(hp=5, dmg=0)], energy=2)
        self.assertEqual(len(act_l[3]), 2, f"Expected Genetic Algorithm + Strike lethal, got {act_l[3]}")
        self.assertEqual(act_l[3][0], "Genetic Algorithm")

        # The Scythe: prioritized over generic Strike on lethal turn to gain permanent +5 damage!
        scy = _card("THE_SCYTHE", "The Scythe", ctype="Attack", cost=2, desc="Deal 13 damage. Permanently increase this card's damage by 5. Exhaust.", idx=0, target_type="AnyEnemy", keywords=[{"name": "Exhaust"}])
        stk2 = _card("STRIKE_NECROBINDER", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1, target_type="AnyEnemy")
        act_sc, _ = _beam([stk2, scy], p, [_enemy(hp=5, dmg=0)], energy=3)
        self.assertTrue(act_sc[3] and act_sc[3][0].startswith("The Scythe"), f"Expected The Scythe lethal for permanent +5 dmg, got {act_sc[3]}")

        # Goopy Defend: played even on non-attacking high-HP turn (>40 EHP)!
        goopy_d = _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block. Exhaust.", idx=0, enchantment="GOOPY", keywords=[{"name": "Exhaust"}])
        act_g, _ = _beam([goopy_d], p, [_enemy(hp=80, dmg=0)], energy=2)
        self.assertIn("Defend", act_g[3])

    def test_12_show_off_permanent_aim_sequencing(self):
        # Show Off must NOT be penalized on 0-dmg turn and should precede a lethal Arrow Shot!
        so = _card("SHOW_OFF", "Show Off", ctype="Skill", cost=0, desc="Gain 5 Aim. If your next Shot kills an enemy, permanently increase this card's Aim by 3. Exhaust.", idx=0, keywords=[{"name": "Aim"}, {"name": "Exhaust"}])
        self.assertFalse(ce._is_pure_temp_mitigation_exhaust_skill(so, {}))
        shot = _card("FOOLISH_SHOT", "Foolish Shot", ctype="Attack", cost=1, desc="Shoot an Arrow to deal 6 damage.", idx=1, target_type="AnyEnemy", keywords=[{"name": "Shoot"}])
        stk = _card("STRIKE_FOOL", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2, target_type="AnyEnemy")
        p = {"hp": 60, "max_hp": 70, "block": 0, "status": [], "relics": [], "character": "Fool", "arrows": 2}
        act_so, _ = _beam([stk, shot, so], p, [_enemy(hp=6, dmg=0)], energy=2)
        self.assertEqual(len(act_so[3]), 2, f"Expected Show Off -> Foolish Shot lethal, got {act_so[3]}")
        self.assertEqual(act_so[3][0], "Show Off")
        self.assertTrue(act_so[3][1].startswith("Foolish Shot"))

    def test_13_post_combat_powers_royalties_and_forbidden_grimoire(self):
        # Act 1 monster lethal: play Royalties / Forbidden Grimoire BEFORE lethal Strike!
        roy = _card("ROYALTIES", "Royalties", ctype="Power", cost=1, desc="At the end of combat, gain 30 Gold.", idx=0)
        fg = _card("FORBIDDEN_GRIMOIRE", "Forbidden Grimoire", ctype="Power", cost=2, desc="At the end of combat, you may remove a card from your Deck. Eternal.", idx=0)
        stk = _card("STRIKE_REGENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1, target_type="AnyEnemy")
        p = {"hp": 60, "max_hp": 75, "block": 0, "status": [], "relics": []}
        det = {}
        act_r = ce.beam_search_best_turn_action(
            hand=[stk, roy], energy=2, stars=0, player=p, alive_enemies=[_enemy(hp=5, dmg=0)],
            enemy_threats={"e0": 0}, enemy_priority_fn=lambda e: 100, is_minion_fn=lambda e: False,
            effective_block=0, hand_status_dmg=0, _out_details=det,
            combat_state={"act": 1, "room_type": "monster"}, _disable_crn=True,
        )
        self.assertEqual(act_r[3][0], "Royalties")
        act_fg = ce.beam_search_best_turn_action(
            hand=[stk, fg], energy=3, stars=0, player=p, alive_enemies=[_enemy(hp=5, dmg=0)],
            enemy_threats={"e0": 0}, enemy_priority_fn=lambda e: 100, is_minion_fn=lambda e: False,
            effective_block=0, hand_status_dmg=0, _out_details={},
            combat_state={"act": 2, "room_type": "elite"}, _disable_crn=True,
        )
        self.assertEqual(act_fg[3][0], "Forbidden Grimoire")

        # Act 3 Final Boss: do NOT waste energy on Royalties/Forbidden Grimoire!
        act_fb = ce.beam_search_best_turn_action(
            hand=[roy], energy=1, stars=0, player=p, alive_enemies=[_enemy(hp=200, dmg=0)],
            enemy_threats={"e0": 0}, enemy_priority_fn=lambda e: 100, is_minion_fn=lambda e: False,
            effective_block=0, hand_status_dmg=0, _out_details={},
            combat_state={"act": 3, "room_type": "boss"}, _disable_crn=True,
        )
        self.assertEqual(act_fb[3], [])

    def test_14_brightest_flame_max_hp_cost_guard(self):
        # Stage 1 MUST NOT auto-fire Brightest Flame!
        bf = _card("BRIGHTEST_FLAME", "Brightest Flame", ctype="Skill", cost=0, desc="Gain [colorless_energy_icon.png][colorless_energy_icon.png]. Draw 2 cards. Lose 2 Max HP.", idx=0)
        p = {"hp": 70, "max_hp": 75, "block": 0, "status": [], "relics": [], "draw_pile": [_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", desc="Deal 6 damage.")] * 5}
        played = []
        s1 = ce._handle_combat_stage1_accelerators(
            hand=[bf], player=p, battle={}, rem_card_plays=None, energy=3, stars=0,
            effective_block=0, orbs=[], orb_empty_slots=0, has_enrage_enemy=False,
            alive_enemies=[_enemy(hp=40, dmg=0)], attack_target=_enemy(hp=40, dmg=0),
            target_id="e0", target_thorns=0, hp=70, has_awake_enemy=True,
            harvest_guard={}, can_stall_zero=True,
            play_card_safely_fn=lambda c, t: played.append(c["id"]) or True,
            api_post_fn=lambda x: {"status": "ok"}, log_fn=lambda m: None, should_sleep=False,
        )
        self.assertFalse(s1)
        self.assertEqual(played, [])

        # Beam Search: on a 0-dmg lethal turn where Strike already kills, refuse to burn -2 Max HP with Brightest Flame!
        stk = _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1, target_type="AnyEnemy")
        act_bf, _ = _beam([bf, stk], p, [_enemy(hp=5, dmg=0)], energy=2)
        self.assertEqual(len(act_bf[3]), 1)
        self.assertTrue(act_bf[3][0].startswith("Strike"))

        # Beam Search: when 20 incoming dmg requires extra energy to play a 2E Defend (12 Block), Brightest Flame IS used!
        big_blk = _card("IMPERVIOUS", "Impervious", ctype="Skill", cost=2, desc="Gain 30 Block. Exhaust.", idx=1, keywords=[{"name": "Exhaust"}])
        act_bf2, det_bf2 = _beam([bf, big_blk], p, [_enemy(hp=80, dmg=20)], energy=0)
        self.assertEqual(act_bf2[3][0], "Brightest Flame")
        self.assertEqual(det_bf2.get("best_unblocked"), 0)

    def test_15_conqueror_blocked_by_enemy_artifact(self):
        # sts2.dll ConquerorPower is PowerType.Debuff -> blocked by 1 Artifact (no 2x Sovereign Blade!).
        conq = _card("CONQUEROR", "Conqueror", ctype="Skill", cost=1, desc="Forge 3. Sovereign Blade deals double damage to the enemy this turn.", idx=0, target_type="AnyEnemy")
        sb = _card("SOVEREIGN_BLADE", "Sovereign Blade", ctype="Attack", cost=2, desc="Retain. Deal 15 damage.", idx=1, target_type="AnyEnemy")
        p = {"hp": 60, "max_hp": 75, "block": 0, "status": [], "relics": [], "character": "Regent"}
        # Enemy has 30 HP + 1 Artifact: Conqueror strips Artifact (does NOT double!), so 15+3=18 < 30 -> NOT lethal!
        en_art = _enemy(hp=30, dmg=0)
        en_art["status"] = [{"id": "ARTIFACT", "name": "Artifact", "amount": 1}]
        _, det_art = _beam([conq, sb], p, [en_art], energy=3)
        self.assertFalse(det_art.get("has_guaranteed_lethal"), "Conqueror on 1-Artifact enemy must NOT claim 2x lethal")
        # Without Artifact: Conqueror + Sovereign Blade deals (15+3)*2 = 36 >= 30 -> guaranteed lethal!
        en_clean = _enemy(hp=30, dmg=0)
        _, det_clean = _beam([conq, sb], p, [en_clean], energy=3)
        self.assertTrue(det_clean.get("has_guaranteed_lethal"), "Conqueror on clean enemy MUST claim 2x lethal")


if __name__ == "__main__":
    unittest.main()

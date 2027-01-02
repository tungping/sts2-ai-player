"""Regression tests for STS2 v0.115.0 ΔBeam Potion Engine & Duplication/Gigantification Beam hooks (1b)."""

import os
import unittest
from unittest.mock import patch

from sts2_auto.core import combat_engine as ce
from sts2_auto.state import reset_run_history


def _card(cid, name, ctype="Attack", cost=1, desc="", idx=0, target_type="AnyEnemy", upgraded=False):
    return {
        "index": idx,
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": str(cost),
        "star_cost": 0,
        "can_play": True,
        "is_upgraded": upgraded,
        "target_type": target_type,
        "description": desc,
    }


def _enemy(eid, name, hp=80, dmg=10, hits=1, statuses=None):
    lbl = f"{dmg}x{hits}" if hits > 1 else str(dmg)
    return {
        "entity_id": eid,
        "id": eid,
        "name": name,
        "hp": hp,
        "max_hp": hp,
        "block": 0,
        "is_alive": True,
        "intents": ([{"type": "Attack", "label": lbl, "damage": dmg, "hits": hits}] if dmg > 0 else [{"type": "Buff", "label": "Buff"}]),
        "status": list(statuses or []),
    }


class TestPotionDBeamV1(unittest.TestCase):
    def setUp(self):
        reset_run_history()

    def tearDown(self):
        reset_run_history()

    def _run_pot(
        self,
        *,
        potions,
        enemies,
        hand,
        relics=None,
        hp=60,
        max_hp=80,
        block=0,
        energy=3,
        round_num=1,
        stype="elite",
        act=2,
        floor=24,
        character="Ironclad",
        allow_proactive=True,
    ):
        posted = []
        en_threats = {}
        for e in enemies:
            it0 = (e.get("intents") or [{}])[0]
            en_threats[e["entity_id"]] = int(it0.get("damage") or 0) * int(it0.get("hits") or 1)
        tot_inc = sum(en_threats.values())
        unblk = max(0, tot_inc - block)
        state = {
            "state_type": stype,
            "act": act,
            "floor": floor,
            "battle": {"round": round_num, "is_play_phase": True, "enemies": enemies},
            "player": {
                "character": character,
                "hp": hp,
                "max_hp": max_hp,
                "block": block,
                "energy": energy,
                "stars": 0,
                "max_potion_slots": 3,
                "hand": hand,
                "draw_pile": [],
                "discard_pile": [],
                "exhaust_pile": [],
                "status": [],
                "relics": list(relics or []),
                "potions": list(potions),
            },
        }
        with patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0", "STS2_POTION_DBEAM_V1": "1"}):
            res = ce._decide_combat_potions(
                state=state,
                player=state["player"],
                alive_enemies=enemies,
                attack_target=enemies[0],
                target_id=enemies[0]["entity_id"],
                hand=hand,
                energy=energy,
                stars=0,
                unblocked=unblk,
                effective_block=block,
                hand_status_dmg=0,
                round_num=round_num,
                is_dps_race=False,
                has_enrage_enemy=False,
                has_fogmog_alive=False,
                can_attack=True,
                is_lethal_primary=False,
                yield_for_agent=False,
                allow_proactive_potions=allow_proactive,
                session_cache=None,
                api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
                enemy_priority_fn=lambda _e: 10,
                is_minion_fn=lambda _e: False,
                enemy_threats=en_threats,
                enemy_will_die_before_attack_fn=lambda e: int(e.get("hp") or 0) <= 0,
                _should_sleep=False,
            )
        return res, posted

    def test_01_duplication_power_plays_heavy_card_first(self):
        # With DUPLICATION_POWER=1, 3E, hand has Strike (6 dmg, 1E) + Bludgeon (32 dmg, 2E) vs 70 HP enemy:
        # Must play Bludgeon FIRST (64 dmg) + Strike (6 dmg) = 70 lethal!
        hand = [
            _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0),
            _card("BLUDGEON", "Bludgeon", ctype="Attack", cost=2, desc="Deal 32 damage.", idx=1),
        ]
        en = _enemy("E0", "Target", hp=70, dmg=0)
        state = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [en]},
            "player": {
                "character": "IRONCLAD",
                "hp": 60,
                "max_hp": 80,
                "block": 0,
                "energy": 3,
                "stars": 0,
                "hand": hand,
                "draw_pile": [],
                "discard_pile": [],
                "exhaust_pile": [],
                "status": [{"id": "DUPLICATION_POWER", "name": "Duplication", "amount": 1}],
                "relics": [],
            },
        }
        with patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"}):
            adv = ce.build_combat_advisor(state)
        played = [s["card_id"] for s in adv["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(played[0], "BLUDGEON")
        self.assertTrue(adv["has_guaranteed_lethal"])

    def test_02_gigantification_power_plays_heavy_attack_first_without_double_count(self):
        # Live telemetry already bakes 3x into card damage (Strike shows 18, Bludgeon shows 96).
        # Playing Strike first consumes Gigantification -> Bludgeon drops back to 32 (total 50).
        # Playing Bludgeon first keeps 96 -> Strike drops back to 6 (total 102 lethal vs 100 HP)!
        hand = [
            _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 18 damage.", idx=0),
            _card("BLUDGEON", "Bludgeon", ctype="Attack", cost=2, desc="Deal 96 damage.", idx=1),
        ]
        en = _enemy("E0", "Boss", hp=100, dmg=0)
        state = {
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [en]},
            "player": {
                "character": "IRONCLAD",
                "hp": 60,
                "max_hp": 80,
                "block": 0,
                "energy": 3,
                "stars": 0,
                "hand": hand,
                "draw_pile": [],
                "discard_pile": [],
                "exhaust_pile": [],
                "status": [{"id": "GIGANTIFICATION_POWER", "name": "Gigantification", "amount": 1}],
                "relics": [],
            },
        }
        with patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"}):
            adv = ce.build_combat_advisor(state)
        played = [s["card_id"] for s in adv["recommended_sequence"] if s["action"] == "play_card"]
        self.assertEqual(played[0], "BLUDGEON")
        self.assertTrue(adv["has_guaranteed_lethal"])

    def test_03_shackling_potion_fires_on_multihit_and_holds_on_chip(self):
        shackle = {
            "slot": 0, "id": "SHACKLING_POTION", "name": "Shackling Potion",
            "description": "ALL enemies lose 7 Strength this turn.", "can_use_in_combat": True, "target_type": "AllEnemies",
        }
        hand = [_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0)]
        # Multi-hit 7x5 = 35 dmg -> Shackling saves ALL 35 HP!
        res_hi, posted_hi = self._run_pot(potions=[shackle], enemies=[_enemy("E0", "Multi", hp=120, dmg=7, hits=5)], hand=hand, stype="elite")
        self.assertTrue(res_hi)
        self.assertEqual(posted_hi[0]["slot"], 0)

        # Single chip 7x1 = 7 dmg in Elite -> hold Shackling Potion for a big multi-hit turn!
        reset_run_history()
        res_lo, posted_lo = self._run_pot(potions=[shackle], enemies=[_enemy("E0", "Chip", hp=120, dmg=7, hits=1)], hand=hand, stype="elite")
        self.assertIsNone(res_lo)
        self.assertEqual(posted_lo, [])

    def test_04_fire_potion_and_weak_potion_smart_non_primary_targeting(self):
        # E0 is primary target (100 HP, Buffing 0 dmg); E1 is 18 HP attacking for 22 dmg!
        # Fire Potion (20 dmg) MUST target E1 to kill it and prevent 22 HP damage!
        fire_pot = {
            "slot": 0, "id": "FIRE_POTION", "name": "Fire Potion",
            "description": "Deal 20 damage.", "can_use_in_combat": True, "target_type": "AnyEnemy",
        }
        e0 = _enemy("E0", "Boss", hp=100, dmg=0)
        e1 = _enemy("E1", "Attacker", hp=18, dmg=22)
        hand = [_card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self")]
        res, posted = self._run_pot(potions=[fire_pot], enemies=[e0, e1], hand=hand, energy=1, stype="elite")
        self.assertTrue(res)
        self.assertEqual(posted[0]["target"], "E1", "Fire Potion must snipe 18-HP 22-dmg attacker E1, not buffing E0")

        # Weak Potion: E0 has Artifact + 0 dmg, E1 attacks for 36 dmg without Artifact -> MUST target E1!
        reset_run_history()
        weak_pot = {
            "slot": 0, "id": "WEAK_POTION", "name": "Weak Potion",
            "description": "Apply 3 Weak.", "can_use_in_combat": True, "target_type": "AnyEnemy",
        }
        e0_art = _enemy("E0", "Artifact", hp=100, dmg=0, statuses=[{"id": "ARTIFACT_POWER", "amount": 2}])
        e1_atk = _enemy("E1", "Nuker", hp=100, dmg=36)
        res_w, posted_w = self._run_pot(potions=[weak_pot], enemies=[e0_art, e1_atk], hand=hand, energy=1, stype="elite")
        self.assertTrue(res_w)
        self.assertEqual(posted_w[0]["target"], "E1", "Weak Potion must target 36-dmg Nuker E1, dodging E0's Artifact")

    def test_05_fortifier_waits_for_block_cards_then_triples(self):
        fort = {
            "slot": 0, "id": "FORTIFIER", "name": "Fortifier",
            "description": "Triple your Block.", "can_use_in_combat": True, "target_type": "AnyPlayer",
        }
        # Hand has 2x Defend (10 block), current block=6, incoming=30 -> tripling now gives 18 (12 unblk),
        # so Fortifier should wait until after playing Defends!
        hand_with_def = [
            _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self"),
            _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self"),
        ]
        res_wait, posted_wait = self._run_pot(
            potions=[fort], enemies=[_enemy("E0", "Brute", hp=100, dmg=30)], hand=hand_with_def, block=6, energy=2, stype="elite"
        )
        self.assertIsNone(res_wait, "Fortifier should wait until hand Block cards are played when block*3 < incoming")

        # After playing Defends (block=16, no block cards left, incoming=30): NOW Fortifier triples 16->48 and blocks all 30!
        reset_run_history()
        hand_no_def = [_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0)]
        res_fire, posted_fire = self._run_pot(
            potions=[fort], enemies=[_enemy("E0", "Brute", hp=100, dmg=30)], hand=hand_no_def, block=16, energy=1, stype="elite"
        )
        self.assertTrue(res_fire)
        self.assertEqual(posted_fire[0]["slot"], 0)

    def test_06_reptile_trinket_turns_defensive_potion_into_lethal_save(self):
        # Player at 10 HP vs 30 dmg enemy with 15 HP! Hand has 2x Strike (6 dmg each = 12 dmg, short of 15 lethal!).
        # Block Potion alone (+12 Block) leaves 18 unblocked >= 10 HP (STILL DEAD!).
        # WITH REPTILE_TRINKET (+3 Str on potion use), 2x Strike becomes 9+9=18 dmg -> KILLS 15-HP enemy -> 0 unblocked -> SAVES LIFE!
        blk_pot = {
            "slot": 0, "id": "BLOCK_POTION", "name": "Block Potion",
            "description": "Gain 12 Block.", "can_use_in_combat": True, "target_type": "AnyPlayer",
        }
        hand = [
            _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0),
            _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
        ]
        res, posted = self._run_pot(
            potions=[blk_pot],
            enemies=[_enemy("E0", "Killer", hp=15, dmg=30)],
            hand=hand,
            relics=[{"id": "REPTILE_TRINKET"}],
            hp=10,
            energy=2,
            stype="monster",
            allow_proactive=False,
        )
        self.assertTrue(res)
        self.assertEqual(posted[0]["slot"], 0)

    def test_07_belt_buckle_boosts_last_potion_and_reservation_price_relics(self):
        from sts2_auto.core import potion_engine as pe

        fire = {"slot": 0, "id": "FIRE_POTION", "name": "Fire Potion", "description": "Deal 20 damage.", "can_use_in_combat": True}
        kw = dict(
            stype="monster", act_num=2, floor_num=20, hp_pct=0.80, potions_full=True,
            has_delicate_frond=False, is_frond_protected=False, has_sozu=False,
            has_white_beast=False, has_petrified_toad=False, has_alchemize=False,
            is_near_boss=False, is_final_boss=False,
        )
        res_normal = pe.compute_reservation_hp_cost(fire, 70, **kw)
        res_sozu = pe.compute_reservation_hp_cost(fire, 70, **{**kw, "has_sozu": True})
        res_wbs = pe.compute_reservation_hp_cost(fire, 70, **{**kw, "has_white_beast": True})
        res_final = pe.compute_reservation_hp_cost(fire, 70, **{**kw, "stype": "boss", "act_num": 3, "floor_num": 50, "is_final_boss": True})
        self.assertGreater(res_sozu, res_normal, "Sozu must raise potion reservation price")
        self.assertLess(res_wbs, res_normal, "White Beast Statue with full belt must lower reservation price")
        self.assertLess(res_final, res_wbs, "Act 3 Final Boss must have the lowest future-floor reservation price")

    def test_08_lethal_save_prefers_cheaper_potion_over_ghost_in_a_jar(self):
        # Player at 10 HP vs 15 dmg (5 dmg lethal!). Both Block Potion (12 blk -> 3 unblk, survives!)
        # and Ghost in a Jar (1 dmg -> survives!) save life; must drink cheaper Block Potion, NOT Ghost in a Jar!
        pots = [
            {"slot": 0, "id": "GHOST_IN_A_JAR", "name": "Ghost in a Jar", "description": "Gain 1 Intangible.", "can_use_in_combat": True, "target_type": "AnyPlayer"},
            {"slot": 1, "id": "BLOCK_POTION", "name": "Block Potion", "description": "Gain 12 Block.", "can_use_in_combat": True, "target_type": "AnyPlayer"},
        ]
        hand = [_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0)]
        res, posted = self._run_pot(
            potions=pots, enemies=[_enemy("E0", "Brute", hp=80, dmg=15)], hand=hand, hp=10, energy=1, stype="elite", allow_proactive=False
        )
        self.assertTrue(res)
        self.assertEqual(posted[0]["slot"], 1, "Must save Ghost in a Jar when cheaper Block Potion already prevents lethal")

    def test_09_speed_and_flex_potions_apply_live_turn0_sim_deltas(self):
        # Speed Potion (+5 Dex this turn): 2x Defend goes from 10 Block -> 20 Block, saving 10 HP vs 20 incoming dmg!
        speed = {
            "slot": 0, "id": "SPEED_POTION", "name": "Speed Potion",
            "description": "Gain 5 Dexterity. At the end of your turn, lose 5 Dexterity.",
            "can_use_in_combat": True, "target_type": "AnyPlayer",
        }
        hand_def = [
            _card("DEFEND_FOOL", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self"),
            _card("DEFEND_FOOL", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self"),
        ]
        res_sp, posted_sp = self._run_pot(
            potions=[speed], enemies=[_enemy("E0", "Elite", hp=100, dmg=20)], hand=hand_def, energy=2, stype="elite", character="Fool"
        )
        self.assertTrue(res_sp, "Speed Potion must fire via _sim_dex_delta saving 10 HP on 2x Defend")
        self.assertEqual(posted_sp[0]["slot"], 0)

        # Flex Potion (+5 Str this turn): 3x Strike goes from 18 dmg -> 33 dmg, killing 32-HP attacker!
        reset_run_history()
        flex = {
            "slot": 0, "id": "FLEX_POTION", "name": "Flex Potion",
            "description": "Gain 5 Strength. At the end of your turn, lose 5 Strength.",
            "can_use_in_combat": True, "target_type": "AnyPlayer",
        }
        hand_atk = [
            _card("STRIKE_FOOL", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0),
            _card("STRIKE_FOOL", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
            _card("STRIKE_FOOL", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2),
        ]
        res_fl, posted_fl = self._run_pot(
            potions=[flex], enemies=[_enemy("E0", "Elite", hp=32, dmg=18)], hand=hand_atk, energy=3, stype="elite", character="Fool"
        )
        self.assertTrue(res_fl, "Flex Potion must fire via _sim_str_delta turning 3x Strike into 33-dmg lethal")
        self.assertEqual(posted_fl[0]["slot"], 0)

    def test_10_precision_potion_aim_delta_and_petrified_toad_rock(self):
        # Precision Potion (+21 Aim): boosts Foolish Shot (+21 dmg -> 27 dmg, killing 25-HP attacking enemy!)
        prec = {
            "slot": 0, "id": "PRECISION_POTION", "name": "Precision Potion",
            "description": "Gain 21 Aim.", "can_use_in_combat": True, "target_type": "AnyPlayer",
        }
        hand_sh = [_card("FOOLISH_SHOT", "Foolish Shot", ctype="Attack", cost=1, desc="Shoot an Arrow. Deal 6 damage.", idx=0)]
        res_pr, posted_pr = self._run_pot(
            potions=[prec], enemies=[_enemy("E0", "Elite", hp=25, dmg=16)], hand=hand_sh, energy=1, stype="elite", character="Fool"
        )
        self.assertTrue(res_pr, "Precision Potion must apply _sim_aim_delta to kill 25-HP attacker with Foolish Shot")

        # Petrified Toad: Potion-Shaped Rock regenerates next combat -> throw freely in Monster fight!
        reset_run_history()
        rock = {
            "slot": 0, "id": "POTION_SHAPED_ROCK", "name": "Potion-Shaped Rock",
            "description": "Deal 15 damage.", "can_use_in_combat": True, "target_type": "AnyEnemy",
        }
        hand_def = [_card("DEFEND_REGENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self")]
        res_rk, posted_rk = self._run_pot(
            potions=[rock], enemies=[_enemy("E0", "Mob", hp=40, dmg=12)], hand=hand_def,
            relics=[{"id": "PETRIFIED_TOAD"}], energy=1, stype="monster", character="Regent"
        )
        self.assertTrue(res_rk, "Free Potion-Shaped Rock with Petrified Toad should be thrown proactively")


if __name__ == "__main__":
    unittest.main()

"""
Isolated regression unit tests for the 10 live-play bugs recorded during
Act 2 & Act 3 (v0.115.0, Seed 0JEEPY4J387L).
"""

import os
import tempfile
import unittest
from unittest.mock import patch

from sts2_auto.core import combat_engine, event_engine
from sts2_auto.core.combat_engine import (
    build_combat_advisor,
    compute_poison_turn_damage,
)
from sts2_auto.core.session_cache import SessionCache
from sts2_auto.core.turn_planner import CombatSequenceExecutor
from sts2_auto.state import reset_run_history


def _make_card(
    cid,
    name,
    ctype="Attack",
    cost=1,
    desc="",
    idx=0,
    target_type="AnyEnemy",
    is_upgraded=False,
    can_play=True,
    keywords=None,
):
    return {
        "index": idx,
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": str(cost),
        "description": desc,
        "target_type": target_type,
        "is_upgraded": is_upgraded,
        "can_play": can_play,
        "keywords": keywords if keywords is not None else [],
    }


def _make_enemy(
    eid,
    name,
    hp,
    max_hp=None,
    dmg=0,
    hits=1,
    block=0,
    statuses=None,
    combat_id=None,
    move_pool=None,
):
    intents = []
    if dmg > 0:
        label = f"{dmg}x{hits}" if hits > 1 else str(dmg)
        intents.append({"type": "Attack", "label": label})
    else:
        intents.append({"type": "Buff", "label": ""})
    e = {
        "entity_id": eid,
        "name": name,
        "hp": hp,
        "max_hp": max_hp if max_hp is not None else hp,
        "block": block,
        "intents": intents,
        "status": statuses if statuses is not None else [],
    }
    if combat_id is not None:
        e["combat_id"] = combat_id
    if move_pool is not None:
        e["move_pool"] = move_pool
    return e


class TestAct2Act3LiveBugfixes(unittest.TestCase):
    def setUp(self):
        reset_run_history()

    def test_01_sandpit_protects_frantic_escape_from_auto_discard(self):
        """Bug #1: Tools of the Trade discard under SANDPIT_POWER=1 must NOT discard Frantic Escape."""
        boss = _make_enemy(
            "THE_INSATIABLE_0",
            "The Insatiable",
            hp=120,
            max_hp=341,
            dmg=15,
            statuses=[{"id": "SANDPIT_POWER", "name": "Sandpit", "amount": 1}],
        )
        cards = [
            _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self"),
            _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
            _make_card(
                "FRANTIC_ESCAPE",
                "Frantic Escape",
                ctype="Status",
                cost=1,
                desc="Get farther away. Increase Sandpit by 1. Increase the cost of this card by 1.",
                idx=2,
                target_type="Self",
            ),
        ]
        state = {
            "state_type": "hand_select",
            "battle": {"round": 8, "is_play_phase": False, "enemies": [boss]},
            "player": {"character": "The Silent", "hp": 30, "max_hp": 70, "block": 0, "energy": 3, "deck": cards},
            "hand_select": {
                "prompt": "Choose a card to discard.",
                "mode": "simple_select",
                "min_select": 1,
                "max_select": 1,
                "cards": cards,
                "selected_cards": [],
                "can_confirm": False,
            },
        }
        posted = []
        with patch("sts2_auto.core.event_engine.log"):
            event_engine.handle_hand_select(
                state,
                api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1],
                yield_for_agent=False,
            )
        self.assertGreaterEqual(len(posted), 1)
        self.assertEqual(posted[0]["action"], "combat_select_card")
        self.assertNotEqual(posted[0]["card_index"], 2)

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_02_vital_spark_tainted_weak_vuln_piercing_wail_and_low_hp_buffer(self):
        """Bug #2: Exact Tainted math with Weak/Vulnerable/Piercing Wail and low-HP next-turn lethal buffer."""
        # R3: Whirlwind 4x3 + Weak 1 + Vital Spark 3; Piercing Wail (-6 Str clamps base to 0, +3 Tainted * 0.75 -> 2x3 = 6 dmg)
        prism_r3 = _make_enemy(
            "INFESTED_PRISM_0",
            "Infested Prism",
            hp=100,
            max_hp=171,
            dmg=4,
            hits=3,
            statuses=[
                {"id": "VITAL_SPARK_POWER", "name": "Vital Spark", "amount": 3},
                {"id": "WEAK_POWER", "name": "Weak", "amount": 1},
            ],
        )
        en_r3 = {
            "id": "INFESTED_PRISM_0",
            "threat": 12,
            "hits": 3,
            "init_weak": 1,
            "weak": 1,
            "vuln": 0,
            "str_up": 0,
            "raw_ref": prism_r3,
        }
        sim_r3 = {"str_down": {"INFESTED_PRISM_0": 6}, "tainted_delta": 3}
        self.assertEqual(
            combat_engine._compute_sim_enemy_threat(en_r3, sim_r3, {"statuses": []}, 0.75),
            6,
        )

        # R5: Jab 25 (17 * 1.5 = 25.5 -> 25) + Player Vuln + Neutralize (newly Weak) + 12 Tainted (2 Skills played)
        # -> floor((17 * 1.5 + 12) * 0.75) = floor(37.5 * 0.75) = 28 dmg; minus 16 Block = 12 unblocked.
        prism_r5 = _make_enemy(
            "INFESTED_PRISM_0",
            "Infested Prism",
            hp=100,
            max_hp=171,
            dmg=25,
            hits=1,
            statuses=[{"id": "VITAL_SPARK_POWER", "name": "Vital Spark", "amount": 6}],
        )
        player_r5 = {"statuses": [{"id": "VULNERABLE_POWER", "name": "Vulnerable", "amount": 1}]}
        en_r5 = {
            "id": "INFESTED_PRISM_0",
            "threat": 25,
            "hits": 1,
            "init_weak": 0,
            "weak": 1,
            "vuln": 0,
            "str_up": 0,
            "raw_ref": prism_r5,
        }
        sim_r5 = {"str_down": {}, "tainted_delta": 12}
        self.assertEqual(
            combat_engine._compute_sim_enemy_threat(en_r5, sim_r5, player_r5, 0.75),
            28,
        )

        # R6: HP 15/70 facing 12 expected next turn -> must prefer 0 unblocked Leg Sweep + 2x Defend over Predator + Leg Sweep (drops to 12)
        prism_r6 = _make_enemy(
            "INFESTED_PRISM_0",
            "Infested Prism",
            hp=70,
            max_hp=171,
            dmg=9,
            hits=1,
            move_pool=[{"name": "Whirlwind", "min_damage": 12, "max_damage": 12, "is_attack": True}],
        )
        # Attach a deterministic next-turn attack forecast via expected damage
        hand_r6 = [
            _make_card("LEG_SWEEP", "Leg Sweep", ctype="Skill", cost=2, desc="Apply 2 Weak. Gain 11 Block.", idx=0),
            _make_card("PREDATOR", "Predator", ctype="Attack", cost=2, desc="Deal 15 damage. Draw 2 cards next turn.", idx=1),
            _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=2, target_type="Self"),
        ]
        with patch.object(
            combat_engine.monster_engine,
            "summarize_enemy_next_turn_forecast",
            return_value={"expected_damage": 12.0, "max_damage": 12, "attack_prob": 1.0},
        ):
            adv_r6 = build_combat_advisor({
                "state_type": "elite",
                "battle": {"round": 6, "is_play_phase": True, "enemies": [prism_r6]},
                "player": {"character": "The Silent", "hp": 15, "max_hp": 70, "block": 0, "energy": 3, "hand": hand_r6},
            })
        rec_cids = [s.get("card_id") for s in adv_r6["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(adv_r6["est_unblocked"], 0)
        self.assertIn("LEG_SWEEP", rec_cids)
        self.assertNotIn("PREDATOR", rec_cids)

    def test_03_obscura_parafright_minion_illusion_lethal(self):
        """Bug #3: The Obscura (9 HP, 29 Poison) + Parafright (MINION_POWER + ILLUSION_POWER) is guaranteed lethal."""
        obscura = _make_enemy(
            "THE_OBSCURA_0",
            "The Obscura",
            hp=9,
            max_hp=120,
            dmg=10,
            statuses=[{"id": "POISON_POWER", "name": "Poison", "amount": 29}],
        )
        parafright = _make_enemy(
            "PARAFRIGHT_0",
            "Parafright",
            hp=25,
            max_hp=25,
            dmg=12,
            statuses=[
                {"id": "MINION_POWER", "name": "Minion", "amount": 1},
                {"id": "ILLUSION_POWER", "name": "Illusion", "amount": 1},
            ],
        )
        hand = [
            _make_card("NEUTRALIZE", "Neutralize", ctype="Attack", cost=0, desc="Deal 3 damage. Apply 1 Weak.", idx=0),
            _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
        ]
        adv = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 7, "is_play_phase": True, "enemies": [obscura, parafright]},
            "player": {"character": "The Silent", "hp": 35, "max_hp": 70, "block": 0, "energy": 3, "hand": hand},
        })
        self.assertTrue(adv["has_guaranteed_lethal"])
        self.assertEqual(adv["est_unblocked"], 0)

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_04_survivor_sly_flick_flack_free_discard_synergy(self):
        """Bug #4: Survivor should discard Flick-Flack (Sly) for free AOE instead of spending 1E to play Flick-Flack."""
        enemy = _make_enemy("DECIMILLIPEDE_0", "Decimillipede", hp=80, max_hp=160, dmg=22)
        hand = [
            _make_card("SURVIVOR", "Survivor", ctype="Skill", cost=1, desc="Gain 8 Block. Discard 1 card.", idx=0, target_type="Self"),
            _make_card(
                "FLICK_FLACK",
                "Flick-Flack",
                ctype="Attack",
                cost=1,
                desc="Sly. Deal 7 damage to ALL enemies.",
                idx=1,
                target_type="AllEnemies",
                keywords=[{"name": "Sly", "description": "If discarded before end of turn, play for free."}],
            ),
            _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=2, target_type="Self"),
            _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=3, target_type="Self"),
        ]
        adv = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [enemy]},
            "player": {"character": "The Silent", "hp": 40, "max_hp": 70, "block": 0, "energy": 3, "hand": hand},
        })
        rec_cids = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("SURVIVOR", rec_cids)
        self.assertEqual(rec_cids.count("DEFEND_SILENT"), 2)
        self.assertNotIn("FLICK_FLACK", rec_cids)
        self.assertEqual(adv["est_unblocked"], 4)  # 22 - (8 + 5 + 5) = 4

    def test_05_intangible_caps_poison_and_prevents_false_lethal(self):
        """Bug #5 [HIGH]: INTANGIBLE_POWER 1 caps Accelerant+ Poison ticks to 1+1+1=3, not 42+41+40=123."""
        self.assertEqual(compute_poison_turn_damage(42, accelerant_amt=2, is_intangible=True), 3)
        self.assertEqual(compute_poison_turn_damage(2, accelerant_amt=5, is_intangible=True), 2)
        self.assertEqual(compute_poison_turn_damage(42, accelerant_amt=2, is_intangible=False), 123)

        boss = _make_enemy(
            "TEST_SUBJECT_0",
            "Test Subject #C12",
            hp=86,
            max_hp=313,
            dmg=12,
            hits=3,
            statuses=[
                {"id": "POISON_POWER", "name": "Poison", "amount": 42},
                {"id": "INTANGIBLE_POWER", "name": "Intangible", "amount": 1},
            ],
        )
        hand = [
            _make_card("ESCAPE_PLAN", "Escape Plan", ctype="Skill", cost=0, desc="Draw 1 card. If you draw a Skill, gain 3 Block.", idx=0, target_type="Self"),
            _make_card("HAZE", "Haze", ctype="Skill", cost=1, desc="Apply 4 Poison to ALL enemies.", idx=1, target_type="AllEnemies"),
            _make_card("LEG_SWEEP", "Leg Sweep", ctype="Skill", cost=2, desc="Apply 2 Weak. Gain 11 Block.", idx=2),
        ]
        adv = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 15, "is_play_phase": True, "enemies": [boss]},
            "player": {
                "character": "The Silent",
                "hp": 23,
                "max_hp": 68,
                "block": 0,
                "energy": 3,
                "statuses": [{"id": "ACCELERANT_POWER", "name": "Accelerant", "amount": 2}],
                "hand": hand,
            },
        })
        self.assertEqual(adv["incoming_damage"], 36)
        self.assertFalse(adv["has_guaranteed_lethal"])
        self.assertGreater(adv["est_unblocked"], 0)
        rec_cids = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("LEG_SWEEP", rec_cids)
        self.assertTrue(any("Intangible" in w for w in adv["warnings"]))

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_06_afterimage_preordering_ornamental_fan_and_bubble_pinpoint(self):
        """Bug #6: Afterimage ordered first, Ornamental Fan counter=2 triggers +4 Block, Bubble Bubble lowers Pinpoint cost."""
        # 6A: Afterimage played before Defend + Deflect grants +1 Block on each (5 + 4 + 1 + 1 = 11)
        enemy = _make_enemy("SCROLL_OF_BITING_0", "Scroll of Biting", hp=40, max_hp=40, dmg=11)
        hand_ai = [
            _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self"),
            _make_card("DEFLECT", "Deflect", ctype="Skill", cost=0, desc="Gain 4 Block.", idx=1, target_type="Self"),
            _make_card("AFTERIMAGE", "Afterimage", ctype="Power", cost=1, desc="Whenever you play a card, gain 1 Block.", idx=2, target_type="Self"),
        ]
        adv_ai = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [enemy]},
            "player": {"character": "The Silent", "hp": 40, "max_hp": 68, "block": 0, "energy": 3, "hand": hand_ai},
        })
        ai_cids = [s.get("card_id") for s in adv_ai["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(ai_cids[0], "AFTERIMAGE")
        self.assertEqual(adv_ai["est_unblocked"], 0)

        # 6B: Ornamental Fan counter=2 grants +4 Block on next Attack
        enemy_fan = _make_enemy("MECHA_KNIGHT_0", "Mecha Knight", hp=100, max_hp=150, dmg=10)
        hand_fan = [
            _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self"),
            _make_card("NEUTRALIZE", "Neutralize", ctype="Attack", cost=0, desc="Deal 3 damage. Apply 1 Weak.", idx=1),
        ]
        adv_fan = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 7, "is_play_phase": True, "enemies": [enemy_fan]},
            "player": {
                "character": "The Silent",
                "hp": 40,
                "max_hp": 68,
                "block": 0,
                "energy": 1,
                "relics": [{"id": "ORNAMENTAL_FAN", "counter": 2}],
                "hand": hand_fan,
            },
        })
        self.assertEqual(adv_fan["est_unblocked"], 0)

        # 6C: Bubble Bubble is not pruned when Pinpoint is in hand + Afterimage is active even if enemy has 0 Poison
        enemy_bb = _make_enemy("SCROLL_OF_BITING_0", "Scroll of Biting", hp=40, max_hp=40, dmg=2)
        hand_bb = [
            _make_card("BUBBLE_BUBBLE", "Bubble Bubble", ctype="Skill", cost=1, desc="If the enemy has Poison, apply 9 Poison.", idx=0),
            _make_card("PINPOINT", "Pinpoint", ctype="Attack", cost=2, desc="Deal 15 damage. Costs 1 less [silent_energy_icon.png] for each Skill played this turn.", idx=1),
        ]
        adv_bb = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [enemy_bb]},
            "player": {
                "character": "The Silent",
                "hp": 40,
                "max_hp": 68,
                "block": 0,
                "energy": 2,
                "statuses": [{"id": "AFTERIMAGE_POWER", "name": "Afterimage", "amount": 1}],
                "hand": hand_bb,
            },
        })
        bb_cids = [s.get("card_id") for s in adv_bb["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(bb_cids[:2], ["BUBBLE_BUBBLE", "PINPOINT"])
        self.assertEqual(adv_bb["est_unblocked"], 0)

    def test_07_paper_cuts_echoing_slash_chain_and_withering_presence(self):
        """Bug #7: Paper Cuts penalizes unblocked hits; Echoing Slash chains after softening; Withering Presence injects Wither."""
        # 7A: Paper Cuts 2 -> must choose full block line over taking 2 chip
        scroll_pc = _make_enemy(
            "SCROLL_OF_BITING_0",
            "Scroll of Biting",
            hp=40,
            max_hp=40,
            dmg=10,
            statuses=[{"id": "PAPER_CUTS_POWER", "name": "Paper Cuts", "amount": 2}],
        )
        hand_pc = [
            _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self"),
            _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self"),
            _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2),
        ]
        adv_pc = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [scroll_pc]},
            "player": {"character": "The Silent", "hp": 60, "max_hp": 68, "block": 0, "energy": 2, "hand": hand_pc},
        })
        self.assertEqual(adv_pc["est_unblocked"], 0)
        self.assertTrue(any("Paper Cuts" in w for w in adv_pc["warnings"]))

        # 7B: Echoing Slash+ ordered after softening attacks yields 4-kill chain lethal
        scrolls = [
            _make_enemy("SCROLL_OF_BITING_0", "Scroll A", hp=33, max_hp=33, dmg=6),
            _make_enemy("SCROLL_OF_BITING_1", "Scroll B", hp=26, max_hp=33, dmg=6),
            _make_enemy("SCROLL_OF_BITING_2", "Scroll C", hp=13, max_hp=33, dmg=6),
            _make_enemy("SCROLL_OF_BITING_3", "Scroll D", hp=13, max_hp=33, dmg=6),
        ]
        hand_echo = [
            _make_card("PINPOINT", "Pinpoint", ctype="Attack", cost=0, desc="Deal 15 damage. Costs 1 less [silent_energy_icon.png] for each Skill played this turn.", idx=0),
            _make_card("NEUTRALIZE", "Neutralize", ctype="Attack", cost=0, desc="Deal 3 damage. Apply 1 Weak.", idx=1),
            _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2),
            _make_card("ECHOING_SLASH", "Echoing Slash+", ctype="Attack", cost=1, desc="Deal 13 damage to ALL enemies. Repeat this effect for each enemy killed.", idx=3, target_type="AllEnemies", is_upgraded=True),
        ]
        adv_echo = build_combat_advisor({
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": scrolls},
            "player": {"character": "The Silent", "hp": 40, "max_hp": 68, "block": 0, "energy": 2, "hand": hand_echo},
        })
        echo_cids = [s.get("card_id") for s in adv_echo["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertTrue(adv_echo["has_guaranteed_lethal"])
        self.assertEqual(echo_cids[-1], "ECHOING_SLASH")

        # 7C: Withering Presence = 1 predicts added Wither (3 dmg), and Wither+2 counts as 9 dmg
        aeon = _make_enemy(
            "AEONGLASS_0",
            "Aeonglass",
            hp=200,
            max_hp=300,
            dmg=0,
            statuses=[{"id": "WITHERING_PRESENCE_POWER", "name": "Withering Presence", "amount": 1}],
        )
        hand_wp = [
            _make_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0),
            _make_card("WITHER", "Wither+2", ctype="Status", cost=-2, desc="Unplayable. At the end of your turn, if this is in your Hand, take 9 damage.", idx=1, can_play=False),
        ]
        adv_wp = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [aeon]},
            "player": {"character": "The Silent", "hp": 40, "max_hp": 68, "block": 0, "energy": 1, "hand": hand_wp},
        })
        wp_cids = [s.get("card_id") for s in adv_wp["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(adv_wp["incoming_damage"], 9)
        self.assertEqual(adv_wp["est_unblocked"], 9)  # Refuses to play Strike because it spawns +3 Wither (would be 12)
        self.assertNotIn("STRIKE_SILENT", wp_cids)
        self.assertTrue(any("Withering Presence" in w for w in adv_wp["warnings"]))

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_08_piercing_wail_conservation_enrage_str_and_artifact_strip(self):
        """Bug #8: Piercing Wail not wasted on 0-attack or already-blocked turns; Enrage penalizes Skills; Artifact stripped before Leg Sweep."""
        # 8A: 0-attack enemy turn with Wither in hand must NOT play Piercing Wail
        aeon_r6 = _make_enemy("AEONGLASS_0", "Aeonglass", hp=200, max_hp=300, dmg=0)
        hand_pw0 = [
            _make_card("PIERCING_WAIL", "Piercing Wail", ctype="Skill", cost=1, desc="ALL enemies lose 6 Strength this turn. Exhaust.", idx=0, target_type="AllEnemies", keywords=[{"name": "Exhaust"}]),
            _make_card("WITHER", "Wither", ctype="Status", cost=-2, desc="Unplayable. At the end of your turn, take 3 damage.", idx=1, can_play=False),
        ]
        adv_pw0 = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 6, "is_play_phase": True, "enemies": [aeon_r6]},
            "player": {"character": "The Silent", "hp": 40, "max_hp": 68, "block": 0, "energy": 1, "hand": hand_pw0},
        })
        pw0_cids = [s.get("card_id") for s in adv_pw0["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertNotIn("PIERCING_WAIL", pw0_cids)

        # 8B: Already full-blocked (36 >= 33) must NOT waste Piercing Wail
        mecha = _make_enemy("MECHA_KNIGHT_0", "Mecha Knight", hp=120, max_hp=150, dmg=33)
        hand_pw_blk = [
            _make_card("PIERCING_WAIL", "Piercing Wail", ctype="Skill", cost=1, desc="ALL enemies lose 6 Strength this turn. Exhaust.", idx=0, target_type="AllEnemies", keywords=[{"name": "Exhaust"}]),
        ]
        adv_pw_blk = build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [mecha]},
            "player": {"character": "The Silent", "hp": 40, "max_hp": 68, "block": 36, "energy": 1, "hand": hand_pw_blk},
        })
        pw_blk_cids = [s.get("card_id") for s in adv_pw_blk["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertNotIn("PIERCING_WAIL", pw_blk_cids)

        # 8C: ENRAGE_POWER 3 on non-attack turn penalizes useless Skill spam
        ts_enrage = _make_enemy(
            "TEST_SUBJECT_0",
            "Test Subject #C12",
            hp=111,
            max_hp=111,
            dmg=0,
            statuses=[{"id": "ENRAGE_POWER", "name": "Enrage", "amount": 3}],
        )
        hand_enr = [
            _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self"),
        ]
        adv_enr = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [ts_enrage]},
            "player": {"character": "The Silent", "hp": 68, "max_hp": 68, "block": 0, "energy": 1, "hand": hand_enr},
        })
        enr_cids = [s.get("card_id") for s in adv_enr["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertNotIn("DEFEND_SILENT", enr_cids)

        # 8D: ARTIFACT_POWER 1 orders Deadly Poison BEFORE Leg Sweep so Leg Sweep lands 2 Weak
        aeon_art = _make_enemy(
            "AEONGLASS_0",
            "Aeonglass",
            hp=250,
            max_hp=300,
            dmg=20,
            statuses=[{"id": "ARTIFACT_POWER", "name": "Artifact", "amount": 1}],
        )
        hand_art = [
            _make_card("DEADLY_POISON", "Deadly Poison", ctype="Skill", cost=1, desc="Apply 5 Poison.", idx=0),
            _make_card("LEG_SWEEP", "Leg Sweep", ctype="Skill", cost=2, desc="Apply 2 Weak. Gain 11 Block.", idx=1),
        ]
        adv_art = build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [aeon_art]},
            "player": {"character": "The Silent", "hp": 40, "max_hp": 68, "block": 0, "energy": 3, "hand": hand_art},
        })
        art_cids = [s.get("card_id") for s in adv_art["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(art_cids[:2], ["DEADLY_POISON", "LEG_SWEEP"])

    def test_09_turn_planner_stable_combat_id_on_same_species_death(self):
        """Bug #9: Killing SCROLL_OF_BITING_0 (combat_id=1) when survivor renumbers to _0 still targets combat_id=3."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = SessionCache(cache_path=os.path.join(tmpdir, "session_cache.json"))
            executor = CombatSequenceExecutor()

            e0 = _make_enemy("SCROLL_OF_BITING_0", "Scroll A", hp=5, max_hp=33, dmg=6, combat_id=1)
            e1 = _make_enemy("SCROLL_OF_BITING_1", "Scroll B", hp=33, max_hp=33, dmg=6, combat_id=3)
            hand_step1 = [
                _make_card("PREDATOR", "Predator", ctype="Attack", cost=2, desc="Deal 15 damage. Draw 2 cards next turn.", idx=0),
                _make_card("DEADLY_POISON", "Deadly Poison", ctype="Skill", cost=1, desc="Apply 5 Poison.", idx=1),
            ]
            state1 = {
                "state_type": "monster",
                "run": {"act": 3, "floor": 35},
                "battle": {"round": 4, "is_play_phase": True, "enemies": [e0, e1]},
                "player": {"character": "The Silent", "hp": 40, "max_hp": 68, "energy": 3, "hand": hand_step1},
            }
            cache.set_combat_decision(
                "combat_turn_plan",
                "active",
                {
                    "source": "agent",
                    "round": 4,
                    "steps": [
                        {"action": "play_card", "card_id": "PREDATOR", "target_id": "SCROLL_OF_BITING_0"},
                        {"action": "play_card", "card_id": "DEADLY_POISON", "target_id": "SCROLL_OF_BITING_1"},
                    ],
                },
            )
            posted = []
            with patch("sts2_auto.core.turn_planner.log"):
                res1 = executor.execute_step(state1, api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1], session_cache=cache)
            self.assertEqual(res1["kind"], "STEP")
            self.assertEqual(posted[0]["target"], "1")

            # After e0 dies, old mod version renumbers combat_id=3 to entity_id="SCROLL_OF_BITING_0"
            e1_renumbered = _make_enemy("SCROLL_OF_BITING_0", "Scroll B", hp=33, max_hp=33, dmg=6, combat_id=3)
            state2 = {
                "state_type": "monster",
                "run": {"act": 3, "floor": 35},
                "battle": {"round": 4, "is_play_phase": True, "enemies": [e1_renumbered]},
                "player": {
                    "character": "The Silent",
                    "hp": 40,
                    "max_hp": 68,
                    "energy": 1,
                    "hand": [_make_card("DEADLY_POISON", "Deadly Poison", ctype="Skill", cost=1, desc="Apply 5 Poison.", idx=0)],
                },
            }
            with patch("sts2_auto.core.turn_planner.log"):
                res2 = executor.execute_step(state2, api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1], session_cache=cache)
            self.assertEqual(res2["kind"], "STEP")
            self.assertEqual(posted[1]["target"], "3")

    def test_10_hex_0e_discard_saves_power_and_skill_potion_combat_yield(self):
        """Bug #10: HEX_POWER 0E discard rescues unaffordable Noxious Fumes; in-combat Skill Potion yields COMBAT_GENERATED_CARD_CHOICE."""
        # 10A: HEX_POWER at 0E -> Prepared should discard unaffordable Noxious Fumes (save from Ethereal Exhaust), not Defend
        cards_hex = [
            _make_card("DEFLECT", "Deflect", ctype="Skill", cost=0, desc="Gain 4 Block.", idx=0, target_type="Self"),
            _make_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self"),
            _make_card("NOXIOUS_FUMES", "Noxious Fumes", ctype="Power", cost=1, desc="At the start of your turn, apply 2 Poison to ALL enemies.", idx=2, target_type="Self"),
        ]
        state_hex = {
            "state_type": "hand_select",
            "battle": {
                "round": 3,
                "is_play_phase": False,
                "enemies": [_make_enemy("SPECTRAL_KNIGHT_0", "Spectral Knight", hp=80, max_hp=100, dmg=10)],
            },
            "player": {
                "character": "The Silent",
                "hp": 40,
                "max_hp": 68,
                "block": 0,
                "energy": 0,
                "statuses": [{"id": "HEX_POWER", "name": "Hex", "amount": 1}],
                "deck": cards_hex,
            },
            "hand_select": {
                "prompt": "Choose a card to discard.",
                "mode": "simple_select",
                "min_select": 1,
                "max_select": 1,
                "cards": cards_hex,
                "selected_cards": [],
                "can_confirm": False,
            },
        }
        posted_hex = []
        with patch("sts2_auto.core.event_engine.log"):
            event_engine.handle_hand_select(
                state_hex,
                api_post_fn=lambda p: (posted_hex.append(dict(p)), {"status": "ok"})[1],
                yield_for_agent=False,
            )
        self.assertEqual(posted_hex[0], {"action": "combat_select_card", "card_index": 2})

        # 10B: In-combat Skill Potion card_select with player.hand (even without battle key) yields COMBAT_GENERATED_CARD_CHOICE
        skill_choices = [
            _make_card("PREPARED", "Prepared", ctype="Skill", cost=0, desc="Draw 1 card. Discard 1 card.", idx=0, target_type="Self"),
            _make_card("DEFLECT", "Deflect", ctype="Skill", cost=0, desc="Gain 4 Block.", idx=1, target_type="Self"),
            _make_card("BACKFLIP", "Backflip", ctype="Skill", cost=1, desc="Gain 5 Block. Draw 2 cards.", idx=2, target_type="Self"),
        ]
        state_pot_cs = {
            "state_type": "card_select",
            "player": {
                "character": "The Silent",
                "hp": 23,
                "max_hp": 68,
                "energy": 2,
                "hand": [_make_card("HAZE", "Haze", ctype="Skill", cost=1, desc="Apply 4 Poison to ALL enemies.", idx=0, target_type="AllEnemies")],
                "deck": skill_choices,
            },
            "card_select": {
                "screen_type": "choose",
                "prompt": "Choose a card.",
                "target_count": 1,
                "cards": skill_choices,
            },
        }
        y = event_engine.handle_card_select(state_pot_cs, api_post_fn=lambda p: {"status": "ok"}, yield_for_agent=True)
        self.assertEqual(y["status"], "YIELD_FOR_AGENT")
        self.assertEqual(y["yield_type"], "COMBAT_GENERATED_CARD_CHOICE")


if __name__ == "__main__":
    unittest.main()

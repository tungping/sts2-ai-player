import os
import sys
import unittest
from unittest.mock import patch

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from sts2_auto.core import combat_engine as ce


def _card(cid, name, ctype="Attack", cost=1, desc="", idx=0, target_type="AnyEnemy", can_play=True, is_upgraded=False, keywords=None):
    return {
        "index": idx,
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": cost,
        "description": desc,
        "target_type": target_type,
        "can_play": can_play,
        "is_upgraded": is_upgraded,
        "upgraded": is_upgraded,
        "keywords": keywords or [],
    }


def _enemy(eid, name, hp, max_hp=None, block=0, dmg=0, hits=1, statuses=None, intent_type="Attack"):
    intents = []
    if dmg > 0:
        lbl = f"{dmg}x{hits}" if hits > 1 else str(dmg)
        intents.append({"type": intent_type, "label": lbl, "damage": dmg, "hits": hits})
    else:
        intents.append({"type": "Buff", "label": ""})
    st_list = list(statuses or [])
    return {
        "entity_id": eid,
        "id": eid,
        "name": name,
        "hp": hp,
        "max_hp": max_hp or hp,
        "block": block,
        "is_dead": hp <= 0,
        "intents": intents,
        "status": st_list,
        "statuses": st_list,
    }


class TestBossCombatFixes(unittest.TestCase):
    def test_insatiable_sandpit_2_and_3_plays_frantic_escape_even_with_ice_cream(self):
        # Exact repro of Act 2 F32 The Insatiable (Sandpit=2, Boss buffing at 257 HP, Ice Cream relic, 1 Energy left)
        boss_sp2 = _enemy(
            "THE_INSATIABLE_0",
            "The Insatiable",
            hp=257,
            max_hp=341,
            dmg=0,
            statuses=[{"id": "SANDPIT", "name": "Sandpit", "amount": 2}],
        )
        hand = [
            _card("FRANTIC_ESCAPE", "Frantic Escape", ctype="Status", cost=1, desc="Get farther away. Increase Sandpit by 1. Increase the cost of this card by 1.", idx=0, target_type="Self"),
            _card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self"),
        ]
        adv = ce.build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [boss_sp2]},
            "player": {
                "character": "SILENT",
                "hp": 46,
                "max_hp": 79,
                "block": 0,
                "energy": 1,
                "relics": [{"id": "ICE_CREAM", "name": "Ice Cream"}],
                "hand": hand,
            },
        })
        cids = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("FRANTIC_ESCAPE", cids)

        # Also Sandpit=3 at 276 HP should proactively play 1-cost Frantic Escape
        boss_sp3 = _enemy(
            "THE_INSATIABLE_0",
            "The Insatiable",
            hp=276,
            max_hp=341,
            dmg=10,
            statuses=[{"id": "SANDPIT", "name": "Sandpit", "amount": 3}],
        )
        hand3 = [
            _card("FRANTIC_ESCAPE", "Frantic Escape", ctype="Status", cost=1, desc="Get farther away. Increase Sandpit by 1. Increase the cost of this card by 1.", idx=0, target_type="Self"),
            _card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
            _card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=2, target_type="Self"),
        ]
        adv3 = ce.build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [boss_sp3]},
            "player": {
                "character": "SILENT",
                "hp": 59,
                "max_hp": 79,
                "block": 0,
                "energy": 2,
                "hand": hand3,
            },
        })
        cids3 = [s.get("card_id") for s in adv3["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("FRANTIC_ESCAPE", cids3)

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_ceremonial_beast_plow_threshold_triggers_stun_over_defends(self):
        # Exact repro of Ceremonial Beast at 183 HP, Plow=160, Strength=6, attacking for 26:
        # Playing Dagger Throw+ (12) + Dagger Spray+ (12) pushes HP to 159 <= 160 -> Stuns (0 dmg) & wipes +6 Str!
        beast = _enemy(
            "CEREMONIAL_BEAST_0",
            "Ceremonial Beast",
            hp=183,
            max_hp=262,
            dmg=26,
            statuses=[
                {"id": "PLOW", "name": "Plow", "amount": 160},
                {"id": "STRENGTH", "name": "Strength", "amount": 6},
            ],
        )
        hand = [
            _card("DAGGER_THROW", "Dagger Throw+", ctype="Attack", cost=1, desc="Deal 12 damage. Draw 1 card. Discard 1 card.", idx=0, is_upgraded=True),
            _card("DAGGER_SPRAY", "Dagger Spray+", ctype="Attack", cost=1, desc="Deal 6 damage to ALL enemies twice.", idx=1, target_type="AllEnemies", is_upgraded=True),
            _card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=2, target_type="Self"),
            _card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=3, target_type="Self"),
        ]
        adv = ce.build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 5, "is_play_phase": True, "enemies": [beast]},
            "player": {
                "character": "SILENT",
                "hp": 58,
                "max_hp": 84,
                "block": 0,
                "energy": 2,
                "hand": hand,
            },
        })
        cids = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("DAGGER_THROW", cids)
        self.assertIn("DAGGER_SPRAY", cids)
        self.assertEqual(adv["est_unblocked"], 0)
        self.assertTrue(any("Plow threshold" in w for w in adv["warnings"]))

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_the_kin_focuses_scaling_follower_with_attacks_but_poison_targets_priest(self):
        priest = _enemy("KIN_PRIEST_2", "Kin Priest", hp=185, max_hp=199, dmg=9)
        follower = _enemy(
            "KIN_FOLLOWER_0",
            "Kin Follower",
            hp=42,
            max_hp=63,
            dmg=8,
            statuses=[
                {"id": "MINION", "name": "Minion", "amount": 1},
                {"id": "STRENGTH", "name": "Strength", "amount": 3},
            ],
        )
        # Direct attack focuses down scaling Kin Follower instead of chipping 185-HP Priest
        adv_atk = ce.build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [follower, priest]},
            "player": {
                "character": "SILENT",
                "hp": 70,
                "max_hp": 77,
                "block": 0,
                "energy": 1,
                "hand": [_card("STRIKE_SILENT", "Strike+", ctype="Attack", cost=1, desc="Deal 9 damage.", idx=0, is_upgraded=True)],
            },
        })
        atk_steps = [s for s in adv_atk["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(len(atk_steps), 1)
        self.assertEqual(atk_steps[0]["target_id"], "KIN_FOLLOWER_0")

        # Non-lethal Poison still targets Kin Priest (preserving Leader-Poison semantics)
        adv_poi = ce.build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [follower, priest]},
            "player": {
                "character": "SILENT",
                "hp": 70,
                "max_hp": 77,
                "block": 0,
                "energy": 1,
                "hand": [_card("DEADLY_POISON", "Deadly Poison", ctype="Skill", cost=1, desc="Apply 5 Poison.", idx=0)],
            },
        })
        poi_steps = [s for s in adv_poi["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(len(poi_steps), 1)
        self.assertEqual(poi_steps[0]["target_id"], "KIN_PRIEST_2")

    def test_proactive_potions_guard_swift_touch_of_insanity_and_slippery(self):
        # 1. Turn 1 non-attacking Boss with 7 cards (all 0/1-cost): must NOT burn Swift Potion or Touch of Insanity!
        beast = _enemy("CEREMONIAL_BEAST_0", "Ceremonial Beast", hp=262, max_hp=262, dmg=0)
        hand7 = [_card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=i, target_type="Self") for i in range(7)]
        pots = [
            {"slot": 0, "id": "SWIFT_POTION", "name": "Swift Potion", "description": "Draw 3 cards.", "can_use_in_combat": True, "target_type": "None"},
            {"slot": 1, "id": "TOUCH_OF_INSANITY", "name": "Touch of Insanity", "description": "Choose a card in your Hand. It is free to play this combat.", "can_use_in_combat": True, "target_type": "None"},
        ]
        called = []
        ce.handle_combat(
            {
                "state_type": "boss",
                "battle": {"round": 1, "is_play_phase": True, "enemies": [beast]},
                "player": {"character": "SILENT", "hp": 79, "max_hp": 84, "block": 0, "energy": 3, "hand": hand7, "potions": pots},
            },
            api_post_fn=lambda p: (called.append(p), {"status": "ok"})[1],
            yield_for_agent=False,
            allow_proactive_potions=True,
        )
        self.assertTrue(all(p.get("action") != "use_potion" for p in called), f"Should not waste potions on T1 buff: {called}")

        # 2. Fire Potion must NOT be thrown into Vantom while SLIPPERY > 0
        vantom = _enemy(
            "VANTOM_0",
            "Vantom",
            hp=183,
            max_hp=183,
            dmg=8,
            statuses=[{"id": "SLIPPERY", "name": "Slippery", "amount": 9}],
        )
        called_v = []
        ce.handle_combat(
            {
                "state_type": "boss",
                "battle": {"round": 1, "is_play_phase": True, "enemies": [vantom]},
                "player": {
                    "character": "SILENT",
                    "hp": 70,
                    "max_hp": 79,
                    "block": 0,
                    "energy": 3,
                    "hand": [_card("STRIKE_SILENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0)],
                    "potions": [
                        {"slot": 0, "id": "FIRE_POTION", "name": "Fire Potion", "description": "Deal 20 damage.", "can_use_in_combat": True, "target_type": "AnyEnemy"}
                    ],
                },
            },
            api_post_fn=lambda p: (called_v.append(p), {"status": "ok"})[1],
            yield_for_agent=False,
            allow_proactive_potions=True,
        )
        self.assertTrue(all(p.get("action") != "use_potion" for p in called_v), f"Must not throw Fire Potion into Slippery: {called_v}")

    def test_precise_cut_sequenced_last_in_beam_search(self):
        # Precise Cut+ deals 2 less damage per other card in hand -> must be played AFTER Dagger Spray+ & Defend!
        beast = _enemy("CEREMONIAL_BEAST_0", "Ceremonial Beast", hp=200, max_hp=262, dmg=10)
        hand = [
            _card("PRECISE_CUT", "Precise Cut+", ctype="Attack", cost=0, desc="Deal 10 damage. Deals 2 less damage for each other card in your Hand.", idx=0, is_upgraded=True),
            _card("DAGGER_SPRAY", "Dagger Spray+", ctype="Attack", cost=1, desc="Deal 6 damage to ALL enemies twice.", idx=1, target_type="AllEnemies", is_upgraded=True),
            _card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=2, target_type="Self"),
            _card("DEFEND_SILENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=3, target_type="Self"),
        ]
        adv = ce.build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [beast]},
            "player": {"character": "SILENT", "hp": 60, "max_hp": 84, "block": 0, "energy": 3, "hand": hand},
        })
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("PRECISE_CUT", played)
        self.assertEqual(played[-1], "PRECISE_CUT", f"Expected PRECISE_CUT last for max hand-shrink damage, got {played}")

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_vantom_slippery_orders_strip_before_bludgeon_and_maximizes_hits(self):
        # 1. With SLIPPERY=1, Strike (1 cost) must be played BEFORE Bludgeon (3 cost) to break Slippery first
        vantom_1 = _enemy(
            "VANTOM_0", "Vantom", hp=173, max_hp=173, dmg=0,
            statuses=[{"id": "SLIPPERY", "name": "Slippery", "amount": 1}],
        )
        hand_1 = [
            _card("BLUDGEON", "Bludgeon", ctype="Attack", cost=3, desc="Deal 32 damage.", idx=0),
            _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
        ]
        adv_1 = ce.build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [vantom_1]},
            "player": {"character": "IRONCLAD", "hp": 70, "max_hp": 80, "block": 0, "energy": 4, "hand": hand_1},
        })
        played_1 = [s.get("card_id") for s in adv_1["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played_1, ["STRIKE_IRONCLAD", "BLUDGEON"], f"Expected Strike before Bludgeon to break Slippery(1), got {played_1}")

        # 2. With SLIPPERY=8, Twin Strike (2 hits) + Strike (1 hit) = 3 stacks stripped beats Bludgeon (1 stack)
        vantom_8 = _enemy(
            "VANTOM_0", "Vantom", hp=173, max_hp=173, dmg=0,
            statuses=[{"id": "SLIPPERY", "name": "Slippery", "amount": 8}],
        )
        hand_8 = [
            _card("BLUDGEON", "Bludgeon", ctype="Attack", cost=3, desc="Deal 32 damage.", idx=0),
            _card("TWIN_STRIKE", "Twin Strike", ctype="Attack", cost=1, desc="Deal 5 damage twice.", idx=1),
            _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2),
        ]
        adv_8 = ce.build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [vantom_8]},
            "player": {"character": "IRONCLAD", "hp": 70, "max_hp": 80, "block": 0, "energy": 3, "hand": hand_8},
        })
        played_8 = [s.get("card_id") for s in adv_8["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("TWIN_STRIKE", played_8)
        self.assertIn("STRIKE_IRONCLAD", played_8)
        self.assertNotIn("BLUDGEON", played_8, f"Expected multi-hit strip over Bludgeon into Slippery(8), got {played_8}")

        # 3. Slippery strip weight must stay subordinate to playing a Power card or blocking heavy incoming damage
        vantom_atk = _enemy(
            "VANTOM_0", "Vantom", hp=173, max_hp=173, dmg=20,
            statuses=[{"id": "SLIPPERY", "name": "Slippery", "amount": 8}],
        )
        hand_prio = [
            _card("INFLAME", "Inflame", ctype="Power", cost=1, desc="Gain 2 Strength.", idx=0, target_type="Self"),
            _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self"),
            _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2),
        ]
        adv_prio = ce.build_combat_advisor({
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [vantom_atk]},
            "player": {"character": "IRONCLAD", "hp": 50, "max_hp": 80, "block": 0, "energy": 2, "hand": hand_prio},
        })
        played_prio = [s.get("card_id") for s in adv_prio["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("INFLAME", played_prio, f"Expected Power card over Strike into Slippery(8), got {played_prio}")
        self.assertIn("DEFEND_IRONCLAD", played_prio, f"Expected Defend over Strike vs 20 incoming dmg into Slippery(8), got {played_prio}")

    def test_vantom_slippery_blocks_false_lethal_and_respects_enemy_block(self):
        # Bludgeon (32) vs 15 HP Vantom with SLIPPERY(8) deals only 1 HP, NOT lethal!
        vantom_low = _enemy(
            "VANTOM_0", "Vantom", hp=15, max_hp=173, dmg=26,
            statuses=[{"id": "SLIPPERY", "name": "Slippery", "amount": 8}],
        )
        hand = [
            _card("BLUDGEON", "Bludgeon", ctype="Attack", cost=3, desc="Deal 32 damage.", idx=0),
            _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self"),
            _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=2, target_type="Self"),
        ]
        player = {"character": "IRONCLAD", "hp": 25, "max_hp": 80, "block": 0, "energy": 3, "hand": hand}
        is_lethal, _, _, _, _ = ce.solve_lethal_knapsack(hand, 3, 0, vantom_low, alive_enemies=[vantom_low], player=player)
        self.assertFalse(is_lethal, "Bludgeon into SLIPPERY(8) must NEVER be marked lethal")

        # Enemy block absorbs hit before Slippery triggers (sts2.dll ModifyHpLostAfterOsty / AfterDamageReceived)
        eff_absorbed, rem_b, next_slip = ce._apply_slippery_cap_to_hits(4, 1, 5, 8)
        self.assertEqual((eff_absorbed, rem_b, next_slip), (4, 1, 8))
        eff_break, rem_b2, next_slip2 = ce._apply_slippery_cap_to_hits(12, 1, 5, 8)
        self.assertEqual((eff_break, rem_b2, next_slip2), (6, 0, 7))

        # Delayed/reactive Skills (The Bomb / God Byrd / Flame Barrier) deal 0 immediate damage on play,
        # and active The Bomb EOT explosion (amount=1) does NOT bypass SLIPPERY to auto-end turn without blocking!
        bomb_card = _card("THE_BOMB", "The Bomb", ctype="Skill", cost=2, desc="At the end of 3 turns, deal 40 damage to ALL enemies.", idx=0, target_type="Self")
        fb_card = _card("FLAME_BARRIER", "Flame Barrier", ctype="Skill", cost=2, desc="Gain 12 Block. Whenever you are attacked this turn, deal 4 damage back.", idx=1, target_type="Self")
        gb_card = _card("GOD_BYRD", "God Byrd", ctype="Skill", cost=1, desc="At the start of your next turn, deal 30 damage to ALL enemies.", idx=2, target_type="Self")
        self.assertEqual(ce.estimate_card_damage(bomb_card, enemy=vantom_low), 0)
        self.assertEqual(ce.estimate_card_damage(fb_card, enemy=vantom_low), 0)
        self.assertEqual(ce.estimate_card_damage(gb_card, enemy=vantom_low), 0)

        inklet_slip = _enemy(
            "INKLET_0", "Inklet", hp=16, max_hp=16, dmg=20,
            statuses=[{"id": "SLIPPERY", "name": "Slippery", "amount": 1}],
        )
        posted_bomb = []
        state_bomb_eot = {
            "state_type": "combat",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [inklet_slip]},
            "player": {
                "character": "IRONCLAD", "hp": 30, "max_hp": 80, "block": 0, "energy": 3,
                "statuses": [{"id": "THE_BOMB", "name": "The Bomb", "amount": 1, "description": "At the end of 1 turn, deal 40 damage to ALL enemies."}],
                "hand": [_card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self")],
            },
        }
        ce.handle_combat(state_bomb_eot, api_post_fn=lambda p: (posted_bomb.append(p), {"status": "ok"})[1])
        self.assertTrue(posted_bomb)
        self.assertEqual(posted_bomb[0].get("action"), "play_card", f"Must block instead of auto-ending turn when SLIPPERY caps The Bomb EOT to 1 HP! Got {posted_bomb}")

    def test_bygone_effigy_slow_power_parsing_ordering_and_lethal(self):
        from sts2_auto.core import monster_engine as me

        self.assertTrue(me.is_known_enemy_status("SLOW"))
        self.assertTrue(me.is_known_enemy_status("SLIPPERY"))

        # Turn start: live STS2_MCP sends DisplayAmount=0; enemy_has_status_present must be True
        effigy_live_0 = _enemy(
            "BYGONE_EFFIGY_0", "Bygone Effigy", hp=132, max_hp=132, dmg=10,
            statuses=[{"id": "SLOW", "name": "Slow", "amount": 0}],
        )
        self.assertFalse(ce.enemy_has_status(effigy_live_0, "SLOW"))
        self.assertTrue(ce.enemy_has_status_present(effigy_live_0, "SLOW"))
        self.assertEqual(ce.get_enemy_slow_stacks(effigy_live_0, player={"cards_played_this_turn": 0}), 0)

        # Live STS2_MCP DisplayAmount=20 -> 2 stacks (+20%)
        effigy_live_20 = _enemy(
            "BYGONE_EFFIGY_0", "Bygone Effigy", hp=132, max_hp=132, dmg=10,
            statuses=[{"id": "SLOW", "name": "Slow", "amount": 20, "description": "Receives 20% more damage"}],
        )
        self.assertEqual(ce.get_enemy_slow_stacks(effigy_live_20), 2)

        # Headless sts2-cli sends static PowerModel.Amount=1 while player tracks cards_played_this_turn
        effigy_headless = _enemy(
            "BYGONE_EFFIGY_0", "Bygone Effigy", hp=132, max_hp=132, dmg=10,
            statuses=[{"id": "SLOW", "name": "Slow", "amount": 1}],
        )
        self.assertEqual(ce.get_enemy_slow_stacks(effigy_headless, player={"cards_played_this_turn": 0}), 0)
        self.assertEqual(ce.get_enemy_slow_stacks(effigy_headless, player={"cards_played_this_turn": 3}), 3)

        # Multiplicative stacking with Vulnerable: 10 * 1.5 * 1.2 = 18
        strike10 = _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 10 damage.", idx=0)
        dmg_slow_vuln = ce.estimate_card_damage(
            strike10, enemy=effigy_live_20, force_vulnerable=True, slow_override=2,
        )
        self.assertEqual(dmg_slow_vuln, 18)

        # Beam Search orders Defends BEFORE Bludgeon to maximize Slow multiplier (32 * 1.2 = 38 vs 32)
        hand_order = [
            _card("BLUDGEON", "Bludgeon", ctype="Attack", cost=3, desc="Deal 32 damage.", idx=0),
            _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self"),
            _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=2, target_type="Self"),
        ]
        adv = ce.build_combat_advisor({
            "state_type": "elite",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [effigy_live_0]},
            "player": {
                "character": "IRONCLAD", "hp": 60, "max_hp": 80, "block": 0, "energy": 5,
                "cards_played_this_turn": 0, "hand": hand_order,
            },
        })
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played, ["DEFEND_IRONCLAD", "DEFEND_IRONCLAD", "BLUDGEON"], f"Expected Defends before Bludgeon against SLOW, got {played}")

        # Knapsack lethal solver uses 0-cost Skill to trigger +10% Slow for exact 35 HP kill with Bludgeon (32 * 1.1 = 35)
        effigy_35 = _enemy(
            "BYGONE_EFFIGY_0", "Bygone Effigy", hp=35, max_hp=132, dmg=15,
            statuses=[{"id": "SLOW", "name": "Slow", "amount": 0}],
        )
        hand_lethal = [
            _card("BLUDGEON", "Bludgeon", ctype="Attack", cost=3, desc="Deal 32 damage.", idx=0),
            _card("RAGE", "Rage", ctype="Skill", cost=0, desc="Whenever you play an Attack this turn, gain 3 Block.", idx=1, target_type="Self"),
        ]
        is_lethal, first_c, max_d, _, _ = ce.solve_lethal_knapsack(
            hand_lethal, 3, 0, effigy_35, alive_enemies=[effigy_35],
            player={"character": "IRONCLAD", "hp": 50, "cards_played_this_turn": 0},
        )
        self.assertTrue(is_lethal, f"Expected Rage -> Bludgeon (35 dmg) to be lethal with SlowPower, got max_d={max_d}")
        self.assertEqual(first_c.get("id"), "RAGE")

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_delayed_and_reactive_skills_beam_utility_without_false_lethal(self):
        # 1. THE_BOMB (2E, 40 AoE in 3 turns): beats 2x Strike vs two healthy enemies when no Block exists,
        #    but NEVER beats blocking heavy incoming damage and NEVER triggers same-turn lethal.
        nib0 = _enemy("NIBBIT_0", "Nibbit", hp=47, max_hp=47, dmg=13)
        nib1 = _enemy("NIBBIT_1", "Nibbit", hp=45, max_hp=45, dmg=13)
        hand_no_blk = [
            _card("THE_BOMB", "The Bomb", ctype="Skill", cost=2, desc="At the end of 3 turns, deal 40 damage to ALL enemies.", idx=0, target_type="Self"),
            _card("STRIKE_NECROBINDER", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
            _card("STRIKE_NECROBINDER", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2),
            _card("DEFILE", "Defile+", ctype="Attack", cost=1, desc="Deal 17 damage.", idx=3, is_upgraded=True),
        ]
        adv_bomb = ce.build_combat_advisor({
            "state_type": "combat",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [nib0, nib1]},
            "player": {"character": "NECROBINDER", "hp": 53, "max_hp": 66, "block": 0, "energy": 3, "hand": hand_no_blk},
        })
        played_bomb = [s.get("card_id") for s in adv_bomb["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("THE_BOMB", played_bomb, f"Expected Beam Search to play THE_BOMB over 2x Strike vs 2 healthy enemies, got {played_bomb}")

        # With incoming damage that can be blocked, Defends beat THE_BOMB
        hand_with_blk = [
            _card("THE_BOMB", "The Bomb", ctype="Skill", cost=2, desc="At the end of 3 turns, deal 40 damage to ALL enemies.", idx=0, target_type="Self"),
            _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self"),
            _card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=2, target_type="Self"),
        ]
        adv_blk = ce.build_combat_advisor({
            "state_type": "combat",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_enemy("MAWLER_0", "Mawler", hp=60, max_hp=60, dmg=18)]},
            "player": {"character": "IRONCLAD", "hp": 35, "max_hp": 80, "block": 0, "energy": 2, "hand": hand_with_blk},
        })
        played_blk = [s.get("card_id") for s in adv_blk["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played_blk, ["DEFEND_IRONCLAD", "DEFEND_IRONCLAD"], f"Expected blocking 18 dmg to beat THE_BOMB, got {played_blk}")

        # 2. GOD_BYRD (0E, 30 AoE start of next turn): Beam Search plays it for free, but knapsack lethal rejects it
        mawler_25 = _enemy("MAWLER_0", "Mawler", hp=25, max_hp=60, dmg=12)
        gb_card = _card("GOD_BYRD", "God Byrd", ctype="Skill", cost=0, desc="At the start of your next turn, deal 30 damage to ALL enemies.", idx=0, target_type="None")
        is_lethal_gb, _, _, _, _ = ce.solve_lethal_knapsack([gb_card], 3, 0, mawler_25, alive_enemies=[mawler_25], player={"character": "IRONCLAD", "hp": 50})
        self.assertFalse(is_lethal_gb, "GOD_BYRD triggers next turn and must never count as same-turn lethal")
        adv_gb = ce.build_combat_advisor({
            "state_type": "combat",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_enemy("MAWLER_0", "Mawler", hp=60, max_hp=60, dmg=0)]},
            "player": {"character": "IRONCLAD", "hp": 60, "max_hp": 80, "block": 0, "energy": 1, "hand": [gb_card]},
        })
        played_gb = [s.get("card_id") for s in adv_gb["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played_gb, ["GOD_BYRD"], f"Expected 0-cost GOD_BYRD to be played, got {played_gb}")


if __name__ == "__main__":
    unittest.main()

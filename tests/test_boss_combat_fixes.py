import os
import sys
import unittest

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


if __name__ == "__main__":
    unittest.main()

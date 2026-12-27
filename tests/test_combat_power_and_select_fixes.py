"""Regression tests for fix/combat-power-select-bugs:
- GAMBLING_CHIP opening optional discard (empty last_played_card_id / last_hand_ids) must discard Strikes/curses, never BIG_BANG
- PHOTON_CUT must route to _TO_DRAW_PILE_TRIGGER_CARDS (never place basic Strike on top of draw pile)
- SUBROUTINE energy refund & Power sequencing in Beam Search
- ORBIT / TYRANNY / SPECTRUM_SHIFT long-fight Power valuation on safe Boss/Elite turns
"""
import io
import json
import os
import tempfile
import unittest

from scripts import headless_sampler as hs
from sts2_auto.core import combat_engine as ce
from sts2_auto.state import set_log_options


def _card(cid, name, ctype="Attack", cost=1, desc="", idx=0, target_type="AnyEnemy", is_upgraded=False):
    return {
        "index": idx,
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": cost,
        "star_cost": 0,
        "can_play": True,
        "target_type": target_type,
        "description": desc,
        "is_upgraded": is_upgraded,
        "keywords": [],
    }


class TestCombatPowerAndSelectFixes(unittest.TestCase):
    def setUp(self):
        set_log_options(stream=io.StringIO(), write_files=False)
        self._td = tempfile.TemporaryDirectory()
        cat_path = os.path.join(self._td.name, "mini_cat.json")
        mini_cat = {
            "cards": {
                "STRIKE_REGENT": {
                    "id": "STRIKE_REGENT", "name": "Strike", "type": "Attack", "rarity": "Basic", "target_type": "AnyEnemy",
                    "base": {"cost": "1", "description": "Deal 6 damage."},
                    "upgraded": {"cost": "1", "description": "Deal 9 damage."},
                },
                "BIG_BANG": {
                    "id": "BIG_BANG", "name": "Big Bang", "type": "Skill", "rarity": "Rare", "target_type": "Self",
                    "base": {"cost": "0", "description": "Draw 1 card. Gain [regent_energy_icon.png]. Gain [star_icon.png]. Forge 5. Exhaust."},
                    "upgraded": {"cost": "0", "description": "Innate. Draw 1 card. Gain [regent_energy_icon.png]. Gain [star_icon.png]. Forge 5. Exhaust."},
                },
                "ORBIT": {
                    "id": "ORBIT", "name": "Orbit", "type": "Power", "rarity": "Uncommon", "target_type": "Self",
                    "base": {"cost": "2", "description": "Every [regent_energy_icon.png][regent_energy_icon.png][regent_energy_icon.png][regent_energy_icon.png] you spend, gain [regent_energy_icon.png]."},
                    "upgraded": {"cost": "1", "description": "Every [regent_energy_icon.png][regent_energy_icon.png][regent_energy_icon.png][regent_energy_icon.png] you spend, gain [regent_energy_icon.png]."},
                },
                "TYRANNY": {
                    "id": "TYRANNY", "name": "Tyranny", "type": "Power", "rarity": "Rare", "target_type": "Self",
                    "base": {"cost": "1", "description": "At the start of your turn, draw 1 card and Exhaust 1 card from your Hand."},
                    "upgraded": {"cost": "1", "description": "Innate. At the start of your turn, draw 1 card and Exhaust 1 card from your Hand."},
                },
            },
            "relics": {},
            "potions": {},
            "enchantments": {},
        }
        with open(cat_path, "w", encoding="utf-8") as fp:
            json.dump(mini_cat, fp)
        self.hydrator = hs.CatalogHydrator(cat_path)

    def tearDown(self):
        self._td.cleanup()

    def test_gambling_chip_does_not_discard_big_bang(self):
        raw_resp = {
            "in_combat": True,
            "room_class": "CombatRoom",
            "min_select": 0,
            "max_select": 999999999,
            "player": {"hp": 70, "max_hp": 80, "character": "Regent", "deck": []},
            "cards": [
                {"index": 0, "id": "CARD.STRIKE_REGENT", "name": "Strike", "cost": 1, "type": "Attack", "rarity": "Basic", "upgraded": False},
                {"index": 1, "id": "CARD.BIG_BANG", "name": "Big Bang", "cost": 0, "type": "Skill", "rarity": "Rare", "upgraded": False},
                {"index": 2, "id": "CARD.ORBIT", "name": "Orbit", "cost": 1, "type": "Power", "rarity": "Uncommon", "upgraded": True},
            ],
        }
        act, idxs = hs.choose_card_select_indices(
            raw_resp,
            self.hydrator,
            character="Regent",
            last_played_card_id="",
            last_hand_ids=[],
            last_combat_adapted_state=None,
        )
        self.assertEqual(act, "select_cards")
        self.assertIn(0, idxs)
        self.assertNotIn(1, idxs)
        self.assertNotIn(2, idxs)

    def test_photon_cut_puts_high_value_card_on_top_not_strike(self):
        self.assertIn("PHOTON_CUT", hs._TO_DRAW_PILE_TRIGGER_CARDS)
        raw_resp = {
            "in_combat": True,
            "room_class": "CombatRoom",
            "min_select": 1,
            "max_select": 1,
            "player": {"hp": 64, "max_hp": 75, "character": "Regent", "deck": []},
            "cards": [
                {"index": 0, "id": "CARD.STRIKE_REGENT", "name": "Strike", "cost": 1, "type": "Attack", "rarity": "Basic", "upgraded": False},
                {"index": 1, "id": "CARD.TYRANNY", "name": "Tyranny", "cost": 1, "type": "Power", "rarity": "Rare", "upgraded": True},
            ],
        }
        act, idxs = hs.choose_card_select_indices(
            raw_resp,
            self.hydrator,
            character="Regent",
            last_played_card_id="PHOTON_CUT",
            last_hand_ids=["STRIKE_REGENT", "TYRANNY"],
            last_combat_adapted_state={"player": {"hp": 64, "max_hp": 75, "energy": 2}, "battle": {"enemies": []}},
        )
        self.assertEqual(act, "select_cards")
        self.assertEqual(idxs, [1])

    def test_subroutine_refunds_energy_for_followup_power(self):
        enemy = {
            "entity_id": "MECHA_KNIGHT_0",
            "id": "MECHA_KNIGHT_0",
            "name": "Mecha Knight",
            "hp": 279,
            "max_hp": 320,
            "block": 0,
            "intents": [{"type": "Buff", "label": "Buff"}],
            "statuses": [],
        }
        hand = [
            _card("SUBROUTINE", "Subroutine", ctype="Power", cost=1, desc="Whenever you play a Power, gain [defect_energy_icon.png].", idx=0, target_type="Self"),
            _card("BULK_UP", "Bulk Up+", ctype="Power", cost=2, desc="Lose 1 Orb Slot. Gain 3 Strength. Gain 3 Dexterity.", idx=1, target_type="Self", is_upgraded=True),
            _card("GUNK_UP", "Gunk Up", ctype="Attack", cost=1, desc="Deal 4 damage 3 times. Add a Slimed into your Discard Pile.", idx=2),
        ]
        state = {
            "state_type": "elite",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [enemy]},
            "player": {
                "character": "Defect",
                "hp": 80,
                "max_hp": 80,
                "block": 0,
                "energy": 3,
                "statuses": [{"id": "SUBROUTINE_POWER", "name": "Subroutine", "amount": 1}],
                "hand": hand,
                "draw_pile": [],
                "discard_pile": [],
            },
        }
        adv = ce.build_combat_advisor(state)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("SUBROUTINE", played)
        self.assertIn("BULK_UP", played)
        self.assertIn("GUNK_UP", played)
        self.assertLess(played.index("SUBROUTINE"), played.index("BULK_UP"))

    def test_tyranny_and_orbit_played_on_safe_boss_turn(self):
        boss = {
            "entity_id": "WATERFALL_GIANT_0",
            "id": "WATERFALL_GIANT_0",
            "name": "Waterfall Giant",
            "hp": 250,
            "max_hp": 250,
            "block": 0,
            "intents": [{"type": "Buff", "label": "Buff"}],
            "statuses": [],
        }
        hand = [
            _card("TYRANNY", "Tyranny+", ctype="Power", cost=1, desc="Innate. At the start of your turn, draw 1 card and Exhaust 1 card from your Hand.", idx=0, target_type="Self", is_upgraded=True),
            _card("ORBIT", "Orbit+", ctype="Power", cost=1, desc="Every [regent_energy_icon.png][regent_energy_icon.png][regent_energy_icon.png][regent_energy_icon.png] you spend, gain [regent_energy_icon.png].", idx=1, target_type="Self", is_upgraded=True),
            _card("STRIKE_REGENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2),
            _card("STRIKE_REGENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=3),
        ]
        state = {
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [boss]},
            "player": {"character": "Regent", "hp": 64, "max_hp": 75, "block": 0, "energy": 2, "stars": 0, "hand": hand},
        }
        adv = ce.build_combat_advisor(state)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(set(played), {"TYRANNY", "ORBIT"})

    def test_demesne_and_hidden_cache_long_fight_utility(self):
        boss = {
            "entity_id": "WATERFALL_GIANT_0",
            "id": "WATERFALL_GIANT_0",
            "name": "Waterfall Giant",
            "hp": 220,
            "max_hp": 220,
            "block": 0,
            "intents": [{"type": "Buff", "label": "Buff"}],
            "statuses": [],
        }
        necro_state = {
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [boss]},
            "player": {
                "character": "Necrobinder",
                "hp": 66,
                "max_hp": 66,
                "block": 0,
                "energy": 3,
                "hand": [
                    _card("DEMESNE", "Demesne", ctype="Power", cost=3, desc="Ethereal. At the start of your turn, gain [necrobinder_energy_icon.png] and draw 1 additional card.", idx=0, target_type="Self"),
                    _card("STRIKE_NECROBINDER", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
                    _card("STRIKE_NECROBINDER", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2),
                    _card("STRIKE_NECROBINDER", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=3),
                ],
            },
        }
        adv_n = ce.build_combat_advisor(necro_state)
        self.assertEqual([s.get("card_id") for s in adv_n["recommended_sequence"] if s.get("action") == "play_card"], ["DEMESNE"])

        regent_state = {
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [boss]},
            "player": {
                "character": "Regent",
                "hp": 66,
                "max_hp": 75,
                "block": 0,
                "energy": 1,
                "stars": 0,
                "hand": [
                    _card("HIDDEN_CACHE", "Hidden Cache", ctype="Skill", cost=1, desc="Gain [star_icon.png]. Next turn, gain [star_icon.png][star_icon.png][star_icon.png].", idx=0, target_type="Self"),
                    _card("DEFEND_REGENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self"),
                ],
            },
        }
        adv_r = ce.build_combat_advisor(regent_state)
        self.assertEqual([s.get("card_id") for s in adv_r["recommended_sequence"] if s.get("action") == "play_card"], ["HIDDEN_CACHE"])

    def test_vulnerable_duration_ranks_bash_above_beam_cell_on_high_hp_enemy(self):
        from sts2_auto.core import monster_engine as me
        byrd = {
            "entity_id": "BYRDONIS_0",
            "id": "BYRDONIS_0",
            "name": "Byrdonis",
            "hp": 90,
            "max_hp": 90,
            "block": 0,
            "intents": [{"type": "Attack", "damage": 19, "hits": 1, "label": "19"}],
            "statuses": [],
        }
        state = {
            "state_type": "elite",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [byrd]},
            "player": {
                "character": "Ironclad",
                "hp": 65,
                "max_hp": 81,
                "block": 0,
                "energy": 2,
                "hand": [
                    _card("BASH", "Bash", ctype="Attack", cost=2, desc="Deal 8 damage. Apply 2 Vulnerable.", idx=0),
                    _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
                    _card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2),
                ],
            },
        }
        bd = {"_capture_top_k": 4}
        ce.handle_combat(state, api_post_fn=lambda _: {"status": "ok"}, yield_for_agent=False, allow_proactive_potions=False, beam_details=bd)
        cands = {c["card_id"]: c["beam_score"] for c in (bd.get("top_candidates") or [])}
        self.assertGreater(cands["BASH"], cands["STRIKE_IRONCLAD"])
        # Confirm PHANTASMAL_GARDENER focus helper prioritizes Buff and scaled Strength over plain attacker
        g_plain = {"entity_id": "PHANTASMAL_GARDENER_1", "name": "Phantasmal Gardener", "intents": [{"type": "Attack", "damage": 5}], "powers": []}
        g_buff = {"entity_id": "PHANTASMAL_GARDENER_3", "name": "Phantasmal Gardener", "intents": [{"type": "Buff"}], "powers": []}
        g_str = {"entity_id": "PHANTASMAL_GARDENER_2", "name": "Phantasmal Gardener", "intents": [{"type": "Attack", "damage": 8}], "powers": [{"id": "STRENGTH_POWER", "amount": 3}]}
        self.assertEqual(me.get_monster_combat_focus_bonus(g_plain, 1, [g_plain, g_buff, g_str]), 0.0)
        self.assertGreater(me.get_monster_combat_focus_bonus(g_buff, 1, [g_plain, g_buff, g_str]), 0.0)
        self.assertGreater(me.get_monster_combat_focus_bonus(g_str, 2, [g_plain, g_buff, g_str]), me.get_monster_combat_focus_bonus(g_buff, 2, [g_plain, g_buff, g_str]))
        self.assertEqual(me.get_monster_combat_focus_bonus(g_buff, 1, [g_buff]), 0.0)


if __name__ == "__main__":
    unittest.main()

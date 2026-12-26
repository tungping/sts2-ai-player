import unittest

from sts2_auto.core import combat_engine as ce


def _make_enemy(eid="FUZZY_WURM_CRAWLER", hp=120, intent_dmg=0):
    intents = [{"type": "Attack", "damage": intent_dmg, "hits": 1}] if intent_dmg > 0 else [{"type": "Buff"}]
    return {
        "entity_id": f"{eid}_0",
        "id": eid,
        "name": eid,
        "hp": hp,
        "max_hp": hp,
        "block": 0,
        "is_dead": False,
        "intents": intents,
        "status": [],
        "powers": [],
    }


def _make_player(character="SILENT", hp=60, max_hp=70, energy=1, draw_pile=None, discard_pile=None, powers=None):
    return {
        "character": character,
        "hp": hp,
        "max_hp": max_hp,
        "block": 0,
        "energy": energy,
        "max_energy": 3,
        "stars": 0,
        "relics": [],
        "potions": [],
        "status": list(powers or []),
        "powers": list(powers or []),
        "hand": [],
        "draw_pile": list(draw_pile or []),
        "discard_pile": list(discard_pile or []),
        "deck": [],
    }


class TestR10CycleCombat(unittest.TestCase):
    def test_expertise_retain_hand_draw_ev_positive_at_zero_rem_energy(self):
        draw_pile = [
            {"id": "DASH", "name": "Dash", "type": "Attack", "cost": "2", "description": "Gain 10 Block. Deal 10 damage."},
            {"id": "LEG_SWEEP", "name": "Leg Sweep", "type": "Skill", "cost": "2", "description": "Apply 2 Weak. Gain 11 Block."},
            {"id": "FOOTWORK", "name": "Footwork", "type": "Power", "cost": "1", "description": "Gain 2 Dexterity."},
        ]
        player = _make_player(energy=0, draw_pile=draw_pile)
        en = _make_enemy(hp=140, intent_dmg=0)
        sim_zero_e = {"energy": 0, "stars": 0, "block": 0, "hand_count": 3}
        ev_normal = ce.evaluate_draw_action_expected_value(2, sim_zero_e, player, [en], retain_hand_drawn=False)
        ev_retain = ce.evaluate_draw_action_expected_value(2, sim_zero_e, player, [en], retain_hand_drawn=True)
        self.assertLess(ev_normal, 0.0)
        self.assertGreater(ev_retain, 8.0)

    def test_beam_search_plays_expertise_to_retain_high_value_power_at_1_energy(self):
        hand = [
            {"index": 0, "id": "EXPERTISE", "name": "Expertise", "type": "Skill", "cost": "1", "target_type": "Self",
             "description": "Draw 2 cards. Retain your Hand this turn.", "can_play": True},
            {"index": 1, "id": "WRAITH_FORM", "name": "Wraith Form", "type": "Power", "cost": "3", "target_type": "Self",
             "description": "Gain 2 Intangible. At the start of your turn, lose 1 Dexterity.", "can_play": False},
            {"index": 2, "id": "DASH", "name": "Dash", "type": "Attack", "cost": "2", "target_type": "AnyEnemy",
             "description": "Gain 10 Block. Deal 10 damage.", "can_play": False},
            {"index": 3, "id": "STRIKE_SILENT", "name": "Strike", "type": "Attack", "cost": "1", "target_type": "AnyEnemy",
             "description": "Deal 6 damage.", "can_play": True},
        ]
        draw_pile = [
            {"id": "LEG_SWEEP", "name": "Leg Sweep", "type": "Skill", "cost": "2", "description": "Apply 2 Weak. Gain 11 Block."},
            {"id": "BACKFLIP", "name": "Backflip", "type": "Skill", "cost": "1", "description": "Gain 5 Block. Draw 2 cards."},
        ]
        player = _make_player(energy=1, draw_pile=draw_pile)
        player["hand"] = hand
        en = _make_enemy(hp=160, intent_dmg=0)
        best_card, _, _, _, _ = ce.beam_search_best_turn_action(
            hand=hand,
            energy=1,
            stars=0,
            player=player,
            alive_enemies=[en],
            enemy_threats={en["entity_id"]: 0},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNotNone(best_card)
        self.assertEqual(best_card["id"], "EXPERTISE")

    def test_beam_search_penalizes_retaining_burn_hazard_with_no_good_cards(self):
        hand = [
            {"index": 0, "id": "CONVERGENCE", "name": "Convergence", "type": "Skill", "cost": "1", "target_type": "Self",
             "description": "Next turn, gain [regent_energy_icon.png] and [star_icon.png]. Retain your Hand this turn.", "can_play": True},
            {"index": 1, "id": "BURN", "name": "Burn", "type": "Status", "cost": "-1", "target_type": "None",
             "description": "Unplayable. At the end of your turn, take 2 damage.", "can_play": False},
            {"index": 2, "id": "BURN", "name": "Burn", "type": "Status", "cost": "-1", "target_type": "None",
             "description": "Unplayable. At the end of your turn, take 2 damage.", "can_play": False},
            {"index": 3, "id": "STRIKE_REGENT", "name": "Strike", "type": "Attack", "cost": "1", "target_type": "AnyEnemy",
             "description": "Deal 6 damage.", "can_play": True},
        ]
        player = _make_player(character="REGENT", energy=1, draw_pile=[])
        player["hand"] = hand
        en = _make_enemy(hp=90, intent_dmg=0)
        best_card, _, _, _, _ = ce.beam_search_best_turn_action(
            hand=hand,
            energy=1,
            stars=0,
            player=player,
            alive_enemies=[en],
            enemy_threats={en["entity_id"]: 0},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=4,
        )
        self.assertIsNotNone(best_card)
        self.assertEqual(best_card["id"], "STRIKE_REGENT")

    def test_positive_yield_thin_deck_loop_prefers_flash_of_steel_and_guards_zero_progress(self):
        # 1. Thin deck (<= 6 cards in draw+discard), Flash of Steel (0-cost Deal 5, Draw 1) should be prioritized first
        hand = [
            {"index": 0, "id": "FLASH_OF_STEEL", "name": "Flash of Steel", "type": "Attack", "cost": "0", "target_type": "AnyEnemy",
             "description": "Deal 5 damage. Draw 1 card.", "can_play": True},
            {"index": 1, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1", "target_type": "AnyEnemy",
             "description": "Deal 6 damage.", "can_play": True},
        ]
        thin_draw = [
            {"id": "FLASH_OF_STEEL", "name": "Flash of Steel", "type": "Attack", "cost": "0", "description": "Deal 5 damage. Draw 1 card."},
            {"id": "FINESSE", "name": "Finesse", "type": "Skill", "cost": "0", "description": "Gain 4 Block. Draw 1 card."},
        ]
        player = _make_player(character="IRONCLAD", energy=1, draw_pile=thin_draw, discard_pile=[])
        player["hand"] = hand
        en = _make_enemy(hp=120, intent_dmg=0)
        best_card, _, _, _, _ = ce.beam_search_best_turn_action(
            hand=hand,
            energy=1,
            stars=0,
            player=player,
            alive_enemies=[en],
            enemy_threats={en["entity_id"]: 0},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNotNone(best_card)
        self.assertEqual(best_card["id"], "FLASH_OF_STEEL")

        # 2. Zero-progress spin guard: Finesse (0-cost Gain 4 Block, Draw 1) when enemy is NOT attacking (0 threat),
        #    no Barricade/After Image/Juggernaut, and cards_played_this_turn already high (>= 40) must NOT receive loop inflation.
        player_cap = _make_player(character="IRONCLAD", energy=0, draw_pile=thin_draw, discard_pile=[])
        player_cap["cards_played_this_turn"] = 42
        hand_zero = [
            {"index": 0, "id": "FINESSE", "name": "Finesse", "type": "Skill", "cost": "0", "target_type": "Self",
             "description": "Gain 4 Block. Draw 1 card.", "can_play": True},
        ]
        player_cap["hand"] = hand_zero
        _, _, sc_cap, _, _ = ce.beam_search_best_turn_action(
            hand=hand_zero,
            energy=0,
            stars=0,
            player=player_cap,
            alive_enemies=[en],
            enemy_threats={en["entity_id"]: 0},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        # Same Finesse under active threat: capped (42 plays) vs active (2 plays) isolates the +22 loop bonus
        player_atk_cap = _make_player(character="IRONCLAD", energy=0, draw_pile=thin_draw, discard_pile=[])
        player_atk_cap["cards_played_this_turn"] = 42
        player_atk_cap["hand"] = hand_zero
        player_loop = _make_player(character="IRONCLAD", energy=0, draw_pile=thin_draw, discard_pile=[])
        player_loop["cards_played_this_turn"] = 2
        player_loop["hand"] = hand_zero
        en_atk = _make_enemy(hp=120, intent_dmg=10)
        _, _, sc_atk_cap, _, _ = ce.beam_search_best_turn_action(
            hand=hand_zero,
            energy=0,
            stars=0,
            player=player_atk_cap,
            alive_enemies=[en_atk],
            enemy_threats={en_atk["entity_id"]: 10},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        _, _, sc_loop, _, _ = ce.beam_search_best_turn_action(
            hand=hand_zero,
            energy=0,
            stars=0,
            player=player_loop,
            alive_enemies=[en_atk],
            enemy_threats={en_atk["entity_id"]: 10},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        # Without loop bonus, sc_cap stays at baseline draw_ev (~16.55) + first_move_bonus (3.5) = ~20.0
        self.assertLess(sc_cap, 25.0)
        # Guard: loop bonus (+22.0) activates strictly when progress is real & under play cap
        self.assertAlmostEqual(sc_loop - sc_atk_cap, 22.0, delta=0.5)

    def test_convergence_retains_unplayable_high_cost_power(self):
        # CONVERGENCE does not draw cards; verify retain_hand still triggers and values unplayable 3-cost WRAITH_FORM.
        hand = [
            {"index": 0, "id": "CONVERGENCE", "name": "Convergence", "type": "Skill", "cost": "1", "target_type": "Self",
             "description": "Next turn, gain [regent_energy_icon.png] and [star_icon.png]. Retain your Hand this turn.", "can_play": True},
            {"index": 1, "id": "WRAITH_FORM", "name": "Wraith Form", "type": "Power", "cost": "3", "target_type": "Self",
             "description": "Gain 2 Intangible. At the start of your turn, lose 1 Dexterity.", "can_play": False},
            {"index": 2, "id": "DASH", "name": "Dash", "type": "Attack", "cost": "2", "target_type": "AnyEnemy",
             "description": "Gain 10 Block. Deal 10 damage.", "can_play": False},
            {"index": 3, "id": "STRIKE_REGENT", "name": "Strike", "type": "Attack", "cost": "1", "target_type": "AnyEnemy",
             "description": "Deal 6 damage.", "can_play": True},
        ]
        player = _make_player(character="REGENT", energy=1, draw_pile=[])
        player["hand"] = hand
        en = _make_enemy(hp=140, intent_dmg=0)
        best_card, _, _, _, _ = ce.beam_search_best_turn_action(
            hand=hand,
            energy=1,
            stars=0,
            player=player,
            alive_enemies=[en],
            enemy_threats={en["entity_id"]: 0},
            enemy_priority_fn=lambda e: 10.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNotNone(best_card)
        self.assertEqual(best_card["id"], "CONVERGENCE")


if __name__ == "__main__":
    unittest.main()

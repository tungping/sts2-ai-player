import unittest

from sts2_auto.core import combat_engine as ce


class TestNightlyCombatFixes(unittest.TestCase):
    def test_buffer_chosen_over_small_block_vs_big_single_hit(self):
        state = {
            "player": {
                "character": "DEFECT",
                "hp": 35,
                "max_hp": 80,
                "block": 0,
                "energy": 2,
                "stars": 0,
                "relics": [],
                "potions": [],
                "orbs": [],
                "status": [],
                "hand": [
                    {"index": 0, "id": "BUFFER", "name": "Buffer", "type": "Power", "cost": "2", "can_play": True, "description": "Prevent the next time you would lose HP."},
                    {"index": 1, "id": "DEFEND_DEFECT", "name": "Defend", "type": "Skill", "cost": "1", "can_play": True, "description": "Gain 5 Block."},
                    {"index": 2, "id": "STRIKE_DEFECT", "name": "Strike", "type": "Attack", "cost": "1", "can_play": True, "description": "Deal 6 damage."},
                ],
                "draw_pile": [],
                "discard_pile": [],
            },
            "battle": {
                "round": 5,
                "is_play_phase": True,
                "enemies": [
                    {
                        "id": "KNOWLEDGE_DEMON",
                        "entity_id": "KNOWLEDGE_DEMON_0",
                        "name": "Knowledge Demon",
                        "hp": 200,
                        "max_hp": 379,
                        "block": 0,
                        "statuses": [],
                        "intents": [{"type": "Attack", "label": "25"}],
                    }
                ],
            },
            "run": {"act": 2, "floor": 32, "room_type": "boss", "ascension": 0},
        }
        posted = []
        ce.handle_combat(
            state,
            api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
            yield_for_agent=False,
            allow_proactive_potions=False,
        )
        self.assertTrue(posted)
        self.assertEqual(posted[0].get("action"), "play_card")
        self.assertEqual(posted[0].get("card_index"), 0)  # Plays BUFFER to absorb the 25-dmg hit!

    def test_flex_potion_not_wasted_into_slippery_vantom(self):
        state = {
            "player": {
                "character": "NECROBINDER",
                "hp": 35,
                "max_hp": 66,
                "block": 0,
                "energy": 3,
                "stars": 0,
                "relics": [],
                "potions": [
                    {"slot": 0, "id": "FLEX_POTION", "name": "Flex Potion", "can_use": True, "target_type": "Self", "description": "Gain 5 Strength. At the end of your turn, lose 5 Strength."}
                ],
                "orbs": [],
                "pets": [{"id": "OSTY", "name": "Osty", "hp": 1, "max_hp": 1, "block": 0, "alive": True}],
                "status": [],
                "hand": [
                    {"index": 0, "id": "DEFEND_NECROBINDER", "name": "Defend", "type": "Skill", "cost": "1", "can_play": True, "description": "Gain 5 Block."},
                    {"index": 1, "id": "STRIKE_NECROBINDER", "name": "Strike", "type": "Attack", "cost": "1", "can_play": True, "description": "Deal 6 damage."},
                ],
                "draw_pile": [],
                "discard_pile": [],
            },
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [
                    {
                        "id": "VANTOM",
                        "entity_id": "VANTOM_0",
                        "name": "Vantom",
                        "hp": 183,
                        "max_hp": 183,
                        "block": 0,
                        "statuses": [{"id": "SLIPPERY", "amount": 9}],
                        "intents": [{"type": "Attack", "label": "8"}],
                    }
                ],
            },
            "run": {"act": 1, "floor": 17, "room_type": "boss", "ascension": 10},
        }
        posted = []
        ce.handle_combat(
            state,
            api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
            yield_for_agent=False,
            allow_proactive_potions=True,
        )
        self.assertTrue(posted)
        self.assertNotEqual(posted[0].get("action"), "use_potion")

    def test_shop_buys_high_tier_card_before_strike_removal(self):
        from sts2_auto.core import route_shop_engine as rse
        from sts2_auto import state as sts_state

        old_floor = sts_state.run_history.get("floor")
        old_bought = sts_state.run_history.get("shop_cards_bought_on_floor")
        sts_state.run_history["floor"] = 12
        sts_state.run_history["shop_cards_bought_on_floor"] = {}
        deck = [
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."},
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block."},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block."},
            {"id": "BASH", "name": "Bash", "type": "Attack", "cost": "2", "description": "Deal 8 damage. Apply 2 Vulnerable."},
            {"id": "POMMEL_STRIKE", "name": "Pommel Strike", "type": "Attack", "cost": "1", "description": "Deal 9 damage. Draw 1 card."},
            {"id": "HEADBUTT", "name": "Headbutt", "type": "Attack", "cost": "1", "description": "Deal 9 damage. Put a card from your Discard Pile on top of your Draw Pile."},
        ] + [{"id": f"X{i}", "name": f"Card {i}", "type": "Skill", "cost": "1", "description": "Gain 6 Block."} for i in range(5)]
        shop_state = {
            "shop": {
                "items": [
                    {"index": 0, "type": "card_removal", "price": 75, "can_afford": True, "is_stocked": True},
                    {"index": 1, "type": "card", "card_id": "IMPERVIOUS", "name": "Impervious", "card_type": "Skill", "card_cost": "2", "card_rarity": "Rare", "card_description": "Gain 30 Block. Exhaust.", "price": 100, "can_afford": True, "is_stocked": True},
                ]
            },
            "player": {"character": "IRONCLAD", "hp": 60, "max_hp": 80, "gold": 120, "relics": [], "potions": [], "deck": deck},
            "deck": deck,
        }
        posted = []
        try:
            rse.handle_shop(shop_state, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1], yield_for_agent=False)
            self.assertEqual(posted[0], {"action": "shop_purchase", "index": 1})
        finally:
            sts_state.run_history["floor"] = old_floor
            sts_state.run_history["shop_cards_bought_on_floor"] = old_bought

    def test_event_large_hp_loss_scales_and_avoids_bad_trade_with_rest_ahead(self):
        from sts2_auto.core import event_engine as ee

        ev_state = {
            "state_type": "event",
            "route_context": {"has_rest_ahead": True},
            "player": {"character": "IRONCLAD", "hp": 44, "max_hp": 80, "gold": 80, "deck": [], "relics": []},
            "event": {
                "event_id": "HP_TRADE_TEST",
                "title": "Test Shrine",
                "options": [
                    {"index": 0, "title": "Take Relic", "description": "Lose 24 HP. Gain a random Relic."},
                    {"index": 1, "title": "Leave", "description": "Leave safely."},
                ],
            },
        }
        posted = []
        ee.handle_event(ev_state, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1])
        self.assertEqual(posted[0], {"action": "choose_event_option", "index": 1})

        # At high HP (70/80), taking 10 HP for a Relic is still worth it.
        ev_high_hp = {
            **ev_state,
            "player": {"character": "IRONCLAD", "hp": 70, "max_hp": 80, "gold": 80, "deck": [], "relics": []},
            "event": {
                "event_id": "HP_TRADE_TEST",
                "title": "Test Shrine",
                "options": [
                    {"index": 0, "title": "Take Relic", "description": "Lose 10 HP. Gain a random Relic."},
                    {"index": 1, "title": "Leave", "description": "Leave safely."},
                ],
            },
        }
        posted2 = []
        ee.handle_event(ev_high_hp, api_post_fn=lambda p: (posted2.append(p), {"status": "ok"})[1])
        self.assertEqual(posted2[0], {"action": "choose_event_option", "index": 0})

    def test_knowledge_demon_avoids_disintegration_at_full_boss_hp(self):
        from sts2_auto.core import monster_engine as me

        curses = [
            {"id": "DISINTEGRATION", "name": "Disintegration", "description": "At the end of your turn, take 6 damage."},
            {"id": "MIND_ROT", "name": "Mind Rot", "description": "Draw 1 fewer card each turn."},
            {"id": "SLOTH", "name": "Sloth", "description": "You cannot play more than 3 cards each turn."},
        ]
        res_full = me.evaluate_knowledge_demon_curse_choice(
            curses,
            player={"hp": 80, "max_hp": 82, "max_energy": 3},
            deck=[{"cost": "1", "description": "Gain 5 Block."}] * 10,
            enemies=[{"id": "KNOWLEDGE_DEMON", "hp": 379}],
        )
        self.assertNotEqual(res_full["recommended_id"], "DISINTEGRATION")
        self.assertLess(res_full["scores"]["DISINTEGRATION"], res_full["scores"]["MIND_ROT"])

        # Near end of fight (<= 110 HP, healthy player), Disintegration becomes acceptable again
        res_low = me.evaluate_knowledge_demon_curse_choice(
            curses,
            player={"hp": 70, "max_hp": 82, "max_energy": 3},
            deck=[{"cost": "1", "description": "Gain 5 Block."}] * 10,
            enemies=[{"id": "KNOWLEDGE_DEMON", "hp": 90}],
        )
        self.assertGreater(res_low["scores"]["DISINTEGRATION"], res_full["scores"]["DISINTEGRATION"] + 20.0)

    def test_sloth_status_enforces_card_play_limit_without_description(self):
        rem, reasons = ce.get_remaining_card_play_limit(
            {"cards_played_this_turn": 2, "status": [{"id": "SLOTH", "amount": 3}]},
            hand=[],
        )
        self.assertEqual(rem, 1)
        self.assertTrue(any("Sloth" in r for r in reasons))

    def test_flatten_costs_zero_after_osty_attack_in_beam_search(self):
        hand = [
            {"index": 0, "id": "FLATTEN", "name": "Flatten", "type": "Attack", "cost": "2", "can_play": True, "target_type": "AnyEnemy", "description": "Osty deals 12 damage. This card costs 0 energy if Osty has attacked this turn."},
            {"index": 1, "id": "POKE", "name": "Poke", "type": "Attack", "cost": "0", "can_play": True, "target_type": "AnyEnemy", "description": "Osty deals 6 damage."},
            {"index": 2, "id": "DEFEND_NECROBINDER", "name": "Defend", "type": "Skill", "cost": "1", "can_play": True, "target_type": "Self", "description": "Gain 5 Block."},
            {"index": 3, "id": "DEFEND_NECROBINDER", "name": "Defend", "type": "Skill", "cost": "1", "can_play": True, "target_type": "Self", "description": "Gain 5 Block."},
        ]
        enemy = {"id": "FOGMOG", "entity_id": "ENEMY_0", "name": "Fogmog", "hp": 30, "max_hp": 30, "block": 0, "statuses": [], "intents": [{"type": "Attack", "label": "10"}]}
        player = {"character": "NECROBINDER", "hp": 50, "max_hp": 66, "block": 0, "energy": 2, "stars": 0, "relics": [], "status": [], "pets": [{"id": "OSTY", "name": "Osty", "hp": 5, "max_hp": 5, "block": 0, "alive": True}], "hand": hand}
        details = {}
        ce.beam_search_best_turn_action(
            hand=hand,
            energy=2,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"ENEMY_0": 10},
            enemy_priority_fn=lambda e: 100.0,
            is_minion_fn=lambda e: False,
            effective_block=5,
            hand_status_dmg=0,
            _out_details=details,
        )
        steps = [s.get("card_id") for s in details.get("best_plan_steps", [])]
        self.assertIn("POKE", steps)
        self.assertIn("FLATTEN", steps)
        self.assertLess(steps.index("POKE"), steps.index("FLATTEN"))
        self.assertEqual(steps.count("DEFEND_NECROBINDER"), 2)

    def test_rattle_sequenced_after_osty_attacks_for_extra_hits(self):
        hand = [
            {"index": 0, "id": "RATTLE", "name": "Rattle", "type": "Attack", "cost": "1", "can_play": True, "target_type": "AnyEnemy", "description": "Osty deals 7 damage. Hits an additional time for each other time he has attacked this turn."},
            {"index": 1, "id": "POKE", "name": "Poke", "type": "Attack", "cost": "0", "can_play": True, "target_type": "AnyEnemy", "description": "Osty deals 6 damage."},
            {"index": 2, "id": "SNAP", "name": "Snap", "type": "Attack", "cost": "1", "can_play": True, "target_type": "AnyEnemy", "description": "Osty deals 7 damage. Add Retain to a card in your Hand."},
        ]
        enemy = {"id": "VANTOM", "entity_id": "VANTOM_0", "name": "Vantom", "hp": 34, "max_hp": 183, "block": 0, "statuses": [], "intents": [{"type": "Attack", "label": "20"}]}
        player = {"character": "NECROBINDER", "hp": 40, "max_hp": 66, "block": 0, "energy": 2, "stars": 0, "relics": [], "status": [], "pets": [{"id": "OSTY", "name": "Osty", "hp": 5, "max_hp": 5, "block": 0, "alive": True}], "hand": hand}
        details = {}
        ce.beam_search_best_turn_action(
            hand=hand,
            energy=2,
            stars=0,
            player=player,
            alive_enemies=[enemy],
            enemy_threats={"VANTOM_0": 20},
            enemy_priority_fn=lambda e: 100.0,
            is_minion_fn=lambda e: False,
            effective_block=5,
            hand_status_dmg=0,
            _out_details=details,
        )
        # 6 (Poke) + 7 (Snap) + 7*3 (Rattle after 2 Osty attacks) = 34 exact lethal!
        steps = [s.get("card_id") for s in details.get("best_plan_steps", [])]
        self.assertEqual(steps, ["POKE", "SNAP", "RATTLE"])
        self.assertTrue(details.get("has_guaranteed_lethal"))


if __name__ == "__main__":
    unittest.main()

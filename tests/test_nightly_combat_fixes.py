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


if __name__ == "__main__":
    unittest.main()

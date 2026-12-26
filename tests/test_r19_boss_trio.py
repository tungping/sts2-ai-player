import unittest

from scripts import headless_sampler as hs
from sts2_auto import state as sts_state
from sts2_auto.core import combat_engine as ce
from sts2_auto.core import event_engine as ee
from sts2_auto.core import monster_engine as me


class TestR19BossTrioFixes(unittest.TestCase):
    def test_adapt_powers_and_player_preserve_surrounded_facing(self):
        pws = hs.adapt_powers([{"id": "SURROUNDED_POWER", "name": "Surrounded", "amount": 1, "facing": "Left"}])
        self.assertEqual(pws[0]["id"], "SURROUNDED")
        self.assertEqual(pws[0]["facing"], "left")

        hydrator = hs.CatalogHydrator(hs.DEFAULT_CATALOG_PATH)
        p = hs.adapt_player(
            {
                "player": {"id": "IRONCLAD", "hp": 60, "max_hp": 80},
                "energy": 3,
                "max_energy": 3,
                "hand": [],
                "player_powers": [{"id": "SURROUNDED_POWER", "name": "Surrounded", "amount": 1, "facing": "right"}],
            },
            hydrator,
            character_override="IRONCLAD",
            in_combat=True,
        )
        self.assertEqual(p.get("facing"), "right")

        p_root = hs.adapt_player(
            {
                "player": {"id": "IRONCLAD", "hp": 60, "max_hp": 80},
                "energy": 3,
                "max_energy": 3,
                "hand": [],
                "facing": "left",
                "player_powers": [{"id": "SURROUNDED_POWER", "name": "Surrounded", "amount": 1}],
            },
            hydrator,
            character_override="IRONCLAD",
            in_combat=True,
        )
        self.assertEqual(p_root.get("facing"), "left")

    def test_sandpit_in_known_enemy_status_ids(self):
        self.assertIn("SANDPIT", me.KNOWN_ENEMY_STATUS_IDS)

    def test_combat_card_select_score_merges_last_combat_max_energy_and_statuses(self):
        prev_lc = sts_state.run_history.get("last_combat_state")
        try:
            sts_state.run_history["last_combat_state"] = {
                "player": {
                    "character": "SILENT",
                    "hp": 60,
                    "max_hp": 78,
                    "max_energy": 4,
                    "status": [{"id": "DISINTEGRATION", "amount": 6}],
                    "powers": [{"id": "DISINTEGRATION", "amount": 6}],
                },
                "battle": {
                    "enemies": [{"id": "KNOWLEDGE_DEMON", "name": "Knowledge Demon", "hp": 100, "max_hp": 379}]
                },
            }
            disint = {"id": "DISINTEGRATION", "name": "Disintegration", "type": "Curse", "cost": 0, "description": "At the end of your turn, take 7 damage."}
            waste = {"id": "WASTE_AWAY", "name": "Waste Away", "type": "Curse", "cost": 0, "description": "Gain 1 less Energy each turn."}
            s_dis = ee.combat_card_select_score(disint, {"player": {"hp": 60, "max_hp": 78}}, deck=[], character="SILENT")
            s_waste = ee.combat_card_select_score(waste, {"player": {"hp": 60, "max_hp": 78}}, deck=[], character="SILENT")
            self.assertGreater(s_waste, s_dis)
        finally:
            sts_state.run_history["last_combat_state"] = prev_lc

    def test_frantic_escape_played_at_sandpit2_low_ehp_when_non_lethal(self):
        fe_card = {
            "index": 0,
            "id": "FRANTIC_ESCAPE",
            "name": "Frantic Escape",
            "type": "Status",
            "cost": 1,
            "description": "Increase Sandpit by 1. Increase this card's cost by 1.",
            "target_type": "Self",
            "can_play": True,
        }
        insat = {
            "entity_id": "THE_INSATIABLE_0",
            "id": "THE_INSATIABLE",
            "name": "The Insatiable",
            "hp": 35,
            "max_hp": 321,
            "block": 0,
            "status": [{"id": "SANDPIT", "amount": 2}],
            "powers": [{"id": "SANDPIT", "amount": 2}],
            "intents": [{"type": "Attack", "damage": 12, "hits": 1}],
            "intends_attack": True,
        }
        p = {
            "character": "IRONCLAD",
            "hp": 50,
            "max_hp": 80,
            "block": 0,
            "energy": 1,
            "max_energy": 3,
            "status": [],
            "powers": [],
            "relics": [],
            "hand": [fe_card],
        }
        res = ce.beam_search_best_turn_action(
            hand=[fe_card],
            energy=1,
            stars=0,
            player=p,
            alive_enemies=[insat],
            enemy_threats={"THE_INSATIABLE_0": 12},
            enemy_priority_fn=lambda e: 1.0,
            is_minion_fn=lambda e: False,
            effective_block=0,
            hand_status_dmg=0,
        )
        self.assertIsNotNone(res)
        first = res[0] if isinstance(res, tuple) else res
        self.assertEqual(first["id"], "FRANTIC_ESCAPE")


if __name__ == "__main__":
    unittest.main()

import os
import sys
import unittest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from scripts import headless_sampler as hs


class TestHeadlessSamplerAdapter(unittest.TestCase):
    def setUp(self):
        self.catalog = {
            "build_id": "v0.115.0",
            "cards": [
                {
                    "id": "STRIKE_SILENT",
                    "name": "Strike",
                    "type": "Attack",
                    "rarity": "Basic",
                    "cost": 1,
                    "description": "Deal 6 damage.",
                    "upgraded_description": "Deal 9 damage.",
                    "target_type": "AnyEnemy",
                },
                {
                    "id": "SURVIVOR",
                    "name": "Survivor",
                    "type": "Skill",
                    "rarity": "Basic",
                    "cost": 1,
                    "description": "Gain 8 Block. Discard 1 card.",
                    "upgraded_description": "Gain 11 Block. Discard 1 card.",
                    "target_type": "Self",
                },
                {
                    "id": "SKEWER",
                    "name": "Skewer",
                    "type": "Attack",
                    "rarity": "Uncommon",
                    "cost": "X",
                    "description": "Deal 7 damage X times.",
                    "upgraded_description": "Deal 10 damage X times.",
                    "target_type": "AnyEnemy",
                },
                {
                    "id": "REFLEX",
                    "name": "Reflex",
                    "type": "Skill",
                    "rarity": "Uncommon",
                    "cost": -1,
                    "description": "Sly. Draw 2 cards.",
                    "upgraded_description": "Sly. Draw 3 cards.",
                    "keywords": ["Sly"],
                },
            ],
            "relics": [
                {
                    "id": "RING_OF_THE_SNAKE",
                    "name": "Ring of the Snake",
                    "description": "At the start of each combat, draw 2 additional cards.",
                    "rarity": "Starter",
                }
            ],
            "potions": [
                {
                    "id": "FIRE_POTION",
                    "name": "Fire Potion",
                    "description": "Deal 20 damage.",
                    "target_type": "AnyEnemy",
                }
            ],
            "enchantments": [
                {"id": "SPIRAL", "name": "Spiral", "description": "Add Replay 1."}
            ],
        }
        self.hydrator = hs.CatalogHydrator(self.catalog)

    def test_smartformat_and_combat_live_stats_hydration(self):
        # Out of combat: prefers clean catalog description (upgraded)
        c_ooc = self.hydrator.hydrate_card(
            {
                "id": "CARD.STRIKE_SILENT",
                "name": "Strike",
                "cost": 1,
                "upgraded": True,
                "description": "Deal {Damage:diff()} damage.",
                "stats": {"damage": 9},
            },
            in_combat=False,
        )
        self.assertEqual(c_ooc["id"], "STRIKE_SILENT")
        self.assertEqual(c_ooc["name"], "Strike+")
        self.assertEqual(c_ooc["description"], "Deal 9 damage.")
        self.assertTrue(c_ooc["is_upgraded"])

        # In combat with Strength (+3 -> 9 damage on base Strike) + Spiral enchantment
        c_ic = self.hydrator.hydrate_card(
            {
                "index": 2,
                "id": "CARD.STRIKE_SILENT",
                "name": "Strike",
                "cost": 1,
                "upgraded": False,
                "can_play": True,
                "target_type": "AnyEnemy",
                "description": "Deal {Damage:diff()} damage.",
                "stats": {"damage": 9},
                "enchantment": "Spiral",
                "enchantment_id": "SPIRAL",
                "enchantment_amount": 1,
            },
            in_combat=True,
        )
        self.assertEqual(c_ic["description"], "Deal 9 damage.")
        self.assertEqual(c_ic["enchantment"]["id"], "SPIRAL")
        self.assertEqual(c_ic["enchantment"]["amount"], 1)

        # X-cost card preserves "X"
        c_x = self.hydrator.hydrate_card(
            {
                "id": "CARD.SKEWER",
                "name": "Skewer",
                "cost": 0,
                "costs_x": True,
                "description": "Deal {Damage:diff()} damage X times.",
                "stats": {"damage": 7},
            },
            in_combat=True,
        )
        self.assertEqual(c_x["cost"], "X")
        self.assertEqual(c_x["description"], "Deal 7 damage X times.")

    def test_combat_state_intent_labels_and_entity_mapping(self):
        raw = {
            "type": "decision",
            "decision": "combat_play",
            "context": {
                "act": 2,
                "act_id": "HIVE",
                "floor": 3,
                "total_floor": 20,
                "ascension": 10,
                "room_type": "Elite",
                "encounter_id": "TEST_ELITE",
            },
            "round": 2,
            "energy": 3,
            "max_energy": 3,
            "hand": [
                {
                    "index": 0,
                    "id": "CARD.STRIKE_SILENT",
                    "name": "Strike",
                    "cost": 1,
                    "type": "Attack",
                    "can_play": True,
                    "target_type": "AnyEnemy",
                    "stats": {"damage": 6},
                    "description": "Deal {Damage:diff()} damage.",
                }
            ],
            "enemies": [
                {
                    "index": 0,
                    "id": "NIBBIT",
                    "name": "Nibbit",
                    "hp": 40,
                    "max_hp": 42,
                    "block": 0,
                    "intents": [{"type": "MultiAttack", "damage": 5, "hits": 3, "total_damage": 15}],
                    "powers": [{"id": "STRENGTH_POWER", "name": "Strength", "amount": 2}],
                },
                {
                    "index": 1,
                    "id": "NIBBIT",
                    "name": "Nibbit",
                    "hp": 35,
                    "max_hp": 42,
                    "block": 4,
                    "intents": [{"type": "SingleAttack", "damage": 11}],
                    "powers": [],
                },
            ],
            "player": {
                "id": "SILENT",
                "name": "The Silent",
                "hp": 54,
                "max_hp": 70,
                "block": 0,
                "gold": 120,
                "relics": [{"id": "RING_OF_THE_SNAKE", "name": "Ring of the Snake"}],
                "potions": [{"index": 0, "id": "FIRE_POTION", "name": "Fire Potion", "target_type": "AnyEnemy"}],
                "deck": [{"id": "CARD.STRIKE_SILENT", "name": "Strike", "cost": 1, "type": "Attack"}],
            },
        }
        adapted, ent_map = hs.adapt_combat_state(
            raw, self.hydrator, character="Silent", ascension=10, seed="s1", build_id="v0.115.0"
        )
        self.assertEqual(adapted["run"]["floor"], 20)
        self.assertEqual(adapted["state_type"], "elite")
        self.assertEqual(adapted["battle"]["encounter_id"], "TEST_ELITE")
        # Duplicate monster IDs get distinct entity_ids mapped to 0 and 1
        self.assertEqual(ent_map, {"NIBBIT_0": 0, "NIBBIT_1": 1})
        self.assertEqual(adapted["battle"]["enemies"][0]["intents"][0]["label"], "5x3")
        self.assertEqual(adapted["battle"]["enemies"][1]["intents"][0]["label"], "11")
        self.assertEqual(adapted["battle"]["enemies"][0]["status"][0]["id"], "STRENGTH")

    def test_shop_unified_items_and_card_select_sly_discard(self):
        raw_shop = {
            "context": {"act": 1, "total_floor": 6, "ascension": 10},
            "cards": [{"index": 0, "id": "CARD.SURVIVOR", "name": "Survivor", "card_cost": 1, "cost": 55, "is_stocked": True}],
            "relics": [{"index": 0, "id": "RING_OF_THE_SNAKE", "name": "Ring of the Snake", "cost": 150, "is_stocked": True}],
            "potions": [{"index": 0, "id": "FIRE_POTION", "name": "Fire Potion", "cost": 50, "is_stocked": True}],
            "card_removal_cost": 75,
            "player": {"id": "SILENT", "hp": 60, "max_hp": 70, "gold": 100, "relics": [], "potions": [], "deck": []},
        }
        s_state, idx_map = hs.adapt_shop_state(
            raw_shop, self.hydrator, character="Silent", ascension=10, seed="s1", build_id="v0.115.0"
        )
        self.assertEqual(len(s_state["shop"]["items"]), 4)
        self.assertEqual(idx_map[0], ("buy_card", 0))
        self.assertEqual(idx_map[1], ("buy_relic", 0))
        self.assertEqual(idx_map[2], ("buy_potion", 0))
        self.assertEqual(idx_map[3], ("remove_card", 0))
        self.assertTrue(s_state["shop"]["items"][0]["can_afford"])
        self.assertFalse(s_state["shop"]["items"][1]["can_afford"])

        # Survivor discard selection prioritizes Reflex (Sly) over Strike
        cs_raw = {
            "in_combat": True,
            "room_class": "CombatRoom",
            "min_select": 1,
            "max_select": 1,
            "cards": [
                {"index": 0, "id": "CARD.STRIKE_SILENT", "name": "Strike", "cost": 1, "type": "Attack"},
                {"index": 1, "id": "CARD.REFLEX", "name": "Reflex", "cost": -1, "type": "Skill"},
                {"index": 2, "id": "CARD.SURVIVOR", "name": "Survivor", "cost": 1, "type": "Skill"},
            ],
            "player": {"id": "SILENT", "hp": 60, "max_hp": 70, "gold": 50, "relics": [], "potions": [], "deck": []},
        }
        act, idxs = hs.choose_card_select_indices(
            cs_raw,
            self.hydrator,
            character="Silent",
            last_played_card_id="SURVIVOR",
            last_hand_ids=["STRIKE_SILENT", "REFLEX", "SURVIVOR"],
        )
        self.assertEqual(act, "select_cards")
        self.assertEqual(idxs, [1])

    def test_combat_outcome_record_builder_hp_loss_and_potions(self):
        entry = {
            "act": 1,
            "floor": 4,
            "room_type": "monster",
            "encounter_id": "NIBBITS_NORMAL",
            "enemies": [{"id": "NIBBIT", "max_hp": 42}],
            "hp_before": 60,
            "max_hp": 70,
            "gold": 80,
            "deck": [{"id": "STRIKE_SILENT", "upgraded": False}],
            "relics": [{"id": "RING_OF_THE_SNAKE"}],
            "potions_before": [{"id": "FIRE_POTION"}],
            "potions_used": ["FIRE_POTION"],
            "turns": 4,
        }
        rec = hs.build_combat_outcome_dict(
            entry,
            hp_after=48,
            potions_after=[],
            died=False,
            build_id="v0.115.0",
            seed="seed_0001",
            character="Silent",
            ascension=10,
            policy_tag="headless_heuristic",
        )
        self.assertEqual(rec["combat_hp_loss"], 12)
        self.assertEqual(rec["potions_used"], ["FIRE_POTION"])
        self.assertTrue(rec["used_any_potion"])
        self.assertFalse(rec["died"])

    def test_nested_catalog_hydration_shop_card_cost_and_smartformat_choose(self):
        nested_cat = {
            "build_id": "v0.115.0",
            "cards": [
                {
                    "id": "DAGGER_SPRAY",
                    "name": "Dagger Spray",
                    "type": "Attack",
                    "rarity": "Common",
                    "target_type": "AllEnemies",
                    "base": {
                        "cost": "1",
                        "description": "Deal 4 damage to ALL enemies twice.",
                        "keywords": [],
                    },
                    "upgraded": {
                        "cost": "1",
                        "description": "Deal 6 damage to ALL enemies twice.",
                        "keywords": [],
                    },
                },
                {
                    "id": "ABRASIVE",
                    "name": "Abrasive",
                    "type": "Power",
                    "rarity": "Rare",
                    "target_type": "Self",
                    "base": {
                        "cost": "3",
                        "description": "Sly. Gain 1 Dexterity. Gain 4 Thorns.",
                        "keywords": [{"name": "Sly", "description": "Play for free when discarded."}],
                    },
                    "upgraded": {
                        "cost": "3",
                        "description": "Sly. Gain 1 Dexterity. Gain 6 Thorns.",
                        "keywords": [{"name": "Sly", "description": "Play for free when discarded."}],
                    },
                },
            ],
            "relics": [],
            "potions": [],
            "enchantments": [],
        }
        hyd = hs.CatalogHydrator(nested_cat)
        wcache = {}
        hyd.populate_wiki_cache(wcache)
        self.assertEqual(wcache["DAGGER_SPRAY"]["description"], "Deal 4 damage to ALL enemies twice.")
        self.assertEqual(wcache["DAGGER_SPRAY"]["upgraded_description"], "Deal 6 damage to ALL enemies twice.")
        self.assertEqual(wcache["ABRASIVE"]["cost"], 3)

        # SmartFormat {HitCount:choose(2):twice|...} renders cleanly in combat
        c_ds = hyd.hydrate_card(
            {
                "id": "CARD.DAGGER_SPRAY",
                "name": "Dagger Spray",
                "cost": 1,
                "upgraded": True,
                "stats": {"damage": 6, "hitcount": 2},
                "description": "Deal {Damage:diff()} damage to ALL enemies {HitCount:choose(2):twice|{HitCount} times}.",
            },
            in_combat=True,
        )
        self.assertEqual(c_ds["description"], "Deal 6 damage to ALL enemies twice.")

        # Shop card: `card_cost` (energy=3) must NOT be overwritten by `cost` (gold price=150)
        shop_raw = {
            "context": {"act": 1, "total_floor": 6, "ascension": 10},
            "cards": [
                {
                    "index": 0,
                    "id": "CARD.ABRASIVE",
                    "name": "Abrasive",
                    "card_cost": 3,
                    "cost": 150,
                    "is_stocked": True,
                }
            ],
            "relics": [],
            "potions": [],
            "player": {"id": "SILENT", "hp": 60, "max_hp": 70, "gold": 200, "relics": [], "potions": [], "deck": []},
        }
        s_state, _ = hs.adapt_shop_state(shop_raw, hyd, character="SILENT", ascension=10, seed="s1", build_id="v0.115.0")
        item0 = s_state["shop"]["items"][0]
        self.assertEqual(item0["card_cost"], 3)
        self.assertEqual(item0["price"], 150)
        self.assertEqual(item0["description"], "Sly. Gain 1 Dexterity. Gain 4 Thorns.")

    def test_card_select_protects_frantic_escape_and_handles_free_select(self):
        import sts2_auto.state as sts_state

        # 1. Survivor discard under active Sandpit must NEVER discard Frantic Escape
        combat_state = {
            "battle": {
                "enemies": [
                    {"id": "THE_INSATIABLE", "hp": 280, "status": [{"id": "SANDPIT", "amount": 4}]}
                ]
            }
        }
        cs_sandpit = {
            "in_combat": True,
            "room_class": "CombatRoom",
            "min_select": 1,
            "max_select": 1,
            "cards": [
                {"index": 0, "id": "CARD.FRANTIC_ESCAPE", "name": "Frantic Escape", "cost": 1, "type": "Status"},
                {"index": 1, "id": "CARD.STRIKE_SILENT", "name": "Strike", "cost": 1, "type": "Attack"},
                {"index": 2, "id": "CARD.SURVIVOR", "name": "Survivor", "cost": 1, "type": "Skill"},
            ],
            "player": {"id": "SILENT", "hp": 59, "max_hp": 79, "gold": 50, "relics": [], "potions": [], "deck": []},
        }
        act, idxs = hs.choose_card_select_indices(
            cs_sandpit,
            self.hydrator,
            character="SILENT",
            last_played_card_id="SURVIVOR",
            last_hand_ids=["FRANTIC_ESCAPE", "STRIKE_SILENT", "SURVIVOR"],
            last_combat_adapted_state=combat_state,
        )
        self.assertEqual(act, "select_cards")
        self.assertEqual(idxs, [1])  # Discards Strike, protects Frantic Escape!

        # 2. Touch of Insanity (`pending_combat_free_select=True`) picks highest-cost Power, not starter Defend
        sts_state.run_history["pending_combat_free_select"] = True
        cs_free = {
            "in_combat": True,
            "room_class": "CombatRoom",
            "min_select": 1,
            "max_select": 1,
            "cards": [
                {"index": 0, "id": "CARD.DEFEND_SILENT", "name": "Defend", "cost": 1, "type": "Skill"},
                {"index": 1, "id": "CARD.MASTER_PLANNER", "name": "Master Planner", "cost": 2, "type": "Power", "description": "When you play a Skill, it gains Sly."},
                {"index": 2, "id": "CARD.NEUTRALIZE", "name": "Neutralize", "cost": 0, "type": "Attack"},
            ],
            "player": {"id": "SILENT", "hp": 70, "max_hp": 70, "gold": 50, "relics": [], "potions": [], "deck": []},
        }
        act2, idxs2 = hs.choose_card_select_indices(
            cs_free,
            self.hydrator,
            character="SILENT",
            last_played_card_id="",
            last_hand_ids=["DEFEND_SILENT", "MASTER_PLANNER", "NEUTRALIZE"],
        )
        self.assertEqual(act2, "select_cards")
        self.assertEqual(idxs2, [1])  # Picks 2-cost Master Planner!

    def test_build_batch_jobs_interleaves_tasks_and_preserves_overrides(self):
        import argparse
        args = argparse.Namespace(
            ascension=10,
            runs=2,
            start_index=0,
            explore_rate=0.0,
            policy_tag="",
            build_id="v0.115.0",
            catalog="cat.json",
            telemetry_dir="/tmp/tel",
            no_telemetry=True,
            no_macro=False,
            record_turns=False,
            timeout=25.0,
            recycle_every=50,
            risk_gate=True,
            combat_value=True,
            synergy_head=True,
        )
        specs = [
            {"name": "s1_ic", "character": "Ironclad", "seed_prefix": "p_ic", "runs": 2},
            {"name": "s1_df", "character": "Defect", "seed_prefix": "p_df", "runs": 2, "explore_rate": 0.2},
        ]
        t_states, jobs = hs.build_batch_jobs(specs, args, "sim.dll", "dotnet")
        self.assertEqual(len(t_states), 2)
        self.assertEqual([j["seed"] for j in jobs], ["p_ic_0000", "p_df_0000", "p_ic_0001", "p_df_0001"])
        self.assertEqual(jobs[0]["explore_rate"], 0.0)
        self.assertEqual(jobs[1]["explore_rate"], 0.2)
        self.assertEqual(t_states[0]["policy_tag"], "headless_heuristic_rg_cv_syn")
        self.assertEqual(t_states[1]["policy_tag"], "headless_heuristic_rg_cv_syn_exp20")


if __name__ == "__main__":
    unittest.main()

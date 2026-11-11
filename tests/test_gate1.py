import sys
import os
import unittest
from unittest.mock import patch

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from sts2_auto.state import run_history
import sts2_auto.navigation as nav
import sts2_auto.combat as combat
import sts2_auto.events as events
from sts2_auto.combat import (
    solve_lethal_knapsack,
    beam_search_best_turn_action,
    advance_orb_queue,
    estimate_card_block,
    estimate_card_damage,
)


class TestAcceptanceGate1(unittest.TestCase):
    def setUp(self):
        self.sleep_patcher = patch("time.sleep", return_value=None)
        self.sleep_patcher.start()
        run_history["next_node_is_boss"] = False
        run_history["next_node_forced_elite"] = False
        run_history["act"] = 1
        run_history["floor"] = 5

    def tearDown(self):
        self.sleep_patcher.stop()

    def test_1_necrobinder_campfire_percentage(self):
        """
        断言 1: 死灵术士 52/66 HP 进普通营火、49/66 HP 进 Boss 前营火、45/45 HP 进 Boss 前营火 -> 100% 选 Smith 绝不空睡
        """
        # 1.1: 52/66 HP (78.8%) 进普通营火 (floor 6, rest_thresh=0.48)
        run_history["floor"] = 6
        run_history["next_node_is_boss"] = False
        state1 = {
            "player": {"hp": 52, "max_hp": 66, "character": "Necrobinder"},
            "rest_site": {
                "can_proceed": False,
                "options": [
                    {"id": "REST", "enabled": True, "index": 0},
                    {"id": "SMITH", "enabled": True, "index": 1},
                ],
            },
        }
        with patch("sts2_auto.navigation.api_post") as mock_api:
            mock_api.return_value = {"status": "ok"}
            nav.handle_rest_site(state1)
            mock_api.assert_called_with({"action": "choose_rest_option", "index": 1})

        # 1.2: 49/66 HP (74.2%) 进 Boss 前营火 (floor 15, boss_thresh=0.72)
        run_history["floor"] = 15
        run_history["next_node_is_boss"] = True
        state2 = {
            "player": {"hp": 49, "max_hp": 66, "character": "Necrobinder"},
            "rest_site": {
                "can_proceed": False,
                "options": [
                    {"id": "REST", "enabled": True, "index": 0},
                    {"id": "SMITH", "enabled": True, "index": 1},
                ],
            },
        }
        with patch("sts2_auto.navigation.api_post") as mock_api:
            mock_api.return_value = {"status": "ok"}
            nav.handle_rest_site(state2)
            mock_api.assert_called_with({"action": "choose_rest_option", "index": 1})

        # 1.3: 45/45 HP (满血但扣除最大生命后) 进 Boss 前营火 (hp >= max_hp - 2)
        state3 = {
            "player": {"hp": 45, "max_hp": 45, "character": "Necrobinder"},
            "rest_site": {
                "can_proceed": False,
                "options": [
                    {"id": "REST", "enabled": True, "index": 0},
                    {"id": "SMITH", "enabled": True, "index": 1},
                ],
            },
        }
        with patch("sts2_auto.navigation.api_post") as mock_api:
            mock_api.return_value = {"status": "ok"}
            nav.handle_rest_site(state3)
            mock_api.assert_called_with({"action": "choose_rest_option", "index": 1})

    def test_2_status_cleansing_and_hand_select(self):
        """
        断言 2: 手牌含 [Beckon, Prepared, Strike, Defend] -> 先打 Prepared 弃掉 Beckon (0 费 0 伤)；
                手牌含 [Burn, Begone!] -> Begone! 优先变形 Burn 而非 Strike
        """
        # 2.1: Hand [Beckon, Prepared, Strike, Defend]
        hand = [
            {"index": 0, "id": "BECKON", "name": "Beckon", "cost": "1", "type": "Status", "can_play": True, "description": "Take 6 damage at the end of your turn."},
            {"index": 1, "id": "PREPARED", "name": "Prepared", "cost": "0", "type": "Skill", "can_play": True, "description": "Draw 1 card. Discard 1 card."},
            {"index": 2, "id": "STRIKE_SILENT", "name": "Strike", "cost": "1", "type": "Attack", "can_play": True, "target_type": "AnyEnemy", "description": "Deal 6 damage."},
            {"index": 3, "id": "DEFEND_SILENT", "name": "Defend", "cost": "1", "type": "Skill", "can_play": True, "description": "Gain 5 block."},
        ]
        player = {"hp": 50, "max_hp": 70, "block": 0, "status": []}
        enemy = {"entity_id": "enemy_1", "name": "Gremlin", "hp": 40, "block": 0, "status": [], "intents": [{"label": "10"}]}
        threats = {"enemy_1": 10}

        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=hand, energy=3, stars=0, player=player, alive_enemies=[enemy],
            enemy_threats=threats, enemy_priority_fn=lambda e: 100, is_minion_fn=lambda e: False,
            effective_block=0, hand_status_dmg=0,
        )
        self.assertIsNotNone(best_card)
        self.assertEqual(best_card["id"], "PREPARED")

        # 2.2: Hand select [Burn, Strike] for Begone! (transform)
        cards_to_select = [
            {"index": 0, "id": "BURN", "name": "Burn", "type": "Status", "can_play": False, "description": "Take 2 damage at the end of your turn."},
            {"index": 1, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "can_play": True, "description": "Deal 6 damage."},
        ]
        state = {
            "player": {"hp": 50, "max_hp": 80, "deck": []},
            "hand_select": {
                "prompt": "Transform a card in your Hand",
                "cards": cards_to_select,
                "can_confirm": False,
            },
        }
        with patch("sts2_auto.events.api_post") as mock_api:
            mock_api.return_value = {"status": "ok"}
            events.handle_hand_select(state)
            mock_api.assert_any_call({"action": "combat_select_card", "card_index": 0})

    def test_3_borrowed_time_ordering(self):
        """
        断言 3: 手牌含 [Borrowed Time, Strike(1费), Poke(0费), Defend(1费)] (3 能量) -> 先打 Poke(0) + 1 费牌至剩 1 费，再决定是否开 Borrowed Time
        """
        hand = [
            {"index": 0, "id": "BORROWED_TIME", "name": "Borrowed Time", "cost": "1", "type": "Skill", "can_play": True, "description": "Gain 4 Energy. Cards cost an additional 1 Energy this turn."},
            {"index": 1, "id": "STRIKE_NECROBINDER", "name": "Strike", "cost": "1", "type": "Attack", "can_play": True, "target_type": "AnyEnemy", "description": "Deal 6 damage."},
            {"index": 2, "id": "POKE", "name": "Poke", "cost": "0", "type": "Attack", "can_play": True, "target_type": "AnyEnemy", "description": "Deal 3 damage."},
            {"index": 3, "id": "DEFEND_NECROBINDER", "name": "Defend", "cost": "1", "type": "Skill", "can_play": True, "description": "Gain 5 block."},
        ]
        player = {"hp": 50, "max_hp": 66, "block": 0, "status": [], "pets": [{"id": "osty", "name": "Osty", "hp": 5, "alive": True}]}
        enemy = {"entity_id": "enemy_1", "name": "Louse", "hp": 50, "block": 0, "status": [], "intents": [{"label": "12"}]}
        threats = {"enemy_1": 12}

        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=hand, energy=3, stars=0, player=player, alive_enemies=[enemy],
            enemy_threats=threats, enemy_priority_fn=lambda e: 100, is_minion_fn=lambda e: False,
            effective_block=5, hand_status_dmg=0,
        )
        self.assertIsNotNone(best_card)
        self.assertNotEqual(best_card["id"], "BORROWED_TIME", "Should play cheap cards before Borrowed Time adds +1 cost to hand")

    def test_4_bone_shards_and_osty_death(self):
        """
        断言 4: 手牌含 [Bone Shards, Unleash, Snap] 且 Osty 存活 (10 HP) -> 严格按 Unleash/Snap -> Bone Shards 顺序出牌
        """
        hand = [
            {"index": 0, "id": "BONE_SHARDS", "name": "Bone Shards", "cost": "1", "type": "Attack", "can_play": True, "target_type": "AllEnemies", "description": "Deal 12 damage to ALL enemies. Osty dies."},
            {"index": 1, "id": "UNLEASH", "name": "Unleash", "cost": "1", "type": "Attack", "can_play": True, "target_type": "AnyEnemy", "description": "Deal 5 damage. If Osty is alive..."},
            {"index": 2, "id": "SNAP", "name": "Snap", "cost": "0", "type": "Attack", "can_play": True, "target_type": "AnyEnemy", "description": "Deal 4 damage. If Osty is alive..."},
        ]
        player = {"hp": 50, "max_hp": 66, "block": 0, "status": [], "pets": [{"id": "osty", "name": "Osty", "hp": 10, "alive": True}]}
        enemy = {"entity_id": "enemy_1", "name": "Goblin", "hp": 50, "block": 0, "status": [], "intents": [{"label": "8"}]}
        threats = {"enemy_1": 8}

        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=hand, energy=3, stars=0, player=player, alive_enemies=[enemy],
            enemy_threats=threats, enemy_priority_fn=lambda e: 100, is_minion_fn=lambda e: False,
            effective_block=10, hand_status_dmg=0,
        )
        self.assertIsNotNone(best_card)
        self.assertIn(best_card["id"], ["UNLEASH", "SNAP"])
        self.assertNotEqual(best_card["id"], "BONE_SHARDS")
        if len(trace) > 1 and any("Bone Shards" in a for a in trace):
            bs_idx = next(i for i, a in enumerate(trace) if "Bone Shards" in a)
            unleash_indices = [i for i, a in enumerate(trace) if "Unleash" in a or "Snap" in a]
            for u_idx in unleash_indices:
                self.assertLess(u_idx, bs_idx, "Osty attack must be sequenced before Bone Shards kills Osty")

    def test_5_radiate_dynamic_unlock(self):
        """
        断言 5: 摄政王手牌含 [Venerate, Glow, Radiate(Hits 0 times)] -> 成功规划 Venerate -> Glow -> Radiate
        """
        hand = [
            {"index": 0, "id": "VENERATE", "name": "Venerate", "cost": "1", "type": "Skill", "can_play": True, "description": "Gain 2 Stars."},
            {"index": 1, "id": "GLOW", "name": "Glow", "cost": "1", "type": "Skill", "can_play": True, "description": "Gain 1 Star."},
            {"index": 2, "id": "RADIATE", "name": "Radiate", "cost": "1", "type": "Attack", "can_play": True, "target_type": "AllEnemies", "description": "Deal 4 damage to ALL enemies for each Star gained this turn. (Hits 0 times)"},
        ]
        player = {"hp": 60, "max_hp": 75, "block": 0, "status": []}
        enemy = {"entity_id": "enemy_1", "name": "Spiker", "hp": 40, "block": 0, "status": [], "intents": [{"label": "5"}]}
        threats = {"enemy_1": 5}

        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=hand, energy=3, stars=0, player=player, alive_enemies=[enemy],
            enemy_threats=threats, enemy_priority_fn=lambda e: 100, is_minion_fn=lambda e: False,
            effective_block=0, hand_status_dmg=0,
        )
        self.assertIsNotNone(best_card)
        self.assertIn(best_card["id"], ["VENERATE", "GLOW"])
        self.assertTrue(any("Radiate" in a for a in trace), f"Expected Radiate to be unlocked and planned in trace: {trace}")

    def test_6_defect_orb_pseudo_lethal(self):
        """
        断言 6: 故障机器人 1 雷球 + [Dualcast, Dualcast] -> solve_lethal_knapsack 第二张 Dualcast 计 0 伤，不报伪斩杀
        """
        orbs = [{"id": "Lightning", "name": "Lightning", "passive_val": 3, "evoke_val": 8}]
        hand = [
            {"index": 0, "id": "DUALCAST", "name": "Dualcast", "cost": "1", "type": "Skill", "can_play": True, "description": "Evoke your next Orb twice."},
            {"index": 1, "id": "DUALCAST", "name": "Dualcast", "cost": "1", "type": "Skill", "can_play": True, "description": "Evoke your next Orb twice."},
        ]
        player = {"hp": 60, "max_hp": 75, "block": 0, "status": [], "orb_slots": 3}
        # 目标 25 HP: 第一张 Dualcast 激发 8*2=16 伤，第二张 Dualcast 因球位已空计 0 伤，总伤害 16 < 25，不可斩杀
        enemy_25hp = {"entity_id": "enemy_1", "name": "Cultist", "hp": 25, "block": 0, "status": []}

        is_lethal, first_card, dmg, spent_e, hits = solve_lethal_knapsack(
            hand=hand, energy=3, stars=0, enemy=enemy_25hp, orbs=orbs, alive_enemy_count=1,
            alive_enemies=[enemy_25hp], player=player
        )
        self.assertFalse(is_lethal, "Should not report pseudo-lethal on 25 HP enemy")
        self.assertEqual(dmg, 16, f"Expected 16 damage (first Dualcast only), got {dmg}")

        # 目标 15 HP: 第一张 Dualcast 激发 16 伤即可单卡斩杀
        enemy_15hp = {"entity_id": "enemy_2", "name": "Cultist", "hp": 15, "block": 0, "status": []}
        is_lethal_15, first_card_15, dmg_15, spent_e_15, hits_15 = solve_lethal_knapsack(
            hand=hand, energy=3, stars=0, enemy=enemy_15hp, orbs=orbs, alive_enemy_count=1,
            alive_enemies=[enemy_15hp], player=player
        )
        self.assertTrue(is_lethal_15)
        self.assertEqual(first_card_15["id"], "DUALCAST")

    def test_7_entrench_block_doubling(self):
        """
        断言 7: 手牌含 [Shrug It Off(8甲), Entrench] (0 初始甲，3 能量，敌人打 15) -> 严格先打 Shrug It Off 再打 Entrench (得 16 甲，全防 15 伤)
        """
        hand = [
            {"index": 0, "id": "ENTRENCH", "name": "Entrench", "cost": "2", "type": "Skill", "can_play": True, "description": "Double your Block."},
            {"index": 1, "id": "SHRUG_IT_OFF", "name": "Shrug It Off", "cost": "1", "type": "Skill", "can_play": True, "description": "Gain 8 block. Draw 1 card."},
        ]
        player = {"hp": 50, "max_hp": 80, "block": 0, "status": []}
        enemy = {"entity_id": "enemy_1", "name": "Slaver", "hp": 40, "block": 0, "status": [], "intents": [{"label": "15"}]}
        threats = {"enemy_1": 15}

        best_card, target, score, trace, unblk = beam_search_best_turn_action(
            hand=hand, energy=3, stars=0, player=player, alive_enemies=[enemy],
            enemy_threats=threats, enemy_priority_fn=lambda e: 100, is_minion_fn=lambda e: False,
            effective_block=0, hand_status_dmg=0,
        )
        self.assertIsNotNone(best_card)
        self.assertEqual(best_card["id"], "SHRUG_IT_OFF")
        self.assertEqual(unblk, 0, f"Expected 0 unblocked damage (8 block doubled to 16 >= 15 incoming), got {unblk}")
        self.assertTrue(trace[0].startswith("Shrug It Off"))
        if len(trace) > 1:
            self.assertTrue(trace[1].startswith("Entrench"))


if __name__ == "__main__":
    unittest.main()

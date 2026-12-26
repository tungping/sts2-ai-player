import unittest

from sts2_auto.core.combat_engine import _decide_combat_potions
from sts2_auto.state import reset_run_history


def _defend(idx, cost=1, blk=5, cid="DEFEND_SILENT", name="Defend"):
    return {
        "index": idx,
        "id": cid,
        "name": name,
        "type": "Skill",
        "cost": str(cost),
        "can_play": True,
        "description": f"Gain {blk} Block.",
        "target_type": "Self",
    }


def _boss(eid="CEREMONIAL_BEAST_0", name="Ceremonial Beast", hp=90, dmg=24):
    return {
        "entity_id": eid,
        "name": name,
        "hp": hp,
        "max_hp": 262,
        "block": 0,
        "is_alive": True,
        "intents": [{"type": "Attack", "damage": dmg, "hits": 1}],
        "status": [],
    }


class TestR12Wave1RingingPotions(unittest.TestCase):
    def setUp(self):
        reset_run_history()

    def tearDown(self):
        reset_run_history()

    def _run(self, *, player_statuses, hand, hp=18, unblocked=24, energy=3, potions=None, allow_proactive=False):
        en = _boss(dmg=unblocked)
        posted = []
        state = {
            "state_type": "boss",
            "act": 1,
            "floor": 17,
            "battle": {"round": 9, "is_play_phase": True, "enemies": [en]},
            "player": {
                "character": "Silent",
                "hp": hp,
                "max_hp": 70,
                "block": 0,
                "energy": energy,
                "stars": 0,
                "max_potion_slots": 3,
                "cards_played_this_turn": 0,
                "status": list(player_statuses),
                "hand": list(hand),
                "potions": list(potions or []),
            },
        }
        res = _decide_combat_potions(
            state=state,
            player=state["player"],
            alive_enemies=[en],
            attack_target=en,
            target_id=en["entity_id"],
            hand=hand,
            energy=energy,
            stars=0,
            unblocked=unblocked,
            effective_block=0,
            hand_status_dmg=0,
            round_num=9,
            is_dps_race=False,
            has_enrage_enemy=False,
            has_fogmog_alive=False,
            can_attack=False,
            is_lethal_primary=False,
            yield_for_agent=False,
            allow_proactive_potions=allow_proactive,
            session_cache=None,
            api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
            enemy_priority_fn=lambda _e: 10,
            is_minion_fn=lambda _e: False,
            enemy_threats={en["entity_id"]: unblocked},
            enemy_will_die_before_attack_fn=lambda _e: False,
            _should_sleep=False,
        )
        return res, posted

    def test_ringing_caps_playable_hand_block_and_triggers_emergency_potion(self):
        # 3x Defend = 15 raw block, which looks survivable at 18 HP vs 24 dmg (9 < 18).
        # Under RINGING_POWER (1 card/turn), max playable block is 5, so 24 - 5 = 19 >= 18 (lethal!).
        hand = [_defend(0), _defend(1), _defend(2)]
        blk_pot = {
            "slot": 0, "id": "BLOCK_POTION", "name": "Block Potion",
            "description": "Gain 12 Block.", "can_use_in_combat": True, "target_type": "Self",
        }
        res_free, posted_free = self._run(player_statuses=[], hand=hand, hp=18, unblocked=24, potions=[blk_pot])
        self.assertIsNone(res_free)
        self.assertEqual(posted_free, [])

        res_ring, posted_ring = self._run(
            player_statuses=[{"id": "RINGING_POWER", "name": "Ringing", "amount": 1, "description": "You can only play 1 card this turn."}],
            hand=hand, hp=18, unblocked=24, potions=[blk_pot],
        )
        self.assertTrue(res_ring)
        self.assertEqual(len(posted_ring), 1)
        self.assertEqual(posted_ring[0]["action"], "use_potion")

    def test_sloth_counts_zero_cost_block_against_play_limit(self):
        # Under SLOTH (2 cards/turn), 2x Defend (5) + 0E Deflect (4) = max 10 block (NOT 14!).
        # At hp=30/70 (42.9% > 40%) vs 39 dmg: without cap 39 - 14 = 25 < 26 (safe);
        # with cap 39 - 10 = 29 >= 26 (near-lethal!).
        hand = [_defend(0, cost=1, blk=5), _defend(1, cost=1, blk=5), _defend(2, cost=0, blk=4, cid="DEFLECT", name="Deflect")]
        blk_pot = {
            "slot": 0, "id": "BLOCK_POTION", "name": "Block Potion",
            "description": "Gain 12 Block.", "can_use_in_combat": True, "target_type": "Self",
        }
        res_free, posted_free = self._run(player_statuses=[], hand=hand, hp=30, unblocked=39, potions=[blk_pot])
        self.assertIsNone(res_free)
        self.assertEqual(posted_free, [])

        res_sloth, posted_sloth = self._run(
            player_statuses=[{"id": "SLOTH_POWER", "name": "Sloth", "amount": 2, "description": "You can only play 2 cards this turn."}],
            hand=hand, hp=30, unblocked=39, potions=[blk_pot],
        )
        self.assertTrue(res_sloth)
        self.assertEqual(len(posted_sloth), 1)


if __name__ == "__main__":
    unittest.main()

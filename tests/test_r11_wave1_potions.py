import unittest

from sts2_auto.core.combat_engine import _decide_combat_potions
from sts2_auto.state import reset_run_history


def _enemy(eid="SLIME_0", name="Leaf Slime (S)", hp=14, dmg=5, statuses=None):
    return {
        "entity_id": eid,
        "name": name,
        "hp": hp,
        "max_hp": hp,
        "block": 0,
        "is_alive": True,
        "intents": [{"type": "Attack", "damage": dmg, "hits": 1}],
        "status": list(statuses or []),
    }


def _card(cid, name, cost=1, ctype="Attack", desc="Deal 6 damage.", idx=0):
    return {
        "index": idx,
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": str(cost),
        "can_play": True,
        "description": desc,
        "target_type": "AnyEnemy" if ctype == "Attack" else "Self",
    }


class TestR11Wave1Potions(unittest.TestCase):
    def setUp(self):
        reset_run_history()

    def tearDown(self):
        reset_run_history()

    def _call(self, *, stype="monster", hp=53, max_hp=75, unblocked=5, energy=3, round_num=2,
              potions=None, hand=None, enemy=None, allow_proactive=False):
        en = enemy or _enemy()
        cards = hand if hand is not None else [_card("STRIKE_REGENT", "Strike", idx=0)]
        posted = []
        state = {
            "state_type": stype,
            "act": 1,
            "floor": 3,
            "battle": {"round": round_num, "is_play_phase": True, "enemies": [en]},
            "player": {
                "character": "Regent",
                "hp": hp,
                "max_hp": max_hp,
                "block": 0,
                "energy": energy,
                "stars": 0,
                "max_potion_slots": 3,
                "hand": cards,
                "potions": list(potions or []),
            },
        }
        res = _decide_combat_potions(
            state=state,
            player=state["player"],
            alive_enemies=[en],
            attack_target=en,
            target_id=en["entity_id"],
            hand=cards,
            energy=energy,
            stars=0,
            unblocked=unblocked,
            effective_block=0,
            hand_status_dmg=0,
            round_num=round_num,
            is_dps_race=False,
            has_enrage_enemy=False,
            has_fogmog_alive=False,
            can_attack=True,
            is_lethal_primary=False,
            yield_for_agent=False,
            allow_proactive_potions=allow_proactive,
            session_cache=None,
            api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
            enemy_priority_fn=lambda _e: 10,
            is_minion_fn=lambda _e: False,
            enemy_threats={en["entity_id"]: unblocked},
            enemy_will_die_before_attack_fn=lambda e: int(e.get("hp") or 0) <= 0,
            _should_sleep=False,
        )
        return res, posted

    def test_potion_assisted_lethal_respects_proactive_false_and_hallway_chip(self):
        # Regression: r1_regent F3 SLIMES_WEAK (53/75) threw Vulnerable Potion with proactive_potions=False.
        vuln_pot = {
            "slot": 0, "id": "VULNERABLE_POTION", "name": "Vulnerable Potion",
            "description": "Apply 2 Vulnerable.", "can_use_in_combat": True, "target_type": "AnyEnemy",
        }
        en = _enemy(hp=9, dmg=5)
        res, posted = self._call(hp=53, max_hp=75, unblocked=5, potions=[vuln_pot], enemy=en, allow_proactive=False)
        self.assertIsNone(res)
        self.assertEqual(posted, [])

        # Also blocked in routine hallway even when proactive_potions=True at low chip (unblocked=4)
        res_on, posted_on = self._call(hp=53, max_hp=75, unblocked=4, potions=[vuln_pot], enemy=en, allow_proactive=True)
        self.assertIsNone(res_on)
        self.assertEqual(posted_on, [])

        # Allowed when strictly near-lethal save (hp=7, unblocked=9) even with proactive_potions=False
        res_save, posted_save = self._call(hp=7, max_hp=75, unblocked=9, potions=[vuln_pot], enemy=en, allow_proactive=False)
        self.assertTrue(res_save)
        self.assertEqual(posted_save[0]["action"], "use_potion")

    def test_hallway_40pct_hp_does_not_unlock_s_tier_or_dump_multiple_potions(self):
        # Regression: r2_defect F5 SLIMES_WEAK (30/75 HP = 40%) dumped STRENGTH + POWER + DUPLICATOR in 1 turn.
        pots = [
            {"slot": 0, "id": "STRENGTH_POTION", "name": "Strength Potion", "description": "Gain 2 Strength.", "can_use_in_combat": True, "target_type": "Self"},
            {"slot": 1, "id": "POWER_POTION", "name": "Power Potion", "description": "Choose 1 of 3 random Power cards to add into your Hand.", "can_use_in_combat": True, "target_type": "Self"},
            {"slot": 2, "id": "DUPLICATOR", "name": "Duplicator", "description": "This turn, your next card is played twice.", "can_use_in_combat": True, "target_type": "Self"},
        ]
        res, posted = self._call(stype="monster", hp=30, max_hp=75, unblocked=10, round_num=5, potions=pots, allow_proactive=False)
        self.assertIsNone(res)
        self.assertEqual(posted, [])

        # With allow_proactive=True in elite fight, max 1 non-lethal potion is fired per round.
        res1, posted1 = self._call(stype="elite", hp=30, max_hp=75, unblocked=10, round_num=2, potions=pots, allow_proactive=True)
        self.assertTrue(res1)
        self.assertEqual(len(posted1), 1)
        res2, posted2 = self._call(stype="elite", hp=30, max_hp=75, unblocked=10, round_num=2, potions=pots[1:], allow_proactive=True)
        self.assertIsNone(res2)
        self.assertEqual(posted2, [])

    def test_blessing_of_the_forge_and_power_potion_are_high_tier_locked_in_hallways(self):
        from sts2_auto.core.draft_engine import evaluate_potion_quality

        blessing = {
            "slot": 0, "id": "BLESSING_OF_THE_FORGE", "name": "Blessing of the Forge",
            "description": "Upgrade all cards in your Hand for the rest of combat.",
            "can_use_in_combat": True, "target_type": "Self",
        }
        power_pot = {
            "slot": 1, "id": "POWER_POTION", "name": "Power Potion",
            "description": "Choose 1 of 3 random Power cards to add into your Hand.",
            "can_use_in_combat": True, "target_type": "Self",
        }
        self.assertGreaterEqual(evaluate_potion_quality(blessing, "IRONCLAD"), 75)
        self.assertGreaterEqual(evaluate_potion_quality(power_pot, "IRONCLAD"), 75)

        res, posted = self._call(stype="monster", hp=60, max_hp=75, unblocked=15, round_num=1, potions=[blessing, power_pot], allow_proactive=True)
        self.assertIsNone(res)
        self.assertEqual(posted, [])


if __name__ == "__main__":
    unittest.main()

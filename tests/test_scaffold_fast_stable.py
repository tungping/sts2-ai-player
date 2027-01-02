"""Regression tests for feat/scaffold-fast-stable:
- OVICOPTER / TOUGH_EGG & THE_OBSCURA / PARAFRIGHT minion/illusion targeting & knapsack guards
- IMBALANCED_POWER stun valuation (Bowlbug Rock)
- Neow heuristic ranking fix (LARGE_CAPSULE / SMALL_CAPSULE over ARCANE_SCROLL / WINGED_BOOTS)
- step_autopilot combat stuck-loop circuit breaker
"""
import io
import os
import tempfile
import unittest
from unittest.mock import patch

import autoplay
from sts2_auto.core import combat_engine as ce
from sts2_auto.core import event_engine as ee
from sts2_auto.core import monster_engine as me
from sts2_auto.core.session_cache import SessionCache
from sts2_auto.state import set_log_options


def _make_card(cid, name, ctype="Attack", cost=1, desc="", idx=0, target_type="AnyEnemy", is_upgraded=False):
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


def _make_enemy(eid, name, hp, max_hp, dmg=0, block=0, statuses=None, is_minion=None, intent_type=None):
    intents = []
    if dmg > 0:
        intents.append({"type": intent_type or "Attack", "damage": dmg, "hits": 1, "label": str(dmg), "title": f"{dmg}", "description": f"Deal {dmg} damage."})
    else:
        intents.append({"type": intent_type or "Buff", "label": "Buff", "title": "Buff", "description": "Buff."})
    en = {
        "entity_id": eid,
        "id": eid,
        "name": name,
        "hp": hp,
        "max_hp": max_hp,
        "block": block,
        "intents": intents,
        "statuses": list(statuses or []),
        "powers": list(statuses or []),
    }
    if is_minion is not None:
        en["is_minion"] = is_minion
    return en


class TestScaffoldFastStable(unittest.TestCase):
    def setUp(self):
        set_log_options(stream=io.StringIO(), write_files=False)
        self._crn_patch = patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
        self._crn_patch.start()
        self.addCleanup(self._crn_patch.stop)

    def test_known_enemy_statuses_include_imbalanced_and_hatch(self):
        self.assertIn("IMBALANCED", me.KNOWN_ENEMY_STATUS_IDS)
        self.assertIn("HATCH", me.KNOWN_ENEMY_STATUS_IDS)

    def test_ovicopter_does_not_divert_to_unhatched_tough_eggs_when_blocked(self):
        ovi = _make_enemy("OVICOPTER_0", "Ovicopter", hp=110, max_hp=128, dmg=17)
        eggs = [
            _make_enemy(
                f"TOUGH_EGG_{i}",
                "Tough Egg",
                hp=h,
                max_hp=h,
                dmg=0,
                is_minion=True,
                statuses=[
                    {"id": "MINION_POWER", "name": "Minion", "amount": 1},
                    {"id": "HATCH_POWER", "name": "Hatch", "amount": 1},
                ],
            )
            for i, h in enumerate((16, 18, 19))
        ]
        hand = [
            _make_card("CINDER", "Cinder", ctype="Attack", cost=2, desc="Deal 18 damage.", idx=0),
            _make_card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self"),
        ]
        state = {
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [ovi] + eggs},
            "player": {"character": "Ironclad", "hp": 55, "max_hp": 80, "block": 17, "energy": 3, "hand": hand},
        }
        posted = []
        ce.handle_combat(state, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1], yield_for_agent=False)
        self.assertTrue(posted)
        self.assertEqual(posted[0].get("action"), "play_card")
        self.assertEqual(posted[0].get("card_index"), 0)
        self.assertEqual(posted[0].get("target"), "OVICOPTER_0")

    def test_the_obscura_ignores_reviving_parafright_when_blocked(self):
        obscura = _make_enemy("THE_OBSCURA_0", "The Obscura", hp=95, max_hp=129, dmg=0)
        para = _make_enemy(
            "PARAFRIGHT_0",
            "Parafright",
            hp=21,
            max_hp=21,
            dmg=16,
            is_minion=True,
            statuses=[
                {"id": "MINION_POWER", "name": "Minion", "amount": 1},
                {"id": "ILLUSION_POWER", "name": "Illusion", "amount": 1},
            ],
        )
        hand = [
            _make_card("CINDER", "Cinder", ctype="Attack", cost=2, desc="Deal 18 damage.", idx=0),
            _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
        ]
        state = {
            "state_type": "monster",
            "battle": {"round": 3, "is_play_phase": True, "enemies": [obscura, para]},
            "player": {"character": "Ironclad", "hp": 55, "max_hp": 80, "block": 16, "energy": 3, "hand": hand},
        }
        posted = []
        ce.handle_combat(state, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1], yield_for_agent=False)
        self.assertTrue(posted)
        self.assertEqual(posted[0].get("target"), "THE_OBSCURA_0")

        adv = ce.build_combat_advisor(state)
        first_play = next((s for s in adv["recommended_sequence"] if s.get("action") == "play_card"), None)
        self.assertIsNotNone(first_play)
        self.assertEqual(first_play.get("target_id"), "THE_OBSCURA_0")

    def test_ovicopter_hatchling_does_not_get_flat_65_when_blocked(self):
        ovi = _make_enemy("OVICOPTER_0", "Ovicopter", hp=110, max_hp=128, dmg=0)
        hatch = _make_enemy(
            "TOUGH_EGG_0",
            "Hatchling",
            hp=20,
            max_hp=20,
            dmg=5,
            is_minion=True,
            statuses=[{"id": "MINION_POWER", "name": "Minion", "amount": 1}],
        )
        hand = [
            _make_card("CINDER", "Cinder", ctype="Attack", cost=2, desc="Deal 18 damage.", idx=0),
            _make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
        ]
        state = {
            "state_type": "monster",
            "battle": {"round": 4, "is_play_phase": True, "enemies": [ovi, hatch]},
            "player": {"character": "Ironclad", "hp": 55, "max_hp": 80, "block": 15, "energy": 3, "hand": hand},
        }
        adv = ce.build_combat_advisor(state)
        first_play = next((s for s in adv["recommended_sequence"] if s.get("action") == "play_card"), None)
        self.assertIsNotNone(first_play)
        self.assertEqual(first_play.get("target_id"), "OVICOPTER_0")

    def test_stage2_secondary_knapsack_skips_illusion_and_fleeing_minion(self):
        obscura = _make_enemy("THE_OBSCURA_0", "The Obscura", hp=95, max_hp=129, dmg=0)
        para = _make_enemy(
            "PARAFRIGHT_0",
            "Parafright",
            hp=10,
            max_hp=21,
            dmg=16,
            is_minion=True,
            statuses=[
                {"id": "MINION_POWER", "name": "Minion", "amount": 1},
                {"id": "ILLUSION_POWER", "name": "Illusion", "amount": 1},
            ],
        )
        hand = [_make_card("STRIKE_IRONCLAD", "Strike+", ctype="Attack", cost=1, desc="Deal 11 damage.", idx=0, is_upgraded=True)]
        posted = []
        handled, *_ = ce._handle_combat_stage2_knapsack(
            can_attack=True,
            is_lethal_primary=False,
            unblocked=0,
            attack_target=obscura,
            lethal_card_primary=None,
            lethal_dmg_primary=0,
            hand=hand,
            energy=1,
            stars=0,
            orbs=[],
            alive_enemies=[obscura, para],
            player={"character": "Ironclad", "hp": 55, "max_hp": 80, "block": 16, "energy": 1, "hand": hand},
            round_num=3,
            skip_non_harvest_preempt=False,
            target_id="THE_OBSCURA_0",
            play_card_safely_fn=lambda c, t: (posted.append((c["id"], t)), True)[1],
            alive_non_thorns=[obscura, para],
            has_awake_enemy=True,
            has_fogmog_alive=False,
            enemy_threats={"THE_OBSCURA_0": 0, "PARAFRIGHT_0": 16},
            harvest_guard={},
            can_stall_zero=False,
            log_fn=lambda _m: None,
        )
        self.assertFalse(handled)
        self.assertEqual(posted, [])

    def test_imbalanced_power_prefers_full_block_to_stun_bowlbug_rock(self):
        rock = _make_enemy(
            "BOWLBUG_ROCK_0",
            "Bowlbug (Rock)",
            hp=46,
            max_hp=46,
            dmg=16,
            statuses=[{"id": "IMBALANCED_POWER", "name": "Imbalanced", "amount": 1}],
        )
        hand = [
            _make_card("DEFEND_IRONCLAD", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self"),
            _make_card("STRIKE_IRONCLAD", "Strike+", ctype="Attack", cost=1, desc="Deal 9 damage.", idx=1, is_upgraded=True),
        ]
        state = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [rock]},
            "player": {"character": "Ironclad", "hp": 60, "max_hp": 80, "block": 14, "energy": 1, "hand": hand},
        }
        adv = ce.build_combat_advisor(state)
        first_play = next((s for s in adv["recommended_sequence"] if s.get("action") == "play_card"), None)
        self.assertIsNotNone(first_play)
        self.assertEqual(first_play.get("card_id"), "DEFEND_IRONCLAD")

    def test_skip_preempt_minion_lock_no_unbound_local_error(self):
        # Leader has Thorns (excluded from alive_non_thorns), forcing attack_target onto Parafright minion.
        leader = _make_enemy("SPINY_TOAD_0", "Spiny Toad", hp=80, max_hp=80, dmg=0, statuses=[{"id": "THORNS", "name": "Thorns", "amount": 5}])
        para = _make_enemy(
            "PARAFRIGHT_0",
            "Parafright",
            hp=10,
            max_hp=21,
            dmg=16,
            is_minion=True,
            statuses=[
                {"id": "MINION_POWER", "name": "Minion", "amount": 1},
                {"id": "ILLUSION_POWER", "name": "Illusion", "amount": 1},
            ],
        )
        hand = [_make_card("STRIKE_IRONCLAD", "Strike+", ctype="Attack", cost=1, desc="Deal 9 damage.", idx=0, is_upgraded=True)]
        state = {
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [leader, para]},
            "player": {"character": "Ironclad", "hp": 55, "max_hp": 80, "block": 16, "energy": 1, "hand": hand},
        }
        posted = []
        ce.handle_combat(state, api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1], yield_for_agent=False)
        self.assertTrue(posted)

    def test_neow_heuristic_ranks_capsules_above_arcane_scroll_and_winged_boots(self):
        player = {"hp": 70, "max_hp": 70, "deck": []}
        score = lambda rid: ee.evaluate_ancient_option({"relic_name": rid}, "NEOW", 1, "Ironclad", player)
        self.assertGreater(score("LARGE_CAPSULE"), score("SMALL_CAPSULE"))
        self.assertGreater(score("SMALL_CAPSULE"), score("SCROLL_BOXES"))
        self.assertGreater(score("SCROLL_BOXES"), score("ARCANE_SCROLL"))
        self.assertGreater(score("BOOMING_CONCH"), score("ARCANE_SCROLL"))
        self.assertGreater(score("ARCANE_SCROLL"), score("WINGED_BOOTS"))

    def test_step_autopilot_combat_stuck_loop_triggers_circuit_breaker(self):
        stuck_state = {
            "state_type": "monster",
            "run": {"act": 1, "floor": 1, "ascension": 10},
            "battle": {
                "round": 1,
                "is_play_phase": True,
                "enemies": [_make_enemy("OVICOPTER_0", "Ovicopter", hp=128, max_hp=128, dmg=16)],
            },
            "player": {
                "character": "Ironclad",
                "hp": 60,
                "max_hp": 80,
                "block": 0,
                "energy": 3,
                "stars": 0,
                "hand": [_make_card("STRIKE_IRONCLAD", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=0)],
            },
        }
        with tempfile.TemporaryDirectory() as td:
            cache = SessionCache(os.path.join(td, "cache.json"))
            res = autoplay.step_autopilot(
                max_steps=40,
                mode="coach",
                combat_mode="heuristic",
                api_get_fn=lambda: stuck_state,
                api_post_fn=lambda _p: {"status": "error", "error": "forced stall"},
                session_cache=cache,
            )
            self.assertEqual(res.get("status"), "ERROR")
            self.assertIn("Circuit breaker", str(res.get("error") or ""))
            self.assertLessEqual(int(res.get("steps_executed") or 0), 31)

            # In ooc_only mode, waiting inside combat must NOT trip circuit breaker.
            res_ooc = autoplay.step_autopilot(
                max_steps=5,
                mode="ooc_only",
                combat_mode="heuristic",
                api_get_fn=lambda: stuck_state,
                api_post_fn=lambda _p: {"status": "ok"},
                session_cache=cache,
            )
            self.assertNotEqual(res_ooc.get("status"), "ERROR")


if __name__ == "__main__":
    unittest.main()

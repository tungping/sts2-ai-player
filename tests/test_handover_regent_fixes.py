import io
import os
import tempfile
import unittest
from unittest.mock import patch

from sts2_auto.core.combat_engine import (
    _is_colorless_card,
    build_combat_advisor,
)
from sts2_auto.core.session_cache import SessionCache
from sts2_auto.core.turn_planner import execute_turn_plan_step
from sts2_auto.state import reset_run_history, set_log_options


def _make_card(
    cid,
    name,
    ctype="Attack",
    cost=1,
    star_cost=None,
    desc="",
    idx=0,
    can_play=True,
    target_type="AnyEnemy",
    is_upgraded=False,
    affliction=None,
    pool=None,
    is_colorless=None,
):
    c = {
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": str(cost),
        "description": desc,
        "index": idx,
        "can_play": can_play,
        "target_type": target_type,
        "is_upgraded": is_upgraded,
    }
    if star_cost is not None:
        c["star_cost"] = star_cost
    if affliction is not None:
        c["affliction"] = affliction
    if pool is not None:
        c["pool"] = pool
    if is_colorless is not None:
        c["is_colorless"] = is_colorless
    return c


def _make_enemy(eid="1", name="Enemy", hp=100, max_hp=100, block=0, dmg=0, hits=1, statuses=None):
    if dmg > 0:
        intents = [{"type": "Attack", "damage": dmg, "hits": hits, "label": f"{dmg}x{hits}" if hits > 1 else str(dmg)}]
    else:
        intents = [{"type": "Buff", "label": "Buff"}]
    return {
        "entity_id": eid,
        "combat_id": eid,
        "id": eid,
        "name": name,
        "hp": hp,
        "max_hp": max_hp,
        "block": block,
        "is_dead": False,
        "intents": intents,
        "statuses": list(statuses or []),
    }


def _make_state(
    enemies,
    hand,
    hp=60,
    max_hp=63,
    energy=3,
    stars=3,
    block=0,
    relics=None,
    statuses=None,
    draw_pile=None,
    discard_pile=None,
    round_num=1,
    state_type="monster",
    act=1,
    floor=2,
):
    return {
        "act": act,
        "floor": floor,
        "state_type": state_type,
        "run": {"act": act, "floor": floor, "seed": "TEST"},
        "battle": {"round": round_num, "is_play_phase": True, "enemies": list(enemies)},
        "player": {
            "character": "The Regent",
            "hp": hp,
            "max_hp": max_hp,
            "block": block,
            "energy": energy,
            "stars": stars,
            "hand": list(hand),
            "relics": list(relics or []),
            "statuses": list(statuses or []),
            "draw_pile": list(draw_pile or []),
            "discard_pile": list(discard_pile or []),
            "exhaust_pile": [],
            "potions": [],
        },
    }


class TestHandoverRegentFixes(unittest.TestCase):
    def setUp(self):
        set_log_options(stream=io.StringIO(), write_files=False)
        reset_run_history()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.cache_path = f"{self._tmpdir.name}/session_cache.json"

    def tearDown(self):
        self._tmpdir.cleanup()

    def test_1_ravenous_kill_stuns_surviving_slug_avoids_wasted_defend(self):
        slug0 = _make_enemy(
            "CORPSE_SLUG_0", "Corpse Slug", hp=11, max_hp=28, dmg=0,
            statuses=[{"id": "RAVENOUS_POWER", "amount": 5}],
        )
        slug1 = _make_enemy(
            "CORPSE_SLUG_1", "Corpse Slug", hp=29, max_hp=29, dmg=3, hits=2,
            statuses=[{"id": "RAVENOUS_POWER", "amount": 5}],
        )
        hand = [
            _make_card("SOVEREIGN_BLADE", "Sovereign Blade", ctype="Attack", cost=2, desc="Retain. Deal 20 damage.", idx=0),
            _make_card("STRIKE_REGENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1),
            _make_card("DEFEND_REGENT", "Defend", ctype="Skill", cost=1, desc="Gain 3 Block.", idx=2, target_type="Self"),
            _make_card("STRIKE_REGENT", "Strike", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=3),
        ]
        state = _make_state(
            [slug0, slug1], hand, hp=60, max_hp=63, energy=3, stars=1,
            statuses=[{"id": "FRAIL_POWER", "amount": 2}], round_num=2, state_type="monster", floor=4,
        )
        adv = build_combat_advisor(state)
        play_steps = [s for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        ids = [s.get("card_id") for s in play_steps]
        # Killing CORPSE_SLUG_0 triggers Ravenous stun on CORPSE_SLUG_1 -> 0 unblocked without Defend
        self.assertTrue(
            ids.count("STRIKE_REGENT") == 2
            or ("SOVEREIGN_BLADE" in ids and any(s.get("card_id") == "SOVEREIGN_BLADE" and s.get("target_id") == "CORPSE_SLUG_0" for s in play_steps)),
            f"Expected kill on CORPSE_SLUG_0, got {play_steps}",
        )
        self.assertNotIn("DEFEND_REGENT", ids)
        self.assertEqual(adv["est_unblocked"], 0)

    def test_2_crash_landing_debris_and_forge_do_not_trigger_new_card_info(self):
        cache = SessionCache(cache_path=self.cache_path)
        enemy = _make_enemy("TOADPOLE_0", "Toadpole", hp=20, max_hp=26, dmg=4, hits=3)
        hand = [
            _make_card("CRASH_LANDING", "Crash Landing", ctype="Attack", cost=1, desc="Deal 21 damage to ALL enemies. Fill your Hand with Debris.", idx=0, target_type="AllEnemies"),
            _make_card("DEFEND_REGENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=1, target_type="Self"),
        ]
        state = _make_state([enemy], hand, hp=60, max_hp=63, energy=2, stars=1, round_num=2)
        cache.set_combat_decision(
            "combat_turn_plan",
            "active",
            {
                "round": 2,
                "steps": [
                    {"action": "play_card", "card_id": "CRASH_LANDING"},
                    {"action": "play_card", "card_id": "DEFEND_REGENT"},
                    {"action": "end_turn"},
                ],
                "source": "agent",
                "expected_snapshot": None,
            },
        )
        posted = []
        res = execute_turn_plan_step(
            state,
            session_cache=cache,
            combat_mode="smart",
            api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
        )
        self.assertEqual(res, {"kind": "STEP"})

        # After Crash Landing fills hand with Debris, next step must NOT interrupt with NEW_CARD_INFO
        state_after = _make_state(
            [enemy],
            [
                _make_card("DEFEND_REGENT", "Defend", ctype="Skill", cost=1, desc="Gain 5 Block.", idx=0, target_type="Self"),
                _make_card("DEBRIS", "Debris", ctype="Status", cost=1, desc="Exhaust.", idx=1, target_type="None"),
                _make_card("DEBRIS", "Debris", ctype="Status", cost=1, desc="Exhaust.", idx=2, target_type="None"),
                _make_card("DEBRIS", "Debris", ctype="Status", cost=1, desc="Exhaust.", idx=3, target_type="None"),
            ],
            hp=60, max_hp=63, energy=1, stars=1, round_num=2,
        )
        res2 = execute_turn_plan_step(
            state_after,
            session_cache=cache,
            combat_mode="smart",
            api_post_fn=lambda p: (posted.append(p), {"status": "ok"})[1],
        )
        self.assertEqual(res2, {"kind": "STEP"})

        # Bulwark (Forge) followed only by end_turn must not interrupt on Sovereign Blade creation
        cache2 = SessionCache(cache_path=f"{self._tmpdir.name}/session_cache2.json")
        state_forge = _make_state(
            [enemy],
            [_make_card("BULWARK", "Bulwark+", ctype="Skill", cost=2, desc="Gain 15 Block. Forge 13.", idx=0, target_type="Self", is_upgraded=True)],
            hp=60, max_hp=63, energy=2, stars=1, round_num=1,
        )
        cache2.set_combat_decision(
            "combat_turn_plan",
            "active",
            {
                "round": 1,
                "steps": [
                    {"action": "play_card", "card_id": "BULWARK", "upgraded": True},
                    {"action": "end_turn"},
                ],
                "source": "agent",
                "expected_snapshot": None,
            },
        )
        r_f1 = execute_turn_plan_step(state_forge, session_cache=cache2, combat_mode="smart", api_post_fn=lambda p: {"status": "ok"})
        self.assertEqual(r_f1, {"kind": "STEP"})
        state_forge_after = _make_state(
            [enemy],
            [_make_card("SOVEREIGN_BLADE", "Sovereign Blade", ctype="Attack", cost=2, desc="Retain. Deal 23 damage.", idx=0, can_play=False)],
            hp=60, max_hp=63, energy=0, stars=1, round_num=1,
        )
        r_f2 = execute_turn_plan_step(state_forge_after, session_cache=cache2, combat_mode="smart", api_post_fn=lambda p: {"status": "ok"})
        self.assertEqual(r_f2, {"kind": "STEP"})

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_3_shriek_threshold_stun_with_kusarigama(self):
        eel = _make_enemy(
            "TERROR_EEL_0", "Terror Eel", hp=129, max_hp=150, dmg=24,
            statuses=[{"id": "SHRIEK_POWER", "amount": 75}],
        )
        hand = [
            _make_card("DINGY_DAGGER", "Dingy Dagger+1", ctype="Attack", cost=0, desc="Deal 13 damage. Can be upgraded any number of times.", idx=0, is_upgraded=True),
            _make_card("SOVEREIGN_BLADE", "Sovereign Blade", ctype="Attack", cost=2, desc="Retain. Deal 25 damage.", idx=1),
            _make_card("HEGEMONY", "Hegemony", ctype="Attack", cost=2, desc="Deal 17 damage. Next turn, gain [regent_energy_icon.png][regent_energy_icon.png].", idx=2),
            _make_card("COSMIC_INDIFFERENCE", "Cosmic Indifference", ctype="Skill", cost=1, desc="Gain 8 Block. Put a card from your Discard Pile on top of your Draw Pile.", idx=3, target_type="Self"),
        ]
        # With Kusarigama counter=None fallback (0), 3 attacks add 6 dmg: 129 - (13+25+17+6) = 68 <= 75 -> STUNNED!
        state = _make_state(
            [eel], hand, hp=63, max_hp=63, energy=4, stars=1,
            relics=[{"id": "KUSARIGAMA", "name": "Kusarigama"}],
            round_num=3, state_type="elite", floor=15,
        )
        adv = build_combat_advisor(state)
        ids = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("DINGY_DAGGER", ids)
        self.assertIn("SOVEREIGN_BLADE", ids)
        self.assertIn("HEGEMONY", ids)
        self.assertEqual(adv["est_unblocked"], 0)

    def test_4_the_gambit_not_recommended_in_long_boss_fight(self):
        boss = _make_enemy("WATERFALL_GIANT_0", "Waterfall Giant", hp=153, max_hp=250, dmg=23)
        hand = [
            _make_card("THE_GAMBIT", "The Gambit", ctype="Skill", cost=0, desc="Gain 51 Block. If you take unblocked attack damage this combat, die.", idx=0, target_type="Self"),
            _make_card("MAYHEM", "Mayhem", ctype="Power", cost=2, desc="At the start of your turn, play the top card of your Draw Pile.", idx=1, target_type="Self"),
            _make_card("DEFEND_REGENT", "Defend", ctype="Skill", cost=1, desc="Gain 6 Block.", idx=2, target_type="Self"),
            _make_card("CRASH_LANDING", "Crash Landing", ctype="Attack", cost=1, desc="Deal 22 damage to ALL enemies. Fill your Hand with Debris.", idx=3, target_type="AllEnemies"),
        ]
        state = _make_state([boss], hand, hp=63, max_hp=63, energy=3, stars=1, round_num=5, state_type="boss", floor=17)
        adv = build_combat_advisor(state)
        ids = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertNotIn("THE_GAMBIT", ids)

    def test_5_parry_ordered_before_sovereign_blade_same_turn(self):
        boss = _make_enemy("WATERFALL_GIANT_0", "Waterfall Giant", hp=184, max_hp=250, dmg=11)
        hand = [
            _make_card("SOVEREIGN_BLADE", "Sovereign Blade", ctype="Attack", cost=2, desc="Retain. Deal 18 damage.", idx=0),
            _make_card("PARRY", "Parry", ctype="Power", cost=1, desc="Sovereign Blade now gains 10 Block.", idx=1, target_type="Self"),
            _make_card("DEFEND_REGENT", "Defend", ctype="Skill", cost=1, desc="Gain 6 Block.", idx=2, target_type="Self"),
        ]
        state = _make_state(
            [boss], hand, hp=63, max_hp=63, energy=3, stars=1,
            statuses=[{"id": "DEXTERITY_POWER", "amount": 1}],
            round_num=3, state_type="boss", floor=17,
        )
        adv = build_combat_advisor(state)
        ids = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("PARRY", ids)
        self.assertIn("SOVEREIGN_BLADE", ids)
        self.assertLess(ids.index("PARRY"), ids.index("SOVEREIGN_BLADE"))
        self.assertEqual(adv["est_unblocked"], 0)

    def test_6_bombardment_beat_down_and_pyramid_crash_landing_penalty(self):
        # 6a. Runic Pyramid + Bombardment vs Crash Landing on Turn 1 vs 341 HP boss
        boss = _make_enemy("THE_INSATIABLE_0", "The Insatiable", hp=341, max_hp=341, dmg=0)
        hand1 = [
            _make_card("FALLING_STAR", "Falling Star", ctype="Attack", cost=0, star_cost=2, desc="Deal 8 damage. Apply 1 Weak. Apply 1 Vulnerable.", idx=0),
            _make_card("CRASH_LANDING", "Crash Landing", ctype="Attack", cost=1, desc="Deal 21 damage to ALL enemies. Fill your Hand with Debris.", idx=1, target_type="AllEnemies"),
            _make_card("STRIKE_REGENT", "Strike", ctype="Attack", cost=1, desc="Deal 9 damage.", idx=2),
            _make_card("STRIKE_REGENT", "Strike", ctype="Attack", cost=1, desc="Deal 9 damage.", idx=3),
            _make_card("BOMBARDMENT", "Bombardment", ctype="Attack", cost=3, desc="Deal 18 damage. At the start of your turn, if this is in your Exhaust Pile, play it. Exhaust.", idx=4),
        ]
        state1 = _make_state(
            [boss], hand1, hp=53, max_hp=75, energy=3, stars=3,
            relics=[{"id": "RUNIC_PYRAMID"}], round_num=1, state_type="boss", act=2, floor=33,
        )
        adv1 = build_combat_advisor(state1)
        ids1 = [s.get("card_id") for s in adv1["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("BOMBARDMENT", ids1)
        self.assertNotIn("CRASH_LANDING", ids1)

        # 6b. Beat Down with 3 high-value Attacks in discard pile
        boss2 = _make_enemy("THE_INSATIABLE_0", "The Insatiable", hp=177, max_hp=341, dmg=0)
        discard = [
            _make_card("FALLING_STAR", "Falling Star", ctype="Attack", cost=0, star_cost=2, desc="Deal 9 damage. Apply 1 Weak. Apply 1 Vulnerable."),
            _make_card("DINGY_DAGGER", "Pristine Dagger+6", ctype="Attack", cost=0, desc="Deal 47 damage.", is_upgraded=True),
            _make_card("ULTIMATE_STRIKE", "Ultimate Strike", ctype="Attack", cost=1, desc="Deal 18 damage."),
        ]
        hand2 = [
            _make_card("BEAT_DOWN", "Beat Down", ctype="Skill", cost=3, desc="Play 3 random Attacks from your Discard Pile.", idx=0, target_type="RandomEnemy"),
            _make_card("CRASH_LANDING", "Crash Landing", ctype="Attack", cost=1, desc="Deal 22 damage to ALL enemies. Fill your Hand with Debris.", idx=1, target_type="AllEnemies"),
            _make_card("STRIKE_REGENT", "Strike", ctype="Attack", cost=1, desc="Deal 10 damage.", idx=2),
            _make_card("STRIKE_REGENT", "Strike", ctype="Attack", cost=1, desc="Deal 10 damage.", idx=3),
        ]
        state2 = _make_state(
            [boss2], hand2, hp=53, max_hp=75, energy=3, stars=1,
            relics=[{"id": "RUNIC_PYRAMID"}], discard_pile=discard, round_num=4, state_type="boss", act=2, floor=33,
        )
        adv2 = build_combat_advisor(state2)
        ids2 = [s.get("card_id") for s in adv2["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertIn("BEAT_DOWN", ids2)

    @patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"})
    def test_7_is_colorless_helper_and_heirloom_hammer_orders_before_dagger(self):
        # Metadata takes precedence over fallback table
        self.assertTrue(_is_colorless_card({"id": "CUSTOM_CARD", "is_colorless": True}))
        self.assertFalse(_is_colorless_card({"id": "DINGY_DAGGER", "is_colorless": False}))
        self.assertTrue(_is_colorless_card({"id": "CUSTOM_POOL", "pool": "COLORLESS"}))
        self.assertTrue(_is_colorless_card({"id": "DINGY_DAGGER"}))

        queen = _make_enemy("QUEEN_0", "Queen", hp=403, max_hp=419, dmg=0)
        hand = [
            _make_card("HEIRLOOM_HAMMER", "Heirloom Hammer+", ctype="Attack", cost=2, desc="Deal 26 damage. Choose a Colorless card in your Hand. Add a copy of that card into your Hand.", idx=0, is_upgraded=True),
            _make_card("DINGY_DAGGER", "Pristine Dagger+7", ctype="Attack", cost=0, desc="Deal 57 damage. Can be upgraded any number of times.", idx=1, is_upgraded=True, is_colorless=True),
        ]
        state = _make_state([queen], hand, hp=55, max_hp=75, energy=2, stars=2, round_num=2, state_type="boss", act=3, floor=48)
        adv = build_combat_advisor(state)
        ids = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(ids[:2], ["HEIRLOOM_HAMMER", "DINGY_DAGGER"])


if __name__ == "__main__":
    unittest.main()

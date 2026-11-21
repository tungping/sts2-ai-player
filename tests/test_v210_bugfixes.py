import os
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import autoplay
import sts2_auto.config as config
import sts2_auto.state as state_mod
from sts2_auto import adaptive
from sts2_auto.core import combat_engine, context_compiler, turn_planner
from sts2_auto.state import reset_run_history


def _card(
    cid,
    name,
    ctype="Attack",
    cost="1",
    desc="",
    idx=0,
    target_type="AnyEnemy",
    is_upgraded=False,
    can_play=True,
    keywords=None,
):
    c = {
        "index": idx,
        "id": cid,
        "name": name,
        "type": ctype,
        "cost": str(cost),
        "description": desc,
        "target_type": target_type,
        "is_upgraded": is_upgraded,
        "can_play": can_play,
    }
    if keywords is not None:
        c["keywords"] = keywords
    return c


def _enemy(eid, cid, name, hp, dmg=0, hits=1, block=0, status=None):
    intents = []
    if dmg > 0:
        label = f"{dmg}x{hits}" if hits > 1 else str(dmg)
        intents.append({"type": "MultiAttack" if hits > 1 else "SingleAttack", "label": label})
    return {
        "id": cid,
        "entity_id": eid,
        "name": name,
        "hp": hp,
        "max_hp": hp,
        "block": block,
        "is_alive": True,
        "intents": intents,
        "status": list(status or []),
    }


def _necro_player(hp, energy, hand, osty_hp=0, block=0, relics=None, status=None):
    pets = []
    if osty_hp > 0:
        pets.append({"id": "OSTY", "name": "Osty", "alive": True, "hp": osty_hp, "max_hp": osty_hp, "block": 0})
    return {
        "character": "The Necrobinder",
        "hp": hp,
        "max_hp": 66,
        "block": block,
        "energy": energy,
        "stars": 0,
        "pets": pets,
        "status": list(status or []),
        "relics": list(relics or []),
        "potions": [],
        "hand": hand,
    }


class TestV210LiveBugfixesAndGameOverAdvance(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.cache_path = os.path.join(self._tmpdir.name, "session_cache.json")
        self.recap_dir = os.path.join(self._tmpdir.name, "recaps")
        os.makedirs(self.recap_dir, exist_ok=True)
        self._orig_recap_dir = config.RECAP_DIR
        self._orig_state_recap_dir = state_mod.RECAP_DIR
        config.RECAP_DIR = self.recap_dir
        state_mod.RECAP_DIR = self.recap_dir
        reset_run_history()

    def tearDown(self):
        config.RECAP_DIR = self._orig_recap_dir
        state_mod.RECAP_DIR = self._orig_state_recap_dir
        reset_run_history()
        self._tmpdir.cleanup()

    # ------------------------------------------------------------------
    # Bug II.1: Summon must NOT be double-counted into both Osty HP & Block
    # ------------------------------------------------------------------
    def test_1_summon_not_double_counted_in_combat_advisor(self):
        # Repro 1 (Act 2 F19 R3): 28 incoming, Osty 3 HP, Bodyguard(5) + Dirge(X=5 -> 15) => 23 defense, 5 unblocked
        player_f19 = _necro_player(
            hp=40,
            energy=6,
            osty_hp=3,
            hand=[
                _card("BODYGUARD", "Bodyguard", ctype="Skill", cost="1", desc="Summon 5.", idx=0, target_type="Self"),
                _card(
                    "DIRGE",
                    "Dirge",
                    ctype="Skill",
                    cost="X",
                    desc="Summon 3 X times.\nAdd X Souls into your Draw Pile.",
                    idx=1,
                    target_type="Self",
                    keywords=[{"name": "Exhaust"}],
                ),
            ],
        )
        enemy_f19 = _enemy("tunneler_1", "TUNNELER", "Tunneler", hp=90, dmg=28)
        adv_f19 = turn_planner.build_combat_advisor(
            {"state_type": "monster", "battle": {"round": 3, "enemies": [enemy_f19]}, "player": player_f19}
        )
        self.assertEqual(adv_f19["est_unblocked"], 5)

        # Repro 2 (Act 2 F20 R1): 13 incoming (1x4 + 9), Osty 1 HP, Bodyguard(5) + Defend(5) => 11 defense, 2 unblocked
        player_f20 = _necro_player(
            hp=40,
            energy=2,
            osty_hp=1,
            hand=[
                _card("BODYGUARD", "Bodyguard", ctype="Skill", cost="1", desc="Summon 5.", idx=0, target_type="Self"),
                _card("DEFEND_NECROBINDER", "Defend", ctype="Skill", cost="1", desc="Gain 5 Block.", idx=1, target_type="Self"),
            ],
        )
        enemies_f20 = [
            _enemy("exo_1", "EXOSKELETON", "Exoskeleton", hp=30, dmg=1, hits=4),
            _enemy("exo_2", "EXOSKELETON", "Exoskeleton", hp=30, dmg=9, hits=1),
        ]
        adv_f20 = turn_planner.build_combat_advisor(
            {"state_type": "monster", "battle": {"round": 1, "enemies": enemies_f20}, "player": player_f20}
        )
        self.assertEqual(adv_f20["est_unblocked"], 2)

        # Repro 3 (Act 2 F24 R8): 22 incoming, Osty 1 HP, Bodyguard+(7) => 8 defense, 14 unblocked (not 7!)
        player_f24 = _necro_player(
            hp=30,
            energy=1,
            osty_hp=1,
            hand=[
                _card("BODYGUARD", "Bodyguard+", ctype="Skill", cost="1", desc="Summon 7.", idx=0, target_type="Self", is_upgraded=True),
            ],
        )
        enemy_f24 = _enemy("ento_1", "ENTOMANCER", "Entomancer", hp=120, dmg=22)
        adv_f24 = turn_planner.build_combat_advisor(
            {"state_type": "elite", "battle": {"round": 8, "enemies": [enemy_f24]}, "player": player_f24}
        )
        self.assertEqual(adv_f24["est_unblocked"], 14)

        # Pull Aggro gives BOTH Summon 4 and Gain 7 Block => 11 total mitigation on 15 incoming => 4 unblocked
        player_pa = _necro_player(
            hp=40,
            energy=2,
            osty_hp=0,
            hand=[
                _card("PULL_AGGRO", "Pull Aggro", ctype="Skill", cost="2", desc="Summon 4.\nGain 7 Block.", idx=0, target_type="Self"),
            ],
        )
        enemy_pa = _enemy("louse_progenitor_1", "LOUSE_PROGENITOR", "Louse Progenitor", hp=40, dmg=15)
        adv_pa = turn_planner.build_combat_advisor(
            {"state_type": "monster", "battle": {"round": 1, "enemies": [enemy_pa]}, "player": player_pa}
        )
        self.assertEqual(adv_pa["est_unblocked"], 4)

    # ------------------------------------------------------------------
    # Bug II.2: Never recommend 0-yield X-cost Exhaust card (Dirge) at 0 energy
    # ------------------------------------------------------------------
    def test_2_zero_energy_x_cost_exhaust_card_not_recommended(self):
        dirge = _card(
            "DIRGE",
            "Dirge",
            ctype="Skill",
            cost="X",
            desc="Summon 3 X times.\nAdd X Souls into your Draw Pile.",
            idx=0,
            target_type="Self",
            keywords=[{"name": "Exhaust"}],
        )
        self.assertFalse(combat_engine.is_scaling_or_engine_skill(dirge, energy=0))
        self.assertTrue(combat_engine.is_scaling_or_engine_skill(dirge, energy=1))

        # Tempest+ has X+1 so it still has yield at 0 energy
        tempest_plus = _card(
            "TEMPEST",
            "Tempest+",
            ctype="Skill",
            cost="X",
            desc="Channel X+1 Lightning.",
            idx=0,
            target_type="Self",
            is_upgraded=True,
        )
        self.assertTrue(combat_engine.is_scaling_or_engine_skill(tempest_plus, energy=0))

        # At 0 energy with only Dirge in hand -> must NOT recommend Dirge
        player_0e = _necro_player(hp=45, energy=0, osty_hp=1, hand=[dirge])
        enemy = _enemy("myte_1", "MYTE", "Myte", hp=40, dmg=12)
        adv_0e = turn_planner.build_combat_advisor(
            {"state_type": "monster", "battle": {"round": 3, "enemies": [enemy]}, "player": player_0e}
        )
        played_0e = [s.get("card_id") for s in adv_0e.get("recommended_sequence", []) if s.get("action") == "play_card"]
        self.assertNotIn("DIRGE", played_0e)

        # At 1 energy with Strike (1-cost) + Dirge (X-cost): playing Strike spends the 1 energy,
        # leaving 0 energy -> Dirge MUST NOT be appended after Strike.
        strike = _card("STRIKE_NECROBINDER", "Strike", ctype="Attack", cost="1", desc="Deal 6 damage.", idx=0)
        dirge_idx1 = dict(dirge, index=1)
        player_1e = _necro_player(hp=45, energy=1, osty_hp=1, hand=[strike, dirge_idx1])
        adv_1e = turn_planner.build_combat_advisor(
            {"state_type": "monster", "battle": {"round": 3, "enemies": [enemy]}, "player": player_1e}
        )
        seq_ids = [s.get("card_id") for s in adv_1e.get("recommended_sequence", []) if s.get("action") == "play_card"]
        if "STRIKE_NECROBINDER" in seq_ids:
            self.assertNotIn("DIRGE", seq_ids)

    # ------------------------------------------------------------------
    # Bug II.3: actuarial_advisory.act reads state["run"]["act"] in Act 2+
    # ------------------------------------------------------------------
    def test_3_actuarial_advisory_reads_run_act_in_act2(self):
        act2_shop_state = {
            "state_type": "shop",
            "run": {"act": 2, "floor": 19, "seed": "ZA0D8ZV4AZ1P", "ascension": 10},
            "player": {
                "character": "The Necrobinder",
                "hp": 44,
                "max_hp": 66,
                "gold": 120,
                "deck": [{"id": "STRIKE_NECROBINDER"}] * 16,
                "relics": [],
                "potions": [],
            },
            "shop": {"items": []},
        }
        adv = adaptive.get_actuarial_advisory(act2_shop_state)
        self.assertEqual(adv["act"], 2)
        expected_act2_rest = float(adaptive.get_macro_param("act2_rest_hp_threshold", 0.58, character="The Necrobinder"))
        self.assertAlmostEqual(adv["recommended_rest_hp_pct"], expected_act2_rest, places=4)

        manifest = context_compiler.compile_shop_manifest(act2_shop_state)
        self.assertEqual(manifest["act"], 2)
        self.assertEqual(manifest["actuarial_advisory"]["act"], 2)

        # Fallback to 1 when no act is specified anywhere; explicit top-level act still wins
        self.assertEqual(adaptive.get_actuarial_advisory({"player": {"character": "Silent"}})["act"], 1)
        self.assertEqual(adaptive.get_actuarial_advisory({"act": 3, "run": {"act": 2}})["act"], 3)

    # ------------------------------------------------------------------
    # Bug II.4: Unleash/Osty 'deals' parsing + Tunneler BURROWED block-break stun
    # ------------------------------------------------------------------
    def test_4a_unleash_and_osty_deals_damage_and_guaranteed_lethal(self):
        unleash = _card(
            "UNLEASH",
            "Unleash",
            ctype="Attack",
            cost="1",
            desc="Osty deals 19 damage.\nDeals additional damage equal to Osty's current HP.",
            idx=0,
        )
        fear_plus = _card(
            "FEAR",
            "Fear+",
            ctype="Attack",
            cost="1",
            desc="Deal 8 damage.\nApply 2 Vulnerable.",
            idx=1,
            is_upgraded=True,
        )
        poke = _card("POKE", "Poke", ctype="Attack", cost="0", desc="Osty deals 6 damage.", idx=2)
        bone_shards = _card(
            "BONE_SHARDS",
            "Bone Shards",
            ctype="Attack",
            cost="1",
            desc="If Osty is alive, he deals 9 damage to ALL enemies and you gain 9 Block.\nOsty dies.",
            idx=3,
            target_type="AllEnemies",
        )
        myte = _enemy("myte_1", "MYTE", "Myte", hp=20, dmg=14)
        player = _necro_player(hp=40, energy=2, osty_hp=13, hand=[unleash, fear_plus])

        self.assertEqual(combat_engine.estimate_card_damage(unleash, enemy=myte, player=player), 19)
        self.assertEqual(combat_engine.estimate_card_damage(unleash, enemy=myte, force_vulnerable=True, player=player), 28)
        # Summoning +5 Osty HP before Unleash scales base damage BEFORE Vulnerable: int((19+5)*1.5) == 36
        self.assertEqual(
            combat_engine.estimate_card_damage(unleash, enemy=myte, force_vulnerable=True, player=player, osty_hp_bonus=5),
            36,
        )
        self.assertEqual(combat_engine.estimate_card_damage(poke, enemy=myte, player=player), 6)
        self.assertEqual(combat_engine.estimate_card_damage(bone_shards, enemy=myte, player=player), 9)

        advisor = turn_planner.build_combat_advisor(
            {"state_type": "monster", "battle": {"round": 5, "enemies": [myte]}, "player": player}
        )
        self.assertTrue(advisor["has_guaranteed_lethal"])

    def test_4b_tunneler_burrowed_block_break_stun(self):
        # Repro (Act 2 F19 R4): Tunneler has BURROWED_POWER, 14 Block, Vulnerable, attacking for 28.
        # Drain Power deals 10 -> 15 with Vulnerable => breaks 14 Block => stuns Tunneler => 0 unblocked!
        drain_power = _card(
            "DRAIN_POWER",
            "Drain Power",
            ctype="Attack",
            cost="1",
            desc="Deal 10 damage.\nUpgrade 2 random cards in your Discard Pile.",
            idx=0,
        )
        def1 = _card("DEFEND_NECROBINDER", "Defend", ctype="Skill", cost="1", desc="Gain 5 Block.", idx=1, target_type="Self")
        def2 = _card("DEFEND_NECROBINDER", "Defend", ctype="Skill", cost="1", desc="Gain 5 Block.", idx=2, target_type="Self")
        player = _necro_player(hp=40, energy=2, osty_hp=1, hand=[drain_power, def1, def2])
        tunneler = _enemy(
            "tunneler_1",
            "TUNNELER",
            "Tunneler",
            hp=90,
            dmg=28,
            block=14,
            status=[
                {"id": "BURROWED_POWER", "name": "Burrowed", "amount": 1},
                {"id": "VULNERABLE_POWER", "name": "Vulnerable", "amount": 1},
            ],
        )
        advisor = turn_planner.build_combat_advisor(
            {"state_type": "monster", "battle": {"round": 4, "enemies": [tunneler]}, "player": player}
        )
        seq_ids = [s.get("card_id") for s in advisor.get("recommended_sequence", []) if s.get("action") == "play_card"]
        self.assertIn("DRAIN_POWER", seq_ids)
        self.assertEqual(advisor["est_unblocked"], 0)

        # Exact block break (14 damage vs 14 block) must also trigger AfterBlockBroken stun!
        exact_strike = _card("ASHEN_STRIKE", "Ashen Strike", ctype="Attack", cost="1", desc="Deal 14 damage.", idx=0)
        tunneler_no_vuln = _enemy(
            "tunneler_1",
            "TUNNELER",
            "Tunneler",
            hp=90,
            dmg=28,
            block=14,
            status=[{"id": "BURROWED_POWER", "name": "Burrowed", "amount": 1}],
        )
        player_exact = _necro_player(hp=40, energy=1, osty_hp=1, hand=[exact_strike, def1])
        adv_exact = turn_planner.build_combat_advisor(
            {"state_type": "monster", "battle": {"round": 4, "enemies": [tunneler_no_vuln]}, "player": player_exact}
        )
        exact_ids = [s.get("card_id") for s in adv_exact.get("recommended_sequence", []) if s.get("action") == "play_card"]
        self.assertEqual(exact_ids[0], "ASHEN_STRIKE")
        self.assertEqual(adv_exact["est_unblocked"], 0)

    # ------------------------------------------------------------------
    # Feature III.1: Multi-step game_over auto-advance after recap
    # ------------------------------------------------------------------
    @patch("sts2_auto.state.get_latest_run_data", return_value=None)
    @patch("sts2_auto.state.update_from_run_telemetry")
    def test_5a_defeat_multi_stage_game_over_advances_only_after_loss_recap(self, _mock_tel, _mock_rd):
        posted = []
        stage_frames = [
            {
                "state_type": "game_over",
                "run": {"act": 2, "floor": 24, "seed": "GO_DEFEAT_STAGE", "ascension": 10},
                "player": {"character": "The Necrobinder", "hp": 0, "max_hp": 66, "deck": []},
                "game_over": {
                    "is_victory": False,
                    "killed_by": "ENTOMANCER_ELITE",
                    "stage": "continue_ready",
                    "actionable_options": ["continue"],
                    "options": ["continue", "main_menu"],
                    "is_animating_summary": False,
                    "discovered_epochs": False,
                },
            },
            {
                "state_type": "game_over",
                "run": {"act": 2, "floor": 24, "seed": "GO_DEFEAT_STAGE", "ascension": 10},
                "player": {"character": "The Necrobinder", "hp": 0, "max_hp": 66, "deck": []},
                "game_over": {
                    "is_victory": False,
                    "stage": "animating_summary",
                    "actionable_options": [],
                    "options": ["main_menu"],
                    "is_animating_summary": True,
                    "discovered_epochs": False,
                },
            },
            {
                "state_type": "game_over",
                "run": {"act": 2, "floor": 24, "seed": "GO_DEFEAT_STAGE", "ascension": 10},
                "player": {"character": "The Necrobinder", "hp": 0, "max_hp": 66, "deck": []},
                "game_over": {
                    "is_victory": False,
                    "stage": "main_menu_ready",
                    "actionable_options": ["main_menu"],
                    "options": ["main_menu"],
                    "is_animating_summary": False,
                    "discovered_epochs": True,
                },
            },
            {
                "state_type": "menu",
                "menu_screen": "main",
                "options": [{"name": "singleplayer", "enabled": True}],
            },
        ]

        # Step 1: Must yield LOSS_RECAP_SUMMARY with ZERO menu_select posts
        y_loss = autoplay.step_autopilot(
            mode="coach",
            max_steps=5,
            api_get_fn=lambda: stage_frames[0],
            api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1],
            cache_path=self.cache_path,
            recap_dir=self.recap_dir,
        )
        self.assertEqual(y_loss["status"], "YIELD_FOR_AGENT")
        self.assertEqual(y_loss["yield_type"], "LOSS_RECAP_SUMMARY")
        self.assertEqual(posted, [])

        # Step 2: Inject reflection -> writes recap FIRST, then clicks continue -> waits animating -> clicks main_menu -> reaches menu
        idx_box = {"i": 0}
        recap_existed_before_first_post = {"ok": False}

        def get_stage():
            cur = stage_frames[min(idx_box["i"], len(stage_frames) - 1)]
            idx_box["i"] += 1
            return cur

        def post_stage(payload):
            if not posted:
                recap_existed_before_first_post["ok"] = os.path.isfile(
                    os.path.join(self.recap_dir, "recap_batch_1.md")
                )
            posted.append(dict(payload))
            return {"status": "ok"}

        reset_run_history()
        res_done = autoplay.inject_and_continue(
            {"model": "TestModel 1.0", "reflection": "F24 Entomancer 战败复盘。"},
            continue_run=True,
            mode="coach",
            max_steps=5,
            api_get_fn=get_stage,
            api_post_fn=post_stage,
            cache_path=self.cache_path,
            recap_dir=self.recap_dir,
        )
        self.assertEqual(res_done["status"], "RUN_COMPLETE")
        self.assertTrue(recap_existed_before_first_post["ok"])
        self.assertTrue(res_done["returned_to_menu"])
        self.assertEqual(res_done["game_over_actions"], ["continue", "main_menu"])
        self.assertEqual(
            posted,
            [
                {"action": "menu_select", "option": "continue"},
                {"action": "menu_select", "option": "main_menu"},
            ],
        )

    @patch("sts2_auto.state.get_latest_run_data", return_value=None)
    @patch("sts2_auto.state.update_from_run_telemetry")
    def test_5b_victory_daily_leaderboard_advance_and_combat_only_boundary(self, _mock_tel, _mock_rd):
        # Daily victory flow: intro -> continue_ready -> animating_summary -> leaderboard_ready -> main_menu_ready -> menu
        frames = [
            {
                "state_type": "game_over",
                "run": {"act": 3, "floor": 51, "seed": "GO_DAILY_WIN", "ascension": 0},
                "player": {"character": "Silent", "hp": 35, "max_hp": 70, "deck": []},
                "game_over": {"is_victory": True, "stage": "intro", "actionable_options": []},
            },
            {
                "state_type": "game_over",
                "run": {"act": 3, "floor": 51, "seed": "GO_DAILY_WIN", "ascension": 0},
                "player": {"character": "Silent", "hp": 35, "max_hp": 70, "deck": []},
                "game_over": {"is_victory": True, "stage": "continue_ready", "actionable_options": ["continue"]},
            },
            {
                "state_type": "game_over",
                "run": {"act": 3, "floor": 51, "seed": "GO_DAILY_WIN", "ascension": 0},
                "player": {"character": "Silent", "hp": 35, "max_hp": 70, "deck": []},
                "game_over": {"is_victory": True, "stage": "animating_summary", "actionable_options": []},
            },
            {
                "state_type": "game_over",
                "run": {"act": 3, "floor": 51, "seed": "GO_DAILY_WIN", "ascension": 0},
                "player": {"character": "Silent", "hp": 35, "max_hp": 70, "deck": []},
                "game_over": {"is_victory": True, "stage": "leaderboard_ready", "actionable_options": ["leaderboard"]},
            },
            {
                "state_type": "game_over",
                "run": {"act": 3, "floor": 51, "seed": "GO_DAILY_WIN", "ascension": 0},
                "player": {"character": "Silent", "hp": 35, "max_hp": 70, "deck": []},
                "game_over": {"is_victory": True, "stage": "main_menu_ready", "actionable_options": ["main_menu"]},
            },
            {"state_type": "menu", "menu_screen": "main", "options": [{"name": "singleplayer", "enabled": True}]},
        ]
        it = iter(frames)
        posted = []
        res = autoplay.step_autopilot(
            mode="coach",
            max_steps=5,
            api_get_fn=lambda: next(it),
            api_post_fn=lambda p: (posted.append(dict(p)), {"status": "ok"})[1],
            cache_path=self.cache_path,
            recap_dir=self.recap_dir,
        )
        self.assertEqual(res["status"], "RUN_COMPLETE")
        self.assertTrue(res["victory"])
        self.assertTrue(res["returned_to_menu"])
        self.assertEqual(res["game_over_actions"], ["continue", "leaderboard", "main_menu"])
        self.assertEqual(
            posted,
            [
                {"action": "menu_select", "option": "continue"},
                {"action": "menu_select", "option": "leaderboard"},
                {"action": "menu_select", "option": "main_menu"},
            ],
        )

        # combat_only must NEVER post any menu_select even when game_over has continue_ready
        posted_co = []
        res_co = autoplay.step_autopilot(
            mode="combat_only",
            max_steps=5,
            api_get_fn=lambda: frames[1],
            api_post_fn=lambda p: (posted_co.append(dict(p)), {"status": "ok"})[1],
            cache_path=self.cache_path,
            recap_dir=self.recap_dir,
        )
        self.assertEqual(res_co["status"], "RUN_COMPLETE")
        self.assertEqual(posted_co, [])


if __name__ == "__main__":
    unittest.main()

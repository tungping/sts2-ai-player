"""Regression & unit tests for Live Bugs A–I, Coach Rewards Auto-Claim Feat, and Phase 3a/3b."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

from sts2_auto.core import combat_engine as ce
from sts2_auto.core import draft_engine as de
from sts2_auto.core import event_engine as ee
from sts2_auto.core import route_shop_engine as rse
from sts2_auto.core import semantic_sieve as ss
from sts2_auto.core.session_cache import SessionCache
from sts2_auto.state import reset_run_history, run_history


class TestLiveBugfixesAndPhase3(unittest.TestCase):
    def setUp(self):
        reset_run_history()

    def tearDown(self):
        reset_run_history()

    # ── Bug A & Bug E: R30 Low-HP / BURROWED / Hallway Dominance Guardrails ───

    def test_01_r30_low_hp_survival_and_burrowed_and_hallway_guardrails(self):
        class _FakeReranker:
            top_k = 5
            needs_obs_state = False
            needs_turn_snapshot = False
            trees = None

            def __init__(self, target_card_id: str, pred: float = 1.8):
                self.target_card_id = target_card_id
                self.pred = pred

            def pick_best_index(self, cands, **kwargs):
                for i, c in enumerate(cands):
                    if str(c.get("card_id") or "").upper() == self.target_card_id:
                        return i, self.pred
                return 0, 0.0

        # Case 1 (Bug E — Regent F17 Boss R4 / Necrobinder F22 R6):
        # 31 HP, Incoming 24: Beam #0 plays Defends (unblk=9, leaves 22 HP >= 10 & >= 45%),
        # Fake R30 tries to override to greedy 3E Power Void Form (unblk=24, leaves 7 HP <= 8 -> vetoed!)
        hand_low_hp = [
            {"index": 0, "id": "DEFEND_REGENT", "name": "Defend", "type": "Skill", "cost": 1, "can_play": True, "description": "Gain 5 Block."},
            {"index": 1, "id": "DEFEND_REGENT", "name": "Defend", "type": "Skill", "cost": 1, "can_play": True, "description": "Gain 5 Block."},
            {"index": 2, "id": "DEFEND_REGENT", "name": "Defend", "type": "Skill", "cost": 1, "can_play": True, "description": "Gain 5 Block."},
            {"index": 3, "id": "VOID_FORM", "name": "Void Form", "type": "Power", "cost": 3, "can_play": True, "description": "First 2 cards free. End your turn."},
        ]
        enemy = {
            "entity_id": "BOSS_0", "id": "BOSS_0", "name": "Ceremonial Beast",
            "hp": 120, "max_hp": 120, "block": 0,
            "intents": [{"type": "Attack", "label": "24"}], "status": [],
        }
        player = {"character": "REGENT", "hp": 31, "max_hp": 75, "block": 0, "energy": 3, "stars": 0, "relics": [], "status": []}
        st = {"state_type": "boss", "player": player, "battle": {"round": 4, "room_type": "boss", "enemies": [enemy]}, "run": {"act": 1}}
        det = {}
        with patch.dict(os.environ, {"STS2_R30_SAFETY_GUARD_V1": "1", "STS2_CRN_RERANKER_ENABLED": "1"}):
            with patch("sts2_auto.core.crn_reranker.load_active_crn_reranker", return_value=_FakeReranker("VOID_FORM", 1.9)):
                card, _, _, _, unblk = ce.beam_search_best_turn_action(
                    hand=hand_low_hp, energy=3, stars=0, player=player, alive_enemies=[enemy],
                    enemy_threats={"BOSS_0": 24}, enemy_priority_fn=lambda e: 100, is_minion_fn=lambda e: False,
                    effective_block=0, hand_status_dmg=0, combat_state=st, _out_details=det,
                )
        self.assertIsNotNone(card)
        self.assertEqual(card["id"], "DEFEND_REGENT")
        self.assertEqual(det["crn_reranker_diag"].get("vetoed_by"), "low_hp_survival")

        # Case 2 (Bug E — F19 Tunneler BURROWED R4):
        # Enemy has BURROWED + 6 Block, incoming 28. Strike breaks block -> unblk=0; R30 tries to play Defend -> unblk=23 -> vetoed!
        hand_bur = [
            {"index": 0, "id": "STRIKE_NECROBINDER", "name": "Strike", "type": "Attack", "cost": 1, "target_type": "AnyEnemy", "can_play": True, "description": "Deal 6 damage."},
            {"index": 1, "id": "DEFEND_NECROBINDER", "name": "Defend", "type": "Skill", "cost": 1, "can_play": True, "description": "Gain 5 Block."},
        ]
        tunneler = {
            "entity_id": "TUNNELER_0", "id": "TUNNELER_0", "name": "Tunneler",
            "hp": 60, "max_hp": 60, "block": 6,
            "intents": [{"type": "Attack", "label": "28"}],
            "status": [{"id": "BURROWED", "name": "Burrowed", "amount": 1}],
        }
        p_bur = {"character": "NECROBINDER", "hp": 50, "max_hp": 66, "block": 0, "energy": 1, "stars": 0, "relics": [], "status": []}
        st_bur = {"state_type": "monster", "player": p_bur, "battle": {"round": 4, "room_type": "monster", "enemies": [tunneler]}, "run": {"act": 2}}
        det_bur = {}
        with patch.dict(os.environ, {"STS2_R30_SAFETY_GUARD_V1": "1", "STS2_CRN_RERANKER_ENABLED": "1"}):
            with patch("sts2_auto.core.crn_reranker.load_active_crn_reranker", return_value=_FakeReranker("DEFEND_NECROBINDER", 1.1)):
                card_b, _, _, _, _ = ce.beam_search_best_turn_action(
                    hand=hand_bur, energy=1, stars=0, player=p_bur, alive_enemies=[tunneler],
                    enemy_threats={"TUNNELER_0": 28}, enemy_priority_fn=lambda e: 100, is_minion_fn=lambda e: False,
                    effective_block=0, hand_status_dmg=0, combat_state=st_bur, _out_details=det_bur,
                )
        self.assertEqual(card_b["id"], "STRIKE_NECROBINDER")
        self.assertEqual(det_bur["crn_reranker_diag"].get("vetoed_by"), "burrowed_stun")

        # Verify STS2_R30_SAFETY_GUARD_V1 defaults OFF (opt-in only; rejected on 1,459 GCP gate)
        env_no_guard = {k: v for k, v in os.environ.items() if k != "STS2_R30_SAFETY_GUARD_V1"}
        env_no_guard["STS2_CRN_RERANKER_ENABLED"] = "1"
        det_def = {}
        with patch.dict(os.environ, env_no_guard, clear=True):
            with patch("sts2_auto.core.crn_reranker.load_active_crn_reranker", return_value=_FakeReranker("VOID_FORM", 1.9)):
                card_def, _, _, _, _ = ce.beam_search_best_turn_action(
                    hand=hand_low_hp, energy=3, stars=0, player=player, alive_enemies=[enemy],
                    enemy_threats={"BOSS_0": 24}, enemy_priority_fn=lambda e: 100, is_minion_fn=lambda e: False,
                    effective_block=0, hand_status_dmg=0, combat_state=st, _out_details=det_def,
                )
        self.assertEqual(card_def["id"], "VOID_FORM")
        self.assertIsNone(det_def["crn_reranker_diag"].get("vetoed_by"))

    # ── Bug B: Living Fog SmoggyPower (BlockedByHook) ────────────────────────

    def test_02_living_fog_smoggy_skill_lock(self):
        hand = [
            {"index": 0, "id": "DEFEND_NECROBINDER", "name": "Defend", "type": "Skill", "cost": 1, "can_play": True, "description": "Gain 5 Block."},
            {"index": 1, "id": "BODYGUARD", "name": "Bodyguard", "type": "Skill", "cost": 1, "can_play": True, "description": "Summon 5."},
            {"index": 2, "id": "STRIKE_NECROBINDER", "name": "Strike", "type": "Attack", "cost": 1, "target_type": "AnyEnemy", "can_play": True, "description": "Deal 6 damage."},
        ]
        en = {
            "entity_id": "LIVING_FOG_0", "id": "LIVING_FOG_0", "name": "Living Fog",
            "hp": 45, "max_hp": 45, "block": 0,
            "intents": [{"type": "Attack", "label": "9"}], "status": [],
        }
        p = {
            "character": "NECROBINDER", "hp": 50, "max_hp": 66, "block": 0, "energy": 3, "stars": 0,
            "relics": [], "status": [{"id": "SMOGGY_POWER", "name": "Smoggy", "amount": 1}],
        }
        det = {}
        with patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"}):
            ce.beam_search_best_turn_action(
                hand=hand, energy=3, stars=0, player=p, alive_enemies=[en],
                enemy_threats={"LIVING_FOG_0": 9}, enemy_priority_fn=lambda e: 100, is_minion_fn=lambda e: False,
                effective_block=0, hand_status_dmg=0, _out_details=det,
            )
        skill_steps = [
            st for st in det["best_plan_steps"]
            if st.get("action") == "play_card" and st.get("card_id") in ("DEFEND_NECROBINDER", "BODYGUARD")
        ]
        # SmoggyPower allows AT MOST 1 Skill per turn!
        self.assertLessEqual(len(skill_steps), 1)

        # Afflicted SMOG Skill must be skipped completely
        hand[0]["affliction"] = "SMOG"
        hand[1]["affliction"] = "SMOG"
        det2 = {}
        with patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"}):
            card2, _, _, _, _ = ce.beam_search_best_turn_action(
                hand=hand, energy=3, stars=0, player=p, alive_enemies=[en],
                enemy_threats={"LIVING_FOG_0": 9}, enemy_priority_fn=lambda e: 100, is_minion_fn=lambda e: False,
                effective_block=0, hand_status_dmg=0, _out_details=det2,
            )
        self.assertEqual(card2["id"], "STRIKE_NECROBINDER")

    # ── Bug G: Void Form Remaining Free Plays ────────────────────────────────

    def test_03_void_form_restores_base_cost_after_free_plays_exhausted(self):
        # Void Form active (2 free plays), 1 card already played -> only 1 free play left!
        # Game reports live cost=0 for all hand cards, while base_cost is 2 / 2 / 2 on 3 cards with Energy=2.
        # Beam must play at most 2 cards (1 free + 1 paid for 2E), NEVER all 3 cards!
        hand = [
            {"index": 0, "id": "SOVEREIGN_BLADE", "name": "Sovereign Blade", "type": "Attack", "cost": 0, "base_cost": 2, "target_type": "AnyEnemy", "can_play": True, "description": "Deal 15 damage."},
            {"index": 1, "id": "STRIKE_REGENT", "name": "Strike", "type": "Attack", "cost": 0, "base_cost": 2, "target_type": "AnyEnemy", "can_play": True, "description": "Deal 6 damage."},
            {"index": 2, "id": "DEFEND_REGENT", "name": "Defend", "type": "Skill", "cost": 0, "base_cost": 2, "can_play": True, "description": "Gain 5 Block."},
        ]
        en = {
            "entity_id": "E0", "id": "E0", "name": "Enemy", "hp": 80, "max_hp": 80, "block": 0,
            "intents": [{"type": "Attack", "label": "10"}], "status": [],
        }
        p = {
            "character": "REGENT", "hp": 50, "max_hp": 75, "block": 0, "energy": 2, "stars": 0,
            "cards_played_this_turn": 1,
            "relics": [], "status": [{"id": "VOID_FORM_POWER", "name": "Void Form", "amount": 2}],
        }
        det = {}
        with patch.dict(os.environ, {"STS2_CRN_RERANKER_ENABLED": "0"}):
            ce.beam_search_best_turn_action(
                hand=hand, energy=2, stars=0, player=p, alive_enemies=[en],
                enemy_threats={"E0": 10}, enemy_priority_fn=lambda e: 100, is_minion_fn=lambda e: False,
                effective_block=0, hand_status_dmg=0, _out_details=det,
            )
        played = [s for s in det["best_plan_steps"] if s.get("action") == "play_card"]
        self.assertLessEqual(len(played), 2)

    # ── Bug C, F, H: Live Wait Synchronization ───────────────────────────────

    def test_04_live_wait_photon_cut_modal_soul_settle_and_end_turn_debounce(self):
        # Bug F: Photon Cut MUST wait until hand_select modal opens
        before_pc = {
            "state_type": "combat", "battle": {"round": 3, "is_play_phase": True, "enemies": [{"entity_id": "N0", "hp": 40, "block": 0, "status": []}]},
            "player": {"energy": 3, "block": 0, "hp": 60, "hand": [{"id": "PHOTON_CUT", "index": 0, "can_play": True}, {"id": "GLITTERSTREAM", "index": 1, "can_play": True}]},
        }
        polls_pc = [
            # Poll 1: damage applied, energy spent, hand changed — modal NOT open yet!
            {"state_type": "combat", "battle": {"round": 3, "is_play_phase": True, "enemies": [{"entity_id": "N0", "hp": 30, "block": 0, "status": []}]},
             "player": {"energy": 2, "block": 0, "hp": 60, "hand": [{"id": "GLITTERSTREAM", "index": 0, "can_play": True}]}},
            # Poll 2: hand_select opens!
            {"state_type": "hand_select", "hand_select": {"cards": [{"id": "GLITTERSTREAM", "index": 0}]},
             "battle": {"round": 3, "is_play_phase": True, "enemies": [{"entity_id": "N0", "hp": 30, "block": 0, "status": []}]},
             "player": {"energy": 2, "block": 0, "hp": 60, "hand": []}},
        ]
        idx_box = {"i": 0}
        def _get_pc():
            res = polls_pc[min(idx_box["i"], len(polls_pc) - 1)]
            idx_box["i"] += 1
            return res

        pc_card = {"id": "PHOTON_CUT", "type": "Attack", "cost": 1, "description": "Deal 10 damage. Draw 1 card. Put a card from your Hand on top of your Draw Pile."}
        with patch("sts2_auto.core.combat_engine.time.sleep", return_value=None):
            ce._wait_for_live_state_after_action(before_pc, "play_card", pc_card, timeout=0.5, poll_interval=0.01, api_get_fn=_get_pc, target_id="N0")
        self.assertGreaterEqual(idx_box["i"], 2)

        # Bug H: _wait_for_live_turn_end waits until round advances
        before_et = {"state_type": "combat", "battle": {"round": 3, "is_play_phase": True}}
        polls_et = [
            {"state_type": "combat", "battle": {"round": 3, "is_play_phase": True}},
            {"state_type": "combat", "battle": {"round": 4, "is_play_phase": True}},
        ]
        et_i = {"i": 0}
        def _get_et():
            r = polls_et[min(et_i["i"], len(polls_et) - 1)]
            et_i["i"] += 1
            return r

        with patch("sts2_auto.core.combat_engine.time.sleep", return_value=None):
            ce._wait_for_live_turn_end(before_et, timeout=0.5, poll_interval=0.01, api_get_fn=_get_et)
        self.assertEqual(et_i["i"], 2)

    # ── Observations D & I: Bone Shards / Countdown / Multi-Cast atomic_diffs ─

    def test_05_upgrade_atomic_diffs_bone_shards_countdown_multicast(self):
        bs_b = {"id": "BONE_SHARDS", "cost": 1, "description": "If Osty is alive, he deals 9 damage to ALL enemies and you gain 9 Block. Osty dies."}
        bs_u = {"id": "BONE_SHARDS", "cost": 1, "description": "If Osty is alive, he deals 12 damage to ALL enemies and you gain 12 Block. Osty dies."}
        d_bs = ss.diff_card_upgrade(bs_b, base_wiki=bs_b, upg_wiki=bs_u)
        self.assertEqual(d_bs["atomic_diffs"].get("osty_damage"), 3)
        self.assertEqual(d_bs["atomic_diffs"].get("block"), 3)

        cd_b = {"id": "COUNTDOWN", "cost": 1, "type": "Power", "description": "At the start of your turn, apply 6 Doom to a random enemy."}
        cd_u = {"id": "COUNTDOWN", "cost": 1, "type": "Power", "description": "At the start of your turn, apply 9 Doom to a random enemy."}
        d_cd = ss.diff_card_upgrade(cd_b, base_wiki=cd_b, upg_wiki=cd_u)
        self.assertEqual(d_cd["atomic_diffs"].get("doom"), 3)

        mc_b = {"id": "MULTI_CAST", "cost": "X", "description": "Evoke your rightmost Orb X times."}
        mc_u = {"id": "MULTI_CAST", "cost": "X", "description": "Evoke your rightmost Orb X+1 times."}
        d_mc = ss.diff_card_upgrade(mc_b, base_wiki=mc_b, upg_wiki=mc_u)
        self.assertEqual(d_mc["atomic_diffs"].get("evoke_count"), 1)
        self.assertTrue(d_mc["has_semantic_leap"])

    # ── Feat: Coach Rewards Auto-Claim (Relic -> Gold -> Open-Slot Potion / Yield Full) ─

    def test_06_coach_rewards_relic_before_gold_and_potion_slot_gating(self):
        # 1. Gold appears at index 0, Relic at index 1, Potion at index 2 (open slot) -> MUST claim Relic (1) FIRST!
        st_open = {
            "state_type": "rewards",
            "player": {"character": "SILENT", "hp": 60, "max_hp": 70, "potions": [{"slot": 0, "id": "FIRE_POTION"}], "max_potion_slots": 3, "relics": []},
            "rewards": {
                "items": [
                    {"index": 0, "type": "gold", "amount": 25},
                    {"index": 1, "type": "relic", "relic_id": "DRAGON_FRUIT", "name": "Dragon Fruit"},
                    {"index": 2, "type": "potion", "potion_id": "BLOCK_POTION", "name": "Block Potion"},
                ],
                "can_proceed": True,
            },
        }
        posts1 = []
        res1 = ee.handle_rewards(st_open, api_post_fn=lambda p: posts1.append(p) or {"status": "ok"}, yield_for_agent=True)
        self.assertIsNone(res1)
        self.assertEqual(posts1, [{"action": "claim_reward", "index": 1}])

        # 2. Next frame: Gold (0) and Potion (2, open slot) -> claims Gold (0) SECOND!
        st_open["rewards"]["items"] = [st_open["rewards"]["items"][0], st_open["rewards"]["items"][2]]
        posts2 = []
        res2 = ee.handle_rewards(st_open, api_post_fn=lambda p: posts2.append(p) or {"status": "ok"}, yield_for_agent=True)
        self.assertIsNone(res2)
        self.assertEqual(posts2, [{"action": "claim_reward", "index": 0}])

        # 3. Next frame: Potion (2) with OPEN slot -> auto-claims Potion (2) without yielding!
        st_open["rewards"]["items"] = [st_open["rewards"]["items"][1]]
        posts3 = []
        res3 = ee.handle_rewards(st_open, api_post_fn=lambda p: posts3.append(p) or {"status": "ok"}, yield_for_agent=True)
        self.assertIsNone(res3)
        self.assertEqual(posts3, [{"action": "claim_reward", "index": 2}])

        # 4. Full potion slots under Coach (yield_for_agent=True) -> yields OUT_OF_COMBAT_DECISION for Coach!
        st_full = {
            "state_type": "rewards",
            "player": {
                "character": "SILENT", "hp": 60, "max_hp": 70, "relics": [], "max_potion_slots": 2,
                "potions": [{"slot": 0, "id": "FIRE_POTION", "name": "Fire Potion"}, {"slot": 1, "id": "WEAK_POTION", "name": "Weak Potion"}],
            },
            "rewards": {
                "items": [{"index": 0, "type": "potion", "potion_id": "BLOCK_POTION", "name": "Block Potion"}],
                "can_proceed": True,
            },
        }
        posts4 = []
        res4 = ee.handle_rewards(st_full, api_post_fn=lambda p: posts4.append(p) or {"status": "ok"}, yield_for_agent=True)
        self.assertIsInstance(res4, dict)
        self.assertEqual(res4.get("status"), "YIELD_FOR_AGENT")
        self.assertEqual(res4.get("decision_focus"), "potion_replacement")
        self.assertEqual(posts4, [])

        # 5. Coach injects replacement via autoplay.normalize_and_apply_injection (end-to-end!)
        import autoplay as ap
        with tempfile.TemporaryDirectory() as tmpdir:
            sc = SessionCache(cache_path=os.path.join(tmpdir, "session_cache.json"))
            sc.set_last_yield({"yield_type": "OUT_OF_COMBAT_DECISION", "screen_type": "rewards"})
            inj_res = ap.normalize_and_apply_injection(
                {"action": "replace_potion", "discard_slot": 1, "index": 0},
                sc,
                current_state=st_full,
                write_handoff=False,
            )
            self.assertEqual(inj_res.get("decision_key"), "rewards")
            posts5 = []
            res5 = ee.handle_rewards(st_full, api_post_fn=lambda p: posts5.append(p) or {"status": "ok"}, yield_for_agent=True, session_cache=sc)
            self.assertIsNone(res5)
            self.assertEqual(posts5, [{"action": "discard_potion", "slot": 1}, {"action": "claim_reward", "index": 0}])

            # 6. Coach injects skip_potion -> skips potion and proceeds!
            sc.set_last_yield({"yield_type": "OUT_OF_COMBAT_DECISION", "screen_type": "rewards"})
            ap.normalize_and_apply_injection(
                {"action": "skip_potion"},
                sc,
                current_state=st_full,
                write_handoff=False,
            )
            posts6 = []
            res6 = ee.handle_rewards(st_full, api_post_fn=lambda p: posts6.append(p) or {"status": "ok"}, yield_for_agent=True, session_cache=sc)
            self.assertIsNone(res6)
            self.assertEqual(posts6, [{"action": "proceed"}])

        # 7. Belt Buckle with 0 potions under Coach -> yields potion_replacement instead of silently grabbing!
        run_history.pop("skipped_potion_on_floor", None)
        st_bb = {
            "state_type": "rewards",
            "run": {"floor": 5, "act": 1},
            "player": {
                "character": "SILENT", "hp": 60, "max_hp": 70, "max_potion_slots": 3,
                "relics": [{"id": "BELT_BUCKLE"}], "potions": [],
            },
            "rewards": {
                "items": [{"index": 0, "type": "potion", "potion_id": "BLOCK_POTION", "name": "Block Potion"}],
                "can_proceed": True,
            },
        }
        posts_bb = []
        res_bb = ee.handle_rewards(st_bb, api_post_fn=lambda p: posts_bb.append(p) or {"status": "ok"}, yield_for_agent=True)
        self.assertIsInstance(res_bb, dict)
        self.assertEqual(res_bb.get("status"), "YIELD_FOR_AGENT")
        self.assertEqual(res_bb.get("decision_focus"), "potion_replacement")
        self.assertEqual(posts_bb, [])

    # ── EIDOLON / KNIFE_TRAP Exhaust Replay Bugfix + 9 Potion Trigger Alignment ─

    def test_07_eidolon_knife_trap_exhaust_fix_and_potion_trigger_alignment(self):
        posts = []
        st = {
            "in_combat": True,
            "player": {"character": "SILENT", "hp": 50, "max_hp": 70, "energy": 2, "stars": 0, "relics": [], "status": []},
            "battle": {"round": 2, "enemies": [{"entity_id": "E0", "hp": 40, "intents": []}]},
            "hand_select": {
                "prompt": "Choose a card to Exhaust", "mode": "simple", "min_select": 1, "max_select": 1,
                "cards": [
                    {"index": 0, "id": "KNIFE_TRAP", "name": "Knife Trap", "type": "Skill", "cost": 2, "description": "Play every Shiv in your Exhaust Pile on a random enemy."},
                    {"index": 1, "id": "EIDOLON", "name": "Eidolon", "type": "Skill", "cost": 2, "description": "Exhaust your hand. Play from Exhaust Pile."},
                    {"index": 2, "id": "STRIKE_SILENT", "name": "Strike", "type": "Attack", "cost": 1, "description": "Deal 6 damage."},
                ],
            },
        }
        res = ee.handle_hand_select(st, api_post_fn=lambda p: posts.append(p) or {"status": "ok"}, yield_for_agent=True)
        self.assertIsNone(res)
        self.assertEqual([p["card_index"] for p in posts if p["action"] == "combat_select_card"], [2])

        # Potion trigger alignment: TOUCH_OF_INSANITY with terse prompt picks higher-cost card
        posts2 = []
        st["hand_select"] = {
            "prompt": "Choose a card", "mode": "simple", "min_select": 1, "max_select": 1,
            "cards": [
                {"index": 0, "id": "BACKFLIP", "name": "Backflip", "type": "Skill", "cost": 0, "description": "Gain 5 Block. Draw 2 cards."},
                {"index": 1, "id": "DASH", "name": "Dash", "type": "Attack", "cost": 2, "description": "Gain 10 Block. Deal 10 damage."},
            ],
        }
        run_history["last_combat_trigger_id"] = "TOUCH_OF_INSANITY"
        run_history["last_combat_trigger_round"] = 2
        ee.handle_hand_select(st, api_post_fn=lambda p: posts2.append(p) or {"status": "ok"})
        self.assertEqual([p["card_index"] for p in posts2 if p["action"] == "combat_select_card"], [1])

    # ── Phase 3a: 4 sts2.dll Combat Enchantments (ADROIT, SOWN, MOMENTUM, SWIFT) ─

    def test_08_phase3a_combat_enchantments_adroit_sown_momentum_swift(self):
        with patch.dict(os.environ, {"STS2_PHASE3_MECH_V1": "1", "STS2_CRN_RERANKER_ENABLED": "0"}):
            # ADROIT adds Block to an Attack without explicit "Gain N Block" text
            atk_adroit = {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1, "description": "Deal 6 damage.", "enchantment": "ADROIT", "enchantment_amount": 4}
            self.assertEqual(ce.estimate_card_block(atk_adroit, player={"status": [{"id": "DEXTERITY", "amount": 1}]}), 5)

            # SOWN grants +Amount Energy on play, enabling a 2nd card at 1 initial Energy!
            hand_sown = [
                {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1, "target_type": "AnyEnemy", "can_play": True, "description": "Deal 6 damage.", "enchantment": "SOWN", "enchantment_amount": 1},
                {"index": 1, "id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": 1, "can_play": True, "description": "Gain 5 Block."},
            ]
            en = {"entity_id": "E0", "id": "E0", "name": "Enemy", "hp": 50, "max_hp": 50, "block": 0, "intents": [{"type": "Attack", "label": "5"}], "status": []}
            p = {"character": "IRONCLAD", "hp": 60, "max_hp": 80, "block": 0, "energy": 1, "stars": 0, "relics": [], "status": []}
            det = {}
            ce.beam_search_best_turn_action(
                hand=hand_sown, energy=1, stars=0, player=p, alive_enemies=[en],
                enemy_threats={"E0": 5}, enemy_priority_fn=lambda e: 100, is_minion_fn=lambda e: False,
                effective_block=0, hand_status_dmg=0, _out_details=det,
            )
            played_ids = [s["card_id"] for s in det["best_plan_steps"] if s.get("action") == "play_card"]
            self.assertEqual(played_ids, ["STRIKE_IRONCLAD", "DEFEND_IRONCLAD"])
            self.assertEqual(det["best_unblocked"], 0)

            # MOMENTUM prefers enchanted Strike over identical non-enchanted Strike
            hand_mom = [
                {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1, "target_type": "AnyEnemy", "can_play": True, "description": "Deal 6 damage."},
                {"index": 1, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1, "target_type": "AnyEnemy", "can_play": True, "description": "Deal 6 damage.", "enchantment": "MOMENTUM", "enchantment_amount": 3},
            ]
            det_m = {}
            card_m, _, _, _, _ = ce.beam_search_best_turn_action(
                hand=hand_mom, energy=1, stars=0, player=p, alive_enemies=[en],
                enemy_threats={"E0": 0}, enemy_priority_fn=lambda e: 100, is_minion_fn=lambda e: False,
                effective_block=0, hand_status_dmg=0, _out_details=det_m,
            )
            self.assertEqual(card_m["index"], 1)

            # SWIFT exact enchantment_amount prefers SWIFT(3) over SWIFT(1) when spare energy exists to play drawn cards
            hand_sw = [
                {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1, "target_type": "AnyEnemy", "can_play": True, "description": "Deal 6 damage.", "enchantment": "SWIFT", "enchantment_amount": 1},
                {"index": 1, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1, "target_type": "AnyEnemy", "can_play": True, "description": "Deal 6 damage.", "enchantment": "SWIFT", "enchantment_amount": 3},
            ]
            p_sw = dict(p, energy=2)
            det_sw = {}
            card_sw, _, _, _, _ = ce.beam_search_best_turn_action(
                hand=hand_sw, energy=2, stars=0, player=p_sw, alive_enemies=[en],
                enemy_threats={"E0": 0}, enemy_priority_fn=lambda e: 100, is_minion_fn=lambda e: False,
                effective_block=0, hand_status_dmg=0, _out_details=det_sw,
            )
            self.assertEqual(card_sw["index"], 1)

    # ── Phase 3b: OOC Relics (Shop Relic Valuation & Draft Synergy) ──────────

    def test_09_phase3b_ooc_relics_shop_and_draft(self):
        with patch.dict(os.environ, {"STS2_PHASE3_MECH_V1": "1"}):
            # Lee's Waffle spikes massively at low HP
            waffle = {"relic_id": "LEES_WAFFLE", "name": "Lee's Waffle", "description": "Raise Max HP by 7 and heal all HP."}
            self.assertGreaterEqual(rse.evaluate_shop_relic(waffle, hp_pct=0.40, act=2), 120.0)
            self.assertLess(rse.evaluate_shop_relic(waffle, hp_pct=0.95, act=2), 85.0)
            # Cauldron penalized under Sozu
            cauldron = {"relic_id": "CAULDRON", "name": "Cauldron", "description": "Brews 5 random Potions."}
            self.assertGreaterEqual(rse.evaluate_shop_relic(cauldron, held_relics=[], potions=[], max_potions=3), 85.0)
            self.assertLessEqual(rse.evaluate_shop_relic(cauldron, held_relics=[{"id": "SOZU"}], potions=[], max_potions=3), 30.0)
            # Draft synergy: Mystic Lighter boosts enchanted Attack on a realistic deck
            starter_deck = (
                [{"id": "STRIKE_SILENT", "name": "Strike", "type": "Attack", "cost": 1, "description": "Deal 6 damage."}] * 5
                + [{"id": "DEFEND_SILENT", "name": "Defend", "type": "Skill", "cost": 1, "description": "Gain 5 Block."}] * 5
            )
            atk_enc = {"id": "QUICK_SLASH", "name": "Quick Slash", "type": "Attack", "cost": 1, "description": "Deal 8 damage. Draw 1 card.", "enchantment": "SHARP"}
            sc_no_rel = de.evaluate_card(atk_enc, deck=starter_deck, character="SILENT", relics=[])
            sc_ml = de.evaluate_card(atk_enc, deck=starter_deck, character="SILENT", relics=[{"id": "MYSTIC_LIGHTER"}])
            self.assertGreater(sc_ml, sc_no_rel + 10.0)


if __name__ == "__main__":
    unittest.main()

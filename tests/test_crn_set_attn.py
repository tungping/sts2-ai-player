"""Unit tests for `sts2_auto.core.crn_set_attn` (`crn_pairwise_set_attn_v1`)."""

from __future__ import annotations

import json
import os
import random
import tempfile
import unittest

from sts2_auto.core import crn_reranker as cr
from sts2_auto.core import crn_set_attn as sa


def _make_sample_pair_states():
    """Return `(obs_state, live_combat_state, candidates)` representing the exact same turn."""
    hand = [
        {
            "id": "GO_FOR_THE_EYES", "upgraded": True, "cost": 0, "type": "Attack",
            "index": 0, "rarity": "Common", "target_type": "AnyEnemy", "can_play": True,
            "stats": {"damage": 5, "weakpower": 2},
            "damage_by_target": [{"target_index": 0, "damage": 5}, {"target_index": 1, "damage": 5}],
        },
        {
            "id": "COOLHEADED", "upgraded": True, "cost": 1, "type": "Skill",
            "index": 2, "rarity": "Common", "target_type": "Self", "can_play": True,
            "stats": {"calculatedblock": 0},
        },
    ]
    draw = [
        {"id": "COLD_SNAP", "upgraded": False, "cost": 1, "type": "Attack"},
        {"id": "DEFEND_DEFECT", "upgraded": False, "cost": 1, "type": "Skill"},
        {"id": "COLD_SNAP", "upgraded": False, "cost": 1, "type": "Attack"},
        {"id": "ASCENDERS_BANE", "upgraded": False, "cost": 0, "type": "Curse"},
    ]
    disc = [{"id": "STRIKE_DEFECT", "upgraded": True, "cost": 1, "type": "Attack"}]
    exh = [{"id": "BOOT_SEQUENCE", "upgraded": False, "cost": 0, "type": "Skill"}]
    relics = [
        {"id": "CRACKED_CORE", "vars": {"Lightning": 1}},
        {"id": "PEN_NIB", "counter": 9},
    ]
    enemies = [
        {
            "index": 0, "entity_id": "TORCH_HEAD_AMALGAM_0", "id": "TORCH_HEAD_AMALGAM",
            "hp": 211, "max_hp": 211, "block": 0, "is_minion": True,
            "intents": [{"type": "Attack", "damage": 16, "hits": 2}],
            "powers": [{"id": "MINION", "amount": 1}],
        },
        {
            "index": 1, "entity_id": "QUEEN_1", "id": "QUEEN",
            "hp": 420, "max_hp": 420, "block": 12, "is_minion": False,
            "intents": [{"type": "Buff"}, {"type": "Attack", "damage": 20, "hits": 1}],
            "powers": [{"id": "STRENGTH", "amount": 2}, {"id": "VULNERABLE", "amount": 2}],
        },
    ]
    p_powers = [{"id": "PLATING", "amount": 4}, {"id": "STRENGTH_POWER", "amount": 1}]
    orbs = [{"type": "Lightning", "passive_val": 3, "evoke_val": 8}, {"type": "Frost", "passive_val": 2, "evoke_val": 5}]

    obs_state = {
        "act": 3, "floor": 48, "round": 2, "room_type": "boss", "encounter_id": "QUEEN_BOSS",
        "player": {
            "character": "DEFECT", "hp": 60, "max_hp": 100, "block": 5, "energy": 3, "max_energy": 3,
            "stars": 0, "cards_played_this_turn": 1, "attacks_played_this_turn": 0,
            "powers": [{"id": "PLATING", "amount": 4}, {"id": "STRENGTH", "amount": 1}],
            "orb_slots": 3, "orbs": orbs,
            "osty": {"alive": True, "hp": 7, "max_hp": 10, "block": 0},
        },
        "hand": hand,
        "draw_pile": draw,
        "discard_pile": disc,
        "exhaust_pile": exh,
        "relics": relics,
        "potions": [{"id": "BLOCK_POTION", "slot": 0}],
        "enemies": enemies,
    }
    live_state = {
        "run": {"act": 3, "floor": 48, "ascension": 10},
        "battle": {"room_type": "boss", "round": 2, "enemies": enemies},
        "player": {
            "character": "DEFECT", "hp": 60, "max_hp": 100, "block": 5, "energy": 3, "max_energy": 3,
            "stars": 0, "cards_played_this_turn": 1, "attacks_played_this_turn": 0,
            "powers": p_powers, "status": p_powers,
            "orb_slots": 3, "orbs": orbs,
            "pets": [{"id": "OSTY", "alive": True, "hp": 7, "max_hp": 10, "block": 0}],
            "hand": hand,
            "draw_pile": list(reversed(draw)),
            "discard_pile": disc,
            "exhaust_pile": exh,
            "relics": relics,
            "potions": [{"id": "BLOCK_POTION", "slot": 0}],
        },
    }
    cands = [
        {
            "card_index": 2, "card_id": "COOLHEADED", "upgraded": True, "cost": 1,
            "card_type": "Skill", "target_type": "Self", "target": "",
            "beam_score": -100.0, "est_unblk": 12, "trace": ["Coolheaded+", "Go for the Eyes+"],
        },
        {
            "card_index": 0, "card_id": "GO_FOR_THE_EYES", "upgraded": True, "cost": 0,
            "card_type": "Attack", "target_type": "AnyEnemy", "target": "TORCH_HEAD_AMALGAM_0",
            "beam_score": -115.0, "est_unblk": 8, "trace": ["Go for the Eyes+"],
        },
    ]
    return obs_state, live_state, cands


def _make_synthetic_artifact(
    *,
    d_model: int = 16,
    n_heads: int = 4,
    n_layers: int = 2,
    d_ff: int = 32,
    cand_hidden: int = 24,
    seed: int = 7,
    use_card_emb: bool = True,
    use_relic_emb: bool = True,
    use_sym_te: bool = True,
    eb_only: bool = True,
    tau: float = 0.20,
    schema_ver: int = 1,
):
    rng = random.Random(seed)
    dims = sa.schema_dims(schema_ver)

    def _mat(r, c, scale=0.05):
        return [[round(rng.uniform(-scale, scale), 6) for _ in range(c)] for _ in range(r)]

    def _vec(n, val=0.0, scale=0.0):
        return [round(val + (rng.uniform(-scale, scale) if scale else 0.0), 6) for _ in range(n)]

    power_vocab = {"STRENGTH": 0, "VULNERABLE": 1, "PLATING": 2, "MINION": 3, "AIM": 4}
    card_vocab = {"COOLHEADED": 1, "GO_FOR_THE_EYES": 2, "COLD_SNAP": 3}
    relic_vocab = {"CRACKED_CORE": 1, "PEN_NIB": 2}

    w = {
        "zone_emb": _mat(len(sa.ZONE_NAMES), d_model),
        "pow_emb": _mat(len(power_vocab), d_model),
    }
    if use_card_emb:
        ce = _mat(len(card_vocab) + 1, d_model)
        ce[0] = [0.0] * d_model
        w["card_emb"] = ce
    if use_relic_emb:
        re_ = _mat(len(relic_vocab) + 1, d_model)
        re_[0] = [0.0] * d_model
        w["relic_emb"] = re_

    for name, in_dim in (
        ("ctx_proj", dims["ctx"]),
        ("hand_proj", dims["hand"]),
        ("pile_proj", dims["pile"]),
        ("relic_proj", dims["relic"]),
        ("orb_proj", dims["orb"]),
        ("enemy_proj", dims["enemy"]),
    ):
        w[f"{name}.weight"] = _mat(d_model, in_dim)
        w[f"{name}.bias"] = _vec(d_model, scale=0.02)
        w[f"{name}_ln.weight"] = _vec(d_model, val=1.0)
        w[f"{name}_ln.bias"] = _vec(d_model, val=0.0)

    for li in range(n_layers):
        w[f"sab.{li}.ln1.weight"] = _vec(d_model, val=1.0)
        w[f"sab.{li}.ln1.bias"] = _vec(d_model, val=0.0)
        w[f"sab.{li}.qkv.weight"] = _mat(3 * d_model, d_model)
        w[f"sab.{li}.qkv.bias"] = _vec(3 * d_model, scale=0.02)
        w[f"sab.{li}.o.weight"] = _mat(d_model, d_model)
        w[f"sab.{li}.o.bias"] = _vec(d_model, scale=0.02)
        w[f"sab.{li}.ln2.weight"] = _vec(d_model, val=1.0)
        w[f"sab.{li}.ln2.bias"] = _vec(d_model, val=0.0)
        w[f"sab.{li}.ff1.weight"] = _mat(d_ff, d_model)
        w[f"sab.{li}.ff1.bias"] = _vec(d_ff, scale=0.02)
        w[f"sab.{li}.ff2.weight"] = _mat(d_model, d_ff)
        w[f"sab.{li}.ff2.bias"] = _vec(d_model, scale=0.02)

    w["final_ln.weight"] = _vec(d_model, val=1.0)
    w["final_ln.bias"] = _vec(d_model, val=0.0)
    af_dim = dims["act"] + (2 if use_sym_te else 0)
    w["cand_fc1.weight"] = _mat(cand_hidden, 4 * d_model + af_dim)
    w["cand_fc1.bias"] = _vec(cand_hidden, scale=0.02)
    w["cand_ln1.weight"] = _vec(cand_hidden, val=1.0)
    w["cand_ln1.bias"] = _vec(cand_hidden, val=0.0)
    w["u_head.weight"] = _mat(2, cand_hidden)
    w["u_head.bias"] = _vec(2, scale=0.01)
    w["skip_win_w"] = _vec(4, scale=0.05)
    w["skip_hp_w"] = _vec(4, scale=0.2)

    if schema_ver == 4:
        sname, sver_str = sa.SCHEMA_NAME_V4, sa.SCHEMA_VERSION_V4
    elif schema_ver == 3:
        sname, sver_str = sa.SCHEMA_NAME_V3, sa.SCHEMA_VERSION_V3
    elif schema_ver == 2:
        sname, sver_str = sa.SCHEMA_NAME_V2, sa.SCHEMA_VERSION_V2
    else:
        sname, sver_str = sa.SCHEMA_NAME, sa.SCHEMA_VERSION

    return {
        "schema": sname,
        "schema_version": sver_str,
        "schema_hash": sa.compute_schema_hash(schema_ver),
        "build_id": "v0.115.0",
        "config": {
            "d_model": d_model,
            "n_heads": n_heads,
            "n_layers": n_layers,
            "d_ff": d_ff,
            "cand_hidden": cand_hidden,
            "use_card_emb": use_card_emb,
            "use_relic_emb": use_relic_emb,
            "use_sym_te": use_sym_te,
        },
        "power_vocab": power_vocab,
        "card_vocab": card_vocab if use_card_emb else {},
        "relic_vocab": relic_vocab if use_relic_emb else {},
        "sym_te_win": {"GO_FOR_THE_EYES": 0.04, "COOLHEADED": -0.02} if use_sym_te else {},
        "sym_te_hp": {"GO_FOR_THE_EYES": -1.5, "COOLHEADED": 0.5} if use_sym_te else {},
        "tau": tau,
        "eb_only": eb_only,
        "win_hp_weight": 20.0,
        "top_k": 5,
        "models": [w],
    }


class TestCrnSetAttn(unittest.TestCase):
    def test_obs_and_live_combat_state_zero_skew_and_order_blind(self) -> None:
        obs, live, cands = _make_sample_pair_states()
        pvocab = {"STRENGTH": 0, "VULNERABLE": 1, "PLATING": 2, "MINION": 3}
        enc_obs = sa.encode_decision_state(obs, cands, power_vocab=pvocab)
        enc_live = sa.encode_decision_state(live, cands, power_vocab=pvocab)
        self.assertEqual(enc_obs, enc_live)

        # Permuting piles must yield bit-identical tokens (order-blind guarantee)
        rng = random.Random(123)
        obs_perm = json.loads(json.dumps(obs))
        rng.shuffle(obs_perm["draw_pile"])
        obs_perm["draw_pile"].reverse()
        enc_perm = sa.encode_decision_state(obs_perm, cands, power_vocab=pvocab)
        self.assertEqual(enc_obs["draw"], enc_perm["draw"])
        self.assertEqual(enc_obs["n_tokens"], enc_perm["n_tokens"])

        # Lossless multiset grouping merges identical COLD_SNAP copies into 1 token
        self.assertEqual(len(enc_obs["draw"]), 3)
        # Candidate 0 is Self (no enemy target pos), Candidate 1 targets minion at TORCH_HEAD_AMALGAM_0
        self.assertEqual(enc_obs["cand_tgt_pos"][0], -1)
        self.assertGreater(enc_obs["cand_tgt_pos"][1], 0)

    def test_fool_native_encoding(self) -> None:
        obs = {
            "act": 2, "floor": 24, "round": 1, "room_type": "elite",
            "player": {
                "character": "FOOL", "hp": 70, "max_hp": 80, "block": 0, "energy": 3, "max_energy": 3,
                "stars": 0, "cards_played_this_turn": 0, "attacks_played_this_turn": 0,
                "arrows": 2, "melodies_this_turn": 1,
                "powers": [{"id": "AIM", "amount": 6}],
            },
            "hand": [{"id": "STRIKE_FOOL", "upgraded": False, "cost": 1, "type": "Attack", "index": 0, "target_type": "AnyEnemy", "can_play": True}],
            "draw_pile": [{"id": "DEFEND_FOOL", "upgraded": False, "cost": 1, "type": "Skill"}],
            "discard_pile": [], "exhaust_pile": [],
            "relics": [{"id": "SONG_BOW", "vars": {"AimPower": 6}}],
            "potions": [],
            "enemies": [{"index": 0, "entity_id": "KNIGHTS_0", "id": "FLAIL_KNIGHT", "hp": 110, "max_hp": 110, "block": 0, "intents": [{"type": "Attack", "damage": 14, "hits": 1}], "powers": []}],
        }
        cands = [{"card_index": 0, "card_id": "STRIKE_FOOL", "upgraded": False, "cost": 1, "card_type": "Attack", "target_type": "AnyEnemy", "target": "KNIGHTS_0", "beam_score": 1.0, "est_unblk": 14}]
        enc = sa.encode_decision_state(obs, cands, power_vocab={"AIM": 0})
        self.assertEqual(enc["ctx"][sa.CHAR_VOCAB.index("FOOL")], 1.0)
        self.assertEqual(len(enc["ctx_pows"]), 1)
        self.assertEqual(len(enc["ctx"]), sa.CTX_DIM)
        self.assertEqual(len(enc["hand"][0]), sa.HAND_DIM)
        self.assertEqual(len(enc["enemies"][0]), sa.ENEMY_DIM)
        self.assertEqual(len(enc["cand_feats"][0]), sa.ACT_DIM)

    def test_v2_fool_card_mechanism_tags_and_live_zero_skew(self) -> None:
        self.assertNotEqual(sa.compute_schema_hash(1), sa.compute_schema_hash(2))
        obs = {
            "act": 2, "floor": 24, "round": 2, "room_type": "boss",
            "player": {
                "character": "FOOL", "hp": 62, "max_hp": 80, "block": 0, "energy": 3, "max_energy": 3,
                "stars": 0, "cards_played_this_turn": 1, "attacks_played_this_turn": 0,
                "arrows": 1, "total_arrows": 2, "melodies_this_turn": 2,
                "melodies_played_this_turn": ["WAH", "CHO"],
                "powers": [{"id": "AIM", "amount": 6}, {"id": "STRETCH", "amount": 7}],
            },
            "hand": [
                {"id": "HEAVY_SHOT", "upgraded": False, "cost": 2, "type": "Attack", "index": 0, "target_type": "AnyEnemy", "can_play": True},
                {"id": "DEEP_STRETCH", "upgraded": False, "cost": 1, "type": "Skill", "index": 1, "target_type": "Self", "can_play": True},
                {"id": "WAH_BLAST", "upgraded": False, "cost": 2, "type": "Attack", "index": 2, "target_type": "AllEnemies", "can_play": True},
            ],
            "draw_pile": [{"id": "BOW_SMACK", "upgraded": False, "cost": 1, "type": "Attack"}],
            "discard_pile": [], "exhaust_pile": [],
            "relics": [], "potions": [],
            "enemies": [{"index": 0, "entity_id": "E0", "id": "QUEEN", "hp": 300, "max_hp": 400, "block": 0, "intents": [{"type": "Attack", "damage": 18, "hits": 1}], "powers": [{"id": "IMPALED", "amount": 2}]}],
        }
        cands = [{"card_index": 0, "card_id": "HEAVY_SHOT", "upgraded": False, "cost": 2, "card_type": "Attack", "target_type": "AnyEnemy", "target": "E0", "beam_score": 1.0, "est_unblk": 18}]
        enc = sa.encode_decision_state(obs, cands, schema_ver=2, power_vocab={"AIM": 0, "STRETCH": 1, "IMPALED": 2})
        dims = sa.schema_dims(2)
        self.assertEqual(len(enc["ctx"]), dims["ctx"])
        self.assertEqual(len(enc["hand"][0]), dims["hand"])
        self.assertEqual(len(enc["draw"][0]), dims["pile"])
        self.assertEqual(len(enc["enemies"][0]), dims["enemy"])
        # CTX trailing 6 dims: AIM>0, STRETCH>0, total_arrows=2/5, wah=1, cho=1, ki=0
        self.assertGreater(enc["ctx"][-6], 0.0)
        self.assertGreater(enc["ctx"][-5], 0.0)
        self.assertAlmostEqual(enc["ctx"][-4], 0.4, places=5)
        self.assertEqual(enc["ctx"][-3:], [1.0, 1.0, 0.0])
        # ENEMY trailing dim: IMPALED=2/3
        self.assertAlmostEqual(enc["enemies"][0][-1], 2.0 / 3.0, places=5)
        # HEAVY_SHOT has arrow, shoot, aim tags set; DEEP_STRETCH has stretch tag + gain_stretch mag
        hs_tags = enc["hand"][0][-sa.FOOL_CARD_MECH_DIM:]
        self.assertEqual(hs_tags[sa.FOOL_CARD_MECH_TAGS.index("arrow")], 1.0)
        self.assertEqual(hs_tags[sa.FOOL_CARD_MECH_TAGS.index("shoot")], 1.0)
        self.assertEqual(hs_tags[sa.FOOL_CARD_MECH_TAGS.index("aim")], 1.0)
        ds_tags = enc["hand"][1][-sa.FOOL_CARD_MECH_DIM:]
        self.assertEqual(ds_tags[sa.FOOL_CARD_MECH_TAGS.index("stretch")], 1.0)
        self.assertGreater(ds_tags[-1], 0.0)  # GAIN_STRETCH magnitude
        # WAH_BLAST has melody + wah
        wb_tags = enc["hand"][2][-sa.FOOL_CARD_MECH_DIM:]
        self.assertEqual(wb_tags[sa.FOOL_CARD_MECH_TAGS.index("melody")], 1.0)
        self.assertEqual(wb_tags[sa.FOOL_CARD_MECH_TAGS.index("wah")], 1.0)
        # BOW_SMACK in draw pile has impale
        bs_tags = enc["draw"][0][-sa.FOOL_CARD_MECH_DIM:]
        self.assertEqual(bs_tags[sa.FOOL_CARD_MECH_TAGS.index("impale")], 1.0)
        # v1 remains strictly untouched
        enc_v1 = sa.encode_decision_state(obs, cands, schema_ver=1, power_vocab={"AIM": 0})
        self.assertEqual(len(enc_v1["ctx"]), sa.CTX_DIM)
        self.assertEqual(len(enc_v1["hand"][0]), sa.HAND_DIM)
        self.assertEqual(len(enc_v1["enemies"][0]), sa.ENEMY_DIM)
        # v2 artifact loads through build_crn_reranker and scores identically with/without numpy
        art_v2 = _make_synthetic_artifact(schema_ver=2, use_card_emb=False, use_relic_emb=False, use_sym_te=False)
        mdl_v2 = cr.build_crn_reranker(art_v2)
        self.assertEqual(mdl_v2.schema_ver, 2)
        dw_a, dh_a = mdl_v2.predict_all_deltas(obs, cands)
        orig_npw = mdl_v2.models[0]._npw
        mdl_v2.models[0]._npw = None
        dw_b, dh_b = mdl_v2.predict_all_deltas(obs, cands)
        mdl_v2.models[0]._npw = orig_npw
        for a, b in zip(dw_a + dh_a, dw_b + dh_b):
            self.assertAlmostEqual(a, b, places=11)

    def test_loader_gating_lethal_and_schema_guard(self) -> None:
        obs, live, cands = _make_sample_pair_states()
        art = _make_synthetic_artifact(eb_only=True, tau=100.0)
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump(art, tf)
            tmp_path = tf.name
        try:
            mdl = cr.load_crn_reranker_from_file(tmp_path)
            self.assertIsInstance(mdl, sa.CrnPairwiseSetAttnReranker)
            self.assertTrue(mdl.needs_obs_state)
            self.assertFalse(mdl.needs_turn_snapshot)
            self.assertEqual(mdl.top_k, 5)

            dws, dhs = mdl.predict_all_deltas(obs, cands)
            self.assertEqual(dws[0], 0.0)
            self.assertEqual(dhs[0], 0.0)
            self.assertEqual(dws, mdl.predict_all_deltas(live, cands)[0])

            # High tau prevents flipping
            idx, pred = mdl.pick_best_index(
                cands, hand=obs["hand"], hp_before=60, max_hp=100, rem_non_minion_hp=420.0,
                room_type="boss", act=3, round_num=2, obs_state=live,
            )
            self.assertEqual((idx, pred), (0, 0.0))

            # eb_only blocks monster room even with tiny tau
            idx_m, _ = mdl.pick_best_index(
                cands, hand=obs["hand"], hp_before=60, max_hp=100, rem_non_minion_hp=420.0,
                room_type="monster", act=3, round_num=2, obs_state=live, tau_override=-999.0,
            )
            self.assertEqual(idx_m, 0)

            # Lethal candidate overrides immediately
            cands_lethal = [dict(cands[0]), dict(cands[1], is_lethal=True)]
            idx_l, pred_l = mdl.pick_best_index(
                cands_lethal, hand=obs["hand"], hp_before=60, max_hp=100, rem_non_minion_hp=420.0,
                room_type="boss", act=3, round_num=2, obs_state=live,
            )
            self.assertEqual((idx_l, pred_l), (1, 999.0))

            # Suicidal est_unblk >= hp_before is vetoed even with tiny tau
            cands_sui = [dict(cands[0]), dict(cands[1], est_unblk=60)]
            idx_s, _ = mdl.pick_best_index(
                cands_sui, hand=obs["hand"], hp_before=60, max_hp=100, rem_non_minion_hp=420.0,
                room_type="boss", act=3, round_num=2, obs_state=live, tau_override=-999.0,
            )
            self.assertEqual(idx_s, 0)

            # Corrupted schema_hash must raise
            bad = dict(art, schema_hash="0000000000000000")
            with self.assertRaises(ValueError):
                sa.CrnPairwiseSetAttnReranker(bad)

            # Blend wrapper combines inline components deterministically and preserves safety guards
            blend_art = {
                "schema": "crn_pairwise_blend_v1",
                "tau": 100.0,
                "eb_only": True,
                "components": [
                    {"weight": 0.6, "model": art},
                    {"weight": 0.4, "model": art},
                ],
            }
            blend = cr.build_crn_reranker(blend_art)
            self.assertIsInstance(blend, cr.CrnPairwiseBlendReranker)
            self.assertTrue(blend.needs_obs_state)
            self.assertEqual(blend.top_k, 5)
            idx_b, _ = blend.pick_best_index(
                cands_lethal, hand=obs["hand"], hp_before=60, max_hp=100, rem_non_minion_hp=420.0,
                room_type="boss", act=3, round_num=2, obs_state=live,
            )
            self.assertEqual(idx_b, 1)
            idx_bm, _ = blend.pick_best_index(
                cands, hand=obs["hand"], hp_before=60, max_hp=100, rem_non_minion_hp=420.0,
                room_type="monster", act=3, round_num=2, obs_state=live, tau_override=-999.0,
            )
            self.assertEqual(idx_bm, 0)
        finally:
            os.unlink(tmp_path)

    def test_fa_rollout_completes_truncated_candidates(self) -> None:
        from unittest import mock
        from sts2_auto.core import combat_engine as ce

        enemy = {
            "entity_id": "E0", "id": "KIN_PRIEST", "name": "Kin Priest",
            "hp": 120, "max_hp": 120, "block": 0,
            "intents": [{"type": "Attack", "damage": 18, "hits": 1}], "threat": 18,
            "statuses": [],
        }
        hand = [
            {"id": "DEFEND_SILENT", "name": "Defend", "type": "Skill", "cost": "1", "can_play": True, "index": 0, "target_type": "Self", "description": "Gain 5 Block."},
            {"id": "SERPENT_FORM", "name": "Serpent Form", "type": "Power", "cost": "3", "can_play": True, "index": 1, "target_type": "Self", "description": "Whenever you play a card, deal 4 damage to a random enemy."},
            {"id": "HIDDEN_DAGGERS", "name": "Hidden Daggers", "type": "Skill", "cost": "0", "can_play": True, "index": 2, "target_type": "Self", "description": "Discard 2 cards. Add 2 Shivs into your hand."},
            {"id": "STRIKE_SILENT", "name": "Strike", "type": "Attack", "cost": "1", "can_play": True, "index": 3, "target_type": "AnyEnemy", "description": "Deal 6 damage."},
            {"id": "NEUTRALIZE", "name": "Neutralize", "type": "Attack", "cost": "0", "can_play": True, "index": 4, "target_type": "AnyEnemy", "description": "Deal 3 damage. Apply 1 Weak."},
        ]
        player = {"character": "Silent", "hp": 34, "max_hp": 80, "block": 0, "energy": 3, "stars": 0, "hand": hand, "statuses": [], "relics": []}
        cs = {"state_type": "boss", "battle": {"round": 7, "enemies": [enemy]}, "player": player, "run": {"act": 1}}
        with mock.patch.dict(os.environ, {"STS2_CRN_FA_ROLLOUT": "1", "STS2_CRN_RERANKER_ENABLED": "0"}):
            det_on = {"_capture_top_k": 5}
            ce.beam_search_best_turn_action(
                hand, 3, 0, player, [enemy], {"E0": 18}, lambda e: 0.0, lambda e: False, 0, 0,
                round_num=7, is_dps_race=True, _out_details=det_on, combat_state=cs, _disable_crn=True,
            )
        sf_cands = [c for c in det_on.get("top_candidates", []) if c.get("card_id") == "SERPENT_FORM"]
        self.assertTrue(sf_cands, "expected SERPENT_FORM candidate in top_candidates")
        sf_ids = [st.get("card_id") for st in (sf_cands[0].get("plan_steps") or []) if st.get("action") == "play_card"]
        self.assertIn("NEUTRALIZE", sf_ids)
        self.assertLessEqual(sf_cands[0]["est_unblk"], 14)

    def test_schema_v3_features_and_same_card_diff_target_swap(self) -> None:
        obs = {
            "act": 2, "floor": 28, "round": 3, "room_type": "elite",
            "player": {
                "character": "DEFECT", "hp": 40, "max_hp": 75, "block": 5, "energy": 3, "stars": 0,
                "powers": [{"id": "BUFFER", "amount": 1}, {"id": "ARTIFACT", "amount": 2}, {"id": "WEAK", "amount": 1}],
                "orb_slots": 3,
                "orbs": [{"type": "Frost", "passive_val": 4, "evoke_val": 7}],
            },
            "hand": [
                {"index": 0, "id": "STRIKE_DEFECT", "upgraded": False, "cost": 1, "type": "Attack", "target_type": "AnyEnemy", "damage_by_target": [{"target_index": 0, "damage": 6}, {"target_index": 1, "damage": 6}]},
            ],
            "draw_pile": [
                {"id": "DEFEND_DEFECT", "upgraded": False, "cost": 1, "type": "Skill"},
                {"id": "BURN", "upgraded": False, "cost": 0, "type": "Status"},
                {"id": "STRIKE_DEFECT", "upgraded": False, "cost": 1, "type": "Attack"},
            ],
            "discard_pile": [
                {"id": "DEFEND_DEFECT", "upgraded": False, "cost": 1, "type": "Skill"},
                {"id": "STRIKE_DEFECT", "upgraded": False, "cost": 1, "type": "Attack"},
                {"id": "STRIKE_DEFECT", "upgraded": False, "cost": 1, "type": "Attack"},
            ],
            "exhaust_pile": [],
            "relics": [], "potions": [],
            "enemies": [
                {"index": 0, "entity_id": "E0", "id": "BOSS", "hp": 100, "max_hp": 120, "block": 0, "intents": [{"type": "Attack", "damage": 8, "hits": 2}], "powers": [{"id": "ARTIFACT", "amount": 2}, {"id": "SLOW", "amount": 1}]},
                {"index": 1, "entity_id": "E1", "id": "MINION", "hp": 6, "max_hp": 10, "block": 0, "is_minion": True, "intents": [{"type": "Attack", "damage": 5, "hits": 1}], "powers": [{"id": "VULNERABLE", "amount": 1}, {"id": "DOOM", "amount": 6}]},
            ],
        }
        cands = [
            {"card_index": 0, "card_id": "STRIKE_DEFECT", "upgraded": False, "cost": 1, "card_type": "Attack", "target_type": "AnyEnemy", "target": "E0", "beam_score": 10.0, "est_unblk": 12},
            {"card_index": 0, "card_id": "STRIKE_DEFECT", "upgraded": False, "cost": 1, "card_type": "Attack", "target_type": "AnyEnemy", "target": "E1", "beam_score": 9.0, "est_unblk": 7},
        ]
        enc = sa.encode_decision_state(obs, cands, schema_ver=3, power_vocab={"BUFFER": 0, "ARTIFACT": 1, "SLOW": 2})
        dims = sa.schema_dims(3)
        self.assertEqual(len(enc["ctx"]), dims["ctx"])
        self.assertEqual(len(enc["enemies"][0]), dims["enemy"])
        self.assertEqual(len(enc["cand_feats"][0]), dims["act"])
        # Check exact cross-reshuffle probability: draw has 1 defend + 1 burn out of 3; drawing 5 ALWAYS sees both
        self.assertEqual(enc["ctx"][-8], 1.0)   # p_draw5_blk
        self.assertEqual(enc["ctx"][-7], 1.0)   # p_draw5_haz
        self.assertAlmostEqual(enc["ctx"][-10], 0.6, places=5)  # min(1, draw_len/5) = 3/5
        # Verify discrete thresholds and multi-hit flags
        self.assertEqual(enc["ctx"][62], 1.0)   # buf == 1
        self.assertEqual(enc["ctx"][63], 0.0)   # buf >= 2
        self.assertEqual(enc["ctx"][67], 1.0)   # art >= 2
        self.assertAlmostEqual(enc["ctx"][73], 4.0 / 20.0, places=5)  # frost_passive
        self.assertAlmostEqual(enc["ctx"][74], (21.0 - 5.0 - 4.0) / 40.0, places=5)  # inc_net
        self.assertEqual(enc["enemies"][0][32], 1.0)  # hits >= 2
        self.assertEqual(enc["enemies"][0][37], 1.0)  # art >= 2
        self.assertEqual(enc["enemies"][0][42], 1.0)  # slow >= 1
        self.assertEqual(enc["enemies"][1][43], 1.0)  # doom lethal
        # Candidate 1 is same card, different target, lethal on minion
        self.assertEqual(enc["cand_feats"][1][22], 1.0)  # is_same_card_diff_target_as_b0
        self.assertEqual(enc["cand_feats"][1][23], 1.0)  # is_kill_target
        self.assertEqual(enc["cand_feats"][1][24], 1.0)  # is_kill_minion

        # Verify v3 artifact numpy == pure-Python parity + allow_same_card_diff_target gating
        art_off = _make_synthetic_artifact(schema_ver=3, use_card_emb=False, use_relic_emb=False, use_sym_te=False, tau=-999.0)
        mdl_off = cr.build_crn_reranker(art_off)
        self.assertFalse(mdl_off.allow_same_card_diff_target)
        idx_off, _ = mdl_off.pick_best_index(cands, hand=obs["hand"], hp_before=40, max_hp=75, rem_non_minion_hp=100.0, room_type="elite", act=2, round_num=3, obs_state=obs)
        self.assertEqual(idx_off, 0)

        art_on = _make_synthetic_artifact(schema_ver=3, use_card_emb=False, use_relic_emb=False, use_sym_te=False, tau=-999.0)
        art_on["config"]["allow_same_card_diff_target"] = True
        mdl_on = cr.build_crn_reranker(art_on)
        self.assertTrue(mdl_on.allow_same_card_diff_target)
        dw_a, dh_a = mdl_on.predict_all_deltas(obs, cands)
        orig_npw = mdl_on.models[0]._npw
        mdl_on.models[0]._npw = None
        dw_b, dh_b = mdl_on.predict_all_deltas(obs, cands)
        mdl_on.models[0]._npw = orig_npw
        for a, b in zip(dw_a + dh_a, dw_b + dh_b):
            self.assertAlmostEqual(a, b, places=11)
        idx_on, _ = mdl_on.pick_best_index(cands, hand=obs["hand"], hp_before=40, max_hp=75, rem_non_minion_hp=100.0, room_type="elite", act=2, round_num=3, obs_state=obs)
        self.assertEqual(idx_on, 1)

        # Blend wrapper honors allow_same_card_diff_target too
        blend_art = {"schema": "crn_pairwise_blend_v1", "tau": -999.0, "eb_only": True, "allow_same_card_diff_target": True, "components": [{"weight": 1.0, "model": art_on}]}
        blend = cr.build_crn_reranker(blend_art)
        idx_b, _ = blend.pick_best_index(cands, hand=obs["hand"], hp_before=40, max_hp=75, rem_non_minion_hp=100.0, room_type="elite", act=2, round_num=3, obs_state=obs)
        self.assertEqual(idx_b, 1)

        # Exact hypergeometric helper sanity check: 4 cards, 1 hit, draw 2 => 0.5
        self.assertAlmostEqual(sa._hypergeom_at_least_one(4, 1, 2), 0.5, places=10)
        self.assertAlmostEqual(sa._pile_draw5_prob(3, 0, 4, 2, 5), 1.0 - (2.0 / 4.0) * (1.0 / 3.0), places=10)

        # Sentinel HP (e.g., WATERFALL_GIANT_BOSS 999,999,999 countdown state) is clamped to [-50, 50]
        obs_big = json.loads(json.dumps(obs))
        obs_big["enemies"][0]["hp"] = 999999999
        obs_big["enemies"][0]["max_hp"] = 999999999
        enc_big = sa.encode_decision_state(obs_big, cands, schema_ver=3, power_vocab={"BUFFER": 0, "ARTIFACT": 1, "SLOW": 2})
        for vec in [enc_big["ctx"], *enc_big["enemies"], *enc_big["cand_feats"]]:
            for x in vec:
                self.assertTrue(-50.0 <= x <= 50.0)

    def test_live_mcp_schema_parity(self):
        """Live STS2_MCP omits intent dmg/hits, uses display player.character, omits card stats/dbt, and appends _ORB."""
        import math

        en_mcp = [
            {
                "entity_id": "PHANTASMAL_GARDENER_0",
                "name": "Phantasmal Gardener",
                "hp": 22, "max_hp": 30, "block": 0,
                "intents": [{"type": "Attack", "label": "5x2", "description": "Attack for 5 damage 2 times."}],
                "status": [{"id": "SKITTISH", "amount": 6}],
            },
            {
                "entity_id": "PHANTASMAL_GARDENER_1",
                "name": "Phantasmal Gardener",
                "hp": 22, "max_hp": 30, "block": 0,
                "intents": [{"type": "Attack", "label": "7×3 (21)"}],
                "status": [],
            },
        ]
        hand = [
            {
                "index": 0, "id": "STRIKE_SILENT", "type": "Attack", "cost": "1",
                "is_upgraded": False, "can_play": True, "target_type": "AnyEnemy",
                "description": "Deal 6 damage.",
            },
            {
                "index": 1, "id": "DEFEND_SILENT", "type": "Skill", "cost": "1",
                "is_upgraded": False, "can_play": True, "target_type": "Self",
                "description": "Gain 5 Block.",
            },
        ]
        cands = [
            {
                "card_index": 0, "card_id": "STRIKE_SILENT", "cost": "1",
                "card_type": "Attack", "target_type": "AnyEnemy", "target": "PHANTASMAL_GARDENER_0",
                "beam_score": 0.0, "est_unblk": 0,
            },
            {
                "card_index": 1, "card_id": "DEFEND_SILENT", "cost": "1",
                "card_type": "Skill", "target_type": "Self", "target": None,
                "beam_score": -100.0, "est_unblk": 5,
            },
        ]
        live_obs = {
            "state_type": "elite",
            "run": {"act": 1, "floor": 6, "build_id": "v0.115.0"},
            "battle": {"round": 5, "encounter_id": "PHANTASMAL_GARDENERS_ELITE", "enemies": en_mcp},
            "player": {
                "character": "The Silent", "character_id": "SILENT",
                "hp": 23, "max_hp": 70, "block": 13, "energy": 1, "max_energy": 3, "stars": 0,
                "hand": hand, "draw_pile": [], "discard_pile": [], "exhaust_pile": [],
                "orbs": [{"id": "LIGHTNING_ORB", "passive_val": 3, "evoke_val": 8}],
                "relics": [{"id": "RING_OF_THE_SNAKE"}], "potions": [], "status": [],
            },
        }
        enc = sa.encode_decision_state(live_obs, cands, schema_ver=3, character="The Silent")
        # Character one-hot matches SILENT (index 1)
        self.assertEqual(enc["ctx"][:6], [0.0, 1.0, 0.0, 0.0, 0.0, 0.0])
        # Intent totals parsed from live labels: 5x2 + 7x3 = 31 dmg, 5 hits
        self.assertAlmostEqual(enc["ctx"][6 + 26], 31.0 / 40.0, places=6)
        self.assertAlmostEqual(enc["ctx"][6 + 27], 5.0 / 6.0, places=6)
        # Orb id LIGHTNING_ORB normalized into ORB_VOCAB ("Lightning" = idx 3)
        self.assertEqual(len(enc["orbs"]), 1)
        self.assertEqual(enc["orbs"][0][:5], [0.0, 0.0, 0.0, 1.0, 0.0])
        # Hand live dmg/blk parsed from description when stats/damage_by_target are absent
        self.assertAlmostEqual(enc["hand"][0][57 + 7], math.log1p(6.0) / 4.0, places=6)
        self.assertAlmostEqual(enc["hand"][1][57 + 9], math.log1p(5.0) / 3.5, places=6)
        # Candidate target dmg populated from description fallback
        self.assertAlmostEqual(enc["cand_feats"][0][14], 6.0 / 30.0, places=6)
        self.assertAlmostEqual(enc["cand_feats"][1][15], 5.0 / 25.0, places=6)

        # crn_reranker obs_v3 helpers share identical live parity
        obs_v3 = cr.extract_obs_v3_features(
            cands[0], cands[1],
            hand_by_idx={0: hand[0], 1: hand[1]},
            obs_state=live_obs, hp_before=23,
        )
        self.assertAlmostEqual(obs_v3[0], 31.0, places=6)   # obs_inc_dmg
        self.assertAlmostEqual(obs_v3[1], 5.0, places=6)    # obs_inc_hits
        self.assertAlmostEqual(obs_v3[30], 6.0, places=6)   # c0_stat_dmg
        self.assertAlmostEqual(obs_v3[34], 5.0, places=6)   # ck_stat_blk
        self.assertEqual(cr._canon_char_id("The Silent"), "SILENT")

        # Offline explicit fields always take precedence over label/description
        self.assertEqual(sa.parse_attack_intent_fallback("", ""), (0.0, 0.0, 1.0))
        en_explicit = [{"intents": [{"type": "Attack", "damage": 4, "hits": 3, "label": "99x9"}]}]
        d_tot, h_tot, ms, _fl = sa._enemy_intent_features(en_explicit[0])
        self.assertEqual((d_tot, h_tot, ms), (12.0, 3.0, 4.0))
        # Explicit zero stats must not fall back to description
        c_zero = {"stats": {"calculateddamage": 0, "calculatedblock": 0}, "description": "Deal 12 damage. Gain 9 Block."}
        self.assertEqual(sa._card_live_dmg_range_blk(c_zero), (0.0, 0.0, 0.0))
        self.assertEqual(cr._card_live_dmg_blk(c_zero, None), (0.0, 0.0))

        # Regression: default R30 v5 artifact keeps PIERCING_WAIL on live MCP Phantasmal Gardeners R5
        mdl = cr.load_active_crn_reranker()
        if mdl is not None:
            pw_en = [
                {
                    "entity_id": f"PHANTASMAL_GARDENER_{j}", "name": "Phantasmal Gardener",
                    "hp": 22, "max_hp": 30, "block": 0,
                    "intents": [{"type": "Attack", "label": "5x2", "description": "Attack for 5 damage 2 times."}],
                    "status": [{"id": "SKITTISH", "amount": 6}],
                }
                for j in range(3)
            ]
            pw_hand = [
                {"index": 0, "id": "PIERCING_WAIL", "type": "Skill", "cost": "1", "is_upgraded": False, "can_play": True, "target_type": "AllEnemies", "description": "ALL enemies lose 6 Strength this turn. Exhaust."},
                {"index": 1, "id": "DEFEND_SILENT", "type": "Skill", "cost": "1", "is_upgraded": False, "can_play": True, "target_type": "Self", "description": "Gain 5 Block."},
            ]
            pw_cands = [
                {"card_index": 0, "card_id": "PIERCING_WAIL", "cost": "1", "card_type": "Skill", "target_type": "AllEnemies", "target": None, "beam_score": 28.9, "est_unblk": 0, "is_lethal": False, "plan_steps": [{"action": "play_card", "card_id": "PIERCING_WAIL"}], "trace": ["Piercing Wail"]},
                {"card_index": 1, "card_id": "DEFEND_SILENT", "cost": "1", "card_type": "Skill", "target_type": "Self", "target": None, "beam_score": -553.2, "est_unblk": 12, "is_lethal": False, "plan_steps": [{"action": "play_card", "card_id": "DEFEND_SILENT"}], "trace": ["Defend"]},
            ]
            pw_obs = {
                "state_type": "elite",
                "run": {"act": 1, "floor": 6, "build_id": "v0.115.0"},
                "battle": {"round": 5, "encounter_id": "PHANTASMAL_GARDENERS_ELITE", "enemies": pw_en},
                "player": {
                    "character": "The Silent", "character_id": "SILENT",
                    "hp": 23, "max_hp": 70, "block": 13, "energy": 1, "max_energy": 3, "stars": 0,
                    "hand": pw_hand,
                    "draw_pile": [{"id": "STRIKE_SILENT", "cost": "1", "type": "Attack"}] * 5,
                    "discard_pile": [{"id": "DEFEND_SILENT", "cost": "1", "type": "Skill"}] * 4 + [{"id": "BACKFLIP", "cost": "1", "type": "Skill"}, {"id": "SURVIVOR", "cost": "1", "type": "Skill"}],
                    "exhaust_pile": [{"id": "BLADE_DANCE", "cost": "1", "type": "Skill"}, {"id": "ASCENDERS_BANE", "cost": "-1", "type": "Curse"}],
                    "relics": [{"id": "RING_OF_THE_SNAKE"}, {"id": "BOOMING_CONCH"}],
                    "potions": [], "status": [],
                },
            }
            chosen_idx, _ = mdl.pick_best_index(
                pw_cands, hand=pw_hand, hp_before=23, max_hp=70, rem_non_minion_hp=66.0,
                room_type="elite", act=1, round_num=5, character="The Silent",
                energy=1.0, stars=0.0, obs_state=pw_obs,
            )
            self.assertEqual(chosen_idx, 0)

    def test_schema_v4_star_cost_hits_conqueror_and_sovereign_blade(self):
        import math
        dims4 = sa.schema_dims(4)
        self.assertEqual(dims4["ctx"], 98)
        self.assertEqual(dims4["hand"], 92)
        self.assertEqual(dims4["pile"], 77)
        self.assertEqual(dims4["enemy"], 47)
        self.assertEqual(dims4["act"], 42)
        hashes = {sa.compute_schema_hash(v) for v in (1, 2, 3, 4)}
        self.assertEqual(len(hashes), 4)

        hand = [
            {
                "index": 0, "id": "SOVEREIGN_BLADE", "name": "Sovereign Blade", "type": "Attack",
                "cost": "2", "can_play": True, "target_type": "AnyEnemy",
                "description": "Retain. Deal 40 damage.",
            },
            {
                "index": 1, "id": "FALLING_STAR", "name": "Falling Star", "type": "Attack",
                "cost": "0", "star_cost": "2", "can_play": True, "target_type": "AnyEnemy",
                "description": "Deal 8 damage. Apply 1 Weak. Apply 1 Vulnerable.",
            },
            {
                "index": 2, "id": "CONQUEROR", "name": "Conqueror", "type": "Skill",
                "cost": "1", "can_play": True, "target_type": "AnyEnemy",
                "description": "Forge 3. Sovereign Blade deals double damage to the enemy this turn.",
            },
            {
                "index": 3, "id": "SOLAR_STRIKE", "name": "Solar Strike", "type": "Attack",
                "cost": "1", "star_cost": "X", "can_play": True, "target_type": "AnyEnemy",
                "description": "Deal 4 damage 3 times.",
            },
        ]
        obs = {
            "state_type": "elite",
            "run": {"act": 1, "floor": 8, "build_id": "v0.115.0"},
            "battle": {
                "round": 2,
                "enemies": [{
                    "index": 0, "entity_id": "BYGONE_EFFIGY_0", "id": "BYGONE_EFFIGY",
                    "hp": 100, "max_hp": 130, "block": 0,
                    "intents": [{"type": "Attack", "label": "18"}],
                    "status": [{"id": "CONQUEROR_POWER", "amount": 1}],
                }],
            },
            "player": {
                "character": "The Regent", "character_id": "REGENT",
                "hp": 49, "max_hp": 75, "block": 0, "energy": 2, "max_energy": 3, "stars": 1,
                "hand": hand,
                "draw_pile": [{"id": "FALLING_STAR", "cost": "0", "star_cost": "2", "type": "Attack"}],
                "discard_pile": [], "exhaust_pile": [], "relics": [], "potions": [], "status": [],
            },
        }
        cands = [
            {"card_index": 0, "card_id": "SOVEREIGN_BLADE", "cost": "2", "card_type": "Attack", "target_type": "AnyEnemy", "target": "BYGONE_EFFIGY_0", "beam_score": 100.0, "est_unblk": 0},
            {"card_index": 1, "card_id": "FALLING_STAR", "cost": "0", "star_cost": "2", "card_type": "Attack", "target_type": "AnyEnemy", "target": "BYGONE_EFFIGY_0", "beam_score": 50.0, "est_unblk": 0},
            {"card_index": 2, "card_id": "CONQUEROR", "cost": "1", "card_type": "Skill", "target_type": "AnyEnemy", "target": "BYGONE_EFFIGY_0", "beam_score": 20.0, "est_unblk": 0},
        ]
        enc4 = sa.encode_decision_state(obs, cands, schema_ver=4, power_vocab={"CONQUEROR": 0})
        # CTX v4 tail: [has_conq, conq_amt, has_sb, sb_live_dmg]
        self.assertEqual(len(enc4["ctx"]), 98)
        self.assertEqual(enc4["ctx"][94], 1.0)
        self.assertAlmostEqual(enc4["ctx"][95], 0.5, places=6)
        self.assertEqual(enc4["ctx"][96], 1.0)
        self.assertAlmostEqual(enc4["ctx"][97], math.log1p(40.0) / 4.0, places=6)
        # HAND v4 tail: [sc_norm, sc_has, sc_x, star_aff, both_aff, hc_norm, is_sb]
        self.assertEqual(len(enc4["hand"][0]), 92)
        self.assertEqual(enc4["hand"][0][91], 1.0)  # SOVEREIGN_BLADE flag
        self.assertAlmostEqual(enc4["hand"][1][85], 0.5, places=6)  # star_cost 2/4
        self.assertEqual(enc4["hand"][1][86], 1.0)  # has star_cost
        self.assertEqual(enc4["hand"][1][87], 0.0)  # not X
        self.assertEqual(enc4["hand"][1][88], 0.0)  # stars=1 < star_cost=2 -> unaffordable!
        self.assertEqual(enc4["hand"][1][89], 0.0)  # both_affordable = 0
        self.assertEqual(enc4["hand"][3][87], 1.0)  # X star cost
        self.assertAlmostEqual(enc4["hand"][3][90], 3.0 / 5.0, places=6)  # 3 hits
        # PILE v4 tail: [sc_norm, sc_has, sc_x]
        self.assertEqual(len(enc4["draw"][0]), 77)
        self.assertAlmostEqual(enc4["draw"][0][74], 0.5, places=6)
        self.assertEqual(enc4["draw"][0][75], 1.0)
        # ENEMY v4 tail: [conq_active, conq_amt]
        self.assertEqual(len(enc4["enemies"][0]), 47)
        self.assertEqual(enc4["enemies"][0][45], 1.0)
        self.assertAlmostEqual(enc4["enemies"][0][46], 0.5, places=6)
        # ACT v4 tail: [cand_sc_norm, cand_hc_norm, cand_sb_x_conq, cand_is_conq]
        self.assertEqual(len(enc4["cand_feats"][0]), 42)
        self.assertEqual(enc4["cand_feats"][0][40], 1.0)  # Sovereign Blade into Conqueror enemy
        self.assertAlmostEqual(enc4["cand_feats"][1][38], 0.5, places=6)  # Falling Star 2/4
        self.assertEqual(enc4["cand_feats"][2][41], 1.0)  # Conqueror card

        # Artifact round-trip load via crn_reranker.build_crn_reranker
        art_v4 = _make_synthetic_artifact(schema_ver=4, eb_only=True, tau=0.05)
        mdl_v4 = cr.build_crn_reranker(art_v4)
        self.assertEqual(mdl_v4.schema_ver, 4)
        dw, dh = mdl_v4.predict_all_deltas(obs, cands, room_type="elite", act=1, round_num=2)
        self.assertEqual(len(dw), 3)
        self.assertEqual(len(dh), 3)
        self.assertEqual(dw[0], 0.0)
        self.assertEqual(dh[0], 0.0)
        # Verify v3 default artifact remains unchanged (schema_ver=3)
        art_v3 = _make_synthetic_artifact(schema_ver=3)
        self.assertEqual(cr.build_crn_reranker(art_v3).schema_ver, 3)

    def test_audit_batch1_batch2_crn_parity_and_clamping(self):
        # 1) Offline r28 hitcount fields + non-attack "twice"/"repeat" guards
        self.assertEqual(sa._parse_card_hit_count({"type": "Attack", "stats": {"calculatedhits": 4}}), 4.0)
        self.assertEqual(sa._parse_card_hit_count({"type": "Attack", "stats": {"hitcount": 3}}), 3.0)
        self.assertEqual(sa._parse_card_hit_count({"type": "Attack", "stats": {}, "damage_by_target": [{"repeat": 5}]}), 5.0)
        self.assertEqual(sa._parse_card_hit_count({"type": "Attack", "stats": {"violencehits": 3}}), 3.0)
        self.assertEqual(sa._parse_card_hit_count({"type": "Power", "stats": {"repeat": 3}}), 0.0)
        self.assertEqual(sa._parse_card_hit_count({"type": "Skill", "description": "Gain 2 Block 3 times."}), 0.0)
        self.assertEqual(sa._parse_card_hit_count({"type": "Skill", "description": "Draw twice."}), 0.0)
        # 2) parse_card_desc_dmg_blk handles twice / thrice
        self.assertEqual(sa.parse_card_desc_dmg_blk({"description": "Deal 4 damage twice. Gain 3 Block."}), (8.0, 3.0))
        self.assertEqual(sa.parse_card_desc_dmg_blk({"description": "Deal 5 damage thrice."}), (15.0, None))
        # 3) Explicit calculateddamage/calculatedblock == 0 must not fall back to base damage/block
        c_calc0 = {"stats": {"damage": 12, "calculateddamage": 0, "block": 9, "calculatedblock": 0}}
        self.assertEqual(sa._card_live_dmg_range_blk(c_calc0), (0.0, 0.0, 0.0))
        self.assertEqual(sa._card_target_dmg(c_calc0, 0), 0.0)
        self.assertEqual(cr._card_live_dmg_blk(c_calc0, 0), (0.0, 0.0))
        # 4) Live SlowPower DisplayAmount=0 encodes as present (1.0) in v3/v4, and v2 clamps 999,999,999 HP
        obs_wf = {
            "state_type": "boss",
            "run": {"act": 3, "floor": 48, "build_id": "v0.115.0"},
            "battle": {
                "round": 3,
                "enemies": [{
                    "index": 0, "entity_id": "WATERFALL_GIANT_0", "id": "WATERFALL_GIANT",
                    "hp": 999999999, "max_hp": 999999999, "block": 0,
                    "intents": [{"type": "Attack", "label": "10"}],
                    "status": [{"id": "SLOW_POWER", "amount": 0}],
                }],
            },
            "player": {
                "character": "The Silent", "character_id": "SILENT",
                "hp": 40, "max_hp": 70, "block": 0, "energy": 3, "max_energy": 3, "stars": 0,
                "hand": [{"index": 0, "id": "STRIKE_SILENT", "type": "Attack", "cost": "1", "is_upgraded": False, "can_play": True, "target_type": "AnyEnemy", "description": "Deal 6 damage."}],
                "draw_pile": [], "discard_pile": [], "exhaust_pile": [], "relics": [], "potions": [], "status": [],
            },
        }
        cands_wf = [{"card_index": 0, "card_id": "STRIKE_SILENT", "cost": "1", "card_type": "Attack", "target_type": "AnyEnemy", "target": "WATERFALL_GIANT_0", "beam_score": 0.0, "est_unblk": 0}]
        enc_v2 = sa.encode_decision_state(obs_wf, cands_wf, schema_ver=2, power_vocab={"SLOW": 0})
        self.assertLessEqual(max(enc_v2["enemies"][0]), 50.0)
        enc_v3 = sa.encode_decision_state(obs_wf, cands_wf, schema_ver=3, power_vocab={"SLOW": 0})
        self.assertEqual(enc_v3["enemies"][0][42], 1.0)
        # 5) Blend rejects NaN component scores and rejects zero_beam on GBDT
        class _NanComp:
            top_k = 5
            needs_obs_state = False
            needs_turn_snapshot = False
            def score_all_candidates(self, cands, **kw):
                return [0.0, float("nan")]
        blend_nan = object.__new__(cr.CrnPairwiseBlendReranker)
        blend_nan.weights = [1.0]
        blend_nan.models = [_NanComp()]
        blend_nan.zero_beam_flags = [False]
        blend_nan.tau = 0.05
        blend_nan.eb_only = True
        blend_nan.top_k = 5
        blend_nan.allow_same_card_diff_target = False
        idx_nan, pred_nan = blend_nan.pick_best_index(
            [{"card_index": 0, "card_id": "A", "est_unblk": 0}, {"card_index": 1, "card_id": "B", "est_unblk": 0}],
            hand=[], hp_before=50, max_hp=70, rem_non_minion_hp=50, room_type="boss", act=3, round_num=1,
        )
        self.assertEqual((idx_nan, pred_nan), (0, 0.0))
        with self.assertRaises(ValueError):
            cr.CrnPairwiseBlendReranker({
                "schema": "crn_pairwise_blend_v1",
                "components": [{"weight": 1.0, "zero_beam": True, "model": {"schema": "crn_pairwise_ridge_v1", "feature_names": ["bias"], "weights": {"bias": 0.0}}}],
            })

    def test_schema_v5_end_turn_and_gate(self):
        from sts2_auto.core import crn_set_attn as sa
        from sts2_auto.core import crn_reranker as cr
        from sts2_auto.core import combat_engine as ce
        from unittest import mock

        # 1) v1..v4 dimensions and schema hashes remain intact; v5 only extends act dim +2
        self.assertEqual(sa.schema_dims(4)["act"], 42)
        self.assertEqual(sa.schema_dims(5)["act"], 44)
        self.assertEqual(sa.schema_dims(5)["ctx"], sa.schema_dims(4)["ctx"])
        self.assertEqual(sa.schema_dims(5)["hand"], sa.schema_dims(4)["hand"])
        self.assertNotEqual(sa.compute_schema_hash(4), sa.compute_schema_hash(5))

        obs = {
            "state_type": "boss",
            "run": {"act": 3, "floor": 48, "build_id": "v0.115.0"},
            "battle": {
                "round": 2,
                "encounter_id": "KNOWLEDGE_DEMON_BOSS",
                "enemies": [{
                    "index": 0, "entity_id": "KNOWLEDGE_DEMON_0", "id": "KNOWLEDGE_DEMON",
                    "name": "Knowledge Demon", "hp": 250, "max_hp": 300, "block": 0,
                    "intents": [{"type": "Attack", "damage": 10, "hits": 1, "label": "10"}],
                    "status": [],
                }],
            },
            "player": {
                "character": "The Silent", "character_id": "SILENT",
                "hp": 40, "max_hp": 70, "block": 0, "energy": 3, "max_energy": 3, "stars": 0,
                "hand": [
                    {"index": 0, "id": "STRIKE_SILENT", "name": "Strike", "type": "Attack", "cost": "1", "is_upgraded": False, "can_play": True, "target_type": "AnyEnemy", "description": "Deal 6 damage."},
                    {"index": 1, "id": "DEFEND_SILENT", "name": "Defend", "type": "Skill", "cost": "1", "is_upgraded": False, "can_play": True, "target_type": "Self", "description": "Gain 5 Block."},
                ],
                "draw_pile": [], "discard_pile": [], "exhaust_pile": [], "relics": [], "potions": [], "status": [],
            },
        }
        cands = [
            {"card_index": 0, "card_id": "STRIKE_SILENT", "cost": "1", "card_type": "Attack", "target_type": "AnyEnemy", "target": "KNOWLEDGE_DEMON_0", "beam_score": 15.0, "est_unblk": 10, "trace": ["Strike"]},
            {"card_index": -1, "card_id": "__END_TURN__", "cost": "0", "card_type": "EndTurn", "target_type": "None", "target": None, "beam_score": -20.0, "est_unblk": 10, "is_end_turn": True, "trace": ["End Turn"]},
        ]
        enc = sa.encode_decision_state(obs, cands, schema_ver=5)
        self.assertEqual(enc["cand_hand_pos"], [1, 0])
        self.assertEqual(enc["cand_tgt_pos"][1], -1)
        self.assertEqual(enc["cand_feats"][0][42], 0.0)
        self.assertAlmostEqual(enc["cand_feats"][0][43], 0.5, places=6)  # 3 - 1 = 2 energy left -> 2/4
        self.assertEqual(enc["cand_feats"][1][42], 1.0)
        self.assertAlmostEqual(enc["cand_feats"][1][43], 0.75, places=6)  # 3 energy left -> 3/4

        # 2) end_turn_gate keeps legacy card ranker untouched and only lets v5 decide [best_card, EndTurn]
        class _CardComp:
            top_k = 5
            needs_obs_state = True
            needs_turn_snapshot = False
            supports_end_turn = False
            def __init__(self):
                self.seen_cids = []
            def score_all_candidates(self, cands_in, **kw):
                self.seen_cids.append([c.get("card_id") for c in cands_in])
                return [0.0, 2.0][:len(cands_in)]

        class _V5Gate:
            top_k = 5
            needs_obs_state = True
            needs_turn_snapshot = False
            supports_end_turn = True
            def __init__(self, score):
                self.score = score
                self.seen_zb = None
                self.seen_pair = None
            def score_all_candidates(self, pair, **kw):
                self.seen_zb = kw.get("zero_beam")
                self.seen_pair = [c.get("card_id") for c in pair]
                return [0.0, self.score]

        cc = _CardComp()
        vg = _V5Gate(score=1.2)
        blend = object.__new__(cr.CrnPairwiseBlendReranker)
        blend.weights = [1.0, 0.0]
        blend.models = [cc, vg]
        blend.zero_beam_flags = [False, True]
        blend.tau = 0.05
        blend.eb_only = True
        blend.top_k = 5
        blend.allow_same_card_diff_target = True
        blend.needs_obs_state = True
        blend.needs_turn_snapshot = False
        blend.card_component_indices = [0]
        blend.end_turn_gate = {"indices": [1], "weights": [1.0], "tau": 0.5, "zero_beam": True, "card_skip_indices": {1}, "mode": "score"}
        blend.supports_end_turn = True

        three_cands = [
            cands[0],
            {"card_index": 1, "card_id": "DEFEND_SILENT", "cost": "1", "card_type": "Skill", "target_type": "Self", "target": None, "beam_score": 10.0, "est_unblk": 5, "trace": ["Defend"]},
            cands[1],
        ]
        idx, pred = blend.pick_best_index(
            three_cands, hand=obs["player"]["hand"], hp_before=40, max_hp=70,
            rem_non_minion_hp=250.0, room_type="boss", act=3, round_num=2,
            character="SILENT", energy=3.0, stars=0.0, obs_state=obs,
        )
        # Legacy card ranker never saw __END_TURN__; v5 gate scored [DEFEND_SILENT, __END_TURN__] with zero_beam=True
        self.assertEqual(cc.seen_cids, [["STRIKE_SILENT", "DEFEND_SILENT"]])
        self.assertEqual(vg.seen_pair, ["DEFEND_SILENT", "__END_TURN__"])
        self.assertTrue(vg.seen_zb)
        self.assertEqual(idx, 2)
        self.assertAlmostEqual(pred, 1.2, places=6)

        # Anti-suicide guard blocks EndTurn when init_unblk >= hp_before
        idx_s, _ = blend.pick_best_index(
            three_cands, hand=obs["player"]["hand"], hp_before=10, max_hp=70,
            rem_non_minion_hp=250.0, room_type="boss", act=3, round_num=2,
            character="SILENT", energy=3.0, stars=0.0, obs_state=obs,
        )
        self.assertEqual(idx_s, 1)  # falls back to DEFEND_SILENT

        # 3) combat_engine honors EndTurn override cleanly and returns (None, ..., init_unblk)
        out_det = {}
        with mock.patch.object(cr, "load_active_crn_reranker", return_value=blend):
            bs_card, _bs_tgt, _bs_sc, _bs_tr, bs_ub = ce.beam_search_best_turn_action(
                hand=obs["player"]["hand"], energy=3, stars=0, player=obs["player"],
                alive_enemies=obs["battle"]["enemies"],
                enemy_threats={"KNOWLEDGE_DEMON_0": 10},
                enemy_priority_fn=lambda _: 0.0, is_minion_fn=lambda _: False,
                effective_block=0, hand_status_dmg=0, round_num=2,
                combat_state=obs, _disable_crn=False, _out_details=out_det,
            )
        self.assertIsNone(bs_card)
        self.assertEqual(bs_ub, 10)
        self.assertTrue(out_det["crn_reranker_diag"]["flipped"])
        self.assertTrue(out_det["crn_reranker_diag"]["chose_end_turn"])
        self.assertEqual(out_det["crn_reranker_diag"]["chosen_card_ids"], ["END_TURN"])


if __name__ == "__main__":
    unittest.main()

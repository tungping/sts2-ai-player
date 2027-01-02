"""Runtime pure-stdlib loader & scorer for CRN reranker artifacts.

Supports pure-JSON schemas (zero required numpy/lightgbm runtime dependencies):
  - `crn_pairwise_ridge_v1` (R17 linear ridge)
  - `crn_pairwise_gbdt_v1`  (R18 nonlinear GBDT + smoothed OOF card_id target encoding)
  - `crn_pairwise_twohead_gbdt_v1` (R19/R21 dual-head GBDT + optional `obs_v3` features)
  - `crn_pairwise_set_attn_v1`..`v4` (Set-Attention pairwise rerankers; optional `numpy` accel)
  - `crn_pairwise_blend_v1` (weighted blend; R28 default: Set-Attn v2 + Two-Head GBDT + Set-Attn v3)

Controlled by environment variables (enabled by default; set `STS2_CRN_RERANKER_ENABLED=0` to disable):
  - `STS2_CRN_RERANKER_ENABLED=0|1`
  - `STS2_CRN_RERANKER_PATH=<path to JSON artifact>`
  - `STS2_CRN_RERANKER_ELITE_BOSS_ONLY=0|1`
"""

from __future__ import annotations

import gzip
import inspect
import json
import math
import os
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

_DEFAULT_ARTIFACT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data",
    "crn_reranker_v0.115.0.json.gz",
)

_CACHE: Dict[str, Optional[Any]] = {}
_WARNED_NO_NUMPY: bool = False

CHAR_MAP: Dict[str, float] = {
    "IRONCLAD": 0.0,
    "SILENT": 1.0,
    "DEFECT": 2.0,
    "REGENT": 3.0,
    "NECROBINDER": 4.0,
    "FOOL": 5.0,
}
ROOM_MAP: Dict[str, float] = {"monster": 0.0, "elite": 1.0, "boss": 2.0}

RICH_FLAGS: Tuple[str, ...] = (
    "is_draw", "is_egen", "is_sgen", "is_vuln", "is_weak", "is_str", "is_blk", "is_exh", "is_aoe",
    "is_poison", "is_doom", "is_dex", "is_focus", "is_orb", "is_shiv", "is_forge", "is_osty",
    "is_arrow", "is_ethereal", "is_discard",
)


def extract_card_flags(desc: str, keywords: Sequence[Any] = ()) -> Dict[str, float]:
    d = str(desc or "").lower()
    kws = set()
    for k in (keywords or ()):
        if isinstance(k, dict):
            kws.add(str(k.get("name") or k.get("id") or "").strip().lower())
        else:
            kws.add(str(k or "").strip().lower())
    return {
        "is_draw": 1.0 if ("draw " in d and "at the start" not in d) else 0.0,
        "is_egen": 1.0 if (("energy_icon" in d or "energy" in d) and "costs" not in d) else 0.0,
        "is_sgen": 1.0 if "star_icon" in d else 0.0,
        "is_vuln": 1.0 if "vulnerable" in d else 0.0,
        "is_weak": 1.0 if "weak" in d else 0.0,
        "is_str": 1.0 if ("strength" in d and "lose" not in d) else 0.0,
        "is_blk": 1.0 if "block" in d else 0.0,
        "is_exh": 1.0 if ("exhaust" in kws or "exhaust." in d) else 0.0,
        "is_aoe": 1.0 if "all enemies" in d else 0.0,
        "is_poison": 1.0 if "poison" in d else 0.0,
        "is_doom": 1.0 if "doom" in d else 0.0,
        "is_dex": 1.0 if ("dexterity" in d and "lose" not in d) else 0.0,
        "is_focus": 1.0 if ("focus" in d and "lose" not in d) else 0.0,
        "is_orb": 1.0 if ("channel" in d or "evoke" in d) else 0.0,
        "is_shiv": 1.0 if "shiv" in d else 0.0,
        "is_forge": 1.0 if "forge" in d else 0.0,
        "is_osty": 1.0 if ("osty" in d or "summon" in d) else 0.0,
        "is_arrow": 1.0 if ("arrow" in d or "shoot" in d) else 0.0,
        "is_ethereal": 1.0 if any("ethereal" in kw for kw in kws) else 0.0,
        "is_discard": 1.0 if "discard" in d else 0.0,
    }


def _card_flags_from_live(card: Optional[Dict[str, Any]]) -> Dict[str, float]:
    if not isinstance(card, dict):
        return {k: 0.0 for k in RICH_FLAGS}
    return extract_card_flags(str(card.get("description") or ""), card.get("keywords") or ())


def _norm_cid(raw: Any) -> str:
    cid = str(raw or "").upper()
    return cid[5:] if cid.startswith("CARD.") else cid


def _parse_cost(raw_cost: Any, fallback: float = 1.0) -> float:
    if isinstance(raw_cost, (int, float)):
        return max(0.0, min(4.0, float(raw_cost)))
    s = str(raw_cost or "").strip().upper()
    if s == "X":
        return 0.0
    if s.isdigit():
        return max(0.0, min(4.0, float(s)))
    return max(0.0, min(4.0, float(fallback)))


def _cand_attrs(cand: Dict[str, Any], hand_by_idx: Dict[int, Dict[str, Any]]) -> Dict[str, Any]:
    cid = _norm_cid(cand.get("card_id"))
    ct = str(cand.get("card_type") or "")
    card_obj = hand_by_idx.get(int(cand.get("card_index", -1)))
    fl = _card_flags_from_live(card_obj)
    return {
        "cid": cid,
        "beam_score": float(cand.get("beam_score") or 0.0),
        "est_unblk": float(cand.get("est_unblk") or 0.0),
        "is_atk": 1.0 if ct == "Attack" else 0.0,
        "is_skl": 1.0 if ct == "Skill" else 0.0,
        "is_pow": 1.0 if ct == "Power" else 0.0,
        "is_defend": 1.0 if cid.startswith("DEFEND_") else 0.0,
        "is_strike": 1.0 if cid.startswith("STRIKE_") else 0.0,
        "cost": _parse_cost(cand.get("cost"), 1.0),
        "upg": 1.0 if bool(cand.get("upgraded")) else 0.0,
        "trace_len": float(len(cand.get("trace") or ())),
        **fl,
    }


def build_rich_feature_names(include_te: bool = True) -> List[str]:
    names = [
        "bs_diff", "unb_diff", "unb_diff_frac_mhp",
        "unb_c0", "unb_ck", "unb_ck_frac_hp", "unb_c0_frac_hp",
        "rank_beam",
        "tlen_diff", "tlen_c0", "tlen_ck",
        "c0_atk", "c0_skl", "c0_pow", "c0_def", "c0_stk", "c0_cost", "c0_upg",
        "ck_atk", "ck_skl", "ck_pow", "ck_def", "ck_stk", "ck_cost", "ck_upg",
        "d_pow", "d_def", "d_stk", "d_cost",
        "char_id", "room_id", "act", "round_num", "hp", "max_hp", "hp_pct", "energy", "stars",
        "rem_hp", "en_cnt", "en_blk_sum", "en_str_sum", "en_vuln_cnt", "en_weak_cnt",
        "orb_cnt", "orb_frost", "orb_dark_evoke", "osty_hp",
        "p_str", "p_dex", "p_focus",
        "deck_size", "deck_upg_ratio", "deck_atk_ratio", "deck_skl_ratio", "deck_pow_cnt", "deck_blk_cnt",
    ]
    for fl in RICH_FLAGS:
        names.extend([f"c0_{fl}", f"ck_{fl}", f"d_{fl}"])
    if include_te:
        names.extend(["te_c0", "te_ck", "te_diff"])
    return names


def extract_rich_pair_features(
    c0_attr: Dict[str, Any],
    ck_attr: Dict[str, Any],
    *,
    rank_beam: int,
    character: str,
    room_type: str,
    act: int,
    round_num: int,
    hp_before: float,
    max_hp: float,
    energy: float,
    stars: float,
    turn_snapshot: Optional[Dict[str, Any]],
) -> List[float]:
    snap = turn_snapshot if isinstance(turn_snapshot, dict) else {}
    mhp = max(1.0, float(max_hp or snap.get("max_hp") or 80.0))
    hp = float(hp_before if hp_before is not None else (snap.get("hp") or 50.0))
    hp_pct = max(0.05, min(1.0, hp / mhp))
    enemies = [e for e in (snap.get("enemies") or []) if isinstance(e, dict)]
    rem_hp = sum(max(0.0, float(e.get("hp") or 0.0)) for e in enemies if not e.get("is_minion"))
    en_cnt = float(len(enemies))
    en_blk_sum = sum(max(0.0, float(e.get("block") or 0.0)) for e in enemies)
    en_str_sum = sum(float(e.get("strength") or 0.0) for e in enemies)
    en_vuln_cnt = float(sum(1 for e in enemies if float(e.get("vuln") or 0.0) > 0.0))
    en_weak_cnt = float(sum(1 for e in enemies if float(e.get("weak") or 0.0) > 0.0))
    pp = snap.get("player_powers") if isinstance(snap.get("player_powers"), dict) else {}
    ds = snap.get("deck_summary") if isinstance(snap.get("deck_summary"), dict) else {}
    feats = [
        float(ck_attr["beam_score"]) - float(c0_attr["beam_score"]),
        float(ck_attr["est_unblk"]) - float(c0_attr["est_unblk"]),
        (float(ck_attr["est_unblk"]) - float(c0_attr["est_unblk"])) / mhp,
        float(c0_attr["est_unblk"]),
        float(ck_attr["est_unblk"]),
        float(ck_attr["est_unblk"]) / max(1.0, hp),
        float(c0_attr["est_unblk"]) / max(1.0, hp),
        float(rank_beam),
        float(ck_attr["trace_len"]) - float(c0_attr["trace_len"]),
        float(c0_attr["trace_len"]),
        float(ck_attr["trace_len"]),
        float(c0_attr["is_atk"]), float(c0_attr["is_skl"]), float(c0_attr["is_pow"]),
        float(c0_attr["is_defend"]), float(c0_attr["is_strike"]), float(c0_attr["cost"]), float(c0_attr["upg"]),
        float(ck_attr["is_atk"]), float(ck_attr["is_skl"]), float(ck_attr["is_pow"]),
        float(ck_attr["is_defend"]), float(ck_attr["is_strike"]), float(ck_attr["cost"]), float(ck_attr["upg"]),
        float(ck_attr["is_pow"]) - float(c0_attr["is_pow"]),
        float(ck_attr["is_defend"]) - float(c0_attr["is_defend"]),
        float(ck_attr["is_strike"]) - float(c0_attr["is_strike"]),
        float(ck_attr["cost"]) - float(c0_attr["cost"]),
        CHAR_MAP.get(_canon_char_id(character), -1.0),
        ROOM_MAP.get(str(room_type or snap.get("room_type") or "").lower(), 0.0),
        float(act or snap.get("act") or 1),
        float(round_num or snap.get("round_num") or 1),
        hp,
        mhp,
        hp_pct,
        float(energy or 0.0),
        float(stars if stars is not None else (snap.get("player_stars") or 0.0)),
        rem_hp,
        en_cnt,
        en_blk_sum,
        en_str_sum,
        en_vuln_cnt,
        en_weak_cnt,
        float(snap.get("orb_count") or 0.0),
        float(snap.get("orb_frost_count") or 0.0),
        float(snap.get("orb_dark_max_evoke") or 0.0),
        float(snap.get("osty_hp") or 0.0),
        float(pp.get("STRENGTH") or 0.0),
        float(pp.get("DEXTERITY") or 0.0),
        float(pp.get("FOCUS") or 0.0),
        float(ds.get("deck_size") or 0.0),
        float(ds.get("deck_upgraded_ratio") or 0.0),
        float(ds.get("deck_attack_ratio") or 0.0),
        float(ds.get("deck_skill_ratio") or 0.0),
        float(ds.get("deck_power_count") or 0.0),
        float(ds.get("deck_block_cards") or 0.0),
    ]
    for fl in RICH_FLAGS:
        v0 = float(c0_attr.get(fl, 0.0))
        vk = float(ck_attr.get(fl, 0.0))
        feats.extend([v0, vk, vk - v0])
    return feats


def _eval_compact_tree(node: Any, feats: Sequence[float]) -> float:
    cur = node
    while isinstance(cur, list):
        if feats[cur[0]] <= cur[1]:
            cur = cur[2]
        else:
            cur = cur[3]
    return float(cur)


class CrnPairwiseReranker:
    """Lightweight pairwise ridge reranker over Beam's top-K distinct first actions."""

    def __init__(self, artifact: Dict[str, Any]) -> None:
        if artifact.get("schema") != "crn_pairwise_ridge_v1":
            raise ValueError(f"Unsupported CRN reranker schema: {artifact.get('schema')}")
        self.feature_names: Tuple[str, ...] = tuple(artifact.get("feature_names") or ())
        raw_w = artifact.get("weights") or {}
        if isinstance(raw_w, dict):
            self.weights: Tuple[float, ...] = tuple(float(raw_w.get(n, 0.0)) for n in self.feature_names)
        else:
            self.weights = tuple(float(x) for x in raw_w)
        if not self.feature_names or len(self.weights) != len(self.feature_names):
            raise ValueError("CRN reranker artifact weights mismatch feature_names")
        self.tau: float = float(artifact.get("tau", 0.5))
        self.eb_only: bool = bool(artifact.get("eb_only", False))

    @classmethod
    def from_file(cls, path: str) -> "CrnPairwiseReranker":
        with open(path, "r", encoding="utf-8") as fp:
            return cls(json.load(fp))

    def extract_pair_features(
        self,
        c0: Dict[str, Any],
        ck: Dict[str, Any],
        *,
        rank_beam: int,
        hand_by_idx: Dict[int, Dict[str, Any]],
        hp_before: int,
        max_hp: int,
        rem_non_minion_hp: float,
        room_type: str,
        act: int,
        round_num: int,
    ) -> List[float]:
        a0 = _cand_attrs(c0, hand_by_idx)
        ak = _cand_attrs(ck, hand_by_idx)
        hp_pct = max(0.05, min(1.0, float(hp_before) / max(1.0, float(max_hp))))
        rem_hp_s = min(2.5, max(0.0, float(rem_non_minion_hp)) / 200.0)
        is_boss = 1.0 if str(room_type or "").lower() == "boss" else 0.0
        act_s = float(act or 1) / 3.0
        is_r1 = 1.0 if int(round_num or 1) == 1 else 0.0
        d_unb = max(-3.0, min(3.0, (ak["est_unblk"] - a0["est_unblk"]) / 10.0))
        d_pow = ak["is_pow"] - a0["is_pow"]
        d_def = ak["is_defend"] - a0["is_defend"]
        d_strk = ak["is_strike"] - a0["is_strike"]
        vals = {
            "bias": 1.0,
            "beam_rel": max(-5.0, min(0.0, (ak["beam_score"] - a0["beam_score"]) / 100.0)),
            "unblk_diff": d_unb,
            "unblk_diff_lowhp": d_unb * (1.0 - hp_pct),
            "rank_frac": float(rank_beam) / 2.0,
            "d_atk": ak["is_atk"] - a0["is_atk"],
            "d_pow": d_pow,
            "d_defend": d_def,
            "d_strike": d_strk,
            "d_cost": (ak["cost"] - a0["cost"]) / 3.0,
            "d_upg": ak["upg"] - a0["upg"],
            "d_draw": ak["is_draw"] - a0["is_draw"],
            "d_egen": ak["is_egen"] - a0["is_egen"],
            "d_sgen": ak["is_sgen"] - a0["is_sgen"],
            "d_vuln": ak["is_vuln"] - a0["is_vuln"],
            "d_weak": ak["is_weak"] - a0["is_weak"],
            "d_str": ak["is_str"] - a0["is_str"],
            "d_blk": ak["is_blk"] - a0["is_blk"],
            "d_exh": ak["is_exh"] - a0["is_exh"],
            "d_aoe": ak["is_aoe"] - a0["is_aoe"],
            "d_pow_x_hp": d_pow * rem_hp_s,
            "d_pow_x_boss": d_pow * is_boss,
            "d_def_x_act": d_def * act_s,
            "d_def_x_r1": d_def * is_r1,
            "d_strk_x_act": d_strk * act_s,
        }
        return [vals[n] for n in self.feature_names]

    def pick_best_index(
        self,
        candidates: Sequence[Dict[str, Any]],
        *,
        hand: Sequence[Dict[str, Any]],
        hp_before: int,
        max_hp: int,
        rem_non_minion_hp: float,
        room_type: str,
        act: int,
        round_num: int,
        tau_override: Optional[float] = None,
        **_extra: Any,
    ) -> Tuple[int, float]:
        """Return `(chosen_idx, best_delta_pred)` over top-K distinct first actions."""
        if len(candidates) < 2:
            return 0, 0.0
        if self.eb_only and str(room_type or "").lower() not in ("elite", "boss"):
            return 0, 0.0
        c0 = candidates[0]
        if c0.get("is_lethal"):
            return 0, 0.0
        hand_by_idx = {int(c.get("index", -1)): c for c in hand if isinstance(c, dict)}
        tau = self.tau if tau_override is None else float(tau_override)
        best_k = 0
        best_pred = tau
        for k in range(1, len(candidates)):
            ck = candidates[k]
            if ck.get("is_lethal"):
                return k, 999.0
            if int(ck.get("est_unblk") or 0) >= max(1, int(hp_before)):
                continue
            if str(ck.get("card_id") or "") == str(c0.get("card_id") or "") and bool(ck.get("upgraded")) == bool(c0.get("upgraded")):
                continue
            feats = self.extract_pair_features(
                c0, ck,
                rank_beam=k,
                hand_by_idx=hand_by_idx,
                hp_before=hp_before,
                max_hp=max_hp,
                rem_non_minion_hp=rem_non_minion_hp,
                room_type=room_type,
                act=act,
                round_num=round_num,
            )
            pred = sum(w * x for w, x in zip(self.weights, feats))
            if pred > best_pred:
                best_pred = pred
                best_k = k
        return best_k, (0.0 if best_k == 0 else best_pred)


class CrnPairwiseGbdtReranker:
    """Pure-stdlib GBDT pairwise CRN reranker with optional smoothed card_id TE."""

    def __init__(self, artifact: Dict[str, Any]) -> None:
        if artifact.get("schema") != "crn_pairwise_gbdt_v1":
            raise ValueError(f"Unsupported GBDT reranker schema: {artifact.get('schema')}")
        self.feature_names: Tuple[str, ...] = tuple(artifact.get("feature_names") or ())
        self.trees: List[Any] = list(artifact.get("trees") or ())
        self.base_score: float = float(artifact.get("base_score", 0.0))
        self.tau: float = float(artifact.get("tau", 0.25))
        self.eb_only: bool = bool(artifact.get("eb_only", False))
        self.use_te: bool = bool(artifact.get("use_te", False))
        self.te_global: float = float(artifact.get("te_global", 0.0))
        self.te_c0: Dict[str, float] = {str(k): float(v) for k, v in (artifact.get("te_c0") or {}).items()}
        self.te_ck: Dict[str, float] = {str(k): float(v) for k, v in (artifact.get("te_ck") or {}).items()}

    def predict_features(self, feats: Sequence[float]) -> float:
        s = self.base_score
        for tree in self.trees:
            s += _eval_compact_tree(tree, feats)
        return s

    def pick_best_index(
        self,
        candidates: Sequence[Dict[str, Any]],
        *,
        hand: Sequence[Dict[str, Any]],
        hp_before: int,
        max_hp: int,
        rem_non_minion_hp: float,
        room_type: str,
        act: int,
        round_num: int,
        tau_override: Optional[float] = None,
        character: str = "",
        energy: float = 0.0,
        stars: float = 0.0,
        turn_snapshot: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, float]:
        if len(candidates) < 2:
            return 0, 0.0
        if self.eb_only and str(room_type or "").lower() not in ("elite", "boss"):
            return 0, 0.0
        c0 = candidates[0]
        if c0.get("is_lethal"):
            return 0, 0.0
        hand_by_idx = {int(c.get("index", -1)): c for c in hand if isinstance(c, dict)}
        a0 = _cand_attrs(c0, hand_by_idx)
        tau = self.tau if tau_override is None else float(tau_override)
        best_k = 0
        best_pred = tau
        for k in range(1, len(candidates)):
            ck = candidates[k]
            if ck.get("is_lethal"):
                return k, 999.0
            if int(ck.get("est_unblk") or 0) >= max(1, int(hp_before)):
                continue
            ak = _cand_attrs(ck, hand_by_idx)
            if ak["cid"] == a0["cid"] and ak["upg"] == a0["upg"]:
                continue
            feats = extract_rich_pair_features(
                a0, ak,
                rank_beam=k,
                character=character,
                room_type=room_type,
                act=act,
                round_num=round_num,
                hp_before=hp_before,
                max_hp=max_hp,
                energy=energy,
                stars=stars,
                turn_snapshot=turn_snapshot,
            )
            if self.use_te:
                t0 = self.te_c0.get(a0["cid"], self.te_global)
                tk = self.te_ck.get(ak["cid"], self.te_global)
                feats.extend([t0, tk, tk - t0])
            pred = self.predict_features(feats)
            if pred > best_pred:
                best_pred = pred
                best_k = k
        return best_k, (0.0 if best_k == 0 else best_pred)


def build_rich_feature_names_v2(include_te: bool = True) -> List[str]:
    names = build_rich_feature_names(include_te=False)
    names.extend([
        "floor",
        "cur_block", "cur_excess_energy", "nt_block_pow", "nt_energy_pow", "nt_draw_pow",
        "p_plating", "p_afterimage", "p_noxious_fumes", "p_envenom",
        "p_intangible", "p_blur", "p_weak", "p_vuln", "p_frail",
        "en_max_hp", "en_non_minion_cnt", "en_poison_sum", "en_doom_sum", "en_max_slippery",
        "deck_poison_cnt", "potions_count",
    ])
    if include_te:
        names.extend(["te_c0", "te_ck", "te_diff"])
    return names


def extract_rich_pair_features_v2(
    c0_attr: Dict[str, Any],
    ck_attr: Dict[str, Any],
    *,
    rank_beam: int,
    character: str,
    room_type: str,
    act: int,
    floor: int,
    round_num: int,
    hp_before: float,
    max_hp: float,
    energy: float,
    stars: float,
    turn_snapshot: Optional[Dict[str, Any]],
) -> List[float]:
    feats = extract_rich_pair_features(
        c0_attr, ck_attr,
        rank_beam=rank_beam,
        character=character,
        room_type=room_type,
        act=act,
        round_num=round_num,
        hp_before=hp_before,
        max_hp=max_hp,
        energy=energy,
        stars=stars,
        turn_snapshot=turn_snapshot,
    )
    snap = turn_snapshot if isinstance(turn_snapshot, dict) else {}
    pp = snap.get("player_powers") if isinstance(snap.get("player_powers"), dict) else {}
    ds = snap.get("deck_summary") if isinstance(snap.get("deck_summary"), dict) else {}
    enemies = [e for e in (snap.get("enemies") or []) if isinstance(e, dict)]
    max_ehp = max((float(e.get("hp") or 0.0) for e in enemies), default=0.0)
    non_min = sum(1 for e in enemies if not e.get("is_minion"))
    tot_poi = sum(float(e.get("poison") or 0.0) for e in enemies)
    tot_doom = sum(float(e.get("doom") or 0.0) for e in enemies)
    max_slip = max((float(e.get("slippery") or 0.0) for e in enemies), default=0.0)
    # Keep current block / excess energy (legacy snap keys) strictly separated from next-turn powers.
    cur_blk = float(snap.get("next_turn_block") or 0.0)
    cur_ex_ene = float(snap.get("next_turn_energy_bonus") or 0.0)
    nt_blk_pw = float(pp.get("BLOCK_NEXT_TURN") or 0.0)
    nt_ene_pw = float(pp.get("ENERGY_NEXT_TURN") or 0.0)
    nt_drw_pw = float(pp.get("DRAW_CARDS_NEXT_TURN") or 0.0) + min(1.0, max(0.0, float(pp.get("CLARITY") or 0.0)))
    feats.extend([
        float(floor or snap.get("floor") or 1),
        cur_blk, cur_ex_ene, nt_blk_pw, nt_ene_pw, nt_drw_pw,
        float(pp.get("PLATING") or 0.0), float(pp.get("AFTERIMAGE") or 0.0),
        float(pp.get("NOXIOUS_FUMES") or 0.0), float(pp.get("ENVENOM") or 0.0),
        float(pp.get("INTANGIBLE") or 0.0), float(pp.get("BLUR") or 0.0),
        float(pp.get("WEAK") or 0.0), float(pp.get("VULNERABLE") or 0.0), float(pp.get("FRAIL") or 0.0),
        max_ehp, float(non_min), tot_poi, tot_doom, max_slip,
        float(ds.get("deck_poison_cards") or 0.0),
        float(snap.get("potions_count") or 0.0),
    ])
    return feats


def build_obs_v3_feature_names() -> List[str]:
    return [
        "obs_inc_dmg", "obs_inc_hits", "obs_inc_max_single", "obs_inc_dmg_frac_hp",
        "obs_en_atk_cnt", "obs_en_non_atk_cnt", "obs_en_util_cnt",
        "obs_hand_sz", "obs_hand_play_cnt", "obs_hand_atk_cnt", "obs_hand_skl_cnt",
        "obs_hand_pow_cnt", "obs_hand_zero_cnt", "obs_hand_def_cnt", "obs_hand_strk_cnt",
        "obs_hand_bad_cnt", "obs_hand_unplay_cnt",
        "obs_draw_sz", "obs_disc_sz", "obs_exh_sz",
        "obs_draw_bad_ratio", "obs_draw_pow_cnt", "obs_draw_atk_ratio",
        "obs_cards_played", "obs_atks_played",
        "obs_rel_pen_nib_rdy", "obs_rel_nunchaku_near", "obs_rel_happy_flower_nxt",
        "obs_rel_ice_cream", "obs_rel_mummified",
        "c0_stat_dmg", "ck_stat_dmg", "d_stat_dmg",
        "c0_stat_blk", "ck_stat_blk", "d_stat_blk",
        "c0_tgt_hp_frac", "ck_tgt_hp_frac",
        "c0_tgt_inc_dmg", "ck_tgt_inc_dmg",
        "c0_tgt_is_minion", "ck_tgt_is_minion",
    ]


def build_rich_feature_names_v3(include_te: bool = True) -> List[str]:
    names = build_rich_feature_names_v2(include_te=False)
    names.extend(build_obs_v3_feature_names())
    if include_te:
        names.extend(["te_c0", "te_ck", "te_diff"])
    return names


def _canon_char_id(raw: Any) -> str:
    from .crn_set_attn import canonicalize_character_id
    return canonicalize_character_id(raw)


def _enemy_intent_totals(enemy: Dict[str, Any]) -> Tuple[float, float, bool, bool]:
    from .crn_set_attn import parse_attack_intent_fallback
    dmg = 0.0
    hits = 0.0
    has_atk = False
    has_util = False
    for it in (enemy.get("intents") or ()):
        if not isinstance(it, dict):
            continue
        tp = str(it.get("type") or "").lower()
        if "attack" in tp:
            has_atk = True
            if it.get("damage") is None and it.get("total_damage") is None:
                d, _d_single, h = parse_attack_intent_fallback(it.get("label"), it.get("description"))
            else:
                h = float(max(1, int(it.get("hits") or 1)))
                if it.get("total_damage") is not None:
                    d = float(max(0, int(it.get("total_damage") or 0)))
                else:
                    d = float(max(0, int(it.get("damage") or 0))) * h
            dmg += d
            hits += h
        elif tp:
            has_util = True
    return dmg, hits, has_atk, has_util


def _card_live_dmg_blk(card: Optional[Dict[str, Any]], target_idx: Optional[int]) -> Tuple[float, float]:
    if not isinstance(card, dict):
        return 0.0, 0.0
    stats = card.get("stats") if isinstance(card.get("stats"), dict) else {}
    raw_blk = stats["calculatedblock"] if stats.get("calculatedblock") is not None else stats.get("block")
    raw_dmg = stats["calculateddamage"] if stats.get("calculateddamage") is not None else stats.get("damage")
    has_stat_blk = raw_blk is not None
    has_stat_dmg = raw_dmg is not None
    blk = float(raw_blk) if has_stat_blk else 0.0
    dmg = 0.0
    dbt = card.get("damage_by_target")
    has_dbt = isinstance(dbt, list) and bool(dbt)
    if (not has_stat_blk) or (not has_stat_dmg and not has_dbt):
        from .crn_set_attn import parse_card_desc_dmg_blk
        desc_dmg, desc_blk = parse_card_desc_dmg_blk(card)
    else:
        desc_dmg, desc_blk = None, None
    if (not has_stat_blk) and desc_blk is not None:
        blk = desc_blk
    if has_dbt:
        chosen = None
        if target_idx is not None:
            chosen = next((r for r in dbt if isinstance(r, dict) and int(r.get("target_index", -1)) == target_idx), None)
        if chosen is not None:
            dmg = float(chosen.get("total_damage") if chosen.get("total_damage") is not None else (chosen.get("damage") or 0.0))
        else:
            dmg = max(
                float(r.get("total_damage") if r.get("total_damage") is not None else (r.get("damage") or 0.0))
                for r in dbt if isinstance(r, dict)
            )
    elif has_stat_dmg:
        dmg = float(raw_dmg)
    elif desc_dmg is not None:
        dmg = desc_dmg
    return max(0.0, dmg), max(0.0, blk)


def extract_obs_v3_features(
    c0: Dict[str, Any],
    ck: Dict[str, Any],
    *,
    hand_by_idx: Dict[int, Dict[str, Any]],
    obs_state: Optional[Dict[str, Any]],
    hp_before: float,
) -> List[float]:
    if not isinstance(obs_state, dict):
        return [0.0] * len(build_obs_v3_feature_names())

    player = obs_state.get("player") if isinstance(obs_state.get("player"), dict) else {}
    battle = obs_state.get("battle") if isinstance(obs_state.get("battle"), dict) else {}
    hand_src = obs_state["hand"] if "hand" in obs_state else (player.get("hand") or ())
    draw_src = obs_state["draw_pile"] if "draw_pile" in obs_state else (player.get("draw_pile") or ())
    disc_src = obs_state["discard_pile"] if "discard_pile" in obs_state else (player.get("discard_pile") or ())
    exh_src = obs_state["exhaust_pile"] if "exhaust_pile" in obs_state else (player.get("exhaust_pile") or ())
    relics_src = obs_state["relics"] if "relics" in obs_state else (player.get("relics") or ())
    enemies_src = obs_state["enemies"] if "enemies" in obs_state else (battle.get("enemies") or ())

    alive_en = [
        e for e in enemies_src
        if isinstance(e, dict) and not e.get("is_dead") and int(e.get("hp") or 0) > 0
    ]
    inc_dmg = 0.0
    inc_hits = 0.0
    inc_max = 0.0
    en_atk_cnt = 0.0
    en_non_atk_cnt = 0.0
    en_util_cnt = 0.0
    max_nm_hp = 1.0
    en_by_ent: Dict[str, Tuple[Dict[str, Any], float, bool]] = {}
    for e in alive_en:
        ed, eh, has_a, has_u = _enemy_intent_totals(e)
        inc_dmg += ed
        inc_hits += eh
        if ed > inc_max:
            inc_max = ed
        if has_a:
            en_atk_cnt += 1.0
        else:
            en_non_atk_cnt += 1.0
        if has_u:
            en_util_cnt += 1.0
        pws = e.get("powers") or e.get("status") or ()
        is_m = bool(e.get("is_minion")) or any(
            isinstance(pw, dict) and str(pw.get("id") or "").upper() in ("MINION", "ILLUSION", "SUMMON")
            for pw in pws
        )
        ehp = float(max(0, int(e.get("hp") or 0)))
        if not is_m and ehp > max_nm_hp:
            max_nm_hp = ehp
        ent_id = str(e.get("entity_id") or "")
        if ent_id:
            en_by_ent[ent_id] = (e, ed, is_m)

    hand_sz = 0.0
    hand_play = 0.0
    hand_atk = 0.0
    hand_skl = 0.0
    hand_pow = 0.0
    hand_zero = 0.0
    hand_def = 0.0
    hand_strk = 0.0
    hand_bad = 0.0
    hand_unplay = 0.0
    for c in hand_src:
        if not isinstance(c, dict):
            continue
        hand_sz += 1.0
        ct = str(c.get("type") or "")
        cid = _norm_cid(c.get("id"))
        if c.get("can_play", True):
            hand_play += 1.0
        else:
            hand_unplay += 1.0
        if ct == "Attack":
            hand_atk += 1.0
        elif ct == "Skill":
            hand_skl += 1.0
        elif ct == "Power":
            hand_pow += 1.0
        elif ct in ("Status", "Curse"):
            hand_bad += 1.0
        if cid.startswith("DEFEND_"):
            hand_def += 1.0
        elif cid.startswith("STRIKE_"):
            hand_strk += 1.0
        if _parse_cost(c.get("cost"), 1.0) == 0.0 and str(c.get("cost") or "").upper() != "X":
            hand_zero += 1.0

    draw_list = [c for c in draw_src if isinstance(c, dict)]
    draw_sz = float(len(draw_list))
    disc_sz = float(sum(1 for c in disc_src if isinstance(c, dict)))
    exh_sz = float(sum(1 for c in exh_src if isinstance(c, dict)))
    draw_bad = sum(1 for c in draw_list if str(c.get("type") or "") in ("Status", "Curse"))
    draw_pow = sum(1 for c in draw_list if str(c.get("type") or "") == "Power")
    draw_atk = sum(1 for c in draw_list if str(c.get("type") or "") == "Attack")
    draw_bad_r = (float(draw_bad) / draw_sz) if draw_sz > 0.0 else 0.0
    draw_atk_r = (float(draw_atk) / draw_sz) if draw_sz > 0.0 else 0.0

    cards_pl = float(player.get("cards_played_this_turn") or battle.get("cards_played_this_turn") or 0.0)
    atks_pl = float(player.get("attacks_played_this_turn") or 0.0)

    pen_nib_rdy = 0.0
    nunchaku_near = 0.0
    hf_nxt = 0.0
    has_ice = 0.0
    has_mum = 0.0
    for rl in relics_src:
        if not isinstance(rl, dict):
            continue
        rid = str(rl.get("id") or "").upper()
        cnt = rl.get("counter")
        if rid == "PEN_NIB" and cnt is not None and int(cnt) == 9:
            pen_nib_rdy = 1.0
        elif rid == "NUNCHAKU" and cnt is not None and int(cnt) >= 8:
            nunchaku_near = 1.0
        elif rid == "HAPPY_FLOWER" and cnt is not None and int(cnt) == 2:
            hf_nxt = 1.0
        elif rid == "ICE_CREAM":
            has_ice = 1.0
        elif rid == "MUMMIFIED_HAND":
            has_mum = 1.0

    def _cand_tgt_feats(cand: Dict[str, Any]) -> Tuple[float, float, float, Optional[int]]:
        tgt = str(cand.get("target") or "")
        info = en_by_ent.get(tgt)
        if info is None:
            return 0.0, 0.0, 0.0, None
        en_obj, en_inc, en_m = info
        return (
            float(max(0, int(en_obj.get("hp") or 0))) / max_nm_hp,
            en_inc,
            1.0 if en_m else 0.0,
            int(en_obj.get("index", 0)),
        )

    c0_thp, c0_tinc, c0_tmin, c0_tidx = _cand_tgt_feats(c0)
    ck_thp, ck_tinc, ck_tmin, ck_tidx = _cand_tgt_feats(ck)
    c0_dmg, c0_blk = _card_live_dmg_blk(hand_by_idx.get(int(c0.get("card_index", -1))), c0_tidx)
    ck_dmg, ck_blk = _card_live_dmg_blk(hand_by_idx.get(int(ck.get("card_index", -1))), ck_tidx)

    return [
        inc_dmg, inc_hits, inc_max, inc_dmg / max(1.0, float(hp_before or 1.0)),
        en_atk_cnt, en_non_atk_cnt, en_util_cnt,
        hand_sz, hand_play, hand_atk, hand_skl, hand_pow, hand_zero, hand_def, hand_strk, hand_bad, hand_unplay,
        draw_sz, disc_sz, exh_sz, draw_bad_r, float(draw_pow), draw_atk_r,
        cards_pl, atks_pl,
        pen_nib_rdy, nunchaku_near, hf_nxt, has_ice, has_mum,
        c0_dmg, ck_dmg, ck_dmg - c0_dmg,
        c0_blk, ck_blk, ck_blk - c0_blk,
        c0_thp, ck_thp, c0_tinc, ck_tinc, c0_tmin, ck_tmin,
    ]


class CrnPairwiseTwoHeadGbdtReranker:
    """Pure-stdlib pairwise two-head CRN GBDT (`ΔP_win` + `Δhp_loss`, optional `Δu` blend) with symmetric card TE."""

    needs_turn_snapshot = True

    def __init__(self, artifact: Dict[str, Any]) -> None:
        if artifact.get("schema") != "crn_pairwise_twohead_gbdt_v1":
            raise ValueError(f"Unsupported two-head GBDT reranker schema: {artifact.get('schema')}")
        self.feature_names: Tuple[str, ...] = tuple(artifact.get("feature_names") or ())
        self.trees_win: List[Any] = list(artifact.get("trees_win") or ())
        self.trees_hp: List[Any] = list(artifact.get("trees_hp") or ())
        self.trees_u: List[Any] = list(artifact.get("trees_u") or ())
        self.win_scale: float = float(artifact.get("win_scale", 1.0))
        self.hp_scale: float = float(artifact.get("hp_scale", 1.0))
        self.u_scale: float = float(artifact.get("u_scale", 0.0))
        self.win_hp_weight: float = float(artifact.get("win_hp_weight", 20.0))
        self.twohead_weight: float = float(artifact.get("twohead_weight", 1.0))
        self.u_blend_weight: float = float(artifact.get("u_blend_weight", 0.0))
        self.tau: float = float(artifact.get("tau", 0.25))
        self.eb_only: bool = bool(artifact.get("eb_only", True))
        self.use_sym_te: bool = bool(artifact.get("use_sym_te", True))
        self.use_obs_v3: bool = bool(artifact.get("use_obs_v3", False))
        self.needs_obs_state: bool = self.use_obs_v3
        self.top_k: int = int(artifact.get("top_k", 3))
        self.sym_te_win: Dict[str, float] = {str(k): float(v) for k, v in (artifact.get("sym_te_win") or {}).items()}
        self.sym_te_hp: Dict[str, float] = {str(k): float(v) for k, v in (artifact.get("sym_te_hp") or {}).items()}
        self.sym_te_u: Dict[str, float] = {str(k): float(v) for k, v in (artifact.get("sym_te_u") or {}).items()}

    def _eval_ensemble(self, trees: Sequence[Any], feats: Sequence[float], scale: float) -> float:
        if not trees:
            return 0.0
        s = 0.0
        for tree in trees:
            s += _eval_compact_tree(tree, feats)
        return s * scale

    def predict_components(
        self,
        base_feats: Sequence[float],
        c0_id: str,
        ck_id: str,
    ) -> Tuple[float, float, float]:
        if self.use_sym_te:
            w0 = self.sym_te_win.get(c0_id, 0.0)
            wk = self.sym_te_win.get(ck_id, 0.0)
            h0 = self.sym_te_hp.get(c0_id, 0.0)
            hk = self.sym_te_hp.get(ck_id, 0.0)
            dw = self._eval_ensemble(self.trees_win, list(base_feats) + [w0, wk, wk - w0], self.win_scale)
            dh = self._eval_ensemble(self.trees_hp, list(base_feats) + [h0, hk, hk - h0], self.hp_scale)
            du = 0.0
            if self.trees_u and self.u_blend_weight != 0.0:
                u0 = self.sym_te_u.get(c0_id, 0.0)
                uk = self.sym_te_u.get(ck_id, 0.0)
                du = self._eval_ensemble(self.trees_u, list(base_feats) + [u0, uk, uk - u0], self.u_scale)
        else:
            dw = self._eval_ensemble(self.trees_win, base_feats, self.win_scale)
            dh = self._eval_ensemble(self.trees_hp, base_feats, self.hp_scale)
            du = self._eval_ensemble(self.trees_u, base_feats, self.u_scale) if (self.trees_u and self.u_blend_weight != 0.0) else 0.0
        return dw, dh, du

    def predict_score(self, base_feats: Sequence[float], c0_id: str, ck_id: str) -> float:
        dw, dh, du = self.predict_components(base_feats, c0_id, ck_id)
        return self.twohead_weight * (self.win_hp_weight * dw - dh) + self.u_blend_weight * du

    def pick_best_index(
        self,
        candidates: Sequence[Dict[str, Any]],
        *,
        hand: Sequence[Dict[str, Any]],
        hp_before: int,
        max_hp: int,
        rem_non_minion_hp: float,
        room_type: str,
        act: int,
        round_num: int,
        tau_override: Optional[float] = None,
        character: str = "",
        energy: float = 0.0,
        stars: float = 0.0,
        turn_snapshot: Optional[Dict[str, Any]] = None,
        obs_state: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, float]:
        if len(candidates) < 2:
            return 0, 0.0
        if self.eb_only and str(room_type or "").lower() not in ("elite", "boss"):
            return 0, 0.0
        c0 = candidates[0]
        if c0.get("is_lethal"):
            return 0, 0.0
        hand_by_idx = {int(c.get("index", -1)): c for c in hand if isinstance(c, dict)}
        a0 = _cand_attrs(c0, hand_by_idx)
        snap = turn_snapshot if isinstance(turn_snapshot, dict) else {}
        fl = int(snap.get("floor") or ((obs_state.get("run") or {}).get("floor") if isinstance(obs_state, dict) else 0) or (obs_state.get("floor") if isinstance(obs_state, dict) else 0) or 1)
        tau = self.tau if tau_override is None else float(tau_override)
        best_k = 0
        best_pred = tau
        for k in range(1, len(candidates)):
            ck = candidates[k]
            if ck.get("is_lethal"):
                return k, 999.0
            if int(ck.get("est_unblk") or 0) >= max(1, int(hp_before)):
                continue
            ak = _cand_attrs(ck, hand_by_idx)
            if ak["cid"] == a0["cid"] and ak["upg"] == a0["upg"]:
                continue
            base_feats = extract_rich_pair_features_v2(
                a0, ak,
                rank_beam=k,
                character=character,
                room_type=room_type,
                act=act,
                floor=fl,
                round_num=round_num,
                hp_before=hp_before,
                max_hp=max_hp,
                energy=energy,
                stars=stars,
                turn_snapshot=snap,
            )
            if self.use_obs_v3:
                base_feats.extend(
                    extract_obs_v3_features(
                        c0, ck,
                        hand_by_idx=hand_by_idx,
                        obs_state=obs_state,
                        hp_before=hp_before,
                    )
                )
            pred = self.predict_score(base_feats, a0["cid"], ak["cid"])
            if pred > best_pred:
                best_pred = pred
                best_k = k
        return best_k, (0.0 if best_k == 0 else best_pred)

    def score_all_candidates(
        self,
        candidates: Sequence[Dict[str, Any]],
        *,
        hand: Sequence[Dict[str, Any]],
        hp_before: int,
        max_hp: int,
        rem_non_minion_hp: float,
        room_type: str,
        act: int,
        round_num: int,
        character: str = "",
        energy: float = 0.0,
        stars: float = 0.0,
        turn_snapshot: Optional[Dict[str, Any]] = None,
        obs_state: Optional[Dict[str, Any]] = None,
    ) -> List[float]:
        out = [0.0] * len(candidates)
        if len(candidates) < 2:
            return out
        c0 = candidates[0]
        hand_by_idx = {int(c.get("index", -1)): c for c in hand if isinstance(c, dict)}
        a0 = _cand_attrs(c0, hand_by_idx)
        snap = turn_snapshot if isinstance(turn_snapshot, dict) else {}
        fl = int(snap.get("floor") or ((obs_state.get("run") or {}).get("floor") if isinstance(obs_state, dict) else 0) or (obs_state.get("floor") if isinstance(obs_state, dict) else 0) or 1)
        for k in range(1, len(candidates)):
            ck = candidates[k]
            ak = _cand_attrs(ck, hand_by_idx)
            if ak["cid"] == a0["cid"] and ak["upg"] == a0["upg"]:
                continue
            base_feats = extract_rich_pair_features_v2(
                a0, ak,
                rank_beam=k,
                character=character,
                room_type=room_type,
                act=act,
                floor=fl,
                round_num=round_num,
                hp_before=hp_before,
                max_hp=max_hp,
                energy=energy,
                stars=stars,
                turn_snapshot=snap,
            )
            if self.use_obs_v3:
                base_feats.extend(
                    extract_obs_v3_features(
                        c0, ck,
                        hand_by_idx=hand_by_idx,
                        obs_state=obs_state,
                        hp_before=hp_before,
                    )
                )
            out[k] = self.predict_score(base_feats, a0["cid"], ak["cid"])
        return out


class CrnPairwiseBlendReranker:
    """Weighted blend of multiple CRN pairwise rerankers (e.g. Set-Attention + Two-Head GBDT)."""

    def __init__(self, artifact: Dict[str, Any]) -> None:
        if artifact.get("schema") != "crn_pairwise_blend_v1":
            raise ValueError(f"Unsupported blend reranker schema: {artifact.get('schema')}")
        raw_comps = artifact.get("components") or []
        if not raw_comps:
            raise ValueError("Blend reranker artifact contains no components")
        self.weights: List[float] = []
        self.models: List[Any] = []
        self.zero_beam_flags: List[bool] = []
        for comp in raw_comps:
            w = float(comp.get("weight", 1.0))
            m = build_crn_reranker(comp["model"])
            if not hasattr(m, "score_all_candidates"):
                raise ValueError(f"Blend component lacks score_all_candidates: {type(m).__name__}")
            zb = bool(comp.get("zero_beam", False))
            if zb:
                _params = inspect.signature(m.score_all_candidates).parameters
                _accepts_zb = ("zero_beam" in _params) or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in _params.values()
                )
                if not _accepts_zb:
                    raise ValueError(f"zero_beam=True is not supported by {type(m).__name__}.score_all_candidates")
            self.weights.append(w)
            self.models.append(m)
            self.zero_beam_flags.append(zb)
        self.tau: float = float(artifact.get("tau", 0.15))
        self.eb_only: bool = bool(artifact.get("eb_only", True))
        self.top_k: int = int(artifact.get("top_k") or max(getattr(m, "top_k", 3) for m in self.models))
        self.allow_same_card_diff_target: bool = bool(artifact.get("allow_same_card_diff_target", False))
        self.needs_turn_snapshot: bool = any(getattr(m, "needs_turn_snapshot", False) for m in self.models)
        self.needs_obs_state: bool = any(getattr(m, "needs_obs_state", False) for m in self.models)
        # Optional EndTurn gate: legacy v2-v4/GBDT components rank card candidates with zero shift,
        # while v5 EndTurn-capable component(s) perform a head-to-head [best_card, EndTurn] check.
        raw_et_gate = artifact.get("end_turn_gate")
        self.end_turn_gate: Optional[Dict[str, Any]] = None
        self.card_component_indices: List[int] = list(range(len(self.models)))
        if isinstance(raw_et_gate, dict) and raw_et_gate.get("component_indices"):
            g_indices = [int(i) for i in raw_et_gate["component_indices"]]
            for gi in g_indices:
                if gi < 0 or gi >= len(self.models):
                    raise ValueError(f"end_turn_gate component index out of range: {gi}")
                if not getattr(self.models[gi], "supports_end_turn", False):
                    raise ValueError(f"end_turn_gate component {gi} ({type(self.models[gi]).__name__}) does not support EndTurn")
            g_weights = [float(x) for x in (raw_et_gate.get("weights") or ([1.0 / len(g_indices)] * len(g_indices)))]
            if len(g_weights) != len(g_indices):
                raise ValueError("end_turn_gate weights length must match component_indices length")
            w_sum = sum(g_weights)
            if w_sum > 0:
                g_weights = [x / w_sum for x in g_weights]
            self.end_turn_gate = {
                "indices": g_indices,
                "weights": g_weights,
                "tau": float(raw_et_gate.get("tau", 0.25)),
                "zero_beam": bool(raw_et_gate.get("zero_beam", True)),
                "card_skip_indices": set(int(i) for i in (raw_et_gate.get("card_skip_indices") or [])),
                "mode": str(raw_et_gate.get("mode") or "score"),
                "eb_only": bool(raw_et_gate.get("eb_only", False)),
            }
            if self.end_turn_gate["card_skip_indices"]:
                self.card_component_indices = [i for i in range(len(self.models)) if i not in self.end_turn_gate["card_skip_indices"]]
                if not self.card_component_indices:
                    raise ValueError("end_turn_gate card_skip_indices removed all card-ranking components")
        self.supports_end_turn: bool = bool(
            self.end_turn_gate is not None
            or all(getattr(m, "supports_end_turn", False) for m in self.models)
        )

    def _is_end_turn_cand(self, cd: Dict[str, Any]) -> bool:
        return bool(cd.get("is_end_turn")) or _norm_cid(cd.get("card_id")) == "__END_TURN__"

    def pick_best_index(
        self,
        candidates: Sequence[Dict[str, Any]],
        *,
        hand: Sequence[Dict[str, Any]],
        hp_before: int,
        max_hp: int,
        rem_non_minion_hp: float,
        room_type: str,
        act: int,
        round_num: int,
        tau_override: Optional[float] = None,
        character: str = "",
        energy: float = 0.0,
        stars: float = 0.0,
        turn_snapshot: Optional[Dict[str, Any]] = None,
        obs_state: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, float]:
        if len(candidates) < 2:
            return 0, 0.0
        if self.eb_only and str(room_type or "").lower() not in ("elite", "boss"):
            return 0, 0.0
        c0 = candidates[0]
        if c0.get("is_lethal"):
            return 0, 0.0
        for k in range(1, len(candidates)):
            if candidates[k].get("is_lethal"):
                return k, 999.0

        s_kw_base: Dict[str, Any] = {
            "hand": hand,
            "hp_before": hp_before,
            "max_hp": max_hp,
            "rem_non_minion_hp": rem_non_minion_hp,
            "room_type": room_type,
            "act": act,
            "round_num": round_num,
            "character": character,
            "energy": energy,
            "stars": stars,
            "turn_snapshot": turn_snapshot,
            "obs_state": obs_state,
        }

        if getattr(self, "end_turn_gate", None) is not None:
            et_indices = [i for i, cd in enumerate(candidates) if self._is_end_turn_cand(cd)]
            card_indices = [i for i, cd in enumerate(candidates) if not self._is_end_turn_cand(cd)]
            best_card_orig_k = card_indices[0] if card_indices else 0
            best_card_pred = 0.0
            if len(card_indices) >= 2:
                card_cands = [candidates[i] for i in card_indices]
                c_scores = [0.0] * len(card_cands)
                c_w_tot = sum(self.weights[ci] for ci in self.card_component_indices) or 1.0
                for ci in self.card_component_indices:
                    wt, mdl, zb = self.weights[ci], self.models[ci], self.zero_beam_flags[ci]
                    s_kw = dict(s_kw_base)
                    if zb:
                        s_kw["zero_beam"] = True
                    s_vec = mdl.score_all_candidates(card_cands, **s_kw)
                    for k in range(1, len(card_cands)):
                        val = s_vec[k]
                        if math.isfinite(val):
                            c_scores[k] += (wt / c_w_tot) * val
                cc0 = card_cands[0]
                c0_id = _norm_cid(cc0.get("card_id"))
                c0_upg = bool(cc0.get("upgraded"))
                c0_tgt = str(cc0.get("target") or "")
                tau = self.tau if tau_override is None else float(tau_override)
                bk = 0
                bp = tau
                for k in range(1, len(card_cands)):
                    ck = card_cands[k]
                    if int(ck.get("est_unblk") or 0) >= max(1, int(hp_before)):
                        continue
                    if _norm_cid(ck.get("card_id")) == c0_id and bool(ck.get("upgraded")) == c0_upg:
                        if (not self.allow_same_card_diff_target) or str(ck.get("target") or "") == c0_tgt:
                            continue
                    if c_scores[k] > bp:
                        bp = c_scores[k]
                        bk = k
                best_card_orig_k = card_indices[bk]
                best_card_pred = 0.0 if bk == 0 else bp
            if (
                et_indices
                and isinstance(obs_state, dict)
                and not (self.end_turn_gate.get("eb_only") and str(room_type or "").lower() not in ("elite", "boss"))
            ):
                et_orig_k = et_indices[0]
                et_cd = candidates[et_orig_k]
                if int(et_cd.get("est_unblk") or 0) < max(1, int(hp_before)):
                    pair = [candidates[best_card_orig_k], et_cd]
                    gate_score = 0.0
                    g_zb = bool(self.end_turn_gate["zero_beam"])
                    g_mode = self.end_turn_gate["mode"]
                    for gi, gw in zip(self.end_turn_gate["indices"], self.end_turn_gate["weights"]):
                        gm = self.models[gi]
                        if g_mode == "dw":
                            dws, _dhs = gm.predict_all_deltas(
                                obs_state, pair,
                                character=character, room_type=room_type, act=act,
                                floor=int((turn_snapshot or {}).get("floor") or ((obs_state.get("run") or {}).get("floor") or obs_state.get("floor") or 1)),
                                round_num=round_num, energy=energy, stars=stars,
                                hp_before=hp_before, max_hp=max_hp, zero_beam=g_zb,
                            )
                            val = float(dws[1]) if len(dws) > 1 else 0.0
                        else:
                            s_kw = dict(s_kw_base)
                            if g_zb:
                                s_kw["zero_beam"] = True
                            s_vec = gm.score_all_candidates(pair, **s_kw)
                            val = float(s_vec[1]) if len(s_vec) > 1 else 0.0
                        if math.isfinite(val):
                            gate_score += gw * val
                    if gate_score > float(self.end_turn_gate["tau"]):
                        return et_orig_k, gate_score
            return best_card_orig_k, best_card_pred

        k_len = len(candidates)
        scores = [0.0] * k_len
        for wt, mdl, zb in zip(self.weights, self.models, self.zero_beam_flags):
            s_kw = dict(s_kw_base)
            if zb:
                s_kw["zero_beam"] = True
            s_vec = mdl.score_all_candidates(candidates, **s_kw)
            for k in range(1, k_len):
                val = s_vec[k]
                if math.isfinite(val):
                    scores[k] += wt * val

        c0_id = _norm_cid(c0.get("card_id"))
        c0_upg = bool(c0.get("upgraded"))
        c0_tgt = str(c0.get("target") or "")
        tau = self.tau if tau_override is None else float(tau_override)
        best_k = 0
        best_pred = tau
        for k in range(1, k_len):
            ck = candidates[k]
            if int(ck.get("est_unblk") or 0) >= max(1, int(hp_before)):
                continue
            if _norm_cid(ck.get("card_id")) == c0_id and bool(ck.get("upgraded")) == c0_upg:
                if (not self.allow_same_card_diff_target) or str(ck.get("target") or "") == c0_tgt:
                    continue
            if scores[k] > best_pred:
                best_pred = scores[k]
                best_k = k
        return best_k, (0.0 if best_k == 0 else best_pred)


def build_crn_reranker(artifact: Dict[str, Any]) -> Any:
    schema = artifact.get("schema")
    if schema == "crn_pairwise_ridge_v1":
        return CrnPairwiseReranker(artifact)
    if schema == "crn_pairwise_gbdt_v1":
        return CrnPairwiseGbdtReranker(artifact)
    if schema == "crn_pairwise_twohead_gbdt_v1":
        return CrnPairwiseTwoHeadGbdtReranker(artifact)
    if schema in ("crn_pairwise_set_attn_v1", "crn_pairwise_set_attn_v2", "crn_pairwise_set_attn_v3", "crn_pairwise_set_attn_v4", "crn_pairwise_set_attn_v5"):
        from .crn_set_attn import CrnPairwiseSetAttnReranker
        return CrnPairwiseSetAttnReranker(artifact)
    if schema == "crn_pairwise_blend_v1":
        return CrnPairwiseBlendReranker(artifact)
    raise ValueError(f"Unsupported CRN reranker schema: {schema}")


def load_crn_reranker_from_file(path: str) -> Any:
    is_gz = str(path).lower().endswith(".gz")
    if not is_gz:
        with open(path, "rb") as raw_fp:
            is_gz = raw_fp.read(2) == b"\x1f\x8b"
    opener = gzip.open if is_gz else open
    with opener(path, "rt", encoding="utf-8") as fp:
        return build_crn_reranker(json.load(fp))


def load_active_crn_reranker() -> Optional[Any]:
    """Load configured CRN reranker (enabled by default; set `STS2_CRN_RERANKER_ENABLED=0` to disable)."""
    if os.environ.get("STS2_CRN_RERANKER_ENABLED", "1") != "1":
        return None
    path = os.environ.get("STS2_CRN_RERANKER_PATH") or _DEFAULT_ARTIFACT
    if path in _CACHE:
        return _CACHE[path]
    if not os.path.isfile(path):
        _CACHE[path] = None
        return None
    try:
        model = load_crn_reranker_from_file(path)
    except Exception as exc:
        try:
            from ..state import log
            log(f"[CRN Reranker] Failed to load '{path}': {type(exc).__name__}: {exc}")
        except Exception:
            pass
        model = None
    _CACHE[path] = model
    if model is not None:
        global _WARNED_NO_NUMPY
        if not _WARNED_NO_NUMPY:
            try:
                from . import crn_set_attn as _csa
                if getattr(_csa, "_np", None) is None:
                    _WARNED_NO_NUMPY = True
                    from ..state import log
                    log(
                        "[CRN Reranker] Current Python lacks numpy; Elite/Boss R30 runs on slow "
                        "pure-Python fallback (~1.3s/step). Install numpy or use project .venv for ~10x speedup."
                    )
            except Exception:
                pass
    return model

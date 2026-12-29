"""Runtime pure-stdlib loader & scorer for `crn_pairwise_ridge_v1` CRN reranker artifacts.

Controlled by environment variables (enabled by default after R17 OOF + 432-fight gates;
set `STS2_CRN_RERANKER_ENABLED=0` to disable):
  - `STS2_CRN_RERANKER_ENABLED=0|1`
  - `STS2_CRN_RERANKER_PATH=<path to JSON artifact>`
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional, Sequence, Tuple

_DEFAULT_ARTIFACT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data",
    "crn_reranker_v0.115.0.json",
)

_CACHE: Dict[str, Optional["CrnPairwiseReranker"]] = {}


def _card_flags_from_live(card: Optional[Dict[str, Any]]) -> Dict[str, float]:
    if not isinstance(card, dict):
        return {
            "is_draw": 0.0, "is_egen": 0.0, "is_sgen": 0.0,
            "is_vuln": 0.0, "is_weak": 0.0, "is_str": 0.0,
            "is_blk": 0.0, "is_exh": 0.0, "is_aoe": 0.0,
        }
    desc = str(card.get("description") or "").lower()
    kws = set()
    for k in (card.get("keywords") or []):
        if isinstance(k, dict):
            kws.add(str(k.get("name") or k.get("id") or "").strip().lower())
        else:
            kws.add(str(k or "").strip().lower())
    return {
        "is_draw": 1.0 if ("draw " in desc and "at the start" not in desc) else 0.0,
        "is_egen": 1.0 if (("energy_icon" in desc or "energy" in desc) and "costs" not in desc) else 0.0,
        "is_sgen": 1.0 if "star_icon" in desc else 0.0,
        "is_vuln": 1.0 if "vulnerable" in desc else 0.0,
        "is_weak": 1.0 if "weak" in desc else 0.0,
        "is_str": 1.0 if ("strength" in desc and "lose" not in desc) else 0.0,
        "is_blk": 1.0 if "block" in desc else 0.0,
        "is_exh": 1.0 if ("exhaust" in kws or "exhaust." in desc) else 0.0,
        "is_aoe": 1.0 if "all enemies" in desc else 0.0,
    }


def _cand_attrs(cand: Dict[str, Any], hand_by_idx: Dict[int, Dict[str, Any]]) -> Dict[str, float]:
    cid = str(cand.get("card_id") or "").upper()
    if cid.startswith("CARD."):
        cid = cid[5:]
    ct = str(cand.get("card_type") or "")
    raw_cost = cand.get("cost")
    if isinstance(raw_cost, (int, float)):
        cost_f = float(raw_cost)
    elif str(raw_cost or "").upper() == "X":
        cost_f = 0.0
    elif str(raw_cost or "").isdigit():
        cost_f = float(str(raw_cost))
    else:
        cost_f = 1.0
    card_obj = hand_by_idx.get(int(cand.get("card_index", -1)))
    fl = _card_flags_from_live(card_obj)
    return {
        "beam_score": float(cand.get("beam_score") or 0.0),
        "est_unblk": float(cand.get("est_unblk") or 0.0),
        "is_atk": 1.0 if ct == "Attack" else 0.0,
        "is_pow": 1.0 if ct == "Power" else 0.0,
        "is_defend": 1.0 if cid.startswith("DEFEND_") else 0.0,
        "is_strike": 1.0 if cid.startswith("STRIKE_") else 0.0,
        "cost": max(0.0, min(4.0, cost_f)),
        "upg": 1.0 if bool(cand.get("upgraded")) else 0.0,
        **fl,
    }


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
    ) -> Tuple[int, float]:
        """Return `(chosen_idx, best_delta_pred)` over top-K distinct first actions."""
        if len(candidates) < 2:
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
            # Preserve Beam's enemy targeting on identical card/upgrade swaps (CRN target swaps hurt +1.06 HP).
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


def load_active_crn_reranker() -> Optional[CrnPairwiseReranker]:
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
        model = CrnPairwiseReranker.from_file(path)
    except Exception:
        model = None
    _CACHE[path] = model
    return model

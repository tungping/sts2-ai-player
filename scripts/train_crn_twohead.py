#!/usr/bin/env python3
"""Train a pure-JSON pairwise two-head CRN GBDT reranker (`crn_pairwise_twohead_gbdt_v1`).

Run via `uv run --with numpy --with lightgbm --with scikit-learn python3 scripts/train_crn_twohead.py ...`.
Outputs a compact pure-JSON model combining:
  - Head W: `ΔP_win(s_pre, c_k vs c_0)` (L2)
  - Head H: `Δhp_loss(s_pre, c_k vs c_0)` (Huber or L2)
  - Optional Head U: composite `Δu = clip(win_hp_weight * ΔP_win - Δhp_loss)` blend
with symmetric card-level LOO target encoding (`c_0 -> -y`, `c_k -> +y`) and v2 snapshot features
(`floor`, `cur_block`/`cur_excess_energy` separated from `BLOCK_NEXT_TURN`/`ENERGY_NEXT_TURN`).
Uses `crn_reranker.extract_rich_pair_features_v2` directly to guarantee zero train/serve skew.
"""

from __future__ import annotations

import argparse
import collections
import gzip
import json
import math
import os
import re
import sys
from typing import Any, Dict, List, Tuple

import lightgbm as lgb
import numpy as np
from sklearn.model_selection import GroupKFold

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from scripts.train_crn_gbdt import (  # noqa: E402
    _cand_attr_from_label,
    _compact_lgb_node,
    _is_clean_row,
    _load_rich_catalog_meta,
)
from sts2_auto.core import crn_reranker as cr  # noqa: E402


def _scenario_floor(r: Dict[str, Any]) -> int:
    raw = r.get("floor")
    if raw is not None:
        try:
            v = int(raw)
            if v > 0:
                return v
        except (TypeError, ValueError):
            pass
    m = re.search(r"_f(\d+)_", str(r.get("scenario_id") or ""))
    return int(m.group(1)) if m else 1


def _fit_sym_te(
    c0_ids: np.ndarray,
    ck_ids: np.ndarray,
    y_vals: np.ndarray,
    m_smooth: float,
    weights: np.ndarray | None = None,
) -> Tuple[Dict[str, float], Dict[str, float], Dict[str, float]]:
    sm: Dict[str, float] = collections.defaultdict(float)
    cn: Dict[str, float] = collections.defaultdict(float)
    if weights is None:
        for c0, ck, yv in zip(c0_ids, ck_ids, y_vals):
            f = float(yv)
            k0, kk = str(c0), str(ck)
            sm[k0] -= f
            cn[k0] += 1.0
            sm[kk] += f
            cn[kk] += 1.0
    else:
        for c0, ck, yv, wt in zip(c0_ids, ck_ids, y_vals, weights):
            w = float(wt)
            f = float(yv) * w
            k0, kk = str(c0), str(ck)
            sm[k0] -= f
            cn[k0] += w
            sm[kk] += f
            cn[kk] += w
    table = {k: round(sm[k] / (cn[k] + m_smooth), 6) for k in sm}
    return table, sm, cn


def _sym_te_loo_matrix(
    c0_ids: np.ndarray,
    ck_ids: np.ndarray,
    y_vals: np.ndarray,
    sm: Dict[str, float],
    cn: Dict[str, float],
    m_smooth: float,
    weights: np.ndarray | None = None,
) -> np.ndarray:
    out = np.zeros((len(y_vals), 3), dtype=np.float32)
    if weights is None:
        for i, (c0, ck, yv) in enumerate(zip(c0_ids, ck_ids, y_vals)):
            k0, kk, f = str(c0), str(ck), float(yv)
            v0 = (sm[k0] + f) / (cn[k0] - 1.0 + m_smooth)
            vk = (sm[kk] - f) / (cn[kk] - 1.0 + m_smooth)
            out[i] = (v0, vk, vk - v0)
    else:
        for i, (c0, ck, yv, wt) in enumerate(zip(c0_ids, ck_ids, y_vals, weights)):
            k0, kk = str(c0), str(ck)
            w = float(wt)
            f = float(yv) * w
            v0 = (sm[k0] + f) / max(1e-6, cn[k0] - w + m_smooth)
            vk = (sm[kk] - f) / max(1e-6, cn[kk] - w + m_smooth)
            out[i] = (v0, vk, vk - v0)
    return out


def _sym_te_apply_matrix(
    c0_ids: np.ndarray,
    ck_ids: np.ndarray,
    sm: Dict[str, float],
    cn: Dict[str, float],
    m_smooth: float,
) -> np.ndarray:
    out = np.zeros((len(c0_ids), 3), dtype=np.float32)
    for i, (c0, ck) in enumerate(zip(c0_ids, ck_ids)):
        k0, kk = str(c0), str(ck)
        v0 = sm.get(k0, 0.0) / (cn.get(k0, 0) + m_smooth)
        vk = sm.get(kk, 0.0) / (cn.get(kk, 0) + m_smooth)
        out[i] = (v0, vk, vk - v0)
    return out


def _eval_oof(
    rows: List[Dict[str, Any]],
    ri_arr: np.ndarray,
    y_win: np.ndarray,
    y_hp: np.ndarray,
    scores: np.ndarray,
    tau: float,
) -> Dict[str, Any]:
    best: Dict[int, Tuple[float, float, float]] = {}
    for pi in range(len(scores)):
        ri = int(ri_arr[pi])
        sc = float(scores[pi])
        if sc > tau:
            prev = best.get(ri)
            if prev is None or sc > prev[0]:
                best[ri] = (sc, float(y_win[pi]), float(y_hp[pi]))
    n = len(rows)
    w_all = np.zeros(n)
    h_all = np.zeros(n)
    for ri, (_s, w, h) in best.items():
        w_all[ri] = w
        h_all[ri] = h

    def _summ(mask: np.ndarray) -> Dict[str, Any]:
        m = int(mask.sum())
        if m == 0:
            return {"n": 0}
        mw = float(w_all[mask].mean() * 100.0)
        mh = float(h_all[mask].mean())
        sw = float(w_all[mask].std(ddof=1) / math.sqrt(m) * 100.0) if m > 1 else 0.0
        sh = float(h_all[mask].std(ddof=1) / math.sqrt(m)) if m > 1 else 0.0
        fl = sum(1 for ri in best if bool(mask[ri]))
        return {
            "n": m,
            "flips": fl,
            "win_delta_pp": round(mw, 3),
            "win_t": round(mw / sw, 2) if sw > 1e-9 else 0.0,
            "hp_loss_delta": round(mh, 3),
            "hp_loss_t": round(mh / sh, 2) if sh > 1e-9 else 0.0,
        }

    out = {"all": _summ(np.ones(n, dtype=bool))}
    for rt in ("monster", "elite", "boss"):
        out[rt] = _summ(np.array([rows[i].get("room_type") == rt for i in range(n)]))
    eb = np.array([rows[i].get("room_type") in ("elite", "boss") for i in range(n)])
    out["eb"] = _summ(eb)
    return out


def _fit_bag(
    X_tr: np.ndarray,
    y_tr: np.ndarray,
    params: Dict[str, Any],
    seeds: List[int],
    sample_weight: np.ndarray | None = None,
) -> Tuple[List[lgb.LGBMRegressor], List[Any]]:
    models: List[lgb.LGBMRegressor] = []
    trees: List[Any] = []
    for sd in seeds:
        p = dict(params, random_state=int(sd))
        mdl = lgb.LGBMRegressor(**p)
        if sample_weight is not None:
            mdl.fit(X_tr, y_tr, sample_weight=sample_weight)
        else:
            mdl.fit(X_tr, y_tr)
        models.append(mdl)
        dumped = mdl.booster_.dump_model()
        trees.extend(_compact_lgb_node(t["tree_structure"]) for t in dumped["tree_info"])
    return models, trees


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--labels", nargs="+", required=True)
    ap.add_argument("--label-weights", default="", help="Optional comma-separated sample weights aligned with --labels (e.g. 5.0,1.0)")
    ap.add_argument("--eval-label-idx", type=int, default=-1, help="If >=0, compute GroupKFold OOF metrics only on rows from --labels[idx]")
    ap.add_argument("--catalog", required=True)
    ap.add_argument("--rooms", default="monster,elite,boss")
    ap.add_argument("--m-smooth", type=float, default=30.0)
    ap.add_argument("--hp-obj", choices=("huber", "regression"), default="huber")
    ap.add_argument("--hp-alpha", type=float, default=5.0)
    ap.add_argument("--hp-clip", type=float, default=25.0)
    ap.add_argument("--u-clip", type=float, default=20.0)
    ap.add_argument("--win-hp-weight", type=float, default=20.0)
    ap.add_argument("--twohead-weight", type=float, default=1.0)
    ap.add_argument("--u-blend-weight", type=float, default=0.0)
    ap.add_argument("--n-estimators", type=int, default=220)
    ap.add_argument("--lr", type=float, default=0.04)
    ap.add_argument("--num-leaves", type=int, default=15)
    ap.add_argument("--min-child-samples", type=int, default=80)
    ap.add_argument("--reg-lambda", type=float, default=25.0)
    ap.add_argument("--seeds", default="42")
    ap.add_argument("--tau", type=float, default=0.25)
    ap.add_argument("--eb-only", action="store_true")
    ap.add_argument("--use-obs-v3", action="store_true", help="Append 42 live-observable v3 hand/pile/relic/intent/target features (requires obs_state in labels)")
    ap.add_argument("--top-k", type=int, default=3, help="Runtime Beam top-K candidates to evaluate (stored in artifact)")
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    want_rooms = {x.strip().lower() for x in args.rooms.split(",") if x.strip()}
    seeds = [int(x.strip()) for x in args.seeds.split(",") if x.strip()]
    if args.label_weights.strip():
        label_weights = [float(x.strip()) for x in args.label_weights.split(",") if x.strip()]
        assert len(label_weights) == len(args.labels), "--label-weights count must match --labels count"
    else:
        label_weights = [1.0] * len(args.labels)
    use_weights = any(abs(w - 1.0) > 1e-9 for w in label_weights)
    card_meta = _load_rich_catalog_meta(args.catalog)

    seen_keys = set()
    rows: List[Dict[str, Any]] = []
    row_weights: List[float] = []
    row_src_idx: List[int] = []
    for li, lp in enumerate(args.labels):
        opener = gzip.open if str(lp).endswith(".gz") else open
        lw = float(label_weights[li])
        with opener(lp, "rt", encoding="utf-8") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                r = json.loads(line)
                if str(r.get("room_type") or "").lower() not in want_rooms:
                    continue
                if not _is_clean_row(r):
                    continue
                if args.use_obs_v3 and not isinstance(r.get("obs_state"), dict):
                    continue
                key = (r.get("scenario_id"), r.get("round"), r.get("decision_idx"))
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                rows.append(r)
                row_weights.append(lw)
                row_src_idx.append(li)

    X_list: List[List[float]] = []
    c0_list: List[str] = []
    ck_list: List[str] = []
    yw_list: List[float] = []
    yh_list: List[float] = []
    g_list: List[str] = []
    ri_list: List[int] = []
    pw_list: List[float] = []

    for ri, r in enumerate(rows):
        snap = r.get("turn_snapshot") or {}
        c0 = r["candidates"][0]
        a0 = _cand_attr_from_label(c0, card_meta)
        fl = _scenario_floor(r)
        hp_b = float(r.get("hp_before_turn") or snap.get("hp") or 50.0)
        mhp = float(r.get("max_hp") or snap.get("max_hp") or 80.0)
        for k in range(1, len(r["candidates"])):
            ck = r["candidates"][k]
            pk = r["paired_vs_beam0"][k]
            ak = _cand_attr_from_label(ck, card_meta)
            if ak["cid"] == a0["cid"] and ak["upg"] == a0["upg"]:
                continue
            feats = cr.extract_rich_pair_features_v2(
                a0, ak,
                rank_beam=k,
                character=str(r.get("character") or ""),
                room_type=str(r.get("room_type") or ""),
                act=int(r.get("act") or 1),
                floor=fl,
                round_num=int(r.get("round") or 1),
                hp_before=hp_b,
                max_hp=mhp,
                energy=float(r.get("energy") or 0.0),
                stars=float(r.get("stars") if r.get("stars") is not None else (snap.get("player_stars") or 0.0)),
                turn_snapshot=snap,
            )
            if args.use_obs_v3:
                obs = r.get("obs_state") if isinstance(r.get("obs_state"), dict) else {}
                hand_by_idx = {int(c.get("index", -1)): c for c in (obs.get("hand") or []) if isinstance(c, dict)}
                feats.extend(
                    cr.extract_obs_v3_features(
                        c0, ck,
                        hand_by_idx=hand_by_idx,
                        obs_state=obs,
                        hp_before=hp_b,
                    )
                )
            X_list.append(feats)
            c0_list.append(a0["cid"])
            ck_list.append(ak["cid"])
            yw_list.append(float(pk["win_delta"]))
            yh_list.append(float(pk["hp_loss_delta"]))
            g_list.append(str(r["scenario_id"]))
            ri_list.append(ri)
            pw_list.append(row_weights[ri])

    X_base = np.array(X_list, dtype=np.float32)
    c0_ids = np.array(c0_list)
    ck_ids = np.array(ck_list)
    y_win = np.array(yw_list, dtype=np.float32)
    y_hp = np.array(yh_list, dtype=np.float32)
    w_arr = np.array(pw_list, dtype=np.float32) if use_weights else None
    y_hp_fit = np.clip(y_hp, -args.hp_clip, args.hp_clip) if args.hp_clip > 0 else y_hp
    y_u_fit = np.clip(args.win_hp_weight * y_win - y_hp, -args.u_clip, args.u_clip) if args.u_clip > 0 else (args.win_hp_weight * y_win - y_hp)
    groups = np.array(g_list)
    ri_arr = np.array(ri_list)

    p_win = dict(
        objective="regression", n_estimators=args.n_estimators, learning_rate=args.lr,
        num_leaves=args.num_leaves, min_child_samples=args.min_child_samples,
        subsample=0.8, colsample_bytree=0.7, reg_lambda=args.reg_lambda,
        verbosity=-1, n_jobs=-1,
    )
    p_hp = dict(p_win, objective=args.hp_obj)
    if args.hp_obj == "huber":
        p_hp["alpha"] = float(args.hp_alpha)

    gkf = GroupKFold(n_splits=args.folds)
    oof_w = np.zeros(len(X_base), dtype=np.float64)
    oof_h = np.zeros(len(X_base), dtype=np.float64)
    oof_u = np.zeros(len(X_base), dtype=np.float64)

    for tr_idx, va_idx in gkf.split(X_base, y_u_fit, groups):
        w_tr = w_arr[tr_idx] if w_arr is not None else None
        _, smw, cnw = _fit_sym_te(c0_ids[tr_idx], ck_ids[tr_idx], y_win[tr_idx], args.m_smooth, weights=w_tr)
        tw_tr = _sym_te_loo_matrix(c0_ids[tr_idx], ck_ids[tr_idx], y_win[tr_idx], smw, cnw, args.m_smooth, weights=w_tr)
        tw_va = _sym_te_apply_matrix(c0_ids[va_idx], ck_ids[va_idx], smw, cnw, args.m_smooth)
        mdls_w, _ = _fit_bag(np.hstack([X_base[tr_idx], tw_tr]), y_win[tr_idx], p_win, seeds, sample_weight=w_tr)
        oof_w[va_idx] = np.mean([m.predict(np.hstack([X_base[va_idx], tw_va])) for m in mdls_w], axis=0)

        _, smh, cnh = _fit_sym_te(c0_ids[tr_idx], ck_ids[tr_idx], y_hp_fit[tr_idx], args.m_smooth, weights=w_tr)
        th_tr = _sym_te_loo_matrix(c0_ids[tr_idx], ck_ids[tr_idx], y_hp_fit[tr_idx], smh, cnh, args.m_smooth, weights=w_tr)
        th_va = _sym_te_apply_matrix(c0_ids[va_idx], ck_ids[va_idx], smh, cnh, args.m_smooth)
        mdls_h, _ = _fit_bag(np.hstack([X_base[tr_idx], th_tr]), y_hp_fit[tr_idx], p_hp, seeds, sample_weight=w_tr)
        oof_h[va_idx] = np.mean([m.predict(np.hstack([X_base[va_idx], th_va])) for m in mdls_h], axis=0)

        if args.u_blend_weight != 0.0:
            _, smu, cnu = _fit_sym_te(c0_ids[tr_idx], ck_ids[tr_idx], y_u_fit[tr_idx], args.m_smooth, weights=w_tr)
            tu_tr = _sym_te_loo_matrix(c0_ids[tr_idx], ck_ids[tr_idx], y_u_fit[tr_idx], smu, cnu, args.m_smooth, weights=w_tr)
            tu_va = _sym_te_apply_matrix(c0_ids[va_idx], ck_ids[va_idx], smu, cnu, args.m_smooth)
            mdls_u, _ = _fit_bag(np.hstack([X_base[tr_idx], tu_tr]), y_u_fit[tr_idx], p_win, seeds, sample_weight=w_tr)
            oof_u[va_idx] = np.mean([m.predict(np.hstack([X_base[va_idx], tu_va])) for m in mdls_u], axis=0)

    oof_score = args.twohead_weight * (args.win_hp_weight * oof_w - oof_h) + args.u_blend_weight * oof_u
    if args.eval_label_idx >= 0:
        keep_ri = {i for i, si in enumerate(row_src_idx) if si == args.eval_label_idx}
        ri_remap = {old: new for new, old in enumerate(sorted(keep_ri))}
        sub_rows = [rows[old] for old in sorted(keep_ri)]
        p_mask = np.array([int(r) in keep_ri for r in ri_arr], dtype=bool)
        sub_ri = np.array([ri_remap[int(r)] for r in ri_arr[p_mask]], dtype=np.int64)
        cv = _eval_oof(sub_rows, sub_ri, y_win[p_mask], y_hp[p_mask], oof_score[p_mask], tau=args.tau)
    else:
        cv = _eval_oof(rows, ri_arr, y_win, y_hp, oof_score, tau=args.tau)

    # Fit full models on all clean rows
    sym_te_win, smw, cnw = _fit_sym_te(c0_ids, ck_ids, y_win, args.m_smooth, weights=w_arr)
    tw_full = _sym_te_loo_matrix(c0_ids, ck_ids, y_win, smw, cnw, args.m_smooth, weights=w_arr)
    mdls_w_f, trees_win = _fit_bag(np.hstack([X_base, tw_full]), y_win, p_win, seeds, sample_weight=w_arr)

    sym_te_hp, smh, cnh = _fit_sym_te(c0_ids, ck_ids, y_hp_fit, args.m_smooth, weights=w_arr)
    th_full = _sym_te_loo_matrix(c0_ids, ck_ids, y_hp_fit, smh, cnh, args.m_smooth, weights=w_arr)
    mdls_h_f, trees_hp = _fit_bag(np.hstack([X_base, th_full]), y_hp_fit, p_hp, seeds, sample_weight=w_arr)

    sym_te_u: Dict[str, float] = {}
    trees_u: List[Any] = []
    mdls_u_f: List[lgb.LGBMRegressor] = []
    tu_full: Any = None
    if args.u_blend_weight != 0.0:
        sym_te_u, smu, cnu = _fit_sym_te(c0_ids, ck_ids, y_u_fit, args.m_smooth, weights=w_arr)
        tu_full = _sym_te_loo_matrix(c0_ids, ck_ids, y_u_fit, smu, cnu, args.m_smooth, weights=w_arr)
        mdls_u_f, trees_u = _fit_bag(np.hstack([X_base, tu_full]), y_u_fit, p_win, seeds, sample_weight=w_arr)

    scale = 1.0 / float(len(seeds))
    art = {
        "schema": "crn_pairwise_twohead_gbdt_v1",
        "source_labels": list(args.labels),
        "label_weights": [round(float(w), 4) for w in label_weights],
        "eval_label_idx": int(args.eval_label_idx),
        "rooms": sorted(want_rooms),
        "clean_rows": len(rows),
        "pairs": int(len(X_base)),
        "feature_names": (cr.build_rich_feature_names_v3(include_te=True) if args.use_obs_v3 else cr.build_rich_feature_names_v2(include_te=True)),
        "use_sym_te": True,
        "use_obs_v3": bool(args.use_obs_v3),
        "top_k": int(args.top_k),
        "m_smooth": float(args.m_smooth),
        "seeds": seeds,
        "hp_obj": args.hp_obj,
        "hp_alpha": float(args.hp_alpha) if args.hp_obj == "huber" else None,
        "hp_clip": float(args.hp_clip),
        "u_clip": float(args.u_clip),
        "win_hp_weight": float(args.win_hp_weight),
        "twohead_weight": float(args.twohead_weight),
        "u_blend_weight": float(args.u_blend_weight),
        "win_scale": scale,
        "hp_scale": scale,
        "u_scale": scale if trees_u else 0.0,
        "tau": float(args.tau),
        "eb_only": bool(args.eb_only),
        "sym_te_win": sym_te_win,
        "sym_te_hp": sym_te_hp,
        "sym_te_u": sym_te_u,
        "trees_win": trees_win,
        "trees_hp": trees_hp,
        "trees_u": trees_u,
        "group_cv": cv,
    }

    # Verify exact pure-stdlib JSON parity on 100 sample rows (using apply-table TE, matching live serving)
    rt_mdl = cr.CrnPairwiseTwoHeadGbdtReranker(art)
    n_chk = min(100, len(X_base))
    tw_chk = np.array([[sym_te_win.get(str(c0_ids[i]), 0.0), sym_te_win.get(str(ck_ids[i]), 0.0), sym_te_win.get(str(ck_ids[i]), 0.0) - sym_te_win.get(str(c0_ids[i]), 0.0)] for i in range(n_chk)], dtype=np.float32)
    th_chk = np.array([[sym_te_hp.get(str(c0_ids[i]), 0.0), sym_te_hp.get(str(ck_ids[i]), 0.0), sym_te_hp.get(str(ck_ids[i]), 0.0) - sym_te_hp.get(str(c0_ids[i]), 0.0)] for i in range(n_chk)], dtype=np.float32)
    ref_w = np.mean([m.predict(np.hstack([X_base[:n_chk], tw_chk])) for m in mdls_w_f], axis=0)
    ref_h = np.mean([m.predict(np.hstack([X_base[:n_chk], th_chk])) for m in mdls_h_f], axis=0)
    if mdls_u_f:
        tu_chk = np.array([[sym_te_u.get(str(c0_ids[i]), 0.0), sym_te_u.get(str(ck_ids[i]), 0.0), sym_te_u.get(str(ck_ids[i]), 0.0) - sym_te_u.get(str(c0_ids[i]), 0.0)] for i in range(n_chk)], dtype=np.float32)
        ref_u = np.mean([m.predict(np.hstack([X_base[:n_chk], tu_chk])) for m in mdls_u_f], axis=0)
    else:
        ref_u = np.zeros(n_chk)
    ref_s = args.twohead_weight * (args.win_hp_weight * ref_w - ref_h) + args.u_blend_weight * ref_u
    max_diff = max(abs(float(ref_s[i]) - rt_mdl.predict_score(X_base[i].tolist(), str(c0_ids[i]), str(ck_ids[i]))) for i in range(n_chk))
    art["parity_max_diff"] = round(float(max_diff), 8)
    assert max_diff < 1e-4, f"Two-head JSON parity drift: {max_diff}"

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fp:
        json.dump(art, fp, separators=(",", ":"))
    size_kb = os.path.getsize(args.out) / 1024.0
    print(json.dumps({
        "out": args.out,
        "size_kb": round(size_kb, 1),
        "trees": {"win": len(trees_win), "hp": len(trees_hp), "u": len(trees_u)},
        "parity_max_diff": art["parity_max_diff"],
        "group_cv": cv,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

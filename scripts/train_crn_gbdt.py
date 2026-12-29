#!/usr/bin/env python3
"""Train a pure-JSON pairwise GBDT CRN reranker (`crn_pairwise_gbdt_v1`).

Run via `uv run --with numpy --with lightgbm --with scikit-learn python3 scripts/train_crn_gbdt.py ...`.
Outputs a compact pure-JSON tree ensemble with zero external runtime dependencies.
Uses the exact same `extract_rich_pair_features` / `extract_card_flags` helpers as live inference
in `sts2_auto/core/crn_reranker.py` to guarantee zero train/serve skew.
"""

from __future__ import annotations

import argparse
import collections
import json
import math
import os
import sys
from typing import Any, Dict, List, Tuple

import lightgbm as lgb
import numpy as np
from sklearn.model_selection import GroupKFold

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from sts2_auto.core import crn_reranker as cr  # noqa: E402


def _load_rich_catalog_meta(catalog_path: str) -> Dict[Tuple[str, bool], Dict[str, Any]]:
    with open(catalog_path, "r", encoding="utf-8") as fp:
        cat = json.load(fp)
    meta: Dict[Tuple[str, bool], Dict[str, Any]] = {}
    for c in cat.get("cards") or []:
        cid = cr._norm_cid(c.get("id"))
        base = c.get("base") or {}
        upgr = c.get("upgraded") or base
        for is_upg, d in ((False, base), (True, upgr)):
            fl = cr.extract_card_flags(str(d.get("description") or ""), d.get("keywords") or ())
            meta[(cid, is_upg)] = {
                "cost": cr._parse_cost(d.get("cost"), 1.0),
                **fl,
            }
    return meta


def _cand_attr_from_label(c: Dict[str, Any], card_meta: Dict[Tuple[str, bool], Dict[str, Any]]) -> Dict[str, Any]:
    cid = cr._norm_cid(c.get("card_id"))
    upg = bool(c.get("upgraded"))
    cm = card_meta.get((cid, upg)) or {}
    ct = str(c.get("card_type") or "")
    return {
        "cid": cid,
        "beam_score": float(c.get("beam_score") or 0.0),
        "est_unblk": float(c.get("est_unblk") or 0.0),
        "is_atk": 1.0 if ct == "Attack" else 0.0,
        "is_skl": 1.0 if ct == "Skill" else 0.0,
        "is_pow": 1.0 if ct == "Power" else 0.0,
        "is_defend": 1.0 if cid.startswith("DEFEND_") else 0.0,
        "is_strike": 1.0 if cid.startswith("STRIKE_") else 0.0,
        "cost": cr._parse_cost(c.get("cost"), float(cm.get("cost", 1.0))),
        "upg": 1.0 if upg else 0.0,
        "trace_len": float(len(c.get("trace") or ())),
        **{fl: float(cm.get(fl, 0.0)) for fl in cr.RICH_FLAGS},
    }


def _is_clean_row(r: Dict[str, Any]) -> bool:
    cands = r.get("candidates") or []
    pv = r.get("paired_vs_beam0") or []
    if len(cands) < 2 or len(pv) < len(cands):
        return False
    return not any(
        int(c.get("errors") or 0) > 0 or int(c.get("truncated") or 0) > 0 or int(c.get("aborted") or 0) > 0
        for c in cands
    )


def _compact_lgb_node(node: Dict[str, Any]) -> Any:
    if "leaf_value" in node:
        return round(float(node["leaf_value"]), 7)
    return [
        int(node["split_feature"]),
        float(node["threshold"]),
        _compact_lgb_node(node["left_child"]),
        _compact_lgb_node(node["right_child"]),
    ]


def _fit_te_tables(
    c0_ids: np.ndarray,
    ck_ids: np.ndarray,
    y_vals: np.ndarray,
    m_smooth: float,
) -> Tuple[float, Dict[str, float], Dict[str, float], Dict[str, float], Dict[str, int], Dict[str, float], Dict[str, int]]:
    gmean = float(y_vals.mean()) if len(y_vals) else 0.0
    s0: Dict[str, float] = collections.defaultdict(float)
    n0: Dict[str, int] = collections.defaultdict(int)
    sk: Dict[str, float] = collections.defaultdict(float)
    nk: Dict[str, int] = collections.defaultdict(int)
    for c0, ck, yv in zip(c0_ids, ck_ids, y_vals):
        yv_f = float(yv)
        s0[str(c0)] += yv_f
        n0[str(c0)] += 1
        sk[str(ck)] += yv_f
        nk[str(ck)] += 1
    te_c0 = {k: round((s0[k] + m_smooth * gmean) / (n0[k] + m_smooth), 6) for k in s0}
    te_ck = {k: round((sk[k] + m_smooth * gmean) / (nk[k] + m_smooth), 6) for k in sk}
    return gmean, te_c0, te_ck, s0, n0, sk, nk


def _eval_oof(
    rows: List[Dict[str, Any]],
    row_idx_of_pair: np.ndarray,
    y_win: np.ndarray,
    y_hp: np.ndarray,
    oof_pred: np.ndarray,
    tau: float,
) -> Dict[str, Any]:
    best_by_row: Dict[int, Tuple[float, float, float]] = {}
    for pi in range(len(oof_pred)):
        ri = int(row_idx_of_pair[pi])
        pr = float(oof_pred[pi])
        if pr > tau:
            prev = best_by_row.get(ri)
            if prev is None or pr > prev[0]:
                best_by_row[ri] = (pr, float(y_win[pi]), float(y_hp[pi]))
    n_rows = len(rows)
    w_all = np.zeros(n_rows)
    h_all = np.zeros(n_rows)
    for ri, (_pr, w, h) in best_by_row.items():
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
        fl = sum(1 for ri in best_by_row if bool(mask[ri]))
        return {
            "n": m,
            "flips": fl,
            "win_delta_pp": round(mw, 3),
            "win_t": round(mw / sw, 2) if sw > 1e-9 else 0.0,
            "hp_loss_delta": round(mh, 3),
            "hp_loss_t": round(mh / sh, 2) if sh > 1e-9 else 0.0,
        }

    out = {"all": _summ(np.ones(n_rows, dtype=bool))}
    for rt in ("monster", "elite", "boss"):
        out[rt] = _summ(np.array([rows[i].get("room_type") == rt for i in range(n_rows)]))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--labels", nargs="+", required=True)
    ap.add_argument("--catalog", required=True)
    ap.add_argument("--rooms", default="monster,elite,boss", help="Comma-separated room_types to train on")
    ap.add_argument("--use-te", action="store_true")
    ap.add_argument("--m-smooth", type=float, default=25.0)
    ap.add_argument("--win-hp-weight", type=float, default=20.0)
    ap.add_argument("--clip-y", type=float, default=12.0)
    ap.add_argument("--n-estimators", type=int, default=220)
    ap.add_argument("--lr", type=float, default=0.04)
    ap.add_argument("--num-leaves", type=int, default=15)
    ap.add_argument("--min-child-samples", type=int, default=80)
    ap.add_argument("--reg-lambda", type=float, default=25.0)
    ap.add_argument("--tau", type=float, default=0.25)
    ap.add_argument("--eb-only", action="store_true", help="Restrict reranker activation to elite/boss rooms in artifact metadata")
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    want_rooms = {x.strip().lower() for x in args.rooms.split(",") if x.strip()}
    card_meta = _load_rich_catalog_meta(args.catalog)

    seen_keys = set()
    rows: List[Dict[str, Any]] = []
    for lp in args.labels:
        with open(lp, "r", encoding="utf-8") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                r = json.loads(line)
                if str(r.get("room_type") or "").lower() not in want_rooms:
                    continue
                if not _is_clean_row(r):
                    continue
                key = (r.get("scenario_id"), r.get("round"), r.get("decision_idx"))
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                rows.append(r)

    X_list: List[List[float]] = []
    c0_list: List[str] = []
    ck_list: List[str] = []
    y_win_list: List[float] = []
    y_hp_list: List[float] = []
    groups_list: List[str] = []
    ri_list: List[int] = []

    for ri, r in enumerate(rows):
        snap = r.get("turn_snapshot") or {}
        c0 = r["candidates"][0]
        a0 = _cand_attr_from_label(c0, card_meta)
        for k in range(1, len(r["candidates"])):
            ck = r["candidates"][k]
            pk = r["paired_vs_beam0"][k]
            ak = _cand_attr_from_label(ck, card_meta)
            if ak["cid"] == a0["cid"] and ak["upg"] == a0["upg"]:
                continue
            feats = cr.extract_rich_pair_features(
                a0, ak,
                rank_beam=k,
                character=str(r.get("character") or ""),
                room_type=str(r.get("room_type") or ""),
                act=int(r.get("act") or 1),
                round_num=int(r.get("round") or 1),
                hp_before=float(r.get("hp_before_turn") or snap.get("hp") or 50.0),
                max_hp=float(r.get("max_hp") or snap.get("max_hp") or 80.0),
                energy=float(r.get("energy") or 0.0),
                stars=float(r.get("stars") if r.get("stars") is not None else (snap.get("player_stars") or 0.0)),
                turn_snapshot=snap,
            )
            X_list.append(feats)
            c0_list.append(a0["cid"])
            ck_list.append(ak["cid"])
            y_win_list.append(float(pk["win_delta"]))
            y_hp_list.append(float(pk["hp_loss_delta"]))
            groups_list.append(str(r["scenario_id"]))
            ri_list.append(ri)

    X_base = np.array(X_list, dtype=np.float32)
    c0_ids = np.array(c0_list)
    ck_ids = np.array(ck_list)
    y_win = np.array(y_win_list, dtype=np.float32)
    y_hp = np.array(y_hp_list, dtype=np.float32)
    y_u = args.win_hp_weight * y_win - y_hp
    y_fit = np.clip(y_u, -args.clip_y, args.clip_y) if args.clip_y > 0 else y_u
    groups = np.array(groups_list)
    ri_arr = np.array(ri_list)

    lgb_params = dict(
        n_estimators=args.n_estimators,
        learning_rate=args.lr,
        num_leaves=args.num_leaves,
        min_child_samples=args.min_child_samples,
        subsample=0.8,
        colsample_bytree=0.7,
        reg_lambda=args.reg_lambda,
        random_state=args.seed,
        verbosity=-1,
        n_jobs=-1,
    )

    gkf = GroupKFold(n_splits=args.folds)
    oof_pred = np.zeros(len(X_base), dtype=np.float64)
    for tr_idx, va_idx in gkf.split(X_base, y_fit, groups):
        if args.use_te:
            gm, _tc0, _tck, s0, n0, sk, nk = _fit_te_tables(c0_ids[tr_idx], ck_ids[tr_idx], y_fit[tr_idx], args.m_smooth)
            te_tr = np.zeros((len(tr_idx), 3), dtype=np.float32)
            for li, gi in enumerate(tr_idx):
                c0s, cks, yv = str(c0_ids[gi]), str(ck_ids[gi]), float(y_fit[gi])
                t0 = (s0[c0s] - yv + args.m_smooth * gm) / (n0[c0s] - 1 + args.m_smooth)
                tk = (sk[cks] - yv + args.m_smooth * gm) / (nk[cks] - 1 + args.m_smooth)
                te_tr[li] = (t0, tk, tk - t0)
            te_va = np.zeros((len(va_idx), 3), dtype=np.float32)
            for li, gi in enumerate(va_idx):
                c0s, cks = str(c0_ids[gi]), str(ck_ids[gi])
                t0 = (s0[c0s] + args.m_smooth * gm) / (n0[c0s] + args.m_smooth)
                tk = (sk[cks] + args.m_smooth * gm) / (nk[cks] + args.m_smooth)
                te_va[li] = (t0, tk, tk - t0)
            X_tr_f = np.hstack([X_base[tr_idx], te_tr])
            X_va_f = np.hstack([X_base[va_idx], te_va])
        else:
            X_tr_f, X_va_f = X_base[tr_idx], X_base[va_idx]
        mdl = lgb.LGBMRegressor(**lgb_params)
        mdl.fit(X_tr_f, y_fit[tr_idx])
        oof_pred[va_idx] = mdl.predict(X_va_f)

    cv = _eval_oof(rows, ri_arr, y_win, y_hp, oof_pred, tau=args.tau)

    # Fit final full model (leave-one-out TE on full train if enabled)
    te_global = 0.0
    te_c0: Dict[str, float] = {}
    te_ck: Dict[str, float] = {}
    if args.use_te:
        te_global, te_c0, te_ck, s0, n0, sk, nk = _fit_te_tables(c0_ids, ck_ids, y_fit, args.m_smooth)
        te_full = np.zeros((len(X_base), 3), dtype=np.float32)
        for i in range(len(X_base)):
            c0s, cks, yv = str(c0_ids[i]), str(ck_ids[i]), float(y_fit[i])
            t0 = (s0[c0s] - yv + args.m_smooth * te_global) / (n0[c0s] - 1 + args.m_smooth)
            tk = (sk[cks] - yv + args.m_smooth * te_global) / (nk[cks] - 1 + args.m_smooth)
            te_full[i] = (t0, tk, tk - t0)
        X_full = np.hstack([X_base, te_full])
    else:
        X_full = X_base

    final_mdl = lgb.LGBMRegressor(**lgb_params)
    final_mdl.fit(X_full, y_fit)
    dumped = final_mdl.booster_.dump_model()
    trees = [_compact_lgb_node(t["tree_structure"]) for t in dumped["tree_info"]]

    # Verify exact pure-stdlib JSON parity on 100 sample rows
    feat_names = cr.build_rich_feature_names(include_te=args.use_te)
    art = {
        "schema": "crn_pairwise_gbdt_v1",
        "source_labels": list(args.labels),
        "rooms": sorted(want_rooms),
        "clean_rows": len(rows),
        "pairs": int(len(X_base)),
        "feature_names": feat_names,
        "use_te": bool(args.use_te),
        "m_smooth": float(args.m_smooth),
        "te_global": round(te_global, 6),
        "te_c0": te_c0,
        "te_ck": te_ck,
        "win_hp_weight": float(args.win_hp_weight),
        "clip_y": float(args.clip_y),
        "tau": float(args.tau),
        "eb_only": bool(args.eb_only),
        "base_score": 0.0,
        "trees": trees,
        "group_cv": cv,
    }
    rt_mdl = cr.CrnPairwiseGbdtReranker(art)
    ref_preds = final_mdl.predict(X_full[:100])
    max_diff = max(abs(float(ref_preds[i]) - rt_mdl.predict_features(X_full[i].tolist())) for i in range(min(100, len(X_full))))
    art["parity_max_diff"] = round(float(max_diff), 8)
    assert max_diff < 1e-4, f"JSON parity drift: {max_diff}"

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fp:
        json.dump(art, fp, separators=(",", ":"))
    size_kb = os.path.getsize(args.out) / 1024.0
    print(json.dumps({"out": args.out, "size_kb": round(size_kb, 1), "trees": len(trees), "parity_max_diff": art["parity_max_diff"], "group_cv": cv}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

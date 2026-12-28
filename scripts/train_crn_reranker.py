#!/usr/bin/env python3
"""Train and GroupKFold-evaluate a lightweight pure-stdlib pairwise CRN reranker.

Consumes de-censored CRN labels produced by `scripts/fork_exit.py` (`labels_*.jsonl`),
drops rows with any `truncated`, `error`, or `aborted` rollout, and runs strict
5-fold GroupKFold grouped by `scenario_id` (no turn leakage across folds).

Outputs a compact JSON artifact (weights, feature names, CV metrics, and an
automatic residual-signal gate flag) without pulling in numpy/scikit-learn.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
from typing import Any, Dict, List, Sequence, Set, Tuple

FEAT_NAMES_MIN: Tuple[str, ...] = (
    "bias",
    "beam_rel",
    "unblk_diff",
    "d_pow",
    "d_defend",
    "d_strike",
    "d_pow_x_hp",
    "d_def_x_r1",
)

FEAT_NAMES_FULL: Tuple[str, ...] = (
    "bias",
    "beam_rel",
    "unblk_diff",
    "unblk_diff_lowhp",
    "rank_frac",
    "d_atk",
    "d_pow",
    "d_defend",
    "d_strike",
    "d_cost",
    "d_upg",
    "d_draw",
    "d_egen",
    "d_sgen",
    "d_vuln",
    "d_weak",
    "d_str",
    "d_blk",
    "d_exh",
    "d_aoe",
    "d_pow_x_hp",
    "d_pow_x_boss",
    "d_def_x_act",
    "d_def_x_r1",
    "d_strk_x_act",
)


def load_catalog_meta(catalog_path: str) -> Dict[Tuple[str, bool], Dict[str, float]]:
    if not catalog_path or not os.path.exists(catalog_path):
        return {}
    with open(catalog_path, encoding="utf-8") as f:
        cat = json.load(f)
    meta: Dict[Tuple[str, bool], Dict[str, float]] = {}
    for c in cat.get("cards") or []:
        cid = str(c.get("id") or "")
        base = c.get("base") or {}
        upgr = c.get("upgraded") or base
        for is_upg, d in ((False, base), (True, upgr)):
            desc = str(d.get("description") or "").lower()
            kws = {
                str(k.get("name") or "").lower()
                for k in (d.get("keywords") or [])
                if isinstance(k, dict)
            }
            raw_cost = str(d.get("cost", ""))
            cost_f = 0.0 if raw_cost.upper() == "X" else (float(raw_cost) if raw_cost.isdigit() else 1.0)
            meta[(cid, is_upg)] = {
                "cost": cost_f,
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
    return meta


def is_clean_label_row(row: Dict[str, Any]) -> bool:
    cands = row.get("candidates") or []
    if len(cands) < 2:
        return False
    for c in cands:
        n = int(c.get("n") or 0)
        wins = int(c.get("wins") or 0)
        wiped = int(c.get("wiped") or 0)
        aborted = int(c.get("aborted") or 0)
        truncated = int(c.get("truncated") or (n - wins - wiped - aborted))
        errors = int(c.get("errors") or 0)
        if n <= 0 or errors > 0 or aborted > 0 or truncated > 0 or (wins + wiped != n):
            return False
    return True


def _cand_attrs(c: Dict[str, Any], card_meta: Dict[Tuple[str, bool], Dict[str, float]]) -> Dict[str, float]:
    cid = str(c.get("card_id") or "")
    upg = bool(c.get("upgraded"))
    m = card_meta.get((cid, upg)) or card_meta.get((cid, False)) or {}
    ct = str(c.get("card_type") or "")
    raw_cost = c.get("cost")
    cost_f = float(raw_cost) if isinstance(raw_cost, (int, float)) else float(m.get("cost", 1.0))
    return {
        "beam_score": float(c.get("beam_score") or 0.0),
        "est_unblk": float(c.get("est_unblk") or 0.0),
        "is_atk": 1.0 if ct == "Attack" else 0.0,
        "is_pow": 1.0 if ct == "Power" else 0.0,
        "is_defend": 1.0 if cid.startswith("DEFEND_") else 0.0,
        "is_strike": 1.0 if cid.startswith("STRIKE_") else 0.0,
        "cost": max(0.0, min(4.0, cost_f)),
        "upg": 1.0 if upg else 0.0,
        "is_draw": float(m.get("is_draw", 0.0)),
        "is_egen": float(m.get("is_egen", 0.0)),
        "is_sgen": float(m.get("is_sgen", 0.0)),
        "is_vuln": float(m.get("is_vuln", 0.0)),
        "is_weak": float(m.get("is_weak", 0.0)),
        "is_str": float(m.get("is_str", 0.0)),
        "is_blk": float(m.get("is_blk", 0.0)),
        "is_exh": float(m.get("is_exh", 0.0)),
        "is_aoe": float(m.get("is_aoe", 0.0)),
    }


def extract_pair_features(
    row: Dict[str, Any],
    c0: Dict[str, Any],
    ck: Dict[str, Any],
    card_meta: Dict[Tuple[str, bool], Dict[str, float]],
    feat_names: Sequence[str],
) -> List[float]:
    a0 = _cand_attrs(c0, card_meta)
    ak = _cand_attrs(ck, card_meta)
    ts = row.get("turn_snapshot") or {}
    hp_pct = max(0.05, min(1.0, float(row.get("hp_before_turn") or 1.0) / max(1.0, float(row.get("max_hp") or 1.0))))
    rem_hp = sum(max(0.0, float(e.get("hp") or 0.0)) for e in (ts.get("enemies") or []) if not e.get("is_minion"))
    rem_hp_s = min(2.5, rem_hp / 200.0)
    is_boss = 1.0 if row.get("room_type") == "boss" else 0.0
    act_s = float(row.get("act") or 1.0) / 3.0
    is_r1 = 1.0 if int(row.get("round") or 1) == 1 else 0.0
    d_unb = max(-3.0, min(3.0, (ak["est_unblk"] - a0["est_unblk"]) / 10.0))
    d_pow = ak["is_pow"] - a0["is_pow"]
    d_def = ak["is_defend"] - a0["is_defend"]
    d_strk = ak["is_strike"] - a0["is_strike"]
    vals = {
        "bias": 1.0,
        "beam_rel": max(-5.0, min(0.0, (ak["beam_score"] - a0["beam_score"]) / 100.0)),
        "unblk_diff": d_unb,
        "unblk_diff_lowhp": d_unb * (1.0 - hp_pct),
        "rank_frac": float(ck.get("rank_beam") or 0) / 2.0,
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
    return [vals[n] for n in feat_names]


def _solve_linear(A: List[List[float]], b: List[float]) -> List[float]:
    n = len(b)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        M[col], M[piv] = M[piv], M[col]
        d = M[col][col]
        if abs(d) < 1e-12:
            continue
        inv = 1.0 / d
        for j in range(col, n + 1):
            M[col][j] *= inv
        for r in range(n):
            if r != col:
                f = M[r][col]
                if f != 0.0:
                    for j in range(col, n + 1):
                        M[r][j] -= f * M[col][j]
    return [M[i][n] for i in range(n)]


def fit_ridge(X: Sequence[Sequence[float]], y: Sequence[float], lam: float) -> List[float]:
    if not X:
        return []
    p = len(X[0])
    A = [[0.0] * p for _ in range(p)]
    b = [0.0] * p
    for xi, yi in zip(X, y):
        for j in range(p):
            b[j] += xi[j] * yi
            xj = xi[j]
            for k in range(p):
                A[j][k] += xj * xi[k]
    for j in range(1, p):
        A[j][j] += lam
    return _solve_linear(A, b)


def _dot(w: Sequence[float], x: Sequence[float]) -> float:
    return sum(a * b for a, b in zip(w, x))


def _paired_stats(xs: Sequence[float]) -> Tuple[float, float, float]:
    n = len(xs)
    if n == 0:
        return 0.0, 0.0, 0.0
    mean = sum(xs) / float(n)
    if n < 2:
        return mean, 0.0, 0.0
    var = sum((x - mean) ** 2 for x in xs) / float(n - 1)
    se = math.sqrt(var / float(n))
    t = mean / se if se > 1e-12 else 0.0
    return mean, se, t


def build_group_folds(rows: Sequence[Dict[str, Any]], n_folds: int = 5, seed: int = 42) -> Dict[str, int]:
    scens = sorted({str(r.get("scenario_id") or "") for r in rows})
    rng = random.Random(seed)
    rng.shuffle(scens)
    return {s: i % n_folds for i, s in enumerate(scens)}


def evaluate_group_cv(
    rows: Sequence[Dict[str, Any]],
    card_meta: Dict[Tuple[str, bool], Dict[str, float]],
    feat_names: Sequence[str],
    lam: float,
    tau: float = 0.0,
    win_hp_weight: float = 25.0,
    clip_y: float = 30.0,
    n_folds: int = 5,
    seed: int = 42,
    exclude_cards: Set[str] | None = None,
) -> Dict[str, Any]:
    filtered: List[Dict[str, Any]] = []
    excl = exclude_cards or set()
    for r in rows:
        if excl and r.get("flipped_from_beam0"):
            c0_id = str(r["candidates"][0].get("card_id") or "")
            ch_id = str(r["candidates"][int(r.get("chosen_idx") or 0)].get("card_id") or "")
            if c0_id in excl or ch_id in excl:
                continue
        filtered.append(r)

    folds = build_group_folds(filtered, n_folds=n_folds, seed=seed)
    w_deltas: List[float] = []
    hp_deltas: List[float] = []
    flips = 0
    for f in range(n_folds):
        X_tr: List[List[float]] = []
        y_tr: List[float] = []
        for r in filtered:
            if folds[str(r.get("scenario_id") or "")] == f:
                continue
            c0 = r["candidates"][0]
            for k in range(1, len(r["candidates"])):
                pk = r["paired_vs_beam0"][k]
                yu = win_hp_weight * float(pk["win_delta"]) - float(pk["hp_loss_delta"])
                if clip_y > 0:
                    yu = max(-clip_y, min(clip_y, yu))
                X_tr.append(extract_pair_features(r, c0, r["candidates"][k], card_meta, feat_names))
                y_tr.append(yu)
        w = fit_ridge(X_tr, y_tr, lam=lam)
        for r in filtered:
            if folds[str(r.get("scenario_id") or "")] != f:
                continue
            c0 = r["candidates"][0]
            best_k, best_p = 0, tau
            for k in range(1, len(r["candidates"])):
                pr = _dot(w, extract_pair_features(r, c0, r["candidates"][k], card_meta, feat_names))
                if pr > best_p:
                    best_p, best_k = pr, k
            pk = r["paired_vs_beam0"][best_k]
            w_deltas.append(float(pk["win_delta"]))
            hp_deltas.append(float(pk["hp_loss_delta"]))
            if best_k != 0:
                flips += 1

    mw, sew, tw = _paired_stats(w_deltas)
    mh, seh, th = _paired_stats(hp_deltas)
    return {
        "n_rows": len(filtered),
        "n_scenarios": len(folds),
        "flips": flips,
        "lam": lam,
        "tau": tau,
        "win_delta_pp": round(mw * 100.0, 3),
        "win_se_pp": round(sew * 100.0, 3),
        "win_t": round(tw, 3),
        "hp_loss_delta": round(mh, 3),
        "hp_loss_se": round(seh, 3),
        "hp_loss_t": round(th, 3),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Train a pure-stdlib pairwise CRN reranker with GroupKFold CV.")
    ap.add_argument("--labels", nargs="+", required=True, help="One or more labels_*.jsonl paths from fork_exit.py.")
    ap.add_argument("--catalog", default=".local/catalog_v0.115.0.json")
    ap.add_argument("--features", choices=["min8", "full25"], default="min8")
    ap.add_argument("--lam", type=float, default=200.0)
    ap.add_argument("--tau", type=float, default=0.5)
    ap.add_argument("--win-hp-weight", type=float, default=25.0)
    ap.add_argument("--clip-y", type=float, default=30.0)
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    raw_rows: List[Dict[str, Any]] = []
    for p in args.labels:
        with open(p, encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    raw_rows.append(json.loads(line))
    clean_rows = [r for r in raw_rows if is_clean_label_row(r)]
    dropped = len(raw_rows) - len(clean_rows)
    card_meta = load_catalog_meta(args.catalog)
    feat_names = FEAT_NAMES_MIN if args.features == "min8" else FEAT_NAMES_FULL

    cv = evaluate_group_cv(
        clean_rows,
        card_meta,
        feat_names,
        lam=args.lam,
        tau=args.tau,
        win_hp_weight=args.win_hp_weight,
        clip_y=args.clip_y,
        n_folds=args.folds,
        seed=args.seed,
    )

    X_all: List[List[float]] = []
    y_all: List[float] = []
    for r in clean_rows:
        c0 = r["candidates"][0]
        for k in range(1, len(r["candidates"])):
            pk = r["paired_vs_beam0"][k]
            yu = args.win_hp_weight * float(pk["win_delta"]) - float(pk["hp_loss_delta"])
            if args.clip_y > 0:
                yu = max(-args.clip_y, min(args.clip_y, yu))
            X_all.append(extract_pair_features(r, c0, r["candidates"][k], card_meta, feat_names))
            y_all.append(yu)
    weights = fit_ridge(X_all, y_all, lam=args.lam)

    passes_gate = bool(cv["win_delta_pp"] >= 0.0 and (cv["win_t"] >= 2.0 or cv["hp_loss_t"] <= -2.0))
    artifact = {
        "schema": "crn_pairwise_ridge_v1",
        "source_labels": list(args.labels),
        "raw_rows": len(raw_rows),
        "clean_rows": len(clean_rows),
        "dropped_dirty_rows": dropped,
        "feature_set": args.features,
        "feature_names": list(feat_names),
        "lam": args.lam,
        "tau": args.tau,
        "win_hp_weight": args.win_hp_weight,
        "clip_y": args.clip_y,
        "weights": {n: round(w, 6) for n, w in zip(feat_names, weights)},
        "group_cv": cv,
        "passes_offline_gate": passes_gate,
    }
    print(json.dumps(artifact, indent=2, ensure_ascii=False))
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(artifact, f, indent=2, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

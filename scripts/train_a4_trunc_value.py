#!/usr/bin/env python3
"""Train & validate A4 rollout-truncation value model `V_theta(s_{t+k})`.

Consumes `*.turn_starts.jsonl{.gz}` exported by `scripts/fork_exit.py` (`fight_turn_starts`
records) and reuses `combat_value.encode_turn_state_features` (67 dims + 6 char one-hot = 73 dims)
so offline validation and future rollout-truncation scoring stay zero-skew.

Exports a compact pure-JSON dual-head LightGBM bundle:
  - `died` (log-odds classifier, sigmoid -> P(die | s_{t+k}))
  - `rem_hp_loss` (Huber/L2 regressor -> E[rem_hp_loss | s_{t+k}])
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import sys
from typing import Any, Dict, List, Tuple

import lightgbm as lgb
import numpy as np
from sklearn.metrics import brier_score_loss, log_loss, roc_auc_score
from sklearn.model_selection import GroupKFold

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from scripts.train_crn_gbdt import _compact_lgb_node  # noqa: E402
from sts2_auto.core import combat_value as cv  # noqa: E402

CHARS: Tuple[str, ...] = ("IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER", "FOOL")
FEATURE_NAMES: List[str] = list(cv.COMBAT_VALUE_FEATURE_NAMES) + [f"char_{c.lower()}" for c in CHARS]


def _open_text(path: str):
    return gzip.open(path, "rt", encoding="utf-8") if str(path).endswith(".gz") else open(path, "r", encoding="utf-8")


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        z = math.exp(-min(x, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -60.0))
    return z / (1.0 + z)


def _eval_compact_tree(node: Any, feats: List[float]) -> float:
    cur = node
    while isinstance(cur, list):
        cur = cur[2] if feats[cur[0]] <= cur[1] else cur[3]
    return float(cur)


def _snap_to_vec(snap: Dict[str, Any], character: str) -> List[float]:
    fdict = cv.encode_turn_state_features(
        act=int(snap.get("act") or 1),
        floor=int(snap.get("floor") or 1),
        ascension=int(snap.get("ascension") or 10),
        round_num=int(snap.get("round_num") or 1),
        room_type=str(snap.get("room_type") or "elite"),
        encounter_id=str(snap.get("encounter_id") or ""),
        hp=int(snap.get("hp") or 0),
        max_hp=int(snap.get("max_hp") or 70),
        potions_count=int(snap.get("potions_count") or 0),
        player_powers=snap.get("player_powers") or {},
        next_turn_block=float(snap.get("next_turn_block") or 0.0),
        next_turn_energy_bonus=float(snap.get("next_turn_energy_bonus") or 0.0),
        next_turn_draw_bonus=float(snap.get("next_turn_draw_bonus") or 0.0),
        player_stars=float(snap.get("player_stars") or 0.0),
        orb_count=float(snap.get("orb_count") or 0.0),
        orb_frost_count=float(snap.get("orb_frost_count") or 0.0),
        orb_dark_max_evoke=float(snap.get("orb_dark_max_evoke") or 0.0),
        osty_hp=float(snap.get("osty_hp") or 0.0),
        enemies=snap.get("enemies") or [],
        deck_summary=snap.get("deck_summary") or {},
    )
    vec = cv.turn_features_to_vector(fdict)
    cu = str(character or "").upper()
    vec.extend(1.0 if cu == c else 0.0 for c in CHARS)
    return vec


def _metrics(y_d: np.ndarray, p_d: np.ndarray, y_h: np.ndarray, p_h: np.ndarray, mask: np.ndarray) -> Dict[str, Any]:
    yd = y_d[mask]
    pd = np.clip(p_d[mask], 1e-6, 1.0 - 1e-6)
    yh = y_h[mask]
    ph = p_h[mask]
    n = int(mask.sum())
    if n == 0:
        return {"n": 0}
    auroc = float(roc_auc_score(yd, pd)) if len(np.unique(yd)) > 1 else 0.0
    mae = float(np.abs(yh - ph).mean())
    rmse = float(np.sqrt(((yh - ph) ** 2).mean()))
    var = float(((yh - yh.mean()) ** 2).mean())
    r2 = float(1.0 - ((yh - ph) ** 2).mean() / max(1e-9, var))
    corr = float(np.corrcoef(yh, ph)[0, 1]) if (yh.std() > 1e-9 and ph.std() > 1e-9) else 0.0
    return {
        "n": n,
        "died_rate": round(float(yd.mean()), 4),
        "auroc": round(auroc, 4),
        "brier": round(float(brier_score_loss(yd, pd)), 4),
        "logloss": round(float(log_loss(yd, pd)), 4),
        "mae": round(mae, 3),
        "rmse": round(rmse, 3),
        "r2": round(r2, 4),
        "corr": round(corr, 4),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--turn-starts", nargs="+", required=True)
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--n-estimators", type=int, default=260)
    ap.add_argument("--lr", type=float, default=0.05)
    ap.add_argument("--num-leaves", type=int, default=31)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    X_list: List[List[float]] = []
    yd_list: List[int] = []
    yh_list: List[float] = []
    g_list: List[str] = []
    rnd_list: List[int] = []
    rt_list: List[str] = []

    seen = set()
    for path in args.turn_starts:
        with _open_text(path) as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                r = json.loads(line)
                sid = str(r.get("scenario_id") or "")
                ch = str(r.get("character") or "").upper()
                rt = str(r.get("room_type") or "").lower()
                for t in r.get("turns") or []:
                    snap = t.get("turn_snapshot")
                    if not isinstance(snap, dict):
                        continue
                    rnd = int(t.get("round") or snap.get("round_num") or 1)
                    key = (sid, rnd)
                    if key in seen:
                        continue
                    seen.add(key)
                    X_list.append(_snap_to_vec(snap, ch))
                    yd_list.append(1 if t.get("died") else 0)
                    yh_list.append(max(0.0, float(t.get("rem_hp_loss") or 0.0)))
                    g_list.append(sid)
                    rnd_list.append(rnd)
                    rt_list.append(rt)

    X = np.array(X_list, dtype=np.float32)
    y_d = np.array(yd_list, dtype=np.int32)
    y_h = np.array(yh_list, dtype=np.float32)
    groups = np.array(g_list)
    rnds = np.array(rnd_list)
    rts = np.array(rt_list)
    print(f"[load] n={len(X)} fights={len(set(g_list))} dims={X.shape[1]} died={y_d.mean():.3f} mean_rem_hp={y_h.mean():.2f}")

    p_cls = dict(
        n_estimators=args.n_estimators, learning_rate=args.lr, num_leaves=args.num_leaves,
        min_child_samples=40, subsample=0.8, colsample_bytree=0.8, reg_lambda=5.0,
        random_state=42, verbosity=-1, n_jobs=-1,
    )
    p_reg = dict(p_cls, objective="regression")

    gkf = GroupKFold(n_splits=args.folds)
    oof_pd = np.zeros(len(X), dtype=np.float64)
    oof_ph = np.zeros(len(X), dtype=np.float64)
    for tr, va in gkf.split(X, y_d, groups):
        mc = lgb.LGBMClassifier(**p_cls)
        mc.fit(X[tr], y_d[tr])
        oof_pd[va] = mc.predict_proba(X[va])[:, 1]
        mr = lgb.LGBMRegressor(**p_reg)
        mr.fit(X[tr], y_h[tr])
        oof_ph[va] = np.clip(mr.predict(X[va]), 0.0, 150.0)

    report = {
        "all": _metrics(y_d, oof_pd, y_h, oof_ph, np.ones(len(X), dtype=bool)),
        "round_ge_4": _metrics(y_d, oof_pd, y_h, oof_ph, rnds >= 4),
        "round_ge_6": _metrics(y_d, oof_pd, y_h, oof_ph, rnds >= 6),
        "elite": _metrics(y_d, oof_pd, y_h, oof_ph, rts == "elite"),
        "boss": _metrics(y_d, oof_pd, y_h, oof_ph, rts == "boss"),
        "boss_round_ge_4": _metrics(y_d, oof_pd, y_h, oof_ph, (rts == "boss") & (rnds >= 4)),
    }
    print(json.dumps(report, indent=2))

    # Full fit & JSON export + parity check
    mc_f = lgb.LGBMClassifier(**p_cls)
    mc_f.fit(X, y_d)
    mr_f = lgb.LGBMRegressor(**p_reg)
    mr_f.fit(X, y_h)
    trees_died = [_compact_lgb_node(t["tree_structure"]) for t in mc_f.booster_.dump_model()["tree_info"]]
    trees_hp = [_compact_lgb_node(t["tree_structure"]) for t in mr_f.booster_.dump_model()["tree_info"]]

    chk = min(100, len(X))
    ref_p = mc_f.predict_proba(X[:chk])[:, 1]
    ref_h = mr_f.predict(X[:chk])
    max_dp = max(abs(float(ref_p[i]) - _sigmoid(sum(_eval_compact_tree(t, X[i].tolist()) for t in trees_died))) for i in range(chk))
    max_dh = max(abs(float(ref_h[i]) - sum(_eval_compact_tree(t, X[i].tolist()) for t in trees_hp)) for i in range(chk))
    print(f"[parity] died_prob max_diff={max_dp:.2e} | rem_hp max_diff={max_dh:.2e}")
    assert max_dp < 1e-4 and max_dh < 1e-4

    art = {
        "schema": "a4_trunc_value_gbdt_v1",
        "feature_names": FEATURE_NAMES,
        "clean_turns": int(len(X)),
        "clean_fights": int(len(set(g_list))),
        "group_cv": report,
        "parity_max_diff": {"died_prob": round(float(max_dp), 8), "rem_hp": round(float(max_dh), 8)},
        "trees_died": trees_died,
        "trees_hp": trees_hp,
    }
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fp:
        json.dump(art, fp, separators=(",", ":"))
    print(f"[saved] {args.out} ({os.path.getsize(args.out) / 1024.0:.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

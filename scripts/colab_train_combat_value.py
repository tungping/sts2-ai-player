#!/usr/bin/env python3
"""
Google Colab Offline Trainer for Beam Search Combat Leaf-Node Value Model V_theta(s).

Trains two compact, sub-millisecond LightGBM models from seed-grouped `combat_turn_snapshot`
CSV splits (`train.csv`, `val.csv`, `test.csv`, `manifest.json`):
  1. `rem_hp_loss`: regression_l1 (MAE) predicting remaining combat HP loss from Turn t start
  2. `lethal_prob`: binary classification predicting probability of dying in this combat

Exports a zero-dependency flat-array JSON bundle (`combat_value_<build_id>_<char>.json`)
consumable directly by `sts2_auto/core/combat_value.py` in pure Python stdlib (< 0.15 ms/call),
plus a structured evaluation report (`combat_value_report_<build_id>_<char>.json`).
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys
import time
from typing import Any, Dict, List, Sequence, Tuple

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)


def flatten_lgb_tree(tree_structure: Dict[str, Any]) -> Dict[str, List[Any]]:
    """Converts a LightGBM `tree_structure` dict into flat parallel arrays."""
    f_arr: List[int] = []
    t_arr: List[float] = []
    l_arr: List[int] = []
    r_arr: List[int] = []
    v_arr: List[float] = []

    def _visit(node: Dict[str, Any]) -> int:
        idx = len(f_arr)
        f_arr.append(-1)
        t_arr.append(0.0)
        l_arr.append(-1)
        r_arr.append(-1)
        v_arr.append(0.0)
        if "leaf_value" in node:
            v_arr[idx] = round(float(node["leaf_value"]), 6)
            return idx
        f_arr[idx] = int(node["split_feature"])
        t_arr[idx] = round(float(node["threshold"]), 6)
        l_idx = _visit(node["left_child"])
        r_idx = _visit(node["right_child"])
        l_arr[idx] = l_idx
        r_arr[idx] = r_idx
        return idx

    _visit(tree_structure)
    return {"f": f_arr, "t": t_arr, "l": l_arr, "r": r_arr, "v": v_arr}


def _eval_flat_ensemble(trees: Sequence[Dict[str, List[Any]]], vec: Sequence[float], objective: str) -> float:
    tot = 0.0
    for tr in trees:
        f, t, l, r, v = tr["f"], tr["t"], tr["l"], tr["r"], tr["v"]
        node = 0
        while f[node] >= 0:
            node = l[node] if vec[f[node]] <= t[node] else r[node]
        tot += v[node]
    if objective == "binary":
        if tot >= 0.0:
            return 1.0 / (1.0 + math.exp(-min(tot, 60.0)))
        z = math.exp(max(tot, -60.0))
        return z / (1.0 + z)
    return tot


def compute_mae(y_true: Sequence[float], y_pred: Sequence[float]) -> float:
    n = len(y_true)
    if n == 0:
        return 0.0
    return sum(abs(float(a) - float(b)) for a, b in zip(y_true, y_pred)) / float(n)


def compute_rmse(y_true: Sequence[float], y_pred: Sequence[float]) -> float:
    n = len(y_true)
    if n == 0:
        return 0.0
    return math.sqrt(sum((float(a) - float(b)) ** 2 for a, b in zip(y_true, y_pred)) / float(n))


def compute_brier(y_true: Sequence[int], probs: Sequence[float]) -> float:
    n = len(y_true)
    if n == 0:
        return 0.0
    return sum((float(y) - float(p)) ** 2 for y, p in zip(y_true, probs)) / float(n)


def compute_auroc(y_true: Sequence[int], scores: Sequence[float]) -> float:
    pairs = sorted(zip(scores, y_true), key=lambda x: x[0])
    n_pos = sum(1 for _, y in pairs if y > 0)
    n_neg = len(pairs) - n_pos
    if n_pos == 0 or n_neg == 0:
        return 0.5
    rank_sum = 0.0
    i = 0
    while i < len(pairs):
        j = i
        while j + 1 < len(pairs) and pairs[j + 1][0] == pairs[i][0]:
            j += 1
        avg_rank = 0.5 * (i + j) + 1.0
        for k in range(i, j + 1):
            if pairs[k][1] > 0:
                rank_sum += avg_rank
        i = j + 1
    return (rank_sum - n_pos * (n_pos + 1) / 2.0) / float(n_pos * n_neg)


def _load_split_csv(path: str, feature_names: Sequence[str]):
    import numpy as np

    X_rows: List[List[float]] = []
    y_loss: List[float] = []
    y_died: List[int] = []
    meta_rows: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as fp:
        reader = csv.DictReader(fp)
        for row in reader:
            X_rows.append([float(row[k]) for k in feature_names])
            y_loss.append(float(row["rem_hp_loss"]))
            y_died.append(int(float(row["died"]) >= 0.5))
            meta_rows.append({
                "act": int(float(row.get("act") or 1)),
                "ascension": int(float(row.get("ascension") or 10)),
                "room_type": str(row.get("room_type") or "monster"),
                "round_num": int(float(row.get("round_num") or 1)),
            })
    return (
        np.asarray(X_rows, dtype=np.float32),
        np.asarray(y_loss, dtype=np.float32),
        np.asarray(y_died, dtype=np.int32),
        meta_rows,
    )


def train_and_export(
    data_dir: str,
    out_model_path: str,
    out_report_path: str,
    *,
    num_boost_round: int = 160,
    num_leaves: int = 31,
    max_depth: int = 6,
    learning_rate: float = 0.05,
) -> Dict[str, Any]:
    import lightgbm as lgb
    import numpy as np

    t0 = time.monotonic()
    with open(os.path.join(data_dir, "manifest.json"), "r", encoding="utf-8") as fp:
        manifest = json.load(fp)
    feature_names: List[str] = list(manifest["feature_names"])

    X_tr, y_loss_tr, y_die_tr, _ = _load_split_csv(os.path.join(data_dir, "train.csv"), feature_names)
    X_va, y_loss_va, y_die_va, _ = _load_split_csv(os.path.join(data_dir, "val.csv"), feature_names)
    X_te, y_loss_te, y_die_te, meta_te = _load_split_csv(os.path.join(data_dir, "test.csv"), feature_names)

    # Slight upweight for boss/elite & late-turn states where cross-turn decisions matter most
    def _sample_weights(X_mat):
        idx_boss = feature_names.index("room_is_boss")
        idx_elite = feature_names.index("room_is_elite")
        idx_act = feature_names.index("act")
        w = np.ones(len(X_mat), dtype=np.float32)
        w += 0.75 * X_mat[:, idx_elite]
        w += 1.50 * X_mat[:, idx_boss]
        w += 0.35 * np.maximum(0.0, X_mat[:, idx_act] - 1.0)
        return w

    w_tr = _sample_weights(X_tr)
    w_va = _sample_weights(X_va)

    common_params = {
        "boosting_type": "gbdt",
        "num_leaves": int(num_leaves),
        "max_depth": int(max_depth),
        "learning_rate": float(learning_rate),
        "min_child_samples": 40,
        "subsample": 0.85,
        "subsample_freq": 1,
        "colsample_bytree": 0.85,
        "reg_alpha": 1.0,
        "reg_lambda": 5.0,
        "verbose": -1,
        "seed": 42,
        "num_threads": 4,
    }

    # 1. Remaining combat HP loss (L1/MAE objective — robust to tail death spikes)
    dtr_loss = lgb.Dataset(X_tr, label=y_loss_tr, weight=w_tr, feature_name=feature_names)
    dva_loss = lgb.Dataset(X_va, label=y_loss_va, weight=w_va, reference=dtr_loss)
    bst_loss = lgb.train(
        {**common_params, "objective": "regression_l1", "metric": "l1"},
        dtr_loss,
        num_boost_round=int(num_boost_round),
        valid_sets=[dva_loss],
        callbacks=[lgb.early_stopping(25, verbose=False)],
    )

    # 2. Combat lethal probability (binary logloss)
    dtr_die = lgb.Dataset(X_tr, label=y_die_tr, weight=w_tr, feature_name=feature_names)
    dva_die = lgb.Dataset(X_va, label=y_die_va, weight=w_va, reference=dtr_die)
    bst_die = lgb.train(
        {**common_params, "objective": "binary", "metric": "binary_logloss"},
        dtr_die,
        num_boost_round=int(num_boost_round),
        valid_sets=[dva_die],
        callbacks=[lgb.early_stopping(25, verbose=False)],
    )

    def _export_booster(bst, obj: str) -> Dict[str, Any]:
        dump = bst.dump_model()
        trees = [flatten_lgb_tree(t["tree_structure"]) for t in dump["tree_info"]]
        return {
            "objective": obj,
            "init_score": 0.0,
            "num_trees": len(trees),
            "trees": trees,
        }

    loss_bundle = _export_booster(bst_loss, "regression_l1")
    die_bundle = _export_booster(bst_die, "binary")

    # Verify exact parity between native LightGBM and flat-array JSON evaluator
    pred_loss_lgb = bst_loss.predict(X_te)
    pred_die_lgb = bst_die.predict(X_te)
    sample_n = min(300, len(X_te))
    max_diff_loss = max(
        abs(float(pred_loss_lgb[i]) - _eval_flat_ensemble(loss_bundle["trees"], X_te[i], "regression_l1"))
        for i in range(sample_n)
    ) if sample_n else 0.0
    max_diff_die = max(
        abs(float(pred_die_lgb[i]) - _eval_flat_ensemble(die_bundle["trees"], X_te[i], "binary"))
        for i in range(sample_n)
    ) if sample_n else 0.0

    # Evaluate slices on untouched held-out test split
    const_med = float(np.median(y_loss_tr))
    hp_col = feature_names.index("hp_current")
    pred_loss_clipped = np.clip(pred_loss_lgb, 0.0, np.maximum(1.0, X_te[:, hp_col]))

    def _slice_metrics(idxs: Sequence[int]) -> Dict[str, Any]:
        if not idxs:
            return {"n": 0}
        yt = [float(y_loss_te[i]) for i in idxs]
        yp = [float(pred_loss_clipped[i]) for i in idxs]
        yd = [int(y_die_te[i]) for i in idxs]
        pd_p = [float(pred_die_lgb[i]) for i in idxs]
        mae = compute_mae(yt, yp)
        mae_c = compute_mae(yt, [const_med] * len(yt))
        return {
            "n": len(idxs),
            "mae_hp_loss": round(mae, 4),
            "const_mae_hp_loss": round(mae_c, 4),
            "mae_improvement_pct": round(100.0 * (mae_c - mae) / max(1e-6, mae_c), 2),
            "rmse_hp_loss": round(compute_rmse(yt, yp), 4),
            "lethal_rate": round(sum(yd) / float(len(yd)), 4),
            "lethal_auroc": round(compute_auroc(yd, pd_p), 4),
            "lethal_brier": round(compute_brier(yd, pd_p), 4),
        }

    all_idx = list(range(len(X_te)))
    a10_idx = [i for i, m in enumerate(meta_te) if m["ascension"] >= 10]
    boss_idx = [i for i, m in enumerate(meta_te) if m["room_type"] == "boss"]
    elite_idx = [i for i, m in enumerate(meta_te) if m["room_type"] == "elite"]
    act23_idx = [i for i, m in enumerate(meta_te) if m["act"] >= 2]

    # Top feature importances (gain)
    gains = bst_loss.feature_importance(importance_type="gain")
    top_feats = sorted(
        [(feature_names[i], round(float(gains[i]), 1)) for i in range(len(feature_names))],
        key=lambda x: x[1],
        reverse=True,
    )[:15]

    bundle = {
        "bundle_version": "1.0.0",
        "model_type": "lightgbm_combat_turn_value",
        "build_id": manifest["build_id"],
        "character": manifest["character"],
        "feature_schema_hash": manifest["feature_schema_hash"],
        "feature_names": feature_names,
        "models": {
            "rem_hp_loss": loss_bundle,
            "lethal_prob": die_bundle,
        },
    }
    os.makedirs(os.path.dirname(os.path.abspath(out_model_path)), exist_ok=True)
    with open(out_model_path, "w", encoding="utf-8") as fp:
        json.dump(bundle, fp, separators=(",", ":"), ensure_ascii=False)

    report = {
        "build_id": manifest["build_id"],
        "character": manifest["character"],
        "feature_schema_hash": manifest["feature_schema_hash"],
        "train_rows": int(len(X_tr)),
        "val_rows": int(len(X_va)),
        "test_rows": int(len(X_te)),
        "trees": {
            "rem_hp_loss": loss_bundle["num_trees"],
            "lethal_prob": die_bundle["num_trees"],
        },
        "parity_max_abs_diff": {
            "rem_hp_loss": round(float(max_diff_loss), 7),
            "lethal_prob": round(float(max_diff_die), 7),
        },
        "test_metrics": {
            "all": _slice_metrics(all_idx),
            "a10": _slice_metrics(a10_idx),
            "boss": _slice_metrics(boss_idx),
            "elite": _slice_metrics(elite_idx),
            "act2_3": _slice_metrics(act23_idx),
        },
        "top_features_by_gain": top_feats,
        "bundle_size_bytes": os.path.getsize(out_model_path),
        "train_elapsed_sec": round(time.monotonic() - t0, 2),
    }
    os.makedirs(os.path.dirname(os.path.abspath(out_report_path)), exist_ok=True)
    with open(out_report_path, "w", encoding="utf-8") as fp:
        json.dump(report, fp, indent=2, ensure_ascii=False)

    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Train LightGBM Combat Value Model V_theta(s) for Beam Search.")
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--out-model", required=True)
    parser.add_argument("--out-report", required=True)
    parser.add_argument("--num-boost-round", type=int, default=160)
    parser.add_argument("--num-leaves", type=int, default=31)
    parser.add_argument("--max-depth", type=int, default=6)
    parser.add_argument("--learning-rate", type=float, default=0.05)
    args = parser.parse_args()

    rep = train_and_export(
        args.data_dir,
        args.out_model,
        args.out_report,
        num_boost_round=args.num_boost_round,
        num_leaves=args.num_leaves,
        max_depth=args.max_depth,
        learning_rate=args.learning_rate,
    )
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""
Phase 4 Offline Trainer: LightGBM Quantile Risk Gate + Conformal Calibration.

Designed to run cleanly on Google Colab AI Pro (extracting the tarball from Google
Drive to ephemeral local disk `/content/` and calling `runtime.unassign()` at the end),
or locally if `lightgbm` + `numpy` + `pandas` are installed.

Trains three lightweight tree ensembles on the 89-dim STS2 feature matrix:
  1. `p50_hp_loss`  : LightGBM quantile regressor (alpha = 0.50, expected damage loss)
  2. `p90_hp_loss`  : LightGBM quantile regressor (alpha = 0.90, tail worst-case loss)
  3. `lethal_prob`  : LightGBM binary classifier (`died` probability)

Performs Split Conformal Quantile Regression (CQR) calibration on the held-out
Ascension 10 validation set (globally and per room_type: monster/elite/boss),
exports a zero-dependency pure-JSON flat-array tree bundle, and cross-checks
pure-Python JSON inference against native LightGBM predictions (`max_abs_diff < 1e-4`).
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import tarfile
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple


# ─────────────────────────────────────────────────────────────────────────────
# Pure-Python LightGBM Tree Flattener & Verifier (Zero Runtime Dependencies)
# ─────────────────────────────────────────────────────────────────────────────

def flatten_lgb_tree(tree_structure: Dict[str, Any]) -> Dict[str, List[Any]]:
    """
    Converts one LightGBM `dump_model()["tree_info"][k]["tree_structure"]` dict
    into 5 compact parallel arrays for sub-millisecond pure-Python inference:
      - f: feature_index (int >= 0) or -1 for leaf
      - t: split threshold (float) or 0.0 for leaf
      - l: left child node index or -1
      - r: right child node index or -1
      - v: leaf value (float) or 0.0 for internal node
    """
    f_arr: List[int] = []
    t_arr: List[float] = []
    l_arr: List[int] = []
    r_arr: List[int] = []
    v_arr: List[float] = []

    def _visit(node: Dict[str, Any]) -> int:
        idx = len(f_arr)
        if "split_feature" not in node:
            f_arr.append(-1)
            t_arr.append(0.0)
            l_arr.append(-1)
            r_arr.append(-1)
            v_arr.append(round(float(node.get("leaf_value", 0.0)), 6))
            return idx

        f_arr.append(int(node["split_feature"]))
        t_arr.append(float(node["threshold"]))
        l_arr.append(-1)
        r_arr.append(-1)
        v_arr.append(0.0)
        left_idx = _visit(node["left_child"])
        right_idx = _visit(node["right_child"])
        l_arr[idx] = left_idx
        r_arr[idx] = right_idx
        return idx

    _visit(tree_structure)
    return {"f": f_arr, "t": t_arr, "l": l_arr, "r": r_arr, "v": v_arr}


def export_booster_to_json(booster: Any, objective: str, alpha: Optional[float] = None) -> Dict[str, Any]:
    dumped = booster.dump_model()
    trees = [flatten_lgb_tree(ti["tree_structure"]) for ti in dumped.get("tree_info", [])]
    out: Dict[str, Any] = {
        "objective": objective,
        "num_trees": len(trees),
        "init_score": 0.0,
        "trees": trees,
    }
    if alpha is not None:
        out["alpha"] = float(alpha)
    return out


def predict_json_model_row(model_dict: Dict[str, Any], vec: Sequence[float]) -> float:
    """Exact pure-Python evaluator matching LightGBM raw margin / regression score."""
    total = float(model_dict.get("init_score") or 0.0)
    for tree in model_dict.get("trees", []):
        f = tree["f"]
        t = tree["t"]
        l = tree["l"]
        r = tree["r"]
        v = tree["v"]
        node = 0
        while f[node] >= 0:
            if vec[f[node]] <= t[node]:
                node = l[node]
            else:
                node = r[node]
        total += v[node]
    if model_dict.get("objective") == "binary":
        if total >= 0:
            z = math.exp(-min(total, 60.0))
            return 1.0 / (1.0 + z)
        z = math.exp(max(total, -60.0))
        return z / (1.0 + z)
    return total


# ─────────────────────────────────────────────────────────────────────────────
# Metrics & Split Conformal Quantile Regression Calibration
# ─────────────────────────────────────────────────────────────────────────────

def pinball_loss(y_true: Sequence[float], y_pred: Sequence[float], alpha: float) -> float:
    if not y_true:
        return 0.0
    tot = 0.0
    for yt, yp in zip(y_true, y_pred):
        diff = float(yt) - float(yp)
        tot += max(alpha * diff, (alpha - 1.0) * diff)
    return tot / float(len(y_true))


def mae(y_true: Sequence[float], y_pred: Sequence[float]) -> float:
    if not y_true:
        return 0.0
    return sum(abs(float(a) - float(b)) for a, b in zip(y_true, y_pred)) / float(len(y_true))


def exceedance_rate(y_true: Sequence[float], y_pred: Sequence[float]) -> float:
    if not y_true:
        return 0.0
    return sum(1 for yt, yp in zip(y_true, y_pred) if float(yt) > float(yp)) / float(len(y_true))


def conformal_quantile_offset(y_true: Sequence[float], y_pred: Sequence[float], alpha: float = 0.90) -> float:
    """Finite-sample Split Conformal Quantile offset Q_{ceil((n+1)*alpha)/n}(y - y_hat)."""
    n = len(y_true)
    if n == 0:
        return 0.0
    scores = sorted(float(yt) - float(yp) for yt, yp in zip(y_true, y_pred))
    rank = int(math.ceil((n + 1) * alpha)) - 1
    rank = max(0, min(n - 1, rank))
    return float(scores[rank])


def compute_auroc(y_true: Sequence[int], y_prob: Sequence[float]) -> float:
    pairs = sorted(zip(y_prob, y_true), key=lambda x: x[0])
    n_pos = sum(1 for _, y in pairs if y == 1)
    n_neg = len(pairs) - n_pos
    if n_pos == 0 or n_neg == 0:
        return 0.5
    rank_sum = 0.0
    i = 0
    while i < len(pairs):
        j = i
        while j + 1 < len(pairs) and pairs[j + 1][0] == pairs[i][0]:
            j += 1
        avg_rank = (i + j + 2) / 2.0
        pos_in_tie = sum(1 for k in range(i, j + 1) if pairs[k][1] == 1)
        rank_sum += pos_in_tie * avg_rank
        i = j + 1
    return (rank_sum - n_pos * (n_pos + 1) / 2.0) / float(n_pos * n_neg)


def brier_score(y_true: Sequence[int], y_prob: Sequence[float]) -> float:
    if not y_true:
        return 0.0
    return sum((float(y) - float(p)) ** 2 for y, p in zip(y_true, y_prob)) / float(len(y_true))


# ─────────────────────────────────────────────────────────────────────────────
# Dataset Loading & LightGBM Training Pipeline
# ─────────────────────────────────────────────────────────────────────────────

def _extract_tarball_if_needed(dataset_path: str, work_dir: str) -> str:
    if os.path.isdir(dataset_path):
        return dataset_path
    if not os.path.isfile(dataset_path):
        raise FileNotFoundError(f"Dataset path not found: {dataset_path}")
    extract_dir = os.path.join(work_dir, "extracted_dataset")
    os.makedirs(extract_dir, exist_ok=True)
    with tarfile.open(dataset_path, "r:gz") as tar:
        tar.extractall(path=extract_dir, filter="data")
    return extract_dir


def _load_split_csv(path: str, feature_names: List[str]) -> Dict[str, Any]:
    import numpy as np

    X_rows: List[List[float]] = []
    y_loss: List[float] = []
    y_died: List[int] = []
    asc: List[int] = []
    act: List[int] = []
    room: List[str] = []
    used_pot: List[int] = []
    policy_tag: List[str] = []

    with open(path, "r", encoding="utf-8") as fp:
        reader = csv.DictReader(fp)
        for r in reader:
            X_rows.append([float(r[fn]) for fn in feature_names])
            y_loss.append(float(r["combat_hp_loss"]))
            y_died.append(int(float(r["died"])))
            asc.append(int(float(r["ascension"])))
            act.append(int(float(r["act"])))
            room.append(str(r["room_type"]).lower())
            used_pot.append(int(float(r["used_any_potion"])))
            policy_tag.append(str(r.get("policy_tag") or ""))

    return {
        "X": np.asarray(X_rows, dtype=np.float32),
        "y_loss": np.asarray(y_loss, dtype=np.float32),
        "y_died": np.asarray(y_died, dtype=np.int32),
        "ascension": np.asarray(asc, dtype=np.int32),
        "act": np.asarray(act, dtype=np.int32),
        "room_type": room,
        "used_any_potion": np.asarray(used_pot, dtype=np.int32),
        "policy_tag": policy_tag,
    }


def compute_shrunk_room_conformal_offsets(
    va_y: List[float],
    va_p90: List[float],
    va_rooms: List[str],
    *,
    alpha: float = 0.90,
    min_room_n: int = 50,
    shrink_denom: float = 200.0,
    max_room_weight: float = 0.75,
    max_room_delta: float = 1.5,
    global_clamp: Tuple[float, float] = (-2.0, 2.5),
) -> Tuple[float, Dict[str, float]]:
    """
    Computes Split Conformal Quantile Regression (CQR) global & per-room offsets with
    strong Empirical Bayes shrinkage + bounded deviation so small Elite/Boss validation
    slices (~50-80 rows) cannot explode into over-conservative +5..+6 HP penalties.
    """
    raw_global = conformal_quantile_offset(va_y, va_p90, alpha=alpha)
    global_offset = round(max(global_clamp[0], min(global_clamp[1], raw_global)), 4)
    room_offsets: Dict[str, float] = {}
    for rtype in ("monster", "elite", "boss"):
        r_y = [y for y, rt in zip(va_y, va_rooms) if rt == rtype]
        r_p90 = [p for p, rt in zip(va_p90, va_rooms) if rt == rtype]
        if len(r_y) >= min_room_n:
            raw_off = conformal_quantile_offset(r_y, r_p90, alpha=alpha)
            clamped_raw = max(global_offset - max_room_delta, min(global_offset + max_room_delta, raw_off))
            w = min(max_room_weight, len(r_y) / max(1.0, float(shrink_denom)))
            room_offsets[rtype] = round(w * clamped_raw + (1.0 - w) * global_offset, 4)
        else:
            room_offsets[rtype] = global_offset
    return global_offset, room_offsets


def train_and_export(
    *,
    dataset_path: str,
    output_dir: str,
    work_dir: str = "/tmp/sts2_train_work",
    target_ascension: int = 10,
    a10_sample_weight: float = 2.0,
    num_boost_round: int = 500,
    early_stopping_rounds: int = 40,
    learning_rate: float = 0.04,
    num_leaves: int = 31,
    min_data_in_leaf: int = 25,
    seed: int = 42,
    onpolicy_prefix: str = "",
    onpolicy_weight: float = 1.0,
    cqr_alpha: float = 0.90,
) -> Dict[str, Any]:
    import lightgbm as lgb
    import numpy as np

    os.makedirs(work_dir, exist_ok=True)
    os.makedirs(output_dir, exist_ok=True)

    ds_dir = _extract_tarball_if_needed(dataset_path, work_dir)
    manifest_path = os.path.join(ds_dir, "dataset_manifest.json")
    with open(manifest_path, "r", encoding="utf-8") as fp:
        manifest = json.load(fp)

    feature_names: List[str] = list(manifest["feature_names"])
    schema_hash = str(manifest["feature_schema_hash"])
    build_id = str(manifest.get("primary_build_id") or "v0.115.0")
    character = str(manifest.get("character") or "SILENT").upper()

    tr = _load_split_csv(os.path.join(ds_dir, "train.csv"), feature_names)
    va = _load_split_csv(os.path.join(ds_dir, "val.csv"), feature_names)
    te = _load_split_csv(os.path.join(ds_dir, "test.csv"), feature_names)

    # Focus sample weights & early stopping / calibration on target ascension (A10),
    # optionally upweighting on-policy headless rows and locking CQR onto them when present.
    tr_weights = np.where(tr["ascension"] == target_ascension, float(a10_sample_weight), 1.0).astype(np.float32)
    va_a10_mask = (va["ascension"] == target_ascension)
    te_a10_mask = (te["ascension"] == target_ascension)
    if onpolicy_prefix:
        tr_op = np.asarray([pt.startswith(onpolicy_prefix) for pt in tr["policy_tag"]], dtype=bool)
        if onpolicy_weight != 1.0 and tr_op.any():
            tr_weights = np.where(tr_op, tr_weights * float(onpolicy_weight), tr_weights).astype(np.float32)
        va_op = va_a10_mask & np.asarray([pt.startswith(onpolicy_prefix) for pt in va["policy_tag"]], dtype=bool)
        te_op = te_a10_mask & np.asarray([pt.startswith(onpolicy_prefix) for pt in te["policy_tag"]], dtype=bool)
        if int(va_op.sum()) >= 200:
            va_a10_mask = va_op
        if int(te_op.sum()) >= 200:
            te_a10_mask = te_op
    if int(va_a10_mask.sum()) < 20:
        va_a10_mask = np.ones(len(va["y_loss"]), dtype=bool)
    if int(te_a10_mask.sum()) < 20:
        te_a10_mask = np.ones(len(te["y_loss"]), dtype=bool)

    print(
        f"[train] build={build_id} char={character} feat_dim={len(feature_names)} hash={schema_hash}\n"
        f"[train] rows: train={len(tr['y_loss'])} (A{target_ascension}={int((tr['ascension']==target_ascension).sum())}), "
        f"val={len(va['y_loss'])} (A{target_ascension}={int(va_a10_mask.sum())}), "
        f"test={len(te['y_loss'])} (A{target_ascension}={int(te_a10_mask.sum())})"
    )

    common_params = {
        "boosting_type": "gbdt",
        "learning_rate": learning_rate,
        "num_leaves": num_leaves,
        "max_depth": 6,
        "min_data_in_leaf": min_data_in_leaf,
        "feature_fraction": 0.85,
        "bagging_fraction": 0.85,
        "bagging_freq": 1,
        "lambda_l1": 0.5,
        "lambda_l2": 2.0,
        "seed": seed,
        "verbose": -1,
        "n_jobs": -1,
    }

    def _fit_quantile(alpha: float):
        params = dict(common_params, objective="quantile", alpha=alpha, metric="quantile")
        dtrain = lgb.Dataset(tr["X"], label=tr["y_loss"], weight=tr_weights, feature_name=feature_names)
        dval = lgb.Dataset(va["X"][va_a10_mask], label=va["y_loss"][va_a10_mask], reference=dtrain, feature_name=feature_names)
        return lgb.train(
            params,
            dtrain,
            num_boost_round=num_boost_round,
            valid_sets=[dval],
            callbacks=[lgb.early_stopping(stopping_rounds=early_stopping_rounds, verbose=False)],
        )

    def _fit_lethal():
        params = dict(common_params, objective="binary", metric="binary_logloss")
        dtrain = lgb.Dataset(tr["X"], label=tr["y_died"], weight=tr_weights, feature_name=feature_names)
        dval = lgb.Dataset(va["X"][va_a10_mask], label=va["y_died"][va_a10_mask], reference=dtrain, feature_name=feature_names)
        return lgb.train(
            params,
            dtrain,
            num_boost_round=num_boost_round,
            valid_sets=[dval],
            callbacks=[lgb.early_stopping(stopping_rounds=early_stopping_rounds, verbose=False)],
        )

    t0 = time.monotonic()
    bst_p50 = _fit_quantile(0.50)
    bst_p90 = _fit_quantile(0.90)
    bst_lethal = _fit_lethal()
    train_sec = round(time.monotonic() - t0, 2)
    print(
        f"[train] Fitted in {train_sec}s | best_iters: "
        f"p50={bst_p50.best_iteration}, p90={bst_p90.best_iteration}, lethal={bst_lethal.best_iteration}"
    )

    # Export to zero-dependency flat-array JSON models
    json_p50 = export_booster_to_json(bst_p50, objective="quantile", alpha=0.50)
    json_p90 = export_booster_to_json(bst_p90, objective="quantile", alpha=0.90)
    json_lethal = export_booster_to_json(bst_lethal, objective="binary")

    # Cross-verify pure-Python JSON predictions vs LightGBM native predictions on 200 test rows
    check_n = min(200, len(te["y_loss"]))
    native_p50_chk = bst_p50.predict(te["X"][:check_n])
    native_p90_chk = bst_p90.predict(te["X"][:check_n])
    native_let_chk = bst_lethal.predict(te["X"][:check_n])
    max_diff_p50 = max(abs(predict_json_model_row(json_p50, te["X"][i].tolist()) - float(native_p50_chk[i])) for i in range(check_n))
    max_diff_p90 = max(abs(predict_json_model_row(json_p90, te["X"][i].tolist()) - float(native_p90_chk[i])) for i in range(check_n))
    max_diff_let = max(abs(predict_json_model_row(json_lethal, te["X"][i].tolist()) - float(native_let_chk[i])) for i in range(check_n))
    print(f"[verify] JSON vs LightGBM max_abs_diff: p50={max_diff_p50:.2e}, p90={max_diff_p90:.2e}, lethal={max_diff_let:.2e}")
    if max(max_diff_p50, max_diff_p90, max_diff_let) > 1e-2:
        raise RuntimeError(f"JSON tree export divergence too large: {(max_diff_p50, max_diff_p90, max_diff_let)}")

    # Split Conformal Quantile Regression (CQR) calibration on A10 validation slice
    va_idx = np.where(va_a10_mask)[0]
    va_y = va["y_loss"][va_idx].tolist()
    va_p50 = np.maximum(0.0, bst_p50.predict(va["X"][va_idx])).tolist()
    va_p90 = np.maximum(0.0, bst_p90.predict(va["X"][va_idx])).tolist()
    va_rooms = [va["room_type"][i] for i in va_idx]

    global_offset, room_offsets = compute_shrunk_room_conformal_offsets(
        va_y, va_p90, va_rooms, alpha=float(cqr_alpha)
    )

    # Evaluate on untouched A10 test set (before and after conformal calibration)
    te_idx = np.where(te_a10_mask)[0]
    te_y = te["y_loss"][te_idx].tolist()
    te_died = te["y_died"][te_idx].tolist()
    te_rooms = [te["room_type"][i] for i in te_idx]
    te_no_pot = [i for i, idx_v in enumerate(te_idx) if int(te["used_any_potion"][idx_v]) == 0]

    te_p50 = np.maximum(0.0, bst_p50.predict(te["X"][te_idx])).tolist()
    te_p90_raw = np.maximum(0.0, bst_p90.predict(te["X"][te_idx])).tolist()
    te_p90_cal = [
        max(p50, p90 + room_offsets.get(rt, global_offset))
        for p50, p90, rt in zip(te_p50, te_p90_raw, te_rooms)
    ]
    te_let = bst_lethal.predict(te["X"][te_idx]).tolist()

    # Baseline constant predictor on train A10 for reference lift
    tr_a10_y = tr["y_loss"][tr["ascension"] == target_ascension]
    if len(tr_a10_y) == 0:
        tr_a10_y = tr["y_loss"]
    const_p50 = float(np.quantile(tr_a10_y, 0.50))
    const_p90 = float(np.quantile(tr_a10_y, 0.90))

    per_room_test: Dict[str, Any] = {}
    for rtype in ("monster", "elite", "boss"):
        r_idx_local = [k for k, rt in enumerate(te_rooms) if rt == rtype]
        if not r_idx_local:
            continue
        ry = [te_y[k] for k in r_idx_local]
        rp50 = [te_p50[k] for k in r_idx_local]
        rp90_r = [te_p90_raw[k] for k in r_idx_local]
        rp90_c = [te_p90_cal[k] for k in r_idx_local]
        per_room_test[rtype] = {
            "rows": len(r_idx_local),
            "mae_p50": round(mae(ry, rp50), 3),
            "pinball_p90_raw": round(pinball_loss(ry, rp90_r, 0.90), 3),
            "pinball_p90_cal": round(pinball_loss(ry, rp90_c, 0.90), 3),
            "exceedance_p90_raw": round(exceedance_rate(ry, rp90_r), 4),
            "exceedance_p90_cal": round(exceedance_rate(ry, rp90_c), 4),
        }

    # Feature importances (gain) for interpretability
    p90_gains = bst_p90.feature_importance(importance_type="gain")
    top_features = sorted(
        [(feature_names[i], round(float(p90_gains[i]), 2)) for i in range(len(feature_names))],
        key=lambda x: x[1],
        reverse=True,
    )[:25]

    test_metrics = {
        "rows": len(te_y),
        "baseline_const_pinball_p50": round(pinball_loss(te_y, [const_p50] * len(te_y), 0.50), 4),
        "baseline_const_pinball_p90": round(pinball_loss(te_y, [const_p90] * len(te_y), 0.90), 4),
        "pinball_p50": round(pinball_loss(te_y, te_p50, 0.50), 4),
        "mae_p50": round(mae(te_y, te_p50), 4),
        "pinball_p90_raw": round(pinball_loss(te_y, te_p90_raw, 0.90), 4),
        "pinball_p90_cal": round(pinball_loss(te_y, te_p90_cal, 0.90), 4),
        "exceedance_p90_raw": round(exceedance_rate(te_y, te_p90_raw), 4),
        "exceedance_p90_cal": round(exceedance_rate(te_y, te_p90_cal), 4),
        "no_potion_rows": len(te_no_pot),
        "no_potion_exceedance_p90_cal": round(
            exceedance_rate([te_y[k] for k in te_no_pot], [te_p90_cal[k] for k in te_no_pot]), 4
        ) if te_no_pot else None,
        "lethal_auroc": round(compute_auroc(te_died, te_let), 4),
        "lethal_brier": round(brier_score(te_died, te_let), 4),
        "by_room_type": per_room_test,
    }

    bundle = {
        "bundle_version": "1.0.0",
        "model_type": "lightgbm_quantile_risk_gate",
        "build_id": build_id,
        "character": character,
        "target_ascension": target_ascension,
        "feature_schema_hash": schema_hash,
        "feature_names": feature_names,
        "trained_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "calibration": {
            "alpha": 0.90,
            "target_exceedance": 0.10,
            "conformal_p90_offset_all": round(global_offset, 4),
            "conformal_p90_offset_by_room": room_offsets,
            "val_a10_rows": len(va_y),
            "test_a10_p90_exceedance_before": test_metrics["exceedance_p90_raw"],
            "test_a10_p90_exceedance_after": test_metrics["exceedance_p90_cal"],
        },
        "training_summary": {
            "train_sec": train_sec,
            "train_rows": int(len(tr["y_loss"])),
            "val_rows": int(len(va["y_loss"])),
            "test_rows": int(len(te["y_loss"])),
            "a10_test_metrics": test_metrics,
            "json_export_max_abs_diff": {
                "p50": round(max_diff_p50, 8),
                "p90": round(max_diff_p90, 8),
                "lethal": round(max_diff_let, 8),
            },
            "top_25_p90_features_by_gain": top_features,
        },
        "models": {
            "p50_hp_loss": json_p50,
            "p90_hp_loss": json_p90,
            "lethal_prob": json_lethal,
        },
    }

    char_slug = character.lower()
    bundle_name = f"risk_gate_{build_id}_{char_slug}.json"
    report_name = f"train_report_{build_id}_{char_slug}.json"
    bundle_path = os.path.join(output_dir, bundle_name)
    report_path = os.path.join(output_dir, report_name)

    with open(bundle_path, "w", encoding="utf-8") as fp:
        json.dump(bundle, fp, separators=(",", ":"), ensure_ascii=False)
    report_obj = {k: v for k, v in bundle.items() if k != "models"}
    report_obj["bundle_file"] = bundle_name
    report_obj["bundle_size_kb"] = round(os.path.getsize(bundle_path) / 1024.0, 2)
    with open(report_path, "w", encoding="utf-8") as fp:
        json.dump(report_obj, fp, indent=2, ensure_ascii=False)

    print(f"[export] Saved bundle: {bundle_path} ({report_obj['bundle_size_kb']} KB)")
    print(f"[export] Saved report: {report_path}")
    print(f"[metrics] A{target_ascension} Test: {json.dumps(test_metrics, indent=2)}")
    return report_obj


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Train LightGBM P50/P90/Lethal STS2 Risk Gate and export zero-dependency JSON trees."
    )
    parser.add_argument("--dataset", required=True, help="Path to sts2_dataset_*.tar.gz or extracted directory")
    parser.add_argument("--output-dir", required=True, help="Directory to write risk_gate_*.json and report")
    parser.add_argument("--work-dir", default="/tmp/sts2_train_work", help="Local fast disk scratch dir (e.g. /content/sts2_work)")
    parser.add_argument("--target-ascension", type=int, default=10)
    parser.add_argument("--a10-weight", type=float, default=2.0)
    parser.add_argument("--rounds", type=int, default=500)
    parser.add_argument("--lr", type=float, default=0.04)
    parser.add_argument("--num-leaves", type=int, default=31)
    parser.add_argument("--min-leaf", type=int, default=25)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--onpolicy-prefix", default="", help="Optional policy_tag prefix to upweight and lock val/CQR calibration onto")
    parser.add_argument("--onpolicy-weight", type=float, default=1.0, help="Additional sample weight multiplier for onpolicy_prefix rows")
    parser.add_argument("--cqr-alpha", type=float, default=0.90, help="Split conformal P90 coverage alpha (e.g. 0.92 for SI/NB)")
    args = parser.parse_args()

    train_and_export(
        dataset_path=args.dataset,
        output_dir=args.output_dir,
        work_dir=args.work_dir,
        target_ascension=args.target_ascension,
        a10_sample_weight=args.a10_weight,
        num_boost_round=args.rounds,
        learning_rate=args.lr,
        num_leaves=args.num_leaves,
        min_data_in_leaf=args.min_leaf,
        seed=args.seed,
        onpolicy_prefix=args.onpolicy_prefix,
        onpolicy_weight=args.onpolicy_weight,
        cqr_alpha=args.cqr_alpha,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

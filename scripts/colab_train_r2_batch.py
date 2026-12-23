#!/usr/bin/env python3
"""
Google Colab CLI Batch Trainer for Refine 2 (Multi-Character STS2 Models).

Designed to run inside a single short-lived Google Colab VM via `google-colab-cli`:
  1. Unpacks `/content/r2_bundle.tar.gz` (containing trainer scripts + datasets)
  2. Trains 4 Risk Gate models (IRONCLAD, DEFECT, REGENT, NECROBINDER)
  3. Trains 5 Combat Value V_theta(s) models (IRONCLAD, DEFECT, REGENT, NECROBINDER, SILENT — 67-dim universal schema)
  4. Packs all 18 output JSON files into `/content/r2_trained_outputs.tar.gz`
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import time


RG_CHARS = ("ironclad", "defect", "regent", "necrobinder")
CV_CHARS = ("ironclad", "defect", "regent", "necrobinder", "silent")
BUILD_ID = "v0.115.0"


def _run(cmd, label: str) -> None:
    t0 = time.monotonic()
    print(f"\n=== [{label}] {' '.join(cmd)} ===", flush=True)
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    dt = time.monotonic() - t0
    if res.stdout:
        print(res.stdout.rstrip(), flush=True)
    if res.stderr:
        print(res.stderr.rstrip(), flush=True)
    if res.returncode != 0:
        raise RuntimeError(f"[{label}] failed with exit code {res.returncode} after {dt:.1f}s")
    print(f"=== [{label}] DONE in {dt:.1f}s ===", flush=True)


def main() -> int:
    t_start = time.monotonic()
    bundle_path = "/content/r2_bundle.tar.gz"
    work_root = "/content/r2_work"
    out_dir = "/content/r2_out"
    out_tar = "/content/r2_trained_outputs.tar.gz"

    if not os.path.isfile(bundle_path):
        raise FileNotFoundError(f"Missing uploaded bundle: {bundle_path}")

    for d in (work_root, out_dir):
        if os.path.exists(d):
            shutil.rmtree(d)
        os.makedirs(d, exist_ok=True)

    with tarfile.open(bundle_path, "r:gz") as tf:
        tf.extractall(work_root)

    rg_script = os.path.join(work_root, "scripts", "colab_train_risk_gate.py")
    cv_script = os.path.join(work_root, "scripts", "colab_train_combat_value.py")
    ds_dir = os.path.join(work_root, "datasets")

    # 1. Train 4 new Risk Gate models
    for ch in RG_CHARS:
        ds_tar = os.path.join(ds_dir, f"sts2_dataset_v0115_{ch}.tar.gz")
        if not os.path.isfile(ds_tar):
            raise FileNotFoundError(f"Missing Risk Gate dataset: {ds_tar}")
        tmp_rg = os.path.join(work_root, f"tmp_rg_{ch}")
        _run(
            [
                sys.executable,
                rg_script,
                "--dataset", ds_tar,
                "--output-dir", out_dir,
                "--work-dir", tmp_rg,
            ],
            f"RiskGate:{ch.upper()}",
        )

    # 2. Train 5 universal 67-dim Combat Value models
    for ch in CV_CHARS:
        cv_tar = os.path.join(ds_dir, f"sts2_combat_value_v0115_{ch}.tar.gz")
        if not os.path.isfile(cv_tar):
            raise FileNotFoundError(f"Missing Combat Value dataset: {cv_tar}")
        tmp_cv = os.path.join(work_root, f"tmp_cv_{ch}")
        os.makedirs(tmp_cv, exist_ok=True)
        with tarfile.open(cv_tar, "r:gz") as tf:
            tf.extractall(tmp_cv)
        # Locate directory containing manifest.json
        data_dir = tmp_cv
        if not os.path.isfile(os.path.join(data_dir, "manifest.json")):
            for root, _, files in os.walk(tmp_cv):
                if "manifest.json" in files:
                    data_dir = root
                    break
        out_model = os.path.join(out_dir, f"combat_value_{BUILD_ID}_{ch}.json")
        out_report = os.path.join(out_dir, f"combat_value_report_{BUILD_ID}_{ch}.json")
        _run(
            [
                sys.executable,
                cv_script,
                "--data-dir", data_dir,
                "--out-model", out_model,
                "--out-report", out_report,
            ],
            f"CombatValue:{ch.upper()}",
        )

    # 3. Package all output JSONs into one archive
    out_files = sorted(f for f in os.listdir(out_dir) if f.endswith(".json"))
    with tarfile.open(out_tar, "w:gz") as tf:
        for fn in out_files:
            tf.add(os.path.join(out_dir, fn), arcname=fn)

    print("\n================ R2 BATCH TRAINING SUMMARY ================", flush=True)
    for ch in RG_CHARS:
        rp = os.path.join(out_dir, f"train_report_{BUILD_ID}_{ch}.json")
        if os.path.isfile(rp):
            rep = json.load(open(rp, "r", encoding="utf-8"))
            tm = rep.get("test_metrics_a10") or rep.get("test_metrics") or {}
            print(f"  [RG] {ch.upper():12s}: {json.dumps(tm, ensure_ascii=False)}", flush=True)
    for ch in CV_CHARS:
        rp = os.path.join(out_dir, f"combat_value_report_{BUILD_ID}_{ch}.json")
        if os.path.isfile(rp):
            rep = json.load(open(rp, "r", encoding="utf-8"))
            tm_all = (rep.get("test_metrics") or {}).get("all") or {}
            tm_boss = (rep.get("test_metrics") or {}).get("boss") or {}
            print(
                f"  [CV] {ch.upper():12s}: all_MAE_imp={tm_all.get('mae_improvement_pct')}% "
                f"AUROC={tm_all.get('lethal_auroc')} | boss_MAE_imp={tm_boss.get('mae_improvement_pct')}% "
                f"parity_max={rep.get('parity_max_abs_diff')}",
                flush=True,
            )

    print(
        f"\n[OK] Packed {len(out_files)} files -> {out_tar} "
        f"({os.path.getsize(out_tar) / (1024 * 1024):.2f} MB) in {time.monotonic() - t_start:.1f}s",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

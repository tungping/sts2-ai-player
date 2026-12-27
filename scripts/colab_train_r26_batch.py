#!/usr/bin/env python3
"""
R26 Colab T4 Batch Trainer.

Trains all 6 Risk Gate bundles (LightGBM P50/P90/Lethal + CQR), 6 Combat Value bundles
(LightGBM 67-dim V_theta), 1 Synergy Head R6 (5 classic chars), and 1 Advantage Head v6
(6 chars incl. FOOL) from a single clean R26 balanced dataset bundle, then packages all
JSON models and reports into `<out_dir>/r26_trained_outputs.tar.gz`.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tarfile
import time

CHARS = ("ironclad", "silent", "defect", "regent", "necrobinder", "fool")
CQR_ALPHA_BY_CHAR = {
    "ironclad": 0.90,
    "silent": 0.92,
    "defect": 0.90,
    "regent": 0.90,
    "necrobinder": 0.92,
    "fool": 0.90,
}


def run_cmd(cmd: list[str], cwd: str) -> None:
    print(f"\n[RUN] {' '.join(cmd)}", flush=True)
    rc = subprocess.call(cmd, cwd=cwd)
    if rc != 0:
        raise RuntimeError(f"Command failed (rc={rc}): {' '.join(cmd)}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work-root", required=True, help="Extracted r26_bundle root containing scripts/ and datasets/")
    ap.add_argument("--out-dir", required=True, help="Output directory for trained JSONs and r26_trained_outputs.tar.gz")
    ap.add_argument("--build-id", default="v0.115.0")
    ap.add_argument("--cv-rounds", type=int, default=220)
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--syn6-preset", default="v6f")
    args = ap.parse_args()

    t0 = time.time()
    work = os.path.abspath(args.work_root)
    ds_dir = os.path.join(work, "datasets")
    scripts_dir = os.path.join(work, "scripts")
    out = os.path.abspath(args.out_dir)
    os.makedirs(out, exist_ok=True)
    scratch = os.path.join(work, "_scratch")
    os.makedirs(scratch, exist_ok=True)

    summary = {"build_id": args.build_id, "risk_gate": {}, "combat_value": {}, "synergy_head": {}, "syn_v6": {}}

    # 1. 6x Risk Gate
    for ch in CHARS:
        ds = os.path.join(ds_dir, f"sts2_dataset_v0115_{ch}.tar.gz")
        alpha = CQR_ALPHA_BY_CHAR[ch]
        run_cmd([
            sys.executable, os.path.join(scripts_dir, "colab_train_risk_gate.py"),
            "--dataset", ds,
            "--output-dir", out,
            "--work-dir", os.path.join(scratch, f"rg_{ch}"),
            "--target-ascension", "10",
            "--cqr-alpha", str(alpha),
        ], cwd=work)
        rep = os.path.join(out, f"train_report_{args.build_id}_{ch}.json")
        if os.path.exists(rep):
            d = json.load(open(rep, encoding="utf-8"))
            summary["risk_gate"][ch] = d.get("metrics") or {}

    # 2. 6x Combat Value
    for ch in CHARS:
        tar_p = os.path.join(ds_dir, f"sts2_combat_value_v0115_{ch}.tar.gz")
        ext_dir = os.path.join(scratch, f"cv_{ch}")
        os.makedirs(ext_dir, exist_ok=True)
        with tarfile.open(tar_p, "r:gz") as tf:
            tf.extractall(ext_dir)
        out_m = os.path.join(out, f"combat_value_{args.build_id}_{ch}.json")
        out_r = os.path.join(out, f"combat_value_report_{args.build_id}_{ch}.json")
        run_cmd([
            sys.executable, os.path.join(scripts_dir, "colab_train_combat_value.py"),
            "--data-dir", ext_dir,
            "--out-model", out_m,
            "--out-report", out_r,
            "--num-boost-round", str(args.cv_rounds),
        ], cwd=work)
        if os.path.exists(out_r):
            d = json.load(open(out_r, encoding="utf-8"))
            summary["combat_value"][ch] = d.get("metrics") or {}

    # 3. 1x Synergy Head R6 (5 classic chars)
    syn_tar = os.path.join(ds_dir, "sts2_synergy_v0115_all5.tar.gz")
    syn_out = os.path.join(out, "syn")
    os.makedirs(syn_out, exist_ok=True)
    run_cmd([
        sys.executable, os.path.join(scripts_dir, "colab_train_synergy_head.py"),
        "--data-tar", syn_tar,
        "--out-dir", syn_out,
        "--ch-asc-balance-power", "0.5",
        "--calib-p80-bias",
        "--target-syn-std", "1.0",
    ], cwd=work)
    syn_rep = os.path.join(syn_out, f"synergy_head_report_{args.build_id}.json")
    if os.path.exists(syn_rep):
        summary["synergy_head"] = json.load(open(syn_rep, encoding="utf-8"))

    # 4. 1x Advantage Head v6 (all 6 chars)
    v6_tar = os.path.join(ds_dir, "syn_v6_dataset.tar.gz")
    v6_out = os.path.join(out, "syn6")
    os.makedirs(v6_out, exist_ok=True)
    run_cmd([
        sys.executable, os.path.join(scripts_dir, "colab_train_syn_v6.py"),
        "--dataset-tar", v6_tar,
        "--out-root", v6_out,
        "--device", args.device,
        "--preset", args.syn6_preset,
    ], cwd=work)
    v6_sum = os.path.join(v6_out, "summary.json")
    if os.path.exists(v6_sum):
        summary["syn_v6"] = json.load(open(v6_sum, encoding="utf-8"))

    summary["wall_sec"] = round(time.time() - t0, 2)
    sum_path = os.path.join(out, "r26_train_summary.json")
    with open(sum_path, "w", encoding="utf-8") as fp:
        json.dump(summary, fp, indent=2, ensure_ascii=False)

    out_tar = os.path.join(out, "r26_trained_outputs.tar.gz")
    with tarfile.open(out_tar, "w:gz") as tf:
        for root, _, files in os.walk(out):
            for fn in files:
                if fn.endswith(".json"):
                    full = os.path.join(root, fn)
                    tf.add(full, arcname=os.path.relpath(full, out))
    print(f"\n[DONE] Packaged all trained outputs -> {out_tar} ({os.path.getsize(out_tar)/1024:.1f} KB) in {summary['wall_sec']:.1f}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

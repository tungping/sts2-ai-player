#!/usr/bin/env python3
"""
Phase 3 Dataset Builder & Colab Package Exporter (`scripts/build_dataset.py`).

Reads append-only JSONL telemetry produced by `scripts/headless_sampler.py` (and
optionally live client telemetry from `autoplay.py`), encodes every `combat_outcome`
using the canonical 89-dim `sts2_auto/core/feature_encoder.py` + STS2 causal
mechanism table, performs strict **seed-grouped** 80/10/10 train/val/test splitting
(zero cross-split seed leakage), validates zero NaN/Inf/dirty rows, and packages a
self-contained `<100 MB` tarball for Google Colab AI Pro training.

Copyright / Hygiene Guard:
- Packages ONLY derived tabular feature CSVs, split manifests, and metadata JSONs.
- NEVER packages game binaries (`sts2.dll`, `.pck`, or localization dumps).
"""

from __future__ import annotations

import argparse
import collections
import csv
import glob
import hashlib
import json
import math
import os
import sys
import tarfile
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from sts2_auto.core import feature_encoder as fe  # noqa: E402

DEFAULT_MECHANISM_TABLE = os.path.join(
    PROJECT_DIR, "sts2_auto", "data", "mechanisms_v0.115.0_silent.json"
)
DEFAULT_EXPORT_DIR = os.path.join(PROJECT_DIR, ".local", "export")

# Non-feature metadata & label columns included alongside the 89 feature columns
META_AND_LABEL_COLUMNS: List[str] = [
    "row_id",
    "split",
    "build_id",
    "seed",
    "character",
    "ascension",
    "policy_tag",
    "act",
    "floor",
    "room_type",
    "encounter_id",
    "hp_before",
    "max_hp",
    "hp_after",
    "raw_hp_delta",
    "post_combat_heal_est",
    "combat_hp_loss",
    "combat_hp_loss_pct",
    "turns",
    "died",
    "used_any_potion",
    "potions_used_count",
]


def _stable_seed_bucket(seed: str, salt: str = "sts2_p3_split_v1") -> float:
    """Deterministic uniform [0, 1) hash of `seed` so all combats from one run stay together."""
    h = hashlib.sha256(f"{salt}::{seed}".encode("utf-8")).digest()
    val = int.from_bytes(h[:8], "big")
    return val / float(1 << 64)


def assign_seed_splits(
    seeds_by_group: Dict[str, List[str]],
    *,
    train_ratio: float = 0.80,
    val_ratio: float = 0.10,
    salt: str = "sts2_p3_split_v1",
) -> Dict[str, str]:
    """
    Assigns each unique seed deterministically to `train`, `val`, or `test`,
    stratified by `(ascension, policy_tag)` group so A10 validation/test sets are
    cleanly balanced and zero seeds ever leak across splits.
    """
    seed_to_split: Dict[str, str] = {}
    for group_key in sorted(seeds_by_group.keys()):
        uniq = sorted(set(seeds_by_group[group_key]), key=lambda s: _stable_seed_bucket(s, salt))
        n = len(uniq)
        if n == 0:
            continue
        if n < 3:
            for s in uniq:
                seed_to_split[s] = "train"
            continue
        n_val = max(1, int(round(n * val_ratio)))
        n_test = max(1, int(round(n * (1.0 - train_ratio - val_ratio))))
        n_train = max(1, n - n_val - n_test)
        for i, s in enumerate(uniq):
            if i < n_train:
                seed_to_split[s] = "train"
            elif i < n_train + n_val:
                seed_to_split[s] = "val"
            else:
                seed_to_split[s] = "test"
    return seed_to_split


def load_combat_records(
    input_paths: Sequence[str],
    *,
    character_filter: Optional[str] = "SILENT",
    build_id_filter: Optional[str] = None,
    ascension_filter: Optional[int] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Loads and deduplicates `combat_outcome` rows from one or more JSONL files."""
    stats = {
        "files_read": 0,
        "lines_total": 0,
        "macro_skipped": 0,
        "invalid_json": 0,
        "filtered_out": 0,
        "duplicates_dropped": 0,
        "dirty_dropped": 0,
    }
    char_want = str(character_filter or "").upper().strip()
    build_want = str(build_id_filter or "").strip()

    seen_keys = set()
    rows: List[Dict[str, Any]] = []

    for path in input_paths:
        if not os.path.isfile(path):
            continue
        stats["files_read"] += 1
        with open(path, "r", encoding="utf-8") as fp:
            for line in fp:
                s = line.strip()
                if not s:
                    continue
                stats["lines_total"] += 1
                try:
                    rec = json.loads(s)
                except json.JSONDecodeError:
                    stats["invalid_json"] += 1
                    continue
                if not isinstance(rec, dict):
                    stats["dirty_dropped"] += 1
                    continue
                if rec.get("record_type") != "combat_outcome":
                    stats["macro_skipped"] += 1
                    continue
                rec_char = str(rec.get("character") or "").upper().strip()
                if char_want and rec_char != char_want:
                    stats["filtered_out"] += 1
                    continue
                if build_want and str(rec.get("build_id") or "").strip() != build_want:
                    stats["filtered_out"] += 1
                    continue
                if ascension_filter is not None:
                    rec_asc = rec.get("ascension")
                    if rec_asc is None or int(rec_asc) != int(ascension_filter):
                        stats["filtered_out"] += 1
                        continue

                # Basic sanity checks
                hp_before = rec.get("hp_before")
                max_hp = rec.get("max_hp")
                hp_loss = rec.get("combat_hp_loss")
                enc_id = str(rec.get("encounter_id") or "").strip()
                if (
                    hp_before is None
                    or max_hp is None
                    or hp_loss is None
                    or int(max_hp) <= 0
                    or int(hp_loss) < 0
                    or not enc_id
                    or not isinstance(rec.get("deck"), list)
                    or len(rec["deck"]) == 0
                ):
                    stats["dirty_dropped"] += 1
                    continue

                dedup_key = (
                    str(rec.get("seed") or ""),
                    int(rec.get("act") or 1),
                    int(rec.get("floor") or 0),
                    enc_id,
                    int(hp_before),
                    int(rec.get("hp_after") or 0),
                    int(rec.get("turns") or 1),
                )
                if dedup_key in seen_keys:
                    stats["duplicates_dropped"] += 1
                    continue
                seen_keys.add(dedup_key)
                rows.append(rec)

    return rows, stats


def build_dataset_package(
    *,
    input_paths: Sequence[str],
    mechanism_table_path: str,
    output_tar_gz: str,
    character_filter: Optional[str] = "SILENT",
    build_id_filter: Optional[str] = None,
    ascension_filter: Optional[int] = None,
    train_ratio: float = 0.80,
    val_ratio: float = 0.10,
    salt: str = "sts2_p3_split_v1",
) -> Dict[str, Any]:
    """
    Encodes telemetry records into split CSVs + metadata JSON and bundles them into
    a compressed `.tar.gz` archive ready for Google Colab AI Pro training.
    """
    mech_table = fe.load_mechanism_table(mechanism_table_path)
    if not mech_table:
        raise FileNotFoundError(f"Failed to load mechanism table: {mechanism_table_path}")

    rows, load_stats = load_combat_records(
        input_paths,
        character_filter=character_filter,
        build_id_filter=build_id_filter,
        ascension_filter=ascension_filter,
    )
    if not rows:
        raise ValueError("No valid combat_outcome records found in input telemetry files.")

    # Group unique seeds by (ascension, policy_tag) for balanced stratified seed splitting
    seeds_by_group: Dict[str, List[str]] = collections.defaultdict(list)
    for r in rows:
        gkey = f"A{int(r.get('ascension') if r.get('ascension') is not None else -1)}::{r.get('policy_tag') or 'default'}"
        seeds_by_group[gkey].append(str(r["seed"]))

    seed_splits = assign_seed_splits(
        seeds_by_group,
        train_ratio=train_ratio,
        val_ratio=val_ratio,
        salt=salt,
    )

    feature_names = list(fe.FEATURE_NAMES)
    schema_hash = fe.compute_feature_schema_hash()
    all_columns = META_AND_LABEL_COLUMNS + feature_names

    split_rows: Dict[str, List[Dict[str, Any]]] = {"train": [], "val": [], "test": []}
    bad_feature_rows = 0
    encounter_counts: collections.Counter = collections.Counter()
    act_counts: collections.Counter = collections.Counter()
    asc_counts: collections.Counter = collections.Counter()
    room_counts: collections.Counter = collections.Counter()
    policy_counts: collections.Counter = collections.Counter()
    hp_losses_all: List[int] = []
    hp_losses_a10: List[int] = []
    died_count = 0
    potion_used_count = 0

    for idx, rec in enumerate(rows):
        fdict = fe.encode_state_features(
            deck=rec.get("deck") or [],
            relics=rec.get("relics") or [],
            potions=rec.get("potions_before") or [],
            hp=int(rec.get("hp_before") or 0),
            max_hp=max(1, int(rec.get("max_hp") or 70)),
            gold=int(rec.get("gold") or 0),
            act=int(rec.get("act") or 1),
            floor=int(rec.get("floor") or 1),
            ascension=int(rec.get("ascension") if rec.get("ascension") is not None else 10),
            room_type=str(rec.get("room_type") or "monster"),
            encounter_profile={
                "encounter_id": rec.get("encounter_id") or "",
                "enemies": rec.get("enemies") or [],
            },
            mech_table=mech_table,
        )
        vec = fe.feature_dict_to_vector(fdict)
        if len(vec) != len(feature_names) or any(math.isnan(x) or math.isinf(x) for x in vec):
            bad_feature_rows += 1
            continue

        seed_str = str(rec["seed"])
        sp = seed_splits.get(seed_str, "train")
        hp_loss = int(rec["combat_hp_loss"])
        max_hp = max(1, int(rec["max_hp"]))
        asc = int(rec.get("ascension") if rec.get("ascension") is not None else 10)
        act = int(rec.get("act") or 1)
        room = str(rec.get("room_type") or "monster")
        enc_id = str(rec.get("encounter_id") or "")
        pol = str(rec.get("policy_tag") or "unknown")
        pots_used = rec.get("potions_used") or []
        died_flag = 1 if rec.get("died") else 0
        used_pot_flag = 1 if rec.get("used_any_potion") or pots_used else 0

        row_out: Dict[str, Any] = {
            "row_id": idx,
            "split": sp,
            "build_id": str(rec.get("build_id") or "unknown"),
            "seed": seed_str,
            "character": str(rec.get("character") or "SILENT"),
            "ascension": asc,
            "policy_tag": pol,
            "act": act,
            "floor": int(rec.get("floor") or 1),
            "room_type": room,
            "encounter_id": enc_id,
            "hp_before": int(rec.get("hp_before") or 0),
            "max_hp": max_hp,
            "hp_after": int(rec.get("hp_after") or 0),
            "raw_hp_delta": int(rec.get("raw_hp_delta") or 0),
            "post_combat_heal_est": int(rec.get("post_combat_heal_est") or 0),
            "combat_hp_loss": hp_loss,
            "combat_hp_loss_pct": round(hp_loss / float(max_hp), 6),
            "turns": max(1, int(rec.get("turns") or 1)),
            "died": died_flag,
            "used_any_potion": used_pot_flag,
            "potions_used_count": len(pots_used),
        }
        for fname, fval in zip(feature_names, vec):
            row_out[fname] = round(float(fval), 6)

        split_rows[sp].append(row_out)
        encounter_counts[enc_id] += 1
        act_counts[act] += 1
        asc_counts[asc] += 1
        room_counts[room] += 1
        policy_counts[pol] += 1
        hp_losses_all.append(hp_loss)
        if asc == 10:
            hp_losses_a10.append(hp_loss)
        died_count += died_flag
        potion_used_count += used_pot_flag

    # Verify strict zero seed leakage across splits
    split_seed_sets = {
        sp: {r["seed"] for r in srows}
        for sp, srows in split_rows.items()
    }
    overlap_tv = split_seed_sets["train"] & split_seed_sets["val"]
    overlap_tt = split_seed_sets["train"] & split_seed_sets["test"]
    overlap_vt = split_seed_sets["val"] & split_seed_sets["test"]
    if overlap_tv or overlap_tt or overlap_vt:
        raise RuntimeError(
            f"Seed leakage detected across splits: tv={len(overlap_tv)} tt={len(overlap_tt)} vt={len(overlap_vt)}"
        )

    def _quantiles(vals: List[int]) -> Dict[str, Any]:
        if not vals:
            return {"count": 0}
        sv = sorted(vals)
        n = len(sv)
        return {
            "count": n,
            "min": sv[0],
            "p50": sv[n // 2],
            "p75": sv[int(n * 0.75)],
            "p90": sv[int(n * 0.90)],
            "p95": sv[int(n * 0.95)],
            "max": sv[-1],
            "mean": round(sum(sv) / float(n), 3),
        }

    total_rows = sum(len(v) for v in split_rows.values())
    build_ids = sorted({r["build_id"] for srows in split_rows.values() for r in srows})

    manifest: Dict[str, Any] = {
        "dataset_schema_version": "1.0.0",
        "created_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "character": str(character_filter or "ALL").upper(),
        "build_ids": build_ids,
        "primary_build_id": build_ids[-1] if build_ids else "v0.115.0",
        "feature_schema_hash": schema_hash,
        "feature_dim": len(feature_names),
        "feature_names": feature_names,
        "meta_and_label_columns": META_AND_LABEL_COLUMNS,
        "total_rows": total_rows,
        "bad_feature_rows_dropped": bad_feature_rows,
        "load_stats": load_stats,
        "splits": {
            sp: {
                "rows": len(split_rows[sp]),
                "unique_seeds": len(split_seed_sets[sp]),
                "a10_rows": sum(1 for r in split_rows[sp] if r["ascension"] == 10),
                "a10_no_potion_rows": sum(
                    1 for r in split_rows[sp] if r["ascension"] == 10 and r["used_any_potion"] == 0
                ),
            }
            for sp in ("train", "val", "test")
        },
        "distributions": {
            "by_act": {str(k): v for k, v in sorted(act_counts.items())},
            "by_ascension": {str(k): v for k, v in sorted(asc_counts.items())},
            "by_room_type": dict(room_counts),
            "by_policy_tag": dict(policy_counts),
            "unique_encounters": len(encounter_counts),
            "top_20_encounters": encounter_counts.most_common(20),
            "died_rows": died_count,
            "died_rate": round(died_count / float(max(1, total_rows)), 4),
            "used_any_potion_rows": potion_used_count,
            "used_any_potion_rate": round(potion_used_count / float(max(1, total_rows)), 4),
            "hp_loss_all": _quantiles(hp_losses_all),
            "hp_loss_a10": _quantiles(hp_losses_a10),
        },
    }

    # Write stage directory next to output tar.gz and archive cleanly
    out_abs = os.path.abspath(output_tar_gz)
    os.makedirs(os.path.dirname(out_abs), exist_ok=True)
    stage_dir = out_abs[:-7] if out_abs.endswith(".tar.gz") else f"{out_abs}_stage"
    os.makedirs(stage_dir, exist_ok=True)

    written_files: List[str] = []
    for sp in ("train", "val", "test"):
        csv_path = os.path.join(stage_dir, f"{sp}.csv")
        with open(csv_path, "w", encoding="utf-8", newline="") as fp:
            writer = csv.DictWriter(fp, fieldnames=all_columns)
            writer.writeheader()
            writer.writerows(split_rows[sp])
        written_files.append(csv_path)

    manifest_path = os.path.join(stage_dir, "dataset_manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as fp:
        json.dump(manifest, fp, indent=2, ensure_ascii=False)
    written_files.append(manifest_path)

    with tarfile.open(out_abs, "w:gz") as tar:
        for fpath in written_files:
            tar.add(fpath, arcname=os.path.basename(fpath))

    manifest["archive_path"] = out_abs
    manifest["archive_size_bytes"] = os.path.getsize(out_abs)
    manifest["stage_dir"] = stage_dir
    return manifest


def _expand_inputs(patterns: Sequence[str]) -> List[str]:
    paths: List[str] = []
    for p in patterns:
        matched = sorted(glob.glob(p))
        if matched:
            paths.extend(matched)
        elif os.path.isfile(p):
            paths.append(p)
    return sorted(dict.fromkeys(os.path.abspath(x) for x in paths))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build seed-grouped STS2 combat risk dataset tarball for Google Colab training."
    )
    parser.add_argument(
        "--inputs",
        nargs="+",
        required=True,
        help="One or more telemetry JSONL file paths or glob patterns",
    )
    parser.add_argument("--mechanisms", default=DEFAULT_MECHANISM_TABLE)
    parser.add_argument("--character", default="SILENT")
    parser.add_argument("--build-id", default="", help="Optional exact build_id filter (e.g. v0.115.0)")
    parser.add_argument(
        "--ascension",
        type=int,
        default=None,
        help="Optional exact ascension filter (e.g. 10 to prevent A0 rows from diluting A10 Risk Gate calibration)",
    )
    parser.add_argument(
        "--output",
        default=os.path.join(DEFAULT_EXPORT_DIR, "sts2_dataset_v0115_silent.tar.gz"),
    )
    parser.add_argument("--train-ratio", type=float, default=0.80)
    parser.add_argument("--val-ratio", type=float, default=0.10)
    args = parser.parse_args()

    resolved_inputs = _expand_inputs(args.inputs)
    if not resolved_inputs:
        print(f"[ERROR] No input JSONL files matched: {args.inputs}", file=sys.stderr)
        return 1

    manifest = build_dataset_package(
        input_paths=resolved_inputs,
        mechanism_table_path=args.mechanisms,
        output_tar_gz=args.output,
        character_filter=args.character or None,
        build_id_filter=args.build_id or None,
        ascension_filter=args.ascension,
        train_ratio=args.train_ratio,
        val_ratio=args.val_ratio,
    )
    mb = manifest["archive_size_bytes"] / (1024.0 * 1024.0)
    print(f"[build_dataset] Archive created: {manifest['archive_path']} ({mb:.2f} MB)")
    print(
        f"[build_dataset] total_rows={manifest['total_rows']} feature_dim={manifest['feature_dim']} "
        f"schema_hash={manifest['feature_schema_hash']} bad_dropped={manifest['bad_feature_rows_dropped']}"
    )
    print(f"[build_dataset] splits={json.dumps(manifest['splits'])}")
    print(f"[build_dataset] acts={manifest['distributions']['by_act']} asc={manifest['distributions']['by_ascension']} rooms={manifest['distributions']['by_room_type']}")
    print(f"[build_dataset] hp_loss_a10={manifest['distributions']['hp_loss_a10']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

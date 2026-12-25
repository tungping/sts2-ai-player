#!/usr/bin/env python3
"""
Builds a seed-grouped, zero-leakage per-turn combat value dataset for Colab V_theta training.

Reads `combat_turn_snapshot` JSONL files emitted by `scripts/headless_sampler.py --record-turns`,
encodes every turn snapshot with the canonical `combat_value.encode_turn_state_features`
(exact 61-dim train/serve schema), deduplicates by `(seed, combat_idx, round_num)`, splits
80/10/10 strictly by `seed`, and packages a compact `.tar.gz` bundle (zero game binaries)
ready for Google Drive / Colab AI Pro.
"""

from __future__ import annotations

import argparse
import csv
import glob
import hashlib
import json
import os
import sys
import tarfile
from collections import Counter
from typing import Any, Dict, List, Sequence, Tuple

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from sts2_auto.core import combat_value as cv  # noqa: E402

LABEL_COLUMNS = ("rem_hp_loss", "died", "rem_turns")
META_COLUMNS = ("seed", "combat_idx", "act", "floor", "ascension", "round_num", "room_type", "encounter_id", "policy_tag")


def assign_seed_split(seed: str, train_ratio: float = 0.80, val_ratio: float = 0.10) -> str:
    h = int(hashlib.sha256(str(seed).encode("utf-8")).hexdigest()[:8], 16) / float(0xFFFFFFFF)
    if h < train_ratio:
        return "train"
    if h < (train_ratio + val_ratio):
        return "val"
    return "test"


def load_turn_records(
    paths: Sequence[str],
    *,
    character: str = "SILENT",
    build_id: str = "v0.115.0",
    ascension_filter: Optional[int] = None,
) -> List[Dict[str, Any]]:
    char_u = str(character or "").upper().strip()
    bid = str(build_id or "").strip()
    seen = set()
    rows: List[Dict[str, Any]] = []

    for p in paths:
        if not os.path.isfile(p):
            continue
        with open(p, "r", encoding="utf-8") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("record_type") != "combat_turn_snapshot":
                    continue
                if char_u and char_u != "ALL" and str(rec.get("character") or "").upper() != char_u:
                    continue
                if bid and str(rec.get("build_id") or "") != bid:
                    continue
                snap = rec.get("snapshot")
                if not isinstance(snap, dict):
                    continue
                if ascension_filter is not None:
                    snap_asc = snap.get("ascension")
                    if snap_asc is None or int(snap_asc) != int(ascension_filter):
                        continue
                dedup_key = (str(rec.get("seed") or ""), int(rec.get("combat_idx") or 0), int(snap.get("round_num") or 0))
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                rows.append(rec)
    return rows


def build_dataset_directory(
    jsonl_paths: Sequence[str],
    out_dir: str,
    *,
    character: str = "SILENT",
    build_id: str = "v0.115.0",
    ascension_filter: Optional[int] = None,
    tar_path: str = "",
) -> Dict[str, Any]:
    records = load_turn_records(
        jsonl_paths,
        character=character,
        build_id=build_id,
        ascension_filter=ascension_filter,
    )
    if not records:
        raise ValueError("No matching combat_turn_snapshot records found.")

    os.makedirs(out_dir, exist_ok=True)
    feat_names = list(cv.COMBAT_VALUE_FEATURE_NAMES)
    header = list(META_COLUMNS) + feat_names + list(LABEL_COLUMNS)

    splits: Dict[str, List[List[Any]]] = {"train": [], "val": [], "test": []}
    seed_sets: Dict[str, set] = {"train": set(), "val": set(), "test": set()}
    act_counts: Counter = Counter()
    room_counts: Counter = Counter()
    asc_counts: Counter = Counter()
    died_counts: Counter = Counter()

    for rec in records:
        snap = rec["snapshot"]
        fdict = cv.encode_turn_state_features(
            act=int(snap.get("act") or 1),
            floor=int(snap.get("floor") or 1),
            ascension=int(snap.get("ascension") if snap.get("ascension") is not None else 10),
            round_num=int(snap.get("round_num") or 1),
            room_type=str(snap.get("room_type") or "monster"),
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
        seed = str(rec.get("seed") or "")
        sp = assign_seed_split(seed)
        seed_sets[sp].add(seed)

        rem_loss = max(0.0, float(rec.get("rem_hp_loss") or 0.0))
        died = 1 if rec.get("died") else 0
        rem_turns = max(1, int(rec.get("rem_turns") or 1))

        act_counts[int(snap.get("act") or 1)] += 1
        room_counts[str(snap.get("room_type") or "monster").lower()] += 1
        asc_counts[int(snap.get("ascension") if snap.get("ascension") is not None else 10)] += 1
        died_counts[died] += 1

        row = [
            seed,
            int(rec.get("combat_idx") or 0),
            int(snap.get("act") or 1),
            int(snap.get("floor") or 1),
            int(snap.get("ascension") if snap.get("ascension") is not None else 10),
            int(snap.get("round_num") or 1),
            str(snap.get("room_type") or "monster").lower(),
            str(snap.get("encounter_id") or ""),
            str(rec.get("policy_tag") or ""),
        ] + vec + [rem_loss, died, rem_turns]
        splits[sp].append(row)

    for sp_name, rows in splits.items():
        csv_p = os.path.join(out_dir, f"{sp_name}.csv")
        with open(csv_p, "w", encoding="utf-8", newline="") as fp:
            w = csv.writer(fp)
            w.writerow(header)
            w.writerows(rows)

    manifest = {
        "dataset_type": "combat_turn_value_v1",
        "build_id": str(build_id),
        "character": str(character).upper(),
        "feature_schema_hash": cv.compute_combat_value_schema_hash(),
        "feature_count": len(feat_names),
        "feature_names": feat_names,
        "meta_columns": list(META_COLUMNS),
        "label_columns": list(LABEL_COLUMNS),
        "split_rows": {k: len(v) for k, v in splits.items()},
        "split_unique_seeds": {k: len(v) for k, v in seed_sets.items()},
        "total_rows": len(records),
        "act_distribution": {str(k): int(v) for k, v in sorted(act_counts.items())},
        "room_distribution": dict(room_counts),
        "ascension_distribution": {str(k): int(v) for k, v in sorted(asc_counts.items())},
        "died_rate": round(died_counts[1] / max(1, len(records)), 4),
    }
    man_path = os.path.join(out_dir, "manifest.json")
    with open(man_path, "w", encoding="utf-8") as fp:
        json.dump(manifest, fp, indent=2, ensure_ascii=False)

    if tar_path:
        os.makedirs(os.path.dirname(os.path.abspath(tar_path)), exist_ok=True)
        with tarfile.open(tar_path, "w:gz") as tf:
            for fname in ("manifest.json", "train.csv", "val.csv", "test.csv"):
                tf.add(os.path.join(out_dir, fname), arcname=fname)
        manifest["tar_path"] = tar_path
        manifest["tar_size_bytes"] = os.path.getsize(tar_path)

    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Package per-turn combat value dataset for Colab training.")
    parser.add_argument("--inputs", nargs="+", required=True, help="Input JSONL file(s) or glob patterns")
    parser.add_argument("--out-dir", required=True, help="Output directory for train/val/test CSV + manifest")
    parser.add_argument("--tar-out", default="", help="Optional output .tar.gz path")
    parser.add_argument("--character", default="SILENT")
    parser.add_argument("--build-id", default="v0.115.0")
    parser.add_argument(
        "--ascension",
        type=int,
        default=None,
        help="Optional exact ascension filter (e.g. 10 to keep Combat Value V_theta pure A10)",
    )
    args = parser.parse_args()

    resolved: List[str] = []
    for pat in args.inputs:
        matches = sorted(glob.glob(pat))
        if matches:
            resolved.extend(matches)
        elif os.path.isfile(pat):
            resolved.append(pat)

    manifest = build_dataset_directory(
        resolved,
        args.out_dir,
        character=args.character,
        build_id=args.build_id,
        ascension_filter=args.ascension,
        tar_path=args.tar_out,
    )
    print(json.dumps(manifest, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

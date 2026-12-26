#!/usr/bin/env python3
"""
Refine 4 Multi-Character Trajectory Dataset Builder (`scripts/build_synergy_dataset.py`).

Reads append-only JSONL telemetry from all 5 STS2 characters (`IRONCLAD`, `SILENT`,
`DEFECT`, `REGENT`, `NECROBINDER`), reconstructs run-level long-horizon trajectory
targets (`future_floors`, `cleared_current_act`, `future_avg_hp_loss`), encodes
every state's `deck ∪ relics` into deduplicated 58-dim pure-attribute tokens via
`sts2_auto/core/synergy_head.py`, splits strictly by `(character, seed)` (80/10/10,
zero cross-split seed leakage, NEVER touching blind `ab_*` dirs), and exports a
compact `.tar.gz` ready for Colab L4 GPU Set-Attention training.
"""

from __future__ import annotations

import argparse
import collections
import glob
import hashlib
import json
import math
import os
import sys
import tarfile
import time
from typing import Any, Dict, List, Sequence, Tuple

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from sts2_auto.core import feature_encoder as fe  # noqa: E402
from sts2_auto.core import synergy_head as sh     # noqa: E402

DEFAULT_TELEMETRY_MAP: Dict[str, List[str]] = {
    "IRONCLAD": [os.path.join(PROJECT_DIR, ".local", "telemetry", "r2_ironclad", "w*.jsonl")],
    "SILENT": [
        os.path.join(PROJECT_DIR, ".local", "telemetry", "refine1b_cv_silent", "w*.jsonl"),
        os.path.join(PROJECT_DIR, ".local", "telemetry", "phase3_silent_v0115", "w*.jsonl"),
    ],
    "DEFECT": [os.path.join(PROJECT_DIR, ".local", "telemetry", "r2_defect", "w*.jsonl")],
    "REGENT": [os.path.join(PROJECT_DIR, ".local", "telemetry", "r2_regent", "w*.jsonl")],
    "NECROBINDER": [os.path.join(PROJECT_DIR, ".local", "telemetry", "r2_necrobinder", "w*.jsonl")],
}


def _seed_bucket(seed_key: str, salt: str = "sts2_r4_synergy_v1") -> float:
    h = hashlib.sha256(f"{salt}::{seed_key}".encode("utf-8")).digest()
    return int.from_bytes(h[:8], "big") / float(1 << 64)


def assign_splits(
    grouped_seeds: Dict[str, List[str]],
    *,
    train_ratio: float = 0.80,
    val_ratio: float = 0.10,
) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for gkey in sorted(grouped_seeds.keys()):
        uniq = sorted(set(grouped_seeds[gkey]), key=_seed_bucket)
        n = len(uniq)
        if n < 3:
            for s in uniq:
                out[s] = "train"
            continue
        n_val = max(1, int(round(n * val_ratio)))
        n_test = max(1, int(round(n * (1.0 - train_ratio - val_ratio))))
        n_train = max(1, n - n_val - n_test)
        for i, s in enumerate(uniq):
            out[s] = "train" if i < n_train else ("val" if i < n_train + n_val else "test")
    return out


def build_synergy_dataset(
    *,
    output_tar_gz: str,
    build_id: str = "v0.115.0",
    telemetry_map: Dict[str, List[str]] = DEFAULT_TELEMETRY_MAP,
    max_tokens: int = 44,
) -> Dict[str, Any]:
    t0 = time.time()
    mech_tables: Dict[str, Dict[str, Any]] = {}
    token_caches: Dict[str, Dict[str, Tuple[float, ...]]] = {}
    for ch in sh.CHARACTER_VOCAB:
        mpath = os.path.join(PROJECT_DIR, "sts2_auto", "data", f"mechanisms_{build_id}_{ch.lower()}.json")
        tbl = fe.load_mechanism_table(mpath)
        if not tbl:
            raise FileNotFoundError(f"Missing mechanism table: {mpath}")
        mech_tables[ch] = tbl
        token_caches[ch] = {}

    # 1. Load all combat_outcome trajectories grouped by (character, seed)
    runs: Dict[Tuple[str, str], List[Dict[str, Any]]] = collections.defaultdict(list)
    seen_combats = set()
    files_read = 0

    for ch, patterns in telemetry_map.items():
        files = sorted({f for pat in patterns for f in glob.glob(pat)})
        for fpath in files:
            files_read += 1
            with open(fpath, "r", encoding="utf-8") as fp:
                for line in fp:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        rec = json.loads(s)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict) or rec.get("record_type") != "combat_outcome":
                        continue
                    rchar = str(rec.get("character") or "").upper().strip()
                    if rchar != ch:
                        continue
                    if not isinstance(rec.get("deck"), list) or not rec["deck"]:
                        continue
                    seed = str(rec.get("seed") or "").strip()
                    if not seed:
                        continue
                    fl = int(rec.get("floor") or 1)
                    act = int(rec.get("act") or 1)
                    dedup = (ch, seed, act, fl, str(rec.get("encounter_id") or ""), int(rec.get("hp_before") or 0))
                    if dedup in seen_combats:
                        continue
                    seen_combats.add(dedup)
                    runs[(ch, seed)].append(rec)

    if not runs:
        raise ValueError("No valid trajectory runs loaded.")

    # 2. Stratified seed-grouped 80/10/10 split by (character, ascension, policy_tag)
    grouped_seeds: Dict[str, List[str]] = collections.defaultdict(list)
    for (ch, seed), recs in runs.items():
        asc = int(recs[0].get("ascension") if recs[0].get("ascension") is not None else 10)
        pol = str(recs[0].get("policy_tag") or "default")
        grouped_seeds[f"{ch}::A{asc}::{pol}"].append(f"{ch}::{seed}")

    split_map = assign_splits(grouped_seeds)

    # 3. Compute run-level future targets and encode compact unique-token records
    split_records: Dict[str, List[Dict[str, Any]]] = {"train": [], "val": [], "test": []}
    char_counts = collections.Counter()
    split_seed_sets: Dict[str, set] = {"train": set(), "val": set(), "test": set()}
    token_lens: List[int] = []

    for (ch, seed), recs in runs.items():
        recs.sort(key=lambda r: (int(r.get("act") or 1), int(r.get("floor") or 1)))
        max_act = max(int(r.get("act") or 1) for r in recs)
        final_rec = recs[-1]
        final_floor = int(final_rec.get("floor") or 1)
        final_died = bool(final_rec.get("died"))
        final_is_boss = str(final_rec.get("room_type") or "").lower() == "boss"
        if any("run_won" in r for r in recs):
            victory = any(bool(r.get("run_won")) for r in recs)
        else:
            victory = (max_act >= 3) and final_is_boss and (not final_died)
        eff_final_floor = final_floor + (5 if victory else 0)

        sk = f"{ch}::{seed}"
        sp = split_map.get(sk, "train")
        split_seed_sets[sp].add(sk)

        # Precompute suffix mean combat_hp_loss
        hp_losses = [max(0.0, float(r.get("combat_hp_loss") or 0.0)) for r in recs]
        n_c = len(recs)
        suffix_sum = [0.0] * (n_c + 1)
        for i in range(n_c - 1, -1, -1):
            suffix_sum[i] = suffix_sum[i + 1] + hp_losses[i]

        tbl = mech_tables[ch]
        tcache = token_caches[ch]

        for i, rec in enumerate(recs):
            act = int(rec.get("act") or 1)
            fl = int(rec.get("floor") or 1)
            asc = int(rec.get("ascension") if rec.get("ascension") is not None else 10)
            hp = int(rec.get("hp_before") or 0)
            max_hp = max(1, int(rec.get("max_hp") or 70))
            gold = int(rec.get("gold") or 0)
            deck = rec.get("deck") or []
            relics = rec.get("relics") or []
            potions = rec.get("potions_before") or []

            future_floors = float(max(0, min(48, eff_final_floor - fl)))
            cleared_act = 1 if (max_act > act or (act == max_act and final_is_boss and not final_died)) else 0
            rem_combats = max(1, n_c - i)
            future_avg_hp_loss = min(50.0, suffix_sum[i] / float(rem_combats))

            tokens = sh.encode_entity_multiset(deck, relics, mech_table=tbl, token_cache=tcache)
            if len(tokens) > max_tokens:
                tokens = tokens[:max_tokens]
            token_lens.append(len(tokens))

            deck_ctx, run_ctx = sh.encode_contexts(
                character=ch,
                act=act,
                floor=fl,
                ascension=asc,
                deck_size=len(deck),
                relic_count=len(relics),
                hp=hp,
                max_hp=max_hp,
                gold=gold,
                potion_count=sum(1 for p in potions if p),
            )

            # Group key for within-stratum pairwise ranking loss
            floor_bucket = fl // 4
            rank_group = f"{ch}:{act}:{floor_bucket}:{asc}"

            split_records[sp].append({
                "rid": sk,
                "ch": sh.CHARACTER_VOCAB.index(ch),
                "act": act,
                "fl": fl,
                "asc": asc,
                "rg": rank_group,
                "dc": deck_ctx,
                "rc": run_ctx,
                "tok": tokens,
                "y_ff": round(future_floors, 2),
                "y_ca": cleared_act,
                "y_hl": round(future_avg_hp_loss, 3),
            })
            char_counts[ch] += 1

    # Verify zero cross-split seed leakage
    assert not (split_seed_sets["train"] & split_seed_sets["val"])
    assert not (split_seed_sets["train"] & split_seed_sets["test"])
    assert not (split_seed_sets["val"] & split_seed_sets["test"])

    work_dir = output_tar_gz[:-7] if output_tar_gz.endswith(".tar.gz") else output_tar_gz + "_dir"
    os.makedirs(work_dir, exist_ok=True)
    for sp, rows in split_records.items():
        out_p = os.path.join(work_dir, f"{sp}.jsonl")
        with open(out_p, "w", encoding="utf-8") as fp:
            for r in rows:
                fp.write(json.dumps(r, separators=(",", ":")) + "\n")

    token_lens.sort()
    meta = {
        "build_id": build_id,
        "schema_version": sh.SYNERGY_SCHEMA_VERSION,
        "schema_hash": sh.compute_synergy_schema_hash(),
        "entity_dim": sh.ENTITY_DIM,
        "deck_ctx_dim": sh.DECK_CTX_DIM,
        "run_ctx_dim": sh.RUN_CTX_DIM,
        "characters": list(sh.CHARACTER_VOCAB),
        "max_tokens": max_tokens,
        "files_read": files_read,
        "total_runs": len(runs),
        "total_states": sum(len(v) for v in split_records.values()),
        "split_rows": {k: len(v) for k, v in split_records.items()},
        "split_runs": {k: len(v) for k, v in split_seed_sets.items()},
        "char_states": dict(char_counts),
        "token_len_p50": token_lens[len(token_lens) // 2],
        "token_len_p95": token_lens[int(0.95 * len(token_lens))],
        "token_len_max": token_lens[-1],
        "build_seconds": round(time.time() - t0, 2),
    }
    meta_path = os.path.join(work_dir, "metadata.json")
    with open(meta_path, "w", encoding="utf-8") as fp:
        json.dump(meta, fp, indent=2)

    os.makedirs(os.path.dirname(os.path.abspath(output_tar_gz)), exist_ok=True)
    with tarfile.open(output_tar_gz, "w:gz") as tar:
        for fname in ("train.jsonl", "val.jsonl", "test.jsonl", "metadata.json"):
            tar.add(os.path.join(work_dir, fname), arcname=fname)

    meta["tar_size_mb"] = round(os.path.getsize(output_tar_gz) / (1024.0 * 1024.0), 2)
    return meta


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Build Refine 4 multi-character Set-Attention trajectory dataset")
    parser.add_argument(
        "--out",
        default=os.path.join(PROJECT_DIR, ".local", "export", "sts2_synergy_v0115_all5.tar.gz"),
        help="Output .tar.gz path",
    )
    parser.add_argument("--build-id", default="v0.115.0")
    parser.add_argument(
        "--telemetry-dir",
        default="",
        help="Optional root dir containing per-character subdirs (<dir>/<char_lower>/*.jsonl) or flat *.jsonl",
    )
    args = parser.parse_args(argv)
    tmap = DEFAULT_TELEMETRY_MAP
    if args.telemetry_dir:
        root = os.path.abspath(args.telemetry_dir)
        tmap = {}
        for ch in sh.CHARACTER_VOCAB:
            sub = os.path.join(root, ch.lower())
            flat_ch = os.path.join(root, f"combats_{ch.lower()}.jsonl")
            if os.path.isfile(flat_ch):
                tmap[ch] = [flat_ch]
            elif os.path.isdir(sub):
                tmap[ch] = [os.path.join(sub, "*.jsonl")]
            else:
                tmap[ch] = [os.path.join(root, "*.jsonl")]
    meta = build_synergy_dataset(output_tar_gz=args.out, build_id=args.build_id, telemetry_map=tmap)
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

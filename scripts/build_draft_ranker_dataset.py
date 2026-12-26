#!/usr/bin/env python3
"""
Build 6-character Human-Prior Listwise Draft Ranker dataset from converted
Spire Codex v0.115.0 `card_choices_<char>.jsonl` streams.

Splits strictly by `(character, seed)` (80/10/10, zero cross-split leakage) and
packages compact integer-indexed JSONL + vocab metadata into a `.tar.gz` ready
for Colab GPU training (`scripts/colab_train_draft_ranker.py`).
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import sys
import tarfile
import time
from typing import Any, Dict, List

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from sts2_auto.core import draft_ranker as dr  # noqa: E402


def _seed_bucket(seed_key: str, salt: str = "sts2_r13_ranker_v1") -> float:
    h = hashlib.sha256(f"{salt}::{seed_key}".encode("utf-8")).digest()
    return int.from_bytes(h[:8], "big") / float(1 << 64)


def _assign_splits(grouped_seeds: Dict[str, List[str]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for gkey in sorted(grouped_seeds.keys()):
        uniq = sorted(set(grouped_seeds[gkey]), key=_seed_bucket)
        n = len(uniq)
        if n < 3:
            for s in uniq:
                out[s] = "train"
            continue
        n_val = max(1, int(round(n * 0.10)))
        n_test = max(1, int(round(n * 0.10)))
        n_train = max(1, n - n_val - n_test)
        for i, s in enumerate(uniq):
            out[s] = "train" if i < n_train else ("val" if i < n_train + n_val else "test")
    return out


def build_dataset(
    *,
    converted_dir: str,
    catalog_path: str,
    out_tar_gz: str,
    build_id: str = "v0.115.0",
    max_per_char_runs: int = 0,
) -> Dict[str, Any]:
    t0 = time.monotonic()
    with open(catalog_path, "r", encoding="utf-8") as fp:
        cat = json.load(fp)
    card_meta: Dict[str, Dict[str, Any]] = {}
    card_vocab: Dict[str, int] = {"<UNK>": 0}
    for c in sorted(cat.get("cards") or [], key=lambda x: str(x.get("id") or "")):
        cid = dr._norm_id(c.get("id"))
        if not cid:
            continue
        card_vocab[cid] = len(card_vocab)
        card_meta[cid] = {"type": str(c.get("type") or ""), "rarity": str(c.get("rarity") or "")}

    relic_vocab: Dict[str, int] = {"<UNK>": 0}
    for rl in sorted(cat.get("relics") or [], key=lambda x: str(x.get("id") or "")):
        rid = dr._norm_id(rl.get("id"))
        if rid and rid not in relic_vocab:
            relic_vocab[rid] = len(relic_vocab)

    # First pass: assign deterministic splits per (character, ascension_bucket, win)
    grouped_seeds: Dict[str, List[str]] = collections.defaultdict(list)
    seen_runs: Dict[str, set] = collections.defaultdict(set)
    allowed_seeds: set = set()

    for ch in dr.CHARACTER_VOCAB:
        path = os.path.join(converted_dir, f"card_choices_{ch.lower()}.jsonl")
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Missing converted choices file: {path}")
        with open(path, "r", encoding="utf-8") as fp:
            for line in fp:
                r = json.loads(line)
                sk = f"{ch}::{r['seed']}"
                if sk in seen_runs[ch]:
                    continue
                if max_per_char_runs > 0 and len(seen_runs[ch]) >= max_per_char_runs:
                    continue
                seen_runs[ch].add(sk)
                allowed_seeds.add(sk)
                asc = int(r.get("ascension") or 0)
                asc_b = "A10" if asc == 10 else ("A0" if asc == 0 else "A1-9")
                win_b = 1 if r.get("run_won") else 0
                grouped_seeds[f"{ch}::{asc_b}::W{win_b}"].append(sk)

    split_map = _assign_splits(grouped_seeds)
    work_dir = out_tar_gz[:-7] if out_tar_gz.endswith(".tar.gz") else out_tar_gz + "_dir"
    os.makedirs(work_dir, exist_ok=True)
    fps = {sp: open(os.path.join(work_dir, f"{sp}.jsonl"), "w", encoding="utf-8") for sp in ("train", "val", "test")}
    split_rows = collections.Counter()
    split_win_a10_rows = collections.Counter()
    char_rows = collections.Counter()
    skip_rows = 0

    try:
        for ch in dr.CHARACTER_VOCAB:
            ch_idx = dr.CHARACTER_VOCAB.index(ch)
            path = os.path.join(converted_dir, f"card_choices_{ch.lower()}.jsonl")
            with open(path, "r", encoding="utf-8") as fp:
                for line in fp:
                    r = json.loads(line)
                    sk = f"{ch}::{r['seed']}"
                    if sk not in allowed_seeds:
                        continue
                    sp = split_map.get(sk, "train")
                    cands_raw = r.get("candidates") or []
                    if len(cands_raw) < 2 or len(cands_raw) > 5:
                        continue
                    picked = int(r.get("picked_idx", -1))
                    if picked >= len(cands_raw) or picked < -1:
                        continue
                    if picked == -1:
                        skip_rows += 1

                    # Deduplicate deck into [card_idx, upg_flag, ench_flag, copy_count]
                    counts: Dict[str, int] = {}
                    deck_map: Dict[tuple, int] = {}
                    for c in (r.get("deck") or []):
                        cid = dr._norm_id(c.get("id"))
                        if not cid:
                            continue
                        counts[cid] = counts.get(cid, 0) + 1
                        key = (
                            card_vocab.get(cid, 0),
                            1 if c.get("upgraded") else 0,
                            1 if c.get("enchantment") else 0,
                        )
                        deck_map[key] = deck_map.get(key, 0) + 1
                    deck_toks = [[k[0], k[1], k[2], mult] for k, mult in deck_map.items()]
                    rel_ids = [relic_vocab.get(dr._norm_id(rl), 0) for rl in (r.get("relics") or []) if rl]
                    cands = [
                        [
                            card_vocab.get(dr._norm_id(c.get("id")), 0),
                            1 if c.get("upgraded") else 0,
                            1 if c.get("enchantment") else 0,
                            counts.get(dr._norm_id(c.get("id")), 0),
                        ]
                        for c in cands_raw
                    ]
                    asc = int(r.get("ascension") or 0)
                    win = 1 if r.get("run_won") else 0
                    acts_clr = int(r.get("run_acts_cleared") or 0)
                    ctx = dr.encode_ctx(
                        character=ch,
                        act=int(r.get("act") or 1),
                        floor=int(r.get("floor") or 1),
                        ascension=asc,
                        deck_size=len(r.get("deck") or []),
                        relic_count=len(r.get("relics") or []),
                        hp=int(r.get("hp") or 50),
                        max_hp=int(r.get("max_hp") or 70),
                        gold=int(r.get("gold") or 0),
                        room_type=str(r.get("room_type") or "monster"),
                    )
                    # Compact row format
                    row = {
                        "ch": ch_idx,
                        "asc": asc,
                        "win": win,
                        "aclr": acts_clr,
                        "ctx": ctx,
                        "d": deck_toks,
                        "r": rel_ids,
                        "c": cands,
                        "y": picked,  # 0..k-1 or -1 for SKIP
                    }
                    fps[sp].write(json.dumps(row, separators=(",", ":")) + "\n")
                    split_rows[sp] += 1
                    char_rows[ch] += 1
                    if asc == 10 and win == 1:
                        split_win_a10_rows[sp] += 1
    finally:
        for fp in fps.values():
            fp.close()

    meta = {
        "build_id": build_id,
        "schema_version": dr.DRAFT_RANKER_SCHEMA_VERSION,
        "schema_hash": dr.compute_ranker_schema_hash(),
        "characters": list(dr.CHARACTER_VOCAB),
        "ctx_dim": dr.CTX_DIM,
        "extra_card_dim": dr.EXTRA_CARD_DIM,
        "card_vocab": card_vocab,
        "relic_vocab": relic_vocab,
        "card_meta": card_meta,
        "split_rows": dict(split_rows),
        "split_win_a10_rows": dict(split_win_a10_rows),
        "char_rows": dict(char_rows),
        "skip_rows": skip_rows,
        "total_runs": len(allowed_seeds),
        "build_seconds": round(time.monotonic() - t0, 2),
    }
    meta_path = os.path.join(work_dir, "metadata.json")
    with open(meta_path, "w", encoding="utf-8") as fp:
        json.dump(meta, fp, separators=(",", ":"))

    os.makedirs(os.path.dirname(os.path.abspath(out_tar_gz)), exist_ok=True)
    with tarfile.open(out_tar_gz, "w:gz") as tar:
        for fn in ("train.jsonl", "val.jsonl", "test.jsonl", "metadata.json"):
            tar.add(os.path.join(work_dir, fn), arcname=fn)

    summary = {k: v for k, v in meta.items() if k not in ("card_vocab", "relic_vocab", "card_meta")}
    summary["card_vocab_size"] = len(card_vocab)
    summary["relic_vocab_size"] = len(relic_vocab)
    summary["tar_size_mb"] = round(os.path.getsize(out_tar_gz) / 1048576.0, 2)
    print(json.dumps(summary, indent=2))
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--converted-dir", default=".local/external_data/converted")
    ap.add_argument("--catalog", default=".local/catalog_v0.115.0.json")
    ap.add_argument("--out", default=".local/export/sts2_draft_ranker_v0115_all6.tar.gz")
    ap.add_argument("--build-id", default="v0.115.0")
    ap.add_argument("--max-per-char-runs", type=int, default=0)
    args = ap.parse_args()
    build_dataset(
        converted_dir=args.converted_dir,
        catalog_path=args.catalog,
        out_tar_gz=args.out,
        build_id=args.build_id,
        max_per_char_runs=args.max_per_char_runs,
    )


if __name__ == "__main__":
    main()

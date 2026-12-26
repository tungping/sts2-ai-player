#!/usr/bin/env python3
"""
Build 6-character Human-Prior Listwise Draft Ranker dataset (v2) from one or more
converted Spire Codex `card_choices_<char>.jsonl` directories.

Supports cross-patch expansion (`IRONCLAD`, `SILENT`, `DEFECT`, `REGENT` ONLY from
old patches; all 6 chars from `v0.115.0`), colorless/event rewards, and `shop_buy`
conditional choices (`mask_skip=1`). `val.jsonl` and `test.jsonl` are ALWAYS drawn
strictly from `eval_eligible=1` (`v0.115.0`) splits by `(character, seed)`.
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
from typing import Any, Dict, List, Optional, Tuple

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from sts2_auto.core import draft_ranker as dr  # noqa: E402

SRC_TO_ID = {
    "combat": 0,
    "event_reward": 1,
    "ancient_reward": 1,
    "shop_buy": 2,
}
SRC_WEIGHT_MULT = {
    0: 1.00,  # combat free reward (primary target)
    1: 0.90,  # event/ancient free reward
    2: 0.55,  # shop_buy conditional choice (no skip negative)
}
OLD_PATCH_ALLOWED_CHARS = frozenset({"IRONCLAD", "SILENT", "DEFECT", "REGENT"})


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


def _parse_source(spec: str) -> Tuple[str, float, bool]:
    parts = spec.split(":")
    if len(parts) == 1:
        return parts[0], 1.0, True
    if len(parts) == 2:
        return parts[0], float(parts[1]), True
    return parts[0], float(parts[1]), parts[2].strip() not in ("0", "false", "False")


def build_dataset(
    *,
    sources: List[Tuple[str, float, bool]],
    catalog_path: str,
    out_tar_gz: str,
    build_id: str = "v0.115.0",
    max_per_char_runs: int = 0,
    max_old_per_char_runs: int = 0,
    colorless_boost: float = 1.25,
    exclude_sources: Optional[set] = None,
) -> Dict[str, Any]:
    t0 = time.monotonic()
    excl = {s.strip() for s in (exclude_sources or set()) if s.strip()}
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

    # Pass 1: collect eval-eligible seeds (strictly v0.115.0) and split 80/10/10
    grouped_seeds: Dict[str, List[str]] = collections.defaultdict(list)
    eval_seen_runs: Dict[str, set] = collections.defaultdict(set)
    eval_allowed_seeds: set = set()
    eval_raw_seed_tokens: set = set()

    for sdir, _sw, eval_ok in sources:
        if not eval_ok:
            continue
        for ch in dr.CHARACTER_VOCAB:
            path = os.path.join(sdir, f"card_choices_{ch.lower()}.jsonl")
            if not os.path.isfile(path):
                continue
            with open(path, "r", encoding="utf-8") as fp:
                for line in fp:
                    r = json.loads(line)
                    sk = f"{ch}::{r['seed']}"
                    if sk in eval_seen_runs[ch]:
                        continue
                    if max_per_char_runs > 0 and len(eval_seen_runs[ch]) >= max_per_char_runs:
                        continue
                    eval_seen_runs[ch].add(sk)
                    eval_allowed_seeds.add(sk)
                    # Track underlying seed stem so old-patch identical seed can never leak into val/test
                    parts = str(r["seed"]).split("_")
                    if len(parts) >= 3:
                        eval_raw_seed_tokens.add(f"{ch}::{parts[2]}")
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
    train_src_rows = collections.Counter()
    val_src_rows = collections.Counter()
    colorless_rows = collections.Counter()
    old_patch_char_rows = collections.Counter()
    old_seed_overlap_drops = 0
    skip_rows = 0
    old_runs_by_src_char: Dict[Tuple[str, str], set] = collections.defaultdict(set)

    try:
        for sdir, src_w, eval_ok in sources:
            for ch in dr.CHARACTER_VOCAB:
                if (not eval_ok) and ch not in OLD_PATCH_ALLOWED_CHARS:
                    continue
                path = os.path.join(sdir, f"card_choices_{ch.lower()}.jsonl")
                if not os.path.isfile(path):
                    continue
                ch_idx = dr.CHARACTER_VOCAB.index(ch)
                with open(path, "r", encoding="utf-8") as fp:
                    for line in fp:
                        r = json.loads(line)
                        sk = f"{ch}::{r['seed']}"
                        if eval_ok:
                            if sk not in eval_allowed_seeds:
                                continue
                            sp = split_map.get(sk, "train")
                        else:
                            # Old patch rows go STRICTLY into train, never val/test
                            rparts = str(r["seed"]).split("_")
                            if len(rparts) >= 3 and f"{ch}::{rparts[2]}" in eval_raw_seed_tokens:
                                old_seed_overlap_drops += 1
                                continue
                            seen_set = old_runs_by_src_char[(sdir, ch)]
                            if sk not in seen_set:
                                if max_old_per_char_runs > 0 and len(seen_set) >= max_old_per_char_runs:
                                    continue
                                seen_set.add(sk)
                            sp = "train"

                        cands_raw = r.get("candidates") or []
                        if len(cands_raw) < 2 or len(cands_raw) > 5:
                            continue
                        picked = int(r.get("picked_idx", -1))
                        if picked >= len(cands_raw) or picked < -1:
                            continue
                        src_name = str(r.get("choice_source") or "combat")
                        if src_name in excl:
                            continue
                        src_id = SRC_TO_ID.get(src_name, 0)
                        mask_skip = 1 if (r.get("mask_skip") or src_id == 2) else 0
                        if mask_skip and picked < 0:
                            continue
                        if picked == -1:
                            skip_rows += 1

                        has_cl = 1 if r.get("has_colorless") else 0
                        row_sw = float(src_w) * SRC_WEIGHT_MULT.get(src_id, 1.0)
                        if has_cl:
                            row_sw *= float(colorless_boost)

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
                        row = {
                            "ch": ch_idx,
                            "asc": asc,
                            "win": win,
                            "aclr": acts_clr,
                            "sw": round(row_sw, 3),
                            "ms": mask_skip,
                            "src": src_id,
                            "cl": has_cl,
                            "ctx": ctx,
                            "d": deck_toks,
                            "r": rel_ids,
                            "c": cands,
                            "y": picked,
                        }
                        fps[sp].write(json.dumps(row, separators=(",", ":")) + "\n")
                        split_rows[sp] += 1
                        char_rows[ch] += 1
                        if sp == "train":
                            train_src_rows[src_name] += 1
                            if not eval_ok:
                                old_patch_char_rows[ch] += 1
                        elif sp == "val":
                            val_src_rows[src_name] += 1
                        if has_cl:
                            colorless_rows[sp] += 1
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
        "max_cands": 5,
        "sources": [{"dir": d, "weight": w, "eval_eligible": e} for d, w, e in sources],
        "card_vocab": card_vocab,
        "relic_vocab": relic_vocab,
        "card_meta": card_meta,
        "split_rows": dict(split_rows),
        "split_win_a10_rows": dict(split_win_a10_rows),
        "char_rows": dict(char_rows),
        "old_patch_char_rows": dict(old_patch_char_rows),
        "old_seed_overlap_drops": old_seed_overlap_drops,
        "train_src_rows": dict(train_src_rows),
        "val_src_rows": dict(val_src_rows),
        "colorless_rows": dict(colorless_rows),
        "skip_rows": skip_rows,
        "total_eval_runs": len(eval_allowed_seeds),
        "total_old_runs": sum(len(s) for s in old_runs_by_src_char.values()),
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
    ap.add_argument("--converted-dir", default="")
    ap.add_argument("--source", action="append", default=[], help="DIR:WEIGHT:EVAL_ELIGIBLE (repeatable)")
    ap.add_argument("--catalog", default=".local/catalog_v0.115.0.json")
    ap.add_argument("--out", default=".local/export/sts2_draft_ranker_v2.tar.gz")
    ap.add_argument("--build-id", default="v0.115.0")
    ap.add_argument("--max-per-char-runs", type=int, default=0)
    ap.add_argument("--max-old-per-char-runs", type=int, default=0)
    ap.add_argument("--colorless-boost", type=float, default=1.25)
    ap.add_argument("--exclude-sources", default="", help="Comma-separated choice_source values to skip (e.g. shop_buy)")
    args = ap.parse_args()
    excl = {s.strip() for s in args.exclude_sources.split(",") if s.strip()}
    sources = [_parse_source(s) for s in args.source] if args.source else [(args.converted_dir or ".local/external_data/converted", 1.0, True)]
    build_dataset(
        sources=sources,
        catalog_path=args.catalog,
        out_tar_gz=args.out,
        build_id=args.build_id,
        max_per_char_runs=args.max_per_char_runs,
        max_old_per_char_runs=args.max_old_per_char_runs,
        colorless_boost=args.colorless_boost,
        exclude_sources=excl,
    )


if __name__ == "__main__":
    main()

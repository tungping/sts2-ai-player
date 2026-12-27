#!/usr/bin/env python3
"""
Syn v6 (`AdvantageHeadModel`) Dataset Builder.

Joins `macro_decision` (`screen_type == 'card_reward'`) with run-level `final_floor`
from `.local/telemetry/r17_pool/` (6 chars, A0+A10) and `.local/telemetry/r13_pool/`
(5 classic chars, A10). Splits strictly by `(character, seed)` (80/10/10).
"""

from __future__ import annotations

import argparse
import collections
import glob
import hashlib
import json
import os
import sys
import tarfile
import time
from typing import Any, Dict, List, Tuple

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from sts2_auto.core import advantage_head as ah  # noqa: E402
from sts2_auto.core import feature_encoder as fe  # noqa: E402
from sts2_auto.core import synergy_head as sh  # noqa: E402

FORBIDDEN_PREFIXES = ("eval_r5", "eval_unseen", "eval_r11", "eval_r17_fool", "eval_r19_fool", "eval_r20_regent", "diag_a0", "ab_")


def _seed_bucket(seed_key: str, salt: str = "sts2_syn_v6_adv") -> float:
    h = hashlib.sha256(f"{salt}::{seed_key}".encode("utf-8")).digest()
    return int.from_bytes(h[:8], "big") / float(1 << 64)


def assign_splits(grouped_seeds: Dict[str, List[str]], train_ratio: float = 0.80, val_ratio: float = 0.10) -> Dict[str, str]:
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


def _rarity_from_card(card: Dict[str, Any], mt: Dict[str, Any]) -> float:
    cid = fe._norm_id(card.get("id") or card.get("card_id"))
    if cid == "SKIP":
        return 0.0
    entry = fe._resolve_card_entry(card, mt)
    meta = entry.get("meta") or {}
    return sh._rarity_to_score(meta.get("rarity") or card.get("rarity"))


def build_dataset(output_tar_gz: str, build_id: str = "v0.115.0", max_tokens: int = 44, min_vocab_count: int = 20, include_r20: bool = False, r26_pool_dir: str = "") -> Dict[str, Any]:
    t0 = time.time()
    if r26_pool_dir:
        sources = [
            (0, sorted(glob.glob(os.path.join(r26_pool_dir, "*.jsonl")))),
        ]
    else:
        sources = [
            (0, sorted(glob.glob(os.path.join(PROJECT_DIR, ".local", "telemetry", "r17_pool", "*.jsonl")))),
            (1, sorted(
                glob.glob(os.path.join(PROJECT_DIR, ".local", "telemetry", "r13_pool", "local", "*.jsonl"))
                + glob.glob(os.path.join(PROJECT_DIR, ".local", "telemetry", "r13_pool", "local_part2", "*.jsonl"))
            )),
        ]
        if include_r20:
            sources.append((2, sorted(glob.glob(os.path.join(PROJECT_DIR, ".local", "telemetry", "r20_pool", "*.jsonl")))))

    mech_tables: Dict[str, Dict[str, Any]] = {}
    token_caches: Dict[str, Dict[str, Tuple[float, ...]]] = {}
    for ch in ah.CHARACTER_VOCAB:
        mt = sh._get_mech_table_for_char(ch, build_id=build_id)
        if not mt:
            raise FileNotFoundError(f"Missing mechanism table for {ch} ({build_id})")
        mech_tables[ch] = mt
        token_caches[ch] = {}

    final_floors: Dict[Tuple[str, str], int] = {}
    rewards: List[Tuple[int, Dict[str, Any]]] = []
    seen_rewards = set()

    for pol_idx, files in sources:
        for fpath in files:
            with open(fpath, "r", encoding="utf-8") as fp:
                for line in fp:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        rec = json.loads(s)
                    except json.JSONDecodeError:
                        continue
                    rt = rec.get("record_type")
                    ch = str(rec.get("character") or "").upper().strip()
                    seed = str(rec.get("seed") or "").strip()
                    if ch not in ah.CHARACTER_VOCAB or not seed:
                        continue
                    if any(seed.startswith(p) for p in FORBIDDEN_PREFIXES):
                        continue
                    key = (ch, seed)
                    if rt == "combat_outcome":
                        fl = int(rec.get("floor") or 0)
                        won = bool(rec.get("run_won"))
                        eff = fl + (5 if won else 0)
                        if eff > final_floors.get(key, 0):
                            final_floors[key] = eff
                    elif rt == "macro_decision" and rec.get("screen_type") == "card_reward":
                        cands = rec.get("candidates")
                        chosen = rec.get("chosen")
                        deck = rec.get("deck")
                        if not isinstance(cands, list) or not cands or not isinstance(deck, list) or not deck:
                            continue
                        fl = int(rec.get("floor") or 1)
                        act = int(rec.get("act") or 1)
                        csig = tuple(
                            (fe._norm_id(c.get("id")), bool(c.get("upgraded")))
                            for c in cands if isinstance(c, dict)
                        )
                        dedup = (pol_idx, ch, seed, act, fl, csig)
                        if dedup in seen_rewards:
                            continue
                        seen_rewards.add(dedup)
                        rewards.append((pol_idx, rec))

    # Stratified seed-grouped split
    grouped_seeds: Dict[str, List[str]] = collections.defaultdict(list)
    seen_split_keys = set()
    for pol_idx, rec in rewards:
        ch = str(rec["character"]).upper().strip()
        seed = str(rec["seed"]).strip()
        asc = int(rec.get("ascension") if rec.get("ascension") is not None else 10)
        sk = f"{ch}::{seed}"
        if sk in seen_split_keys:
            continue
        seen_split_keys.add(sk)
        grouped_seeds[f"{ch}::A{asc}::P{pol_idx}"].append(sk)
    split_map = assign_splits(grouped_seeds)

    # First pass: build card_vocab on train split only (prevents test leakage)
    cid_counts: collections.Counter = collections.Counter()
    for pol_idx, rec in rewards:
        ch = str(rec["character"]).upper().strip()
        seed = str(rec["seed"]).strip()
        if (ch, seed) not in final_floors:
            continue
        if split_map.get(f"{ch}::{seed}", "train") != "train":
            continue
        for c in rec["candidates"]:
            if isinstance(c, dict):
                cid = fe._norm_id(c.get("id"))
                if cid and cid != "SKIP":
                    cid_counts[cid] += 1
    card_vocab: Dict[str, int] = {"<UNK>": 0, "SKIP": 1}
    for cid, cnt in sorted(cid_counts.items()):
        if cnt >= min_vocab_count:
            card_vocab[cid] = len(card_vocab)

    # Second pass: encode compact rows
    split_rows: Dict[str, List[str]] = {"train": [], "val": [], "test": []}
    split_seeds: Dict[str, set] = {"train": set(), "val": set(), "test": set()}
    char_counts: collections.Counter = collections.Counter()
    ds_counts: collections.Counter = collections.Counter()
    dropped_no_outcome = 0
    dropped_no_chosen = 0

    for pol_idx, rec in rewards:
        ch = str(rec["character"]).upper().strip()
        seed = str(rec["seed"]).strip()
        key = (ch, seed)
        if key not in final_floors:
            dropped_no_outcome += 1
            continue
        mt = mech_tables[ch]
        deck = rec["deck"]
        relics = rec.get("relics") or []
        potions = rec.get("potions") or []
        act = int(rec.get("act") or 1)
        fl = int(rec.get("floor") or 1)
        asc = int(rec.get("ascension") if rec.get("ascension") is not None else 10)
        hp = int(rec.get("hp") or 50)
        max_hp = max(1, int(rec.get("max_hp") or 70))
        gold = int(rec.get("gold") or 0)
        rem_floors = float(max(0, final_floors[key] - fl))

        raw_cands = [c for c in rec["candidates"] if isinstance(c, dict)]
        has_skip = any(fe._norm_id(c.get("id")) == "SKIP" for c in raw_cands)
        if not has_skip:
            raw_cands.append({"id": "SKIP"})
        raw_cands = raw_cands[:5]

        chosen_obj = rec.get("chosen")
        chosen_id = fe._norm_id(chosen_obj.get("id") if isinstance(chosen_obj, dict) else chosen_obj) or "SKIP"
        chosen_upg = bool(chosen_obj.get("upgraded")) if isinstance(chosen_obj, dict) else False
        chosen_idx = -1
        for i, c in enumerate(raw_cands):
            if fe._norm_id(c.get("id")) == chosen_id and (chosen_id == "SKIP" or bool(c.get("upgraded")) == chosen_upg):
                chosen_idx = i
                break
        if chosen_idx < 0:
            for i, c in enumerate(raw_cands):
                if fe._norm_id(c.get("id")) == chosen_id:
                    chosen_idx = i
                    break
        if chosen_idx < 0:
            dropped_no_chosen += 1
            continue

        dsrc = str(rec.get("decision_source") or "heuristic")
        _ch_id_pre = fe._norm_id((rec.get("chosen") or {}).get("id"))
        if (
            not rec.get("deck_is_pre_pick")
            and dsrc == "heuristic"
            and _ch_id_pre not in ("", "SKIP")
            and deck
            and isinstance(deck[-1], dict)
            and fe._norm_id(deck[-1].get("id") or deck[-1].get("card_id")) == _ch_id_pre
        ):
            deck = deck[:-1]

        copy_counts: Dict[str, int] = {}
        for dc in deck:
            if isinstance(dc, dict):
                dcid = fe._norm_id(dc.get("id") or dc.get("card_id") or dc.get("name"))
                copy_counts[dcid] = copy_counts.get(dcid, 0) + 1

        deck_tokens = sh.encode_entity_multiset(
            deck=deck, relics=relics, mech_table=mt, token_cache=token_caches[ch]
        )[:max_tokens]
        ctx = ah.encode_adv_context(
            character=ch,
            act=act,
            floor=fl,
            ascension=asc,
            hp=hp,
            max_hp=max_hp,
            gold=gold,
            potion_count=len(potions),
            deck_size=len(deck),
            relic_count=len(relics),
        )
        cand_vecs: List[List[float]] = []
        cand_ids: List[int] = []
        max_rar = 0.0
        for c in raw_cands:
            cid = fe._norm_id(c.get("id"))
            if cid == "SKIP":
                cand_vecs.append(ah.encode_adv_candidate(None, is_skip=True))
                cand_ids.append(1)
            else:
                r_sc = _rarity_from_card(c, mt)
                if r_sc > max_rar:
                    max_rar = r_sc
                cand_vecs.append(ah.encode_adv_candidate(c, in_deck_copies=copy_counts.get(cid, 0), mech_table=mt, is_skip=False))
                cand_ids.append(int(card_vocab.get(cid, 0)))

        dsrc = str(rec.get("decision_source") or "heuristic")
        is_explore = 1 if dsrc != "heuristic" else 0
        # Compact representation: round floats to 4 decimals
        row = {
            "ch": ah.CHARACTER_VOCAB.index(ch),
            "asc": asc,
            "act": act,
            "fl": fl,
            "pol": pol_idx,
            "exp": is_explore,
            "rar": round(max_rar, 2),
            "rem": round(rem_floors, 2),
            "ctx": ctx,
            "dt": deck_tokens,
            "cv": cand_vecs,
            "ci": cand_ids,
            "y_idx": chosen_idx,
        }
        sp = split_map.get(f"{ch}::{seed}", "train")
        split_rows[sp].append(json.dumps(row, separators=(",", ":")))
        split_seeds[sp].add(f"{ch}::{seed}")
        char_counts[ch] += 1
        ds_counts[dsrc] += 1

    # Verify zero seed leakage
    assert not (split_seeds["train"] & split_seeds["val"])
    assert not (split_seeds["train"] & split_seeds["test"])
    assert not (split_seeds["val"] & split_seeds["test"])

    os.makedirs(os.path.dirname(os.path.abspath(output_tar_gz)), exist_ok=True)
    tmp_dir = output_tar_gz + ".tmp_dir"
    os.makedirs(tmp_dir, exist_ok=True)
    meta = {
        "schema_hash": ah.compute_adv_schema_hash(),
        "build_id": build_id,
        "characters": list(ah.CHARACTER_VOCAB),
        "ctx_dim": ah.CTX_DIM,
        "deck_tok_dim": ah.DECK_TOK_DIM,
        "cand_dim": ah.CAND_DIM,
        "max_tokens": max_tokens,
        "max_cands": 5,
        "vocab_size": len(card_vocab),
        "splits": {sp: len(v) for sp, v in split_rows.items()},
        "split_seeds": {sp: len(v) for sp, v in split_seeds.items()},
        "char_counts": dict(char_counts),
        "decision_sources": dict(ds_counts),
        "dropped_no_outcome": dropped_no_outcome,
        "dropped_no_chosen": dropped_no_chosen,
        "build_sec": round(time.time() - t0, 2),
    }
    try:
        for sp in ("train", "val", "test"):
            with open(os.path.join(tmp_dir, f"{sp}.jsonl"), "w", encoding="utf-8") as fp:
                for line in split_rows[sp]:
                    fp.write(line + "\n")
        with open(os.path.join(tmp_dir, "vocab.json"), "w", encoding="utf-8") as fp:
            json.dump(card_vocab, fp)
        with open(os.path.join(tmp_dir, "metadata.json"), "w", encoding="utf-8") as fp:
            json.dump(meta, fp, indent=2)
        with tarfile.open(output_tar_gz, "w:gz") as tf:
            for fn in ("train.jsonl", "val.jsonl", "test.jsonl", "vocab.json", "metadata.json"):
                tf.add(os.path.join(tmp_dir, fn), arcname=fn)
    finally:
        for fn in os.listdir(tmp_dir):
            os.remove(os.path.join(tmp_dir, fn))
        os.rmdir(tmp_dir)
    return meta


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", default=os.path.join(PROJECT_DIR, ".local", "telemetry", "r19_syn6", "syn_v6_dataset.tar.gz"))
    ap.add_argument("--build-id", default="v0.115.0")
    ap.add_argument("--max-tokens", type=int, default=44)
    ap.add_argument("--min-vocab-count", type=int, default=20)
    ap.add_argument("--include-r20", action="store_true", help="Include Post-R20 .local/telemetry/r20_pool/*.jsonl (pol=2)")
    ap.add_argument("--r26-pool", default="", help="Optional clean pool dir (reads ONLY *.jsonl here, zero legacy P0-02 mixing)")
    args = ap.parse_args()
    meta = build_dataset(args.output, build_id=args.build_id, max_tokens=args.max_tokens, min_vocab_count=args.min_vocab_count, include_r20=args.include_r20, r26_pool_dir=args.r26_pool)
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

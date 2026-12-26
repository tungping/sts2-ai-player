#!/usr/bin/env python3
"""
Extract clean solo vanilla `v0.115.0` `ancient_choice` relic-pick decisions
directly from `.local/external_data/runs-v0.115.0.jsonl.gz` for `AncientRanker`.

Splits strictly by `(character, seed)` (80/10/10, zero leakage) and packages
compact integer-indexed JSONL + vocab metadata into `.tar.gz`.
"""

from __future__ import annotations

import argparse
import collections
import gzip
import hashlib
import json
import os
import sys
import tarfile
import time
from typing import Any, Dict, List, Set

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from scripts.convert_spire_codex import (  # noqa: E402
    STARTER_DECKS,
    STARTER_RELICS,
    _downgrade_one_card,
    _enchant_one_card,
    _norm_card_obj,
    _remove_one_card,
    _strip_prefix,
    _upgrade_one_card,
)
from sts2_auto.core import ancient_ranker as ar  # noqa: E402


def _seed_bucket(seed_key: str, salt: str = "sts2_r16_ancient_v1") -> float:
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


def build_dataset(input_gz: str, catalog_path: str, out_tar_gz: str, build_id: str = "v0.115.0") -> Dict[str, Any]:
    t0 = time.monotonic()
    with open(catalog_path, "r", encoding="utf-8") as fp:
        cat = json.load(fp)
    card_vocab: Dict[str, int] = {"<UNK>": 0}
    valid_cards: Set[str] = set()
    for c in sorted(cat.get("cards") or [], key=lambda x: str(x.get("id") or "")):
        cid = ar.norm_id(c.get("id"), "CARD.")
        if cid:
            valid_cards.add(cid)
            card_vocab[cid] = len(card_vocab)
    relic_vocab: Dict[str, int] = {"<UNK>": 0}
    valid_relics: Set[str] = set()
    for rl in sorted(cat.get("relics") or [], key=lambda x: str(x.get("id") or "")):
        rid = ar.norm_id(rl.get("id"), "RELIC.")
        if rid and rid not in relic_vocab:
            valid_relics.add(rid)
            relic_vocab[rid] = len(relic_vocab)

    rows_by_seed: List[tuple] = []
    grouped_seeds: Dict[str, List[str]] = collections.defaultdict(list)
    seen_hashes: Set[str] = set()
    kept_runs = 0
    by_ancient = collections.Counter()
    by_char = collections.Counter()

    with gzip.open(input_gz, "rt", encoding="utf-8") as fp:
        for line_no, line in enumerate(fp, 1):
            if "save_dict_" in line or "BaseLib" in line:
                continue
            run = json.loads(line)
            if run.get("build_id") != build_id:
                continue
            players = run.get("players") or []
            if len(players) != 1 or run.get("game_mode") != "standard" or run.get("is_custom_game"):
                continue
            if run.get("was_abandoned") or run.get("modifiers"):
                continue
            p = players[0]
            ch = _strip_prefix(p.get("character"), "CHARACTER.")
            if ch not in ar.CHARACTER_VOCAB:
                continue
            rhash = str(run.get("run_hash") or run.get("seed") or line_no)
            if rhash in seen_hashes:
                continue
            seen_hashes.add(rhash)
            mph = run.get("map_point_history") or []
            if not mph:
                continue

            asc = int(run.get("ascension") or 0)
            win = 1 if run.get("win") else 0
            seed_id = f"{ch}::sc_{str(run.get('seed') or rhash)}_{rhash[:8]}"
            deck: List[Dict[str, Any]] = [{"id": cid, "upgraded": False} for cid in STARTER_DECKS[ch]]
            if asc >= 5:
                deck.append({"id": "ASCENDERS_BANE", "upgraded": False})
            relics: List[str] = [STARTER_RELICS[ch]]

            floor_idx = 0
            run_rows = []
            for act_i, act_nodes in enumerate(mph):
                if not isinstance(act_nodes, list):
                    continue
                act_num = act_i + 1
                for node in act_nodes:
                    floor_idx += 1
                    if not isinstance(node, dict):
                        continue
                    pss = node.get("player_stats") or []
                    if not pss or not isinstance(pss[0], dict):
                        continue
                    ps = pss[0]
                    mpt = str(node.get("map_point_type") or "").lower()
                    rooms = node.get("rooms") or []
                    rm0 = rooms[0] if (rooms and isinstance(rooms[0], dict)) else {}

                    if mpt == "ancient":
                        ac = ps.get("ancient_choice") or []
                        chosen_idxs = [i for i, x in enumerate(ac) if isinstance(x, dict) and x.get("was_chosen")]
                        if len(ac) >= 2 and len(ac) <= 5 and len(chosen_idxs) == 1:
                            cands = [ar.norm_id(x.get("TextKey"), "RELIC.") for x in ac]
                            ev_id = str(rm0.get("model_id") or "")
                            ak = ar.match_ancient_key(ev_id, act=act_num)
                            if ak in ar.ANCIENT_VOCAB and all(c in valid_relics for c in cands):
                                hp_cur = int(ps.get("current_hp") or 60)
                                max_hp = max(1, int(ps.get("max_hp") or 70))
                                gold = max(0, int(ps.get("current_gold") or 0))
                                # For Neow Act 1, hp_healed may have just topped up hp_cur; keep pre-node approx safely bounded
                                ctx = ar.encode_ctx(
                                    character=ch, ancient_id=ak, act=act_num, floor=floor_idx,
                                    ascension=asc, deck_size=len(deck), relic_count=len(relics),
                                    hp=hp_cur, max_hp=max_hp, gold=gold,
                                )
                                run_rows.append({
                                    "ch": ar.CHARACTER_VOCAB.index(ch),
                                    "ak": ar.ANCIENT_VOCAB.index(ak),
                                    "asc": asc,
                                    "win": win,
                                    "ctx": ctx,
                                    "d": [card_vocab.get(c["id"], 0) for c in deck[:48]],
                                    "r": [relic_vocab.get(rl, 0) for rl in relics[:24]],
                                    "c": [relic_vocab.get(c, 0) for c in cands],
                                    "y": chosen_idxs[0],
                                })
                                by_ancient[ak] += 1
                                by_char[ch] += 1

                    # Mutate deck & relics after recording ancient_choice
                    for cg in (ps.get("cards_gained") or []):
                        cobj = _norm_card_obj(cg)
                        if cobj is not None and cobj["id"] in valid_cards:
                            deck.append(cobj)
                    for cr in (ps.get("cards_removed") or []):
                        if isinstance(cr, dict):
                            _remove_one_card(deck, _strip_prefix(cr.get("id"), "CARD."))
                    for ct in (ps.get("cards_transformed") or []):
                        if isinstance(ct, dict):
                            if isinstance(ct.get("original_card"), dict):
                                _remove_one_card(deck, _strip_prefix(ct["original_card"].get("id"), "CARD."))
                            cobj = _norm_card_obj(ct.get("final_card"))
                            if cobj is not None and cobj["id"] in valid_cards:
                                deck.append(cobj)
                    for cu in (ps.get("upgraded_cards") or []):
                        if isinstance(cu, str):
                            _upgrade_one_card(deck, _strip_prefix(cu, "CARD."))
                    for cd in (ps.get("downgraded_cards") or []):
                        if isinstance(cd, str):
                            _downgrade_one_card(deck, _strip_prefix(cd, "CARD."))
                    for ce in (ps.get("cards_enchanted") or []):
                        if isinstance(ce, dict) and isinstance(ce.get("card"), dict):
                            cid = _strip_prefix(ce["card"].get("id"), "CARD.")
                            eid = _strip_prefix(ce.get("enchantment") or (ce["card"].get("enchantment") or {}).get("id"), "ENCHANTMENT.")
                            if eid and "-" not in eid:
                                _enchant_one_card(deck, cid, eid, 1)
                    for rc in (ps.get("relic_choices") or []):
                        if isinstance(rc, dict) and rc.get("was_picked"):
                            rid = _strip_prefix(rc.get("choice"), "RELIC.")
                            if rid in valid_relics and rid not in relics:
                                relics.append(rid)
                    for br in (ps.get("bought_relics") or []):
                        if isinstance(br, str):
                            rid = _strip_prefix(br, "RELIC.")
                            if rid in valid_relics and rid not in relics:
                                relics.append(rid)
                    for rr in (ps.get("relics_removed") or []):
                        if isinstance(rr, str):
                            rid = _strip_prefix(rr, "RELIC.")
                            if rid in relics:
                                relics.remove(rid)

            if run_rows:
                kept_runs += 1
                asc_b = "A10" if asc == 10 else ("A0" if asc == 0 else "A1-9")
                grouped_seeds[f"{ch}::{asc_b}::W{win}"].append(seed_id)
                rows_by_seed.append((seed_id, run_rows))

    split_map = _assign_splits(grouped_seeds)
    work_dir = out_tar_gz[:-7] if out_tar_gz.endswith(".tar.gz") else out_tar_gz + "_dir"
    os.makedirs(work_dir, exist_ok=True)
    fps = {sp: open(os.path.join(work_dir, f"{sp}.jsonl"), "w", encoding="utf-8") for sp in ("train", "val", "test")}
    split_rows = collections.Counter()
    split_wa10 = collections.Counter()
    try:
        for seed_id, rlist in rows_by_seed:
            sp = split_map.get(seed_id, "train")
            for row in rlist:
                fps[sp].write(json.dumps(row, separators=(",", ":")) + "\n")
                split_rows[sp] += 1
                if row["asc"] == 10 and row["win"] == 1:
                    split_wa10[sp] += 1
    finally:
        for fp in fps.values():
            fp.close()

    meta = {
        "build_id": build_id,
        "schema_version": ar.ANCIENT_RANKER_SCHEMA_VERSION,
        "schema_hash": ar.compute_schema_hash(),
        "characters": list(ar.CHARACTER_VOCAB),
        "ancients": list(ar.ANCIENT_VOCAB),
        "ctx_dim": ar.CTX_DIM,
        "card_vocab": card_vocab,
        "relic_vocab": relic_vocab,
        "split_rows": dict(split_rows),
        "split_win_a10_rows": dict(split_wa10),
        "by_ancient": dict(by_ancient),
        "by_char": dict(by_char),
        "total_runs": kept_runs,
        "total_rows": sum(split_rows.values()),
        "build_seconds": round(time.monotonic() - t0, 2),
    }
    with open(os.path.join(work_dir, "metadata.json"), "w", encoding="utf-8") as fp:
        json.dump(meta, fp, separators=(",", ":"))

    os.makedirs(os.path.dirname(os.path.abspath(out_tar_gz)), exist_ok=True)
    with tarfile.open(out_tar_gz, "w:gz") as tar:
        for fn in ("train.jsonl", "val.jsonl", "test.jsonl", "metadata.json"):
            tar.add(os.path.join(work_dir, fn), arcname=fn)

    summary = {k: v for k, v in meta.items() if k not in ("card_vocab", "relic_vocab")}
    summary["card_vocab_size"] = len(card_vocab)
    summary["relic_vocab_size"] = len(relic_vocab)
    summary["tar_size_mb"] = round(os.path.getsize(out_tar_gz) / 1048576.0, 2)
    print(json.dumps(summary, indent=2))
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default=".local/external_data/runs-v0.115.0.jsonl.gz")
    ap.add_argument("--catalog", default=".local/catalog_v0.115.0.json")
    ap.add_argument("--out", default=".local/export/sts2_ancient_ranker_v0115.tar.gz")
    ap.add_argument("--build-id", default="v0.115.0")
    args = ap.parse_args()
    build_dataset(args.input, args.catalog, args.out, args.build_id)


if __name__ == "__main__":
    main()

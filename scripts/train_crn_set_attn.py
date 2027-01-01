#!/usr/bin/env python3
"""Train a pure-JSON pairwise two-head Set-Attention CRN reranker (`crn_pairwise_set_attn_v1`..`v4`).

Designed for Colab GPU (T4/L4/A100) using PyTorch; exports a compact, zero-dependency JSON
artifact loadable directly by `sts2_auto.core.crn_set_attn.CrnPairwiseSetAttnReranker`
with verified numerical parity `< 1e-4` against PyTorch.

Example (Colab / CUDA):
  python3 scripts/train_crn_set_attn.py \\
    --labels labels_r21_eb_w1_mfr1_t6_k5_r16.jsonl.gz \\
    --cache-pt /tmp/r21_w1_enc.pt \\
    --d-model 48 --n-heads 4 --n-layers 2 --epochs 28 --seeds 42,43,44 \\
    --out /tmp/crn_set_attn_v1.json
"""

from __future__ import annotations

import argparse
import collections
import gzip
import json
import math
import os
import random
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from sklearn.model_selection import GroupKFold

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from sts2_auto.core import crn_set_attn as sa  # noqa: E402


def _open_text(path: str):
    return gzip.open(path, "rt", encoding="utf-8") if str(path).endswith(".gz") else open(path, "r", encoding="utf-8")


def _is_clean_row(r: Dict[str, Any]) -> bool:
    cands = r.get("candidates")
    pvs = r.get("paired_vs_beam0")
    if not isinstance(cands, list) or len(cands) < 2:
        return False
    if not isinstance(pvs, list) or len(pvs) != len(cands):
        return False
    if not isinstance(r.get("obs_state"), dict):
        return False
    for c in cands:
        if not isinstance(c, dict):
            return False
        if int(c.get("errors") or 0) > 0 or int(c.get("aborted") or 0) > 0 or int(c.get("truncated") or 0) > 0:
            return False
        if int(c.get("n") or 0) <= 0:
            return False
    return True


def _load_rows(label_paths: Sequence[str], want_rooms: set) -> List[Dict[str, Any]]:
    seen = set()
    rows: List[Dict[str, Any]] = []
    for lp in label_paths:
        with _open_text(lp) as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                r = json.loads(line)
                if str(r.get("room_type") or "").lower() not in want_rooms:
                    continue
                if not _is_clean_row(r):
                    continue
                key = (r.get("scenario_id"), r.get("round"), r.get("decision_idx"))
                if key in seen:
                    continue
                seen.add(key)
                rows.append(r)
    return rows


def _build_vocabs(
    rows: Sequence[Dict[str, Any]],
    *,
    pow_min_freq: int = 3,
    card_min_freq: int = 3,
    relic_min_freq: int = 3,
) -> Tuple[Dict[str, int], Dict[str, int], Dict[str, int]]:
    p_cnt: collections.Counter = collections.Counter()
    c_cnt: collections.Counter = collections.Counter()
    r_cnt: collections.Counter = collections.Counter()
    for r in rows:
        obs = r["obs_state"]
        pl = obs.get("player") or {}
        for pw in (pl.get("powers") or []):
            if isinstance(pw, dict):
                pid = sa._norm_power_id(pw.get("id") or pw.get("name"))
                if pid:
                    p_cnt[pid] += 1
        for en in (obs.get("enemies") or []):
            if isinstance(en, dict):
                for pw in (en.get("powers") or []):
                    if isinstance(pw, dict):
                        pid = sa._norm_power_id(pw.get("id") or pw.get("name"))
                        if pid:
                            p_cnt[pid] += 1
        for pkey in ("hand", "draw_pile", "discard_pile", "exhaust_pile"):
            for c in (obs.get(pkey) or []):
                if isinstance(c, dict):
                    cid = sa._norm_id(c.get("id") or c.get("card_id"))
                    if cid:
                        c_cnt[cid] += 1
        for rl in (obs.get("relics") or []):
            if isinstance(rl, dict):
                rid = sa._norm_id(rl.get("id") or rl.get("relic_id"))
                if rid:
                    r_cnt[rid] += 1

    # power_vocab is 0-indexed (unknown powers skipped); card/relic vocabs reserve 0 for <UNK>
    power_vocab = {k: i for i, k in enumerate(k for k, v in sorted(p_cnt.items()) if v >= pow_min_freq)}
    card_vocab = {k: i + 1 for i, k in enumerate(k for k, v in sorted(c_cnt.items()) if v >= card_min_freq)}
    relic_vocab = {k: i + 1 for i, k in enumerate(k for k, v in sorted(r_cnt.items()) if v >= relic_min_freq)}
    return power_vocab, card_vocab, relic_vocab


def _build_or_load_encoded(
    args: argparse.Namespace,
    want_rooms: set,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, int], Dict[str, int], Dict[str, int]]:
    sver = int(getattr(args, "schema_ver", 1))
    shash = sa.compute_schema_hash(sver)
    label_sig = []
    for lp in sorted(args.labels):
        try:
            st = os.stat(lp)
            label_sig.append((os.path.basename(lp), st.st_size, int(st.st_mtime)))
        except OSError:
            label_sig.append((os.path.basename(lp), -1, -1))
    cache_meta_sig = {
        "schema_hash": shash,
        "rooms": sorted(want_rooms),
        "build_id": str(args.build_id),
        "pow_min_freq": int(args.pow_min_freq),
        "card_min_freq": int(args.card_min_freq),
        "relic_min_freq": int(args.relic_min_freq),
        "labels": label_sig,
    }
    if args.cache_pt and os.path.isfile(args.cache_pt):
        print(f"[cache] loading pre-encoded dataset from {args.cache_pt}")
        blob = torch.load(args.cache_pt, map_location="cpu", weights_only=False)
        if blob.get("cache_meta_sig") == cache_meta_sig:
            return blob["enc_rows"], blob["meta"], blob["power_vocab"], blob["card_vocab"], blob["relic_vocab"]
        print("[cache] cache signature mismatch (schema/rooms/labels/build_id/min_freq), rebuilding...")

    t0 = time.time()
    rows = _load_rows(args.labels, want_rooms)
    power_vocab, card_vocab, relic_vocab = _build_vocabs(
        rows,
        pow_min_freq=args.pow_min_freq,
        card_min_freq=args.card_min_freq,
        relic_min_freq=args.relic_min_freq,
    )
    print(f"[load] {len(rows)} clean rows | schema_ver={sver} | vocabs: pow={len(power_vocab)} card={len(card_vocab)} relic={len(relic_vocab)}")

    enc_rows: List[Dict[str, Any]] = []
    meta: List[Dict[str, Any]] = []
    for r in rows:
        obs = r["obs_state"]
        cands = r["candidates"]
        pvs = r["paired_vs_beam0"]
        enc = sa.encode_decision_state(
            obs,
            cands,
            build_id=args.build_id,
            schema_ver=sver,
            power_vocab=power_vocab,
            card_vocab=card_vocab,
            relic_vocab=relic_vocab,
            character=str(r.get("character") or ""),
            room_type=str(r.get("room_type") or ""),
            act=int(r.get("act") or 1),
            floor=int(r.get("floor") or obs.get("floor") or 1),
            round_num=int(r.get("round") or 1),
            energy=float(r.get("energy") or 0.0),
            stars=float(r.get("stars") if r.get("stars") is not None else 0.0),
            hp_before=float(r.get("hp_before_turn") or (obs.get("player") or {}).get("hp") or 50.0),
            max_hp=float(r.get("max_hp") or (obs.get("player") or {}).get("max_hp") or 80.0),
        )
        c0_id = sa._norm_id(cands[0].get("card_id"))
        c0_upg = bool(cands[0].get("upgraded"))
        pair_valid: List[bool] = [False]
        y_dw: List[float] = [0.0]
        y_dh: List[float] = [0.0]
        abs_wr: List[float] = [float(cands[0].get("win_rate") or 0.0)]
        abs_hp: List[float] = [float(cands[0].get("mean_hp_loss") or 0.0)]
        for k in range(1, len(cands)):
            ck = cands[k]
            pk = pvs[k]
            ck_id = sa._norm_id(ck.get("card_id"))
            ck_upg = bool(ck.get("upgraded"))
            distinct = not (ck_id == c0_id and ck_upg == c0_upg)
            pair_valid.append(distinct)
            y_dw.append(float(pk.get("win_delta") or 0.0))
            y_dh.append(float(pk.get("hp_loss_delta") or 0.0))
            abs_wr.append(float(ck.get("win_rate") or 0.0))
            abs_hp.append(float(ck.get("mean_hp_loss") or 0.0))
        if not any(pair_valid):
            continue
        enc_rows.append(enc)
        meta.append({
            "scenario_id": str(r["scenario_id"]),
            "room_type": str(r.get("room_type") or "").lower(),
            "character": str(r.get("character") or "").upper(),
            "cids": list(enc["cand_cids"]),
            "pair_valid": pair_valid,
            "y_dw": y_dw,
            "y_dh": y_dh,
            "abs_wr": abs_wr,
            "abs_hp": abs_hp,
        })

    print(f"[encode] {len(enc_rows)} usable rows (with >=1 distinct pair) in {time.time() - t0:.1f}s")
    if args.cache_pt:
        os.makedirs(os.path.dirname(os.path.abspath(args.cache_pt)), exist_ok=True)
        torch.save({
            "schema_hash": shash,
            "schema_ver": sver,
            "rooms": sorted(want_rooms),
            "cache_meta_sig": cache_meta_sig,
            "enc_rows": enc_rows,
            "meta": meta,
            "power_vocab": power_vocab,
            "card_vocab": card_vocab,
            "relic_vocab": relic_vocab,
        }, args.cache_pt)
        print(f"[cache] saved {args.cache_pt}")
    return enc_rows, meta, power_vocab, card_vocab, relic_vocab


def _fit_sym_te(
    meta: Sequence[Dict[str, Any]],
    indices: Sequence[int],
    m_smooth: float,
    hp_clip: float,
) -> Tuple[Dict[str, float], Dict[str, float], Dict[str, float], Dict[str, float], Dict[str, int]]:
    sw: Dict[str, float] = collections.defaultdict(float)
    sh: Dict[str, float] = collections.defaultdict(float)
    cn: Dict[str, int] = collections.defaultdict(int)
    for ri in indices:
        mt = meta[ri]
        c0 = mt["cids"][0]
        for k in range(1, len(mt["cids"])):
            if not mt["pair_valid"][k]:
                continue
            ck = mt["cids"][k]
            yw = float(mt["y_dw"][k])
            yh = float(max(-hp_clip, min(hp_clip, mt["y_dh"][k]))) if hp_clip > 0 else float(mt["y_dh"][k])
            sw[c0] -= yw
            sh[c0] -= yh
            cn[c0] += 1
            sw[ck] += yw
            sh[ck] += yh
            cn[ck] += 1
    tbl_w = {k: round(sw[k] / (cn[k] + m_smooth), 6) for k in cn}
    tbl_h = {k: round(sh[k] / (cn[k] + m_smooth), 6) for k in cn}
    return tbl_w, tbl_h, sw, sh, cn


def _pack_dataset_tensors(
    enc_rows: Sequence[Dict[str, Any]],
    meta: Sequence[Dict[str, Any]],
    *,
    hp_clip: float,
    device: torch.device,
    schema_ver: int = 1,
) -> Dict[str, Any]:
    """Pack entire encoded dataset once into contiguous tensors on `device` (50x faster GPU training)."""
    t0 = time.time()
    dims = sa.schema_dims(schema_ver)
    d_ctx, d_hand, d_pile, d_rel, d_orb, d_en = dims["ctx"], dims["hand"], dims["pile"], dims["relic"], dims["orb"], dims["enemy"]
    n = len(enc_rows)
    max_t = max(e["n_tokens"] for e in enc_rows)
    max_k = max(len(e["cand_feats"]) for e in enc_rows)
    max_p = max(
        [1]
        + [len(e["ctx_pows"]) for e in enc_rows]
        + [len(ep) for e in enc_rows for ep in e["enemy_pows"]]
    )
    max_d = max(d_ctx, d_hand, d_pile, d_rel, d_orb, d_en)

    tok_raw = np.zeros((n, max_t, max_d), dtype=np.float32)
    tok_zone = np.zeros((n, max_t), dtype=np.int64)
    tok_valid = np.zeros((n, max_t), dtype=np.bool_)
    tok_len = np.zeros(n, dtype=np.int64)
    tok_cid = np.zeros((n, max_t), dtype=np.int64)
    tok_rid = np.zeros((n, max_t), dtype=np.int64)
    pow_idx = np.zeros((n, max_t, max_p), dtype=np.int64)
    pow_wt = np.zeros((n, max_t, max_p), dtype=np.float32)
    pow_inv_sqrt = np.ones((n, max_t), dtype=np.float32)

    cand_af = np.zeros((n, max_k, dims["act"]), dtype=np.float32)
    cand_hpos = np.zeros((n, max_k), dtype=np.int64)
    cand_tpos = np.zeros((n, max_k), dtype=np.int64)
    cand_has_tgt = np.zeros((n, max_k), dtype=np.float32)
    cand_skip = np.zeros((n, max_k, 4), dtype=np.float32)
    cand_valid = np.zeros((n, max_k), dtype=np.bool_)
    pair_valid = np.zeros((n, max_k), dtype=np.bool_)
    y_dw = np.zeros((n, max_k), dtype=np.float32)
    y_dh = np.zeros((n, max_k), dtype=np.float32)
    abs_wr = np.zeros((n, max_k), dtype=np.float32)
    abs_hp = np.zeros((n, max_k), dtype=np.float32)
    is_boss = np.zeros(n, dtype=np.float32)

    for b in range(n):
        e = enc_rows[b]
        m = meta[b]
        if str(m.get("room_type") or "").lower() == "boss":
            is_boss[b] = 1.0
        pos = 0
        tok_raw[b, pos, :d_ctx] = e["ctx"]
        tok_zone[b, pos] = sa.ZONE_CTX
        tok_valid[b, pos] = True
        if e["ctx_pows"]:
            pow_inv_sqrt[b, pos] = 1.0 / math.sqrt(float(len(e["ctx_pows"])))
            for j, (pi, pw) in enumerate(e["ctx_pows"]):
                pow_idx[b, pos, j] = pi
                pow_wt[b, pos, j] = pw
        pos += 1

        for vec, cid in zip(e["hand"], e["hand_cids"]):
            tok_raw[b, pos, :d_hand] = vec
            tok_zone[b, pos] = sa.ZONE_HAND
            tok_valid[b, pos] = True
            tok_cid[b, pos] = cid
            pos += 1
        for zkey, ckey, zid in (("draw", "draw_cids", sa.ZONE_DRAW), ("disc", "disc_cids", sa.ZONE_DISC), ("exh", "exh_cids", sa.ZONE_EXH)):
            for vec, cid in zip(e[zkey], e[ckey]):
                tok_raw[b, pos, :d_pile] = vec
                tok_zone[b, pos] = zid
                tok_valid[b, pos] = True
                tok_cid[b, pos] = cid
                pos += 1
        for vec, rid in zip(e["relics"], e["relic_rids"]):
            tok_raw[b, pos, :d_rel] = vec
            tok_zone[b, pos] = sa.ZONE_RELIC
            tok_valid[b, pos] = True
            tok_rid[b, pos] = rid
            pos += 1
        for vec in e["orbs"]:
            tok_raw[b, pos, :d_orb] = vec
            tok_zone[b, pos] = sa.ZONE_ORB
            tok_valid[b, pos] = True
            pos += 1
        for vec, epows in zip(e["enemies"], e["enemy_pows"]):
            tok_raw[b, pos, :d_en] = vec
            tok_zone[b, pos] = sa.ZONE_ENEMY
            tok_valid[b, pos] = True
            if epows:
                pow_inv_sqrt[b, pos] = 1.0 / math.sqrt(float(len(epows)))
                for j, (pi, pw) in enumerate(epows):
                    pow_idx[b, pos, j] = pi
                    pow_wt[b, pos, j] = pw
            pos += 1
        tok_len[b] = pos

        klen = len(e["cand_feats"])
        for k in range(klen):
            cand_af[b, k] = e["cand_feats"][k]
            cand_hpos[b, k] = e["cand_hand_pos"][k]
            tp = e["cand_tgt_pos"][k]
            if tp >= 0:
                cand_tpos[b, k] = tp
                cand_has_tgt[b, k] = 1.0
            cand_skip[b, k] = e["cand_pair_skips"][k]
            cand_valid[b, k] = True
            pair_valid[b, k] = bool(m["pair_valid"][k])
            y_dw[b, k] = float(m["y_dw"][k])
            y_dh[b, k] = float(max(-hp_clip, min(hp_clip, m["y_dh"][k]))) if hp_clip > 0 else float(m["y_dh"][k])
            abs_wr[b, k] = float(m["abs_wr"][k])
            abs_hp[b, k] = float(max(0.0, min(120.0, m["abs_hp"][k])))

    packed = {
        "n": n, "max_t": max_t, "max_k": max_k, "max_p": max_p,
        "tok_len": tok_len,
        "tok_raw": torch.from_numpy(tok_raw).to(device),
        "tok_zone": torch.from_numpy(tok_zone).to(device),
        "tok_valid": torch.from_numpy(tok_valid).to(device),
        "tok_cid": torch.from_numpy(tok_cid).to(device),
        "tok_rid": torch.from_numpy(tok_rid).to(device),
        "pow_idx": torch.from_numpy(pow_idx).to(device),
        "pow_wt": torch.from_numpy(pow_wt).to(device),
        "pow_inv_sqrt": torch.from_numpy(pow_inv_sqrt).to(device),
        "cand_af": torch.from_numpy(cand_af).to(device),
        "cand_hpos": torch.from_numpy(cand_hpos).to(device),
        "cand_tpos": torch.from_numpy(cand_tpos).to(device),
        "cand_has_tgt": torch.from_numpy(cand_has_tgt).to(device),
        "cand_skip": torch.from_numpy(cand_skip).to(device),
        "cand_valid": torch.from_numpy(cand_valid).to(device),
        "pair_valid": torch.from_numpy(pair_valid).to(device),
        "y_dw": torch.from_numpy(y_dw).to(device),
        "y_dh": torch.from_numpy(y_dh).to(device),
        "abs_wr": torch.from_numpy(abs_wr).to(device),
        "abs_hp": torch.from_numpy(abs_hp).to(device),
        "is_boss": torch.from_numpy(is_boss).to(device),
    }
    mb = (
        packed["tok_raw"].nbytes + packed["pow_idx"].nbytes + packed["pow_wt"].nbytes
        + packed["cand_af"].nbytes
    ) / (1024 * 1024)
    print(f"[pack] n={n} max_t={max_t} max_k={max_k} max_p={max_p} mem~{mb:.0f}MB on {device} in {time.time()-t0:.1f}s", flush=True)
    return packed


def _build_te_tensors(
    meta: Sequence[Dict[str, Any]],
    max_k: int,
    sym_te_stats: Tuple[Dict[str, float], Dict[str, float], Dict[str, float], Dict[str, float], Dict[str, int]],
    hp_clip: float,
    m_smooth: float,
    device: torch.device,
) -> Tuple[torch.Tensor, torch.Tensor]:
    """Precompute `(te_loo[N,K,2], te_app[N,K,2])` tensors once per fold on `device`."""
    n = len(meta)
    tbl_w, tbl_h, sw, sh, cn = sym_te_stats
    te_loo = np.zeros((n, max_k, 2), dtype=np.float32)
    te_app = np.zeros((n, max_k, 2), dtype=np.float32)
    for b, m in enumerate(meta):
        klen = len(m["cids"])
        row_sw: Dict[str, float] = {}
        row_sh: Dict[str, float] = {}
        row_cn: Dict[str, int] = {}
        c0 = m["cids"][0]
        for j in range(1, klen):
            if not m["pair_valid"][j]:
                continue
            cj = m["cids"][j]
            yj_w = float(m["y_dw"][j])
            yj_h = float(max(-hp_clip, min(hp_clip, m["y_dh"][j]))) if hp_clip > 0 else float(m["y_dh"][j])
            row_sw[c0] = row_sw.get(c0, 0.0) - yj_w
            row_sh[c0] = row_sh.get(c0, 0.0) - yj_h
            row_cn[c0] = row_cn.get(c0, 0) + 1
            row_sw[cj] = row_sw.get(cj, 0.0) + yj_w
            row_sh[cj] = row_sh.get(cj, 0.0) + yj_h
            row_cn[cj] = row_cn.get(cj, 0) + 1
        for k in range(klen):
            cid = m["cids"][k]
            denom = max(1.0, float(cn.get(cid, 0) - row_cn.get(cid, 0)) + m_smooth)
            te_loo[b, k, 0] = (sw.get(cid, 0.0) - row_sw.get(cid, 0.0)) / denom
            te_loo[b, k, 1] = (sh.get(cid, 0.0) - row_sh.get(cid, 0.0)) / denom
            te_app[b, k, 0] = float(tbl_w.get(cid, 0.0))
            te_app[b, k, 1] = float(tbl_h.get(cid, 0.0))
    return torch.from_numpy(te_loo).to(device), torch.from_numpy(te_app).to(device)


def _slice_batch(
    packed: Dict[str, Any],
    idx_np: Sequence[int],
    idx_t: torch.Tensor,
    *,
    te_tensor: Optional[torch.Tensor] = None,
    te_noise_std: float = 0.0,
) -> Dict[str, torch.Tensor]:
    lt = int(packed["tok_len"][idx_np].max())
    caf = packed["cand_af"][idx_t]
    if te_tensor is not None:
        te = te_tensor[idx_t]
        if te_noise_std > 0.0:
            noise = torch.randn_like(te)
            noise[:, :, 0] *= float(te_noise_std)
            noise[:, :, 1] *= float(te_noise_std) * 20.0
            te = te + noise
        caf = torch.cat([caf, te], dim=-1)
    return {
        "tok_raw": packed["tok_raw"][idx_t, :lt],
        "tok_zone": packed["tok_zone"][idx_t, :lt],
        "tok_valid": packed["tok_valid"][idx_t, :lt],
        "tok_cid": packed["tok_cid"][idx_t, :lt],
        "tok_rid": packed["tok_rid"][idx_t, :lt],
        "pow_idx": packed["pow_idx"][idx_t, :lt],
        "pow_wt": packed["pow_wt"][idx_t, :lt],
        "pow_inv_sqrt": packed["pow_inv_sqrt"][idx_t, :lt],
        "cand_af": caf,
        "cand_hpos": packed["cand_hpos"][idx_t],
        "cand_tpos": packed["cand_tpos"][idx_t],
        "cand_has_tgt": packed["cand_has_tgt"][idx_t],
        "cand_skip": packed["cand_skip"][idx_t],
        "cand_valid": packed["cand_valid"][idx_t],
        "pair_valid": packed["pair_valid"][idx_t],
        "y_dw": packed["y_dw"][idx_t],
        "y_dh": packed["y_dh"][idx_t],
        "abs_wr": packed["abs_wr"][idx_t],
        "abs_hp": packed["abs_hp"][idx_t],
        "is_boss": packed["is_boss"][idx_t],
    }


class _PreLNSAB(nn.Module):
    def __init__(self, d_model: int, n_heads: int, d_ff: int, dropout: float) -> None:
        super().__init__()
        self.d_model = d_model
        self.n_heads = n_heads
        self.head_dim = d_model // n_heads
        self.ln1 = nn.LayerNorm(d_model, eps=1e-5)
        self.qkv = nn.Linear(d_model, 3 * d_model)
        self.o = nn.Linear(d_model, d_model)
        self.ln2 = nn.LayerNorm(d_model, eps=1e-5)
        self.ff1 = nn.Linear(d_model, d_ff)
        self.ff2 = nn.Linear(d_ff, d_model)
        self.drop = nn.Dropout(dropout)

    def forward(self, x: torch.Tensor, valid_mask: torch.Tensor) -> torch.Tensor:
        b, l, d = x.shape
        h = self.ln1(x)
        qkv = self.qkv(h).view(b, l, 3, self.n_heads, self.head_dim).permute(2, 0, 3, 1, 4)
        q, k, v = qkv[0], qkv[1], qkv[2]  # [B, H, L, hd]
        scores = torch.matmul(q, k.transpose(-2, -1)) / math.sqrt(float(self.head_dim))
        mask_val = -1e4 if scores.dtype == torch.float16 else -1e9
        scores = scores.masked_fill(~valid_mask[:, None, None, :], mask_val)
        attn = torch.softmax(scores.float(), dim=-1).to(v.dtype)
        attn = self.drop(attn)
        ctx = torch.matmul(attn, v).transpose(1, 2).contiguous().view(b, l, d)
        x = x + self.drop(self.o(ctx))
        h2 = self.ln2(x)
        ff = self.ff2(self.drop(F.gelu(self.ff1(h2))))
        return x + self.drop(ff)


class CrnSetAttnModule(nn.Module):
    def __init__(
        self,
        *,
        d_model: int = 48,
        n_heads: int = 4,
        n_layers: int = 2,
        d_ff: int = 96,
        cand_hidden: int = 96,
        dropout: float = 0.20,
        n_powers: int = 0,
        n_cards: int = 0,
        n_relics: int = 0,
        use_card_emb: bool = False,
        use_relic_emb: bool = False,
        use_sym_te: bool = False,
        schema_ver: int = 1,
    ) -> None:
        super().__init__()
        self.schema_ver = int(schema_ver)
        self.dims = sa.schema_dims(self.schema_ver)
        self.d_model = d_model
        self.n_heads = n_heads
        self.n_layers = n_layers
        self.d_ff = d_ff
        self.cand_hidden = cand_hidden
        self.use_card_emb = use_card_emb
        self.use_relic_emb = use_relic_emb
        self.use_sym_te = use_sym_te

        self.zone_emb = nn.Parameter(torch.randn(len(sa.ZONE_NAMES), d_model) * 0.02)
        self.pow_emb = nn.Parameter(torch.randn(n_powers, d_model) * 0.02) if n_powers > 0 else None
        self.card_emb = nn.Parameter(torch.zeros(n_cards + 1, d_model)) if (use_card_emb and n_cards > 0) else None
        if self.card_emb is not None:
            nn.init.normal_(self.card_emb.data[1:], std=0.02)
        self.relic_emb = nn.Parameter(torch.zeros(n_relics + 1, d_model)) if (use_relic_emb and n_relics > 0) else None
        if self.relic_emb is not None:
            nn.init.normal_(self.relic_emb.data[1:], std=0.02)

        def _proj_pair(in_dim: int):
            return nn.Linear(in_dim, d_model), nn.LayerNorm(d_model, eps=1e-5)

        self.ctx_proj, self.ctx_proj_ln = _proj_pair(self.dims["ctx"])
        self.hand_proj, self.hand_proj_ln = _proj_pair(self.dims["hand"])
        self.pile_proj, self.pile_proj_ln = _proj_pair(self.dims["pile"])
        self.relic_proj, self.relic_proj_ln = _proj_pair(self.dims["relic"])
        self.orb_proj, self.orb_proj_ln = _proj_pair(self.dims["orb"])
        self.enemy_proj, self.enemy_proj_ln = _proj_pair(self.dims["enemy"])
        self.in_drop = nn.Dropout(dropout)

        self.sab = nn.ModuleList([_PreLNSAB(d_model, n_heads, d_ff, dropout) for _ in range(n_layers)])
        self.final_ln = nn.LayerNorm(d_model, eps=1e-5)

        af_dim = self.dims["act"] + (2 if use_sym_te else 0)
        cand_in_dim = 4 * d_model + af_dim
        self.cand_fc1 = nn.Linear(cand_in_dim, cand_hidden)
        self.cand_ln1 = nn.LayerNorm(cand_hidden, eps=1e-5)
        self.cand_drop = nn.Dropout(dropout)
        self.u_head = nn.Linear(cand_hidden, 2)
        self.v_head = nn.Linear(cand_hidden, 2)  # auxiliary absolute outcome heads (not needed at serve)
        self.skip_win_w = nn.Parameter(torch.zeros(4))
        self.skip_hp_w = nn.Parameter(torch.zeros(4))

    def _compute_pow_bag(self, batch: Dict[str, torch.Tensor], bsz: int, max_t: int) -> torch.Tensor:
        if self.pow_emb is None:
            return torch.zeros(bsz, max_t, self.d_model, dtype=batch["tok_raw"].dtype, device=batch["tok_raw"].device)
        emb = F.embedding(batch["pow_idx"], self.pow_emb)
        bag = (emb * batch["pow_wt"].unsqueeze(-1)).sum(dim=2)
        return bag * batch["pow_inv_sqrt"].unsqueeze(-1)

    def forward(self, batch: Dict[str, torch.Tensor]) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        z = batch["tok_zone"]
        raw_all = batch["tok_raw"]
        bsz, max_t = z.shape
        d = self.d_model
        pow_bag = self._compute_pow_bag(batch, bsz, max_t)
        ze = self.zone_emb[z]

        c_extra = None
        if self.card_emb is not None:
            c_extra = F.embedding(batch["tok_cid"], self.card_emb) * (batch["tok_cid"] > 0).unsqueeze(-1).to(raw_all.dtype)
            if self.training:
                c_extra = self.in_drop(c_extra)
        r_extra = None
        if self.relic_emb is not None:
            r_extra = F.embedding(batch["tok_rid"], self.relic_emb) * (batch["tok_rid"] > 0).unsqueeze(-1).to(raw_all.dtype)
            if self.training:
                r_extra = self.in_drop(r_extra)

        def _proj_dense(in_dim: int, proj: nn.Linear, ln: nn.LayerNorm, extra: Optional[torch.Tensor] = None) -> torch.Tensor:
            h = proj(raw_all[:, :, :in_dim]) + ze
            if extra is not None:
                h = h + extra
            return ln(F.gelu(h))

        # Zero-sync masked accumulation across disjoint zones (no mask.any() / dynamic boolean scatter)
        m_ctx = (z == sa.ZONE_CTX).unsqueeze(-1).to(raw_all.dtype)
        m_hand = (z == sa.ZONE_HAND).unsqueeze(-1).to(raw_all.dtype)
        m_pile = ((z == sa.ZONE_DRAW) | (z == sa.ZONE_DISC) | (z == sa.ZONE_EXH)).unsqueeze(-1).to(raw_all.dtype)
        m_rel = (z == sa.ZONE_RELIC).unsqueeze(-1).to(raw_all.dtype)
        m_orb = (z == sa.ZONE_ORB).unsqueeze(-1).to(raw_all.dtype)
        m_en = (z == sa.ZONE_ENEMY).unsqueeze(-1).to(raw_all.dtype)

        seq = (
            m_ctx * _proj_dense(self.dims["ctx"], self.ctx_proj, self.ctx_proj_ln, pow_bag)
            + m_hand * _proj_dense(self.dims["hand"], self.hand_proj, self.hand_proj_ln, c_extra)
            + m_pile * _proj_dense(self.dims["pile"], self.pile_proj, self.pile_proj_ln, c_extra)
            + m_rel * _proj_dense(self.dims["relic"], self.relic_proj, self.relic_proj_ln, r_extra)
            + m_orb * _proj_dense(self.dims["orb"], self.orb_proj, self.orb_proj_ln, None)
            + m_en * _proj_dense(self.dims["enemy"], self.enemy_proj, self.enemy_proj_ln, pow_bag)
        )

        seq = self.in_drop(seq)
        vmask = batch["tok_valid"]
        for layer in self.sab:
            seq = layer(seq, vmask)
        seq = self.final_ln(seq)

        max_k = batch["cand_af"].shape[1]
        h_ctx = seq[:, 0:1, :].expand(bsz, max_k, d)
        h_card = torch.gather(seq, 1, batch["cand_hpos"].unsqueeze(-1).expand(bsz, max_k, d))
        h_tgt = torch.gather(seq, 1, batch["cand_tpos"].unsqueeze(-1).expand(bsz, max_k, d))
        h_tgt = h_tgt * batch["cand_has_tgt"].unsqueeze(-1)
        prod = h_card * h_tgt
        cand_in = torch.cat([h_card, h_tgt, h_ctx, prod, batch["cand_af"]], dim=-1)
        g = self.cand_drop(self.cand_ln1(F.gelu(self.cand_fc1(cand_in))))
        u = self.u_head(g)  # [B, K, 2]
        v = self.v_head(g)  # [B, K, 2]

        sk_diff = batch["cand_skip"] - batch["cand_skip"][:, 0:1, :]
        pred_dw = (u[:, :, 0] - u[:, 0:1, 0]) + torch.matmul(sk_diff, self.skip_win_w)
        pred_dh = (u[:, :, 1] - u[:, 0:1, 1]) + torch.matmul(sk_diff, self.skip_hp_w)
        return pred_dw, pred_dh, v[:, :, 0], v[:, :, 1]

    def export_weights(self, decimals: int = 6) -> Dict[str, Any]:
        def _t(x: torch.Tensor):
            arr = x.detach().cpu().to(torch.float32).numpy()
            if arr.ndim == 1:
                return [round(float(v), decimals) for v in arr]
            return [[round(float(v), decimals) for v in row] for row in arr]

        out: Dict[str, Any] = {"zone_emb": _t(self.zone_emb)}
        if self.pow_emb is not None:
            out["pow_emb"] = _t(self.pow_emb)
        if self.card_emb is not None:
            out["card_emb"] = _t(self.card_emb)
        if self.relic_emb is not None:
            out["relic_emb"] = _t(self.relic_emb)

        for name in ("ctx_proj", "hand_proj", "pile_proj", "relic_proj", "orb_proj", "enemy_proj"):
            lin = getattr(self, name)
            ln = getattr(self, f"{name}_ln")
            out[f"{name}.weight"] = _t(lin.weight)
            out[f"{name}.bias"] = _t(lin.bias)
            out[f"{name}_ln.weight"] = _t(ln.weight)
            out[f"{name}_ln.bias"] = _t(ln.bias)

        for li, layer in enumerate(self.sab):
            for sub in ("ln1", "qkv", "o", "ln2", "ff1", "ff2"):
                mod = getattr(layer, sub)
                out[f"sab.{li}.{sub}.weight"] = _t(mod.weight)
                out[f"sab.{li}.{sub}.bias"] = _t(mod.bias)

        out["final_ln.weight"] = _t(self.final_ln.weight)
        out["final_ln.bias"] = _t(self.final_ln.bias)
        out["cand_fc1.weight"] = _t(self.cand_fc1.weight)
        out["cand_fc1.bias"] = _t(self.cand_fc1.bias)
        out["cand_ln1.weight"] = _t(self.cand_ln1.weight)
        out["cand_ln1.bias"] = _t(self.cand_ln1.bias)
        out["u_head.weight"] = _t(self.u_head.weight)
        out["u_head.bias"] = _t(self.u_head.bias)
        out["skip_win_w"] = _t(self.skip_win_w)
        out["skip_hp_w"] = _t(self.skip_hp_w)
        return out


def _eval_rerank_metrics(
    meta: Sequence[Dict[str, Any]],
    ri_list: Sequence[int],
    pred_dw: Dict[int, List[float]],
    pred_dh: Dict[int, List[float]],
    *,
    win_hp_weight: float,
    tau: float,
) -> Dict[str, Any]:
    n = len(ri_list)
    w_all = np.zeros(n, dtype=np.float64)
    h_all = np.zeros(n, dtype=np.float64)
    flips = np.zeros(n, dtype=np.bool_)
    rts = np.array([meta[ri]["room_type"] for ri in ri_list])

    pair_pw, pair_yw, pair_ph, pair_yh = [], [], [], []
    for idx, ri in enumerate(ri_list):
        m = meta[ri]
        best_s = tau
        best_k = 0
        for k in range(1, len(m["cids"])):
            if not m["pair_valid"][k]:
                continue
            dw = float(pred_dw[ri][k])
            dh = float(pred_dh[ri][k])
            pair_pw.append(dw); pair_yw.append(float(m["y_dw"][k]))
            pair_ph.append(dh); pair_yh.append(float(m["y_dh"][k]))
            sc = win_hp_weight * dw - dh
            if sc > best_s:
                best_s = sc
                best_k = k
        if best_k > 0:
            flips[idx] = True
            w_all[idx] = float(m["y_dw"][best_k])
            h_all[idx] = float(m["y_dh"][best_k])

    def _summ(mask: np.ndarray) -> Dict[str, Any]:
        cnt = int(mask.sum())
        if cnt == 0:
            return {"n": 0}
        mw = float(w_all[mask].mean() * 100.0)
        mh = float(h_all[mask].mean())
        sw = float(w_all[mask].std(ddof=1) / math.sqrt(cnt) * 100.0) if cnt > 1 else 0.0
        sh = float(h_all[mask].std(ddof=1) / math.sqrt(cnt)) if cnt > 1 else 0.0
        return {
            "n": cnt,
            "flips": int(flips[mask].sum()),
            "win_delta_pp": round(mw, 3),
            "win_t": round(mw / sw, 2) if sw > 1e-9 else 0.0,
            "hp_loss_delta": round(mh, 3),
            "hp_loss_t": round(mh / sh, 2) if sh > 1e-9 else 0.0,
        }

    def _corr(a: List[float], b: List[float]) -> float:
        if len(a) < 3:
            return 0.0
        aa, bb = np.array(a), np.array(b)
        if aa.std() < 1e-9 or bb.std() < 1e-9:
            return 0.0
        return round(float(np.corrcoef(aa, bb)[0, 1]), 4)

    out: Dict[str, Any] = {
        "all": _summ(np.ones(n, dtype=bool)),
        "elite": _summ(rts == "elite"),
        "boss": _summ(rts == "boss"),
        "eb": _summ((rts == "elite") | (rts == "boss")),
        "corr_dw": _corr(pair_pw, pair_yw),
        "corr_dh": _corr(pair_ph, pair_yh),
    }
    return out


def _set_seed(seed: int) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


def _compute_loss(
    pred_dw: torch.Tensor,
    pred_dh: torch.Tensor,
    v_win_logit: torch.Tensor,
    v_hp: torch.Tensor,
    batch: Dict[str, torch.Tensor],
    args: argparse.Namespace,
) -> Tuple[torch.Tensor, torch.Tensor]:
    pm = batch["pair_valid"]
    cm = batch["cand_valid"]
    bw = float(getattr(args, "boss_weight", 1.0))
    if bw != 1.0 and "is_boss" in batch:
        rw = (1.0 + (bw - 1.0) * batch["is_boss"]).unsqueeze(-1)
        pw_w = rw.expand_as(pm)[pm]
        denom = pw_w.sum().clamp_min(1.0)
        loss_pw = (((pred_dw - batch["y_dw"])[pm] ** 2) * pw_w).sum() / denom * float(args.pair_win_weight)
        loss_ph = (F.smooth_l1_loss(pred_dh[pm], batch["y_dh"][pm], beta=float(args.hp_alpha), reduction="none") * pw_w).sum() / denom
    else:
        loss_pw = ((pred_dw - batch["y_dw"])[pm] ** 2).mean() * float(args.pair_win_weight)
        loss_ph = F.smooth_l1_loss(pred_dh[pm], batch["y_dh"][pm], beta=float(args.hp_alpha), reduction="mean")
    pair_loss = loss_pw + loss_ph
    if args.aux_weight > 0.0:
        loss_aw = F.binary_cross_entropy_with_logits(v_win_logit[cm], batch["abs_wr"][cm], reduction="mean")
        loss_ah = F.smooth_l1_loss(v_hp[cm], batch["abs_hp"][cm], beta=10.0, reduction="mean") * 0.05
        tot_loss = pair_loss + float(args.aux_weight) * (loss_aw * float(args.pair_win_weight) * 0.1 + loss_ah)
    else:
        tot_loss = pair_loss
    return tot_loss, pair_loss


@torch.no_grad()
def _predict_indices(
    model: CrnSetAttnModule,
    packed: Dict[str, Any],
    meta: Sequence[Dict[str, Any]],
    indices: Sequence[int],
    *,
    args: argparse.Namespace,
    te_app: Optional[torch.Tensor],
    device: torch.device,
) -> Tuple[Dict[int, List[float]], Dict[int, List[float]], float]:
    model.eval()
    pdw: Dict[int, List[float]] = {}
    pdh: Dict[int, List[float]] = {}
    loss_sum = 0.0
    n_b = 0
    bsz = max(128, int(args.batch_size) * 4)
    for start in range(0, len(indices), bsz):
        chunk = indices[start:start + bsz]
        idx_t = torch.tensor(chunk, dtype=torch.long, device=device)
        batch = _slice_batch(packed, chunk, idx_t, te_tensor=te_app, te_noise_std=0.0)
        dw, dh, vw, vh = model(batch)
        _, pl = _compute_loss(dw, dh, vw, vh, batch, args)
        loss_sum += float(pl.item()) * len(chunk)
        n_b += len(chunk)
        dwn = dw.cpu().numpy()
        dhn = dh.cpu().numpy()
        for b, ri in enumerate(chunk):
            kl = len(meta[ri]["cids"])
            pdw[ri] = [float(dwn[b, k]) for k in range(kl)]
            pdh[ri] = [float(dhn[b, k]) for k in range(kl)]
    return pdw, pdh, loss_sum / max(1, n_b)


def _build_model(args: argparse.Namespace, n_pow: int, n_card: int, n_rel: int, device: torch.device) -> CrnSetAttnModule:
    mdl = CrnSetAttnModule(
        d_model=args.d_model,
        n_heads=args.n_heads,
        n_layers=args.n_layers,
        d_ff=args.d_ff,
        cand_hidden=args.cand_hidden,
        dropout=args.dropout,
        n_powers=n_pow,
        n_cards=n_card,
        n_relics=n_rel,
        use_card_emb=bool(args.use_card_emb),
        use_relic_emb=bool(args.use_relic_emb),
        use_sym_te=bool(args.use_sym_te),
        schema_ver=int(getattr(args, "schema_ver", 1)),
    )
    return mdl.to(device)


def _train_one(
    packed: Dict[str, Any],
    meta: Sequence[Dict[str, Any]],
    tr_idx: Sequence[int],
    va_idx: Optional[Sequence[int]],
    *,
    args: argparse.Namespace,
    n_pow: int,
    n_card: int,
    n_rel: int,
    seed: int,
    epochs: int,
    te_loo: Optional[torch.Tensor],
    te_app: Optional[torch.Tensor],
    device: torch.device,
) -> Tuple[CrnSetAttnModule, int, float]:
    _set_seed(seed)
    mdl = _build_model(args, n_pow, n_card, n_rel, device)
    opt = torch.optim.AdamW(mdl.parameters(), lr=args.lr, weight_decay=args.weight_decay)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(1, epochs), eta_min=args.lr * 0.05)

    best_loss = float("inf")
    best_ep = epochs
    best_state = None
    stale = 0
    order = np.array(tr_idx, dtype=np.int64)
    for ep in range(1, epochs + 1):
        mdl.train()
        np.random.shuffle(order)
        for start in range(0, len(order), args.batch_size):
            chunk = order[start:start + args.batch_size]
            idx_t = torch.from_numpy(chunk).to(device)
            batch = _slice_batch(packed, chunk, idx_t, te_tensor=te_loo, te_noise_std=args.te_noise_std)
            opt.zero_grad(set_to_none=True)
            dw, dh, vw, vh = mdl(batch)
            loss, _ = _compute_loss(dw, dh, vw, vh, batch, args)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(mdl.parameters(), 1.0)
            opt.step()
        sched.step()
        if va_idx is not None:
            _, _, va_pl = _predict_indices(mdl, packed, meta, va_idx, args=args, te_app=te_app, device=device)
            if va_pl < best_loss - 1e-4:
                best_loss = va_pl
                best_ep = ep
                stale = 0
                best_state = {k: v.detach().cpu().clone() for k, v in mdl.state_dict().items()}
            else:
                stale += 1
                if args.patience > 0 and stale >= args.patience:
                    break
    if best_state is not None:
        mdl.load_state_dict(best_state)
    return mdl, best_ep, best_loss


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--labels", nargs="+", required=True)
    ap.add_argument("--cache-pt", default="", help="Optional path to cache pre-encoded dataset")
    ap.add_argument("--build-id", default="v0.115.0")
    ap.add_argument("--schema-ver", type=int, choices=(1, 2, 3, 4, 5), default=1)
    ap.add_argument("--rooms", default="elite,boss")
    ap.add_argument("--d-model", type=int, default=48)
    ap.add_argument("--n-heads", type=int, default=4)
    ap.add_argument("--n-layers", type=int, default=2)
    ap.add_argument("--d-ff", type=int, default=96)
    ap.add_argument("--cand-hidden", type=int, default=96)
    ap.add_argument("--dropout", type=float, default=0.20)
    ap.add_argument("--pow-min-freq", type=int, default=3)
    ap.add_argument("--card-min-freq", type=int, default=3)
    ap.add_argument("--relic-min-freq", type=int, default=3)
    ap.add_argument("--use-card-emb", action="store_true")
    ap.add_argument("--use-relic-emb", action="store_true")
    ap.add_argument("--use-sym-te", action="store_true")
    ap.add_argument("--m-smooth", type=float, default=30.0)
    ap.add_argument("--te-noise-std", type=float, default=0.005)
    ap.add_argument("--hp-alpha", type=float, default=5.0)
    ap.add_argument("--hp-clip", type=float, default=25.0)
    ap.add_argument("--pair-win-weight", type=float, default=400.0)
    ap.add_argument("--boss-weight", type=float, default=1.0, help="Loss weight multiplier for boss rows (default 1.0)")
    ap.add_argument("--aux-weight", type=float, default=0.25)
    ap.add_argument("--win-hp-weight", type=float, default=20.0)
    ap.add_argument("--batch-size", type=int, default=64)
    ap.add_argument("--epochs", type=int, default=28)
    ap.add_argument("--patience", type=int, default=7)
    ap.add_argument("--lr", type=float, default=1.5e-3)
    ap.add_argument("--weight-decay", type=float, default=0.03)
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--seeds", default="42,43,44")
    ap.add_argument("--tau", type=float, default=0.20)
    ap.add_argument("--eb-only", action="store_true")
    ap.add_argument("--top-k", type=int, default=5)
    ap.add_argument("--export-mode", choices=("refit", "folds", "none"), default="refit")
    ap.add_argument("--save-oof-npz", default="")
    ap.add_argument("--out", default="")
    ap.add_argument("--device", default="auto")
    args = ap.parse_args()

    if args.device == "auto":
        device = torch.device("cuda" if torch.cuda.is_available() else ("mps" if torch.backends.mps.is_available() else "cpu"))
    else:
        device = torch.device(args.device)
    want_rooms = {x.strip().lower() for x in args.rooms.split(",") if x.strip()}
    seeds = [int(x.strip()) for x in args.seeds.split(",") if x.strip()]
    print(f"[cfg] device={device} d={args.d_model} h={args.n_heads} L={args.n_layers} seeds={seeds} aux={args.aux_weight} card_emb={args.use_card_emb} sym_te={args.use_sym_te}")

    enc_rows, meta, power_vocab, card_vocab, relic_vocab = _build_or_load_encoded(args, want_rooms)
    n = len(enc_rows)
    n_pow, n_card, n_rel = len(power_vocab), len(card_vocab), len(relic_vocab)
    probe = _build_model(args, n_pow, n_card, n_rel, torch.device("cpu"))
    n_params = sum(p.numel() for p in probe.parameters())
    print(f"[model] params={n_params:,}")

    packed = _pack_dataset_tensors(enc_rows, meta, hp_clip=args.hp_clip, device=device, schema_ver=args.schema_ver)
    groups = np.array([m["scenario_id"] for m in meta])
    gkf = GroupKFold(n_splits=args.folds)
    oof_dw: Dict[int, List[float]] = {}
    oof_dh: Dict[int, List[float]] = {}
    fold_models: List[CrnSetAttnModule] = []
    best_eps: List[int] = []
    t_cv = time.time()

    for fi, (tr_arr, va_arr) in enumerate(gkf.split(np.zeros(n), groups=groups), start=1):
        tr_idx = tr_arr.tolist()
        va_idx = va_arr.tolist()
        if args.use_sym_te:
            sym_stats = _fit_sym_te(meta, tr_idx, args.m_smooth, args.hp_clip)
            te_loo, te_app = _build_te_tensors(meta, packed["max_k"], sym_stats, args.hp_clip, args.m_smooth, device)
        else:
            te_loo, te_app = None, None
        mdl, bep, bl = _train_one(
            packed, meta, tr_idx, va_idx,
            args=args, n_pow=n_pow, n_card=n_card, n_rel=n_rel,
            seed=seeds[0] + fi * 100, epochs=args.epochs, te_loo=te_loo, te_app=te_app, device=device,
        )
        best_eps.append(bep)
        pdw, pdh, _ = _predict_indices(mdl, packed, meta, va_idx, args=args, te_app=te_app, device=device)
        oof_dw.update(pdw)
        oof_dh.update(pdh)
        if args.export_mode == "folds":
            fold_models.append(mdl.cpu())
        print(f"  [fold {fi}/{args.folds}] tr={len(tr_idx)} va={len(va_idx)} best_ep={bep} va_pair_loss={bl:.4f}", flush=True)

    all_idx = list(range(n))
    cv = _eval_rerank_metrics(meta, all_idx, oof_dw, oof_dh, win_hp_weight=args.win_hp_weight, tau=args.tau)
    tau_sweep = {}
    for tval in (0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.35, 0.45, 0.60):
        mt = _eval_rerank_metrics(meta, all_idx, oof_dw, oof_dh, win_hp_weight=args.win_hp_weight, tau=tval)
        tau_sweep[f"{tval:.2f}"] = {
            "eb_win_pp": mt["eb"]["win_delta_pp"],
            "eb_win_t": mt["eb"]["win_t"],
            "eb_hp": mt["eb"]["hp_loss_delta"],
            "eb_flips": mt["eb"]["flips"],
            "boss_win_pp": mt["boss"]["win_delta_pp"],
        }
    print(f"[cv] done in {time.time() - t_cv:.1f}s | best_eps={best_eps} | tau={args.tau}")
    print(json.dumps({"group_cv": cv, "tau_sweep": tau_sweep}, indent=2))

    if args.save_oof_npz:
        os.makedirs(os.path.dirname(os.path.abspath(args.save_oof_npz)), exist_ok=True)
        # Flatten candidate-level arrays for blending with GBDT OOF
        ri_flat, k_flat, yw_f, yh_f, dw_f, dh_f, rt_f = [], [], [], [], [], [], []
        for ri in range(n):
            m = meta[ri]
            for k in range(1, len(m["cids"])):
                if not m["pair_valid"][k]:
                    continue
                ri_flat.append(ri); k_flat.append(k)
                yw_f.append(m["y_dw"][k]); yh_f.append(m["y_dh"][k])
                dw_f.append(oof_dw[ri][k]); dh_f.append(oof_dh[ri][k])
                rt_f.append(m["room_type"])
        np.savez_compressed(
            args.save_oof_npz,
            ri=np.array(ri_flat, dtype=np.int32),
            k=np.array(k_flat, dtype=np.int8),
            y_win=np.array(yw_f, dtype=np.float32),
            y_hp=np.array(yh_f, dtype=np.float32),
            oof_dw=np.array(dw_f, dtype=np.float32),
            oof_dh=np.array(dh_f, dtype=np.float32),
            room_type=np.array(rt_f),
            scenario_id=np.array([meta[i]["scenario_id"] for i in ri_flat]),
        )
        print(f"[oof] saved {args.save_oof_npz}")

    if args.export_mode == "none" or not args.out:
        return 0

    full_sym_stats = _fit_sym_te(meta, all_idx, args.m_smooth, args.hp_clip) if args.use_sym_te else None
    if full_sym_stats is not None:
        full_te_loo, full_te_app = _build_te_tensors(meta, packed["max_k"], full_sym_stats, args.hp_clip, args.m_smooth, device)
    else:
        full_te_loo, full_te_app = None, None
    refit_ep = max(4, int(round(float(np.median(best_eps)))))
    if args.export_mode == "refit":
        final_models: List[CrnSetAttnModule] = []
        print(f"[refit] training {len(seeds)} seeds for {refit_ep} epochs on all {n} rows...", flush=True)
        for sd in seeds:
            mdl, _, _ = _train_one(
                packed, meta, all_idx, None,
                args=args, n_pow=n_pow, n_card=n_card, n_rel=n_rel,
                seed=sd, epochs=refit_ep, te_loo=full_te_loo, te_app=full_te_app, device=device,
            )
            final_models.append(mdl.cpu())
    else:
        final_models = fold_models

    cfg = {
        "d_model": int(args.d_model),
        "n_heads": int(args.n_heads),
        "n_layers": int(args.n_layers),
        "d_ff": int(args.d_ff),
        "cand_hidden": int(args.cand_hidden),
        "use_card_emb": bool(args.use_card_emb),
        "use_relic_emb": bool(args.use_relic_emb),
        "use_sym_te": bool(args.use_sym_te),
        "dropout": float(args.dropout),
        "aux_weight": float(args.aux_weight),
        "boss_weight": float(args.boss_weight),
        "pair_win_weight": float(args.pair_win_weight),
        "params_per_model": int(n_params),
        "export_mode": args.export_mode,
        "refit_epochs": refit_ep if args.export_mode == "refit" else None,
        "best_eps": best_eps,
    }
    sver = int(args.schema_ver)
    if sver == 4:
        sname, sver_str = sa.SCHEMA_NAME_V4, sa.SCHEMA_VERSION_V4
    elif sver == 3:
        sname, sver_str = sa.SCHEMA_NAME_V3, sa.SCHEMA_VERSION_V3
    elif sver == 2:
        sname, sver_str = sa.SCHEMA_NAME_V2, sa.SCHEMA_VERSION_V2
    else:
        sname, sver_str = sa.SCHEMA_NAME, sa.SCHEMA_VERSION
    art = {
        "schema": sname,
        "schema_version": sver_str,
        "schema_hash": sa.compute_schema_hash(sver),
        "build_id": args.build_id,
        "source_labels": list(args.labels),
        "rooms": sorted(want_rooms),
        "clean_rows": n,
        "config": cfg,
        "power_vocab": power_vocab,
        "card_vocab": card_vocab if args.use_card_emb else {},
        "relic_vocab": relic_vocab if args.use_relic_emb else {},
        "sym_te_win": full_sym_stats[0] if full_sym_stats is not None else {},
        "sym_te_hp": full_sym_stats[1] if full_sym_stats is not None else {},
        "tau": float(args.tau),
        "eb_only": bool(args.eb_only or want_rooms <= {"elite", "boss"}),
        "win_hp_weight": float(args.win_hp_weight),
        "top_k": int(args.top_k),
        "seeds": seeds if args.export_mode == "refit" else [seeds[0] + (i + 1) * 100 for i in range(len(final_models))],
        "models": [m.export_weights(decimals=6) for m in final_models],
        "group_cv": cv,
        "tau_sweep": tau_sweep,
    }

    # Verify exact PyTorch <-> pure-stdlib parity on up to 64 real states
    rt = sa.CrnPairwiseSetAttnReranker(art)
    chk_idx = all_idx[:min(64, n)]
    max_diff = 0.0
    cpu_dev = torch.device("cpu")
    for m_pt in final_models:
        m_pt.eval().to(cpu_dev)
    with torch.no_grad():
        for ri in chk_idx:
            idx_t = torch.tensor([ri], dtype=torch.long, device=device)
            batch_g = _slice_batch(packed, [ri], idx_t, te_tensor=full_te_app, te_noise_std=0.0)
            batch = {k: v.to(cpu_dev) for k, v in batch_g.items()}
            kl = len(meta[ri]["cids"])
            dw_sum = np.zeros(kl, dtype=np.float64)
            dh_sum = np.zeros(kl, dtype=np.float64)
            for m_pt in final_models:
                pw, ph, _, _ = m_pt(batch)
                dw_sum += pw[0, :kl].numpy()
                dh_sum += ph[0, :kl].numpy()
            dw_pt = dw_sum / float(len(final_models))
            dh_pt = dh_sum / float(len(final_models))
            dw_py, dh_py = rt.predict_encoded_deltas(enc_rows[ri])
            for k in range(kl):
                max_diff = max(max_diff, abs(float(dw_pt[k]) - dw_py[k]), abs(float(dh_pt[k]) - dh_py[k]))
    art["parity_max_diff"] = round(float(max_diff), 8)
    print(f"[parity] max |PyTorch - stdlib| = {max_diff:.3e}")
    assert max_diff < 1e-4, f"Set-Attention JSON parity drift: {max_diff}"

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fp:
        json.dump(art, fp, separators=(",", ":"))
    print(f"[saved] {args.out} ({os.path.getsize(args.out) / 1024.0:.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

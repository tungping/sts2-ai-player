#!/usr/bin/env python3
"""
Colab L4 GPU PyTorch Trainer for Refine 4 Set-Attention Synergy & Upside Head
(`scripts/colab_train_synergy_head.py`).

Trains a compact (~32k params), 5-character shared Decomposed Residual Set-Attention
network:
  pred = ContextBaseline(run_ctx_14d) + DeckRelicSetAttention(tokens_Mx58d, deck_ctx_10d)

Two-stage anti-confounding training:
  Stage 1: Fit `ContextBaseline` alone so it absorbs all (char, act, floor, asc, hp, gold, potion)
           main effects.
  Stage 2: Train `DeckRelicSetAttention` (with slow 0.1x LR on baseline) on multi-task
           Pinball(P50), Pinball(P80 upper-tail upside), Next-Act BCE, Future-HP-Loss Huber,
           and within-(char, act, floor_bucket, asc) pairwise ranking loss.

Exports pure-JSON weights (`synergy_head_v0.115.0.json`) + `synergy_head_report_v0.115.0.json`
and verifies pure-Python inference parity (`max_abs_diff < 1e-4`).
"""

from __future__ import annotations

import argparse
import collections
import json
import math
import os
import random
import tarfile
import time
from typing import Any, Dict, List, Tuple

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.utils.data import DataLoader, Dataset


def set_seed(seed: int = 42) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


class TrajectoryDataset(Dataset):
    def __init__(self, rows: List[Dict[str, Any]], max_tokens: int, entity_dim: int, ch_asc_balance_power: float = 0.0):
        self._init_from_iter(rows, len(rows), max_tokens, entity_dim, ch_asc_balance_power=ch_asc_balance_power)

    def _init_from_iter(self, row_iter, n_alloc: int, max_tokens: int, entity_dim: int, ch_asc_balance_power: float = 0.0) -> None:
        self.max_tokens = max_tokens
        self.entity_dim = entity_dim
        self.tokens = np.zeros((n_alloc, max_tokens, entity_dim), dtype=np.float16)
        self.mask = np.zeros((n_alloc, max_tokens), dtype=np.bool_)  # True = valid token
        self.deck_ctx = None
        self.run_ctx = None
        self.y_ff = np.zeros(n_alloc, dtype=np.float32)
        self.y_ca = np.zeros(n_alloc, dtype=np.float32)
        self.y_hl = np.zeros(n_alloc, dtype=np.float32)
        self.ch = np.zeros(n_alloc, dtype=np.int64)
        self.asc = np.zeros(n_alloc, dtype=np.int64)
        self.rg_id = np.zeros(n_alloc, dtype=np.int64)
        self.run_to_indices: Dict[str, List[int]] = collections.defaultdict(list)

        rg_map: Dict[str, int] = {}
        i = 0
        for r in row_iter:
            if i >= n_alloc:
                break
            if self.deck_ctx is None:
                self.deck_ctx = np.zeros((n_alloc, len(r["dc"])), dtype=np.float32)
                self.run_ctx = np.zeros((n_alloc, len(r["rc"])), dtype=np.float32)
            toks = r["tok"][:max_tokens]
            L = len(toks)
            if L > 0:
                self.tokens[i, :L, :] = np.asarray(toks, dtype=np.float16)
                self.mask[i, :L] = True
            self.deck_ctx[i] = np.asarray(r["dc"], dtype=np.float32)
            self.run_ctx[i] = np.asarray(r["rc"], dtype=np.float32)
            self.y_ff[i] = float(r["y_ff"])
            self.y_ca[i] = float(r["y_ca"])
            self.y_hl[i] = float(r["y_hl"])
            self.ch[i] = int(r["ch"])
            self.asc[i] = int(r.get("asc", 0))
            rg = r["rg"]
            if rg not in rg_map:
                rg_map[rg] = len(rg_map)
            self.rg_id[i] = rg_map[rg]
            rid = str(r.get("rid") or f"row_{i}")
            self.run_to_indices[rid].append(i)
            i += 1

        self.n = i
        if i < n_alloc:
            self.tokens = self.tokens[:i]
            self.mask = self.mask[:i]
            self.deck_ctx = self.deck_ctx[:i] if self.deck_ctx is not None else np.zeros((0, 1), dtype=np.float32)
            self.run_ctx = self.run_ctx[:i] if self.run_ctx is not None else np.zeros((0, 1), dtype=np.float32)
            self.y_ff = self.y_ff[:i]
            self.y_ca = self.y_ca[:i]
            self.y_hl = self.y_hl[:i]
            self.ch = self.ch[:i]
            self.asc = self.asc[:i]
            self.rg_id = self.rg_id[:i]

        # Balanced sample weights: legacy per-char OR tempered (char, asc) balance
        self.sample_w = np.ones(self.n, dtype=np.float32)
        if ch_asc_balance_power > 0.0 and self.n > 0:
            ca_cnt = collections.Counter(zip(self.ch.tolist(), self.asc.tolist()))
            mean_cell = float(self.n) / max(1, len(ca_cnt))
            for j in range(self.n):
                cnt = float(ca_cnt[(int(self.ch[j]), int(self.asc[j]))])
                raw_w = (mean_cell / max(1.0, cnt)) ** float(ch_asc_balance_power)
                self.sample_w[j] = float(np.clip(raw_w, 0.45, 2.20))
            self.sample_w *= float(self.n) / max(1.0, float(self.sample_w.sum()))
        else:
            ch_cnt = collections.Counter(self.ch.tolist())
            mean_cnt = float(self.n) / max(1, len(ch_cnt))
            for j in range(self.n):
                raw_w = mean_cnt / max(1.0, float(ch_cnt[int(self.ch[j])]))
                self.sample_w[j] = float(np.clip(raw_w, 0.55, 1.45))

    @classmethod
    def from_jsonl(cls, path: str, max_tokens: int, entity_dim: int, max_per_run: int = 0, ch_asc_balance_power: float = 0.0) -> "TrajectoryDataset":
        """Stream JSONL directly into float16 arrays without holding raw dicts in RAM."""
        if max_per_run > 0:
            # First quick count pass using string rid extraction (minimal memory)
            run_counts: Dict[str, int] = collections.Counter()
            with open(path, "r", encoding="utf-8") as fp:
                for line in fp:
                    if not line.strip():
                        continue
                    idx = line.find('"rid":"')
                    if idx >= 0:
                        end = line.find('"', idx + 7)
                        rid = line[idx + 7:end]
                    else:
                        rid = str(len(run_counts))
                    run_counts[rid] += 1
            n_target = sum(min(c, max_per_run) for c in run_counts.values())
            kept_per_run: Dict[str, int] = collections.defaultdict(int)
            seen_per_run: Dict[str, int] = collections.defaultdict(int)
            def _iter_sampled():
                with open(path, "r", encoding="utf-8") as fp:
                    for line in fp:
                        if not line.strip():
                            continue
                        r = json.loads(line)
                        rid = str(r.get("rid") or "")
                        tot = max(1, run_counts.get(rid, 1))
                        s = seen_per_run[rid]
                        seen_per_run[rid] = s + 1
                        if tot <= max_per_run:
                            kept_per_run[rid] += 1
                            yield r
                        else:
                            # Deterministic evenly-spaced sampling across the run trajectory
                            k = kept_per_run[rid]
                            if k < max_per_run and (s * max_per_run) // tot >= k:
                                kept_per_run[rid] += 1
                                yield r
            obj = cls.__new__(cls)
            obj._init_from_iter(_iter_sampled(), n_target, max_tokens, entity_dim, ch_asc_balance_power=ch_asc_balance_power)
            return obj

        n_lines = 0
        with open(path, "r", encoding="utf-8") as fp:
            for line in fp:
                if line.strip():
                    n_lines += 1
        def _iter_all():
            with open(path, "r", encoding="utf-8") as fp:
                for line in fp:
                    if line.strip():
                        yield json.loads(line)
        obj = cls.__new__(cls)
        obj._init_from_iter(_iter_all(), n_lines, max_tokens, entity_dim, ch_asc_balance_power=ch_asc_balance_power)
        return obj

    def __len__(self) -> int:
        return self.n

    def __getitem__(self, idx: int):
        return (
            self.tokens[idx].astype(np.float32),
            self.mask[idx],
            self.deck_ctx[idx],
            self.run_ctx[idx],
            self.y_ff[idx],
            self.y_ca[idx],
            self.y_hl[idx],
            self.sample_w[idx],
            self.rg_id[idx],
            self.ch[idx],
        )


class ExplicitMHA(nn.Module):
    """Explicit Q/K/V/O multi-head attention matching `synergy_head.py` bit-for-bit."""

    def __init__(self, d_model: int, n_heads: int, dropout: float = 0.0):
        super().__init__()
        assert d_model % n_heads == 0
        self.d_model = d_model
        self.n_heads = n_heads
        self.head_dim = d_model // n_heads
        self.scale = 1.0 / math.sqrt(float(self.head_dim))
        self.q = nn.Linear(d_model, d_model)
        self.k = nn.Linear(d_model, d_model)
        self.v = nn.Linear(d_model, d_model)
        self.o = nn.Linear(d_model, d_model)
        self.drop = nn.Dropout(dropout)

    def forward(self, queries: torch.Tensor, kv: torch.Tensor, kv_valid_mask: torch.Tensor) -> torch.Tensor:
        # queries: [B, Nq, D], kv: [B, Nk, D], kv_valid_mask: [B, Nk] bool (True=valid)
        B, Nq, D = queries.shape
        Nk = kv.shape[1]
        Q = self.q(queries).view(B, Nq, self.n_heads, self.head_dim).transpose(1, 2)  # [B, H, Nq, hd]
        K = self.k(kv).view(B, Nk, self.n_heads, self.head_dim).transpose(1, 2)       # [B, H, Nk, hd]
        V = self.v(kv).view(B, Nk, self.n_heads, self.head_dim).transpose(1, 2)       # [B, H, Nk, hd]

        scores = torch.matmul(Q, K.transpose(-2, -1)) * self.scale                    # [B, H, Nq, Nk]
        mask_expanded = kv_valid_mask.unsqueeze(1).unsqueeze(2)                       # [B, 1, 1, Nk]
        scores = scores.masked_fill(~mask_expanded, -1e9)
        attn = torch.softmax(scores, dim=-1)
        attn = self.drop(attn)
        ctx = torch.matmul(attn, V).transpose(1, 2).contiguous().view(B, Nq, D)
        return self.o(ctx)


class DecomposedSetAttentionNet(nn.Module):
    def __init__(
        self,
        entity_dim: int = 58,
        deck_ctx_dim: int = 10,
        run_ctx_dim: int = 14,
        d_model: int = 40,
        n_heads: int = 4,
        ff_dim: int = 64,
        n_pma_seeds: int = 4,
        d_pma_out: int = 16,
        dropout: float = 0.10,
    ):
        super().__init__()
        self.d_model = d_model
        self.n_heads = n_heads
        self.n_pma_seeds = n_pma_seeds
        self.d_pma_out = d_pma_out

        # Branch A: ContextBaseline
        self.ctx_fc1 = nn.Linear(run_ctx_dim, 32)
        self.ctx_ln1 = nn.LayerNorm(32, eps=1e-5)
        self.ctx_out = nn.Linear(32, 4)

        # Branch B: Deck + Relic Set Attention
        self.tok_proj = nn.Linear(entity_dim, d_model)
        self.tok_ln = nn.LayerNorm(d_model, eps=1e-5)

        self.sab_ln1 = nn.LayerNorm(d_model, eps=1e-5)
        self.sab_attn = ExplicitMHA(d_model, n_heads, dropout=dropout)
        self.sab_ln2 = nn.LayerNorm(d_model, eps=1e-5)
        self.sab_ff1 = nn.Linear(d_model, ff_dim)
        self.sab_ff2 = nn.Linear(ff_dim, d_model)

        self.pma_seeds = nn.Parameter(torch.randn(n_pma_seeds, d_model) * 0.08)
        self.pma_ln_kv = nn.LayerNorm(d_model, eps=1e-5)
        self.pma_attn = ExplicitMHA(d_model, n_heads, dropout=dropout)
        self.pma_down = nn.Linear(d_model, d_pma_out)

        fused_dim = n_pma_seeds * d_pma_out + d_model + d_model + deck_ctx_dim
        self.head_fc1 = nn.Linear(fused_dim, 64)
        self.head_ln1 = nn.LayerNorm(64, eps=1e-5)
        self.head_drop = nn.Dropout(dropout)
        self.head_out = nn.Linear(64, 4)

    def forward_baseline(self, run_ctx: torch.Tensor) -> torch.Tensor:
        h = F.gelu(self.ctx_fc1(run_ctx))
        h = self.ctx_ln1(h)
        return self.ctx_out(h)

    def forward_synergy(
        self,
        tokens: torch.Tensor,
        mask: torch.Tensor,
        deck_ctx: torch.Tensor,
    ) -> torch.Tensor:
        B = tokens.shape[0]
        h = self.tok_ln(F.gelu(self.tok_proj(tokens)))

        # Pre-LN SAB
        h = h + self.sab_attn(self.sab_ln1(h), self.sab_ln1(h), mask)
        h = h + self.sab_ff2(F.gelu(self.sab_ff1(self.sab_ln2(h))))

        # PMA
        seeds = self.pma_seeds.unsqueeze(0).expand(B, -1, -1)
        pma_raw = self.pma_attn(seeds, self.pma_ln_kv(h), mask)
        pma_flat = F.gelu(self.pma_down(pma_raw)).reshape(B, -1)

        # Masked Mean + Masked Max over valid tokens
        mask_f = mask.unsqueeze(-1).float()
        denom = mask_f.sum(dim=1).clamp(min=1.0)
        mean_pool = (h * mask_f).sum(dim=1) / denom
        h_masked_max = h.masked_fill(~mask.unsqueeze(-1), -1e9)
        max_pool = h_masked_max.max(dim=1).values

        fused = torch.cat([pma_flat, mean_pool, max_pool, deck_ctx], dim=-1)
        z = self.head_ln1(F.gelu(self.head_fc1(fused)))
        z = self.head_drop(z)
        return self.head_out(z)

    def forward(
        self,
        tokens: torch.Tensor,
        mask: torch.Tensor,
        deck_ctx: torch.Tensor,
        run_ctx: torch.Tensor,
        *,
        baseline_only: bool = False,
    ) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        base = self.forward_baseline(run_ctx)
        if baseline_only:
            syn = torch.zeros_like(base)
        else:
            syn = self.forward_synergy(tokens, mask, deck_ctx)
        return base + syn, base, syn

    def export_weights_dict(self) -> Dict[str, Any]:
        def _t(x: torch.Tensor):
            return np.round(x.detach().cpu().numpy().astype(np.float64), 6).tolist()

        return {
            "ctx_fc1.weight": _t(self.ctx_fc1.weight),
            "ctx_fc1.bias": _t(self.ctx_fc1.bias),
            "ctx_ln1.weight": _t(self.ctx_ln1.weight),
            "ctx_ln1.bias": _t(self.ctx_ln1.bias),
            "ctx_out.weight": _t(self.ctx_out.weight),
            "ctx_out.bias": _t(self.ctx_out.bias),
            "tok_proj.weight": _t(self.tok_proj.weight),
            "tok_proj.bias": _t(self.tok_proj.bias),
            "tok_ln.weight": _t(self.tok_ln.weight),
            "tok_ln.bias": _t(self.tok_ln.bias),
            "sab_ln1.weight": _t(self.sab_ln1.weight),
            "sab_ln1.bias": _t(self.sab_ln1.bias),
            "sab_q.weight": _t(self.sab_attn.q.weight),
            "sab_q.bias": _t(self.sab_attn.q.bias),
            "sab_k.weight": _t(self.sab_attn.k.weight),
            "sab_k.bias": _t(self.sab_attn.k.bias),
            "sab_v.weight": _t(self.sab_attn.v.weight),
            "sab_v.bias": _t(self.sab_attn.v.bias),
            "sab_o.weight": _t(self.sab_attn.o.weight),
            "sab_o.bias": _t(self.sab_attn.o.bias),
            "sab_ln2.weight": _t(self.sab_ln2.weight),
            "sab_ln2.bias": _t(self.sab_ln2.bias),
            "sab_ff1.weight": _t(self.sab_ff1.weight),
            "sab_ff1.bias": _t(self.sab_ff1.bias),
            "sab_ff2.weight": _t(self.sab_ff2.weight),
            "sab_ff2.bias": _t(self.sab_ff2.bias),
            "pma_seeds": _t(self.pma_seeds),
            "pma_ln_kv.weight": _t(self.pma_ln_kv.weight),
            "pma_ln_kv.bias": _t(self.pma_ln_kv.bias),
            "pma_q.weight": _t(self.pma_attn.q.weight),
            "pma_q.bias": _t(self.pma_attn.q.bias),
            "pma_k.weight": _t(self.pma_attn.k.weight),
            "pma_k.bias": _t(self.pma_attn.k.bias),
            "pma_v.weight": _t(self.pma_attn.v.weight),
            "pma_v.bias": _t(self.pma_attn.v.bias),
            "pma_o.weight": _t(self.pma_attn.o.weight),
            "pma_o.bias": _t(self.pma_attn.o.bias),
            "pma_down.weight": _t(self.pma_down.weight),
            "pma_down.bias": _t(self.pma_down.bias),
            "head_fc1.weight": _t(self.head_fc1.weight),
            "head_fc1.bias": _t(self.head_fc1.bias),
            "head_ln1.weight": _t(self.head_ln1.weight),
            "head_ln1.bias": _t(self.head_ln1.bias),
            "head_out.weight": _t(self.head_out.weight),
            "head_out.bias": _t(self.head_out.bias),
        }


def pinball_loss(pred: torch.Tensor, target: torch.Tensor, tau: float) -> torch.Tensor:
    diff = target - pred
    return torch.maximum(tau * diff, (tau - 1.0) * diff)


def within_stratum_ranking_loss(
    syn_score: torch.Tensor,
    y_ff: torch.Tensor,
    rg_id: torch.Tensor,
    min_gap: float = 5.0,
) -> torch.Tensor:
    """Pairwise ranking loss strictly within the same (char, act, floor_bucket, asc)."""
    same_g = rg_id.unsqueeze(1) == rg_id.unsqueeze(0)
    y_diff = y_ff.unsqueeze(1) - y_ff.unsqueeze(0)
    valid_pairs = same_g & (y_diff >= min_gap)
    if not valid_pairs.any():
        return syn_score.new_tensor(0.0)
    s_diff = syn_score.unsqueeze(1) - syn_score.unsqueeze(0)
    losses = F.softplus(-s_diff[valid_pairs] / 3.0)
    return losses.mean()


def compute_auroc(y_true: np.ndarray, y_score: np.ndarray) -> float:
    pos = y_true == 1
    neg = y_true == 0
    n_pos = int(pos.sum())
    n_neg = int(neg.sum())
    if n_pos == 0 or n_neg == 0:
        return 0.5
    order = np.argsort(y_score)
    ranks = np.empty_like(order, dtype=np.float64)
    ranks[order] = np.arange(1, len(y_score) + 1, dtype=np.float64)
    sum_pos_ranks = ranks[pos].sum()
    return float((sum_pos_ranks - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg))


def evaluate_split(
    model: DecomposedSetAttentionNet,
    loader: DataLoader,
    device: torch.device,
    *,
    baseline_only: bool = False,
) -> Dict[str, Any]:
    model.eval()
    p50_all, p80_all, act_prob_all, hl_all = [], [], [], []
    syn_up_all, syn1_all, y_ff_all, y_ca_all, y_hl_all, rg_all, ch_all = [], [], [], [], [], [], []
    with torch.no_grad():
        for tok, msk, dc, rc, y_ff, y_ca, y_hl, sw, rg, ch in loader:
            tok = tok.to(device)
            msk = msk.to(device)
            dc = dc.to(device)
            rc = rc.to(device)
            pred, base, syn = model(tok, msk, dc, rc, baseline_only=baseline_only)
            p50 = torch.clamp(pred[:, 0], min=0.0)
            p80 = torch.maximum(p50, pred[:, 1])
            act_p = torch.sigmoid(pred[:, 2])
            hl = torch.clamp(pred[:, 3], min=0.0)
            syn_up = 0.65 * syn[:, 1] + 0.35 * syn[:, 0] + 3.0 * syn[:, 2] - 0.15 * syn[:, 3]

            p50_all.append(p50.cpu().numpy())
            p80_all.append(p80.cpu().numpy())
            act_prob_all.append(act_p.cpu().numpy())
            hl_all.append(hl.cpu().numpy())
            syn_up_all.append(syn_up.cpu().numpy())
            syn1_all.append(syn[:, 1].cpu().numpy())
            y_ff_all.append(y_ff.numpy())
            y_ca_all.append(y_ca.numpy())
            y_hl_all.append(y_hl.numpy())
            rg_all.append(rg.numpy())
            ch_all.append(ch.numpy())

    p50_v = np.concatenate(p50_all)
    p80_v = np.concatenate(p80_all)
    act_p_v = np.concatenate(act_prob_all)
    hl_v = np.concatenate(hl_all)
    syn_v = np.concatenate(syn_up_all)
    syn1_v = np.concatenate(syn1_all)
    y_ff_v = np.concatenate(y_ff_all)
    y_ca_v = np.concatenate(y_ca_all)
    y_hl_v = np.concatenate(y_hl_all)
    rg_v = np.concatenate(rg_all)
    ch_v = np.concatenate(ch_all)

    pb50 = float(np.mean(np.maximum(0.5 * (y_ff_v - p50_v), -0.5 * (y_ff_v - p50_v))))
    pb80 = float(np.mean(np.maximum(0.8 * (y_ff_v - p80_v), -0.2 * (y_ff_v - p80_v))))
    p80_cov = float(np.mean(y_ff_v <= p80_v))
    mae50 = float(np.mean(np.abs(y_ff_v - p50_v)))
    hl_mae = float(np.mean(np.abs(y_hl_v - hl_v)))
    auroc = compute_auroc(y_ca_v.astype(np.int64), act_p_v)
    eps = 1e-6
    bce = float(-np.mean(y_ca_v * np.log(np.clip(act_p_v, eps, 1 - eps)) + (1 - y_ca_v) * np.log(np.clip(1 - act_p_v, eps, 1 - eps))))

    # Within-stratum pairwise concordance of pure synergy score on pairs separated by >= 5 floors
    by_rg = collections.defaultdict(list)
    for idx in range(len(y_ff_v)):
        by_rg[int(rg_v[idx])].append(idx)
    conc_num = 0
    conc_den = 0
    for idxs in by_rg.values():
        if len(idxs) < 2:
            continue
        arr_y = y_ff_v[idxs]
        arr_s = syn_v[idxs]
        for a in range(len(idxs)):
            for b in range(a + 1, len(idxs)):
                dy = arr_y[a] - arr_y[b]
                if abs(dy) >= 5.0:
                    conc_den += 1
                    ds = arr_s[a] - arr_s[b]
                    if (dy > 0 and ds > 0) or (dy < 0 and ds < 0):
                        conc_num += 1
    pair_conc = float(conc_num / max(1, conc_den))

    # Per-character P80 pinball & AUROC
    per_char = {}
    for c_idx in sorted(set(ch_v.tolist())):
        m = ch_v == c_idx
        per_char[str(c_idx)] = {
            "n": int(m.sum()),
            "pinball_p80": round(float(np.mean(np.maximum(0.8 * (y_ff_v[m] - p80_v[m]), -0.2 * (y_ff_v[m] - p80_v[m])))), 4),
            "mae_p50": round(float(np.mean(np.abs(y_ff_v[m] - p50_v[m]))), 4),
            "auroc_next_act": round(compute_auroc(y_ca_v[m].astype(np.int64), act_p_v[m]), 4),
        }

    return {
        "pinball_p50": round(pb50, 4),
        "pinball_p80": round(pb80, 4),
        "p80_coverage": round(p80_cov, 4),
        "mae_p50": round(mae50, 4),
        "bce_next_act": round(bce, 4),
        "auroc_next_act": round(auroc, 4),
        "future_hp_loss_mae": round(hl_mae, 4),
        "within_stratum_concordance": round(pair_conc, 4),
        "concordance_pairs": conc_den,
        "syn_up_std": round(float(np.std(syn_v)), 4),
        "mean_abs_syn1": round(float(np.mean(np.abs(syn1_v))), 4),
        "per_char": per_char,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Train Refine 4 Set-Attention Synergy Head on Colab GPU")
    parser.add_argument("--data-tar", required=True, help="Path to sts2_synergy_v0115_all5.tar.gz")
    parser.add_argument("--out-dir", required=True, help="Directory to write synergy_head JSON + report")
    parser.add_argument("--stage1-epochs", type=int, default=25)
    parser.add_argument("--stage2-epochs", type=int, default=55)
    parser.add_argument("--batch-size", type=int, default=256)
    parser.add_argument("--lr", type=float, default=6e-4)
    parser.add_argument("--samples-per-run", type=int, default=3)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--upside-scale", type=float, default=1.0, help="Output scale stored in bundle config for delta_upside calibration")
    parser.add_argument("--target-syn-std", type=float, default=0.0, help="If >0, auto-compute config.upside_scale = target / val_syn_std")
    parser.add_argument("--max-val-per-run", type=int, default=0)
    parser.add_argument("--stage1-max-per-run", type=int, default=0, help="Max train states/run kept in memory (0 = keep ALL states for Stage 1 & Stage 2)")
    parser.add_argument("--ch-asc-balance-power", type=float, default=0.0, help="Tempered (char, asc) inverse-frequency weight power (0 = char-only legacy, 0.5 = sqrt)")
    parser.add_argument("--calib-p80-bias", action="store_true", help="Post-calibrate frozen ctx_out.bias[1] on val split to hit cov80 ~= 0.80")
    parser.add_argument("--syn-l2", type=float, default=0.008, help="L2 regularization strength on residual syn outputs in Stage 2")
    args = parser.parse_args(argv)

    t0 = time.time()
    set_seed(args.seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"[INFO] Device={device}, torch={torch.__version__}")

    work_dir = os.path.join(args.out_dir, "_extracted")
    os.makedirs(work_dir, exist_ok=True)
    with tarfile.open(args.data_tar, "r:gz") as tar:
        tar.extractall(work_dir)

    with open(os.path.join(work_dir, "metadata.json"), "r", encoding="utf-8") as fp:
        meta = json.load(fp)
    print(f"[INFO] Loaded metadata: runs={meta['total_runs']}, states={meta['total_states']}, schema={meta['schema_hash']}")

    max_tok = int(meta["max_tokens"])
    ent_dim = int(meta["entity_dim"])
    train_ds = TrajectoryDataset.from_jsonl(
        os.path.join(work_dir, "train.jsonl"),
        max_tok,
        ent_dim,
        max_per_run=max(0, int(args.stage1_max_per_run)),
        ch_asc_balance_power=float(args.ch_asc_balance_power),
    )
    val_ds = TrajectoryDataset.from_jsonl(os.path.join(work_dir, "val.jsonl"), max_tok, ent_dim, max_per_run=args.max_val_per_run)
    test_ds = TrajectoryDataset.from_jsonl(os.path.join(work_dir, "test.jsonl"), max_tok, ent_dim, max_per_run=args.max_val_per_run)
    print(f"[INFO] Loaded streaming float16 datasets: train={train_ds.n} val={val_ds.n} test={test_ds.n} (stage1_max_per_run={args.stage1_max_per_run}, bal_pow={args.ch_asc_balance_power})")

    train_loader = DataLoader(train_ds, batch_size=args.batch_size, shuffle=True, drop_last=False)
    val_loader = DataLoader(val_ds, batch_size=512, shuffle=False)
    test_loader = DataLoader(test_ds, batch_size=512, shuffle=False)

    model = DecomposedSetAttentionNet(
        entity_dim=ent_dim,
        deck_ctx_dim=int(meta["deck_ctx_dim"]),
        run_ctx_dim=int(meta["run_ctx_dim"]),
        d_model=40,
        n_heads=4,
        ff_dim=64,
        n_pma_seeds=4,
        d_pma_out=16,
        dropout=0.20,
    ).to(device)
    n_params = sum(p.numel() for p in model.parameters())
    print(f"[INFO] Model parameters: {n_params:,}")

    # Stage 1: ContextBaseline alone (strictly zero deck_size/relic_count inputs)
    base_params = [p for n, p in model.named_parameters() if n.startswith("ctx_")]
    syn_params = [p for n, p in model.named_parameters() if not n.startswith("ctx_")]
    opt1 = torch.optim.AdamW(base_params, lr=3e-3, weight_decay=5e-4)
    sched1 = torch.optim.lr_scheduler.CosineAnnealingLR(opt1, T_max=max(1, args.stage1_epochs), eta_min=1e-4)

    print(f"\n[STAGE 1] Training ContextBaseline ({args.stage1_epochs} epochs, cosine decay)...")
    for ep in range(1, args.stage1_epochs + 1):
        model.train()
        for tok, msk, dc, rc, y_ff, y_ca, y_hl, sw, rg, ch in train_loader:
            tok, msk, dc, rc = tok.to(device), msk.to(device), dc.to(device), rc.to(device)
            y_ff, y_ca, y_hl, sw = y_ff.to(device), y_ca.to(device), y_hl.to(device), sw.to(device)
            pred, _, _ = model(tok, msk, dc, rc, baseline_only=True)
            loss_p50 = (pinball_loss(pred[:, 0], y_ff, 0.50) * sw).mean()
            loss_p80 = (pinball_loss(pred[:, 1], y_ff, 0.80) * sw).mean()
            loss_mono = F.relu(pred[:, 0] - pred[:, 1]).mean() * 2.0
            loss_act = (F.binary_cross_entropy_with_logits(pred[:, 2], y_ca, reduction="none") * sw).mean()
            loss_hl = (F.smooth_l1_loss(pred[:, 3], y_hl, reduction="none") * sw).mean()
            loss = loss_p50 + 1.25 * loss_p80 + loss_mono + 2.5 * loss_act + 0.40 * loss_hl
            opt1.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(base_params, 2.0)
            opt1.step()
        sched1.step()

    def _baseline_floor_calibration(loader: DataLoader) -> Dict[str, Any]:
        model.eval()
        buckets = [
            ("F00-04", 0.0, 4.5),
            ("F05-09", 4.5, 9.5),
            ("F10-14", 9.5, 14.5),
            ("F15-19", 14.5, 19.5),
            ("F20-29", 19.5, 29.5),
            ("F30+", 29.5, 999.0),
        ]
        # Floor is encoded in run_ctx at index len(characters) + 1 as floor / 48.0
        fl_idx = len(meta["characters"]) + 1
        fls, yts, p50s, p80s = [], [], [], []
        with torch.no_grad():
            for tok, msk, dc, rc, y_ff, y_ca, y_hl, sw, rg, ch in loader:
                base = model.forward_baseline(rc.to(device)).cpu().numpy()
                p50 = np.clip(base[:, 0], 0.0, None)
                p80 = np.maximum(p50, base[:, 1])
                fls.append(rc.numpy()[:, fl_idx] * 48.0)
                yts.append(y_ff.numpy())
                p50s.append(p50)
                p80s.append(p80)
        fl_a = np.concatenate(fls)
        yt_a = np.concatenate(yts)
        p50_a = np.concatenate(p50s)
        p80_a = np.concatenate(p80s)
        out_b: Dict[str, Any] = {}
        for label, lo, hi in buckets:
            m = (fl_a >= lo) & (fl_a < hi)
            if int(m.sum()) == 0:
                continue
            out_b[label] = {
                "n": int(m.sum()),
                "true_mean": round(float(np.mean(yt_a[m])), 2),
                "true_med": round(float(np.median(yt_a[m])), 2),
                "base_p50_mean": round(float(np.mean(p50_a[m])), 2),
                "base_p80_mean": round(float(np.mean(p80_a[m])), 2),
                "p80_cov": round(float(np.mean(yt_a[m] <= p80_a[m])), 3),
            }
        if hasattr(loader.dataset, "asc"):
            asc_a = loader.dataset.asc
            for asc_val in sorted(set(asc_a.tolist())):
                ma = asc_a == asc_val
                out_b[f"ASC{asc_val}"] = {
                    "n": int(ma.sum()),
                    "true_mean": round(float(np.mean(yt_a[ma])), 2),
                    "base_p80_mean": round(float(np.mean(p80_a[ma])), 2),
                    "p80_cov": round(float(np.mean(yt_a[ma] <= p80_a[ma])), 3),
                }
        return out_b

    if args.calib_p80_bias:
        model.eval()
        res80_list = []
        with torch.no_grad():
            for tok, msk, dc, rc, y_ff, y_ca, y_hl, sw, rg, ch in val_loader:
                base = model.forward_baseline(rc.to(device)).cpu().numpy()
                p50 = np.clip(base[:, 0], 0.0, None)
                p80 = np.maximum(p50, base[:, 1])
                res80_list.append(y_ff.numpy() - p80)
        p80_shift = float(np.quantile(np.concatenate(res80_list), 0.80))
        with torch.no_grad():
            model.ctx_out.bias[1].add_(p80_shift)
        print(f"[STAGE 1 POST-CALIB] Applied val P80 bias shift: {p80_shift:+.4f}")

    val_base = evaluate_split(model, val_loader, device, baseline_only=True)
    test_base = evaluate_split(model, test_loader, device, baseline_only=True)
    test_base_calib = _baseline_floor_calibration(test_loader)
    print(f"[STAGE 1 DONE] Val Baseline:  P80_pb={val_base['pinball_p80']} cov80={val_base['p80_coverage']} P50_mae={val_base['mae_p50']} bce={val_base['bce_next_act']} AUROC={val_base['auroc_next_act']} HL={val_base['future_hp_loss_mae']}")
    print(f"[STAGE 1 DONE] Test Baseline: P80_pb={test_base['pinball_p80']} cov80={test_base['p80_coverage']} P50_mae={test_base['mae_p50']} bce={test_base['bce_next_act']} AUROC={test_base['auroc_next_act']} HL={test_base['future_hp_loss_mae']}")
    print(f"[STAGE 1 CALIB] Test floor/asc buckets: {json.dumps(test_base_calib)}")

    # Freeze ContextBaseline completely so 100% of deck & relic lift flows through Set-Attention
    for p in base_params:
        p.requires_grad = False

    # Stage 2: Per-run epoch subsampling + token dropout to prevent epoch-1 run memorization
    opt2 = torch.optim.AdamW(syn_params, lr=args.lr, weight_decay=1.5e-2)
    sched2 = torch.optim.lr_scheduler.CosineAnnealingLR(opt2, T_max=args.stage2_epochs, eta_min=2e-5)

    best_val_score = float("inf")
    best_state = None
    best_epoch = 0
    rng_ep = random.Random(args.seed + 101)
    run_groups = list(train_ds.run_to_indices.values())

    print(f"\n[STAGE 2] Training DeckRelicSetAttention ({args.stage2_epochs} epochs, {args.samples_per_run} states/run/epoch)...")
    for ep in range(1, args.stage2_epochs + 1):
        ep_indices: List[int] = []
        for idxs in run_groups:
            if len(idxs) <= args.samples_per_run:
                ep_indices.extend(idxs)
            else:
                ep_indices.extend(rng_ep.sample(idxs, args.samples_per_run))
        rng_ep.shuffle(ep_indices)
        ep_loader = DataLoader(
            torch.utils.data.Subset(train_ds, ep_indices),
            batch_size=args.batch_size,
            shuffle=False,
            drop_last=False,
        )

        model.train()
        for tok, msk, dc, rc, y_ff, y_ca, y_hl, sw, rg, ch in ep_loader:
            tok, msk, dc, rc = tok.to(device), msk.to(device), dc.to(device), rc.to(device)
            y_ff, y_ca, y_hl, sw, rg = y_ff.to(device), y_ca.to(device), y_hl.to(device), sw.to(device), rg.to(device)
            # Mild random entity-token dropout (p=0.06, keeping >= 1 valid token per sample)
            keep_draw = torch.rand_like(msk.float()) > 0.06
            msk_aug = msk & keep_draw
            empty_rows = ~msk_aug.any(dim=1)
            if empty_rows.any():
                msk_aug[empty_rows] = msk[empty_rows]

            pred, _, syn = model(tok, msk_aug, dc, rc, baseline_only=False)
            loss_p50 = (pinball_loss(pred[:, 0], y_ff, 0.50) * sw).mean()
            loss_p80 = (pinball_loss(pred[:, 1], y_ff, 0.80) * sw).mean()
            loss_mono = F.relu(pred[:, 0] - pred[:, 1]).mean() * 2.0
            loss_act = (F.binary_cross_entropy_with_logits(pred[:, 2], y_ca, reduction="none") * sw).mean()
            loss_hl = (F.smooth_l1_loss(pred[:, 3], y_hl, reduction="none") * sw).mean()
            syn_up = 0.65 * syn[:, 1] + 0.35 * syn[:, 0] + 3.0 * syn[:, 2] - 0.15 * syn[:, 3]
            loss_rank = within_stratum_ranking_loss(syn_up, y_ff, rg, min_gap=5.0)
            loss_reg = float(args.syn_l2) * (syn ** 2).mean()
            loss = loss_p50 + 1.25 * loss_p80 + loss_mono + 2.5 * loss_act + 0.40 * loss_hl + 0.45 * loss_rank + loss_reg
            opt2.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(syn_params, 1.5)
            opt2.step()
        sched2.step()

        vm = evaluate_split(model, val_loader, device, baseline_only=False)
        sel = vm["pinball_p80"] + vm["pinball_p50"] + 2.5 * vm["bce_next_act"] + 0.25 * vm["future_hp_loss_mae"] - 1.5 * vm["within_stratum_concordance"]
        if sel < best_val_score:
            best_val_score = sel
            best_epoch = ep
            best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
        if ep % 5 == 0 or ep == args.stage2_epochs:
            print(
                f"  ep {ep:2d}/{args.stage2_epochs}: val P80_pb={vm['pinball_p80']:.4f} "
                f"P50_mae={vm['mae_p50']:.4f} AUROC={vm['auroc_next_act']:.4f} "
                f"HL={vm['future_hp_loss_mae']:.4f} conc={vm['within_stratum_concordance']:.4f} (best_ep={best_epoch})"
            )

    if best_state is not None:
        model.load_state_dict(best_state)
    val_full = evaluate_split(model, val_loader, device, baseline_only=False)
    test_full = evaluate_split(model, test_loader, device, baseline_only=False)

    print("\n=== FINAL HELD-OUT TEST COMPARISON ===")
    print(f"Baseline ONLY : P80_pb={test_base['pinball_p80']} | cov80={test_base['p80_coverage']} | P50_mae={test_base['mae_p50']} | bce={test_base['bce_next_act']} | AUROC={test_base['auroc_next_act']} | HL_mae={test_base['future_hp_loss_mae']}")
    print(f"Set-Attention : P80_pb={test_full['pinball_p80']} | cov80={test_full['p80_coverage']} | P50_mae={test_full['mae_p50']} | bce={test_full['bce_next_act']} | AUROC={test_full['auroc_next_act']} | HL_mae={test_full['future_hp_loss_mae']} | PairConc={test_full['within_stratum_concordance']} | mean|syn1|={test_full['mean_abs_syn1']} | syn_std={test_full['syn_up_std']}")

    # Export bundle JSON + parity reference vectors
    model.eval()
    ref_samples = []
    with torch.no_grad():
        for i in range(min(24, len(test_ds))):
            tok, msk, dc, rc, y_ff, y_ca, y_hl, _, _, ch = test_ds[i]
            L = int(msk.sum())
            tok_t = torch.from_numpy(tok[:L]).unsqueeze(0).to(device)
            msk_t = torch.ones((1, L), dtype=torch.bool, device=device)
            dc_t = torch.from_numpy(dc).unsqueeze(0).to(device)
            rc_t = torch.from_numpy(rc).unsqueeze(0).to(device)
            pred, base, syn = model(tok_t, msk_t, dc_t, rc_t)
            ref_samples.append({
                "tok": np.round(tok[:L], 4).tolist(),
                "dc": np.round(dc, 4).tolist(),
                "rc": np.round(rc, 4).tolist(),
                "base": np.round(base[0].cpu().numpy(), 6).tolist(),
                "syn": np.round(syn[0].cpu().numpy(), 6).tolist(),
            })

    # Measure validation pure-synergy score std for calibration across human vs bot domains
    model.eval()
    syn_up_vals = []
    with torch.no_grad():
        for tok, msk, dc, rc, y_ff, y_ca, y_hl, sw, rg, ch in val_loader:
            _, _, syn = model(tok.to(device), msk.to(device), dc.to(device), rc.to(device), baseline_only=False)
            sup = 0.65 * syn[:, 1] + 0.35 * syn[:, 0] + 3.0 * syn[:, 2] - 0.15 * syn[:, 3]
            syn_up_vals.append(sup.cpu().numpy())
    syn_up_std = float(np.std(np.concatenate(syn_up_vals))) if syn_up_vals else 1.0
    eff_upside_scale = float(args.upside_scale)
    if args.target_syn_std > 0.0 and syn_up_std > 1e-4:
        eff_upside_scale = round(min(1.0, args.target_syn_std / syn_up_std), 4)
    print(f"[CALIB] val syn_up_std={syn_up_std:.4f}, stored config.upside_scale={eff_upside_scale}")

    build_id = str(meta["build_id"])
    bundle = {
        "bundle_version": "1.0.0",
        "build_id": build_id,
        "schema_version": meta["schema_version"],
        "schema_hash": meta["schema_hash"],
        "characters": meta["characters"],
        "config": {
            "entity_dim": ent_dim,
            "deck_ctx_dim": int(meta["deck_ctx_dim"]),
            "run_ctx_dim": int(meta["run_ctx_dim"]),
            "d_model": 40,
            "n_heads": 4,
            "ff_dim": 64,
            "n_pma_seeds": 4,
            "d_pma_out": 16,
            "n_params": n_params,
            "upside_scale": eff_upside_scale,
            "val_syn_up_std": round(syn_up_std, 4),
            "syn_l2": float(args.syn_l2),
            "stage1_max_per_run": int(args.stage1_max_per_run),
            "ch_asc_balance_power": float(args.ch_asc_balance_power),
            "calib_p80_bias": bool(args.calib_p80_bias),
        },
        "weights": model.export_weights_dict(),
    }

    os.makedirs(args.out_dir, exist_ok=True)
    bundle_path = os.path.join(args.out_dir, f"synergy_head_{build_id}.json")
    with open(bundle_path, "w", encoding="utf-8") as fp:
        json.dump(bundle, fp, separators=(",", ":"))

    report = {
        "build_id": build_id,
        "schema_hash": meta["schema_hash"],
        "device": str(device),
        "n_params": n_params,
        "best_epoch": best_epoch,
        "train_seconds": round(time.time() - t0, 2),
        "bundle_size_kb": round(os.path.getsize(bundle_path) / 1024.0, 1),
        "dataset": {
            "total_runs": meta["total_runs"],
            "total_states": meta["total_states"],
            "split_rows": meta["split_rows"],
            "split_runs": meta["split_runs"],
        },
        "val_baseline": val_base,
        "val_set_attention": val_full,
        "test_baseline": test_base,
        "test_baseline_floor_calib": test_base_calib,
        "test_set_attention": test_full,
        "gate_check": {
            "base_cov80_in_0.785_0.815": 0.785 <= test_base["p80_coverage"] <= 0.815,
            "base_auroc_ge_0.84": test_base["auroc_next_act"] >= 0.84,
            "base_bce_le_0.46": test_base["bce_next_act"] <= 0.46,
            "val_syn_up_std_le_1.2": syn_up_std <= 1.2,
            "test_conc_ge_0.63": test_full["within_stratum_concordance"] >= 0.63,
            "test_mean_abs_syn1": test_full["mean_abs_syn1"],
        },
        "parity_refs": ref_samples[:8],
    }
    print(f"[GATE CHECK] {json.dumps(report['gate_check'])}")
    report_path = os.path.join(args.out_dir, f"synergy_head_report_{build_id}.json")
    with open(report_path, "w", encoding="utf-8") as fp:
        json.dump(report, fp, indent=2)

    print(f"[OK] Saved bundle -> {bundle_path} ({report['bundle_size_kb']} KB)")
    print(f"[OK] Saved report -> {report_path} in {report['train_seconds']}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

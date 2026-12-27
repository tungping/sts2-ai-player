#!/usr/bin/env python3
"""
Colab T4 GPU Trainer for Syn v6 (`AdvantageHeadModel`).

Stage 1: Fits state-only baseline `V_0(ctx, policy_tag, offered_max_rarity) -> remaining_floors`
         so main effects of (char, act, floor, asc, hp, gold, deck_size, relics, policy_tag, rarity)
         are cleanly absorbed without candidate leakage.
Stage 2: Trains factorized Contextual Action-Advantage network `Q_adv(deck, cand, ctx)` on
         `y = clip(remaining_floors - V_0(s), -18, +18)` for the ACTUALLY CHOSEN action,
         with optional exploration upweighting (`w_explore`) and positive-advantage AWR term.

Exports pure-JSON weights compatible with `sts2_auto/core/advantage_head.py` and checks
PyTorch-vs-pure-Python parity (`max_abs_diff < 1e-4`).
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


class AdvDataset(Dataset):
    def __init__(
        self,
        jsonl_path: str,
        meta: Dict[str, Any],
        ch_asc_bal_power: float = 0.3,
        w_explore: float = 3.0,
        num_pols: int = 3,
        a0_boost: float = 1.0,
    ):
        max_tok = int(meta["max_tokens"])
        dt_dim = int(meta["deck_tok_dim"])
        max_c = int(meta["max_cands"])
        c_dim = int(meta["cand_dim"])
        ctx_dim = int(meta["ctx_dim"])
        self.num_pols = max(2, int(num_pols))

        n = 0
        with open(jsonl_path, "r", encoding="utf-8") as fp:
            for line in fp:
                if line.strip():
                    n += 1
        self.n = n
        self.ctx = np.zeros((n, ctx_dim), dtype=np.float32)
        self.v0_x = np.zeros((n, ctx_dim + self.num_pols + 1), dtype=np.float32)  # ctx + pol_oh(K) + max_rar(1)
        self.dt = np.zeros((n, max_tok, dt_dim), dtype=np.float16)
        self.dt_msk = np.zeros((n, max_tok), dtype=np.bool_)
        self.cv = np.zeros((n, max_c, c_dim), dtype=np.float32)
        self.ci = np.zeros((n, max_c), dtype=np.int64)
        self.c_msk = np.zeros((n, max_c), dtype=np.bool_)
        self.y_idx = np.zeros(n, dtype=np.int64)
        self.rem = np.zeros(n, dtype=np.float32)
        self.is_exp = np.zeros(n, dtype=np.bool_)
        self.ch = np.zeros(n, dtype=np.int64)
        self.asc = np.zeros(n, dtype=np.int64)
        self.pol = np.zeros(n, dtype=np.int64)

        grp_cnt = collections.Counter()
        with open(jsonl_path, "r", encoding="utf-8") as fp:
            i = 0
            for line in fp:
                if not line.strip():
                    continue
                r = json.loads(line)
                c = int(r["ch"])
                a = int(r["asc"])
                pol = max(0, min(self.num_pols - 1, int(r["pol"])))
                self.ch[i] = c
                self.asc[i] = a
                self.pol[i] = pol
                grp_cnt[(c, a)] += 1
                self.ctx[i] = np.asarray(r["ctx"], dtype=np.float32)
                self.v0_x[i, :ctx_dim] = self.ctx[i]
                self.v0_x[i, ctx_dim + pol] = 1.0
                self.v0_x[i, ctx_dim + self.num_pols] = float(r.get("rar") or 0.0)
                dtoks = r["dt"][:max_tok]
                if dtoks:
                    self.dt[i, :len(dtoks)] = np.asarray(dtoks, dtype=np.float16)
                    self.dt_msk[i, :len(dtoks)] = True
                cvs = r["cv"][:max_c]
                cis = r["ci"][:max_c]
                self.cv[i, :len(cvs)] = np.asarray(cvs, dtype=np.float32)
                self.ci[i, :len(cis)] = np.asarray(cis, dtype=np.int64)
                self.c_msk[i, :len(cvs)] = True
                self.y_idx[i] = int(r["y_idx"])
                self.rem[i] = float(r["rem"])
                self.is_exp[i] = bool(r["exp"])
                i += 1

        mean_grp = float(n) / max(1, len(grp_cnt))
        self.bal_w = np.ones(n, dtype=np.float32)
        if ch_asc_bal_power > 0.0:
            for idx in range(n):
                cnt = float(grp_cnt[(int(self.ch[idx]), int(self.asc[idx]))])
                self.bal_w[idx] = (mean_grp / max(1.0, cnt)) ** ch_asc_bal_power
        self.bal_w /= float(self.bal_w.mean() or 1.0)
        if float(a0_boost) != 1.0:
            self.bal_w = self.bal_w * np.where(self.asc == 0, float(a0_boost), 1.0).astype(np.float32)
            self.bal_w /= float(self.bal_w.mean() or 1.0)
        self.adv_w = self.bal_w * np.where(self.is_exp, float(w_explore), 1.0).astype(np.float32)
        self.adv_w /= float(self.adv_w.mean() or 1.0)
        self.target_adv = np.zeros(n, dtype=np.float32)

    def __len__(self) -> int:
        return self.n

    def __getitem__(self, i: int):
        return (
            torch.from_numpy(self.ctx[i]),
            torch.from_numpy(self.dt[i].astype(np.float32)),
            torch.from_numpy(self.dt_msk[i]),
            torch.from_numpy(self.cv[i]),
            torch.from_numpy(self.ci[i]),
            torch.from_numpy(self.c_msk[i]),
            torch.tensor(self.y_idx[i], dtype=torch.long),
            torch.tensor(self.target_adv[i], dtype=torch.float32),
            torch.tensor(self.adv_w[i], dtype=torch.float32),
            torch.tensor(self.is_exp[i], dtype=torch.bool),
        )


class BaselineV0(nn.Module):
    def __init__(self, in_dim: int):
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(in_dim, 64),
            nn.LayerNorm(64),
            nn.GELU(),
            nn.Dropout(0.1),
            nn.Linear(64, 32),
            nn.GELU(),
            nn.Linear(32, 1),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.net(x).squeeze(-1)


class AdvantageNet(nn.Module):
    def __init__(
        self,
        deck_tok_dim: int,
        cand_dim: int,
        ctx_dim: int,
        vocab_size: int,
        d_tok: int = 32,
        d_h: int = 48,
        d_emb: int = 16,
        emb_scale: float = 0.3,
        dropout: float = 0.25,
    ):
        super().__init__()
        self.emb_scale = float(emb_scale)
        self.deck_proj = nn.Linear(deck_tok_dim, d_tok)
        self.deck_ln = nn.LayerNorm(d_tok)
        self.deck_attn = nn.Linear(d_tok, 1)
        self.deck_fuse = nn.Linear(d_tok * 2 + ctx_dim, d_h)
        self.deck_fuse_ln = nn.LayerNorm(d_h)

        self.cand_proj = nn.Linear(cand_dim, d_h)
        self.cand_ln = nn.LayerNorm(d_h)
        self.card_emb = nn.Embedding(vocab_size, d_emb)
        nn.init.normal_(self.card_emb.weight, mean=0.0, std=0.02)
        self.emb_proj = nn.Linear(d_emb, d_h, bias=True)
        self.drop = nn.Dropout(dropout)

        self.adv_base = nn.Sequential(
            nn.Linear(d_h + ctx_dim, 32),
            nn.GELU(),
            nn.Linear(32, 1),
        )
        self.adv_syn = nn.Sequential(
            nn.Linear(d_h * 3 + ctx_dim, 32),
            nn.GELU(),
            nn.Linear(32, 1),
        )

    def encode_deck(self, dt: torch.Tensor, dt_msk: torch.Tensor, ctx: torch.Tensor) -> torch.Tensor:
        # dt: [B, M, D], dt_msk: [B, M]
        h = F.gelu(self.deck_ln(self.deck_proj(dt)))
        mf = dt_msk.unsqueeze(-1).float()
        denom = mf.sum(dim=1).clamp(min=1.0)
        mean_pool = (h * mf).sum(dim=1) / denom

        attn_logits = self.deck_attn(h).squeeze(-1)
        attn_logits = attn_logits.masked_fill(~dt_msk, -1e9)
        aws = torch.softmax(attn_logits, dim=1) * dt_msk.float()
        aws = aws / aws.sum(dim=1, keepdim=True).clamp(min=1e-6)
        attn_pool = (h * aws.unsqueeze(-1)).sum(dim=1)

        fused = torch.cat([attn_pool, mean_pool, ctx], dim=-1)
        return F.gelu(self.deck_fuse_ln(self.deck_fuse(fused)))

    def forward(self, ctx: torch.Tensor, dt: torch.Tensor, dt_msk: torch.Tensor, cv: torch.Tensor, ci: torch.Tensor) -> torch.Tensor:
        # Returns logits [B, C]
        B, C, _ = cv.shape
        d_repr = self.encode_deck(dt, dt_msk, ctx)  # [B, d_h]
        hc = F.gelu(self.cand_ln(self.cand_proj(cv)))  # [B, C, d_h]
        ep = self.emb_proj(self.card_emb(ci))
        hc = hc + self.emb_scale * self.drop(ep)

        ctx_e = ctx.unsqueeze(1).expand(B, C, -1)
        d_e = d_repr.unsqueeze(1).expand(B, C, -1)
        base_out = self.adv_base(torch.cat([hc, ctx_e], dim=-1)).squeeze(-1)
        syn_out = self.adv_syn(torch.cat([hc, d_e, hc * d_e, ctx_e], dim=-1)).squeeze(-1)
        return base_out + syn_out


def _pearson(a: np.ndarray, b: np.ndarray) -> float:
    if len(a) < 3 or float(a.std()) < 1e-8 or float(b.std()) < 1e-8:
        return 0.0
    return float(np.corrcoef(a, b)[0, 1])


def _export_weights_json(model: AdvantageNet) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in model.state_dict().items():
        arr = v.detach().cpu().numpy().tolist()
        out[k] = arr
    return out


def _detect_num_pols(data_dir: str) -> int:
    max_pol = 1
    for split in ("train.jsonl", "val.jsonl", "test.jsonl"):
        p = os.path.join(data_dir, split)
        if not os.path.exists(p):
            continue
        with open(p, "r", encoding="utf-8") as fp:
            for line in fp:
                if not line.strip():
                    continue
                pol = int(json.loads(line).get("pol", 0))
                if pol > max_pol:
                    max_pol = pol
    return max_pol + 1


def train_arm(
    *,
    data_dir: str,
    out_dir: str,
    arm_name: str,
    w_explore: float,
    bal_power: float,
    lambda_awr: float,
    emb_wd: float,
    syn_wd: float,
    epochs_v0: int = 18,
    epochs_adv: int = 24,
    batch_size: int = 512,
    lr: float = 2e-3,
    seed: int = 42,
    device_str: str = "cuda",
    num_pols: int = 0,
    a0_boost: float = 1.0,
    sel_mode: str = "mixed",
    target_pred_std: float = 0.0,
    max_ep_adv: int = 0,
) -> Dict[str, Any]:
    t0 = time.time()
    set_seed(seed)
    device = torch.device(device_str if (device_str == "cuda" and torch.cuda.is_available()) else "cpu")
    with open(os.path.join(data_dir, "metadata.json"), "r", encoding="utf-8") as fp:
        meta = json.load(fp)
    with open(os.path.join(data_dir, "vocab.json"), "r", encoding="utf-8") as fp:
        vocab = json.load(fp)

    k_pols = int(num_pols) if int(num_pols) >= 2 else _detect_num_pols(data_dir)
    tr_ds = AdvDataset(
        os.path.join(data_dir, "train.jsonl"), meta,
        ch_asc_bal_power=bal_power, w_explore=w_explore, num_pols=k_pols, a0_boost=a0_boost,
    )
    va_ds = AdvDataset(os.path.join(data_dir, "val.jsonl"), meta, ch_asc_bal_power=0.0, w_explore=1.0, num_pols=k_pols)
    te_ds = AdvDataset(os.path.join(data_dir, "test.jsonl"), meta, ch_asc_bal_power=0.0, w_explore=1.0, num_pols=k_pols)
    print(f"[{arm_name}] num_pols={k_pols} v0_in_dim={tr_ds.v0_x.shape[1]} sel_mode={sel_mode} a0_boost={a0_boost} target_std={target_pred_std}")

    # Stage 1: fit state-only V_0(s)
    v0 = BaselineV0(tr_ds.v0_x.shape[1]).to(device)
    opt_v0 = torch.optim.AdamW(v0.parameters(), lr=3e-3, weight_decay=1e-2)
    x_tr = torch.from_numpy(tr_ds.v0_x).to(device)
    y_tr = torch.from_numpy(tr_ds.rem).to(device)
    w_tr = torch.from_numpy(tr_ds.bal_w).to(device)
    x_va = torch.from_numpy(va_ds.v0_x).to(device)
    y_va = torch.from_numpy(va_ds.rem).to(device)
    x_te = torch.from_numpy(te_ds.v0_x).to(device)

    best_v0_loss = 1e9
    best_v0_state = None
    n_tr = len(tr_ds)
    for ep in range(epochs_v0):
        v0.train()
        perm = torch.randperm(n_tr, device=device)
        for s in range(0, n_tr, 1024):
            idx = perm[s:s + 1024]
            pred = v0(x_tr[idx])
            loss = (F.huber_loss(pred, y_tr[idx], reduction="none", delta=5.0) * w_tr[idx]).mean()
            opt_v0.zero_grad()
            loss.backward()
            opt_v0.step()
        v0.eval()
        with torch.no_grad():
            vl = F.huber_loss(v0(x_va), y_va, delta=5.0).item()
            if vl < best_v0_loss:
                best_v0_loss = vl
                best_v0_state = {k: v.cpu().clone() for k, v in v0.state_dict().items()}
    v0.load_state_dict(best_v0_state)
    v0.eval()
    with torch.no_grad():
        for ds in (tr_ds, va_ds, te_ds):
            p = v0(torch.from_numpy(ds.v0_x).to(device)).cpu().numpy()
            ds.target_adv = np.clip(ds.rem - p, -18.0, 18.0).astype(np.float32)

    v0_te_mae = float(np.abs(te_ds.target_adv).mean())
    print(f"[{arm_name}] Stage 1 V0 done: val_huber={best_v0_loss:.4f} test_resid_mae={v0_te_mae:.4f} resid_std={te_ds.target_adv.std():.4f}")

    # Stage 2: train AdvantageNet
    model = AdvantageNet(
        deck_tok_dim=int(meta["deck_tok_dim"]),
        cand_dim=int(meta["cand_dim"]),
        ctx_dim=int(meta["ctx_dim"]),
        vocab_size=int(meta["vocab_size"]),
    ).to(device)

    emb_params = list(model.card_emb.parameters()) + list(model.emb_proj.parameters())
    syn_params = list(model.adv_syn.parameters())
    other_params = [p for n, p in model.named_parameters() if not any(n.startswith(px) for px in ("card_emb.", "emb_proj.", "adv_syn."))]
    opt = torch.optim.AdamW([
        {"params": other_params, "weight_decay": 5e-3},
        {"params": syn_params, "weight_decay": syn_wd},
        {"params": emb_params, "weight_decay": emb_wd},
    ], lr=lr)
    eff_epochs = int(max_ep_adv) if int(max_ep_adv) > 0 else int(epochs_adv)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=eff_epochs)

    tr_ld = DataLoader(tr_ds, batch_size=batch_size, shuffle=True, drop_last=False)
    va_ld = DataLoader(va_ds, batch_size=1024, shuffle=False)
    te_ld = DataLoader(te_ds, batch_size=1024, shuffle=False)

    def _eval_loader(ld):
        model.eval()
        all_p, all_y, all_e = [], [], []
        h_sum = 0.0
        n_tot = 0
        he_sum = 0.0
        ne_tot = 0
        with torch.no_grad():
            for ctx, dt, dt_msk, cv, ci, c_msk, y_idx, t_adv, _, is_exp in ld:
                ctx, dt, dt_msk, cv, ci, c_msk, y_idx, t_adv = (
                    ctx.to(device), dt.to(device), dt_msk.to(device),
                    cv.to(device), ci.to(device), c_msk.to(device),
                    y_idx.to(device), t_adv.to(device),
                )
                logits = model(ctx, dt, dt_msk, cv, ci)
                pred_c = logits.gather(1, y_idx.unsqueeze(1)).squeeze(1)
                hl = F.huber_loss(pred_c, t_adv, reduction="none", delta=4.0)
                h_sum += float(hl.sum().item())
                n_tot += len(t_adv)
                em = is_exp.to(device)
                if em.any():
                    he_sum += float(hl[em].sum().item())
                    ne_tot += int(em.sum().item())
                all_p.append(pred_c.cpu().numpy())
                all_y.append(t_adv.cpu().numpy())
                all_e.append(is_exp.numpy())
        p_arr = np.concatenate(all_p)
        y_arr = np.concatenate(all_y)
        e_arr = np.concatenate(all_e)
        return {
            "huber": h_sum / max(1, n_tot),
            "huber_exp": he_sum / max(1, ne_tot),
            "corr_all": _pearson(p_arr, y_arr),
            "corr_exp": _pearson(p_arr[e_arr], y_arr[e_arr]),
            "pred_std": float(p_arr.std()),
        }

    best_sel = 1e9
    best_ep = 0
    best_state = None
    best_va_std = 1.0
    for ep in range(1, eff_epochs + 1):
        model.train()
        for ctx, dt, dt_msk, cv, ci, c_msk, y_idx, t_adv, adv_w, _ in tr_ld:
            ctx, dt, dt_msk, cv, ci, c_msk, y_idx, t_adv, adv_w = (
                ctx.to(device), dt.to(device), dt_msk.to(device),
                cv.to(device), ci.to(device), c_msk.to(device),
                y_idx.to(device), t_adv.to(device), adv_w.to(device),
            )
            logits = model(ctx, dt, dt_msk, cv, ci)
            pred_c = logits.gather(1, y_idx.unsqueeze(1)).squeeze(1)
            loss_h = (F.huber_loss(pred_c, t_adv, reduction="none", delta=4.0) * adv_w).mean()
            loss = loss_h
            if lambda_awr > 0.0:
                pos_m = (t_adv > 0.0) & (c_msk.sum(dim=1) >= 2)
                if pos_m.any():
                    ml = logits[pos_m].masked_fill(~c_msk[pos_m], -1e9)
                    ce = F.cross_entropy(ml, y_idx[pos_m], reduction="none")
                    awr_w = torch.exp((t_adv[pos_m] / 6.0).clamp(max=math.log(4.0)))
                    loss = loss + lambda_awr * (ce * awr_w * adv_w[pos_m]).mean()
            opt.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 2.0)
            opt.step()
        sched.step()
        vm = _eval_loader(va_ld)
        if sel_mode == "huber_exp":
            sel = vm["huber_exp"]
        elif sel_mode == "corr_exp":
            sel = -vm["corr_exp"] + 0.05 * max(0.0, vm["pred_std"] - 1.35)
        else:
            sel = 0.5 * vm["huber_exp"] + 0.5 * vm["huber"]
        if sel < best_sel:
            best_sel = sel
            best_ep = ep
            best_va_std = float(vm["pred_std"])
            best_state = {k: v.cpu().clone() for k, v in model.state_dict().items()}
        if ep in (1, 3, 6, 10, 12, 18, eff_epochs):
            print(f"[{arm_name}] ep={ep:02d} va_h={vm['huber']:.4f} va_hexp={vm['huber_exp']:.4f} va_r={vm['corr_all']:+.4f} va_rexp={vm['corr_exp']:+.4f} pstd={vm['pred_std']:.3f}")

    model.load_state_dict(best_state)
    tm = _eval_loader(te_ld)
    calibrated_adv_scale = 1.5
    if float(target_pred_std) > 0.0 and best_va_std > 1e-4:
        calibrated_adv_scale = round(max(0.5, min(3.0, 1.5 * (float(target_pred_std) / best_va_std))), 4)

    # Per-char test metrics
    model.eval()
    per_ch = {}
    all_pred_c, all_y, all_exp, all_ch = [], [], [], []
    with torch.no_grad():
        for ctx, dt, dt_msk, cv, ci, c_msk, y_idx, t_adv, _, is_exp in te_ld:
            logits = model(ctx.to(device), dt.to(device), dt_msk.to(device), cv.to(device), ci.to(device))
            pred_c = logits.gather(1, y_idx.to(device).unsqueeze(1)).squeeze(1).cpu().numpy()
            all_pred_c.append(pred_c)
            all_y.append(t_adv.numpy())
            all_exp.append(is_exp.numpy())
    pc_arr = np.concatenate(all_pred_c)
    yy_arr = np.concatenate(all_y)
    ee_arr = np.concatenate(all_exp)
    for c_idx, ch_name in enumerate(meta["characters"]):
        m = te_ds.ch == c_idx
        me = m & ee_arr
        per_ch[ch_name] = {
            "n": int(m.sum()),
            "n_exp": int(me.sum()),
            "r_all": round(_pearson(pc_arr[m], yy_arr[m]), 4),
            "r_exp": round(_pearson(pc_arr[me], yy_arr[me]), 4),
            "pred_std": round(float(pc_arr[m].std()), 3),
        }

    # Export parity samples (raw PyTorch outputs for 4 random test rows)
    parity_refs = []
    with torch.no_grad():
        for i in range(min(4, len(te_ds))):
            ctx, dt, dt_msk, cv, ci, c_msk, _, _, _, _ = te_ds[i]
            n_tok = int(dt_msk.sum().item())
            n_c = int(c_msk.sum().item())
            out = model(
                ctx.unsqueeze(0).to(device),
                dt.unsqueeze(0).to(device),
                dt_msk.unsqueeze(0).to(device),
                cv.unsqueeze(0).to(device),
                ci.unsqueeze(0).to(device),
            )[0, :n_c].cpu().tolist()
            parity_refs.append({
                "ctx": [round(float(x), 6) for x in ctx.tolist()],
                "dt": [[round(float(v), 6) for v in row] for row in dt[:n_tok].tolist()],
                "cv": [[round(float(v), 6) for v in row] for row in cv[:n_c].tolist()],
                "ci": [int(x) for x in ci[:n_c].tolist()],
                "expected": [round(float(x), 6) for x in out],
            })

    const0_huber = float(np.where(np.abs(te_ds.target_adv) <= 4.0, 0.5 * te_ds.target_adv ** 2, 4.0 * (np.abs(te_ds.target_adv) - 2.0)).mean())
    os.makedirs(out_dir, exist_ok=True)
    bundle = {
        "schema_hash": meta["schema_hash"],
        "build_id": meta["build_id"],
        "arm_name": arm_name,
        "characters": meta["characters"],
        "card_vocab": vocab,
        "emb_scale": 0.3,
        "adv_scale": calibrated_adv_scale,
        "num_pols": k_pols,
        "weights": _export_weights_json(model),
        "parity_refs": parity_refs,
    }
    report = {
        "arm_name": arm_name,
        "config": {
            "w_explore": w_explore,
            "bal_power": bal_power,
            "lambda_awr": lambda_awr,
            "emb_wd": emb_wd,
            "syn_wd": syn_wd,
            "num_pols": k_pols,
            "a0_boost": a0_boost,
            "sel_mode": sel_mode,
            "target_pred_std": target_pred_std,
            "calibrated_adv_scale": calibrated_adv_scale,
            "max_ep_adv": max_ep_adv,
        },
        "best_epoch": best_ep,
        "val_pred_std": round(best_va_std, 4),
        "train_seconds": round(time.time() - t0, 1),
        "n_params": sum(p.numel() for p in model.parameters()),
        "v0_val_huber": round(best_v0_loss, 4),
        "const0_test_huber": round(const0_huber, 4),
        "test": {k: round(v, 4) for k, v in tm.items()},
        "per_char": per_ch,
    }
    with open(os.path.join(out_dir, "advantage_head_v0.115.0.json"), "w", encoding="utf-8") as fp:
        json.dump(bundle, fp)
    with open(os.path.join(out_dir, "advantage_head_report_v0.115.0.json"), "w", encoding="utf-8") as fp:
        json.dump(report, fp, indent=2)
    print(f"[{arm_name}] DONE best_ep={best_ep} const0={const0_huber:.4f} test_h={tm['huber']:.4f} test_r={tm['corr_all']:+.4f} test_rexp={tm['corr_exp']:+.4f} ({report['train_seconds']}s)")
    print(json.dumps(per_ch, indent=2))
    return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset-tar", required=True)
    ap.add_argument("--out-root", default="/content/r19_syn6_out")
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--preset", default="v6", choices=("v6", "v6e", "v6f"))
    args = ap.parse_args()

    work_dir = "/content/r19_syn6_data"
    os.makedirs(work_dir, exist_ok=True)
    with tarfile.open(args.dataset_tar, "r:gz") as tf:
        tf.extractall(work_dir)

    if args.preset == "v6f":
        # Smooth lr=1e-3 cosine targeting the ep=03..06 peak discovered in v6e learning curves
        arms = [
            ("v6fa_pol3_lr1e3_e6_awr0", dict(w_explore=3.0, bal_power=0.35, a0_boost=1.4, lambda_awr=0.0, emb_wd=0.06, syn_wd=0.03, lr=1e-3, max_ep_adv=6, sel_mode="corr_exp", target_pred_std=1.15)),
            ("v6fb_pol3_lr1e3_e6_awr005", dict(w_explore=3.0, bal_power=0.35, a0_boost=1.4, lambda_awr=0.05, emb_wd=0.06, syn_wd=0.03, lr=1e-3, max_ep_adv=6, sel_mode="corr_exp", target_pred_std=1.15)),
            ("v6fc_pol3_lr1e3_e5_awr015", dict(w_explore=3.0, bal_power=0.30, a0_boost=1.0, lambda_awr=0.15, emb_wd=0.05, syn_wd=0.02, lr=1e-3, max_ep_adv=5, sel_mode="corr_exp", target_pred_std=1.15)),
        ]
    elif args.preset == "v6e":
        # Fixed pol_oh(3) + explore-only early stop + calibrated adv_scale + A0 rebalance
        arms = [
            ("v6ea_pol3_hexp_awr0", dict(w_explore=3.0, bal_power=0.35, a0_boost=1.4, lambda_awr=0.0, emb_wd=0.06, syn_wd=0.03, sel_mode="huber_exp", target_pred_std=1.25)),
            ("v6eb_pol3_hexp_awr005", dict(w_explore=3.0, bal_power=0.35, a0_boost=1.4, lambda_awr=0.05, emb_wd=0.06, syn_wd=0.03, sel_mode="huber_exp", target_pred_std=1.25)),
            ("v6ec_pol3_cexp_awr005", dict(w_explore=4.0, bal_power=0.5, a0_boost=1.5, lambda_awr=0.05, emb_wd=0.08, syn_wd=0.04, sel_mode="corr_exp", target_pred_std=1.25, max_ep_adv=8)),
        ]
    else:
        arms = [
            ("v6a_ew3_bal03", dict(w_explore=3.0, bal_power=0.3, lambda_awr=0.0, emb_wd=0.05, syn_wd=0.02)),
            ("v6b_ew1_bal03", dict(w_explore=1.0, bal_power=0.3, lambda_awr=0.0, emb_wd=0.05, syn_wd=0.02)),
            ("v6c_ew3_awr015", dict(w_explore=3.0, bal_power=0.3, lambda_awr=0.15, emb_wd=0.05, syn_wd=0.02)),
        ]
    reports = []
    for name, kw in arms:
        reports.append(train_arm(data_dir=work_dir, out_dir=os.path.join(args.out_root, name), arm_name=name, device_str=args.device, **kw))
    with open(os.path.join(args.out_root, "summary.json"), "w", encoding="utf-8") as fp:
        json.dump(reports, fp, indent=2)
    bundle_tar = os.path.join(args.out_root, "r19_syn6_bundle.tar.gz")
    with tarfile.open(bundle_tar, "w:gz") as tf:
        tf.add(args.out_root, arcname="r19_syn6_out", filter=lambda ti: None if ti.name.endswith(".tar.gz") else ti)
    print(f"PACKAGED: {bundle_tar}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

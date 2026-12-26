#!/usr/bin/env python3
"""
Colab GPU PyTorch Trainer for Human-Prior Listwise Card-Drafting Ranker (R13).

Matches `sts2_auto/core/draft_ranker.py` bit-for-bit (`max_abs_diff < 1e-4`),
trains on ~350k+ solo vanilla v0.115.0 Spire Codex `card_choices` (all 6 characters
incl. `FOOL`) with outcome & A10 sample weighting, and exports compact pure-JSON
weights (`draft_ranker_v0.115.0.json`) + `draft_ranker_report_v0.115.0.json`.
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


def set_seed(seed: int = 42) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


def _rarity_score(raw: str) -> float:
    r = str(raw or "").strip().lower()
    if r == "rare":
        return 1.0
    if r == "uncommon":
        return 0.65
    if r == "common":
        return 0.35
    if r == "basic":
        return 0.1
    return 0.25


def _build_card_static_table(card_vocab: Dict[str, int], card_meta: Dict[str, Dict[str, Any]]) -> np.ndarray:
    """Returns [V, 4] float32 matrix: [type_atk, type_skl, type_pow, rarity_score]."""
    tbl = np.zeros((len(card_vocab), 4), dtype=np.float32)
    for cid, idx in card_vocab.items():
        m = card_meta.get(cid) or {}
        ct = str(m.get("type") or "").strip().lower()
        tbl[idx, 0] = 1.0 if ct == "attack" else 0.0
        tbl[idx, 1] = 1.0 if ct == "skill" else 0.0
        tbl[idx, 2] = 1.0 if ct == "power" else 0.0
        tbl[idx, 3] = _rarity_score(m.get("rarity") or "")
    return tbl


class RankerDataset:
    def __init__(
        self,
        jsonl_path: str,
        static_tbl: np.ndarray,
        ctx_dim: int,
        max_deck: int = 44,
        max_relics: int = 24,
        max_cands: int = 5,
        a10_weight: float = 2.0,
        win_weight: float = 2.2,
        act2_weight: float = 1.35,
    ):
        n = 0
        with open(jsonl_path, "r", encoding="utf-8") as fp:
            for line in fp:
                if line.strip():
                    n += 1
        self.n = n
        # Compact dtypes so 1.5M+ cross-patch rows fit comfortably in Colab 12 GiB RAM
        self.d_ids = np.zeros((n, max_deck), dtype=np.int16)
        self.d_ext = np.zeros((n, max_deck, 8), dtype=np.float16)
        self.d_msk = np.zeros((n, max_deck), dtype=np.bool_)
        self.r_ids = np.zeros((n, max_relics), dtype=np.int16)
        self.r_msk = np.zeros((n, max_relics), dtype=np.bool_)
        self.c_ids = np.zeros((n, max_cands), dtype=np.int16)
        self.c_ext = np.zeros((n, max_cands, 8), dtype=np.float16)
        self.c_msk = np.zeros((n, max_cands), dtype=np.bool_)
        self.mask_skip = np.zeros(n, dtype=np.bool_)
        self.src = np.zeros(n, dtype=np.uint8)
        self.has_cl = np.zeros(n, dtype=np.bool_)
        self.ctx = np.zeros((n, ctx_dim), dtype=np.float32)
        self.y = np.zeros(n, dtype=np.int64)  # 0..k-1 or max_cands for SKIP
        self.w = np.ones(n, dtype=np.float32)
        self.ch = np.zeros(n, dtype=np.uint8)
        self.is_win_a10 = np.zeros(n, dtype=np.bool_)
        self.max_cands = max_cands

        ch_cnt = collections.Counter()
        with open(jsonl_path, "r", encoding="utf-8") as fp:
            i = 0
            for line in fp:
                if not line.strip():
                    continue
                r = json.loads(line)
                ch_i = int(r["ch"])
                self.ch[i] = ch_i
                ch_cnt[ch_i] += 1
                self.ctx[i] = np.asarray(r["ctx"], dtype=np.float32)
                self.mask_skip[i] = bool(r.get("ms"))
                self.src[i] = int(r.get("src") or 0)
                self.has_cl[i] = bool(r.get("cl"))

                dtoks = r["d"][:max_deck]
                for j, (cid, upg, ench, mult) in enumerate(dtoks):
                    self.d_ids[i, j] = cid
                    self.d_ext[i, j, 0] = float(upg)
                    self.d_ext[i, j, 1] = float(ench)
                    self.d_ext[i, j, 2] = round(math.log1p(float(max(0, mult))) / 2.0, 4)
                    self.d_ext[i, j, 3] = 1.0 if mult > 0 else 0.0
                    self.d_ext[i, j, 4:8] = static_tbl[cid]
                    self.d_msk[i, j] = True

                rids = r["r"][:max_relics]
                for j, rid in enumerate(rids):
                    self.r_ids[i, j] = rid
                    self.r_msk[i, j] = True

                cands = r["c"][:max_cands]
                for j, (cid, upg, ench, copy_cnt) in enumerate(cands):
                    self.c_ids[i, j] = cid
                    self.c_ext[i, j, 0] = float(upg)
                    self.c_ext[i, j, 1] = float(ench)
                    self.c_ext[i, j, 2] = round(math.log1p(float(max(0, copy_cnt))) / 2.0, 4)
                    self.c_ext[i, j, 3] = 1.0 if copy_cnt > 0 else 0.0
                    self.c_ext[i, j, 4:8] = static_tbl[cid]
                    self.c_msk[i, j] = True

                y_raw = int(r["y"])
                self.y[i] = max_cands if y_raw < 0 else min(y_raw, len(cands) - 1)
                asc = int(r["asc"])
                win = int(r["win"])
                aclr = int(r["aclr"])
                sw = float(r.get("sw", 1.0))
                if asc == 10:
                    sw *= a10_weight
                if win == 1:
                    sw *= win_weight
                elif aclr >= 2:
                    sw *= act2_weight
                self.w[i] = sw
                if asc == 10 and win == 1:
                    self.is_win_a10[i] = True
                i += 1

        # Gentle character balance so high-volume FOOL / 4-char old patches don't drown Necrobinder/Regent
        mean_c = float(n) / max(1, len(ch_cnt))
        bal_tbl = np.array(
            [float(np.clip(mean_c / max(1.0, float(ch_cnt[k])), 0.55, 1.85)) for k in range(max(ch_cnt.keys(), default=0) + 1)],
            dtype=np.float32,
        )
        self.w *= bal_tbl[self.ch]


class DraftRankerNet(nn.Module):
    def __init__(self, n_cards: int, n_relics: int, ctx_dim: int, d_emb: int = 24, d_hid: int = 64, dropout: float = 0.12):
        super().__init__()
        self.d_emb = d_emb
        self.d_hid = d_hid
        self.card_emb = nn.Embedding(n_cards, d_emb)
        self.relic_emb = nn.Embedding(n_relics, d_emb)
        self.card_proj = nn.Linear(d_emb + 8, d_hid)
        self.card_ln = nn.LayerNorm(d_hid)
        self.state_fc = nn.Linear(d_hid * 2 + d_emb + ctx_dim, d_hid)
        self.state_ln = nn.LayerNorm(d_hid)
        self.skip_out = nn.Linear(d_hid, 1)
        self.cand_fc = nn.Linear(d_hid * 3 + 8, d_hid)
        self.cand_ln = nn.LayerNorm(d_hid)
        self.cand_out = nn.Linear(d_hid, 1)
        self.drop = nn.Dropout(dropout)

    def _encode_cards(self, ids: torch.Tensor, ext: torch.Tensor) -> torch.Tensor:
        e = self.card_emb(ids)
        h = F.gelu(self.card_proj(torch.cat([e, ext], dim=-1)))
        return self.card_ln(h)

    def forward(
        self,
        d_ids: torch.Tensor, d_ext: torch.Tensor, d_msk: torch.Tensor,
        r_ids: torch.Tensor, r_msk: torch.Tensor,
        c_ids: torch.Tensor, c_ext: torch.Tensor, c_msk: torch.Tensor,
        ctx: torch.Tensor,
        skip_mask: torch.Tensor = None,
    ) -> torch.Tensor:
        # Deck mean + max pool
        dh = self._encode_cards(d_ids, d_ext)  # [B, Md, H]
        dm = d_msk.unsqueeze(-1)
        d_mean = (dh * dm).sum(dim=1) / dm.sum(dim=1).clamp(min=1.0)
        dh_masked = dh.masked_fill(dm <= 0, -1e9)
        d_max = dh_masked.max(dim=1).values
        d_max = torch.where(dm.sum(dim=1) > 0, d_max, torch.zeros_like(d_max))

        # Relic mean pool
        re = self.relic_emb(r_ids)
        rm = r_msk.unsqueeze(-1)
        r_mean = (re * rm).sum(dim=1) / rm.sum(dim=1).clamp(min=1.0)

        state_in = torch.cat([d_mean, d_max, r_mean, ctx], dim=-1)
        state_h = self.drop(self.state_ln(F.gelu(self.state_fc(state_in))))

        skip_logit = self.skip_out(state_h)  # [B, 1]
        if skip_mask is not None:
            skip_logit = skip_logit.masked_fill(skip_mask.unsqueeze(-1), -1e4)

        cv = self._encode_cards(c_ids, c_ext)  # [B, K, H]
        sh_exp = state_h.unsqueeze(1).expand_as(cv)
        fin = torch.cat([cv, sh_exp, cv * sh_exp, c_ext], dim=-1)
        z = self.drop(self.cand_ln(F.gelu(self.cand_fc(fin))))
        cand_logits = self.cand_out(z).squeeze(-1)  # [B, K]
        cand_logits = cand_logits.masked_fill(~c_msk, -1e4)

        return torch.cat([cand_logits, skip_logit], dim=-1)  # [B, K+1]

    def export_weights_dict(self) -> Dict[str, Any]:
        out = {}
        for k, v in self.state_dict().items():
            out[k] = np.round(v.detach().cpu().numpy().astype(np.float32), 5).tolist()
        return out


@torch.no_grad()
def evaluate_ds(model: DraftRankerNet, ds: RankerDataset, device: torch.device, batch_size: int = 1024) -> Dict[str, Any]:
    model.eval()
    tot_n = 0
    tot_loss = 0.0
    tot_hit = 0
    wa10_n = 0
    wa10_loss = 0.0
    wa10_hit = 0
    cb_n = 0
    cb_loss = 0.0
    cb_hit = 0
    cb_wa_n = 0
    cb_wa_loss = 0.0
    cb_wa_hit = 0
    cl_n = 0
    cl_loss = 0.0
    cl_hit = 0
    by_ch: Dict[int, List[float]] = collections.defaultdict(lambda: [0.0, 0.0, 0.0])  # n, loss, hit

    for s in range(0, ds.n, batch_size):
        e = min(ds.n, s + batch_size)
        d_ids = torch.from_numpy(ds.d_ids[s:e]).long().to(device)
        d_ext = torch.from_numpy(ds.d_ext[s:e]).float().to(device)
        d_msk = torch.from_numpy(ds.d_msk[s:e]).float().to(device)
        r_ids = torch.from_numpy(ds.r_ids[s:e]).long().to(device)
        r_msk = torch.from_numpy(ds.r_msk[s:e]).float().to(device)
        c_ids = torch.from_numpy(ds.c_ids[s:e]).long().to(device)
        c_ext = torch.from_numpy(ds.c_ext[s:e]).float().to(device)
        c_msk = torch.from_numpy(ds.c_msk[s:e]).to(device)
        ctx = torch.from_numpy(ds.ctx[s:e]).to(device)
        ms = torch.from_numpy(ds.mask_skip[s:e]).to(device)
        y = torch.from_numpy(ds.y[s:e]).to(device)

        logits = model(d_ids, d_ext, d_msk, r_ids, r_msk, c_ids, c_ext, c_msk, ctx, skip_mask=ms)
        losses = F.cross_entropy(logits, y, reduction="none").cpu().numpy()
        preds = logits.argmax(dim=-1).cpu().numpy()
        ys = y.cpu().numpy()
        chs = ds.ch[s:e]
        wa = ds.is_win_a10[s:e]
        cb = ds.src[s:e] == 0
        cb_wa = cb & wa
        cl = ds.has_cl[s:e]
        hits = (preds == ys).astype(np.float32)

        tot_n += (e - s)
        tot_loss += float(losses.sum())
        tot_hit += float(hits.sum())
        if wa.any():
            wa10_n += int(wa.sum())
            wa10_loss += float(losses[wa].sum())
            wa10_hit += float(hits[wa].sum())
        if cb.any():
            cb_n += int(cb.sum())
            cb_loss += float(losses[cb].sum())
            cb_hit += float(hits[cb].sum())
        if cb_wa.any():
            cb_wa_n += int(cb_wa.sum())
            cb_wa_loss += float(losses[cb_wa].sum())
            cb_wa_hit += float(hits[cb_wa].sum())
        if cl.any():
            cl_n += int(cl.sum())
            cl_loss += float(losses[cl].sum())
            cl_hit += float(hits[cl].sum())
        for i in range(e - s):
            bc = by_ch[int(chs[i])]
            bc[0] += 1.0
            bc[1] += float(losses[i])
            bc[2] += float(hits[i])

    return {
        "n": tot_n,
        "nll": round(tot_loss / max(1, tot_n), 4),
        "top1_acc": round(tot_hit / max(1, tot_n), 4),
        "win_a10_n": wa10_n,
        "win_a10_nll": round(wa10_loss / max(1, wa10_n), 4),
        "win_a10_top1_acc": round(wa10_hit / max(1, wa10_n), 4),
        "combat_n": cb_n,
        "combat_nll": round(cb_loss / max(1, cb_n), 4),
        "combat_top1_acc": round(cb_hit / max(1, cb_n), 4),
        "combat_win_a10_n": cb_wa_n,
        "combat_win_a10_nll": round(cb_wa_loss / max(1, cb_wa_n), 4),
        "combat_win_a10_top1_acc": round(cb_wa_hit / max(1, cb_wa_n), 4),
        "colorless_n": cl_n,
        "colorless_nll": round(cl_loss / max(1, cl_n), 4),
        "colorless_top1_acc": round(cl_hit / max(1, cl_n), 4),
        "by_char": {
            str(k): {"n": int(v[0]), "nll": round(v[1] / max(1.0, v[0]), 4), "top1_acc": round(v[2] / max(1.0, v[0]), 4)}
            for k, v in sorted(by_ch.items())
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-tar", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--epochs", type=int, default=16)
    ap.add_argument("--batch-size", type=int, default=512)
    ap.add_argument("--d-emb", type=int, default=24)
    ap.add_argument("--d-hid", type=int, default=64)
    ap.add_argument("--lr", type=float, default=2.5e-3)
    ap.add_argument("--wd", type=float, default=1e-4)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--a10-weight", type=float, default=2.0)
    ap.add_argument("--win-weight", type=float, default=2.2)
    args = ap.parse_args()

    t0 = time.monotonic()
    set_seed(args.seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

    work_dir = os.path.join("/tmp", "sts2_ranker_data")
    os.makedirs(work_dir, exist_ok=True)
    with tarfile.open(args.data_tar, "r:gz") as tar:
        tar.extractall(work_dir)
    meta = json.load(open(os.path.join(work_dir, "metadata.json"), "r", encoding="utf-8"))
    static_tbl = _build_card_static_table(meta["card_vocab"], meta["card_meta"])

    train_ds = RankerDataset(os.path.join(work_dir, "train.jsonl"), static_tbl, meta["ctx_dim"], a10_weight=args.a10_weight, win_weight=args.win_weight)
    val_ds = RankerDataset(os.path.join(work_dir, "val.jsonl"), static_tbl, meta["ctx_dim"])
    test_ds = RankerDataset(os.path.join(work_dir, "test.jsonl"), static_tbl, meta["ctx_dim"])
    print(f"[DraftRanker] device={device} train={train_ds.n} val={val_ds.n} test={test_ds.n} cards={len(meta['card_vocab'])} relics={len(meta['relic_vocab'])}")

    model = DraftRankerNet(
        n_cards=len(meta["card_vocab"]),
        n_relics=len(meta["relic_vocab"]),
        ctx_dim=meta["ctx_dim"],
        d_emb=args.d_emb,
        d_hid=args.d_hid,
    ).to(device)
    n_params = sum(p.numel() for p in model.parameters())
    print(f"[DraftRanker] params={n_params}")

    opt = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=args.wd)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.epochs, eta_min=args.lr * 0.05)

    best_nll = 1e9
    best_ep = 0
    best_state = None
    idxs = np.arange(train_ds.n)

    for ep in range(1, args.epochs + 1):
        model.train()
        np.random.shuffle(idxs)
        for s in range(0, train_ds.n, args.batch_size):
            b = idxs[s:s + args.batch_size]
            d_ids = torch.from_numpy(train_ds.d_ids[b]).long().to(device)
            d_ext = torch.from_numpy(train_ds.d_ext[b]).float().to(device)
            d_msk = torch.from_numpy(train_ds.d_msk[b]).float().to(device)
            r_ids = torch.from_numpy(train_ds.r_ids[b]).long().to(device)
            r_msk = torch.from_numpy(train_ds.r_msk[b]).float().to(device)
            c_ids = torch.from_numpy(train_ds.c_ids[b]).long().to(device)
            c_ext = torch.from_numpy(train_ds.c_ext[b]).float().to(device)
            c_msk = torch.from_numpy(train_ds.c_msk[b]).to(device)
            ctx = torch.from_numpy(train_ds.ctx[b]).to(device)
            ms = torch.from_numpy(train_ds.mask_skip[b]).to(device)
            y = torch.from_numpy(train_ds.y[b]).to(device)
            w = torch.from_numpy(train_ds.w[b]).to(device)

            logits = model(d_ids, d_ext, d_msk, r_ids, r_msk, c_ids, c_ext, c_msk, ctx, skip_mask=ms)
            loss = (F.cross_entropy(logits, y, reduction="none") * w).mean()
            opt.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 2.0)
            opt.step()
        sched.step()

        vm = evaluate_ds(model, val_ds, device)
        sel = vm["combat_win_a10_nll"] if vm["combat_win_a10_n"] >= 500 else vm["nll"]
        if sel < best_nll:
            best_nll = sel
            best_ep = ep
            best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
        if ep % 2 == 0 or ep == args.epochs:
            print(
                f"  ep {ep:2d}/{args.epochs}: val combat_nll={vm['combat_nll']:.4f} cb_acc={vm['combat_top1_acc']:.4f} "
                f"| cb_winA10 nll={vm['combat_win_a10_nll']:.4f} acc={vm['combat_win_a10_top1_acc']:.4f} "
                f"| cl_acc={vm['colorless_top1_acc']:.4f} (best={best_ep})"
            )

    if best_state is not None:
        model.load_state_dict(best_state)
    val_m = evaluate_ds(model, val_ds, device)
    test_m = evaluate_ds(model, test_ds, device)
    print(
        f"\n=== HELD-OUT TEST === all nll={test_m['nll']} acc={test_m['top1_acc']} "
        f"| combat nll={test_m['combat_nll']} acc={test_m['combat_top1_acc']} "
        f"| cb_winA10 nll={test_m['combat_win_a10_nll']} acc={test_m['combat_win_a10_top1_acc']} "
        f"| cl n={test_m['colorless_n']} acc={test_m['colorless_top1_acc']}"
    )

    # Export parity refs (strictly non-masked combat rows so skip_logit matches runtime)
    inv_card = {v: k for k, v in meta["card_vocab"].items()}
    inv_relic = {v: k for k, v in meta["relic_vocab"].items()}
    model.eval()
    parity_refs = []
    with torch.no_grad():
        for i in range(test_ds.n):
            if len(parity_refs) >= 8:
                break
            if test_ds.mask_skip[i]:
                continue
            logits = model(
                torch.from_numpy(test_ds.d_ids[i:i+1]).long().to(device),
                torch.from_numpy(test_ds.d_ext[i:i+1]).float().to(device),
                torch.from_numpy(test_ds.d_msk[i:i+1]).float().to(device),
                torch.from_numpy(test_ds.r_ids[i:i+1]).long().to(device),
                torch.from_numpy(test_ds.r_msk[i:i+1]).float().to(device),
                torch.from_numpy(test_ds.c_ids[i:i+1]).long().to(device),
                torch.from_numpy(test_ds.c_ext[i:i+1]).float().to(device),
                torch.from_numpy(test_ds.c_msk[i:i+1]).to(device),
                torch.from_numpy(test_ds.ctx[i:i+1]).to(device),
            )[0].cpu().numpy()
            k_c = int(test_ds.c_msk[i].sum())
            deck_list = []
            for j in range(len(test_ds.d_ids[i])):
                if test_ds.d_msk[i, j] > 0:
                    mult = max(1, int(round(math.expm1(float(test_ds.d_ext[i, j, 2]) * 2.0))))
                    for _ in range(mult):
                        deck_list.append({"id": inv_card[int(test_ds.d_ids[i, j])], "upgraded": bool(test_ds.d_ext[i, j, 0] > 0.5), "enchantment": bool(test_ds.d_ext[i, j, 1] > 0.5)})
            rel_list = [inv_relic[int(test_ds.r_ids[i, j])] for j in range(len(test_ds.r_ids[i])) if test_ds.r_msk[i, j] > 0]
            cand_list = [{"id": inv_card[int(test_ds.c_ids[i, j])], "upgraded": bool(test_ds.c_ext[i, j, 0] > 0.5), "enchantment": bool(test_ds.c_ext[i, j, 1] > 0.5)} for j in range(k_c)]
            parity_refs.append({
                "ch": meta["characters"][int(test_ds.ch[i])],
                "ctx": np.round(test_ds.ctx[i], 4).tolist(),
                "deck": deck_list,
                "relics": rel_list,
                "cands": cand_list,
                "cand_logits": np.round(logits[:k_c], 5).tolist(),
                "skip_logit": round(float(logits[-1]), 5),
            })

    build_id = str(meta["build_id"])
    bundle = {
        "bundle_version": "1.0.0",
        "build_id": build_id,
        "schema_version": meta["schema_version"],
        "schema_hash": meta["schema_hash"],
        "characters": meta["characters"],
        "config": {"d_emb": args.d_emb, "d_hid": args.d_hid, "n_params": n_params, "ctx_dim": meta["ctx_dim"]},
        "card_vocab": meta["card_vocab"],
        "relic_vocab": meta["relic_vocab"],
        "card_meta": meta["card_meta"],
        "weights": model.export_weights_dict(),
    }
    os.makedirs(args.out_dir, exist_ok=True)
    bp = os.path.join(args.out_dir, f"draft_ranker_{build_id}.json")
    with open(bp, "w", encoding="utf-8") as fp:
        json.dump(bundle, fp, separators=(",", ":"))
    rp = os.path.join(args.out_dir, f"draft_ranker_report_{build_id}.json")
    report = {
        "build_id": build_id,
        "schema_hash": meta["schema_hash"],
        "device": str(device),
        "n_params": n_params,
        "best_epoch": best_ep,
        "train_seconds": round(time.monotonic() - t0, 2),
        "bundle_size_kb": round(os.path.getsize(bp) / 1024.0, 1),
        "val": val_m,
        "test": test_m,
        "parity_refs": parity_refs,
    }
    with open(rp, "w", encoding="utf-8") as fp:
        json.dump(report, fp, indent=2)
    print(f"[OK] Saved bundle -> {bp} ({report['bundle_size_kb']} KB) in {report['train_seconds']}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""
Colab GPU PyTorch Trainer for Listwise Ancient Relic Ranker (R16).

Matches `sts2_auto/core/ancient_ranker.py` bit-for-bit (`max_abs_diff < 1e-4`),
trains on ~65k solo vanilla `v0.115.0` `ancient_choice` picks across all 6 characters
and 8 official Ancients, with A10 & victory weighting, and exports compact pure-JSON
weights (`ancient_ranker_v0.115.0.json`) + `ancient_ranker_report_v0.115.0.json`.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import random
import tarfile
import time
from typing import Any, Dict, List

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


class AncientDS:
    def __init__(self, jsonl_path: str, ctx_dim: int, max_deck: int = 48, max_relics: int = 24, max_cands: int = 5, a10_w: float = 2.0, win_w: float = 2.2):
        n = sum(1 for line in open(jsonl_path, "r", encoding="utf-8") if line.strip())
        self.n = n
        self.d_ids = np.zeros((n, max_deck), dtype=np.int16)
        self.d_msk = np.zeros((n, max_deck), dtype=np.bool_)
        self.r_ids = np.zeros((n, max_relics), dtype=np.int16)
        self.r_msk = np.zeros((n, max_relics), dtype=np.bool_)
        self.c_ids = np.zeros((n, max_cands), dtype=np.int16)
        self.c_msk = np.zeros((n, max_cands), dtype=np.bool_)
        self.ctx = np.zeros((n, ctx_dim), dtype=np.float32)
        self.y = np.zeros(n, dtype=np.int64)
        self.w = np.ones(n, dtype=np.float32)
        self.ak = np.zeros(n, dtype=np.uint8)
        self.ch = np.zeros(n, dtype=np.uint8)
        self.is_win_a10 = np.zeros(n, dtype=np.bool_)

        with open(jsonl_path, "r", encoding="utf-8") as fp:
            i = 0
            for line in fp:
                if not line.strip():
                    continue
                r = json.loads(line)
                self.ch[i] = int(r["ch"])
                self.ak[i] = int(r["ak"])
                self.ctx[i] = np.asarray(r["ctx"], dtype=np.float32)
                ds = r["d"][:max_deck]
                for j, cid in enumerate(ds):
                    self.d_ids[i, j] = cid
                    self.d_msk[i, j] = True
                rs = r["r"][:max_relics]
                for j, rid in enumerate(rs):
                    self.r_ids[i, j] = rid
                    self.r_msk[i, j] = True
                cs = r["c"][:max_cands]
                for j, cid in enumerate(cs):
                    self.c_ids[i, j] = cid
                    self.c_msk[i, j] = True
                self.y[i] = min(int(r["y"]), len(cs) - 1)
                asc, win = int(r["asc"]), int(r["win"])
                sw = (a10_w if asc == 10 else 1.0) * (win_w if win == 1 else 1.0)
                self.w[i] = sw
                if asc == 10 and win == 1:
                    self.is_win_a10[i] = True
                i += 1


class AncientRankerNet(nn.Module):
    def __init__(self, n_cards: int, n_relics: int, ctx_dim: int, d_emb: int = 20, d_hid: int = 48, dropout: float = 0.15):
        super().__init__()
        self.card_emb = nn.Embedding(n_cards, d_emb)
        self.relic_emb = nn.Embedding(n_relics, d_emb)
        self.state_fc = nn.Linear(d_emb * 2 + ctx_dim, d_hid)
        self.state_ln = nn.LayerNorm(d_hid, eps=1e-5)
        self.cand_proj = nn.Linear(d_emb, d_hid)
        self.cand_proj_ln = nn.LayerNorm(d_hid, eps=1e-5)
        self.cand_fc = nn.Linear(d_hid * 3, d_hid)
        self.cand_ln = nn.LayerNorm(d_hid, eps=1e-5)
        self.cand_out = nn.Linear(d_hid, 1)
        self.drop = nn.Dropout(dropout)

    def forward(self, d_ids, d_msk, r_ids, r_msk, c_ids, c_msk, ctx):
        de = self.card_emb(d_ids)
        dm = d_msk.unsqueeze(-1).float()
        d_mean = (de * dm).sum(dim=1) / dm.sum(dim=1).clamp(min=1.0)
        re = self.relic_emb(r_ids)
        rm = r_msk.unsqueeze(-1).float()
        r_mean = (re * rm).sum(dim=1) / rm.sum(dim=1).clamp(min=1.0)

        s_h = self.drop(self.state_ln(F.gelu(self.state_fc(torch.cat([d_mean, r_mean, ctx], dim=-1)))))
        ce = self.relic_emb(c_ids)
        ch = self.cand_proj_ln(F.gelu(self.cand_proj(ce)))
        sh_e = s_h.unsqueeze(1).expand_as(ch)
        z = self.drop(self.cand_ln(F.gelu(self.cand_fc(torch.cat([ch, sh_e, ch * sh_e], dim=-1)))))
        logits = self.cand_out(z).squeeze(-1)
        return logits.masked_fill(~c_msk, -1e4)

    def export_weights_dict(self) -> Dict[str, Any]:
        return {k: np.round(v.detach().cpu().numpy().astype(np.float32), 5).tolist() for k, v in self.state_dict().items()}


@torch.no_grad()
def evaluate(model: AncientRankerNet, ds: AncientDS, device: torch.device, batch_size: int = 1024) -> Dict[str, Any]:
    model.eval()
    tot_n = tot_hit = wa_n = wa_hit = 0
    tot_loss = wa_loss = 0.0
    by_ak: Dict[int, List[float]] = collections.defaultdict(lambda: [0.0, 0.0, 0.0])
    for s in range(0, ds.n, batch_size):
        e = min(ds.n, s + batch_size)
        logits = model(
            torch.from_numpy(ds.d_ids[s:e]).long().to(device),
            torch.from_numpy(ds.d_msk[s:e]).to(device),
            torch.from_numpy(ds.r_ids[s:e]).long().to(device),
            torch.from_numpy(ds.r_msk[s:e]).to(device),
            torch.from_numpy(ds.c_ids[s:e]).long().to(device),
            torch.from_numpy(ds.c_msk[s:e]).to(device),
            torch.from_numpy(ds.ctx[s:e]).to(device),
        )
        y = torch.from_numpy(ds.y[s:e]).to(device)
        losses = F.cross_entropy(logits, y, reduction="none").cpu().numpy()
        hits = (logits.argmax(dim=-1).cpu().numpy() == ds.y[s:e]).astype(np.float32)
        wa = ds.is_win_a10[s:e]
        tot_n += (e - s)
        tot_loss += float(losses.sum())
        tot_hit += float(hits.sum())
        if wa.any():
            wa_n += int(wa.sum())
            wa_loss += float(losses[wa].sum())
            wa_hit += float(hits[wa].sum())
        for i in range(e - s):
            b = by_ak[int(ds.ak[s + i])]
            b[0] += 1.0
            b[1] += float(losses[i])
            b[2] += float(hits[i])
    return {
        "n": tot_n,
        "nll": round(tot_loss / max(1, tot_n), 4),
        "top1_acc": round(tot_hit / max(1, tot_n), 4),
        "win_a10_n": wa_n,
        "win_a10_nll": round(wa_loss / max(1, wa_n), 4),
        "win_a10_top1_acc": round(wa_hit / max(1, wa_n), 4),
        "by_ancient": {str(k): {"n": int(v[0]), "nll": round(v[1]/v[0], 4), "top1_acc": round(v[2]/v[0], 4)} for k, v in sorted(by_ak.items())},
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-tar", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--epochs", type=int, default=20)
    ap.add_argument("--batch-size", type=int, default=512)
    ap.add_argument("--d-emb", type=int, default=20)
    ap.add_argument("--d-hid", type=int, default=48)
    ap.add_argument("--lr", type=float, default=3e-3)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    t0 = time.monotonic()
    set_seed(args.seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    work_dir = "/tmp/sts2_ancient_data"
    os.makedirs(work_dir, exist_ok=True)
    with tarfile.open(args.data_tar, "r:gz") as tar:
        tar.extractall(work_dir)
    meta = json.load(open(os.path.join(work_dir, "metadata.json"), "r", encoding="utf-8"))

    tr = AncientDS(os.path.join(work_dir, "train.jsonl"), meta["ctx_dim"])
    va = AncientDS(os.path.join(work_dir, "val.jsonl"), meta["ctx_dim"])
    te = AncientDS(os.path.join(work_dir, "test.jsonl"), meta["ctx_dim"])
    model = AncientRankerNet(len(meta["card_vocab"]), len(meta["relic_vocab"]), meta["ctx_dim"], args.d_emb, args.d_hid).to(device)
    n_params = sum(p.numel() for p in model.parameters())
    print(f"[AncientRanker] device={device} train={tr.n} val={va.n} test={te.n} params={n_params}")

    opt = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=1e-3)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.epochs, eta_min=args.lr * 0.05)
    idxs = np.arange(tr.n)
    best_sel = 1e9
    best_ep = 0
    best_state = None
    for ep in range(1, args.epochs + 1):
        model.train()
        np.random.shuffle(idxs)
        for s in range(0, tr.n, args.batch_size):
            b = idxs[s:s + args.batch_size]
            logits = model(
                torch.from_numpy(tr.d_ids[b]).long().to(device),
                torch.from_numpy(tr.d_msk[b]).to(device),
                torch.from_numpy(tr.r_ids[b]).long().to(device),
                torch.from_numpy(tr.r_msk[b]).to(device),
                torch.from_numpy(tr.c_ids[b]).long().to(device),
                torch.from_numpy(tr.c_msk[b]).to(device),
                torch.from_numpy(tr.ctx[b]).to(device),
            )
            y = torch.from_numpy(tr.y[b]).to(device)
            w = torch.from_numpy(tr.w[b]).to(device)
            loss = (F.cross_entropy(logits, y, reduction="none") * w).mean()
            opt.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 2.0)
            opt.step()
        sched.step()
        vm = evaluate(model, va, device)
        sel = vm["win_a10_nll"] if vm["win_a10_n"] >= 100 else vm["nll"]
        if sel < best_sel:
            best_sel = sel
            best_ep = ep
            best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
        if ep % 5 == 0 or ep == args.epochs:
            print(f"  ep {ep:2d}/{args.epochs}: val nll={vm['nll']:.4f} acc={vm['top1_acc']:.4f} | winA10 nll={vm['win_a10_nll']:.4f} acc={vm['win_a10_top1_acc']:.4f} (best={best_ep})")

    if best_state is not None:
        model.load_state_dict(best_state)
    val_m = evaluate(model, va, device)
    test_m = evaluate(model, te, device)
    print(f"=== TEST === nll={test_m['nll']} acc={test_m['top1_acc']} | winA10 nll={test_m['win_a10_nll']} acc={test_m['win_a10_top1_acc']}")

    inv_c = {v: k for k, v in meta["card_vocab"].items()}
    inv_r = {v: k for k, v in meta["relic_vocab"].items()}
    model.eval()
    refs = []
    with torch.no_grad():
        for i in range(min(8, te.n)):
            logits = model(
                torch.from_numpy(te.d_ids[i:i+1]).long().to(device),
                torch.from_numpy(te.d_msk[i:i+1]).to(device),
                torch.from_numpy(te.r_ids[i:i+1]).long().to(device),
                torch.from_numpy(te.r_msk[i:i+1]).to(device),
                torch.from_numpy(te.c_ids[i:i+1]).long().to(device),
                torch.from_numpy(te.c_msk[i:i+1]).to(device),
                torch.from_numpy(te.ctx[i:i+1]).to(device),
            )[0].cpu().numpy()
            k_c = int(te.c_msk[i].sum())
            refs.append({
                "ch": meta["characters"][int(te.ch[i])],
                "ak": meta["ancients"][int(te.ak[i])],
                "ctx": np.round(te.ctx[i], 4).tolist(),
                "deck": [{"id": inv_c[int(te.d_ids[i, j])]} for j in range(len(te.d_ids[i])) if te.d_msk[i, j]],
                "relics": [inv_r[int(te.r_ids[i, j])] for j in range(len(te.r_ids[i])) if te.r_msk[i, j]],
                "cands": [inv_r[int(te.c_ids[i, j])] for j in range(k_c)],
                "logits": np.round(logits[:k_c], 5).tolist(),
            })

    bid = str(meta["build_id"])
    bundle = {
        "bundle_version": "1.0.0",
        "build_id": bid,
        "schema_version": meta["schema_version"],
        "schema_hash": meta["schema_hash"],
        "characters": meta["characters"],
        "ancients": meta["ancients"],
        "config": {"d_emb": args.d_emb, "d_hid": args.d_hid, "n_params": n_params, "ctx_dim": meta["ctx_dim"]},
        "card_vocab": meta["card_vocab"],
        "relic_vocab": meta["relic_vocab"],
        "weights": model.export_weights_dict(),
    }
    os.makedirs(args.out_dir, exist_ok=True)
    bp = os.path.join(args.out_dir, f"ancient_ranker_{bid}.json")
    with open(bp, "w", encoding="utf-8") as fp:
        json.dump(bundle, fp, separators=(",", ":"))
    rp = os.path.join(args.out_dir, f"ancient_ranker_report_{bid}.json")
    rep = {
        "build_id": bid, "schema_hash": meta["schema_hash"], "device": str(device),
        "n_params": n_params, "best_epoch": best_ep, "train_seconds": round(time.monotonic() - t0, 2),
        "bundle_size_kb": round(os.path.getsize(bp) / 1024.0, 1),
        "val": val_m, "test": test_m, "parity_refs": refs,
    }
    with open(rp, "w", encoding="utf-8") as fp:
        json.dump(rep, fp, indent=2)
    print(f"[OK] Saved -> {bp} ({rep['bundle_size_kb']} KB) in {rep['train_seconds']}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

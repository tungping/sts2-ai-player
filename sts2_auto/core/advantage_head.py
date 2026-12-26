"""
Pure-Python Zero-Dependency Contextual Action-Advantage Head (`Syn v6`).

Unlike R1–R5 Set-Attention heads (which estimated observational `V(deck+c) - V(deck)`
and suffered severe negative bias on early draw/Skill cards like OFFERING/DEEP_STRETCH),
`AdvantageHeadModel` directly predicts the policy-improvement advantage from actual
self-play + 15% randomized exploration rollouts:

    A(s, c) = E[remaining_floors | s, pick c] - V_0(s)
    delta_adv(s, c) = A(s, c) - A(s, SKIP)

Zero third-party runtime dependencies; exact float parity (`< 1e-4`) with PyTorch.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..config import PROJECT_DIR, is_status_or_curse_id
from . import feature_encoder as fe
from . import synergy_head as sh

DATA_DIR = os.path.join(PROJECT_DIR, "sts2_auto", "data")
ADV_SCHEMA_VERSION = "1.0.0"

CHARACTER_VOCAB: Tuple[str, ...] = (
    "IRONCLAD",
    "SILENT",
    "DEFECT",
    "REGENT",
    "NECROBINDER",
    "FOOL",
)

CTX_NAMES: Tuple[str, ...] = (
    "char_ironclad",
    "char_silent",
    "char_defect",
    "char_regent",
    "char_necrobinder",
    "char_fool",
    "act_norm",
    "floor_norm",
    "asc_norm",
    "hp_pct",
    "hp_norm",
    "gold_log",
    "potion_count_norm",
    "deck_size_log",
    "relic_count_log",
)

CTX_DIM = len(CTX_NAMES)                    # 15
DECK_TOK_DIM = sh.ENTITY_DIM                # 59 (57 base + count_log + deck_share)
CAND_DIM = len(sh.ENTITY_BASE_FEATURE_NAMES) + 2  # 59 (57 base + copy_log + is_skip)

_ADV_CACHE: Dict[str, Optional["AdvantageHeadModel"]] = {}
_INV_SQRT_2 = 1.0 / math.sqrt(2.0)

if hasattr(math, "sumprod"):
    _dot = math.sumprod
else:
    def _dot(a: Sequence[float], b: Sequence[float]) -> float:
        s = 0.0
        for x, y in zip(a, b):
            s += x * y
        return s


def compute_adv_schema_hash() -> str:
    payload = json.dumps(
        {
            "version": ADV_SCHEMA_VERSION,
            "chars": list(CHARACTER_VOCAB),
            "ctx_names": list(CTX_NAMES),
            "deck_tok_dim": DECK_TOK_DIM,
            "cand_dim": CAND_DIM,
        },
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _gelu(x: float) -> float:
    return 0.5 * x * (1.0 + math.erf(x * _INV_SQRT_2))


def _linear_vec(x: Sequence[float], weight: Sequence[Sequence[float]], bias: Sequence[float]) -> List[float]:
    return [_dot(w_row, x) + b for w_row, b in zip(weight, bias)]


def _layernorm_vec(x: Sequence[float], weight: Sequence[float], bias: Sequence[float], eps: float = 1e-5) -> List[float]:
    n = len(x)
    mean = sum(x) / n
    var = sum((v - mean) * (v - mean) for v in x) / n
    inv_std = 1.0 / math.sqrt(var + eps)
    return [((v - mean) * inv_std) * w + b for v, w, b in zip(x, weight, bias)]


def encode_adv_context(
    *,
    character: str,
    act: int,
    floor: int,
    ascension: int,
    hp: int,
    max_hp: int,
    gold: int,
    potion_count: int,
    deck_size: int,
    relic_count: int,
) -> List[float]:
    char_u = str(character or "").upper().strip()
    char_oh = [1.0 if char_u == c else 0.0 for c in CHARACTER_VOCAB]
    safe_max_hp = max(1, int(max_hp or 70))
    hp_pct = max(0.0, min(1.5, float(hp or 0) / float(safe_max_hp)))
    return char_oh + [
        round(float(max(1, act)) / 3.0, 4),
        round(float(max(0, floor)) / 48.0, 4),
        round(float(max(0, ascension)) / 10.0, 4),
        round(hp_pct, 4),
        round(float(max(0, hp or 0)) / 100.0, 4),
        round(math.log1p(float(max(0, gold or 0))) / 7.0, 4),
        round(float(max(0, potion_count or 0)) / 3.0, 4),
        round(math.log1p(float(max(0, deck_size))) / 4.0, 4),
        round(math.log1p(float(max(0, relic_count))) / 3.0, 4),
    ]


def encode_adv_candidate(
    card: Optional[Dict[str, Any]],
    *,
    in_deck_copies: int = 0,
    mech_table: Optional[Dict[str, Any]] = None,
    is_skip: bool = False,
) -> List[float]:
    if is_skip or not isinstance(card, dict):
        return [0.0] * len(sh.ENTITY_BASE_FEATURE_NAMES) + [0.0, 1.0]
    base = list(sh.encode_card_base_token(card, mech_table=mech_table))
    copy_log = round(math.log1p(float(max(0, in_deck_copies))) / 2.0, 4)
    return base + [copy_log, 0.0]


class AdvantageHeadModel:
    def __init__(self, bundle: Dict[str, Any], source_path: str = ""):
        self.bundle = bundle
        self.source_path = source_path
        self.schema_hash = str(bundle.get("schema_hash") or "")
        self.card_vocab: Dict[str, int] = dict(bundle.get("card_vocab") or {})
        self.emb_scale = float(bundle.get("emb_scale", 0.3))
        self.adv_scale = float(bundle.get("adv_scale", 1.5))
        self.w: Dict[str, Any] = dict(bundle.get("weights") or {})
        self.enabled_chars = {str(c).upper() for c in (bundle.get("characters") or CHARACTER_VOCAB)}

    @classmethod
    def from_file(cls, path: str, *, expected_schema_hash: Optional[str] = None) -> Optional["AdvantageHeadModel"]:
        if not path or not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as fp:
                bundle = json.load(fp)
            if not isinstance(bundle, dict):
                return None
            if expected_schema_hash and str(bundle.get("schema_hash") or "") != expected_schema_hash:
                return None
            return cls(bundle, source_path=path)
        except Exception:
            return None

    def _encode_deck(self, deck_tokens: Sequence[Sequence[float]], ctx: Sequence[float]) -> List[float]:
        w = self.w
        if not deck_tokens:
            mean_pool = [0.0] * len(w["deck_proj.bias"])
            attn_pool = list(mean_pool)
        else:
            hs: List[List[float]] = []
            logits: List[float] = []
            for tok in deck_tokens:
                z = _linear_vec(tok, w["deck_proj.weight"], w["deck_proj.bias"])
                z = _layernorm_vec(z, w["deck_ln.weight"], w["deck_ln.bias"])
                h = [_gelu(v) for v in z]
                hs.append(h)
                logits.append(_dot(w["deck_attn.weight"][0], h) + w["deck_attn.bias"][0])
            d = len(hs[0])
            n = float(len(hs))
            mean_pool = [sum(h[j] for h in hs) / n for j in range(d)]
            mx = max(logits)
            exps = [math.exp(max(-60.0, l - mx)) for l in logits]
            denom = sum(exps) or 1.0
            aws = [e / denom for e in exps]
            attn_pool = [sum(aws[i] * hs[i][j] for i in range(len(hs))) for j in range(d)]
        df = _linear_vec(attn_pool + mean_pool + list(ctx), w["deck_fuse.weight"], w["deck_fuse.bias"])
        df = _layernorm_vec(df, w["deck_fuse_ln.weight"], w["deck_fuse_ln.bias"])
        return [_gelu(v) for v in df]

    def _score_candidate_vec(
        self,
        cand_vec: Sequence[float],
        cand_id_idx: int,
        deck_repr: Sequence[float],
        ctx: Sequence[float],
    ) -> float:
        w = self.w
        zc = _linear_vec(cand_vec, w["cand_proj.weight"], w["cand_proj.bias"])
        zc = _layernorm_vec(zc, w["cand_ln.weight"], w["cand_ln.bias"])
        hc = [_gelu(v) for v in zc]
        emb_table = w["card_emb.weight"]
        c_idx = cand_id_idx if 0 <= cand_id_idx < len(emb_table) else 0
        ep = _linear_vec(emb_table[c_idx], w["emb_proj.weight"], w["emb_proj.bias"])
        hc = [hc[j] + self.emb_scale * ep[j] for j in range(len(hc))]

        ctx_l = list(ctx)
        b1 = _linear_vec(hc + ctx_l, w["adv_base.0.weight"], w["adv_base.0.bias"])
        b1 = [_gelu(v) for v in b1]
        base_out = _linear_vec(b1, w["adv_base.2.weight"], w["adv_base.2.bias"])[0]

        prod = [hc[j] * deck_repr[j] for j in range(len(hc))]
        s1 = _linear_vec(hc + list(deck_repr) + prod + ctx_l, w["adv_syn.0.weight"], w["adv_syn.0.bias"])
        s1 = [_gelu(v) for v in s1]
        syn_out = _linear_vec(s1, w["adv_syn.2.weight"], w["adv_syn.2.bias"])[0]
        return float(base_out + syn_out)

    def evaluate_raw(
        self,
        *,
        deck_tokens: Sequence[Sequence[float]],
        ctx: Sequence[float],
        cand_vecs: Sequence[Sequence[float]],
        cand_id_indices: Sequence[int],
    ) -> List[float]:
        deck_repr = self._encode_deck(deck_tokens, ctx)
        return [
            self._score_candidate_vec(cv, ci, deck_repr, ctx)
            for cv, ci in zip(cand_vecs, cand_id_indices)
        ]

    def evaluate_card_candidates_advantage(
        self,
        *,
        base_deck: Sequence[Dict[str, Any]],
        candidate_cards: Sequence[Dict[str, Any]],
        relics: Optional[Sequence[Any]] = None,
        potions: Optional[Sequence[Any]] = None,
        character: str = "SILENT",
        act: int = 1,
        floor: int = 1,
        ascension: int = 10,
        hp: int = 70,
        max_hp: int = 70,
        gold: int = 0,
    ) -> Dict[str, Any]:
        char_u = str(character or "").upper().strip()
        if char_u not in self.enabled_chars:
            return {"available": False}
        mt = sh._get_mech_table_for_char(char_u)
        deck_tokens = sh.encode_entity_multiset(deck=base_deck, relics=relics, mech_table=mt)
        ctx = encode_adv_context(
            character=char_u,
            act=act,
            floor=floor,
            ascension=ascension,
            hp=hp,
            max_hp=max_hp,
            gold=gold,
            potion_count=len(potions or []),
            deck_size=len(base_deck),
            relic_count=len(relics or []),
        )
        copy_counts: Dict[str, int] = {}
        for dc in base_deck:
            if isinstance(dc, dict):
                dcid = fe._norm_id(dc.get("id") or dc.get("card_id") or dc.get("name"))
                copy_counts[dcid] = copy_counts.get(dcid, 0) + 1

        skip_vec = encode_adv_candidate(None, is_skip=True)
        skip_id_idx = int(self.card_vocab.get("SKIP", 1))
        cand_vecs: List[List[float]] = [skip_vec]
        cand_idxs: List[int] = [skip_id_idx]
        cids: List[str] = []
        for c in candidate_cards:
            cid = fe._norm_id(c.get("id") or c.get("card_id") or c.get("name"))
            cids.append(cid)
            cand_vecs.append(encode_adv_candidate(c, in_deck_copies=copy_counts.get(cid, 0), mech_table=mt, is_skip=False))
            cand_idxs.append(int(self.card_vocab.get(cid, 0)))

        scores = self.evaluate_raw(
            deck_tokens=deck_tokens,
            ctx=ctx,
            cand_vecs=cand_vecs,
            cand_id_indices=cand_idxs,
        )
        skip_adv = scores[0]
        cands = []
        for c, cid, sc in zip(candidate_cards, cids, scores[1:]):
            cands.append({
                "id": cid,
                "name": str(c.get("name") or cid),
                "adv": round(sc, 4),
                "skip_adv": round(skip_adv, 4),
                "delta_adv": round(sc - skip_adv, 4),
            })
        return {"available": True, "skip_adv": round(skip_adv, 4), "candidates": cands}


def load_advantage_head(build_id: str = "v0.115.0", model_path: Optional[str] = None) -> Optional[AdvantageHeadModel]:
    env_p = os.environ.get("STS2_ADV_MODEL_PATH", "").strip()
    path = model_path or env_p or os.path.join(DATA_DIR, f"advantage_head_{build_id}.json")
    if path in _ADV_CACHE:
        return _ADV_CACHE[path]
    m = AdvantageHeadModel.from_file(path, expected_schema_hash=compute_adv_schema_hash())
    _ADV_CACHE[path] = m
    return m


def clear_advantage_head_cache() -> None:
    _ADV_CACHE.clear()


def is_advantage_head_enabled() -> bool:
    return os.environ.get("STS2_ADV_HEAD_ENABLED", "").strip().lower() in {"1", "true", "yes"}


def _resolve_adv_scale(model: AdvantageHeadModel) -> float:
    env_v = os.environ.get("STS2_ADV_SCALE")
    if env_v is not None and env_v.strip() != "":
        try:
            return max(0.0, min(10.0, float(env_v.strip())))
        except ValueError:
            pass
    return max(0.0, min(10.0, float(getattr(model, "adv_scale", 1.5) or 1.5)))


def score_card_reward_advantage_adjustment(
    model: AdvantageHeadModel,
    *,
    base_deck: Sequence[Dict[str, Any]],
    candidate_cards: Sequence[Dict[str, Any]],
    relics: Optional[Sequence[Any]] = None,
    potions: Optional[Sequence[Any]] = None,
    character: str = "SILENT",
    act: int = 1,
    floor: int = 1,
    ascension: int = 10,
    hp: int = 70,
    max_hp: int = 70,
    gold: int = 0,
    rg_adjustments: Optional[Dict[Any, Dict[str, Any]]] = None,
) -> Dict[Any, Dict[str, Any]]:
    char_u = str(character or "").upper().strip()
    allow_raw = os.environ.get("STS2_ADV_CHARS", "").strip()
    if allow_raw:
        allow_set = {x.strip().upper() for x in allow_raw.split(",") if x.strip()}
        if char_u not in allow_set:
            return {}
    min_floor_raw = os.environ.get("STS2_ADV_MIN_FLOOR", "").strip()
    if min_floor_raw:
        try:
            if int(floor) < int(min_floor_raw):
                return {}
        except ValueError:
            pass
    res = model.evaluate_card_candidates_advantage(
        base_deck=base_deck,
        candidate_cards=candidate_cards,
        relics=relics,
        potions=potions,
        character=character,
        act=act,
        floor=floor,
        ascension=ascension,
        hp=hp,
        max_hp=max_hp,
        gold=gold,
    )
    if not res.get("available"):
        return {}
    out: Dict[Any, Dict[str, Any]] = {}
    rg_map = rg_adjustments or {}
    a_scale = _resolve_adv_scale(model)
    for pos, (card, cand) in enumerate(zip(candidate_cards, res["candidates"])):
        c_idx = int(card.get("index", pos))
        cid = fe._norm_id(card.get("id") or card.get("card_id"))
        if is_status_or_curse_id(cid, str(card.get("type") or "")):
            continue
        da = float(cand["delta_adv"])
        bonus = max(-6.0, min(8.0, a_scale * da))
        rg_info = rg_map.get(c_idx)
        if isinstance(rg_info, dict) and (rg_info.get("veto") or float(rg_info.get("delta_p90_loss") or 0.0) > 1.2):
            bonus = min(0.0, bonus)
        out[c_idx] = {
            "bonus": round(bonus, 2),
            "delta_adv": da,
            "adv": cand["adv"],
            "skip_adv": cand["skip_adv"],
        }
    return out

"""
Pure-Python Zero-Dependency Human-Prior Pairwise/Listwise Card-Drafting Ranker (R13).

Learns real winning v0.115.0 solo player card-reward choices across all 6 characters
(`IRONCLAD`, `SILENT`, `DEFECT`, `REGENT`, `NECROBINDER`, `FOOL`) from Spire Codex:
  - Encodes every card via learned discrete `card_id` embedding (for exact STS2 v0.115.0
    card identity, e.g. `DARK_EMBRACE`, `WELL_LAID_PLANS`, `UNTOUCHABLE`, `SLEIGHT_OF_FLESH`,
    `BEGONE`, `RESONANCE`, `LOOP`, `CAPACITOR`, and all 91 `FOOL` cards) + structural flags
    (`is_upgraded`, `is_enchanted`, `copy_count_norm`, `rarity_score`, `type_oh`).
  - Pools current `deck` (mean + max of projected card vectors) and `relics` (mean of relic
    embeddings), fuses with run context (`char_oh`, `act`, `floor`, `ascension`, `deck_size`,
    `relic_count`, `hp_pct`, `gold_log`), and scores `[candidate_0..k-1, SKIP]` logits.
  - Zero third-party runtime dependencies; exact float parity (`< 1e-4`) with PyTorch.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..config import PROJECT_DIR, is_status_or_curse_id

DATA_DIR = os.path.join(PROJECT_DIR, "sts2_auto", "data")
DRAFT_RANKER_SCHEMA_VERSION = "1.0.0"
DEFAULT_ALPHA_SCHEDULE = "1:0-8=0,1:9-99=3,2:0-99=8,3:0-99=8"

CHARACTER_VOCAB: Tuple[str, ...] = (
    "IRONCLAD",
    "SILENT",
    "DEFECT",
    "REGENT",
    "NECROBINDER",
    "FOOL",
)

CTX_DIM = len(CHARACTER_VOCAB) + 8  # 6 char_oh + act, floor, asc, deck_log, relic_log, hp_pct, gold_log, room_tier = 14
EXTRA_CARD_DIM = 8  # upgraded, enchanted, copy_log, in_deck, type_atk, type_skl, type_pow, rarity_score

_INV_SQRT_2 = 1.0 / math.sqrt(2.0)
_RANKER_CACHE: Dict[str, Optional["DraftRankerModel"]] = {}

if hasattr(math, "sumprod"):
    _dot = math.sumprod
else:
    def _dot(a: Sequence[float], b: Sequence[float]) -> float:
        s = 0.0
        for x, y in zip(a, b):
            s += x * y
        return s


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


def _norm_id(raw: Any) -> str:
    s = str(raw or "").strip().upper()
    if s.startswith("CARD."):
        s = s[5:]
    elif s.startswith("RELIC."):
        s = s[6:]
    if s.endswith("+"):
        s = s[:-1]
    return s


def _rarity_score(raw: Any) -> float:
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


def compute_ranker_schema_hash() -> str:
    payload = json.dumps(
        {
            "version": DRAFT_RANKER_SCHEMA_VERSION,
            "chars": list(CHARACTER_VOCAB),
            "ctx_dim": CTX_DIM,
            "extra_card_dim": EXTRA_CARD_DIM,
        },
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def encode_card_extra(
    card: Dict[str, Any],
    copy_count: int = 0,
    card_meta: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[float]:
    cid = _norm_id(card.get("id") or card.get("card_id"))
    meta = (card_meta or {}).get(cid) or {}
    is_upg = 1.0 if (card.get("upgraded") or card.get("is_upgraded") or int(card.get("current_upgrade_level") or 0) > 0) else 0.0
    is_ench = 1.0 if card.get("enchantment") else 0.0
    ctype = str(card.get("type") or meta.get("type") or "").strip().lower()
    rar = card.get("rarity") or meta.get("rarity") or ""
    return [
        is_upg,
        is_ench,
        round(math.log1p(float(max(0, copy_count))) / 2.0, 4),
        1.0 if copy_count > 0 else 0.0,
        1.0 if ctype == "attack" else 0.0,
        1.0 if ctype == "skill" else 0.0,
        1.0 if ctype == "power" else 0.0,
        _rarity_score(rar),
    ]


def encode_ctx(
    *,
    character: str,
    act: int,
    floor: int,
    ascension: int,
    deck_size: int,
    relic_count: int,
    hp: int,
    max_hp: int,
    gold: int,
    room_type: str = "monster",
) -> List[float]:
    ch_u = str(character or "").upper().strip()
    ch_oh = [1.0 if ch_u == c else 0.0 for c in CHARACTER_VOCAB]
    safe_mhp = max(1, int(max_hp or 70))
    hp_pct = max(0.0, min(1.2, float(hp or 0) / float(safe_mhp)))
    rt = str(room_type or "").lower()
    rt_tier = 1.0 if rt == "boss" else (0.5 if rt == "elite" else 0.0)
    return ch_oh + [
        round(float(max(1, act)) / 3.0, 4),
        round(float(max(0, floor)) / 48.0, 4),
        round(float(max(0, ascension)) / 10.0, 4),
        round(math.log1p(float(max(0, deck_size))) / 4.0, 4),
        round(math.log1p(float(max(0, relic_count))) / 3.0, 4),
        round(hp_pct, 4),
        round(math.log1p(float(max(0, gold))) / 7.0, 4),
        rt_tier,
    ]


class DraftRankerModel:
    """Pure-Python inference wrapper matching `scripts/colab_train_draft_ranker.py`."""

    def __init__(self, bundle: Dict[str, Any]):
        self.bundle = bundle
        self.build_id = str(bundle.get("build_id") or "")
        cfg = bundle["config"]
        self.d_emb = int(cfg["d_emb"])
        self.d_hid = int(cfg["d_hid"])
        self.card_vocab: Dict[str, int] = {str(k): int(v) for k, v in bundle["card_vocab"].items()}
        self.relic_vocab: Dict[str, int] = {str(k): int(v) for k, v in bundle["relic_vocab"].items()}
        self.card_meta: Dict[str, Dict[str, Any]] = bundle.get("card_meta") or {}
        self.weights: Dict[str, Any] = bundle["weights"]

    def _card_vec(self, cid: str, extra: Sequence[float]) -> List[float]:
        w = self.weights
        idx = self.card_vocab.get(cid, 0)
        emb = w["card_emb.weight"][idx]
        x = list(emb) + list(extra)
        h = _linear_vec(x, w["card_proj.weight"], w["card_proj.bias"])
        h = [_gelu(v) for v in h]
        return _layernorm_vec(h, w["card_ln.weight"], w["card_ln.bias"])

    def score_reward(
        self,
        *,
        deck: Sequence[Dict[str, Any]],
        candidates: Sequence[Dict[str, Any]],
        relics: Optional[Sequence[Any]] = None,
        character: str = "IRONCLAD",
        act: int = 1,
        floor: int = 1,
        ascension: int = 10,
        hp: int = 70,
        max_hp: int = 70,
        gold: int = 0,
        room_type: str = "monster",
    ) -> Dict[str, Any]:
        if not candidates:
            return {"available": False}
        ch_u = str(character or "").upper().strip()
        if ch_u not in CHARACTER_VOCAB:
            return {"available": False}

        w = self.weights
        counts: Dict[str, int] = {}
        deck_vecs: List[List[float]] = []
        seen_deck_keys: Dict[Tuple[str, bool, bool], int] = {}
        for c in deck:
            if not isinstance(c, dict):
                continue
            cid = _norm_id(c.get("id") or c.get("card_id"))
            if not cid:
                continue
            counts[cid] = counts.get(cid, 0) + 1
            key = (
                cid,
                bool(c.get("upgraded") or c.get("is_upgraded") or int(c.get("current_upgrade_level") or 0) > 0),
                bool(c.get("enchantment")),
            )
            seen_deck_keys[key] = seen_deck_keys.get(key, 0) + 1

        # Pool unique (card_id, upg, ench) weighted by sqrt(multiplicity) via copy_log in extra
        for (cid, upg, ench), mult in seen_deck_keys.items():
            fake = {"id": cid, "upgraded": upg, "enchantment": ench}
            deck_vecs.append(self._card_vec(cid, encode_card_extra(fake, copy_count=mult, card_meta=self.card_meta)))

        dh = self.d_hid
        if deck_vecs:
            inv_n = 1.0 / float(len(deck_vecs))
            deck_mean = [sum(v[j] for v in deck_vecs) * inv_n for j in range(dh)]
            deck_max = [max(v[j] for v in deck_vecs) for j in range(dh)]
        else:
            deck_mean = [0.0] * dh
            deck_max = [0.0] * dh

        rel_vecs: List[List[float]] = []
        for rl in (relics or []):
            rid = _norm_id(rl.get("id") if isinstance(rl, dict) else rl)
            ridx = self.relic_vocab.get(rid, 0)
            if ridx > 0 or rid:
                rel_vecs.append(w["relic_emb.weight"][ridx])
        if rel_vecs:
            inv_r = 1.0 / float(len(rel_vecs))
            rel_mean = [sum(v[j] for v in rel_vecs) * inv_r for j in range(self.d_emb)]
        else:
            rel_mean = [0.0] * self.d_emb

        ctx = encode_ctx(
            character=ch_u,
            act=act,
            floor=floor,
            ascension=ascension,
            deck_size=len(deck),
            relic_count=len(relics or []),
            hp=hp,
            max_hp=max_hp,
            gold=gold,
            room_type=room_type,
        )
        state_in = deck_mean + deck_max + rel_mean + ctx
        state_h = _linear_vec(state_in, w["state_fc.weight"], w["state_fc.bias"])
        state_h = [_gelu(v) for v in state_h]
        state_h = _layernorm_vec(state_h, w["state_ln.weight"], w["state_ln.bias"])

        skip_logit = _linear_vec(state_h, w["skip_out.weight"], w["skip_out.bias"])[0]
        cand_logits: List[float] = []
        for c in candidates:
            cid = _norm_id(c.get("id") or c.get("card_id"))
            extra = encode_card_extra(c, copy_count=counts.get(cid, 0), card_meta=self.card_meta)
            cv = self._card_vec(cid, extra)
            prod = [a * b for a, b in zip(cv, state_h)]
            fin = cv + state_h + prod + extra
            z = _linear_vec(fin, w["cand_fc.weight"], w["cand_fc.bias"])
            z = [_gelu(v) for v in z]
            z = _layernorm_vec(z, w["cand_ln.weight"], w["cand_ln.bias"])
            logit = _linear_vec(z, w["cand_out.weight"], w["cand_out.bias"])[0]
            cand_logits.append(logit)

        # Stable softmax probabilities over [cand_0..k-1, SKIP]
        all_logits = cand_logits + [skip_logit]
        mx = max(all_logits)
        exps = [math.exp(v - mx) for v in all_logits]
        denom = sum(exps) or 1.0
        probs = [e / denom for e in exps]

        return {
            "available": True,
            "cand_logits": cand_logits,
            "skip_logit": skip_logit,
            "cand_probs": probs[:-1],
            "skip_prob": probs[-1],
            "margins": [cl - skip_logit for cl in cand_logits],
        }


def clear_draft_ranker_cache() -> None:
    _RANKER_CACHE.clear()


def load_draft_ranker(build_id: str = "v0.115.0") -> Optional[DraftRankerModel]:
    bid = str(build_id or "v0.115.0").strip()
    if bid in _RANKER_CACHE:
        return _RANKER_CACHE[bid]
    path = os.path.join(DATA_DIR, f"draft_ranker_{bid}.json")
    if not os.path.isfile(path):
        _RANKER_CACHE[bid] = None
        return None
    try:
        with open(path, "r", encoding="utf-8") as fp:
            bundle = json.load(fp)
        if bundle.get("schema_hash") != compute_ranker_schema_hash():
            _RANKER_CACHE[bid] = None
            return None
        model = DraftRankerModel(bundle)
        _RANKER_CACHE[bid] = model
        return model
    except Exception:
        _RANKER_CACHE[bid] = None
        return None


def is_draft_ranker_enabled() -> bool:
    env_v = os.environ.get("STS2_DRAFT_RANKER_ENABLED")
    if env_v is not None and env_v.strip() != "":
        return env_v.strip().lower() in ("1", "true", "yes", "on")
    try:
        from .. import adaptive
        if adaptive.is_test_isolation_active(adaptive.STRATEGY_PARAMS_PATH):
            return False
        return bool(adaptive.get_macro_param("draft_ranker_enabled", False))
    except Exception:
        return False


def get_draft_ranker_alpha(default: float = 0.0, act: int = 1, floor: int = 1) -> float:
    """
    Resolve Draft Ranker blending alpha. Supports optional floor/act schedule via
    `STS2_DRAFT_RANKER_SCHEDULE`, e.g. `1:0-8=0,1:9-99=3,2:0-99=8,3:0-99=8`.
    """
    sched = os.environ.get("STS2_DRAFT_RANKER_SCHEDULE", "").strip()
    if sched:
        for seg in sched.split(","):
            seg = seg.strip()
            if "=" not in seg or ":" not in seg:
                continue
            lhs, val_s = seg.split("=", 1)
            act_s, fl_s = lhs.split(":", 1)
            try:
                if int(act_s.strip()) != int(act):
                    continue
                lo_s, hi_s = fl_s.split("-", 1)
                if int(lo_s.strip()) <= int(floor) <= int(hi_s.strip()):
                    return float(val_s.strip())
            except ValueError:
                continue
    env_v = os.environ.get("STS2_DRAFT_RANKER_ALPHA")
    if env_v is not None and env_v.strip() != "":
        try:
            return float(env_v.strip())
        except ValueError:
            pass
    try:
        from .. import adaptive
        if adaptive.is_test_isolation_active(adaptive.STRATEGY_PARAMS_PATH):
            return default
        return float(adaptive.get_macro_param("draft_ranker_alpha", default))
    except Exception:
        return default


def score_card_reward_ranker_adjustment(
    model: DraftRankerModel,
    *,
    deck: Sequence[Dict[str, Any]],
    candidate_cards: Sequence[Dict[str, Any]],
    relics: Optional[Sequence[Any]] = None,
    character: str = "IRONCLAD",
    act: int = 1,
    floor: int = 1,
    ascension: int = 10,
    hp: int = 70,
    max_hp: int = 70,
    gold: int = 0,
    room_type: str = "monster",
    alpha: float = 10.0,
) -> Dict[Any, Dict[str, Any]]:
    res = model.score_reward(
        deck=deck, candidates=candidate_cards, relics=relics,
        character=character, act=act, floor=floor, ascension=ascension,
        hp=hp, max_hp=max_hp, gold=gold, room_type=room_type,
    )
    if not res.get("available"):
        return {}
    out: Dict[Any, Dict[str, Any]] = {}
    for pos, (card, margin, prob) in enumerate(zip(candidate_cards, res["margins"], res["cand_probs"])):
        c_idx = int(card.get("index", pos))
        cid = _norm_id(card.get("id") or card.get("card_id"))
        if is_status_or_curse_id(cid, str(card.get("type") or "")):
            continue
        clamped = max(-3.5, min(3.5, float(margin)))
        out[c_idx] = {
            "bonus": round(alpha * clamped, 2),
            "margin": round(float(margin), 4),
            "prob": round(float(prob), 4),
            "skip_prob": round(float(res["skip_prob"]), 4),
        }
    return out

"""
Pure-Python Zero-Dependency Human-Prior Listwise Ancient Relic Ranker (R16).

Learns real solo vanilla `v0.115.0` player `ancient_choice` relic picks across all 6
characters (`IRONCLAD`, `SILENT`, `DEFECT`, `REGENT`, `NECROBINDER`, `FOOL`) and all
8 official Ancients (`NEOW`, `TEZCATARA`, `OROBAS`, `PAEL`, `NONUPEIPE`, `TANX`,
`VAKUU`, `DARV`) from Spire Codex (`~65.9k` clean 3-choose-1 decisions).

Zero third-party runtime dependencies (`math.sumprod`), PyTorch parity `< 1e-4`.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from typing import Any, Dict, List, Optional, Sequence

from ..config import PROJECT_DIR

DATA_DIR = os.path.join(PROJECT_DIR, "sts2_auto", "data")
ANCIENT_RANKER_SCHEMA_VERSION = "1.0.0"

CHARACTER_VOCAB = (
    "IRONCLAD",
    "SILENT",
    "DEFECT",
    "REGENT",
    "NECROBINDER",
    "FOOL",
)
ANCIENT_VOCAB = (
    "NEOW",
    "TEZCATARA",
    "OROBAS",
    "PAEL",
    "NONUPEIPE",
    "TANX",
    "VAKUU",
    "DARV",
)
# 6 char_oh + 8 ancient_oh + 7 scalars (act, floor, asc, deck_log, relic_log, hp_pct, gold_log) = 21
CTX_DIM = len(CHARACTER_VOCAB) + len(ANCIENT_VOCAB) + 7

_INV_SQRT_2 = 1.0 / math.sqrt(2.0)
_CACHE: Dict[str, Optional["AncientRankerModel"]] = {}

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


def _linear_vec(x: Sequence[float], w: Sequence[Sequence[float]], b: Sequence[float]) -> List[float]:
    return [_dot(wr, x) + bv for wr, bv in zip(w, b)]


def _layernorm_vec(x: Sequence[float], w: Sequence[float], b: Sequence[float], eps: float = 1e-5) -> List[float]:
    n = len(x)
    mean = sum(x) / n
    var = sum((v - mean) * (v - mean) for v in x) / n
    inv_std = 1.0 / math.sqrt(var + eps)
    return [((v - mean) * inv_std) * wr + bv for v, wr, bv in zip(x, w, b)]


def norm_id(raw: Any, prefix: str = "") -> str:
    s = str(raw or "").strip().upper().replace(" ", "_").replace("-", "_")
    if prefix and s.startswith(prefix):
        s = s[len(prefix):]
    if s.endswith("+"):
        s = s[:-1]
    return s


def match_ancient_key(event_id: Any, act: int = 1) -> str:
    eu = norm_id(event_id, "EVENT.")
    for ak in ANCIENT_VOCAB:
        if ak in eu:
            return ak
    return "NEOW" if int(act or 1) == 1 else "UNKNOWN"


def compute_schema_hash() -> str:
    payload = json.dumps(
        {
            "version": ANCIENT_RANKER_SCHEMA_VERSION,
            "chars": list(CHARACTER_VOCAB),
            "ancients": list(ANCIENT_VOCAB),
            "ctx_dim": CTX_DIM,
        },
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def encode_ctx(
    *,
    character: str,
    ancient_id: str,
    act: int,
    floor: int,
    ascension: int,
    deck_size: int,
    relic_count: int,
    hp: int,
    max_hp: int,
    gold: int,
) -> List[float]:
    ch_u = norm_id(character, "CHARACTER.")
    ak = match_ancient_key(ancient_id, act=act)
    ch_oh = [1.0 if ch_u == c else 0.0 for c in CHARACTER_VOCAB]
    an_oh = [1.0 if ak == a else 0.0 for a in ANCIENT_VOCAB]
    safe_mhp = max(1, int(max_hp or 70))
    hp_pct = max(0.0, min(1.2, float(hp or 0) / float(safe_mhp)))
    return ch_oh + an_oh + [
        round(float(max(1, act)) / 3.0, 4),
        round(float(max(0, floor)) / 48.0, 4),
        round(float(max(0, ascension)) / 10.0, 4),
        round(math.log1p(float(max(0, deck_size))) / 4.0, 4),
        round(math.log1p(float(max(0, relic_count))) / 3.0, 4),
        round(hp_pct, 4),
        round(math.log1p(float(max(0, gold))) / 7.0, 4),
    ]


class AncientRankerModel:
    """Pure-Python inference wrapper matching `scripts/colab_train_ancient_ranker.py`."""

    def __init__(self, bundle: Dict[str, Any]):
        self.bundle = bundle
        self.build_id = str(bundle.get("build_id") or "")
        cfg = bundle["config"]
        self.d_emb = int(cfg["d_emb"])
        self.d_hid = int(cfg["d_hid"])
        self.card_vocab: Dict[str, int] = {str(k): int(v) for k, v in bundle["card_vocab"].items()}
        self.relic_vocab: Dict[str, int] = {str(k): int(v) for k, v in bundle["relic_vocab"].items()}
        self.weights: Dict[str, Any] = bundle["weights"]

    def score_options(
        self,
        *,
        candidate_relics: Sequence[str],
        deck: Sequence[Dict[str, Any]],
        relics: Optional[Sequence[Any]] = None,
        character: str = "IRONCLAD",
        ancient_id: str = "NEOW",
        act: int = 1,
        floor: int = 1,
        ascension: int = 10,
        hp: int = 70,
        max_hp: int = 70,
        gold: int = 99,
    ) -> Dict[str, Any]:
        if not candidate_relics:
            return {"available": False}
        ch_u = norm_id(character, "CHARACTER.")
        if ch_u not in CHARACTER_VOCAB:
            return {"available": False}

        w = self.weights
        d_vecs: List[List[float]] = []
        for c in deck:
            if not isinstance(c, dict):
                continue
            cid = norm_id(c.get("id") or c.get("card_id"), "CARD.")
            if cid:
                d_vecs.append(w["card_emb.weight"][self.card_vocab.get(cid, 0)])
        if d_vecs:
            inv_d = 1.0 / float(len(d_vecs))
            d_mean = [sum(v[j] for v in d_vecs) * inv_d for j in range(self.d_emb)]
        else:
            d_mean = [0.0] * self.d_emb

        r_vecs: List[List[float]] = []
        for rl in (relics or []):
            rid = norm_id(rl.get("id") if isinstance(rl, dict) else rl, "RELIC.")
            if rid:
                r_vecs.append(w["relic_emb.weight"][self.relic_vocab.get(rid, 0)])
        if r_vecs:
            inv_r = 1.0 / float(len(r_vecs))
            r_mean = [sum(v[j] for v in r_vecs) * inv_r for j in range(self.d_emb)]
        else:
            r_mean = [0.0] * self.d_emb

        ctx = encode_ctx(
            character=ch_u, ancient_id=ancient_id, act=act, floor=floor,
            ascension=ascension, deck_size=len(deck), relic_count=len(relics or []),
            hp=hp, max_hp=max_hp, gold=gold,
        )
        s_in = d_mean + r_mean + ctx
        s_h = _layernorm_vec(
            [_gelu(v) for v in _linear_vec(s_in, w["state_fc.weight"], w["state_fc.bias"])],
            w["state_ln.weight"], w["state_ln.bias"],
        )

        logits: List[float] = []
        known_mask: List[bool] = []
        for rname in candidate_relics:
            rid = norm_id(rname, "RELIC.")
            ridx = self.relic_vocab.get(rid, 0)
            known_mask.append(ridx > 0)
            re = w["relic_emb.weight"][ridx]
            rh = _layernorm_vec(
                [_gelu(v) for v in _linear_vec(re, w["cand_proj.weight"], w["cand_proj.bias"])],
                w["cand_proj_ln.weight"], w["cand_proj_ln.bias"],
            )
            fin = rh + s_h + [a * b for a, b in zip(rh, s_h)]
            z = _layernorm_vec(
                [_gelu(v) for v in _linear_vec(fin, w["cand_fc.weight"], w["cand_fc.bias"])],
                w["cand_ln.weight"], w["cand_ln.bias"],
            )
            logits.append(_linear_vec(z, w["cand_out.weight"], w["cand_out.bias"])[0])

        mx = max(logits)
        exps = [math.exp(v - mx) for v in logits]
        denom = sum(exps) or 1.0
        probs = [e / denom for e in exps]
        return {
            "available": True,
            "logits": logits,
            "probs": probs,
            "known_mask": known_mask,
        }


def clear_ancient_ranker_cache() -> None:
    _CACHE.clear()


def load_ancient_ranker(build_id: str = "v0.115.0") -> Optional[AncientRankerModel]:
    bid = str(build_id or "v0.115.0").strip()
    if bid in _CACHE:
        return _CACHE[bid]
    path = os.path.join(DATA_DIR, f"ancient_ranker_{bid}.json")
    if not os.path.isfile(path):
        _CACHE[bid] = None
        return None
    try:
        with open(path, "r", encoding="utf-8") as fp:
            bundle = json.load(fp)
        if bundle.get("schema_hash") != compute_schema_hash():
            _CACHE[bid] = None
            return None
        model = AncientRankerModel(bundle)
        _CACHE[bid] = model
        return model
    except Exception:
        _CACHE[bid] = None
        return None


def is_ancient_ranker_enabled() -> bool:
    env_v = os.environ.get("STS2_ANCIENT_RANKER_ENABLED")
    if env_v is not None and env_v.strip() != "":
        return env_v.strip().lower() in ("1", "true", "yes", "on")
    try:
        from .. import adaptive
        if adaptive.is_test_isolation_active(adaptive.STRATEGY_PARAMS_PATH):
            return False
        return bool(adaptive.get_macro_param("ancient_ranker_enabled", False))
    except Exception:
        return False


def get_ancient_ranker_alpha(default: float = 20.0) -> float:
    env_v = os.environ.get("STS2_ANCIENT_RANKER_ALPHA")
    if env_v is not None and env_v.strip() != "":
        try:
            return float(env_v.strip())
        except ValueError:
            pass
    try:
        from .. import adaptive
        if adaptive.is_test_isolation_active(adaptive.STRATEGY_PARAMS_PATH):
            return default
        return float(adaptive.get_macro_param("ancient_ranker_alpha", default))
    except Exception:
        return default

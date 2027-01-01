"""Pure-stdlib Set-Attention pairwise two-head CRN reranker (`crn_pairwise_set_attn_v1`..`v4`).

Zero required third-party runtime dependencies (uses C-accelerated `math.sumprod` on Python 3.12+
and optional `numpy` BLAS acceleration when installed).
Encodes the full order-blind observable combat state into typed tokens:
  - `[CTX]`: global run/combat context + explicit player power scalars + learned power bag
  - `HAND`: one token per card instance (57-dim STS2 mechanism vector + 14 live hand features)
  - `DRAW` / `DISC` / `EXH`: losslessly grouped multiset tokens (57-dim mech + 3 multiset features;
    strictly order-blind so hidden draw order can never leak)
  - `RELIC`: one token per relic (57-dim mech + 6 live counter/flag features)
  - `ORB`: grouped by orb type (5-dim type one-hot + 3 count/value features)
  - `ENEMY`: one token per alive enemy (30-dim HP/intent/power features + learned power bag)

Runs a shared Pre-LN Self-Attention Transformer encoder ONCE per decision state `s`, then
evaluates every Beam candidate `c_k` by plucking its contextual post-attention hand token
`h_card_k`, target enemy token `h_tgt_k`, interaction `h_card_k * h_tgt_k`, global `h_ctx`,
and live action vector `a_k`, producing strictly antisymmetric, transitive pairwise deltas:
  - `ΔP_win(c_k - c_0) = u_win(c_k) - u_win(c_0)`
  - `Δhp_loss(c_k - c_0) = u_hp(c_k) - u_hp(c_0)`
with optional learned card embeddings and optional symmetric card-level TE residual.

Works identically on offline `obs_state` (from `scripts/fork_exit.py`) and live `combat_state`
(from `combat_engine.py`) to guarantee zero train/serve skew.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import synergy_head as sh

SCHEMA_NAME = "crn_pairwise_set_attn_v1"
SCHEMA_VERSION = "1.0.0"
SCHEMA_NAME_V2 = "crn_pairwise_set_attn_v2"
SCHEMA_VERSION_V2 = "2.0.0"
SCHEMA_NAME_V3 = "crn_pairwise_set_attn_v3"
SCHEMA_VERSION_V3 = "3.0.0"
SCHEMA_NAME_V4 = "crn_pairwise_set_attn_v4"
SCHEMA_VERSION_V4 = "4.0.0"
SCHEMA_NAME_V5 = "crn_pairwise_set_attn_v5"
SCHEMA_VERSION_V5 = "5.0.0"

# STS2 v0.115.0 native EOT hazard Status/Curse card IDs (aligned with combat_engine._EOT_HAZARD_EXACT_IDS)
EOT_HAZARD_IDS = frozenset({
    "BURN", "DECAY", "INFECTION", "WITHER", "TOXIC", "BECKON", "REGRET",
    "DISINTEGRATION", "BAD_LUCK", "DEBT", "POOR_SLEEP", "GUILTY", "MIND_ROT",
})

CHAR_VOCAB: Tuple[str, ...] = (
    "IRONCLAD",
    "SILENT",
    "DEFECT",
    "REGENT",
    "NECROBINDER",
    "FOOL",
)
ORB_VOCAB: Tuple[str, ...] = ("Dark", "Frost", "Glass", "Lightning", "Plasma")
ZONE_NAMES: Tuple[str, ...] = ("CTX", "HAND", "DRAW", "DISC", "EXH", "RELIC", "ORB", "ENEMY")
ZONE_CTX, ZONE_HAND, ZONE_DRAW, ZONE_DISC, ZONE_EXH, ZONE_RELIC, ZONE_ORB, ZONE_ENEMY = range(8)

# Core player powers exposed explicitly in CTX (in addition to the learned power bag).
CTX_POWER_IDS: Tuple[str, ...] = (
    "STRENGTH", "DEXTERITY", "FOCUS", "PLATING", "THORNS",
    "WEAK", "VULNERABLE", "FRAIL", "INTANGIBLE", "BLUR",
    "AFTERIMAGE", "NOXIOUS_FUMES", "ENVENOM",
    "BLOCK_NEXT_TURN", "ENERGY_NEXT_TURN", "DRAW_CARDS_NEXT_TURN",
)

# STS2 v0.115.0 native FOOL card-level tags (12 binary + 2 GAIN_AIM/GAIN_STRETCH magnitudes = 14)
FOOL_CARD_MECH_TAGS: Tuple[str, ...] = (
    "arrow", "shoot", "aim", "stretch", "impale", "dislodge",
    "melody", "cho", "wah", "ki", "sadness", "joy",
)
FOOL_CARD_MECH_DIM = len(FOOL_CARD_MECH_TAGS) + 2  # 14

CTX_DIM = 56
HAND_DIM = 57 + 14    # 71
PILE_DIM = 57 + 3     # 60
RELIC_DIM = 57 + 6    # 63
ORB_DIM = 8
ENEMY_DIM = 30
ACT_DIM = 22

CTX_DIM_V2 = CTX_DIM + 6                  # 62: +AIM, STRETCH, total_arrows, mel_wah, mel_cho, mel_ki
HAND_DIM_V2 = HAND_DIM + FOOL_CARD_MECH_DIM  # 85
PILE_DIM_V2 = PILE_DIM + FOOL_CARD_MECH_DIM  # 74
ENEMY_DIM_V2 = ENEMY_DIM + 1              # 31: +IMPALED

CTX_DIM_V3 = CTX_DIM_V2 + 32              # 94: +11 discrete thresholds/sly, +9 frost/osty/doom/poison/multi-hit, +12 draw/reshuffle hypergeom
ENEMY_DIM_V3 = ENEMY_DIM_V2 + 14          # 45: +5 multi-hit/excess, +7 discrete status thresholds, +2 lethal/doom_gap
ACT_DIM_V3 = ACT_DIM + 16                 # 38: +1 same_card_diff_tgt, +8 kill/target status, +7 card mech flags

# Schema v4: live star_cost / star_affordable / both_affordable / hit_count / CONQUEROR / SOVEREIGN_BLADE
CTX_DIM_V4 = CTX_DIM_V3 + 4               # 98: +has_conqueror_enemy, max_conqueror_amt, has_sb_in_hand, sb_live_dmg
HAND_DIM_V4 = HAND_DIM_V2 + 7             # 92: +star_cost_norm/has/x, star_affordable, both_affordable, hit_count_norm, is_sb
PILE_DIM_V4 = PILE_DIM_V2 + 3             # 77: +star_cost_norm/has/x
ENEMY_DIM_V4 = ENEMY_DIM_V3 + 2           # 47: +conqueror_active, conqueror_amt
ACT_DIM_V4 = ACT_DIM_V3 + 4               # 42: +cand_star_cost_norm, cand_hit_count_norm, cand_sb_x_conq, cand_is_conq

# Schema v5: explicit EndTurn action support (`is_end_turn`, `rem_energy_norm`)
ACT_DIM_V5 = ACT_DIM_V4 + 2               # 44: +is_end_turn, rem_energy_norm

_INV_SQRT_2 = 1.0 / math.sqrt(2.0)
_dot = math.sumprod if hasattr(math, "sumprod") else (lambda a, b: sum(x * y for x, y in zip(a, b)))

try:
    import numpy as _np  # Optional accelerator (zero hard runtime dependency)
except Exception:  # pragma: no cover
    _np = None

_REL_MECH_CACHE: Dict[str, Dict[str, Tuple[float, ...]]] = {}
_FOOL_MECH_CACHE: Dict[str, Dict[str, Tuple[float, ...]]] = {}
_ZERO_FOOL_MECH: Tuple[float, ...] = (0.0,) * FOOL_CARD_MECH_DIM

_RE_FOOL_CHO = re.compile(r'["\u201c\u201d\s]cho["\u201c\u201d\s.,!]|^cho\b')
_RE_FOOL_WAH = re.compile(r'["\u201c\u201d\s]wah["\u201c\u201d\s.,!]|^wah\b')
_RE_FOOL_KI = re.compile(r'["\u201c\u201d\s]ki["\u201c\u201d\s.,!]|^ki\b')
_RE_FOOL_AIM = re.compile(r'\baim\b')


def schema_dims(schema_ver: int = 1) -> Dict[str, int]:
    ver = int(schema_ver)
    if ver >= 5:
        return {
            "ctx": CTX_DIM_V4,
            "hand": HAND_DIM_V4,
            "pile": PILE_DIM_V4,
            "relic": RELIC_DIM,
            "orb": ORB_DIM,
            "enemy": ENEMY_DIM_V4,
            "act": ACT_DIM_V5,
        }
    if ver == 4:
        return {
            "ctx": CTX_DIM_V4,
            "hand": HAND_DIM_V4,
            "pile": PILE_DIM_V4,
            "relic": RELIC_DIM,
            "orb": ORB_DIM,
            "enemy": ENEMY_DIM_V4,
            "act": ACT_DIM_V4,
        }
    if ver == 3:
        return {
            "ctx": CTX_DIM_V3,
            "hand": HAND_DIM_V2,
            "pile": PILE_DIM_V2,
            "relic": RELIC_DIM,
            "orb": ORB_DIM,
            "enemy": ENEMY_DIM_V3,
            "act": ACT_DIM_V3,
        }
    if ver == 2:
        return {
            "ctx": CTX_DIM_V2,
            "hand": HAND_DIM_V2,
            "pile": PILE_DIM_V2,
            "relic": RELIC_DIM,
            "orb": ORB_DIM,
            "enemy": ENEMY_DIM_V2,
            "act": ACT_DIM,
        }
    return {
        "ctx": CTX_DIM,
        "hand": HAND_DIM,
        "pile": PILE_DIM,
        "relic": RELIC_DIM,
        "orb": ORB_DIM,
        "enemy": ENEMY_DIM,
        "act": ACT_DIM,
    }


def compute_schema_hash(schema_ver: int = 1) -> str:
    ver = int(schema_ver)
    if ver == 5:
        sname, sver = SCHEMA_NAME_V5, SCHEMA_VERSION_V5
    elif ver == 4:
        sname, sver = SCHEMA_NAME_V4, SCHEMA_VERSION_V4
    elif ver == 3:
        sname, sver = SCHEMA_NAME_V3, SCHEMA_VERSION_V3
    elif ver == 2:
        sname, sver = SCHEMA_NAME_V2, SCHEMA_VERSION_V2
    else:
        sname, sver = SCHEMA_NAME, SCHEMA_VERSION
    body: Dict[str, Any] = {
        "schema": sname,
        "version": sver,
        "chars": list(CHAR_VOCAB),
        "orbs": list(ORB_VOCAB),
        "zones": list(ZONE_NAMES),
        "ctx_powers": list(CTX_POWER_IDS),
        "dims": schema_dims(ver),
    }
    if ver >= 2:
        body["fool_card_mech_tags"] = list(FOOL_CARD_MECH_TAGS)
    if ver >= 3:
        body["eot_hazard_ids"] = sorted(EOT_HAZARD_IDS)
    if ver >= 4:
        body["v4_features"] = ["star_cost", "star_affordable", "both_affordable", "hit_count", "conqueror", "sovereign_blade"]
    if ver >= 5:
        body["v5_features"] = ["is_end_turn", "rem_energy_norm"]
    payload = json.dumps(body, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _hypergeom_at_least_one(total: int, hits: int, draws: int) -> float:
    """Exact probability of drawing >=1 matching card in `draws` without replacement."""
    if total <= 0 or hits <= 0 or draws <= 0:
        return 0.0
    if hits >= total or draws > total - hits:
        return 1.0
    p_none = 1.0
    miss = total - hits
    for i in range(draws):
        p_none *= float(miss - i) / float(total - i)
    return max(0.0, min(1.0, 1.0 - p_none))


def _pile_draw5_prob(n_draw: int, m_draw: int, n_disc: int, m_disc: int, k: int = 5) -> float:
    """Exact order-blind probability of seeing >=1 matching card in the next `k` draws across reshuffle."""
    if k <= 0:
        return 0.0
    if k <= n_draw:
        return _hypergeom_at_least_one(n_draw, m_draw, k)
    if m_draw > 0:
        return 1.0
    rem = min(k - n_draw, n_disc)
    return _hypergeom_at_least_one(n_disc, m_disc, rem)


def _get_fool_card_mech_vec(cid: str, is_upg: bool, build_id: str) -> Tuple[float, ...]:
    """Return 14-dim STS2-native FOOL card mechanism vector (cached per build_id)."""
    if not cid:
        return _ZERO_FOOL_MECH
    tbl_cache = _FOOL_MECH_CACHE.get(build_id)
    if tbl_cache is None:
        tbl_cache = {}
        ftbl = sh._get_mech_table_for_char("fool", build_id) or {}
        cards_map = ftbl.get("cards") or {}
        for key, ent in cards_map.items():
            if not isinstance(ent, dict) or "::" not in key:
                continue
            meta = ent.get("meta") or {}
            if str(meta.get("pool") or "").upper() != "FOOL_CARD_POOL":
                continue
            k_cid, k_var = key.split("::", 1)
            k_cid_n = _norm_id(k_cid)
            gain_aim = 0.0
            gain_stretch = 0.0
            for m in (ent.get("mechanisms") or ()):
                if not isinstance(m, dict):
                    continue
                for ef in (m.get("effects") or ()):
                    if not isinstance(ef, dict):
                        continue
                    act_n = str(ef.get("action") or "").upper()
                    amt = max(0.0, float(ef.get("amount") or 0.0))
                    if act_n == "GAIN_AIM":
                        gain_aim = max(gain_aim, amt)
                    elif act_n == "GAIN_STRETCH":
                        gain_stretch = max(gain_stretch, amt)
            txt = str((ent.get("fallback") or {}).get("raw_text") or "").lower()
            padded = f" {txt} "
            vec = (
                1.0 if ("arrow" in txt or "ARROW" in k_cid_n) else 0.0,
                1.0 if ("shoot" in txt or "SHOT" in k_cid_n) else 0.0,
                1.0 if (bool(_RE_FOOL_AIM.search(txt)) or gain_aim > 0.0) else 0.0,
                1.0 if ("stretch" in txt or gain_stretch > 0.0) else 0.0,
                1.0 if "impale" in txt else 0.0,
                1.0 if "dislodge" in txt else 0.0,
                1.0 if ("melody" in txt or "melodies" in txt) else 0.0,
                1.0 if (bool(_RE_FOOL_CHO.search(padded)) or k_cid_n.startswith("CHO_") or "_CHO" in k_cid_n) else 0.0,
                1.0 if (bool(_RE_FOOL_WAH.search(padded)) or k_cid_n.startswith("WAH_") or "_WAH" in k_cid_n) else 0.0,
                1.0 if (bool(_RE_FOOL_KI.search(padded)) or k_cid_n.startswith("KI_") or "_KI" in k_cid_n) else 0.0,
                1.0 if "sadness" in txt else 0.0,
                1.0 if "joy" in txt else 0.0,
                math.log1p(gain_aim) / 3.0 if gain_aim > 0.0 else 0.0,
                math.log1p(gain_stretch) / 3.0 if gain_stretch > 0.0 else 0.0,
            )
            tbl_cache[f"{k_cid_n}::{1 if k_var == 'upgraded' else 0}"] = vec
        _FOOL_MECH_CACHE[build_id] = tbl_cache
    got = tbl_cache.get(f"{cid}::{1 if is_upg else 0}")
    if got is not None:
        return got
    return tbl_cache.get(f"{cid}::0", _ZERO_FOOL_MECH)


def _norm_id(raw: Any) -> str:
    s = str(raw or "").strip().upper()
    for pfx in ("CARD.", "RELIC.", "POWER.", "MONSTER.", "POTION."):
        if s.startswith(pfx):
            s = s[len(pfx):]
    return s


def _norm_power_id(raw: Any) -> str:
    s = _norm_id(raw)
    return s[:-6] if s.endswith("_POWER") else s


def _parse_cost_num(raw_cost: Any) -> Tuple[float, float, float]:
    """Returns `(cost_norm_div4, is_zero, is_x)`."""
    if isinstance(raw_cost, (int, float)):
        cv = max(0.0, float(raw_cost))
        return min(cv, 6.0) / 4.0, (1.0 if cv == 0.0 else 0.0), 0.0
    s = str(raw_cost or "").strip().upper()
    if s == "X":
        return 0.25, 0.0, 1.0
    if s.lstrip("-").isdigit():
        cv = max(0.0, float(int(s)))
        return min(cv, 6.0) / 4.0, (1.0 if cv == 0.0 else 0.0), 0.0
    return 0.25, 0.0, 0.0


def _parse_star_cost_num(card: Optional[Dict[str, Any]]) -> Tuple[float, float, float, float]:
    """Returns `(star_cost_norm_div4, has_star_cost, is_x, numeric_star_cost)`."""
    if not isinstance(card, dict):
        return 0.0, 0.0, 0.0, 0.0
    raw = card.get("star_cost")
    if raw is None or raw == "":
        raw = card.get("current_star_cost")
    if raw is None or raw == "":
        return 0.0, 0.0, 0.0, 0.0
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        sv = float(raw)
        if sv < 0.0:
            return 0.0, 0.0, 0.0, 0.0
        return min(sv, 6.0) / 4.0, 1.0, 0.0, sv
    s = str(raw).strip().upper()
    if s == "X":
        return 0.25, 1.0, 1.0, 0.0
    if s.lstrip("-").isdigit():
        sv = float(int(s))
        if sv < 0.0:
            return 0.0, 0.0, 0.0, 0.0
        return min(sv, 6.0) / 4.0, 1.0, 0.0, sv
    return 0.0, 0.0, 0.0, 0.0


_RE_DYN_HITS = re.compile(r"\(hits\s+(\d+)\s+times?\)")
_RE_TIMES_HITS = re.compile(r"\b(\d+)\s+times\b")


def _parse_card_hit_count(card: Optional[Dict[str, Any]]) -> float:
    """Resolve explicit (live/offline) or attack-scoped description card hit count."""
    if not isinstance(card, dict):
        return 0.0
    stats = card.get("stats") if isinstance(card.get("stats"), dict) else {}
    ctype = str(card.get("type") or card.get("card_type") or "").strip().lower()
    is_atk = ctype == "attack"
    # Offline r28/headless obs_state exports `stats.calculatedhits`, `stats.hitcount`,
    # and `damage_by_target[*].repeat` (no `hits` or `description` keys).
    for key in ("calculatedhits", "hitcount", "hits"):
        for src in (stats, card):
            raw_h = src.get(key)
            if isinstance(raw_h, (int, float)) and not isinstance(raw_h, bool) and raw_h >= 0:
                return float(raw_h)
    dbt = card.get("damage_by_target")
    if isinstance(dbt, list) and dbt:
        for key in ("hits", "repeat"):
            vals = [
                max(0.0, float(row[key]))
                for row in dbt
                if isinstance(row, dict)
                and isinstance(row.get(key), (int, float))
                and not isinstance(row.get(key), bool)
                and row[key] >= 0
            ]
            if vals:
                return max(vals)
    if is_atk:
        raw_vh = stats.get("violencehits")
        if isinstance(raw_vh, (int, float)) and not isinstance(raw_vh, bool) and raw_vh >= 0:
            return float(raw_vh)
    has_stat_dmg = (stats.get("calculateddamage") is not None) or (stats.get("damage") is not None)
    if is_atk and has_stat_dmg:
        raw_rep = stats.get("repeat")
        if isinstance(raw_rep, (int, float)) and not isinstance(raw_rep, bool) and raw_rep >= 1:
            return float(raw_rep)
    desc = _RE_RICH_TAG.sub(" ", str(card.get("description") or "")).lower()
    if desc:
        has_dmg_ctx = is_atk or ("damage" in desc)
        m_dyn = _RE_DYN_HITS.search(desc)
        if m_dyn and has_dmg_ctx:
            return max(0.0, float(int(m_dyn.group(1))))
        if has_dmg_ctx:
            if "twice" in desc and "evoke" not in desc and "lightning" not in desc:
                return 2.0
            if "thrice" in desc or "three times" in desc:
                return 3.0
            m_d = _RE_CARD_DESC_DMG.search(desc)
            if m_d and m_d.group(2):
                return max(1.0, float(int(m_d.group(2))))
            desc_no_aim = re.sub(r"aim\s+affects\s+this\s+card\s+\d+\s+times?", "", desc)
            m_t = _RE_TIMES_HITS.search(desc_no_aim)
            if m_t and "evoke" not in desc:
                return max(1.0, float(int(m_t.group(1))))
            if m_d:
                return 1.0
    if has_stat_dmg or (isinstance(dbt, list) and dbt):
        return 1.0
    return 0.0


def _powers_to_dict(raw_powers: Any) -> Dict[str, float]:
    out: Dict[str, float] = {}
    if isinstance(raw_powers, dict):
        for k, v in raw_powers.items():
            pid = _norm_power_id(k)
            if pid:
                try:
                    out[pid] = float(v)
                except (TypeError, ValueError):
                    pass
        return out
    for pw in (raw_powers or ()):
        if not isinstance(pw, dict):
            continue
        pid = _norm_power_id(pw.get("id") or pw.get("raw_id") or pw.get("name"))
        if pid:
            try:
                out[pid] = out.get(pid, 0.0) + float(pw.get("amount") or 0.0)
            except (TypeError, ValueError):
                pass
    return out


def _powers_to_pairs(raw_powers: Any, vocab: Dict[str, int]) -> List[Tuple[int, float]]:
    pmap = _powers_to_dict(raw_powers)
    pairs: List[Tuple[int, float]] = []
    for pid, amt in pmap.items():
        if amt == 0.0:
            continue
        idx = vocab.get(pid)
        if idx is None:
            continue
        mag = math.log1p(abs(amt)) / 3.0
        pairs.append((idx, mag if amt > 0.0 else -mag))
    return pairs


_CHAR_ID_SET = frozenset(CHAR_VOCAB)
_RE_INTENT_X = re.compile(r"^(\d+)\s*[xX×]\s*(\d+)")
_RE_INTENT_NUM = re.compile(r"^(\d+)\b")
_RE_INTENT_DESC_DMG = re.compile(r"\b(\d+)\s+damage\b(?:\s+[^.]{0,24}?\b(\d+)\s+times\b)?")
_RE_CARD_DESC_DMG = re.compile(r"\bdeal\s+(\d+)\s+damage\b(?:\s+[^.]{0,36}?\b(\d+)\s+times\b)?")
_RE_CARD_DESC_BLK = re.compile(r"\bgain\s+(\d+)\s+block\b")
_RE_RICH_TAG = re.compile(r"\[[^\]]+\]")


def canonicalize_character_id(raw: Any) -> str:
    s = _norm_id(raw)
    if s.startswith("CHARACTER."):
        s = s[10:]
    if s in _CHAR_ID_SET:
        return s
    if s.startswith("THE ") and s[4:].strip() in _CHAR_ID_SET:
        return s[4:].strip()
    if s.startswith("THE_") and s[4:].strip() in _CHAR_ID_SET:
        return s[4:].strip()
    return s


def parse_attack_intent_fallback(label: Any, description: Any = "") -> Tuple[float, float, float]:
    """Parse live STS2_MCP attack intent `(total_dmg, single_hit_dmg, hits)` without fabricating values."""
    lbl = str(label or "").strip()
    if lbl:
        m_x = _RE_INTENT_X.match(lbl)
        if m_x:
            base = float(max(0, int(m_x.group(1))))
            hits = float(max(1, int(m_x.group(2))))
            return base * hits, base, hits
        m_n = _RE_INTENT_NUM.match(lbl)
        if m_n:
            val = float(max(0, int(m_n.group(1))))
            return val, val, 1.0
    desc = _RE_RICH_TAG.sub(" ", str(description or "")).lower()
    if desc:
        m_d = _RE_INTENT_DESC_DMG.search(desc)
        if m_d:
            base = float(max(0, int(m_d.group(1))))
            if m_d.group(2):
                hits = float(max(1, int(m_d.group(2))))
            elif "twice" in desc:
                hits = 2.0
            elif "thrice" in desc or "three times" in desc:
                hits = 3.0
            else:
                hits = 1.0
            return base * hits, base, hits
    return 0.0, 0.0, 1.0


def parse_card_desc_dmg_blk(card: Optional[Dict[str, Any]]) -> Tuple[Optional[float], Optional[float]]:
    """Fallback live damage/block parser for STS2_MCP hand cards that omit `stats` / `damage_by_target`."""
    if not isinstance(card, dict):
        return None, None
    desc = _RE_RICH_TAG.sub(" ", str(card.get("description") or "")).lower()
    if not desc:
        return None, None
    dmg: Optional[float] = None
    blk: Optional[float] = None
    m_d = _RE_CARD_DESC_DMG.search(desc)
    if m_d:
        base = float(max(0, int(m_d.group(1))))
        if m_d.group(2):
            mult = float(max(1, int(m_d.group(2))))
        elif "twice" in desc and "evoke" not in desc and "lightning" not in desc:
            mult = 2.0
        elif "thrice" in desc or "three times" in desc:
            mult = 3.0
        else:
            mult = 1.0
        dmg = base * mult
    m_b = _RE_CARD_DESC_BLK.search(desc)
    if m_b:
        blk = float(max(0, int(m_b.group(1))))
    return dmg, blk


def _enemy_intent_features(enemy: Dict[str, Any]) -> Tuple[float, float, float, List[float]]:
    atk_dmg = 0.0
    atk_hits = 0.0
    max_single = 0.0
    flags = [0.0] * 9  # atk, def, buff, debuff, debuff_strong, status_card, sleep, stun, heal
    for it in (enemy.get("intents") or ()):
        if not isinstance(it, dict):
            continue
        tp = str(it.get("type") or "").lower()
        if "attack" in tp:
            flags[0] = 1.0
            if it.get("damage") is None and it.get("total_damage") is None:
                d_tot, d_single, h = parse_attack_intent_fallback(it.get("label"), it.get("description"))
            else:
                h = float(max(1, int(it.get("hits") or 1)))
                if it.get("damage") is not None:
                    d_single = float(max(0, int(it.get("damage") or 0)))
                    d_tot = float(max(0, int(it["total_damage"]))) if it.get("total_damage") is not None else d_single * h
                else:
                    d_tot = float(max(0, int(it.get("total_damage") or 0)))
                    d_single = d_tot / max(1.0, h)
            atk_dmg += d_tot
            atk_hits += h
            if d_single > max_single:
                max_single = d_single
        elif "defend" in tp:
            flags[1] = 1.0
        elif "buff" in tp and "debuff" not in tp:
            flags[2] = 1.0
        elif "debuffstrong" in tp or "strongdebuff" in tp:
            flags[4] = 1.0
        elif "debuff" in tp:
            flags[3] = 1.0
        elif "statuscard" in tp or "carddebuff" in tp:
            flags[5] = 1.0
        elif "sleep" in tp:
            flags[6] = 1.0
        elif "stun" in tp:
            flags[7] = 1.0
        elif "heal" in tp:
            flags[8] = 1.0
    return atk_dmg, atk_hits, max_single, flags


def _card_live_dmg_range_blk(card: Optional[Dict[str, Any]]) -> Tuple[float, float, float]:
    if not isinstance(card, dict):
        return 0.0, 0.0, 0.0
    stats = card.get("stats") if isinstance(card.get("stats"), dict) else {}
    raw_blk = stats["calculatedblock"] if stats.get("calculatedblock") is not None else stats.get("block")
    raw_dmg = stats["calculateddamage"] if stats.get("calculateddamage") is not None else stats.get("damage")
    has_stat_blk = raw_blk is not None
    has_stat_dmg = raw_dmg is not None
    blk = max(0.0, float(raw_blk)) if has_stat_blk else 0.0
    dbt = card.get("damage_by_target")
    desc_dmg: Optional[float] = None
    desc_blk: Optional[float] = None
    if (not has_stat_blk) or (not has_stat_dmg and not (isinstance(dbt, list) and dbt)):
        desc_dmg, desc_blk = parse_card_desc_dmg_blk(card)
    if (not has_stat_blk) and desc_blk is not None:
        blk = desc_blk
    if isinstance(dbt, list) and dbt:
        vals: List[float] = []
        for row in dbt:
            if not isinstance(row, dict):
                continue
            v = row.get("total_damage") if row.get("total_damage") is not None else (row.get("damage") or 0.0)
            vals.append(max(0.0, float(v)))
        if vals:
            return max(vals), min(vals), blk
    if has_stat_dmg:
        dmg = max(0.0, float(raw_dmg))
        return dmg, dmg, blk
    dmg = desc_dmg if desc_dmg is not None else 0.0
    return dmg, dmg, blk


def _card_target_dmg(card: Optional[Dict[str, Any]], target_idx: Optional[int]) -> float:
    if not isinstance(card, dict):
        return 0.0
    dbt = card.get("damage_by_target")
    if isinstance(dbt, list) and dbt:
        if target_idx is not None:
            for row in dbt:
                if isinstance(row, dict) and int(row.get("target_index", -1)) == target_idx:
                    v = row.get("total_damage") if row.get("total_damage") is not None else (row.get("damage") or 0.0)
                    return max(0.0, float(v))
        vals = [
            max(0.0, float(r.get("total_damage") if r.get("total_damage") is not None else (r.get("damage") or 0.0)))
            for r in dbt if isinstance(r, dict)
        ]
        if vals:
            return max(vals)
    stats = card.get("stats") if isinstance(card.get("stats"), dict) else {}
    raw_dmg = stats["calculateddamage"] if stats.get("calculateddamage") is not None else stats.get("damage")
    if raw_dmg is not None:
        return max(0.0, float(raw_dmg))
    desc_dmg, _ = parse_card_desc_dmg_blk(card)
    return max(0.0, float(desc_dmg)) if desc_dmg is not None else 0.0


def _resolve_card_base_cached(
    card: Dict[str, Any],
    char_l: str,
    mech_table: Optional[Dict[str, Any]],
    build_id: str,
) -> Tuple[float, ...]:
    cid = _norm_id(card.get("id") or card.get("card_id"))
    is_upg = bool(card.get("upgraded") or card.get("is_upgraded") or "+" in str(card.get("name") or ""))
    raw_enc = card.get("enchantment")
    enc_id = _norm_id(raw_enc.get("id") if isinstance(raw_enc, dict) else raw_enc)
    cache = _REL_MECH_CACHE.setdefault(f"{build_id}::{char_l}", {})
    ckey = f"C::{cid}::{1 if is_upg else 0}::{enc_id}"
    got = cache.get(ckey)
    if got is not None:
        return got
    base = sh.encode_card_base_token(card, mech_table=mech_table)
    if cid:
        cache[ckey] = base
    return base


def _resolve_relic_base_cached(
    relic: Dict[str, Any],
    char_l: str,
    mech_table: Optional[Dict[str, Any]],
    build_id: str,
) -> Tuple[float, ...]:
    rid = _norm_id(relic.get("relic_id") or relic.get("id") or relic.get("name"))
    cache = _REL_MECH_CACHE.setdefault(f"{build_id}::{char_l}", {})
    rkey = f"R::{rid}"
    got = cache.get(rkey)
    if got is not None:
        return got
    base = sh.encode_relic_base_token(relic, mech_table=mech_table)
    if rid:
        cache[rkey] = base
    return base


def _unpack_state_views(
    state: Dict[str, Any],
    *,
    character: str = "",
    room_type: str = "",
    act: int = 0,
    floor: int = 0,
    round_num: int = 0,
    energy: Optional[float] = None,
    stars: Optional[float] = None,
    hp_before: Optional[float] = None,
    max_hp: Optional[float] = None,
) -> Dict[str, Any]:
    """Normalize offline `obs_state` and live `combat_state` into one identical view dict."""
    player = state.get("player") if isinstance(state.get("player"), dict) else {}
    battle = state.get("battle") if isinstance(state.get("battle"), dict) else {}
    run = state.get("run") if isinstance(state.get("run"), dict) else {}

    hand_src = state["hand"] if "hand" in state else (player.get("hand") or ())
    draw_src = state["draw_pile"] if "draw_pile" in state else (player.get("draw_pile") or ())
    disc_src = state["discard_pile"] if "discard_pile" in state else (player.get("discard_pile") or ())
    exh_src = state["exhaust_pile"] if "exhaust_pile" in state else (player.get("exhaust_pile") or ())
    relics_src = state["relics"] if "relics" in state else (player.get("relics") or ())
    potions_src = state["potions"] if "potions" in state else (player.get("potions") or ())
    enemies_src = state["enemies"] if "enemies" in state else (battle.get("enemies") or ())

    ch = canonicalize_character_id(character)
    if ch not in _CHAR_ID_SET:
        cid_cand = canonicalize_character_id(player.get("character_id"))
        if cid_cand in _CHAR_ID_SET:
            ch = cid_cand
        else:
            cname_cand = canonicalize_character_id(player.get("character"))
            ch = cname_cand if cname_cand in _CHAR_ID_SET else (ch or cid_cand or cname_cand)
    rt = str(room_type or state.get("room_type") or battle.get("room_type") or "").strip().lower()
    act_v = int(act or state.get("act") or run.get("act") or 1)
    floor_v = int(floor or state.get("floor") or run.get("floor") or 1)
    rnd_v = int(round_num or state.get("round") or battle.get("round") or 1)
    hp_v = float(hp_before if hp_before is not None else (player.get("hp") or 0))
    mhp_v = max(1.0, float(max_hp if max_hp is not None else (player.get("max_hp") or 70)))
    blk_v = max(0.0, float(player.get("block") or 0))
    ene_v = float(energy if energy is not None else (player.get("energy") or 0))
    max_ene_v = max(1.0, float(player.get("max_energy") or 3))
    stars_v = float(stars if stars is not None else (player.get("stars") or 0))
    cards_pl = float(player.get("cards_played_this_turn") or battle.get("cards_played_this_turn") or 0)
    atks_pl = float(player.get("attacks_played_this_turn") or 0)
    orb_slots = float(player.get("orb_slots") or 0)
    arrows = float(player.get("arrows") or 0)
    total_arrows = float(player.get("total_arrows") or 0)
    melodies = float(player.get("melodies_this_turn") or 0)
    melodies_played = {str(x).strip().upper() for x in (player.get("melodies_played_this_turn") or ()) if x}
    facing = str(player.get("facing") or "").strip().lower()

    osty_alive = 0.0
    osty_hp = 0.0
    raw_osty = player.get("osty")
    if isinstance(raw_osty, dict):
        if raw_osty.get("alive"):
            osty_alive = 1.0
            osty_hp = max(0.0, float(raw_osty.get("hp") or 0))
    else:
        for pet in (player.get("pets") or ()):
            if isinstance(pet, dict) and "osty" in str(pet.get("id") or pet.get("name") or "").lower():
                if pet.get("alive"):
                    osty_alive = 1.0
                    osty_hp = max(0.0, float(pet.get("hp") or 0))
                break

    p_powers = player.get("powers") if player.get("powers") is not None else (player.get("status") or ())
    pot_cnt = sum(1 for p in (potions_src or ()) if isinstance(p, dict) and p.get("id"))
    alive_en = [
        e for e in (enemies_src or ())
        if isinstance(e, dict) and not e.get("is_dead") and int(e.get("hp") or 0) > 0
    ]

    return {
        "character": ch,
        "room_type": rt,
        "act": act_v,
        "floor": floor_v,
        "round": rnd_v,
        "hp": hp_v,
        "max_hp": mhp_v,
        "block": blk_v,
        "energy": ene_v,
        "max_energy": max_ene_v,
        "stars": stars_v,
        "cards_played": cards_pl,
        "attacks_played": atks_pl,
        "orb_slots": orb_slots,
        "orbs": [o for o in (player.get("orbs") or ()) if isinstance(o, dict)],
        "osty_alive": osty_alive,
        "osty_hp": osty_hp,
        "arrows": arrows,
        "total_arrows": total_arrows,
        "melodies": melodies,
        "melodies_played": melodies_played,
        "facing": facing,
        "player_powers": p_powers,
        "hand": [c for c in (hand_src or ()) if isinstance(c, dict)],
        "draw_pile": [c for c in (draw_src or ()) if isinstance(c, dict)],
        "discard_pile": [c for c in (disc_src or ()) if isinstance(c, dict)],
        "exhaust_pile": [c for c in (exh_src or ()) if isinstance(c, dict)],
        "relics": [r for r in (relics_src or ()) if isinstance(r, dict) and (r.get("id") or r.get("relic_id"))],
        "potions_count": float(pot_cnt),
        "enemies": alive_en,
    }


def _group_pile(
    cards: Sequence[Dict[str, Any]],
    char_l: str,
    mech_table: Optional[Dict[str, Any]],
    build_id: str,
    card_vocab: Optional[Dict[str, int]],
    *,
    schema_ver: int = 1,
) -> List[Tuple[List[float], int]]:
    """Order-blind lossless grouping of pile cards by `(card_id, upgraded, enchantment_id)`."""
    n_cards = max(1, len(cards))
    grouped: Dict[Tuple[str, bool, str], Tuple[Tuple[float, ...], float, int, Tuple[float, float, float]]] = {}
    for c in cards:
        cid = _norm_id(c.get("id") or c.get("card_id"))
        is_upg = bool(c.get("upgraded") or c.get("is_upgraded") or "+" in str(c.get("name") or ""))
        raw_enc = c.get("enchantment")
        enc_id = _norm_id(raw_enc.get("id") if isinstance(raw_enc, dict) else raw_enc)
        key = (cid, is_upg, enc_id)
        prev = grouped.get(key)
        if prev is not None:
            grouped[key] = (prev[0], prev[1], prev[2] + 1, prev[3])
        else:
            base = _resolve_card_base_cached(c, char_l, mech_table, build_id)
            _, is_z, _ = _parse_cost_num(c.get("cost"))
            sc_norm, sc_has, sc_x, _ = _parse_star_cost_num(c) if schema_ver >= 4 else (0.0, 0.0, 0.0, 0.0)
            grouped[key] = (base, is_z, 1, (sc_norm, sc_has, sc_x))
    # Sort canonically by key for 100% determinism across pile permutations
    out: List[Tuple[List[float], int]] = []
    for key in sorted(grouped.keys()):
        base, is_z, cnt, sc_triple = grouped[key]
        cid_idx = (card_vocab.get(key[0], 0) if card_vocab else 0)
        vec = list(base)
        vec.append(math.log1p(float(cnt)) / 3.0)
        vec.append(float(cnt) / float(n_cards))
        vec.append(is_z)
        if schema_ver >= 2:
            vec.extend(_get_fool_card_mech_vec(key[0], key[1], build_id))
        if schema_ver >= 4:
            vec.extend(sc_triple)
        out.append((vec, cid_idx))
    return out


def encode_decision_state(
    obs_or_combat_state: Dict[str, Any],
    candidates: Sequence[Dict[str, Any]],
    *,
    build_id: str = "v0.115.0",
    schema_ver: int = 1,
    power_vocab: Optional[Dict[str, int]] = None,
    card_vocab: Optional[Dict[str, int]] = None,
    relic_vocab: Optional[Dict[str, int]] = None,
    mech_table: Optional[Dict[str, Any]] = None,
    character: str = "",
    room_type: str = "",
    act: int = 0,
    floor: int = 0,
    round_num: int = 0,
    energy: Optional[float] = None,
    stars: Optional[float] = None,
    hp_before: Optional[float] = None,
    max_hp: Optional[float] = None,
) -> Dict[str, Any]:
    """Encode one combat decision state + K candidates into exact, order-blind numerical tensors.

    Returns a dictionary of plain Python lists suitable for both PyTorch collation and pure-stdlib
    inference, guaranteeing zero train/serve skew.
    """
    v = _unpack_state_views(
        obs_or_combat_state,
        character=character, room_type=room_type, act=act, floor=floor, round_num=round_num,
        energy=energy, stars=stars, hp_before=hp_before, max_hp=max_hp,
    )
    ch = v["character"]
    char_l = ch.lower() if ch else "silent"
    tbl = mech_table if mech_table is not None else sh._get_mech_table_for_char(char_l, build_id)
    pvocab = power_vocab or {}

    # --- Enemies ---
    en_infos: List[Dict[str, Any]] = []
    inc_dmg_tot = 0.0
    inc_hits_tot = 0.0
    alive_nm_hp = 0.0
    alive_nm_cnt = 0.0
    for e in v["enemies"]:
        atk_d, atk_h, max_s, iflags = _enemy_intent_features(e)
        pmap = _powers_to_dict(e.get("powers") or e.get("status") or ())
        is_m = bool(e.get("is_minion")) or any(
            k in ("MINION", "ILLUSION", "SUMMON") and pmap.get(k, 0.0) > 0.0 for k in ("MINION", "ILLUSION", "SUMMON")
        )
        ehp = max(0.0, float(e.get("hp") or 0))
        emhp = max(1.0, float(e.get("max_hp") or ehp or 1.0))
        inc_dmg_tot += atk_d
        inc_hits_tot += atk_h
        if not is_m:
            alive_nm_hp += ehp
            alive_nm_cnt += 1.0
        en_infos.append({
            "raw": e, "atk_d": atk_d, "atk_h": atk_h, "max_s": max_s, "iflags": iflags,
            "pmap": pmap, "is_m": is_m, "hp": ehp, "max_hp": emhp,
            "block": max(0.0, float(e.get("block") or 0)),
            "entity_id": str(e.get("entity_id") or ""),
            "index": int(e.get("index", len(en_infos))),
        })

    # --- CTX (56 dims) ---
    p_pmap = _powers_to_dict(v["player_powers"])
    hp_pct = max(0.0, min(1.5, v["hp"] / v["max_hp"]))
    ctx_vec: List[float] = [1.0 if ch == c else 0.0 for c in CHAR_VOCAB]
    ctx_vec.extend([
        1.0 if v["room_type"] == "elite" else 0.0,
        1.0 if v["room_type"] == "boss" else 0.0,
        float(v["act"]) / 3.0,
        float(v["floor"]) / 50.0,
        min(float(v["round"]), 15.0) / 10.0,
        math.log1p(float(max(0, v["round"]))) / 3.0,
        v["hp"] / 100.0,
        v["max_hp"] / 120.0,
        hp_pct,
        v["block"] / 40.0,
        v["energy"] / 5.0,
        v["max_energy"] / 5.0,
        v["stars"] / 5.0,
        v["cards_played"] / 10.0,
        v["attacks_played"] / 6.0,
        v["orb_slots"] / 6.0,
        v["osty_alive"],
        v["osty_hp"] / 30.0,
        v["arrows"] / 5.0,
        v["melodies"] / 5.0,
        float(len(v["hand"])) / 10.0,
        float(len(v["draw_pile"])) / 30.0,
        float(len(v["discard_pile"])) / 30.0,
        float(len(v["exhaust_pile"])) / 20.0,
        float(len(v["relics"])) / 20.0,
        v["potions_count"] / 4.0,
        inc_dmg_tot / 40.0,
        inc_hits_tot / 6.0,
        min(3.0, inc_dmg_tot / max(1.0, v["hp"])),
        float(len(en_infos)) / 4.0,
        alive_nm_cnt / 3.0,
        alive_nm_hp / 300.0,
        1.0 if v["facing"] == "right" else 0.0,
        1.0 if p_pmap.get("SURROUNDED", 0.0) > 0.0 else 0.0,
    ])
    for pid in CTX_POWER_IDS:
        val = p_pmap.get(pid, 0.0)
        ctx_vec.append(math.copysign(math.log1p(abs(val)) / 3.0, val) if val != 0.0 else 0.0)
    if schema_ver >= 2:
        for pid in ("AIM", "STRETCH"):
            val = p_pmap.get(pid, 0.0)
            ctx_vec.append(math.copysign(math.log1p(abs(val)) / 3.0, val) if val != 0.0 else 0.0)
        mp_set = v["melodies_played"]
        ctx_vec.extend([
            v["total_arrows"] / 5.0,
            1.0 if "WAH" in mp_set else 0.0,
            1.0 if "CHO" in mp_set else 0.0,
            1.0 if "KI" in mp_set else 0.0,
        ])
    if schema_ver >= 3:
        buf_v = p_pmap.get("BUFFER", 0.0)
        intan_v = p_pmap.get("INTANGIBLE", 0.0)
        art_v = p_pmap.get("ARTIFACT", 0.0)
        sly_cnt = sum(
            1 for c in v["hand"]
            if _resolve_card_base_cached(c, char_l, tbl, build_id)[18] > 0.0
        )
        frost_passive = sum(
            max(0.0, float(o.get("passive_val") or o.get("passive") or 0.0))
            for o in v["orbs"]
            if str(o.get("type") or o.get("id") or "").strip().capitalize() == "Frost"
        )
        inc_net = max(0.0, inc_dmg_tot - v["block"] - frost_passive)
        max_en_hits = max((info["atk_h"] for info in en_infos), default=0.0)
        doom_lethal_cnt = sum(1 for info in en_infos if info["pmap"].get("DOOM", 0.0) >= info["hp"] and info["hp"] > 0.0)
        poison_lethal_cnt = sum(1 for info in en_infos if info["pmap"].get("POISON", 0.0) >= info["hp"] and info["hp"] > 0.0)
        doom_gaps = [
            max(-1.0, min(2.0, (info["hp"] - info["pmap"].get("DOOM", 0.0)) / 50.0))
            for info in en_infos
            if info["pmap"].get("DOOM", 0.0) > 0.0
        ]
        min_doom_gap = min(doom_gaps) if doom_gaps else 2.0

        def _pile_counts(pile_cards: Sequence[Dict[str, Any]]) -> Tuple[int, int, int, int, int, int]:
            n_tot = len(pile_cards)
            n_blk = n_atk = n_drw = n_bad = n_haz = 0
            for c in pile_cards:
                b = _resolve_card_base_cached(c, char_l, tbl, build_id)
                if b[26] > 0.0:
                    n_blk += 1
                if b[2] > 0.0:
                    n_atk += 1
                if b[27] > 0.0:
                    n_drw += 1
                if b[5] > 0.0:
                    n_bad += 1
                if _norm_id(c.get("id") or c.get("card_id")) in EOT_HAZARD_IDS:
                    n_haz += 1
            return n_tot, n_blk, n_atk, n_drw, n_bad, n_haz

        dn, d_blk, d_atk, d_drw, d_bad, d_haz = _pile_counts(v["draw_pile"])
        cn, c_blk, _c_atk, _c_drw, c_bad, c_haz = _pile_counts(v["discard_pile"])
        safe_dn = float(max(1, dn))
        safe_cn = float(max(1, cn))
        ctx_vec.extend([
            # 11 discrete player threshold/Sly scalars
            1.0 if buf_v == 1.0 else 0.0,
            1.0 if buf_v >= 2.0 else 0.0,
            1.0 if intan_v == 1.0 else 0.0,
            1.0 if intan_v >= 2.0 else 0.0,
            1.0 if art_v == 1.0 else 0.0,
            1.0 if art_v >= 2.0 else 0.0,
            1.0 if p_pmap.get("WEAK", 0.0) >= 1.0 else 0.0,
            1.0 if p_pmap.get("VULNERABLE", 0.0) >= 1.0 else 0.0,
            1.0 if p_pmap.get("FRAIL", 0.0) >= 1.0 else 0.0,
            1.0 if p_pmap.get("HARDENED_SHELL", 0.0) > 0.0 else 0.0,
            min(8.0, float(sly_cnt)) / 4.0,
            # 9 Frost/Osty/multi-hit/net threat/Doom/Poison globals
            frost_passive / 20.0,
            inc_net / 40.0,
            min(3.0, inc_net / max(1.0, v["hp"])),
            1.0 if inc_net >= v["hp"] else 0.0,
            1.0 if max_en_hits >= 2.0 else 0.0,
            1.0 if (v["osty_alive"] > 0.0 and v["osty_hp"] >= inc_net and inc_net > 0.0) else 0.0,
            min(4.0, float(doom_lethal_cnt)) / 2.0,
            min(4.0, float(poison_lethal_cnt)) / 2.0,
            min_doom_gap,
            # 12 order-blind draw/reshuffle hypergeometric probability features
            1.0 if dn == 0 else 0.0,
            1.0 if dn <= 5 else 0.0,
            min(1.0, float(dn) / 5.0),
            max(0.0, float(5 - dn)) / 5.0,
            _pile_draw5_prob(dn, d_blk, cn, c_blk, 5),
            _pile_draw5_prob(dn, d_haz, cn, c_haz, 5),
            _pile_draw5_prob(dn, d_bad, cn, c_bad, 5),
            float(d_bad) / safe_dn if dn > 0 else 0.0,
            float(c_bad) / safe_cn if cn > 0 else 0.0,
            float(d_blk) / safe_dn if dn > 0 else 0.0,
            float(d_atk) / safe_dn if dn > 0 else 0.0,
            float(d_drw) / safe_dn if dn > 0 else 0.0,
        ])
        if schema_ver >= 4:
            max_conq = max((info["pmap"].get("CONQUEROR", 0.0) for info in en_infos), default=0.0)
            has_sb = 0.0
            sb_live_dmg = 0.0
            for c in v["hand"]:
                if _norm_id(c.get("id") or c.get("card_id")) == "SOVEREIGN_BLADE":
                    has_sb = 1.0
                    dmax_sb, _, _ = _card_live_dmg_range_blk(c)
                    if dmax_sb > sb_live_dmg:
                        sb_live_dmg = dmax_sb
            ctx_vec.extend([
                1.0 if max_conq > 0.0 else 0.0,
                min(5.0, max(0.0, max_conq)) / 2.0,
                has_sb,
                math.log1p(sb_live_dmg) / 4.0,
            ])
    expected_ctx_dim = schema_dims(schema_ver)["ctx"]
    assert len(ctx_vec) == expected_ctx_dim
    ctx_pow_pairs = _powers_to_pairs(v["player_powers"], pvocab)

    # Sequence layout:
    #   [0] CTX
    #   [1 .. 1+H-1] HAND (1-to-1 with hand order)
    #   [draw...] DRAW (sorted multiset)
    #   [disc...] DISC (sorted multiset)
    #   [exh...]  EXH  (sorted multiset)
    #   [rel...]  RELIC
    #   [orb...]  ORB
    #   [en...]   ENEMY
    hand_toks: List[List[float]] = []
    hand_cids: List[int] = []
    hand_pos_by_idx: Dict[int, int] = {}
    hand_card_by_idx: Dict[int, Dict[str, Any]] = {}
    seq_pos = 1

    for c in v["hand"]:
        cidx = int(c.get("index", len(hand_toks)))
        hand_pos_by_idx[cidx] = seq_pos
        hand_card_by_idx[cidx] = c
        seq_pos += 1

        cid = _norm_id(c.get("id") or c.get("card_id"))
        base = _resolve_card_base_cached(c, char_l, tbl, build_id)
        cost_norm, cost_z, cost_x = _parse_cost_num(c.get("cost"))
        static_cost_norm = base[11] * 3.0 / 4.0  # base[11] = min(cost,4)/3 (caps at 1.0)
        cost_disc = 0.0 if cost_x > 0.0 else (min(cost_norm, 1.0) - static_cost_norm)
        can_play = 1.0 if c.get("can_play", True) else 0.0
        affordable = 1.0 if (cost_x > 0.0 or (cost_norm * 4.0) <= v["energy"] + 1e-6) else 0.0
        is_aff = 1.0 if c.get("affliction") else 0.0
        dmax, dmin, blk = _card_live_dmg_range_blk(c)
        tt = str(c.get("target_type") or "").lower()
        has_props = 1.0 if c.get("props") else 0.0
        vec = list(base)
        vec.extend([
            cost_norm, cost_z, cost_x, cost_disc, can_play, affordable, is_aff,
            math.log1p(dmax) / 4.0, math.log1p(dmin) / 4.0, math.log1p(blk) / 3.5,
            1.0 if "anyenemy" in tt else 0.0,
            1.0 if ("allenemies" in tt or "all_enemies" in tt) else 0.0,
            1.0 if tt == "self" else 0.0,
            has_props,
        ])
        if schema_ver >= 2:
            is_upg = bool(c.get("upgraded") or c.get("is_upgraded") or "+" in str(c.get("name") or ""))
            vec.extend(_get_fool_card_mech_vec(cid, is_upg, build_id))
        if schema_ver >= 4:
            sc_norm, sc_has, sc_x, sc_num = _parse_star_cost_num(c)
            star_aff = 1.0 if (sc_has == 0.0 or sc_x > 0.0 or sc_num <= v["stars"] + 1e-6) else 0.0
            both_aff = 1.0 if (affordable > 0.0 and star_aff > 0.0) else 0.0
            hc_norm = min(_parse_card_hit_count(c), 10.0) / 5.0
            vec.extend([
                sc_norm, sc_has, sc_x, star_aff, both_aff, hc_norm,
                1.0 if cid == "SOVEREIGN_BLADE" else 0.0,
            ])
        hand_toks.append(vec)
        hand_cids.append(card_vocab.get(cid, 0) if card_vocab else 0)

    draw_items = _group_pile(v["draw_pile"], char_l, tbl, build_id, card_vocab, schema_ver=schema_ver)
    seq_pos += len(draw_items)
    disc_items = _group_pile(v["discard_pile"], char_l, tbl, build_id, card_vocab, schema_ver=schema_ver)
    seq_pos += len(disc_items)
    exh_items = _group_pile(v["exhaust_pile"], char_l, tbl, build_id, card_vocab, schema_ver=schema_ver)
    seq_pos += len(exh_items)

    relic_toks: List[List[float]] = []
    relic_rids: List[int] = []
    for r in v["relics"]:
        rid = _norm_id(r.get("relic_id") or r.get("id") or r.get("name"))
        base = _resolve_relic_base_cached(r, char_l, tbl, build_id)
        cnt_raw = r.get("counter")
        has_cnt = 1.0 if cnt_raw is not None else 0.0
        cnt_val = max(0.0, float(cnt_raw)) if cnt_raw is not None else 0.0
        used_up = 1.0 if r.get("used_up") else 0.0
        pn_rdy = 1.0 if (rid == "PEN_NIB" and cnt_raw is not None and int(cnt_raw) == 9) else 0.0
        nu_near = 1.0 if (rid == "NUNCHAKU" and cnt_raw is not None and int(cnt_raw) >= 8) else 0.0
        hf_nxt = 1.0 if (rid == "HAPPY_FLOWER" and cnt_raw is not None and int(cnt_raw) == 2) else 0.0
        vec = list(base)
        vec.extend([has_cnt, min(cnt_val, 15.0) / 10.0, used_up, pn_rdy, nu_near, hf_nxt])
        relic_toks.append(vec)
        relic_rids.append(relic_vocab.get(rid, 0) if relic_vocab else 0)
    seq_pos += len(relic_toks)

    orb_grouped: Dict[str, List[float]] = {}
    for o in v["orbs"]:
        ot_raw = str(o.get("type") or o.get("id") or "").strip()
        ot_up = ot_raw.upper()
        if ot_up.endswith("_ORB"):
            ot_raw = ot_raw[:-4]
        ot = ot_raw.capitalize()
        if ot not in ORB_VOCAB:
            continue
        pv = float(o.get("passive_val") or o.get("passive") or 0.0)
        ev = float(o.get("evoke_val") or o.get("evoke") or 0.0)
        acc = orb_grouped.get(ot)
        if acc is None:
            orb_grouped[ot] = [1.0, pv, ev]
        else:
            acc[0] += 1.0
            acc[1] += pv
            if ev > acc[2]:
                acc[2] = ev
    orb_toks: List[List[float]] = []
    for ot in sorted(orb_grouped.keys()):
        cnt, pv_sum, ev_max = orb_grouped[ot]
        vec = [1.0 if ot == x else 0.0 for x in ORB_VOCAB]
        vec.extend([math.log1p(cnt) / 2.0, pv_sum / 20.0, ev_max / 30.0])
        orb_toks.append(vec)
    seq_pos += len(orb_toks)

    en_toks: List[List[float]] = []
    en_pow_lists: List[List[Tuple[int, float]]] = []
    en_pos_by_ent: Dict[str, int] = {}
    en_info_by_ent: Dict[str, Dict[str, Any]] = {}
    safe_nm_hp = max(1.0, alive_nm_hp)
    safe_inc = max(1.0, inc_dmg_tot)
    for info in en_infos:
        e_pos = seq_pos
        seq_pos += 1
        if info["entity_id"]:
            en_pos_by_ent[info["entity_id"]] = e_pos
            en_info_by_ent[info["entity_id"]] = info
        pm = info["pmap"]
        armor_like = pm.get("PLATING", 0.0) + pm.get("HARDENED_SHELL", 0.0)
        vec = [
            info["hp"] / 150.0,
            info["max_hp"] / 200.0,
            max(0.0, min(1.0, info["hp"] / info["max_hp"])),
            info["block"] / 40.0,
            1.0 if info["is_m"] else 0.0,
            info["atk_d"] / 40.0,
            info["atk_h"] / 5.0,
            info["max_s"] / 30.0,
        ]
        vec.extend(info["iflags"])
        vec.extend([
            pm.get("STRENGTH", 0.0) / 10.0,
            min(10.0, pm.get("VULNERABLE", 0.0)) / 5.0,
            min(10.0, pm.get("WEAK", 0.0)) / 5.0,
            min(80.0, pm.get("POISON", 0.0)) / 20.0,
            min(120.0, pm.get("DOOM", 0.0)) / 30.0,
            min(10.0, pm.get("ARTIFACT", 0.0)) / 5.0,
            min(20.0, pm.get("SLIPPERY", 0.0)) / 10.0,
            min(5.0, pm.get("INTANGIBLE", 0.0)) / 3.0,
            min(30.0, armor_like) / 15.0,
            0.0 if info["is_m"] else (info["hp"] / safe_nm_hp),
            info["atk_d"] / safe_inc if inc_dmg_tot > 0.0 else 0.0,
            1.0,
            math.log1p(info["hp"]) / 6.0,
        ])
        if schema_ver >= 2:
            vec.append(min(5.0, pm.get("IMPALED", 0.0)) / 3.0)
        if schema_ver >= 3:
            e_art = pm.get("ARTIFACT", 0.0)
            e_vuln = pm.get("VULNERABLE", 0.0)
            e_poison = pm.get("POISON", 0.0)
            e_doom = pm.get("DOOM", 0.0)
            vec.extend([
                1.0 if info["atk_h"] == 1.0 else 0.0,
                1.0 if info["atk_h"] >= 2.0 else 0.0,
                info["max_s"] / 15.0,
                min(2.0, info["atk_d"] / max(1.0, info["hp"])),
                max(0.0, info["atk_d"] - v["block"]) / 30.0,
                1.0 if e_art == 1.0 else 0.0,
                1.0 if e_art >= 2.0 else 0.0,
                1.0 if pm.get("BUFFER", 0.0) >= 1.0 else 0.0,
                1.0 if e_vuln == 1.0 else 0.0,
                1.0 if e_vuln >= 2.0 else 0.0,
                1.0 if pm.get("WEAK", 0.0) >= 1.0 else 0.0,
                1.0 if "SLOW" in pm else 0.0,
                1.0 if (e_poison + e_doom >= info["hp"] and info["hp"] > 0.0) else 0.0,
                max(-1.0, min(2.0, (info["hp"] - e_doom) / 50.0)),
            ])
        if schema_ver >= 4:
            e_conq = max(0.0, pm.get("CONQUEROR", 0.0))
            vec.extend([
                1.0 if e_conq > 0.0 else 0.0,
                min(5.0, e_conq) / 2.0,
            ])
        expected_en_dim = schema_dims(schema_ver)["enemy"]
        assert len(vec) == expected_en_dim
        en_toks.append(vec)
        en_pow_lists.append(_powers_to_pairs(info["raw"].get("powers") or info["raw"].get("status") or (), pvocab))

    # --- Candidates ---
    bs_vals = [float(c.get("beam_score") or 0.0) for c in candidates]
    bs_max = max(bs_vals) if bs_vals else 0.0
    unb_vals = [float(c.get("est_unblk") or 0.0) for c in candidates]
    unb_min = min(unb_vals) if unb_vals else 0.0

    cand_feats: List[List[float]] = []
    cand_hand_pos: List[int] = []
    cand_tgt_pos: List[int] = []   # -1 means no specific enemy target (Self / AoE)
    cand_cids: List[str] = []
    cand_pair_skips: List[List[float]] = []

    c0_id = _norm_id(candidates[0].get("card_id")) if candidates else ""
    c0_upg = bool(candidates[0].get("upgraded")) if candidates else False
    c0_tgt = str(candidates[0].get("target") or "") if candidates else ""

    for k, cd in enumerate(candidates):
        cid_raw = _norm_id(cd.get("card_id"))
        is_et = bool(cd.get("is_end_turn")) or cid_raw == "__END_TURN__"
        if is_et:
            cidx = -1
            hpos = 0
            card_obj = None
            cid = "__END_TURN__"
            tgt_id = ""
            einfo = None
            tt = "EndTurn"
            use_tgt_pos = -1
            tlen = 0.0
            cost_n = 0.0
            is_x_c = 0.0
            upg = 0.0
            tgt_dmg = 0.0
            live_blk = 0.0
            tgt_hp = 0.0
            tgt_is_m = 0.0
            tgt_inc = 0.0
            tgt_vuln = 0.0
            tgt_art = 0.0
            dmg_over_hp = 0.0
        else:
            cidx = int(cd.get("card_index", -1))
            hpos = hand_pos_by_idx.get(cidx, 0)
            card_obj = hand_card_by_idx.get(cidx)
            cid = cid_raw
            tgt_id = str(cd.get("target") or "")
            einfo = en_info_by_ent.get(tgt_id)
            tt = str(cd.get("card_type") or "")
            tgt_type_s = str(cd.get("target_type") or (card_obj.get("target_type") if card_obj else "") or "").lower()
            use_tgt_pos = -1
            if einfo is not None and "all" not in tgt_type_s and tgt_type_s != "self":
                use_tgt_pos = en_pos_by_ent.get(tgt_id, -1)
            tlen = float(len(cd.get("trace") or ()))
            cost_n, _, is_x_c = _parse_cost_num(cd.get("cost"))
            upg = 1.0 if bool(cd.get("upgraded")) else 0.0
            tgt_dmg = _card_target_dmg(card_obj, einfo["index"] if einfo is not None else None)
            _, _, live_blk = _card_live_dmg_range_blk(card_obj)
            tgt_hp = einfo["hp"] if einfo is not None else 0.0
            tgt_is_m = (1.0 if einfo["is_m"] else 0.0) if einfo is not None else 0.0
            tgt_inc = einfo["atk_d"] if einfo is not None else 0.0
            tgt_vuln = (1.0 if einfo["pmap"].get("VULNERABLE", 0.0) > 0.0 else 0.0) if einfo is not None else 0.0
            tgt_art = (1.0 if einfo["pmap"].get("ARTIFACT", 0.0) > 0.0 else 0.0) if einfo is not None else 0.0
            dmg_over_hp = min(2.0, tgt_dmg / max(1.0, tgt_hp)) if einfo is not None else 0.0
        cand_cids.append(cid)
        cand_hand_pos.append(hpos)
        cand_tgt_pos.append(use_tgt_pos)

        bs_rel = max(-4.0, min(0.0, (bs_vals[k] - bs_max) / 100.0))
        unb_k = unb_vals[k]
        unb_rel = max(-2.0, min(3.0, (unb_k - unb_min) / 30.0))

        af = [
            bs_rel,
            unb_k / 40.0,
            min(2.0, unb_k / max(1.0, v["hp"])),
            unb_rel,
            tlen / 6.0,
            float(k) / 4.0,
            1.0 if k == 0 else 0.0,
            cost_n,
            upg,
            1.0 if tt == "Attack" else 0.0,
            1.0 if tt == "Skill" else 0.0,
            1.0 if tt == "Power" else 0.0,
            1.0 if cid.startswith("DEFEND_") else 0.0,
            1.0 if cid.startswith("STRIKE_") else 0.0,
            min(60.0, tgt_dmg) / 30.0,
            min(50.0, live_blk) / 25.0,
            dmg_over_hp,
            tgt_is_m,
            tgt_hp / 150.0,
            tgt_inc / 30.0,
            tgt_vuln,
            tgt_art,
        ]
        if schema_ver >= 3:
            is_kill = 1.0 if (einfo is not None and tgt_dmg >= einfo["hp"] + einfo["block"] and einfo["hp"] > 0.0) else 0.0
            card_base = _resolve_card_base_cached(card_obj, char_l, tbl, build_id) if card_obj is not None else None
            epm = einfo["pmap"] if einfo is not None else {}
            af.extend([
                1.0 if (k > 0 and cid == c0_id and bool(cd.get("upgraded")) == c0_upg and tgt_id != c0_tgt) else 0.0,
                is_kill,
                1.0 if (is_kill > 0.0 and tgt_is_m > 0.0) else 0.0,
                1.0 if (einfo is not None and einfo["atk_d"] > 0.0) else 0.0,
                1.0 if epm.get("BUFFER", 0.0) >= 1.0 else 0.0,
                1.0 if epm.get("INTANGIBLE", 0.0) >= 1.0 else 0.0,
                1.0 if "SLOW" in epm else 0.0,
                min(80.0, epm.get("POISON", 0.0)) / 20.0,
                max(-1.0, min(2.0, (einfo["hp"] - epm.get("DOOM", 0.0)) / 50.0)) if einfo is not None else 0.0,
                1.0 if (card_base is not None and card_base[27] > 0.0) else 0.0,
                1.0 if (card_base is not None and card_base[26] > 0.0) else 0.0,
                1.0 if (card_base is not None and card_base[24] > 0.0) else 0.0,
                1.0 if (card_base is not None and card_base[30] > 0.0) else 0.0,
                1.0 if (card_base is not None and card_base[29] > 0.0) else 0.0,
                1.0 if (card_base is not None and card_base[18] > 0.0) else 0.0,
                1.0 if (card_base is not None and card_base[14] > 0.0) else 0.0,
            ])
        if schema_ver >= 4:
            if is_et:
                af.extend([0.0, 0.0, 0.0, 0.0])
            else:
                sc_norm_cd, _, _, _ = _parse_star_cost_num(card_obj if card_obj is not None else cd)
                hc_norm_cd = min(_parse_card_hit_count(card_obj if card_obj is not None else cd), 10.0) / 5.0
                epm_v4 = einfo["pmap"] if einfo is not None else {}
                af.extend([
                    sc_norm_cd,
                    hc_norm_cd,
                    1.0 if (cid == "SOVEREIGN_BLADE" and epm_v4.get("CONQUEROR", 0.0) > 0.0) else 0.0,
                    1.0 if cid == "CONQUEROR" else 0.0,
                ])
        if schema_ver >= 5:
            if is_et:
                rem_e = max(0.0, v["energy"])
            elif is_x_c > 0.0:
                rem_e = 0.0
            else:
                rem_e = max(0.0, v["energy"] - cost_n * 4.0)
            af.extend([
                1.0 if is_et else 0.0,
                min(8.0, rem_e) / 4.0,
            ])
        assert len(af) == schema_dims(schema_ver)["act"]
        cand_feats.append(af)
        cand_pair_skips.append([
            bs_rel,
            (unb_k - unb_min) / 30.0,
            max(-2.0, min(2.0, (unb_k - unb_min) / max(1.0, v["hp"]))),
            tlen / 6.0,
        ])

    if schema_ver >= 2:
        # Clamp extreme sentinel values (e.g., WATERFALL_GIANT_BOSS 999,999,999 HP during post-death
        # countdown phase) defensively across v2/v3/v4 to prevent float overflow and activation blow-up.
        def _clamp50(vec: List[float]) -> List[float]:
            return [
                0.0 if (not math.isfinite(x)) else (-50.0 if x < -50.0 else (50.0 if x > 50.0 else x))
                for x in vec
            ]

        def _clamp_pows(pairs: List[Tuple[int, float]]) -> List[Tuple[int, float]]:
            return [(idx, -10.0 if wt < -10.0 else (10.0 if wt > 10.0 else wt)) for idx, wt in pairs]

        ctx_vec = _clamp50(ctx_vec)
        ctx_pow_pairs = _clamp_pows(ctx_pow_pairs)
        hand_toks = [_clamp50(vec) for vec in hand_toks]
        draw_items = [(_clamp50(vec), cid) for vec, cid in draw_items]
        disc_items = [(_clamp50(vec), cid) for vec, cid in disc_items]
        exh_items = [(_clamp50(vec), cid) for vec, cid in exh_items]
        relic_toks = [_clamp50(vec) for vec in relic_toks]
        orb_toks = [_clamp50(vec) for vec in orb_toks]
        en_toks = [_clamp50(vec) for vec in en_toks]
        en_pow_lists = [_clamp_pows(pairs) for pairs in en_pow_lists]
        cand_feats = [_clamp50(vec) for vec in cand_feats]
        cand_pair_skips = [_clamp50(vec) for vec in cand_pair_skips]

    return {
        "ctx": ctx_vec,
        "ctx_pows": ctx_pow_pairs,
        "hand": hand_toks,
        "hand_cids": hand_cids,
        "draw": [x[0] for x in draw_items],
        "draw_cids": [x[1] for x in draw_items],
        "disc": [x[0] for x in disc_items],
        "disc_cids": [x[1] for x in disc_items],
        "exh": [x[0] for x in exh_items],
        "exh_cids": [x[1] for x in exh_items],
        "relics": relic_toks,
        "relic_rids": relic_rids,
        "orbs": orb_toks,
        "enemies": en_toks,
        "enemy_pows": en_pow_lists,
        "cand_feats": cand_feats,
        "cand_hand_pos": cand_hand_pos,
        "cand_tgt_pos": cand_tgt_pos,
        "cand_cids": cand_cids,
        "cand_pair_skips": cand_pair_skips,
        "n_tokens": seq_pos,
    }


# ---------------------------------------------------------------------------
# Pure-Python Neural Primitives (exact parity with PyTorch)
# ---------------------------------------------------------------------------

def _gelu(x: float) -> float:
    return 0.5 * x * (1.0 + math.erf(x * _INV_SQRT_2))


def _linear_vec(x: Sequence[float], w: Sequence[Sequence[float]], b: Sequence[float]) -> List[float]:
    return [_dot(row, x) + bv for row, bv in zip(w, b)]


def _layernorm_vec(x: Sequence[float], w: Sequence[float], b: Sequence[float], eps: float = 1e-5) -> List[float]:
    n = len(x)
    mean = sum(x) / n
    var = sum((v - mean) * (v - mean) for v in x) / n
    inv_std = 1.0 / math.sqrt(var + eps)
    return [((v - mean) * inv_std) * wi + bi for v, wi, bi in zip(x, w, b)]


def _add_vec(a: Sequence[float], b: Sequence[float]) -> List[float]:
    return [x + y for x, y in zip(a, b)]


def _mha_self(
    x: List[List[float]],
    qkv_w: List[List[float]],
    qkv_b: List[float],
    o_w: List[List[float]],
    o_b: List[float],
    n_heads: int,
) -> List[List[float]]:
    d = len(o_b)
    head_dim = d // n_heads
    scale = 1.0 / math.sqrt(float(head_dim))
    qkv = [_linear_vec(row, qkv_w, qkv_b) for row in x]
    qs = [r[:d] for r in qkv]
    ks = [r[d:2 * d] for r in qkv]
    vs = [r[2 * d:] for r in qkv]
    n_tok = len(x)
    out = [[0.0] * d for _ in range(n_tok)]
    for h in range(n_heads):
        lo = h * head_dim
        hi = lo + head_dim
        k_sl = [kp[lo:hi] for kp in ks]
        v_cols = [[vp[lo + j] for vp in vs] for j in range(head_dim)]
        for qi in range(n_tok):
            qv = qs[qi][lo:hi]
            scores = [_dot(qv, kv) * scale for kv in k_sl]
            ms = max(scores)
            exps = [math.exp(s - ms) for s in scores]
            inv_s = 1.0 / max(1e-12, sum(exps))
            ws = [e * inv_s for e in exps]
            row_out = out[qi]
            for j in range(head_dim):
                row_out[lo + j] = _dot(ws, v_cols[j])
    return [_linear_vec(r, o_w, o_b) for r in out]


def _power_bag(pairs: Sequence[Tuple[int, float]], table: Sequence[Sequence[float]], d_model: int) -> List[float]:
    if not pairs:
        return [0.0] * d_model
    acc = [0.0] * d_model
    for idx, wt in pairs:
        row = table[idx]
        for j in range(d_model):
            acc[j] += row[j] * wt
    inv = 1.0 / math.sqrt(float(len(pairs)))
    return [v * inv for v in acc]


class _SingleSetAttnNet:
    """One trained seed's pure-stdlib PyTorch-parity network (uses numpy BLAS automatically when installed)."""

    def __init__(self, weights: Dict[str, Any], cfg: Dict[str, Any]) -> None:
        self.w = weights
        self.d_model = int(cfg["d_model"])
        self.n_heads = int(cfg["n_heads"])
        self.n_layers = int(cfg["n_layers"])
        self.use_card_emb = bool(cfg.get("use_card_emb", False))
        self.use_relic_emb = bool(cfg.get("use_relic_emb", False))
        self.has_pow_emb = "pow_emb" in weights and bool(weights["pow_emb"])
        self.has_pair_skip = "skip_win_w" in weights
        self._npw: Optional[Dict[str, Any]] = None
        if _np is not None:
            self._npw = {k: _np.asarray(v, dtype=_np.float64) for k, v in weights.items() if isinstance(v, list)}

    def _forward_deltas_np(
        self,
        enc: Dict[str, Any],
        cand_cids: Sequence[str],
        sym_te_win: Optional[Dict[str, float]],
        sym_te_hp: Optional[Dict[str, float]],
    ) -> Tuple[List[float], List[float]]:
        np = _np
        nw = self._npw
        assert np is not None and nw is not None
        d = self.d_model
        hd = d // self.n_heads
        inv_sqrt_hd = 1.0 / math.sqrt(float(hd))
        _erf = math.erf
        _s2 = _INV_SQRT_2

        def _gelu_m(x):
            flat = x.reshape(-1).tolist()
            g = [0.5 * v * (1.0 + _erf(v * _s2)) for v in flat]
            return np.asarray(g, dtype=np.float64).reshape(x.shape)

        def _ln_m(x, w, b, eps: float = 1e-5):
            mu = x.mean(axis=-1, keepdims=True)
            xc = x - mu
            inv = 1.0 / np.sqrt((xc * xc).mean(axis=-1, keepdims=True) + eps)
            return xc * inv * w + b

        def _proj_m(prefix: str, mat, zone_id: int, extra=None):
            h = mat @ nw[f"{prefix}.weight"].T + nw[f"{prefix}.bias"] + nw["zone_emb"][zone_id]
            if extra is not None:
                h = h + extra
            return _ln_m(_gelu_m(h), nw[f"{prefix}_ln.weight"], nw[f"{prefix}_ln.bias"])

        def _pow_bag_np(pairs_list):
            out = np.zeros((len(pairs_list), d), dtype=np.float64)
            if not self.has_pow_emb:
                return out
            ptbl = nw["pow_emb"]
            for i, pairs in enumerate(pairs_list):
                if not pairs:
                    continue
                idxs = [p[0] for p in pairs]
                wts = np.asarray([p[1] for p in pairs], dtype=np.float64)
                out[i] = (wts @ ptbl[idxs]) / math.sqrt(float(len(pairs)))
            return out

        parts = []
        parts.append(_proj_m("ctx_proj", np.asarray([enc["ctx"]], dtype=np.float64), ZONE_CTX, _pow_bag_np([enc["ctx_pows"]])))
        if enc["hand"]:
            ce = nw["card_emb"][enc["hand_cids"]] if (self.use_card_emb and "card_emb" in nw) else None
            parts.append(_proj_m("hand_proj", np.asarray(enc["hand"], dtype=np.float64), ZONE_HAND, ce))
        for z_key, c_key, zid in (("draw", "draw_cids", ZONE_DRAW), ("disc", "disc_cids", ZONE_DISC), ("exh", "exh_cids", ZONE_EXH)):
            if enc[z_key]:
                ce = nw["card_emb"][enc[c_key]] if (self.use_card_emb and "card_emb" in nw) else None
                parts.append(_proj_m("pile_proj", np.asarray(enc[z_key], dtype=np.float64), zid, ce))
        if enc["relics"]:
            re_ = nw["relic_emb"][enc["relic_rids"]] if (self.use_relic_emb and "relic_emb" in nw) else None
            parts.append(_proj_m("relic_proj", np.asarray(enc["relics"], dtype=np.float64), ZONE_RELIC, re_))
        if enc["orbs"]:
            parts.append(_proj_m("orb_proj", np.asarray(enc["orbs"], dtype=np.float64), ZONE_ORB, None))
        if enc["enemies"]:
            parts.append(_proj_m("enemy_proj", np.asarray(enc["enemies"], dtype=np.float64), ZONE_ENEMY, _pow_bag_np(enc["enemy_pows"])))

        seq = np.concatenate(parts, axis=0)
        n_tok = seq.shape[0]
        for li in range(self.n_layers):
            ln1 = _ln_m(seq, nw[f"sab.{li}.ln1.weight"], nw[f"sab.{li}.ln1.bias"])
            qkv = (ln1 @ nw[f"sab.{li}.qkv.weight"].T + nw[f"sab.{li}.qkv.bias"]).reshape(n_tok, 3, self.n_heads, hd)
            q = qkv[:, 0].transpose(1, 0, 2)  # [H, L, hd]
            k = qkv[:, 1].transpose(1, 0, 2)
            v = qkv[:, 2].transpose(1, 0, 2)
            scores = np.matmul(q, k.transpose(0, 2, 1)) * inv_sqrt_hd
            scores = scores - scores.max(axis=-1, keepdims=True)
            exps = np.exp(scores)
            ws = exps / np.maximum(1e-12, exps.sum(axis=-1, keepdims=True))
            ctx = np.matmul(ws, v).transpose(1, 0, 2).reshape(n_tok, d)
            seq = seq + (ctx @ nw[f"sab.{li}.o.weight"].T + nw[f"sab.{li}.o.bias"])
            ln2 = _ln_m(seq, nw[f"sab.{li}.ln2.weight"], nw[f"sab.{li}.ln2.bias"])
            ff = _gelu_m(ln2 @ nw[f"sab.{li}.ff1.weight"].T + nw[f"sab.{li}.ff1.bias"])
            seq = seq + (ff @ nw[f"sab.{li}.ff2.weight"].T + nw[f"sab.{li}.ff2.bias"])

        seq = _ln_m(seq, nw["final_ln.weight"], nw["final_ln.bias"])
        k_len = len(enc["cand_feats"])
        h_ctx = np.broadcast_to(seq[0:1], (k_len, d))
        h_card = seq[enc["cand_hand_pos"]]
        tpos = enc["cand_tgt_pos"]
        h_tgt = np.zeros((k_len, d), dtype=np.float64)
        for k_i, tp in enumerate(tpos):
            if tp >= 0:
                h_tgt[k_i] = seq[tp]
        af = np.asarray(enc["cand_feats"], dtype=np.float64)
        if sym_te_win is not None and sym_te_hp is not None:
            te_col = np.asarray([[sym_te_win.get(cid, 0.0), sym_te_hp.get(cid, 0.0)] for cid in cand_cids], dtype=np.float64)
            af = np.concatenate([af, te_col], axis=-1)
        cand_in = np.concatenate([h_card, h_tgt, h_ctx, h_card * h_tgt, af], axis=-1)
        g = _gelu_m(cand_in @ nw["cand_fc1.weight"].T + nw["cand_fc1.bias"])
        g = _ln_m(g, nw["cand_ln1.weight"], nw["cand_ln1.bias"])
        u = g @ nw["u_head.weight"].T + nw["u_head.bias"]
        dw = u[:, 0] - u[0, 0]
        dh = u[:, 1] - u[0, 1]
        if self.has_pair_skip:
            sk = np.asarray(enc["cand_pair_skips"], dtype=np.float64)
            sk_d = sk - sk[0:1]
            dw = dw + sk_d @ nw["skip_win_w"]
            dh = dh + sk_d @ nw["skip_hp_w"]
        dw[0] = 0.0
        dh[0] = 0.0
        return dw.tolist(), dh.tolist()

    def _proj_tok(self, prefix: str, vec: Sequence[float], zone_id: int, extra_emb: Optional[Sequence[float]] = None) -> List[float]:
        w = self.w
        h = _linear_vec(vec, w[f"{prefix}.weight"], w[f"{prefix}.bias"])
        h = _add_vec(h, w["zone_emb"][zone_id])
        if extra_emb is not None:
            h = _add_vec(h, extra_emb)
        h = [_gelu(v) for v in h]
        return _layernorm_vec(h, w[f"{prefix}_ln.weight"], w[f"{prefix}_ln.bias"])

    def forward_deltas(
        self,
        enc: Dict[str, Any],
        cand_cids: Sequence[str],
        sym_te_win: Optional[Dict[str, float]] = None,
        sym_te_hp: Optional[Dict[str, float]] = None,
    ) -> Tuple[List[float], List[float]]:
        """Returns `(delta_win[0..K-1], delta_hp[0..K-1])` with `delta[0] == 0.0`."""
        if self._npw is not None:
            return self._forward_deltas_np(enc, cand_cids, sym_te_win, sym_te_hp)
        w = self.w
        d = self.d_model
        pow_tbl = w["pow_emb"] if self.has_pow_emb else None
        card_tbl = w.get("card_emb") if self.use_card_emb else None
        rel_tbl = w.get("relic_emb") if self.use_relic_emb else None

        seq: List[List[float]] = []
        ctx_extra = _power_bag(enc["ctx_pows"], pow_tbl, d) if pow_tbl is not None else None
        seq.append(self._proj_tok("ctx_proj", enc["ctx"], ZONE_CTX, ctx_extra))

        for vec, cid in zip(enc["hand"], enc["hand_cids"]):
            ce = card_tbl[cid] if (card_tbl is not None and cid > 0) else None
            seq.append(self._proj_tok("hand_proj", vec, ZONE_HAND, ce))
        for z_key, c_key, zid in (("draw", "draw_cids", ZONE_DRAW), ("disc", "disc_cids", ZONE_DISC), ("exh", "exh_cids", ZONE_EXH)):
            for vec, cid in zip(enc[z_key], enc[c_key]):
                ce = card_tbl[cid] if (card_tbl is not None and cid > 0) else None
                seq.append(self._proj_tok("pile_proj", vec, zid, ce))
        for vec, rid in zip(enc["relics"], enc["relic_rids"]):
            re_ = rel_tbl[rid] if (rel_tbl is not None and rid > 0) else None
            seq.append(self._proj_tok("relic_proj", vec, ZONE_RELIC, re_))
        for vec in enc["orbs"]:
            seq.append(self._proj_tok("orb_proj", vec, ZONE_ORB, None))
        for vec, epows in zip(enc["enemies"], enc["enemy_pows"]):
            ee = _power_bag(epows, pow_tbl, d) if pow_tbl is not None else None
            seq.append(self._proj_tok("enemy_proj", vec, ZONE_ENEMY, ee))

        for li in range(self.n_layers):
            ln1_in = [_layernorm_vec(r, w[f"sab.{li}.ln1.weight"], w[f"sab.{li}.ln1.bias"]) for r in seq]
            attn_out = _mha_self(
                ln1_in,
                w[f"sab.{li}.qkv.weight"], w[f"sab.{li}.qkv.bias"],
                w[f"sab.{li}.o.weight"], w[f"sab.{li}.o.bias"],
                self.n_heads,
            )
            seq = [_add_vec(a, b) for a, b in zip(seq, attn_out)]
            ln2_in = [_layernorm_vec(r, w[f"sab.{li}.ln2.weight"], w[f"sab.{li}.ln2.bias"]) for r in seq]
            ff_out = [
                _linear_vec(
                    [_gelu(v) for v in _linear_vec(r, w[f"sab.{li}.ff1.weight"], w[f"sab.{li}.ff1.bias"])],
                    w[f"sab.{li}.ff2.weight"], w[f"sab.{li}.ff2.bias"],
                )
                for r in ln2_in
            ]
            seq = [_add_vec(a, b) for a, b in zip(seq, ff_out)]

        seq = [_layernorm_vec(r, w["final_ln.weight"], w["final_ln.bias"]) for r in seq]
        h_ctx = seq[0]
        zero_tgt = [0.0] * d

        u_wins: List[float] = []
        u_hps: List[float] = []
        for k in range(len(enc["cand_feats"])):
            h_card = seq[enc["cand_hand_pos"][k]]
            tpos = enc["cand_tgt_pos"][k]
            h_tgt = seq[tpos] if tpos >= 0 else zero_tgt
            prod = [a * b for a, b in zip(h_card, h_tgt)]
            af = enc["cand_feats"][k]
            if sym_te_win is not None and sym_te_hp is not None:
                cid = cand_cids[k]
                af = list(af) + [sym_te_win.get(cid, 0.0), sym_te_hp.get(cid, 0.0)]
            cand_in = h_card + h_tgt + h_ctx + prod + af
            g = [_gelu(v) for v in _linear_vec(cand_in, w["cand_fc1.weight"], w["cand_fc1.bias"])]
            g = _layernorm_vec(g, w["cand_ln1.weight"], w["cand_ln1.bias"])
            out2 = _linear_vec(g, w["u_head.weight"], w["u_head.bias"])
            u_wins.append(out2[0])
            u_hps.append(out2[1])

        dw_list = [0.0]
        dh_list = [0.0]
        s0 = enc["cand_pair_skips"][0]
        for k in range(1, len(u_wins)):
            dw = u_wins[k] - u_wins[0]
            dh = u_hps[k] - u_hps[0]
            if self.has_pair_skip:
                sk = [a - b for a, b in zip(enc["cand_pair_skips"][k], s0)]
                dw += _dot(w["skip_win_w"], sk)
                dh += _dot(w["skip_hp_w"], sk)
            dw_list.append(dw)
            dh_list.append(dh)
        return dw_list, dh_list


class CrnPairwiseSetAttnReranker:
    """Pure-stdlib loader & scorer for `crn_pairwise_set_attn_v1`..`v5` artifacts (supports bagging)."""

    needs_turn_snapshot = False
    needs_obs_state = True

    def __init__(self, artifact: Dict[str, Any]) -> None:
        schema = artifact.get("schema")
        if schema == SCHEMA_NAME:
            self.schema_ver = 1
        elif schema == SCHEMA_NAME_V2:
            self.schema_ver = 2
        elif schema == SCHEMA_NAME_V3:
            self.schema_ver = 3
        elif schema == SCHEMA_NAME_V4:
            self.schema_ver = 4
        elif schema == SCHEMA_NAME_V5:
            self.schema_ver = 5
        else:
            raise ValueError(f"Unsupported Set-Attention reranker schema: {schema}")
        self.supports_end_turn: bool = (self.schema_ver >= 5)
        expected_hash = compute_schema_hash(self.schema_ver)
        got_hash = str(artifact.get("schema_hash") or "")
        if got_hash != expected_hash:
            raise ValueError(f"Set-Attention schema_hash mismatch: got {got_hash}, expected {expected_hash}")
        self.build_id: str = str(artifact.get("build_id") or "v0.115.0")
        self.config: Dict[str, Any] = dict(artifact.get("config") or {})
        self.tau: float = float(artifact.get("tau", 0.20))
        self.eb_only: bool = bool(artifact.get("eb_only", True))
        self.win_hp_weight: float = float(artifact.get("win_hp_weight", 20.0))
        self.top_k: int = int(artifact.get("top_k", 5))
        self.allow_same_card_diff_target: bool = bool(self.config.get("allow_same_card_diff_target", False))
        self.use_sym_te: bool = bool(self.config.get("use_sym_te", False))
        self.power_vocab: Dict[str, int] = {str(k): int(v) for k, v in (artifact.get("power_vocab") or {}).items()}
        self.card_vocab: Dict[str, int] = {str(k): int(v) for k, v in (artifact.get("card_vocab") or {}).items()}
        self.relic_vocab: Dict[str, int] = {str(k): int(v) for k, v in (artifact.get("relic_vocab") or {}).items()}
        self.sym_te_win: Dict[str, float] = {str(k): float(v) for k, v in (artifact.get("sym_te_win") or {}).items()}
        self.sym_te_hp: Dict[str, float] = {str(k): float(v) for k, v in (artifact.get("sym_te_hp") or {}).items()}
        raw_models = artifact.get("models") or []
        if not raw_models:
            raise ValueError("Set-Attention artifact contains no models")
        self.models: List[_SingleSetAttnNet] = [_SingleSetAttnNet(m, self.config) for m in raw_models]

    @classmethod
    def from_file(cls, path: str) -> "CrnPairwiseSetAttnReranker":
        with open(path, "r", encoding="utf-8") as fp:
            return cls(json.load(fp))

    def predict_all_deltas(
        self,
        obs_or_combat_state: Dict[str, Any],
        candidates: Sequence[Dict[str, Any]],
        *,
        character: str = "",
        room_type: str = "",
        act: int = 0,
        floor: int = 0,
        round_num: int = 0,
        energy: Optional[float] = None,
        stars: Optional[float] = None,
        hp_before: Optional[float] = None,
        max_hp: Optional[float] = None,
        zero_beam: bool = False,
    ) -> Tuple[List[float], List[float]]:
        enc = encode_decision_state(
            obs_or_combat_state,
            candidates,
            build_id=self.build_id,
            schema_ver=self.schema_ver,
            power_vocab=self.power_vocab,
            card_vocab=self.card_vocab if self.config.get("use_card_emb") else None,
            relic_vocab=self.relic_vocab if self.config.get("use_relic_emb") else None,
            character=character, room_type=room_type, act=act, floor=floor, round_num=round_num,
            energy=energy, stars=stars, hp_before=hp_before, max_hp=max_hp,
        )
        if zero_beam:
            for af in enc["cand_feats"]:
                for j in range(min(7, len(af))):
                    af[j] = 0.0
                if len(af) > 22:
                    af[22] = 0.0
            for sk in enc["cand_pair_skips"]:
                for j in range(len(sk)):
                    sk[j] = 0.0
        return self.predict_encoded_deltas(enc)

    def predict_encoded_deltas(self, enc: Dict[str, Any]) -> Tuple[List[float], List[float]]:
        k_len = len(enc["cand_feats"])
        sum_w = [0.0] * k_len
        sum_h = [0.0] * k_len
        te_w = self.sym_te_win if self.use_sym_te else None
        te_h = self.sym_te_hp if self.use_sym_te else None
        for mdl in self.models:
            dw, dh = mdl.forward_deltas(enc, enc["cand_cids"], sym_te_win=te_w, sym_te_hp=te_h)
            for k in range(k_len):
                sum_w[k] += dw[k]
                sum_h[k] += dh[k]
        inv = 1.0 / float(len(self.models))
        return [x * inv for x in sum_w], [x * inv for x in sum_h]

    def score_all_candidates(
        self,
        candidates: Sequence[Dict[str, Any]],
        *,
        hand: Sequence[Dict[str, Any]],
        hp_before: int,
        max_hp: int,
        rem_non_minion_hp: float,
        room_type: str,
        act: int,
        round_num: int,
        character: str = "",
        energy: float = 0.0,
        stars: float = 0.0,
        turn_snapshot: Optional[Dict[str, Any]] = None,
        obs_state: Optional[Dict[str, Any]] = None,
        zero_beam: bool = False,
    ) -> List[float]:
        if len(candidates) < 2 or not isinstance(obs_state, dict):
            return [0.0] * len(candidates)
        fl = int((turn_snapshot or {}).get("floor") or ((obs_state.get("run") or {}).get("floor") or obs_state.get("floor") or 1))
        dws, dhs = self.predict_all_deltas(
            obs_state,
            candidates,
            character=character,
            room_type=room_type,
            act=act,
            floor=fl,
            round_num=round_num,
            energy=energy,
            stars=stars,
            hp_before=hp_before,
            max_hp=max_hp,
            zero_beam=zero_beam,
        )
        return [0.0] + [self.win_hp_weight * dws[k] - dhs[k] for k in range(1, len(candidates))]

    def pick_best_index(
        self,
        candidates: Sequence[Dict[str, Any]],
        *,
        hand: Sequence[Dict[str, Any]],
        hp_before: int,
        max_hp: int,
        rem_non_minion_hp: float,
        room_type: str,
        act: int,
        round_num: int,
        tau_override: Optional[float] = None,
        character: str = "",
        energy: float = 0.0,
        stars: float = 0.0,
        turn_snapshot: Optional[Dict[str, Any]] = None,
        obs_state: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, float]:
        if len(candidates) < 2 or not isinstance(obs_state, dict):
            return 0, 0.0
        if self.eb_only and str(room_type or "").lower() not in ("elite", "boss"):
            return 0, 0.0
        c0 = candidates[0]
        if c0.get("is_lethal"):
            return 0, 0.0
        for k in range(1, len(candidates)):
            if candidates[k].get("is_lethal"):
                return k, 999.0

        fl = int((turn_snapshot or {}).get("floor") or ((obs_state.get("run") or {}).get("floor") or obs_state.get("floor") or 1))
        dws, dhs = self.predict_all_deltas(
            obs_state,
            candidates,
            character=character,
            room_type=room_type,
            act=act,
            floor=fl,
            round_num=round_num,
            energy=energy,
            stars=stars,
            hp_before=hp_before,
            max_hp=max_hp,
        )
        c0_id = _norm_id(c0.get("card_id"))
        c0_upg = bool(c0.get("upgraded"))
        c0_tgt = str(c0.get("target") or "")
        tau = self.tau if tau_override is None else float(tau_override)
        best_k = 0
        best_pred = tau
        for k in range(1, len(candidates)):
            ck = candidates[k]
            if int(ck.get("est_unblk") or 0) >= max(1, int(hp_before)):
                continue
            if _norm_id(ck.get("card_id")) == c0_id and bool(ck.get("upgraded")) == c0_upg:
                if (not self.allow_same_card_diff_target) or str(ck.get("target") or "") == c0_tgt:
                    continue
            pred = self.win_hp_weight * dws[k] - dhs[k]
            if pred > best_pred:
                best_pred = pred
                best_k = k
        return best_k, (0.0 if best_k == 0 else best_pred)

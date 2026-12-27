"""
Pure-Python Zero-Dependency Set Attention Synergy & Upside Head (Refine 4).

Implements the decoupled "Play-for-Future" (战未来) upper-tail build-ceiling
evaluator trained offline on Colab GPU (`sts2_auto/data/synergy_head_<build_id>.json`):

  1. Pure-Attribute Multiset Entity Tokenizer (59 dims, ZERO discrete ID memorization):
     Encodes every Card (base/upgraded/enchanted) and Relic from the STS2 causal
     mechanism table into symmetric Producer/Consumer vectors with explicit
     multiplicity (`log1p(count)`) and draw-dilution (`count / deck_size`) features.
  2. Decomposed Residual Architecture (Anti-Confounding):
       pred = ContextBaseline(char, act, floor, asc, hp_pct, gold, potions)
            + DeckRelicSetAttention(unique_entity_tokens, char, act, floor, asc, deck_size, relic_count)
     Because `DeckRelicSetAttention` has NO access to current HP/gold/potions,
     its counterfactual delta (`Δupside_p80`, `Δnext_act_logit`) isolates pure
     Card<->Card and Card<->Relic synergy & deck-thinning value.
  3. Zero third-party runtime dependencies: uses native C `math.sumprod` (Python 3.12+)
     for sub-millisecond inference with PyTorch numerical parity `< 1e-4`.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..config import PROJECT_DIR, is_status_or_curse_id
from . import feature_encoder as fe

DATA_DIR = os.path.join(PROJECT_DIR, "sts2_auto", "data")
SYNERGY_SCHEMA_VERSION = "1.0.0"

CHARACTER_VOCAB: Tuple[str, ...] = (
    "IRONCLAD",
    "SILENT",
    "DEFECT",
    "REGENT",
    "NECROBINDER",
)

# 57 base entity attributes + 2 multiset multiplicity/dilution features = 59 dims
ENTITY_BASE_FEATURE_NAMES: Tuple[str, ...] = (
    # 0..13: Entity Kind & Structural Metadata
    "is_card",
    "is_relic",
    "type_attack",
    "type_skill",
    "type_power",
    "type_status_curse",
    "is_starter_strike",
    "is_starter_defend",
    "is_upgraded",
    "is_enchanted",
    "rarity_score",
    "energy_cost_norm",
    "cost_is_zero",
    "cost_is_x",
    # 14..22: Keywords & Scope
    "kw_exhaust",
    "kw_ethereal",
    "kw_innate",
    "kw_retain",
    "kw_sly",
    "kw_unplayable",
    "kw_replay",
    "scope_persistent",
    "has_unmodeled_fallback",
    # 23..42: Producer / Action Magnitudes
    "act_dmg",
    "act_aoe_dmg",
    "act_multi_hit",
    "act_block",
    "act_draw",
    "act_energy",
    "act_weak",
    "act_vuln",
    "act_poison",
    "act_doom",
    "act_strength",
    "act_dexterity",
    "act_focus",
    "act_exhaust_prod",
    "act_discard_prod",
    "act_create_card",
    "act_orb_prod",
    "act_star_forge",
    "act_osty_prod",
    "act_heal_or_meta",
    # 43..55: Consumer / Trigger Listener Hooks (symmetric to Producers)
    "trig_on_combat_start",
    "trig_on_turn_start_end",
    "trig_on_exhaust",
    "trig_on_discard",
    "trig_on_hp_loss",
    "trig_on_attack_played",
    "trig_on_skill_or_card_played",
    "trig_on_power_played",
    "trig_on_card_created",
    "trig_on_poison_or_debuff",
    "trig_on_orb",
    "trig_on_star_or_forge",
    "trig_on_osty_or_soul",
    # 56: Decoupled Orb Slot scaling (separated from Focus to prevent Defragment vs Capacitor collision)
    "act_orb_slot",
)

ENTITY_FEATURE_NAMES: Tuple[str, ...] = ENTITY_BASE_FEATURE_NAMES + (
    "token_count_log",
    "token_deck_share",
)

DECK_CTX_NAMES: Tuple[str, ...] = (
    "char_ironclad",
    "char_silent",
    "char_defect",
    "char_regent",
    "char_necrobinder",
    "act_norm",
    "floor_norm",
    "asc_norm",
    "deck_size_log",
    "relic_count_log",
)

RUN_CTX_NAMES: Tuple[str, ...] = (
    "char_ironclad",
    "char_silent",
    "char_defect",
    "char_regent",
    "char_necrobinder",
    "act_norm",
    "floor_norm",
    "asc_norm",
    "hp_pct",
    "hp_norm",
    "gold_log",
    "potion_count_norm",
)

ENTITY_DIM = len(ENTITY_FEATURE_NAMES)      # 59
DECK_CTX_DIM = len(DECK_CTX_NAMES)          # 10
RUN_CTX_DIM = len(RUN_CTX_NAMES)            # 12 (strictly zero deck_size/relic_count leakage)

_SYNERGY_CACHE: Dict[str, Optional["SynergyHeadModel"]] = {}
_MECH_TABLES_CACHE: Dict[str, Dict[str, Any]] = {}

_INV_SQRT_2 = 1.0 / math.sqrt(2.0)

if hasattr(math, "sumprod"):
    _dot = math.sumprod
else:
    def _dot(a: Sequence[float], b: Sequence[float]) -> float:
        s = 0.0
        for x, y in zip(a, b):
            s += x * y
        return s


def compute_synergy_schema_hash() -> str:
    payload = json.dumps(
        {
            "version": SYNERGY_SCHEMA_VERSION,
            "chars": list(CHARACTER_VOCAB),
            "entity_features": list(ENTITY_FEATURE_NAMES),
            "deck_ctx": list(DECK_CTX_NAMES),
            "run_ctx": list(RUN_CTX_NAMES),
        },
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        return 1.0 / (1.0 + math.exp(-min(x, 60.0)))
    z = math.exp(max(x, -60.0))
    return z / (1.0 + z)


def _gelu(x: float) -> float:
    return 0.5 * x * (1.0 + math.erf(x * _INV_SQRT_2))


def _rarity_to_score(raw_rarity: Any) -> float:
    r = str(raw_rarity or "").strip().lower()
    if r in ("basic", "starter"):
        return 0.0
    if r == "common":
        return 0.25
    if r == "uncommon":
        return 0.55
    if r == "rare":
        return 0.90
    if r in ("ancient", "boss"):
        return 0.95
    if r in ("shop", "event", "special"):
        return 0.70
    if r in ("curse", "status"):
        return -0.50
    return 0.30


def _encode_mechanisms_into_vec(
    vec: List[float],
    mechanisms: Sequence[Dict[str, Any]],
    *,
    replay_mult: int = 1,
) -> None:
    """Populates dims 21 (scope_persistent), 23..42 (actions), and 43..55 (triggers)."""
    dmg = 0.0
    aoe_dmg = 0.0
    max_hits = 1
    blk = 0.0
    draw = 0.0
    energy = 0.0
    weak = 0.0
    vuln = 0.0
    poison = 0.0
    doom = 0.0
    strength = 0.0
    dexterity = 0.0
    focus = 0.0
    orb_slot = 0.0
    exh_prod = 0.0
    disc_prod = 0.0
    cre_prod = 0.0
    orb_prod = 0.0
    star_forge = 0.0
    osty_prod = 0.0
    heal_meta = 0.0

    for mech in mechanisms:
        if not isinstance(mech, dict):
            continue
        scope = str(mech.get("scope") or "IMMEDIATE")
        if scope in ("PERSISTENT_COMBAT", "META_RUN"):
            vec[21] = 1.0
        trig = str(mech.get("trigger") or "")
        if trig == "ON_COMBAT_START":
            vec[43] = 1.0
        elif trig in ("ON_TURN_START", "ON_TURN_END"):
            vec[44] = 1.0
        elif trig == "ON_EXHAUST":
            vec[45] = 1.0
        elif trig == "ON_DISCARD":
            vec[46] = 1.0
        elif trig == "ON_HP_LOSS":
            vec[47] = 1.0
        elif trig == "ON_ATTACK_PLAYED":
            vec[48] = 1.0
        elif trig in ("ON_SKILL_PLAYED", "ON_CARD_PLAYED", "ON_DRAW"):
            vec[49] = 1.0
        elif trig == "ON_POWER_PLAYED":
            vec[50] = 1.0
        elif trig == "ON_CARD_CREATED":
            vec[51] = 1.0
        elif trig in ("ON_POISON_APPLY", "ON_DEBUFF_APPLY"):
            vec[52] = 1.0
        elif trig in ("ON_ORB_CHANNEL", "ON_ORB_EVOKE"):
            vec[53] = 1.0
        elif trig in ("ON_STAR_CHANGE", "ON_FORGE"):
            vec[54] = 1.0
        elif trig in ("ON_OSTY_CHANGE", "ON_SOUL_GAIN", "ON_ENEMY_DEATH", "ON_BLOCK_GAIN", "ON_FATAL"):
            vec[55] = 1.0

        eff_mult = replay_mult if scope == "IMMEDIATE" else 1
        for eff in (mech.get("effects") or []):
            if not isinstance(eff, dict):
                continue
            act = str(eff.get("action") or "")
            raw_amt = eff.get("amount")
            amt = float(raw_amt) if isinstance(raw_amt, (int, float)) else 1.0
            hits = max(1, int(eff.get("hits") or 1))
            val = abs(amt) * hits * eff_mult

            if act == "DEAL_DAMAGE":
                dmg += val
                if hits > max_hits:
                    max_hits = hits
            elif act == "DEAL_DAMAGE_ALL":
                dmg += val * 1.35
                aoe_dmg += val
                if hits > max_hits:
                    max_hits = hits
            elif act == "OSTY_ATTACK":
                dmg += val
                osty_prod += 1.0
            elif act == "GAIN_BLOCK":
                blk += val
            elif act == "DRAW_CARD":
                draw += val
            elif act in ("GAIN_ENERGY", "GAIN_NEXT_TURN_ENERGY"):
                energy += val
            elif act == "APPLY_WEAK":
                weak += val
            elif act == "APPLY_VULNERABLE":
                vuln += val
            elif act == "APPLY_POISON":
                poison += val
            elif act == "APPLY_DOOM":
                if str(eff.get("target") or "") != "SELF":
                    doom += val
            elif act == "GAIN_STRENGTH":
                strength += amt * eff_mult if amt > 0 else 0.5
            elif act == "GAIN_VIGOR":
                strength += val * 0.25
            elif act == "GAIN_DEXTERITY":
                if amt > 0:
                    dexterity += val
            elif act in ("GAIN_PLATING", "GAIN_THORNS"):
                dexterity += val * 0.25
            elif act == "GAIN_FOCUS":
                if amt > 0:
                    focus += val
            elif act == "GAIN_ORB_SLOT":
                orb_slot += val
            elif act == "EXHAUST_CARD":
                exh_prod += min(2.0, val)
            elif act == "DISCARD_CARD":
                disc_prod += min(2.0, val)
            elif act in ("CREATE_CARD", "COPY_CARD"):
                cre_prod += min(2.5, val)
            elif act in ("CHANNEL_ORB", "EVOKE_ORB"):
                orb_prod += min(2.5, val)
            elif act in ("GAIN_STARS", "SPEND_STARS"):
                star_forge += min(2.0, val * 0.5)
            elif act == "FORGE":
                star_forge += min(2.0, val * 0.15)
            elif act in ("SUMMON_OSTY", "SACRIFICE_OSTY"):
                osty_prod += min(2.0, 0.5 + val * 0.15)
            elif act == "HEAL_HP":
                heal_meta += min(1.5, val / 15.0)
            elif act == "UPGRADE_CARD":
                heal_meta += min(1.5, 0.5 * val)
            elif act == "GAIN_GOLD":
                heal_meta += min(1.5, val / 120.0)
            elif act in ("MODIFY_CARD_COST", "RETAIN_CARD", "RETRIEVE_CARD"):
                heal_meta += 0.6
            elif act == "REPLAY_EFFECT":
                heal_meta += 0.75
            elif act == "GAIN_INTANGIBLE":
                heal_meta += 1.2
            elif act == "LOSE_HP_SELF":
                vec[47] = max(vec[47], 0.5)  # self HP loss participates in HP-loss loops

    vec[23] = min(dmg, 40.0) / 15.0
    vec[24] = min(aoe_dmg, 30.0) / 12.0
    vec[25] = min(float(max_hits - 1), 4.0) / 3.0 if max_hits > 1 else 0.0
    vec[26] = min(blk, 30.0) / 12.0
    vec[27] = min(draw, 5.0) / 3.0
    vec[28] = min(energy, 3.0) / 2.0
    vec[29] = min(weak, 4.0) / 2.0
    vec[30] = min(vuln, 4.0) / 2.0
    vec[31] = min(poison, 12.0) / 6.0
    vec[32] = min(doom, 25.0) / 12.0
    vec[33] = min(strength, 5.0) / 3.0
    vec[34] = min(dexterity, 4.0) / 2.0
    vec[35] = min(focus, 4.0) / 2.0
    vec[36] = min(vec[36] + exh_prod, 2.5) / 2.0
    vec[37] = min(disc_prod, 2.5) / 2.0
    vec[38] = min(cre_prod, 3.0) / 2.0
    vec[39] = min(orb_prod, 3.0) / 2.0
    vec[40] = min(star_forge, 3.0) / 2.0
    vec[41] = min(osty_prod, 3.0) / 2.0
    vec[42] = min(heal_meta, 2.0)
    vec[56] = min(orb_slot, 4.0) / 2.0


def encode_card_base_token(
    card: Dict[str, Any],
    mech_table: Optional[Dict[str, Any]] = None,
) -> Tuple[float, ...]:
    """Deterministically converts a card dict into a 57-dim pure-attribute vector."""
    vec = [0.0] * len(ENTITY_BASE_FEATURE_NAMES)
    vec[0] = 1.0  # is_card

    cid = fe._norm_id(card.get("id") or card.get("card_id"))
    cname = str(card.get("name") or cid)
    ctype_raw = str(card.get("type") or "")
    is_upg = bool(card.get("is_upgraded") or card.get("upgraded") or "+" in cname)
    is_enc = bool(card.get("enchantment") or card.get("is_enchanted"))

    if is_status_or_curse_id(cid, ctype_raw):
        vec[5] = 1.0
        vec[10] = -0.5
        vec[19] = 1.0  # effectively unplayable dead draw
        return tuple(round(x, 4) for x in vec)

    entry = fe._resolve_card_entry(card, mech_table)
    meta = entry.get("meta") or {}
    ctype = str(meta.get("type") or ctype_raw or "Skill").strip()
    if ctype == "Attack":
        vec[2] = 1.0
    elif ctype == "Power":
        vec[4] = 1.0
    else:
        vec[3] = 1.0

    if fe._is_starter_strike(cid, cname):
        vec[6] = 1.0
    elif fe._is_starter_defend(cid, cname):
        vec[7] = 1.0

    if is_upg:
        vec[8] = 1.0
    if is_enc:
        vec[9] = 1.0
    vec[10] = _rarity_to_score(meta.get("rarity") or card.get("rarity"))

    c_raw = meta.get("cost")
    c_str = str(c_raw).strip().upper() if c_raw is not None else ""
    sc_str = str(meta.get("star_cost") or "").strip().upper()
    if c_str == "X" or sc_str == "X":
        vec[11] = 0.5
        vec[13] = 1.0
    elif c_str.lstrip("-").isdigit():
        cv = max(0, int(c_str))
        vec[11] = min(float(cv), 4.0) / 3.0
        if cv == 0:
            vec[12] = 1.0
    else:
        vec[11] = 1.0 / 3.0

    kws = set(meta.get("keywords") or [])
    if "EXHAUST" in kws:
        vec[14] = 1.0
        vec[36] = 1.0  # contributes to exhaust production
    if "ETHEREAL" in kws:
        vec[15] = 1.0
    if "INNATE" in kws:
        vec[16] = 1.0
    if "RETAIN" in kws:
        vec[17] = 1.0
    if "SLY" in kws:
        vec[18] = 1.0
        vec[46] = 1.0
    if "UNPLAYABLE" in kws:
        vec[19] = 1.0

    rep = max(0, int(meta.get("replay") or 0))
    vec[20] = min(float(rep), 2.0) / 2.0

    fb = entry.get("fallback") or {}
    if fb.get("has_unmodeled_mechanic"):
        vec[22] = 1.0

    _encode_mechanisms_into_vec(vec, entry.get("mechanisms") or [], replay_mult=1 + rep)
    return tuple(round(x, 4) for x in vec)


def encode_relic_base_token(
    relic: Any,
    mech_table: Optional[Dict[str, Any]] = None,
) -> Tuple[float, ...]:
    """Deterministically converts a relic dict/id into a 57-dim pure-attribute vector."""
    vec = [0.0] * len(ENTITY_BASE_FEATURE_NAMES)
    vec[1] = 1.0  # is_relic
    vec[21] = 1.0  # relics are persistent by nature

    rid = fe._norm_id(relic.get("relic_id") or relic.get("id") or relic.get("name")) if isinstance(relic, dict) else fe._norm_id(relic)
    rentry = None
    if isinstance(mech_table, dict):
        rentry = (mech_table.get("relics") or {}).get(rid)

    if isinstance(rentry, dict):
        meta = rentry.get("meta") or {}
        vec[10] = _rarity_to_score(meta.get("rarity"))
        fb = rentry.get("fallback") or {}
        if fb.get("has_unmodeled_mechanic"):
            vec[22] = 1.0
        mechs = rentry.get("mechanisms") or []
        if mechs:
            _encode_mechanisms_into_vec(vec, mechs, replay_mult=1)
        else:
            # Lightweight fallback cue extraction from raw_text for unmodeled relics
            txt = str(fb.get("raw_text") or (relic.get("description") if isinstance(relic, dict) else "") or "").lower()
            if "energy" in txt or "energy_icon" in txt:
                vec[28] = max(vec[28], 0.5)
            if "draw" in txt:
                vec[27] = max(vec[27], 0.35)
            if "block" in txt:
                vec[26] = max(vec[26], 0.4)
            if "strength" in txt:
                vec[33] = max(vec[33], 0.4)
            if "dexterity" in txt:
                vec[34] = max(vec[34], 0.4)
            if "heal" in txt or "max hp" in txt:
                vec[42] = max(vec[42], 0.5)
            if "upgrade" in txt or "enchant" in txt:
                vec[42] = max(vec[42], 0.45)
            if "gold" in txt:
                vec[42] = max(vec[42], 0.35)
    else:
        vec[10] = 0.5
        vec[22] = 1.0

    return tuple(round(x, 4) for x in vec)


def encode_entity_multiset(
    deck: Sequence[Dict[str, Any]],
    relics: Optional[Sequence[Any]] = None,
    *,
    mech_table: Optional[Dict[str, Any]] = None,
    token_cache: Optional[Dict[str, Tuple[float, ...]]] = None,
) -> List[List[float]]:
    """
    Encodes `deck ∪ relics` as a compact list of unique 59-dim tokens:
      base_57d + [log1p(count), count / deck_size (for cards) or 0.0 (for relics)].
    Identical copies are merged losslessly, making deck-size dilution explicit
    on every card token while cutting O(N^2) attention cost by ~3-4x.
    """
    cards = [c for c in (deck or []) if isinstance(c, dict)]
    deck_size = max(1, len(cards))

    grouped: Dict[Tuple[float, ...], Tuple[int, bool]] = {}
    for c in cards:
        cid = fe._norm_id(c.get("id") or c.get("card_id"))
        cname = str(c.get("name") or cid)
        is_upg = bool(c.get("is_upgraded") or c.get("upgraded") or "+" in cname)
        raw_enc = c.get("enchantment")
        enc_id = fe._norm_id(raw_enc.get("id") if isinstance(raw_enc, dict) else raw_enc)
        ckey = f"C::{cid}::{1 if is_upg else 0}::{enc_id}"
        if token_cache is not None and ckey in token_cache:
            base = token_cache[ckey]
        else:
            base = encode_card_base_token(c, mech_table=mech_table)
            if token_cache is not None and cid:
                token_cache[ckey] = base
        prev = grouped.get(base)
        grouped[base] = (prev[0] + 1, False) if prev is not None else (1, False)

    for r in (relics or []):
        if not r:
            continue
        rid = fe._norm_id(r.get("relic_id") or r.get("id") or r.get("name")) if isinstance(r, dict) else fe._norm_id(r)
        if not rid:
            continue
        rkey = f"R::{rid}"
        if token_cache is not None and rkey in token_cache:
            base = token_cache[rkey]
        else:
            base = encode_relic_base_token(r, mech_table=mech_table)
            if token_cache is not None:
                token_cache[rkey] = base
        prev = grouped.get(base)
        grouped[base] = (prev[0] + 1, True) if prev is not None else (1, True)

    tokens: List[List[float]] = []
    for base, (cnt, is_rel) in grouped.items():
        cnt_log = round(math.log1p(float(cnt)), 4)
        share = 0.0 if is_rel else round(float(cnt) / float(deck_size), 4)
        tok = list(base)
        tok.append(cnt_log)
        tok.append(share)
        tokens.append(tok)

    if not tokens:
        tokens.append([0.0] * ENTITY_DIM)
    return tokens


def encode_contexts(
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
    potion_count: int,
) -> Tuple[List[float], List[float]]:
    """Returns `(deck_ctx_10d, run_ctx_12d)` with strict orthogonality (no deck/relic counts in run_ctx)."""
    char_u = str(character or "").upper().strip()
    char_oh = [1.0 if char_u == c else 0.0 for c in CHARACTER_VOCAB]
    shared_prog = char_oh + [
        round(float(max(1, act)) / 3.0, 4),
        round(float(max(0, floor)) / 48.0, 4),
        round(float(max(0, ascension)) / 10.0, 4),
    ]
    deck_ctx = shared_prog + [
        round(math.log1p(float(max(0, deck_size))) / 4.0, 4),
        round(math.log1p(float(max(0, relic_count))) / 3.0, 4),
    ]
    safe_max_hp = max(1, int(max_hp or 70))
    hp_pct = max(0.0, min(1.5, float(hp or 0) / float(safe_max_hp)))
    run_ctx = shared_prog + [
        round(hp_pct, 4),
        round(float(max(0, hp or 0)) / 100.0, 4),
        round(math.log1p(float(max(0, gold or 0))) / 7.0, 4),
        round(float(max(0, potion_count or 0)) / 3.0, 4),
    ]
    return deck_ctx, run_ctx


# ---------------------------------------------------------------------------
# Pure-Python Neural Primitives (exact parity with PyTorch)
# ---------------------------------------------------------------------------

def _linear_vec(x: Sequence[float], weight: Sequence[Sequence[float]], bias: Sequence[float]) -> List[float]:
    return [_dot(w_row, x) + b for w_row, b in zip(weight, bias)]


def _layernorm_vec(x: Sequence[float], weight: Sequence[float], bias: Sequence[float], eps: float = 1e-5) -> List[float]:
    n = len(x)
    mean = sum(x) / n
    var = sum((v - mean) * (v - mean) for v in x) / n
    inv_std = 1.0 / math.sqrt(var + eps)
    return [((v - mean) * inv_std) * w + b for v, w, b in zip(x, weight, bias)]


def _multihead_attention(
    queries: List[List[float]],
    keys_vals: List[List[float]],
    q_w: List[List[float]], q_b: List[float],
    k_w: List[List[float]], k_b: List[float],
    v_w: List[List[float]], v_b: List[float],
    o_w: List[List[float]], o_b: List[float],
    n_heads: int,
) -> List[List[float]]:
    d_model = len(q_b)
    head_dim = d_model // n_heads
    scale = 1.0 / math.sqrt(float(head_dim))

    q_proj = [_linear_vec(q, q_w, q_b) for q in queries]
    k_proj = [_linear_vec(k, k_w, k_b) for k in keys_vals]
    v_proj = [_linear_vec(v, v_w, v_b) for v in keys_vals]

    n_q = len(q_proj)
    n_k = len(k_proj)
    outputs: List[List[float]] = [[0.0] * d_model for _ in range(n_q)]

    for h in range(n_heads):
        lo = h * head_dim
        hi = lo + head_dim
        k_slices = [kp[lo:hi] for kp in k_proj]
        v_cols = [[vp[lo + d] for vp in v_proj] for d in range(head_dim)]
        for qi in range(n_q):
            qs = q_proj[qi][lo:hi]
            scores = [_dot(qs, ks) * scale for ks in k_slices]
            max_s = max(scores)
            exps = [math.exp(s - max_s) for s in scores]
            inv_sum = 1.0 / max(1e-12, sum(exps))
            weights = [e * inv_sum for e in exps]
            out_row = outputs[qi]
            for d in range(head_dim):
                out_row[lo + d] = _dot(weights, v_cols[d])

    return [_linear_vec(row, o_w, o_b) for row in outputs]


def _get_mech_table_for_char(character: str, build_id: str = "v0.115.0") -> Optional[Dict[str, Any]]:
    char_l = str(character or "").lower().strip()
    key = f"{build_id}::{char_l}"
    if key in _MECH_TABLES_CACHE:
        return _MECH_TABLES_CACHE[key]
    path = os.path.join(DATA_DIR, f"mechanisms_{build_id}_{char_l}.json")
    if not os.path.isfile(path):
        return None
    tbl = fe.load_mechanism_table(path)
    if tbl is not None:
        _MECH_TABLES_CACHE[key] = tbl
    return tbl


class SynergyHeadModel:
    """Loaded, schema-verified pure-Python Set Attention synergy & upside model."""

    def __init__(self, bundle: Dict[str, Any], source_path: str = ""):
        self.source_path = source_path
        self.build_id = str(bundle.get("build_id") or "v0.115.0")
        self.schema_hash = str(bundle.get("schema_hash") or "")
        cfg = bundle.get("config") or {}
        self.d_model = int(cfg.get("d_model") or 40)
        self.n_heads = int(cfg.get("n_heads") or 4)
        self.n_pma_seeds = int(cfg.get("n_pma_seeds") or 4)
        self.upside_scale = float(cfg.get("upside_scale") or 1.0)
        self.weights = bundle["weights"]
        self._token_caches: Dict[str, Dict[str, Tuple[float, ...]]] = {}

    @classmethod
    def from_file(
        cls,
        bundle_path: str,
        *,
        expected_build_id: Optional[str] = None,
        allow_build_drift: bool = False,
    ) -> Optional["SynergyHeadModel"]:
        if not bundle_path or not os.path.isfile(bundle_path):
            return None
        try:
            with open(bundle_path, "r", encoding="utf-8") as fp:
                bundle = json.load(fp)
        except Exception:
            return None
        if not isinstance(bundle, dict) or "weights" not in bundle:
            return None
        if str(bundle.get("schema_hash") or "") != compute_synergy_schema_hash():
            return None
        if expected_build_id and not allow_build_drift:
            bbid = str(bundle.get("build_id") or "")
            if bbid and bbid != str(expected_build_id):
                return None
        return cls(bundle, source_path=bundle_path)

    def _run_context_baseline(self, run_ctx: List[float]) -> List[float]:
        w = self.weights
        h = _linear_vec(run_ctx, w["ctx_fc1.weight"], w["ctx_fc1.bias"])
        h = [_gelu(v) for v in h]
        h = _layernorm_vec(h, w["ctx_ln1.weight"], w["ctx_ln1.bias"])
        return _linear_vec(h, w["ctx_out.weight"], w["ctx_out.bias"])

    def _run_deck_synergy_branch(self, tokens: List[List[float]], deck_ctx: List[float]) -> List[float]:
        w = self.weights
        # 1. Token Input Projection + GELU + LN
        h = [
            _layernorm_vec(
                [_gelu(v) for v in _linear_vec(tok, w["tok_proj.weight"], w["tok_proj.bias"])],
                w["tok_ln.weight"],
                w["tok_ln.bias"],
            )
            for tok in tokens
        ]

        # 2. Pre-LN Self-Attention Block (Card <-> Card & Card <-> Relic)
        h_ln1 = [_layernorm_vec(row, w["sab_ln1.weight"], w["sab_ln1.bias"]) for row in h]
        attn_out = _multihead_attention(
            h_ln1, h_ln1,
            w["sab_q.weight"], w["sab_q.bias"],
            w["sab_k.weight"], w["sab_k.bias"],
            w["sab_v.weight"], w["sab_v.bias"],
            w["sab_o.weight"], w["sab_o.bias"],
            self.n_heads,
        )
        h = [[a + b for a, b in zip(r1, r2)] for r1, r2 in zip(h, attn_out)]

        # Pre-LN FFN
        h_ln2 = [_layernorm_vec(row, w["sab_ln2.weight"], w["sab_ln2.bias"]) for row in h]
        ffn_out = [
            _linear_vec(
                [_gelu(v) for v in _linear_vec(row, w["sab_ff1.weight"], w["sab_ff1.bias"])],
                w["sab_ff2.weight"],
                w["sab_ff2.bias"],
            )
            for row in h_ln2
        ]
        h = [[a + b for a, b in zip(r1, r2)] for r1, r2 in zip(h, ffn_out)]

        # 3. Pooling by Multihead Attention (PMA, K learned synergy queries) + Mean + Max
        seeds = w["pma_seeds"]  # [K, d_model]
        h_kv = [_layernorm_vec(row, w["pma_ln_kv.weight"], w["pma_ln_kv.bias"]) for row in h]
        pma_raw = _multihead_attention(
            seeds, h_kv,
            w["pma_q.weight"], w["pma_q.bias"],
            w["pma_k.weight"], w["pma_k.bias"],
            w["pma_v.weight"], w["pma_v.bias"],
            w["pma_o.weight"], w["pma_o.bias"],
            self.n_heads,
        )
        # Project each PMA seed vector down (d_model -> d_pma_out) and flatten
        pma_flat: List[float] = []
        for s_vec in pma_raw:
            proj = _linear_vec(s_vec, w["pma_down.weight"], w["pma_down.bias"])
            pma_flat.extend(_gelu(v) for v in proj)

        n_tok = float(len(h))
        d = self.d_model
        mean_pool = [sum(row[j] for row in h) / n_tok for j in range(d)]
        max_pool = [max(row[j] for row in h) for j in range(d)]

        # 4. Fusion MLP -> 4 pure deck+relic synergy residuals
        fused = pma_flat + mean_pool + max_pool + deck_ctx
        z = _linear_vec(fused, w["head_fc1.weight"], w["head_fc1.bias"])
        z = [_gelu(v) for v in z]
        z = _layernorm_vec(z, w["head_ln1.weight"], w["head_ln1.bias"])
        return _linear_vec(z, w["head_out.weight"], w["head_out.bias"])

    def evaluate_state(
        self,
        *,
        deck: Sequence[Dict[str, Any]],
        relics: Optional[Sequence[Any]] = None,
        potions: Optional[Sequence[Any]] = None,
        character: str = "SILENT",
        act: int = 1,
        floor: int = 1,
        ascension: int = 10,
        hp: int = 70,
        max_hp: int = 70,
        gold: int = 0,
        mech_table: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, float]:
        """Evaluates both ContextBaseline and pure Deck+Relic Set-Attention synergy upside."""
        char_u = str(character or "").upper().strip()
        if char_u not in CHARACTER_VOCAB:
            return {"available": 0.0}
        tbl = mech_table if mech_table is not None else _get_mech_table_for_char(char_u, self.build_id)
        tcache = self._token_caches.setdefault(char_u, {}) if mech_table is None else None
        tokens = encode_entity_multiset(deck, relics, mech_table=tbl, token_cache=tcache)

        pot_cnt = sum(1 for p in (potions or []) if p)
        deck_ctx, run_ctx = encode_contexts(
            character=char_u,
            act=act,
            floor=floor,
            ascension=ascension,
            deck_size=len(deck or []),
            relic_count=len(relics or []),
            hp=hp,
            max_hp=max_hp,
            gold=gold,
            potion_count=pot_cnt,
        )
        base_out = self._run_context_baseline(run_ctx)
        syn_out = self._run_deck_synergy_branch(tokens, deck_ctx)

        # Outputs: [0]=p50_future_floors, [1]=p80_future_floors, [2]=next_act_logit, [3]=future_avg_hp_loss
        pred_p50 = max(0.0, base_out[0] + syn_out[0])
        pred_p80 = max(pred_p50, base_out[1] + syn_out[1])
        pred_act_prob = _sigmoid(base_out[2] + syn_out[2])
        pred_hp_loss = max(0.0, base_out[3] + syn_out[3])

        # Pure deck-synergy upside composite: emphasizes upper-tail P80 ceiling + Act-clear log-odds
        upside_score = 0.65 * syn_out[1] + 0.35 * syn_out[0] + 3.0 * syn_out[2] - 0.15 * syn_out[3]

        return {
            "synergy_p50_floors": round(syn_out[0], 3),
            "synergy_p80_floors": round(syn_out[1], 3),
            "synergy_next_act_logit": round(syn_out[2], 4),
            "synergy_future_hp_loss": round(syn_out[3], 3),
            "upside_score": round(upside_score, 3),
            "pred_p50_floors": round(pred_p50, 2),
            "pred_p80_floors": round(pred_p80, 2),
            "pred_next_act_prob": round(pred_act_prob, 4),
            "pred_future_hp_loss": round(pred_hp_loss, 2),
        }

    def evaluate_card_candidates_upside(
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
        """Counterfactual Set-Attention upside deltas (`+card` vs SKIP)."""
        skip_eval = self.evaluate_state(
            deck=base_deck, relics=relics, potions=potions,
            character=character, act=act, floor=floor, ascension=ascension,
            hp=hp, max_hp=max_hp, gold=gold,
        )
        if skip_eval.get("available") == 0.0:
            return {"available": False}
        cands: List[Dict[str, Any]] = []
        eval_cache: Dict[Tuple[str, bool, str], Dict[str, float]] = {}
        for c in candidate_cards:
            cid = fe._norm_id(c.get("id") or c.get("card_id") or c.get("name"))
            cname = str(c.get("name") or cid)
            is_upg = bool(c.get("is_upgraded") or c.get("upgraded") or "+" in cname)
            raw_enc = c.get("enchantment")
            enc_id = fe._norm_id(raw_enc.get("id") if isinstance(raw_enc, dict) else raw_enc)
            ck = (cid, is_upg, enc_id)
            c_eval = eval_cache.get(ck)
            if c_eval is None:
                hyp_deck = list(base_deck) + [c]
                c_eval = self.evaluate_state(
                    deck=hyp_deck, relics=relics, potions=potions,
                    character=character, act=act, floor=floor, ascension=ascension,
                    hp=hp, max_hp=max_hp, gold=gold,
                )
                eval_cache[ck] = c_eval
            cands.append({
                "id": cid,
                "name": str(c.get("name") or c.get("id") or ""),
                "delta_upside_p80": round(c_eval["synergy_p80_floors"] - skip_eval["synergy_p80_floors"], 3),
                "delta_upside_p50": round(c_eval["synergy_p50_floors"] - skip_eval["synergy_p50_floors"], 3),
                "delta_next_act_prob": round(c_eval["pred_next_act_prob"] - skip_eval["pred_next_act_prob"], 4),
                "delta_upside_score": round(c_eval["upside_score"] - skip_eval["upside_score"], 3),
                "pred_p80_floors": c_eval["pred_p80_floors"],
            })
        return {"available": True, "baseline": skip_eval, "candidates": cands}

    def evaluate_removal_candidates_upside(
        self,
        *,
        base_deck: Sequence[Dict[str, Any]],
        target_indices: Sequence[int],
        relics: Optional[Sequence[Any]] = None,
        potions: Optional[Sequence[Any]] = None,
        character: str = "SILENT",
        act: int = 1,
        floor: int = 1,
        ascension: int = 10,
        hp: int = 70,
        max_hp: int = 70,
        gold: int = 0,
        removal_price: int = 75,
    ) -> Dict[str, Any]:
        """Counterfactual Set-Attention upside deltas for removing specific deck cards."""
        base_eval = self.evaluate_state(
            deck=base_deck, relics=relics, potions=potions,
            character=character, act=act, floor=floor, ascension=ascension,
            hp=hp, max_hp=max_hp, gold=gold,
        )
        if base_eval.get("available") == 0.0:
            return {"available": False}
        gold_after = max(0, int(gold) - max(0, int(removal_price)))
        out: List[Dict[str, Any]] = []
        for rm_idx in target_indices:
            if not (0 <= rm_idx < len(base_deck)):
                continue
            card = base_deck[rm_idx]
            hyp_deck = [c for i, c in enumerate(base_deck) if i != rm_idx]
            c_eval = self.evaluate_state(
                deck=hyp_deck, relics=relics, potions=potions,
                character=character, act=act, floor=floor, ascension=ascension,
                hp=hp, max_hp=max_hp, gold=gold_after,
            )
            out.append({
                "id": fe._norm_id(card.get("id") or card.get("card_id") or card.get("name")),
                "name": str(card.get("name") or card.get("id") or ""),
                "deck_index": rm_idx,
                "delta_upside_p80": round(c_eval["synergy_p80_floors"] - base_eval["synergy_p80_floors"], 3),
                "delta_upside_p50": round(c_eval["synergy_p50_floors"] - base_eval["synergy_p50_floors"], 3),
                "delta_next_act_prob": round(c_eval["pred_next_act_prob"] - base_eval["pred_next_act_prob"], 4),
                "delta_upside_score": round(c_eval["upside_score"] - base_eval["upside_score"], 3),
            })
        return {"available": True, "baseline": base_eval, "candidates": out}

    def evaluate_relic_candidates_upside(
        self,
        *,
        base_deck: Sequence[Dict[str, Any]],
        candidate_relics: Sequence[Dict[str, Any]],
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
        """Counterfactual Set-Attention upside deltas for adding purchasable shop relics."""
        base_eval = self.evaluate_state(
            deck=base_deck, relics=relics, potions=potions,
            character=character, act=act, floor=floor, ascension=ascension,
            hp=hp, max_hp=max_hp, gold=gold,
        )
        if base_eval.get("available") == 0.0:
            return {"available": False}
        out: List[Dict[str, Any]] = []
        for r in candidate_relics:
            rid = fe._norm_id(r.get("relic_id") or r.get("id") or r.get("name"))
            rname = str(r.get("relic_name") or r.get("name") or rid)
            price = int(r.get("price") if r.get("price") is not None else r.get("cost", 0) or 0)
            hyp_relics = list(relics or []) + [{"id": rid, "name": rname}]
            c_eval = self.evaluate_state(
                deck=base_deck, relics=hyp_relics, potions=potions,
                character=character, act=act, floor=floor, ascension=ascension,
                hp=hp, max_hp=max_hp, gold=max(0, int(gold) - max(0, price)),
            )
            out.append({
                "id": rid,
                "name": rname,
                "delta_upside_p80": round(c_eval["synergy_p80_floors"] - base_eval["synergy_p80_floors"], 3),
                "delta_upside_p50": round(c_eval["synergy_p50_floors"] - base_eval["synergy_p50_floors"], 3),
                "delta_next_act_prob": round(c_eval["pred_next_act_prob"] - base_eval["pred_next_act_prob"], 4),
                "delta_upside_score": round(c_eval["upside_score"] - base_eval["upside_score"], 3),
            })
        return {"available": True, "baseline": base_eval, "candidates": out}


def load_synergy_head(
    build_id: str = "v0.115.0",
    *,
    bundle_path: Optional[str] = None,
    use_cache: bool = True,
) -> Optional[SynergyHeadModel]:
    bid = str(build_id or "v0.115.0").strip()
    path = bundle_path or os.path.join(DATA_DIR, f"synergy_head_{bid}.json")
    cache_key = f"{path}::{bid}"
    if use_cache and cache_key in _SYNERGY_CACHE:
        return _SYNERGY_CACHE[cache_key]
    model = SynergyHeadModel.from_file(path, expected_build_id=bid)
    if use_cache:
        _SYNERGY_CACHE[cache_key] = model
    return model


def clear_synergy_head_cache() -> None:
    _SYNERGY_CACHE.clear()
    _MECH_TABLES_CACHE.clear()


def is_synergy_head_cruise_enabled() -> bool:
    """
    Returns True when Track 2 (autonomous local cruise Set-Attention upside tie-breaker
    inside the Risk-Gate safe pool) is active.
    Controlled by `STS2_SYNERGY_HEAD_ENABLED=1|0` env var or `strategy_params.json`.
    """
    env_v = os.environ.get("STS2_SYNERGY_HEAD_ENABLED")
    if env_v is not None and env_v.strip() != "":
        return env_v.strip().lower() in ("1", "true", "yes", "on")
    try:
        from .. import adaptive
        if adaptive.is_test_isolation_active(adaptive.STRATEGY_PARAMS_PATH):
            return False
        return bool(adaptive.get_macro_param("synergy_head_enabled", False))
    except Exception:
        return False


def _resolve_upside_scale(model: SynergyHeadModel) -> float:
    env_v = os.environ.get("STS2_SYNERGY_SCALE")
    if env_v is not None and env_v.strip() != "":
        try:
            return max(0.0, min(2.0, float(env_v.strip())))
        except ValueError:
            pass
    return max(0.0, min(2.0, float(getattr(model, "upside_scale", 1.0) or 1.0)))


def score_card_reward_upside_adjustment(
    model: SynergyHeadModel,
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
    """
    Track-2 decoupled three-layer upside bonus for card rewards.
    NEVER boosts a card vetoed by Layer-1 Risk Gate or a Curse/Status card.
    """
    cf = model.evaluate_card_candidates_upside(
        base_deck=base_deck, candidate_cards=candidate_cards,
        relics=relics, potions=potions, character=character,
        act=act, floor=floor, ascension=ascension, hp=hp, max_hp=max_hp, gold=gold,
    )
    if not cf.get("available"):
        return {}
    out: Dict[Any, Dict[str, Any]] = {}
    rg_map = rg_adjustments or {}
    u_scale = _resolve_upside_scale(model)
    for pos, (card, cand) in enumerate(zip(candidate_cards, cf["candidates"])):
        c_idx = int(card.get("index", pos))
        cid = fe._norm_id(card.get("id") or card.get("card_id"))
        if is_status_or_curse_id(cid, str(card.get("type") or "")):
            continue
        du = float(cand["delta_upside_score"]) * u_scale
        eff_du = du if abs(du) >= 0.12 else 0.0
        bonus = max(-7.0, min(10.0, 5.5 * eff_du))
        # Layer-1 hard safety gate: never let upside rescue a P90-vetoed risky pick
        rg_info = rg_map.get(c_idx)
        if isinstance(rg_info, dict) and (rg_info.get("veto") or float(rg_info.get("delta_p90_loss") or 0.0) > 1.2):
            bonus = min(0.0, bonus)
        out[c_idx] = {
            "bonus": round(bonus, 2),
            "delta_upside_p80": cand["delta_upside_p80"],
            "delta_upside_score": du,
            "delta_next_act_prob": cand["delta_next_act_prob"],
        }
    return out


def score_shop_upside_adjustments(
    model: SynergyHeadModel,
    *,
    base_deck: Sequence[Dict[str, Any]],
    card_items: Optional[Sequence[Tuple[Any, Dict[str, Any]]]] = None,
    relic_items: Optional[Sequence[Tuple[Any, Dict[str, Any]]]] = None,
    relics: Optional[Sequence[Any]] = None,
    potions: Optional[Sequence[Any]] = None,
    character: str = "SILENT",
    act: int = 1,
    floor: int = 1,
    ascension: int = 10,
    hp: int = 70,
    max_hp: int = 70,
    gold: int = 0,
    rg_card_adj: Optional[Dict[Any, Dict[str, Any]]] = None,
    rg_relic_adj: Optional[Dict[Any, Dict[str, Any]]] = None,
) -> Dict[str, Dict[Any, Dict[str, Any]]]:
    """Track-2 decoupled three-layer upside bonus for shop cards and relics."""
    card_out: Dict[Any, Dict[str, Any]] = {}
    relic_out: Dict[Any, Dict[str, Any]] = {}
    rg_c = rg_card_adj or {}
    rg_r = rg_relic_adj or {}
    u_scale = _resolve_upside_scale(model)

    if card_items:
        cf = model.evaluate_card_candidates_upside(
            base_deck=base_deck, candidate_cards=[c for _, c in card_items],
            relics=relics, potions=potions, character=character,
            act=act, floor=floor, ascension=ascension, hp=hp, max_hp=max_hp, gold=gold,
        )
        if cf.get("available"):
            for (idx, card), cand in zip(card_items, cf["candidates"]):
                cid = fe._norm_id(card.get("id") or card.get("card_id"))
                if is_status_or_curse_id(cid, str(card.get("type") or "")):
                    continue
                du = float(cand["delta_upside_score"]) * u_scale
                eff_du = du if abs(du) >= 0.12 else 0.0
                bonus = max(-6.0, min(9.0, 5.0 * eff_du))
                rg_info = rg_c.get(idx)
                if isinstance(rg_info, dict) and (rg_info.get("veto") or float(rg_info.get("delta_p90_loss") or 0.0) > 1.2):
                    bonus = min(0.0, bonus)
                card_out[idx] = {
                    "bonus": round(bonus, 2),
                    "delta_upside_p80": cand["delta_upside_p80"],
                    "delta_upside_score": du,
                }

    if relic_items:
        rcf = model.evaluate_relic_candidates_upside(
            base_deck=base_deck, candidate_relics=[r for _, r in relic_items],
            relics=relics, potions=potions, character=character,
            act=act, floor=floor, ascension=ascension, hp=hp, max_hp=max_hp, gold=gold,
        )
        if rcf.get("available"):
            for (idx, _), cand in zip(relic_items, rcf["candidates"]):
                du = float(cand["delta_upside_score"]) * u_scale
                eff_du = du if abs(du) >= 0.12 else 0.0
                bonus = max(-6.0, min(12.0, 7.0 * eff_du))
                rg_info = rg_r.get(idx)
                if isinstance(rg_info, dict) and (rg_info.get("veto") or float(rg_info.get("delta_p90_loss") or 0.0) > 1.2):
                    bonus = min(0.0, bonus)
                relic_out[idx] = {
                    "bonus": round(bonus, 2),
                    "delta_upside_p80": cand["delta_upside_p80"],
                    "delta_upside_score": du,
                }

    return {"card_adjustments": card_out, "relic_adjustments": relic_out}

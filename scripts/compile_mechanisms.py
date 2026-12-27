#!/usr/bin/env python3
"""
STS2 Offline Mechanism Table Compiler (Phase 1).

1. Deterministically compiles raw ModelDb catalog entries (cards base+upgraded,
   relics, enchantments) into strict STS2 Causal Mechanism JSON using
   `semantic_sieve.sieve_card_text` and STS2-native pattern extractors.
2. Filters out deprecated/mock entries and scopes character-exclusive relic pools.
3. Flags residual/unmodeled entries (`fallback.has_unmodeled_mechanic = true`)
   and can export compact LLM review batches (`--export-llm-batch`) and merge
   curated patches (`--merge-llm-batch`).
"""

import argparse
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from sts2_auto.core.semantic_sieve import sieve_card_text

SCHEMA_PATH = os.path.join(PROJECT_ROOT, "sts2_auto", "data", "mechanism_schema.json")
ENERGY_ICON_RE = r"\[(?:[a-z_]*_)?energy[^\]]*\]"
STAR_ICON_RE = r"\[(?:[a-z_]*_)?star[^\]]*\]"

_CHARACTER_POOL_KEYS = ("IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER", "FOOL")


def load_schema(schema_path: str = SCHEMA_PATH) -> Dict[str, Any]:
    with open(schema_path, "r", encoding="utf-8") as fp:
        return json.load(fp)


def _norm_id(raw: Any) -> str:
    s = str(raw or "").upper().strip()
    for pref in ("CARD.", "RELIC.", "POTION.", "ENCHANTMENT."):
        if s.startswith(pref):
            s = s[len(pref):]
    return s


def _parse_cost_field(raw: Any) -> Any:
    if raw is None:
        return None
    s = str(raw).strip().upper()
    if s == "X":
        return "X"
    if s.lstrip("-").isdigit():
        return int(s)
    return s or None


def _extract_keywords(atomic: Dict[str, Any], raw_card: Dict[str, Any]) -> List[str]:
    kws: List[str] = []
    for kw_key, enum_name in (
        ("exhaust", "EXHAUST"),
        ("ethereal", "ETHEREAL"),
        ("innate", "INNATE"),
        ("retain", "RETAIN"),
        ("sly", "SLY"),
        ("eternal", "ETERNAL"),
        ("unplayable", "UNPLAYABLE"),
    ):
        if atomic.get(kw_key):
            kws.append(enum_name)
    if int(atomic.get("replay") or 0) > 0:
        kws.append("REPLAY")

    desc_low = str(raw_card.get("description") or "").lower()
    raw_kw_names = [
        str(k.get("name") or k.get("id") or "" if isinstance(k, dict) else k).lower()
        for k in (raw_card.get("keywords") or [])
    ]
    if "bound" in raw_kw_names or re.search(r"\bbound\b", desc_low):
        if "BOUND" not in kws:
            kws.append("BOUND")
    return kws


def _make_effect(
    action: str,
    target: str,
    amount: Any = 1,
    *,
    timing: str = "NOW",
    subtype: str = "NONE",
    scaling: str = "FIXED",
    hits: int = 1,
) -> Dict[str, Any]:
    eff: Dict[str, Any] = {
        "action": action,
        "target": target,
        "subtype": subtype,
        "amount": amount,
        "scaling": scaling,
        "timing": timing,
    }
    if hits != 1:
        eff["hits"] = hits
    return eff


def _make_mech(
    effects: List[Dict[str, Any]],
    *,
    scope: str = "IMMEDIATE",
    trigger: str = "ON_PLAY",
    trigger_filter: str = "NONE",
    conditions: Optional[List[str]] = None,
) -> Dict[str, Any]:
    return {
        "scope": scope,
        "trigger": trigger,
        "trigger_filter": trigger_filter,
        "conditions": list(conditions or []),
        "effects": effects,
    }


_MP_TEXT_RE = re.compile(
    r"\b(?:ally|allies|all players|another player|other players|everyone's)\b",
    re.I,
)


def _target_for_enemy_effect(target_type: str, is_aoe: bool, desc_low: str) -> str:
    if is_aoe or "all enemies" in desc_low:
        return "ALL_ENEMIES"
    if "random enemy" in desc_low or "random_enemy" in target_type.lower():
        return "RANDOM_ENEMY"
    return "SINGLE_ENEMY"


def compile_card_variant(
    card_root: Dict[str, Any],
    variant_obj: Dict[str, Any],
    variant_name: str,
) -> Dict[str, Any]:
    """Deterministically compiles one card variant ('base' or 'upgraded') into STS2 mechanism JSON."""
    cid = _norm_id(card_root.get("id") or variant_obj.get("id"))
    desc = str(variant_obj.get("description") or "").strip()
    desc_low = desc.lower()
    ctype = str(variant_obj.get("type") or card_root.get("type") or "Skill").strip()
    rarity = str(variant_obj.get("rarity") or card_root.get("rarity") or "Common").strip()
    pool = str(variant_obj.get("pool") or card_root.get("pool") or ("COLORLESS" if card_root.get("is_colorless") else "")).strip()
    target_type = str(variant_obj.get("target_type") or card_root.get("target_type") or "None").strip()

    sieve_input = {
        "id": cid,
        "name": variant_obj.get("name") or card_root.get("name") or cid,
        "type": ctype,
        "cost": variant_obj.get("cost"),
        "star_cost": variant_obj.get("star_cost"),
        "description": desc,
        "keywords": variant_obj.get("keywords") or [],
    }
    sieved = sieve_card_text(sieve_input, in_combat=True)
    atomic = sieved["atomic"]
    residuals = list(sieved["residual_clauses"])
    keywords = _extract_keywords(atomic, sieve_input)

    effects: List[Dict[str, Any]] = []
    extra_mechs: List[Dict[str, Any]] = []

    is_aoe = bool(atomic.get("is_aoe"))
    enemy_target = _target_for_enemy_effect(target_type, is_aoe, desc_low)

    # 1. Damage
    dmg = int(atomic.get("damage") or 0)
    if dmg > 0:
        hits = max(1, int(atomic.get("hits") or 1))
        scaling = "X_COST" if atomic.get("x_times") else "FIXED"
        action = "DEAL_DAMAGE_ALL" if enemy_target == "ALL_ENEMIES" else "DEAL_DAMAGE"
        effects.append(_make_effect(action, enemy_target, dmg, scaling=scaling, hits=hits))

    osty_dmg = int(atomic.get("osty_damage") or 0)
    if osty_dmg > 0:
        effects.append(_make_effect("OSTY_ATTACK", enemy_target, osty_dmg))

    # 2. Block
    blk = int(atomic.get("block") or 0)
    if blk > 0:
        effects.append(_make_effect("GAIN_BLOCK", "SELF", blk))

    # 3. Draw & Energy & Stars
    draw_n = int(atomic.get("draw") or 0)
    if draw_n > 0:
        effects.append(_make_effect("DRAW_CARD", "SELF", draw_n))

    e_gain = int(atomic.get("energy_gain") or 0)
    if e_gain > 0:
        effects.append(_make_effect("GAIN_ENERGY", "SELF", e_gain))

    next_e = int(atomic.get("next_turn_energy") or 0)
    if next_e > 0:
        effects.append(_make_effect("GAIN_NEXT_TURN_ENERGY", "SELF", next_e, timing="NEXT_TURN"))

    s_gain = int(atomic.get("star_gain") or 0)
    if s_gain > 0:
        effects.append(_make_effect("GAIN_STARS", "SELF", s_gain))

    star_cost_val = _parse_cost_field(variant_obj.get("star_cost"))
    if isinstance(star_cost_val, int) and star_cost_val > 0:
        effects.append(_make_effect("SPEND_STARS", "SELF", star_cost_val))
    elif star_cost_val == "X":
        effects.append(_make_effect("SPEND_STARS", "SELF", 1, scaling="X_COST"))

    # 4. Self HP loss
    self_hp = int(atomic.get("self_hp_loss") or 0)
    if self_hp > 0:
        effects.append(_make_effect("LOSE_HP_SELF", "SELF", self_hp))

    # 5. Debuffs (strict timing separation: Poison = ENEMY_SOT, Doom = ENEMY_EOT)
    vuln = int(atomic.get("vulnerable") or 0)
    if vuln > 0:
        effects.append(_make_effect("APPLY_VULNERABLE", enemy_target, vuln))
    weak = int(atomic.get("weak") or 0)
    if weak > 0:
        effects.append(_make_effect("APPLY_WEAK", enemy_target, weak))
    poison = int(atomic.get("poison") or 0)
    if poison > 0:
        effects.append(_make_effect("APPLY_POISON", enemy_target, poison, timing="ENEMY_SOT"))
    doom = int(atomic.get("doom") or 0)
    if doom > 0:
        effects.append(_make_effect("APPLY_DOOM", enemy_target, doom, timing="ENEMY_EOT"))

    # 6. Buffs & Class Resources
    for stat_k, act_name in (
        ("strength", "GAIN_STRENGTH"),
        ("dexterity", "GAIN_DEXTERITY"),
        ("vigor", "GAIN_VIGOR"),
        ("plating", "GAIN_PLATING"),
        ("stretch", "GAIN_STRETCH"),
        ("focus", "GAIN_FOCUS"),
        ("orb_slots", "GAIN_ORB_SLOT"),
        ("forge", "FORGE"),
        ("summon", "SUMMON_OSTY"),
    ):
        val = int(atomic.get(stat_k) or 0)
        if val > 0:
            tgt = "OSTY" if act_name == "SUMMON_OSTY" else ("ORB_QUEUE" if act_name in ("GAIN_FOCUS", "GAIN_ORB_SLOT") else "SELF")
            effects.append(_make_effect(act_name, tgt, val))

    # 6b. Temporary "this turn" buffs split out by semantic_sieve into temp_* atomics
    for temp_k, act_name, tgt in (
        ("temp_strength", "GAIN_STRENGTH", "SELF"),
        ("temp_dexterity", "GAIN_DEXTERITY", "SELF"),
        ("temp_focus", "GAIN_FOCUS", "ORB_QUEUE"),
    ):
        tval = int(atomic.get(temp_k) or 0)
        if tval > 0:
            extra_mechs.append(_make_mech([_make_effect(act_name, tgt, tval)], scope="TURN_LOCAL"))

    # 7. Orbs
    orb_counts: Dict[str, int] = {}
    for orb in (atomic.get("channel") or []):
        ok = str(orb).upper()
        orb_counts[ok] = orb_counts.get(ok, 0) + 1
    for ok, cnt in orb_counts.items():
        if ok in ("LIGHTNING", "FROST", "DARK", "GLASS", "PLASMA"):
            effects.append(_make_effect("CHANNEL_ORB", "ORB_QUEUE", cnt, subtype=ok))
    if atomic.get("evoke"):
        ev_cnt = max(1, int(atomic.get("evoke_count") or 1))
        effects.append(_make_effect("EVOKE_ORB", "ORB_QUEUE", ev_cnt, scaling="PER_ORB" if atomic.get("evoke_all") else "FIXED"))

    # 8. Secondary deterministic STS2 clause recognizers (only consume exact, unambiguous clauses)
    remaining_residuals: List[str] = []
    for clause in residuals:
        cl = clause.strip()
        cl_low = cl.lower()
        matched = False

        # Discard N card(s) / Discard your Hand
        m_disc = re.fullmatch(r"discard\s+(\d+|a|an)\s+cards?(?:\s+at\s+random)?", cl_low)
        if m_disc:
            n = 1 if m_disc.group(1) in ("a", "an") else int(m_disc.group(1))
            effects.append(_make_effect("DISCARD_CARD", "HAND", n))
            matched = True
        elif cl_low == "discard your hand":
            effects.append(_make_effect("DISCARD_CARD", "HAND", 1, scaling="PER_CARD_IN_HAND"))
            matched = True

        # Exhaust N card(s)
        if not matched:
            m_exh = re.fullmatch(r"exhaust\s+(\d+|a|an)\s+(?:random\s+)?cards?(?:\s+in\s+your\s+hand)?", cl_low)
            if m_exh:
                n = 1 if m_exh.group(1) in ("a", "an") else int(m_exh.group(1))
                effects.append(_make_effect("EXHAUST_CARD", "HAND", n))
                matched = True

        # Add N (Inky) Shiv(s)(+) into your Hand
        if not matched:
            m_shiv = re.fullmatch(r"add\s+(\d+|a|an)\s+(?:inky\s+)?shivs?\+?\s+(?:into|to)\s+your\s+hand", cl_low)
            if m_shiv:
                n = 1 if m_shiv.group(1) in ("a", "an") else int(m_shiv.group(1))
                effects.append(_make_effect("CREATE_CARD", "HAND", n, subtype="SHIV"))
                if "inky" in cl_low:
                    effects.append(_make_effect("APPLY_WEAK", "SINGLE_ENEMY", n))
                matched = True

        # Add N Soul(s)
        if not matched:
            m_soul = re.fullmatch(r"add\s+(\d+|a|an)\s+souls?\s+(?:into|to)\s+your\s+(hand|draw\s+pile|discard\s+pile)", cl_low)
            if m_soul:
                n = 1 if m_soul.group(1) in ("a", "an") else int(m_soul.group(1))
                loc = m_soul.group(2)
                tgt = "HAND" if "hand" in loc else ("DRAW_PILE" if "draw" in loc else "DISCARD_PILE")
                effects.append(_make_effect("CREATE_CARD", tgt, n, subtype="SOUL"))
                matched = True

        # Gain N Thorns / Intangible / Temp Dexterity
        if not matched:
            m_th = re.fullmatch(r"gain\s+(\d+)\s+thorns", cl_low)
            if m_th:
                effects.append(_make_effect("GAIN_THORNS", "SELF", int(m_th.group(1))))
                matched = True
        if not matched:
            m_int = re.fullmatch(r"gain\s+(\d+)\s+intangible", cl_low)
            if m_int:
                effects.append(_make_effect("GAIN_INTANGIBLE", "SELF", int(m_int.group(1))))
                matched = True
        if not matched:
            m_tdex = re.fullmatch(r"gain\s+(\d+)\s+dexterity\s+this\s+turn", cl_low)
            if m_tdex:
                extra_mechs.append(_make_mech([_make_effect("GAIN_DEXTERITY", "SELF", int(m_tdex.group(1)))], scope="TURN_LOCAL"))
                matched = True

        # Next turn, gain N Block / draw N cards / gain Energy
        if not matched:
            m_nb = re.fullmatch(r"next\s+turn,\s*gain\s+(\d+)\s+block", cl_low)
            if m_nb:
                effects.append(_make_effect("GAIN_BLOCK", "SELF", int(m_nb.group(1)), timing="NEXT_TURN"))
                matched = True
        if not matched:
            m_nd = re.fullmatch(r"next\s+turn,\s*draw\s+(\d+|a|an)\s+cards?", cl_low)
            if m_nd:
                n = 1 if m_nd.group(1) in ("a", "an") else int(m_nd.group(1))
                effects.append(_make_effect("DRAW_CARD", "SELF", n, timing="NEXT_TURN"))
                matched = True
        if not matched:
            m_ne = re.fullmatch(rf"next\s+turn,\s*gain\s+((?:{ENERGY_ICON_RE}\s*)+)", cl_low)
            if m_ne:
                n = len(re.findall(ENERGY_ICON_RE, m_ne.group(1), re.I))
                if n > 0:
                    effects.append(_make_effect("GAIN_NEXT_TURN_ENERGY", "SELF", n, timing="NEXT_TURN"))
                    matched = True

        # ALL enemies lose N Strength (this turn = TURN_LOCAL; permanent e.g. RESONANCE = IMMEDIATE)
        if not matched:
            m_strdown = re.fullmatch(r"all\s+enemies\s+lose\s+(\d+)\s+strength(\s+this\s+turn)?", cl_low)
            if m_strdown:
                sd_scope = "TURN_LOCAL" if m_strdown.group(2) else "IMMEDIATE"
                extra_mechs.append(
                    _make_mech(
                        [_make_effect("GAIN_STRENGTH", "ALL_ENEMIES", -int(m_strdown.group(1)))],
                        scope=sd_scope,
                    )
                )
                matched = True

        # Apply N Poison to a random enemy K times / ALL enemies
        if not matched:
            m_bf = re.fullmatch(r"apply\s+(\d+)\s+poison\s+to\s+a\s+random\s+enemy\s+(\d+)\s+times", cl_low)
            if m_bf:
                effects.append(_make_effect("APPLY_POISON", "RANDOM_ENEMY", int(m_bf.group(1)), timing="ENEMY_SOT", hits=int(m_bf.group(2))))
                matched = True
        if not matched:
            m_aoep = re.fullmatch(r"apply\s+(\d+)\s+poison\s+and\s+(\d+)\s+weak\s+to\s+all\s+enemies", cl_low)
            if m_aoep:
                effects.append(_make_effect("APPLY_POISON", "ALL_ENEMIES", int(m_aoep.group(1)), timing="ENEMY_SOT"))
                effects.append(_make_effect("APPLY_WEAK", "ALL_ENEMIES", int(m_aoep.group(2))))
                matched = True
        if not matched:
            m_aoep2 = re.fullmatch(r"apply\s+(\d+)\s+poison\s+to\s+all\s+enemies", cl_low)
            if m_aoep2:
                effects.append(_make_effect("APPLY_POISON", "ALL_ENEMIES", int(m_aoep2.group(1)), timing="ENEMY_SOT"))
                matched = True

        # Recurring Power / Turn triggers
        if not matched:
            m_aft = re.fullmatch(r"whenever\s+you\s+play\s+a\s+card,\s*gain\s+(\d+)\s+block", cl_low)
            if m_aft:
                extra_mechs.append(_make_mech([_make_effect("GAIN_BLOCK", "SELF", int(m_aft.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_CARD_PLAYED"))
                matched = True
        if not matched:
            m_serp = re.fullmatch(r"whenever\s+you\s+play\s+a\s+card,\s*deal\s+(\d+)\s+damage\s+to\s+a\s+random\s+enemy", cl_low)
            if m_serp:
                extra_mechs.append(_make_mech([_make_effect("DEAL_DAMAGE", "RANDOM_ENEMY", int(m_serp.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_CARD_PLAYED"))
                matched = True
        if not matched:
            m_spd = re.fullmatch(r"whenever\s+you\s+draw\s+a\s+card(?:\s+during\s+your\s+turn)?,\s*deal\s+(\d+)\s+damage\s+to\s+all\s+enemies", cl_low)
            if m_spd:
                extra_mechs.append(_make_mech([_make_effect("DEAL_DAMAGE_ALL", "ALL_ENEMIES", int(m_spd.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_DRAW"))
                matched = True
        if not matched:
            m_cw = re.fullmatch(r"whenever\s+you\s+draw\s+a\s+card\s+this\s+turn,\s*apply\s+(\d+)\s+poison\s+to\s+all\s+enemies", cl_low)
            if m_cw:
                extra_mechs.append(_make_mech([_make_effect("APPLY_POISON", "ALL_ENEMIES", int(m_cw.group(1)), timing="ENEMY_SOT")], scope="TURN_LOCAL", trigger="ON_DRAW"))
                matched = True
        if not matched:
            m_nf = re.fullmatch(r"at\s+the\s+start\s+of\s+your\s+turn,\s*apply\s+(\d+)\s+poison\s+to\s+all\s+enemies", cl_low)
            if m_nf:
                extra_mechs.append(_make_mech([_make_effect("APPLY_POISON", "ALL_ENEMIES", int(m_nf.group(1)), timing="ENEMY_SOT")], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START"))
                matched = True
        if not matched:
            m_ib = re.fullmatch(r"at\s+the\s+start\s+of\s+your\s+turn,\s*add\s+(\d+)\s+shivs?\s+into\s+your\s+hand", cl_low)
            if m_ib:
                extra_mechs.append(_make_mech([_make_effect("CREATE_CARD", "HAND", int(m_ib.group(1)), subtype="SHIV")], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START"))
                matched = True
        if not matched:
            m_tot = re.fullmatch(r"at\s+the\s+start\s+of\s+your\s+turn,\s*draw\s+(\d+)\s+cards?\s+and\s+discard\s+(\d+)\s+cards?", cl_low)
            if m_tot:
                extra_mechs.append(
                    _make_mech(
                        [
                            _make_effect("DRAW_CARD", "SELF", int(m_tot.group(1))),
                            _make_effect("DISCARD_CARD", "HAND", int(m_tot.group(2))),
                        ],
                        scope="PERSISTENT_COMBAT",
                        trigger="ON_TURN_START",
                    )
                )
                matched = True

        # Cross-class STS2 Producer <-> Consumer triggers (Ironclad / Defect / Regent / Necrobinder)
        if not matched:
            m_exh_d = re.fullmatch(r"whenever\s+a\s+card\s+is\s+exhausted,\s*draw\s+(\d+)\s+cards?", cl_low)
            if m_exh_d:
                extra_mechs.append(_make_mech([_make_effect("DRAW_CARD", "SELF", int(m_exh_d.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_EXHAUST"))
                matched = True
        if not matched:
            m_exh_b = re.fullmatch(r"whenever\s+a\s+card\s+is\s+exhausted,\s*gain\s+(\d+)\s+block", cl_low)
            if m_exh_b:
                extra_mechs.append(_make_mech([_make_effect("GAIN_BLOCK", "SELF", int(m_exh_b.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_EXHAUST"))
                matched = True
        if not matched:
            m_hpl_s = re.fullmatch(r"whenever\s+you\s+lose\s+hp\s+on\s+your\s+turn,\s*gain\s+(\d+)\s+strength", cl_low)
            if m_hpl_s:
                extra_mechs.append(_make_mech([_make_effect("GAIN_STRENGTH", "SELF", int(m_hpl_s.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_HP_LOSS"))
                matched = True
        if not matched:
            m_blk_d = re.fullmatch(r"whenever\s+you\s+gain\s+block,\s*deal\s+(\d+)\s+damage\s+to\s+a\s+random\s+enemy", cl_low)
            if m_blk_d:
                extra_mechs.append(_make_mech([_make_effect("DEAL_DAMAGE", "RANDOM_ENEMY", int(m_blk_d.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_BLOCK_GAIN"))
                matched = True
        if not matched:
            m_cre_s = re.fullmatch(r"whenever\s+you\s+create\s+a\s+card,\s*gain\s+(\d+)\s+(strength|block)", cl_low)
            if m_cre_s:
                act_c = "GAIN_STRENGTH" if m_cre_s.group(2) == "strength" else "GAIN_BLOCK"
                extra_mechs.append(_make_mech([_make_effect(act_c, "SELF", int(m_cre_s.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_CARD_CREATED"))
                matched = True
        if not matched:
            m_star_d = re.fullmatch(r"whenever\s+you\s+spend\s+or\s+gain\s+\[star_icon\.png\],\s*deal\s+(\d+)\s+damage\s+to\s+all\s+enemies", cl_low)
            if m_star_d:
                extra_mechs.append(_make_mech([_make_effect("DEAL_DAMAGE_ALL", "ALL_ENEMIES", int(m_star_d.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_STAR_CHANGE"))
                matched = True
        if not matched:
            m_star_b = re.fullmatch(r"whenever\s+you\s+spend\s+\[star_icon\.png\],\s*gain\s+(\d+)\s+block\s+for\s+each\s+\[star_icon\.png\]\s+spent", cl_low)
            if m_star_b:
                extra_mechs.append(_make_mech([_make_effect("GAIN_BLOCK", "SELF", int(m_star_b.group(1)), scaling="PER_STAR")], scope="PERSISTENT_COMBAT", trigger="ON_STAR_CHANGE"))
                matched = True
        if not matched:
            m_evk_d = re.fullmatch(r"whenever\s+you\s+evoke\s+lightning,\s*deal\s+(\d+)\s+damage\s+to\s+each\s+enemy\s+hit", cl_low)
            if m_evk_d:
                extra_mechs.append(_make_mech([_make_effect("DEAL_DAMAGE", "SINGLE_ENEMY", int(m_evk_d.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_ORB_EVOKE", trigger_filter="LIGHTNING"))
                matched = True
        if not matched:
            m_pw_l = re.fullmatch(r"whenever\s+you\s+play\s+a\s+power,\s*channel\s+(\d+)\s+lightning", cl_low)
            if m_pw_l:
                extra_mechs.append(_make_mech([_make_effect("CHANNEL_ORB", "ORB_QUEUE", int(m_pw_l.group(1)), subtype="LIGHTNING")], scope="PERSISTENT_COMBAT", trigger="ON_POWER_PLAYED"))
                matched = True
        if not matched:
            m_osty_b = re.fullmatch(r"osty's\s+attacks\s+deal\s+(\d+)\s+additional\s+damage", cl_low)
            if m_osty_b:
                extra_mechs.append(
                    _make_mech(
                        [_make_effect("SPECIAL_RULE", "OSTY", int(m_osty_b.group(1)))],
                        scope="PERSISTENT_COMBAT",
                        trigger="PASSIVE_AURA",
                        trigger_filter="OSTY_ATTACK",
                    )
                )
                matched = True
        if not matched:
            m_osty_m = re.fullmatch(r"whenever\s+osty\s+loses\s+hp,\s*all\s+enemies\s+lose\s+that\s+much\s+hp\s+as\s+well", cl_low)
            if m_osty_m:
                extra_mechs.append(_make_mech([_make_effect("DEAL_DAMAGE_ALL", "ALL_ENEMIES", 1, scaling="PER_OSTY_HP")], scope="PERSISTENT_COMBAT", trigger="ON_OSTY_CHANGE"))
                matched = True
        if not matched:
            m_soul_h = re.fullmatch(r"whenever\s+you\s+play\s+a\s+soul,\s*a\s+random\s+enemy\s+loses\s+(\d+)\s+hp", cl_low)
            if m_soul_h:
                extra_mechs.append(_make_mech([_make_effect("DEAL_DAMAGE", "RANDOM_ENEMY", int(m_soul_h.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_SOUL_GAIN"))
                matched = True
        if not matched:
            m_soul_s = re.fullmatch(r"whenever\s+you\s+play\s+a\s+soul,\s*summon\s+(\d+)", cl_low)
            if m_soul_s:
                extra_mechs.append(_make_mech([_make_effect("SUMMON_OSTY", "OSTY", int(m_soul_s.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_SOUL_GAIN"))
                matched = True
        if not matched:
            m_doom_b = re.fullmatch(r"whenever\s+you\s+apply\s+doom,\s*gain\s+(\d+)\s+block", cl_low)
            if m_doom_b:
                extra_mechs.append(_make_mech([_make_effect("GAIN_BLOCK", "SELF", int(m_doom_b.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_DEBUFF_APPLY"))
                matched = True
        if not matched:
            m_deb_d = re.fullmatch(r"whenever\s+you\s+apply\s+a\s+debuff\s+to\s+an\s+enemy,\s*they\s+take\s+(\d+)\s+damage", cl_low)
            if m_deb_d:
                extra_mechs.append(_make_mech([_make_effect("DEAL_DAMAGE", "SINGLE_ENEMY", int(m_deb_d.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_DEBUFF_APPLY"))
                matched = True
        if not matched:
            m_vuln_dr = re.fullmatch(r"whenever\s+you\s+apply\s+vulnerable,\s*draw\s+(\d+)\s+cards?", cl_low)
            if m_vuln_dr:
                extra_mechs.append(_make_mech([_make_effect("DRAW_CARD", "SELF", int(m_vuln_dr.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_DEBUFF_APPLY"))
                matched = True

        # Recurring turn-start / turn-end / every-N / card-play STS2 rules
        if not matched:
            m_sd = re.fullmatch(r"at\s+the\s+start\s+of\s+your\s+turn,\s*apply\s+(\d+)\s+doom\s+to\s+yourself", cl_low)
            if m_sd:
                extra_mechs.append(_make_mech([_make_effect("APPLY_DOOM", "SELF", int(m_sd.group(1)), timing="ENEMY_EOT")], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START"))
                matched = True
        if not matched:
            m_srd = re.fullmatch(r"at\s+the\s+start\s+of\s+your\s+turn,\s*apply\s+(\d+)\s+doom\s+to\s+a\s+random\s+enemy", cl_low)
            if m_srd:
                extra_mechs.append(_make_mech([_make_effect("APPLY_DOOM", "RANDOM_ENEMY", int(m_srd.group(1)), timing="ENEMY_EOT")], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START"))
                matched = True
        if not matched:
            m_sloss = re.fullmatch(r"at\s+the\s+start\s+of\s+your\s+turn,\s*lose\s+(\d+)\s+(focus|dexterity|strength)", cl_low)
            if m_sloss:
                stat_map = {
                    "focus": ("GAIN_FOCUS", "ORB_QUEUE"),
                    "dexterity": ("GAIN_DEXTERITY", "SELF"),
                    "strength": ("GAIN_STRENGTH", "SELF"),
                }
                sa, st = stat_map[m_sloss.group(2)]
                extra_mechs.append(_make_mech([_make_effect(sa, st, -int(m_sloss.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START"))
                matched = True
        if not matched:
            m_sch = re.fullmatch(r"at\s+the\s+start\s+of\s+your\s+turn,\s*channel\s+(\d+)\s+(lightning|frost|dark|glass|plasma)", cl_low)
            if m_sch:
                extra_mechs.append(_make_mech([_make_effect("CHANNEL_ORB", "ORB_QUEUE", int(m_sch.group(1)), subtype=m_sch.group(2).upper())], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START"))
                matched = True
        if not matched:
            m_sfg = re.fullmatch(r"at\s+the\s+start\s+of\s+your\s+turn,\s*forge\s+(\d+)", cl_low)
            if m_sfg:
                extra_mechs.append(_make_mech([_make_effect("FORGE", "SELF", int(m_sfg.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START"))
                matched = True
        if not matched:
            m_sst = re.fullmatch(rf"at\s+the\s+start\s+of\s+your\s+turn,\s*gain\s+((?:{STAR_ICON_RE}\s*)+)", cl_low)
            if m_sst:
                n_st = len(re.findall(STAR_ICON_RE, m_sst.group(1), re.I))
                if n_st > 0:
                    extra_mechs.append(_make_mech([_make_effect("GAIN_STARS", "SELF", n_st)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START"))
                    matched = True
        if not matched:
            m_dem = re.fullmatch(rf"at\s+the\s+start\s+of\s+your\s+turn,\s*gain\s+((?:{ENERGY_ICON_RE}\s*)+)\s*and\s+draw\s+(\d+)\s+(?:additional\s+)?cards?", cl_low)
            if m_dem:
                n_en = len(re.findall(ENERGY_ICON_RE, m_dem.group(1), re.I))
                extra_mechs.append(
                    _make_mech(
                        [_make_effect("GAIN_ENERGY", "SELF", n_en), _make_effect("DRAW_CARD", "SELF", int(m_dem.group(2)))],
                        scope="PERSISTENT_COMBAT",
                        trigger="ON_TURN_START",
                    )
                )
                matched = True
        if not matched:
            m_sgain = re.fullmatch(r"at\s+the\s+start\s+of\s+your\s+turn,\s*gain\s+(\d+)\s+(stretch|vigor|strength|dexterity|plating|aim)", cl_low)
            if m_sgain:
                ga = f"GAIN_{m_sgain.group(2).upper()}"
                extra_mechs.append(_make_mech([_make_effect(ga, "SELF", int(m_sgain.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START"))
                matched = True
        if not matched:
            m_cm = re.fullmatch(r"at\s+the\s+start\s+of\s+your\s+turn,\s*lose\s+(\d+)\s+hp\s+and\s+gain\s+(\d+)\s+block", cl_low)
            if m_cm:
                extra_mechs.append(
                    _make_mech(
                        [_make_effect("LOSE_HP_SELF", "SELF", int(m_cm.group(1))), _make_effect("GAIN_BLOCK", "SELF", int(m_cm.group(2)))],
                        scope="PERSISTENT_COMBAT",
                        trigger="ON_TURN_START",
                    )
                )
                matched = True
        if not matched:
            m_shpl = re.fullmatch(r"at\s+the\s+start\s+of\s+your\s+turn,\s*lose\s+(\d+)\s+hp", cl_low)
            if m_shpl:
                extra_mechs.append(_make_mech([_make_effect("LOSE_HP_SELF", "SELF", int(m_shpl.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START"))
                matched = True
        if not matched:
            m_inf = re.fullmatch(r"whenever\s+you\s+lose\s+hp\s+on\s+your\s+turn,\s*deal\s+(\d+)\s+damage\s+to\s+all\s+enemies", cl_low)
            if m_inf:
                extra_mechs.append(_make_mech([_make_effect("DEAL_DAMAGE_ALL", "ALL_ENEMIES", int(m_inf.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_HP_LOSS"))
                matched = True
        if not matched:
            m_rb = re.fullmatch(r"at\s+the\s+start\s+of\s+your\s+turn,\s*deal\s+(\d+)\s+damage\s+to\s+all\s+enemies\s+and\s+increase\s+this\s+damage\s+by\s+(\d+)", cl_low)
            if m_rb:
                extra_mechs.append(_make_mech([_make_effect("DEAL_DAMAGE_ALL", "ALL_ENEMIES", int(m_rb.group(1)), scaling="DYNAMIC")], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START"))
                matched = True
        if not matched:
            m_cs = re.fullmatch(r"at\s+the\s+end\s+of\s+your\s+turn,\s*evoke\s+your\s+leftmost\s+orb", cl_low)
            if m_cs:
                extra_mechs.append(_make_mech([_make_effect("EVOKE_ORB", "ORB_QUEUE", 1)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_END"))
                matched = True
        if not matched:
            m_tt = re.fullmatch(r"gain\s+(\d+)\s+block\s+at\s+the\s+start\s+of\s+the\s+next\s+(\d+)\s+turns?", cl_low)
            if m_tt:
                extra_mechs.append(
                    _make_mech(
                        [_make_effect("GAIN_BLOCK", "SELF", int(m_tt.group(1)))],
                        scope="TURN_LOCAL",
                        trigger="ON_TURN_START",
                        conditions=[f"NEXT_{int(m_tt.group(2))}_TURNS"],
                    )
                )
                matched = True
        if not matched:
            m_lrod = re.fullmatch(r"at\s+the\s+start\s+of\s+the\s+next\s+(\d+)\s+turns?,\s*channel\s+(\d+)\s+(lightning|frost|dark|glass|plasma)", cl_low)
            if m_lrod:
                extra_mechs.append(
                    _make_mech(
                        [_make_effect("CHANNEL_ORB", "ORB_QUEUE", int(m_lrod.group(2)), subtype=m_lrod.group(3).upper())],
                        scope="TURN_LOCAL",
                        trigger="ON_TURN_START",
                        conditions=[f"NEXT_{int(m_lrod.group(1))}_TURNS"],
                    )
                )
                matched = True
        if not matched:
            m_bomb = re.fullmatch(r"at\s+the\s+end\s+of\s+(\d+)\s+turns?,\s*deal\s+(\d+)\s+damage\s+to\s+all\s+enemies", cl_low)
            if m_bomb:
                extra_mechs.append(
                    _make_mech(
                        [_make_effect("DEAL_DAMAGE_ALL", "ALL_ENEMIES", int(m_bomb.group(2)))],
                        scope="TURN_LOCAL",
                        trigger="ON_TURN_END",
                        conditions=[f"AFTER_{int(m_bomb.group(1))}_TURNS"],
                    )
                )
                matched = True
        if not matched:
            m_orb = re.fullmatch(rf"every\s+((?:{ENERGY_ICON_RE}\s*)+)\s*you\s+spend,\s*gain\s+((?:{ENERGY_ICON_RE}\s*)+)", cl_low)
            if m_orb:
                n_spend = len(re.findall(ENERGY_ICON_RE, m_orb.group(1), re.I))
                n_gain = len(re.findall(ENERGY_ICON_RE, m_orb.group(2), re.I))
                if n_spend > 0 and n_gain > 0:
                    extra_mechs.append(
                        _make_mech(
                            [_make_effect("GAIN_ENERGY", "SELF", n_gain)],
                            scope="PERSISTENT_COMBAT",
                            trigger="ON_ENERGY_SPENT",
                            conditions=[f"EVERY_{n_spend}_ENERGY_SPENT"],
                        )
                    )
                    matched = True
        if not matched:
            m_auto = re.fullmatch(rf"every\s+(\d+)\s+cards?\s+you\s+draw,\s*gain\s+((?:{ENERGY_ICON_RE}\s*)+)", cl_low)
            if m_auto:
                n_gain = len(re.findall(ENERGY_ICON_RE, m_auto.group(2), re.I))
                extra_mechs.append(
                    _make_mech(
                        [_make_effect("GAIN_ENERGY", "SELF", max(1, n_gain))],
                        scope="PERSISTENT_COMBAT",
                        trigger="ON_DRAW",
                        conditions=[f"EVERY_{int(m_auto.group(1))}_DRAWN"],
                    )
                )
                matched = True
        if not matched:
            m_pan = re.fullmatch(r"every\s+time\s+you\s+play\s+(\d+)\s+cards?\s+in\s+a\s+single\s+turn,\s*deal\s+(\d+)\s+damage\s+to\s+all\s+enemies", cl_low)
            if m_pan:
                extra_mechs.append(
                    _make_mech(
                        [_make_effect("DEAL_DAMAGE_ALL", "ALL_ENEMIES", int(m_pan.group(2)))],
                        scope="PERSISTENT_COMBAT",
                        trigger="ON_CARD_PLAYED",
                        conditions=[f"EVERY_{int(m_pan.group(1))}_CARDS_IN_TURN"],
                    )
                )
                matched = True
        if not matched:
            m_caco = re.fullmatch(r"every\s+(\d+)\s+cards?\s+drawn\s+by\s+all\s+players,\s*deal\s+(\d+)\s+damage\s+to\s+a\s+random\s+enemy", cl_low)
            if m_caco:
                extra_mechs.append(
                    _make_mech(
                        [_make_effect("DEAL_DAMAGE", "RANDOM_ENEMY", int(m_caco.group(2)))],
                        scope="PERSISTENT_COMBAT",
                        trigger="ON_DRAW",
                        conditions=[f"EVERY_{int(m_caco.group(1))}_DRAWN", "MULTIPLAYER_ALLY"],
                    )
                )
                matched = True
        if not matched:
            m_tst = re.fullmatch(rf"whenever\s+you\s+play\s+a\s+card,\s*gain\s+((?:{STAR_ICON_RE}\s*)+)", cl_low)
            if m_tst:
                n_st = len(re.findall(STAR_ICON_RE, m_tst.group(1), re.I))
                if n_st > 0:
                    extra_mechs.append(_make_mech([_make_effect("GAIN_STARS", "SELF", n_st)], scope="PERSISTENT_COMBAT", trigger="ON_CARD_PLAYED"))
                    matched = True

        # The Fool resources
        if not matched:
            m_arr = re.fullmatch(r"gain\s+(\d+|a|an)\s+arrows?", cl_low)
            if m_arr:
                n = 1 if m_arr.group(1) in ("a", "an") else int(m_arr.group(1))
                effects.append(_make_effect("GAIN_ARROWS", "SELF", n))
                matched = True
        if not matched:
            m_aim = re.fullmatch(r"gain\s+(\d+)\s+aim", cl_low)
            if m_aim:
                effects.append(_make_effect("GAIN_AIM", "SELF", int(m_aim.group(1))))
                matched = True
        if not matched:
            m_imp = re.fullmatch(r"apply\s+(\d+)\s+impaled", cl_low)
            if m_imp:
                effects.append(_make_effect("APPLY_IMPALED", enemy_target, int(m_imp.group(1))))
                matched = True
        if not matched:
            m_mel = re.fullmatch(r"(?:enter|play|gain|activate)\s+(wah|cho|ki)(?:\s+melody)?", cl_low)
            if m_mel:
                effects.append(_make_effect("ACTIVATE_MELODY", "SELF", 1, subtype=m_mel.group(1).upper()))
                matched = True

        if not matched and cl:
            remaining_residuals.append(cl)

    if atomic.get("no_draw"):
        effects.append(_make_effect("PREVENT_DRAW", "SELF", 1))
    if atomic.get("osty_dies"):
        effects.append(_make_effect("SACRIFICE_OSTY", "OSTY", 1))
    if int(atomic.get("turn_cost_delta") or 0) > 0:
        extra_mechs.append(
            _make_mech(
                [_make_effect("MODIFY_CARD_COST", "HAND", int(atomic["turn_cost_delta"]))],
                scope="TURN_LOCAL",
            )
        )
    if int(atomic.get("strangle") or 0) > 0:
        extra_mechs.append(
            _make_mech(
                [_make_effect("DEAL_DAMAGE", enemy_target, int(atomic["strangle"]))],
                scope="TURN_LOCAL",
                trigger="ON_CARD_PLAYED",
            )
        )
    if int(atomic.get("rage") or 0) > 0:
        extra_mechs.append(
            _make_mech(
                [_make_effect("GAIN_BLOCK", "SELF", int(atomic["rage"]))],
                scope="TURN_LOCAL",
                trigger="ON_ATTACK_PLAYED",
            )
        )

    mechanisms: List[Dict[str, Any]] = []
    primary_scope = "PERSISTENT_COMBAT" if ctype == "Power" else "IMMEDIATE"
    if effects:
        mechanisms.append(_make_mech(effects, scope=primary_scope, trigger="ON_PLAY"))
    mechanisms.extend(extra_mechs)

    # Sly keyword adds an explicit ON_DISCARD -> REPLAY_EFFECT consumer hook
    if "SLY" in keywords:
        mechanisms.append(
            _make_mech(
                [_make_effect("REPLAY_EFFECT", "SELF", 1)],
                scope="IMMEDIATE",
                trigger="ON_DISCARD",
                trigger_filter="SELF",
            )
        )

    is_mp = bool(_MP_TEXT_RE.search(desc) or target_type in ("AnyAlly", "AllAllies"))
    has_unmodeled_rule_op = any(
        bool(atomic.get(k))
        for k in ("free_hand", "bounce_return", "retain_stretch")
    )
    has_unmodeled = bool(remaining_residuals) or has_unmodeled_rule_op or (not mechanisms and ctype not in ("Status", "Curse"))

    return {
        "meta": {
            "id": cid,
            "name": str(variant_obj.get("name") or card_root.get("name") or cid),
            "variant": variant_name,
            "pool": pool,
            "is_colorless": bool(card_root.get("is_colorless") or variant_obj.get("is_colorless")),
            "is_multiplayer": is_mp,
            "type": ctype,
            "rarity": rarity,
            "cost": _parse_cost_field(variant_obj.get("cost")),
            "star_cost": star_cost_val,
            "target_type": target_type,
            "keywords": keywords,
            "replay": int(atomic.get("replay") or 0),
        },
        "mechanisms": mechanisms,
        "fallback": {
            "has_unmodeled_mechanic": has_unmodeled,
            "residual_clauses": remaining_residuals,
            "raw_text": desc,
        },
    }


def compile_enchantment(ench: Dict[str, Any]) -> Dict[str, Any]:
    """Compiles all STS2 v0.115.0 Enchantments into composable modifier entries."""
    eid = _norm_id(ench.get("id"))
    name = str(ench.get("name") or eid)
    desc = str(ench.get("description") or "").strip()
    desc_low = desc.lower()

    modifiers: List[Dict[str, Any]] = []
    unmodeled = False

    if eid == "SPIRAL":
        modifiers.append({"modifier": "ADD_REPLAY", "amount": 1})
    elif eid == "GLAM":
        modifiers.append({"modifier": "ADD_REPLAY", "amount": 1, "once_per_combat": True})
    elif eid == "INSTINCT":
        modifiers.append({"modifier": "MULTIPLY_DAMAGE", "amount": 2.0})
    elif eid == "CORRUPTED":
        modifiers.append({"modifier": "MULTIPLY_DAMAGE", "amount": 1.5})
        modifiers.append({"modifier": "ADD_EFFECT", "effect": _make_effect("LOSE_HP_SELF", "SELF", 2)})
    elif eid == "SWIFT":
        modifiers.append({"modifier": "ADD_EFFECT", "effect": _make_effect("DRAW_CARD", "SELF", 1, scaling="DYNAMIC"), "once_per_combat": True})
    elif eid == "SOWN":
        modifiers.append({"modifier": "ADD_EFFECT", "effect": _make_effect("GAIN_ENERGY", "SELF", 1, scaling="DYNAMIC"), "once_per_combat": True})
    elif eid == "INKY":
        modifiers.append({"modifier": "ADD_EFFECT", "effect": _make_effect("APPLY_WEAK", "SINGLE_ENEMY", 1)})
    elif eid == "SOULS_POWER":
        modifiers.append({"modifier": "REMOVE_KEYWORD", "keyword": "EXHAUST"})
    elif eid == "STEADY":
        modifiers.append({"modifier": "ADD_KEYWORD", "keyword": "RETAIN"})
    elif eid == "ROYALLY_APPROVED":
        modifiers.append({"modifier": "ADD_KEYWORD", "keyword": "INNATE"})
        modifiers.append({"modifier": "ADD_KEYWORD", "keyword": "RETAIN"})
    elif eid == "IMBUED":
        modifiers.append({"modifier": "ADD_KEYWORD", "keyword": "INNATE"})
        modifiers.append({"modifier": "SPECIAL_RULE", "rule": "auto_play_combat_start"})
    elif eid == "GOOPY":
        modifiers.append({"modifier": "ADD_KEYWORD", "keyword": "EXHAUST"})
        modifiers.append({"modifier": "PERSISTENT_SCALE", "stat": "BLOCK", "amount": 1})
    elif eid == "MOMENTUM":
        modifiers.append({"modifier": "PERSISTENT_SCALE", "stat": "DAMAGE", "amount": 1, "scope": "COMBAT"})
    elif eid == "SLITHER":
        modifiers.append({"modifier": "RANDOMIZE_COST", "min_cost": 0, "max_cost": 3})
    elif eid == "SLUMBERING_ESSENCE":
        modifiers.append({"modifier": "SPECIAL_RULE", "rule": "eot_hand_reduce_cost_1"})
    elif eid == "PERFECT_FIT":
        modifiers.append({"modifier": "SPECIAL_RULE", "rule": "shuffle_to_top_draw_pile"})
    elif eid == "CLONE":
        modifiers.append({"modifier": "SPECIAL_RULE", "rule": "duplicable_at_rest_site"})
    elif eid in ("SHARP", "VIGOROUS"):
        modifiers.append({"modifier": "ADD_DAMAGE", "amount": 3, "stackable": True, "once_per_combat": eid == "VIGOROUS"})
    elif eid in ("NIMBLE", "ADROIT"):
        modifiers.append({"modifier": "ADD_BLOCK", "amount": 3, "stackable": True})
    elif eid == "TEZCATARAS_EMBER":
        modifiers.append({"modifier": "ADD_DAMAGE", "amount": 3})
        modifiers.append({"modifier": "ADD_KEYWORD", "keyword": "ETERNAL"})
        modifiers.append({"modifier": "SPECIAL_RULE", "rule": "set_cost_0"})
    elif "replay" in desc_low:
        modifiers.append({"modifier": "ADD_REPLAY", "amount": 1})
    else:
        modifiers.append({"modifier": "SPECIAL_RULE", "amount": 0})
        unmodeled = True

    return {
        "meta": {
            "id": eid,
            "name": name,
            "is_stackable": ench.get("is_stackable"),
        },
        "modifiers": modifiers,
        "fallback": {
            "has_unmodeled_mechanic": unmodeled,
            "raw_text": desc,
        },
    }


def compile_relic(relic: Dict[str, Any]) -> Dict[str, Any]:
    """
    Deterministic STS2 v0.115.0 relic mechanism compiler.
    Covers combat-start, turn-start/end, card-play, exhaust/discard/orb/star/osty/poison/hp-loss
    consumer triggers, and meta-run economic/upgrade/heal effects strictly using
    closed enums from `mechanism_schema.json`.
    """
    rid = _norm_id(relic.get("id"))
    name = str(relic.get("name") or rid)
    desc = str(relic.get("description") or "").strip()
    desc_low = desc.lower()
    mechanisms: List[Dict[str, Any]] = []
    unmodeled = True

    def _add(effs: List[Dict[str, Any]], *, scope: str = "PERSISTENT_COMBAT", trigger: str = "ON_COMBAT_START",
             trigger_filter: str = "NONE", conditions: Optional[List[str]] = None) -> None:
        if effs:
            mechanisms.append(_make_mech(effs, scope=scope, trigger=trigger, trigger_filter=trigger_filter, conditions=conditions))

    # 1. Exact high-synergy & signature STS2 v0.115.0 relics (verified against ModelDb catalog)
    _EXACT_RELICS: Dict[str, List[Dict[str, Any]]] = {
        # Starter & Upgraded Starters
        "BURNING_BLOOD": [_make_mech([_make_effect("HEAL_HP", "SELF", 6)], scope="META_RUN", trigger="ON_COMBAT_END")],
        "BLACK_BLOOD": [_make_mech([_make_effect("HEAL_HP", "SELF", 12)], scope="META_RUN", trigger="ON_COMBAT_END")],
        "RING_OF_THE_SNAKE": [_make_mech([_make_effect("DRAW_CARD", "SELF", 2)], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "RING_OF_THE_DRAKE": [_make_mech([_make_effect("DRAW_CARD", "SELF", 2)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START")],
        "CRACKED_CORE": [_make_mech([_make_effect("CHANNEL_ORB", "ORB_QUEUE", 1, subtype="LIGHTNING")], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "INFUSED_CORE": [_make_mech([_make_effect("CHANNEL_ORB", "ORB_QUEUE", 3, subtype="LIGHTNING")], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "DIVINE_RIGHT": [_make_mech([_make_effect("GAIN_STARS", "SELF", 3)], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "DIVINE_DESTINY": [_make_mech([_make_effect("GAIN_STARS", "SELF", 7)], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "BOUND_PHYLACTERY": [_make_mech([_make_effect("SUMMON_OSTY", "OSTY", 1)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START")],
        "PHYLACTERY_UNBOUND": [
            _make_mech([_make_effect("SUMMON_OSTY", "OSTY", 5)], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START"),
            _make_mech([_make_effect("SUMMON_OSTY", "OSTY", 2)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START"),
        ],
        "SONG_BOW": [_make_mech([_make_effect("GAIN_AIM", "SELF", 6)], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "STORYTELLER": [
            _make_mech([_make_effect("GAIN_AIM", "SELF", 12)], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START"),
            _make_mech([_make_effect("GAIN_AIM", "SELF", 3)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_END"),
        ],
        # Silent & Discard / Poison / Shiv consumers
        "NINJA_SCROLL": [_make_mech([_make_effect("CREATE_CARD", "HAND", 3, subtype="SHIV")], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "TWISTED_FUNNEL": [_make_mech([_make_effect("APPLY_POISON", "ALL_ENEMIES", 4, timing="ENEMY_SOT")], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "SNECKO_SKULL": [_make_mech([_make_effect("APPLY_POISON", "SINGLE_ENEMY", 1, timing="ENEMY_SOT")], scope="PERSISTENT_COMBAT", trigger="ON_POISON_APPLY")],
        "TOUGH_BANDAGES": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 3)], scope="PERSISTENT_COMBAT", trigger="ON_DISCARD")],
        "TINGSHA": [_make_mech([_make_effect("DEAL_DAMAGE", "RANDOM_ENEMY", 3)], scope="PERSISTENT_COMBAT", trigger="ON_DISCARD")],
        "HELICAL_DART": [_make_mech([_make_effect("GAIN_DEXTERITY", "SELF", 1)], scope="TURN_LOCAL", trigger="ON_CARD_PLAYED", trigger_filter="SHIV")],
        "PAPER_KRANE": [_make_mech([_make_effect("SPECIAL_RULE", "ALL_ENEMIES", 0.4)], scope="PERSISTENT_COMBAT", trigger="PASSIVE_AURA", trigger_filter="WEAK")],
        "PAPER_PHROG": [_make_mech([_make_effect("SPECIAL_RULE", "ALL_ENEMIES", 0.75)], scope="PERSISTENT_COMBAT", trigger="PASSIVE_AURA", trigger_filter="VULNERABLE")],
        # Ironclad & Exhaust / HP-Loss / Strength consumers
        "CHARONS_ASHES": [_make_mech([_make_effect("DEAL_DAMAGE_ALL", "ALL_ENEMIES", 3)], scope="PERSISTENT_COMBAT", trigger="ON_EXHAUST")],
        "FORGOTTEN_SOUL": [_make_mech([_make_effect("DEAL_DAMAGE", "RANDOM_ENEMY", 1)], scope="PERSISTENT_COMBAT", trigger="ON_EXHAUST")],
        "JOSS_PAPER": [_make_mech([_make_effect("DRAW_CARD", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_EXHAUST")],
        "BURNING_STICKS": [_make_mech([_make_effect("COPY_CARD", "HAND", 1)], scope="PERSISTENT_COMBAT", trigger="ON_EXHAUST", trigger_filter="SKILL")],
        "SELF_FORMING_CLAY": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 3, timing="NEXT_TURN")], scope="PERSISTENT_COMBAT", trigger="ON_HP_LOSS")],
        "DEMON_TONGUE": [_make_mech([_make_effect("HEAL_HP", "SELF", 1, scaling="DYNAMIC")], scope="PERSISTENT_COMBAT", trigger="ON_HP_LOSS")],
        "CENTENNIAL_PUZZLE": [_make_mech([_make_effect("DRAW_CARD", "SELF", 3)], scope="PERSISTENT_COMBAT", trigger="ON_HP_LOSS")],
        "RED_SKULL": [_make_mech([_make_effect("GAIN_STRENGTH", "SELF", 3)], scope="PERSISTENT_COMBAT", trigger="PASSIVE_AURA", conditions=["HP_LE_50_PCT"])],
        "RUINED_HELMET": [_make_mech([_make_effect("GAIN_STRENGTH", "SELF", 2, scaling="DYNAMIC")], scope="PERSISTENT_COMBAT", trigger="PASSIVE_AURA")],
        "BRIMSTONE": [_make_mech([_make_effect("GAIN_STRENGTH", "SELF", 2)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START")],
        "TOASTY_MITTENS": [_make_mech([_make_effect("EXHAUST_CARD", "HAND", 1), _make_effect("GAIN_STRENGTH", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START")],
        # Defect & Orb consumers
        "DATA_DISK": [_make_mech([_make_effect("GAIN_FOCUS", "ORB_QUEUE", 1)], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "RUNIC_CAPACITOR": [_make_mech([_make_effect("GAIN_ORB_SLOT", "ORB_QUEUE", 3)], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "SYMBIOTIC_VIRUS": [_make_mech([_make_effect("CHANNEL_ORB", "ORB_QUEUE", 1, subtype="DARK")], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "GOLD_PLATED_CABLES": [_make_mech([_make_effect("EVOKE_ORB", "ORB_QUEUE", 1)], scope="PERSISTENT_COMBAT", trigger="ON_ORB_CHANNEL")],
        "EMOTION_CHIP": [_make_mech([_make_effect("EVOKE_ORB", "ORB_QUEUE", 1, scaling="PER_ORB")], scope="PERSISTENT_COMBAT", trigger="ON_HP_LOSS")],
        "METRONOME": [_make_mech([_make_effect("DEAL_DAMAGE_ALL", "ALL_ENEMIES", 30)], scope="PERSISTENT_COMBAT", trigger="ON_ORB_CHANNEL")],
        "POWER_CELL": [_make_mech([_make_effect("DRAW_CARD", "SELF", 2)], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        # Regent & Star / Creation / Forge consumers
        "FENCING_MANUAL": [_make_mech([_make_effect("FORGE", "SELF", 10)], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "GALACTIC_DUST": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 10)], scope="PERSISTENT_COMBAT", trigger="ON_STAR_CHANGE")],
        "MINI_REGENT": [_make_mech([_make_effect("GAIN_STRENGTH", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_STAR_CHANGE")],
        "LUNAR_PASTRY": [_make_mech([_make_effect("GAIN_STARS", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_END")],
        "REGALITE": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 4)], scope="PERSISTENT_COMBAT", trigger="ON_CARD_CREATED")],
        "ORANGE_DOUGH": [_make_mech([_make_effect("CREATE_CARD", "HAND", 2, subtype="ANY")], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        # Necrobinder & Osty / Doom / Soul / Retain consumers
        "BONE_FLUTE": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 2)], scope="PERSISTENT_COMBAT", trigger="ON_OSTY_CHANGE")],
        "BOOK_REPAIR_KNIFE": [_make_mech([_make_effect("HEAL_HP", "SELF", 3)], scope="PERSISTENT_COMBAT", trigger="ON_ENEMY_DEATH", trigger_filter="DOOM")],
        "FUNERARY_MASK": [_make_mech([_make_effect("CREATE_CARD", "DRAW_PILE", 3, subtype="SOUL")], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "UNDYING_SIGIL": [_make_mech([_make_effect("SPECIAL_RULE", "ALL_ENEMIES", 0.5)], scope="PERSISTENT_COMBAT", trigger="PASSIVE_AURA", trigger_filter="DOOM")],
        "BOOKMARK": [_make_mech([_make_effect("MODIFY_CARD_COST", "HAND", -1)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_END")],
        "IVORY_TILE": [_make_mech([_make_effect("GAIN_ENERGY", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_CARD_PLAYED", trigger_filter="COST_3_PLUS")],
        "BIG_HAT": [_make_mech([_make_effect("CREATE_CARD", "HAND", 2, subtype="ANY")], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        # Attack / Skill / Power / Card-play scaling relics (Shared)
        "KUNAI": [_make_mech([_make_effect("GAIN_DEXTERITY", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_ATTACK_PLAYED")],
        "SHURIKEN": [_make_mech([_make_effect("GAIN_STRENGTH", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_ATTACK_PLAYED")],
        "ORNAMENTAL_FAN": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 4)], scope="PERSISTENT_COMBAT", trigger="ON_ATTACK_PLAYED")],
        "KUSARIGAMA": [_make_mech([_make_effect("DEAL_DAMAGE", "RANDOM_ENEMY", 6)], scope="PERSISTENT_COMBAT", trigger="ON_ATTACK_PLAYED")],
        "DAUGHTER_OF_THE_WIND": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_ATTACK_PLAYED")],
        "NUNCHAKU": [_make_mech([_make_effect("GAIN_ENERGY", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_ATTACK_PLAYED")],
        "PEN_NIB": [_make_mech([_make_effect("REPLAY_EFFECT", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_ATTACK_PLAYED")],
        "MIGHTY_WINGS": [_make_mech([_make_effect("GAIN_STRENGTH", "SELF", 2)], scope="PERSISTENT_COMBAT", trigger="ON_ATTACK_PLAYED")],
        "MUSIC_BOX": [_make_mech([_make_effect("COPY_CARD", "HAND", 1, subtype="ATTACK")], scope="PERSISTENT_COMBAT", trigger="ON_ATTACK_PLAYED")],
        "STRIKE_DUMMY": [_make_mech([_make_effect("DEAL_DAMAGE", "SINGLE_ENEMY", 3)], scope="PERSISTENT_COMBAT", trigger="ON_ATTACK_PLAYED", trigger_filter="STRIKE")],
        "FAKE_STRIKE_DUMMY": [_make_mech([_make_effect("DEAL_DAMAGE", "SINGLE_ENEMY", 1)], scope="PERSISTENT_COMBAT", trigger="ON_ATTACK_PLAYED", trigger_filter="STRIKE")],
        "MINIATURE_CANNON": [_make_mech([_make_effect("DEAL_DAMAGE", "SINGLE_ENEMY", 3)], scope="PERSISTENT_COMBAT", trigger="ON_ATTACK_PLAYED", trigger_filter="UPGRADED")],
        "MYSTIC_LIGHTER": [_make_mech([_make_effect("DEAL_DAMAGE", "SINGLE_ENEMY", 9)], scope="PERSISTENT_COMBAT", trigger="ON_ATTACK_PLAYED", trigger_filter="ENCHANTED")],
        "THUMBSCREW": [_make_mech([_make_effect("REPLAY_EFFECT", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_ATTACK_PLAYED", trigger_filter="MULTI_HIT")],
        "LETTER_OPENER": [_make_mech([_make_effect("DEAL_DAMAGE_ALL", "ALL_ENEMIES", 5)], scope="PERSISTENT_COMBAT", trigger="ON_SKILL_PLAYED")],
        "TUNING_FORK": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 7)], scope="PERSISTENT_COMBAT", trigger="ON_SKILL_PLAYED")],
        "MUMMIFIED_HAND": [_make_mech([_make_effect("MODIFY_CARD_COST", "HAND", -1)], scope="PERSISTENT_COMBAT", trigger="ON_POWER_PLAYED")],
        "GAME_PIECE": [_make_mech([_make_effect("DRAW_CARD", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_POWER_PLAYED")],
        "LOST_WISP": [_make_mech([_make_effect("DEAL_DAMAGE_ALL", "ALL_ENEMIES", 8)], scope="PERSISTENT_COMBAT", trigger="ON_POWER_PLAYED")],
        "PERMAFROST": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 7)], scope="PERSISTENT_COMBAT", trigger="ON_POWER_PLAYED")],
        "IRON_CLUB": [_make_mech([_make_effect("DRAW_CARD", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_CARD_PLAYED")],
        "INTIMIDATING_HELMET": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 4)], scope="PERSISTENT_COMBAT", trigger="ON_CARD_PLAYED", trigger_filter="COST_2_PLUS")],
        "BRILLIANT_SCARF": [_make_mech([_make_effect("MODIFY_CARD_COST", "HAND", -1)], scope="PERSISTENT_COMBAT", trigger="ON_CARD_PLAYED")],
        "THROWING_AXE": [_make_mech([_make_effect("REPLAY_EFFECT", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_CARD_PLAYED")],
        "RAINBOW_RING": [_make_mech([_make_effect("GAIN_STRENGTH", "SELF", 1), _make_effect("GAIN_DEXTERITY", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_CARD_PLAYED")],
        "RAZOR_TOOTH": [_make_mech([_make_effect("UPGRADE_CARD", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_CARD_PLAYED")],
        "UNCEASING_TOP": [_make_mech([_make_effect("DRAW_CARD", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_CARD_PLAYED")],
        "UNSETTLING_LAMP": [_make_mech([_make_effect("REPLAY_EFFECT", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_DEBUFF_APPLY")],
        "HAND_DRILL": [_make_mech([_make_effect("APPLY_VULNERABLE", "SINGLE_ENEMY", 2)], scope="PERSISTENT_COMBAT", trigger="ON_ATTACK_PLAYED")],
        "GREMLIN_HORN": [_make_mech([_make_effect("GAIN_ENERGY", "SELF", 1), _make_effect("DRAW_CARD", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_ENEMY_DEATH")],
        "THE_ABACUS": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 6)], scope="PERSISTENT_COMBAT", trigger="ON_DRAW")],
        "GAMBLING_CHIP": [_make_mech([_make_effect("DISCARD_CARD", "HAND", 3), _make_effect("DRAW_CARD", "SELF", 3)], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "RUNIC_PYRAMID": [_make_mech([_make_effect("RETAIN_CARD", "HAND", 1, scaling="PER_CARD_IN_HAND")], scope="PERSISTENT_COMBAT", trigger="ON_TURN_END")],
        "RINGING_TRIANGLE": [_make_mech([_make_effect("RETAIN_CARD", "HAND", 1, scaling="PER_CARD_IN_HAND")], scope="TURN_LOCAL", trigger="ON_TURN_END")],
        "ICE_CREAM": [_make_mech([_make_effect("GAIN_NEXT_TURN_ENERGY", "SELF", 1, scaling="DYNAMIC")], scope="PERSISTENT_COMBAT", trigger="ON_TURN_END")],
        "VAMBRACE": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 10, scaling="PER_BLOCK")], scope="PERSISTENT_COMBAT", trigger="ON_BLOCK_GAIN")],
        "PAELS_LEGION": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 10, scaling="PER_BLOCK")], scope="PERSISTENT_COMBAT", trigger="ON_BLOCK_GAIN")],
        "STURDY_CLAMP": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 10)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_END")],
        "TUNGSTEN_ROD": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_HP_LOSS")],
        "BEATING_REMNANT": [_make_mech([_make_effect("SPECIAL_RULE", "SELF", 20)], scope="PERSISTENT_COMBAT", trigger="ON_HP_LOSS")],
        "CHEMICAL_X": [_make_mech([_make_effect("SPECIAL_RULE", "SELF", 2)], scope="PERSISTENT_COMBAT", trigger="ON_CARD_PLAYED", trigger_filter="X_COST")],
        "BELT_BUCKLE": [_make_mech([_make_effect("GAIN_DEXTERITY", "SELF", 2)], scope="PERSISTENT_COMBAT", trigger="PASSIVE_AURA")],
        "CLOAK_CLASP": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 1, scaling="PER_CARD_IN_HAND")], scope="PERSISTENT_COMBAT", trigger="ON_TURN_END")],
        "OBSIDIAN_VICE": [_make_mech([_make_effect("DEAL_DAMAGE", "RANDOM_ENEMY", 1, scaling="PER_CARD_IN_HAND")], scope="PERSISTENT_COMBAT", trigger="ON_TURN_END")],
        "ORICHALCUM": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 6)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_END")],
        "FAKE_ORICHALCUM": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 3)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_END")],
        "RIPPLE_BASIN": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 4)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_END")],
        "PARRYING_SHIELD": [_make_mech([_make_effect("DEAL_DAMAGE", "RANDOM_ENEMY", 6)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_END")],
        "SCREAMING_FLAGON": [_make_mech([_make_effect("DEAL_DAMAGE_ALL", "ALL_ENEMIES", 20)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_END")],
        "ART_OF_WAR": [_make_mech([_make_effect("GAIN_NEXT_TURN_ENERGY", "SELF", 1, timing="NEXT_TURN")], scope="PERSISTENT_COMBAT", trigger="ON_TURN_END")],
        "PAELS_TEARS": [_make_mech([_make_effect("GAIN_NEXT_TURN_ENERGY", "SELF", 2, timing="NEXT_TURN")], scope="PERSISTENT_COMBAT", trigger="ON_TURN_END")],
        "POCKETWATCH": [_make_mech([_make_effect("DRAW_CARD", "SELF", 3, timing="NEXT_TURN")], scope="PERSISTENT_COMBAT", trigger="ON_TURN_END")],
        "SNECKO_EYE": [_make_mech([_make_effect("DRAW_CARD", "SELF", 2)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START")],
        "FIDDLE": [_make_mech([_make_effect("DRAW_CARD", "SELF", 2), _make_effect("PREVENT_DRAW", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START")],
        "HISTORY_COURSE": [_make_mech([_make_effect("COPY_CARD", "HAND", 1, subtype="ATTACK")], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START")],
        "JEWELED_MASK": [_make_mech([_make_effect("DRAW_CARD", "SELF", 1), _make_effect("MODIFY_CARD_COST", "HAND", -2)], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "BELLOWS": [_make_mech([_make_effect("UPGRADE_CARD", "HAND", 5)], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "STONE_CRACKER": [_make_mech([_make_effect("UPGRADE_CARD", "DRAW_PILE", 2)], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "MEAT_ON_THE_BONE": [_make_mech([_make_effect("HEAL_HP", "SELF", 12)], scope="META_RUN", trigger="ON_COMBAT_END")],
        "LIZARD_TAIL": [_make_mech([_make_effect("HEAL_HP", "SELF", 35)], scope="META_RUN", trigger="ON_HP_LOSS")],
        "PANTOGRAPH": [_make_mech([_make_effect("HEAL_HP", "SELF", 25)], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "MINIATURE_TENT": [_make_mech([_make_effect("SPECIAL_RULE", "SELF", 1)], scope="META_RUN", trigger="PASSIVE_AURA")],
        "MEMBERSHIP_CARD": [_make_mech([_make_effect("GAIN_GOLD", "SELF", 100, scaling="DYNAMIC")], scope="META_RUN", trigger="PASSIVE_AURA")],
        "THE_COURIER": [_make_mech([_make_effect("GAIN_GOLD", "SELF", 40, scaling="DYNAMIC")], scope="META_RUN", trigger="PASSIVE_AURA")],
        "MOLTEN_EGG": [_make_mech([_make_effect("UPGRADE_CARD", "DECK", 1)], scope="META_RUN", trigger="PASSIVE_AURA", trigger_filter="ATTACK")],
        "TOXIC_EGG": [_make_mech([_make_effect("UPGRADE_CARD", "DECK", 1)], scope="META_RUN", trigger="PASSIVE_AURA", trigger_filter="SKILL")],
        "FROZEN_EGG": [_make_mech([_make_effect("UPGRADE_CARD", "DECK", 1)], scope="META_RUN", trigger="PASSIVE_AURA", trigger_filter="POWER")],
        # Fool relics
        "TWINE": [_make_mech([_make_effect("GAIN_BLOCK", "SELF", 4)], scope="PERSISTENT_COMBAT", trigger="ON_ARROW_SHOT")],
        "WHITTLING_KNIFE": [_make_mech([_make_effect("GAIN_AIM", "SELF", 5)], scope="PERSISTENT_COMBAT", trigger="ON_DRAW")],
        "FERTILIZER": [_make_mech([_make_effect("GAIN_STRENGTH", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_CARD_CREATED")],
        "OCARINA": [_make_mech([_make_effect("CREATE_CARD", "HAND", 1, subtype="ANY")], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START")],
        "BLESSED_ANTLER": [
            _make_mech([_make_effect("GAIN_ENERGY", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START"),
            _make_mech([_make_effect("CREATE_CARD", "DRAW_PILE", 3, subtype="STATUS")], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START"),
        ],
    }

    if rid in _EXACT_RELICS:
        mechanisms.extend(_EXACT_RELICS[rid])
        unmodeled = False
    else:
        # 2. General deterministic pattern parser over verified catalog text
        # 2a. Determine primary trigger & scope
        if any(p in desc_low for p in ("at the start of each combat", "start each combat", "start combat with", "at the start of elite combats", "at the start of each boss combat", "at the start of the next")):
            trig, scope = "ON_COMBAT_START", "PERSISTENT_COMBAT"
        elif any(p in desc_low for p in ("at the start of your turn", "at the start of each turn", "at the start of your 2nd turn", "at the start of your 3rd turn", "every 3 turns", "every 4 turns", "every 5 turns")):
            trig, scope = "ON_TURN_START", "PERSISTENT_COMBAT"
        elif any(p in desc_low for p in ("at the end of your turn", "at the end of each turn", "at the end of turn")):
            trig, scope = "ON_TURN_END", "PERSISTENT_COMBAT"
        elif "at the end of combat" in desc_low:
            trig, scope = "ON_COMBAT_END", "META_RUN"
        elif "upon pickup" in desc_low or "whenever you enter" in desc_low or "whenever you rest" in desc_low or "whenever you add a card" in desc_low or "whenever you kill" in desc_low or "whenever you climb" in desc_low:
            trig, scope = "PASSIVE_AURA", "META_RUN"
        else:
            trig, scope = "PASSIVE_AURA", "PERSISTENT_COMBAT"

        effs: List[Dict[str, Any]] = []
        # Energy icons
        m_en_block = re.search(rf"(?:gain|additional)\s+((?:{ENERGY_ICON_RE}\s*)+)", desc_low)
        if m_en_block:
            n_en = len(re.findall(ENERGY_ICON_RE, m_en_block.group(1), re.I))
            if n_en > 0:
                effs.append(_make_effect("GAIN_ENERGY", "SELF", n_en))
        # Numeric combat stats & buffs
        for pat, act_name, tgt in (
            (r"(?:gain|with)\s+(\d+)\s+strength", "GAIN_STRENGTH", "SELF"),
            (r"(?:gain|with)\s+(\d+)\s+dexterity", "GAIN_DEXTERITY", "SELF"),
            (r"(?:gain|with)\s+(\d+)\s+vigor", "GAIN_VIGOR", "SELF"),
            (r"(?:gain|with)\s+(\d+)\s+plating", "GAIN_PLATING", "SELF"),
            (r"(?:gain|with)\s+(\d+)\s+stretch", "GAIN_STRETCH", "SELF"),
            (r"(?:gain|with)\s+(\d+)\s+thorns", "GAIN_THORNS", "SELF"),
            (r"(?:gain|with)\s+(\d+)\s+focus", "GAIN_FOCUS", "ORB_QUEUE"),
            (r"(?:gain|with)\s+(\d+)\s+(?:additional\s+)?block", "GAIN_BLOCK", "SELF"),
            (r"(?:gain|with)\s+(\d+)\s+aim", "GAIN_AIM", "SELF"),
            (r"draw\s+(\d+)\s+(?:additional\s+)?cards?", "DRAW_CARD", "SELF"),
            (r"deal\s+(\d+)\s+damage\s+to\s+all\s+enemies", "DEAL_DAMAGE_ALL", "ALL_ENEMIES"),
            (r"deal\s+(\d+)\s+damage\s+to\s+a\s+random\s+enemy", "DEAL_DAMAGE", "RANDOM_ENEMY"),
            (r"apply\s+(\d+)\s+vulnerable\s+to\s+all\s+enemies", "APPLY_VULNERABLE", "ALL_ENEMIES"),
            (r"apply\s+(\d+)\s+weak\s+to\s+all\s+enemies", "APPLY_WEAK", "ALL_ENEMIES"),
            (r"apply\s+(\d+)\s+poison\s+to\s+all\s+enemies", "APPLY_POISON", "ALL_ENEMIES"),
            (r"heal\s+(?:an\s+additional\s+)?(\d+)\s+hp", "HEAL_HP", "SELF"),
            (r"raise\s+your\s+max\s+hp\s+by\s+(\d+)", "HEAL_HP", "SELF"),
            (r"lose\s+(\d+)\s+hp", "LOSE_HP_SELF", "SELF"),
            (r"(?:gain|drop)\s+(\d+)\s+(?:additional\s+)?gold", "GAIN_GOLD", "SELF"),
            (r"upgrade\s+(\d+|a|all)\s+(?:random\s+)?(?:cards?|attacks?|skills?)", "UPGRADE_CARD", "DECK"),
            (r"remove\s+(\d+)\s+cards?\s+from\s+your\s+deck", "EXHAUST_CARD", "DECK"),
        ):
            m = re.search(pat, desc_low)
            if m:
                raw_n = m.group(1)
                amt = 1 if raw_n == "a" else (3 if raw_n == "all" else int(raw_n))
                tim = "ENEMY_SOT" if act_name == "APPLY_POISON" else "NOW"
                effs.append(_make_effect(act_name, tgt, amt, timing=tim))

        if "add a random" in desc_low or "add 1 of" in desc_low or "choose 1 of 3 random colorless" in desc_low:
            effs.append(_make_effect("CREATE_CARD", "HAND", 1, subtype="ANY"))
        m_shuf = re.search(r"\bshuffle\s+(\d+)\s+(?:dazed|soot|wound|burn|slimed|void)", desc_low)
        if m_shuf:
            effs.append(_make_effect("CREATE_CARD", "DRAW_PILE", int(m_shuf.group(1)), subtype="STATUS"))

        if effs:
            _add(effs, scope=scope, trigger=trig)
            # Only clear unmodeled flag for straightforward unconditional triggers/pickups;
            # complex conditional ("whenever ...", "if you ...", "every ...", "first time ...")
            # relics keep has_unmodeled_mechanic=True so LLM review can capture exact conditions.
            is_conditional = any(
                k in desc_low
                for k in ("whenever", "if you ", "every ", "first time", "unless", "instead", "while ", "for each")
            )
            if not is_conditional and len(desc) <= 95 and (trig != "PASSIVE_AURA" or "upon pickup" in desc_low):
                unmodeled = False

    return {
        "meta": {
            "id": rid,
            "name": name,
            "rarity": str(relic.get("rarity") or ""),
            "pool": relic.get("pool"),
        },
        "mechanisms": mechanisms,
        "fallback": {
            "has_unmodeled_mechanic": unmodeled,
            "raw_text": desc,
        },
    }


def _relic_belongs_to_pool(relic: Dict[str, Any], pool_filter: str) -> bool:
    rpool = str(relic.get("pool") or "").upper()
    if "DEPRECATED" in rpool or "FALLBACK" in rpool:
        return False
    if not pool_filter or pool_filter == "ALL":
        return True
    if pool_filter in rpool:
        return True
    # Keep shared / event / ancient relics; exclude other characters' exclusive relic pools
    for other_char in _CHARACTER_POOL_KEYS:
        if other_char != pool_filter and other_char in rpool:
            return False
    return True


def _card_belongs_to_pool(card: Dict[str, Any], pool_filter: str) -> bool:
    cpool = str(card.get("pool") or "").upper()
    if "DEPRECATED" in cpool:
        return False
    if not pool_filter or pool_filter == "ALL":
        return True
    if pool_filter == "COLORLESS":
        return bool(card.get("is_colorless")) or "COLORLESS" in cpool
    if pool_filter in cpool:
        return True
    # Keep colorless, event, token, status, curse, quest cards; exclude other characters' class pools
    for other_char in _CHARACTER_POOL_KEYS:
        if other_char != pool_filter and other_char in cpool:
            return False
    return True


def compile_catalog(catalog: Dict[str, Any], pool_filter: str = "") -> Dict[str, Any]:
    """Compiles a full ModelDb catalog JSON into an STS2 Mechanism Table."""
    schema = load_schema()
    cards_out: Dict[str, Any] = {}
    relics_out: Dict[str, Any] = {}
    enchantments_out: Dict[str, Any] = {}

    pf = pool_filter.strip().upper()
    for card in (catalog.get("cards") or []):
        if not isinstance(card, dict):
            continue
        cid = _norm_id(card.get("id"))
        if not cid or not _card_belongs_to_pool(card, pf):
            continue

        base_v = card.get("base") if isinstance(card.get("base"), dict) else card
        cards_out[f"{cid}::base"] = compile_card_variant(card, base_v, "base")

        upg_v = card.get("upgraded")
        if isinstance(upg_v, dict) and upg_v.get("description") is not None:
            cards_out[f"{cid}::upgraded"] = compile_card_variant(card, upg_v, "upgraded")

    for relic in (catalog.get("relics") or []):
        if not isinstance(relic, dict):
            continue
        rid = _norm_id(relic.get("id"))
        if rid and _relic_belongs_to_pool(relic, pf):
            relics_out[rid] = compile_relic(relic)

    for ench in (catalog.get("enchantments") or []):
        if not isinstance(ench, dict):
            continue
        eid = _norm_id(ench.get("id"))
        if not eid or "DEPRECATED" in eid or "MOCK" in eid:
            continue
        enchantments_out[eid] = compile_enchantment(ench)

    unmodeled_cards = sum(1 for v in cards_out.values() if v["fallback"]["has_unmodeled_mechanic"])
    unmodeled_relics = sum(1 for v in relics_out.values() if v["fallback"]["has_unmodeled_mechanic"])
    unmodeled_ench = sum(1 for v in enchantments_out.values() if v["fallback"]["has_unmodeled_mechanic"])

    return {
        "schema_version": schema.get("version", "1.0.0"),
        "build_id": str(catalog.get("build_id") or "unknown"),
        "pool_filter": pf or "ALL",
        "stats": {
            "card_variants": len(cards_out),
            "unmodeled_card_variants": unmodeled_cards,
            "relics": len(relics_out),
            "unmodeled_relics": unmodeled_relics,
            "enchantments": len(enchantments_out),
            "unmodeled_enchantments": unmodeled_ench,
        },
        "cards": cards_out,
        "relics": relics_out,
        "enchantments": enchantments_out,
    }


def export_llm_review_batch(table: Dict[str, Any], pool_only: str = "") -> Dict[str, Any]:
    """Extracts only `has_unmodeled_mechanic == true` entries for targeted offline LLM compilation."""
    schema = load_schema()
    po = pool_only.strip().upper()
    pending_cards = {
        k: v
        for k, v in (table.get("cards") or {}).items()
        if v.get("fallback", {}).get("has_unmodeled_mechanic")
        and (not po or po in str(v.get("meta", {}).get("pool") or "").upper())
    }
    pending_relics = {
        k: v
        for k, v in (table.get("relics") or {}).items()
        if v.get("fallback", {}).get("has_unmodeled_mechanic")
        and (not po or po in str(v.get("meta", {}).get("pool") or "").upper())
    }
    pending_ench = {k: v for k, v in (table.get("enchantments") or {}).items() if v.get("fallback", {}).get("has_unmodeled_mechanic")}
    return {
        "build_id": table.get("build_id"),
        "allowed_enums": schema["enums"],
        "counts": {
            "cards": len(pending_cards),
            "relics": len(pending_relics),
            "enchantments": len(pending_ench),
        },
        "cards": pending_cards,
        "relics": pending_relics,
        "enchantments": pending_ench,
    }


def merge_llm_patch(table: Dict[str, Any], patch: Dict[str, Any]) -> Tuple[Dict[str, Any], int]:
    """Merges LLM-compiled `mechanisms` / `modifiers` and `fallback` fields into the table without overwriting ground-truth `meta`."""
    updated = 0
    for section in ("cards", "relics", "enchantments"):
        sec_dst = table.get(section) or {}
        sec_src = patch.get(section) or {}
        for key, item in sec_src.items():
            if key not in sec_dst or not isinstance(item, dict):
                continue
            if section == "enchantments" and isinstance(item.get("modifiers"), list):
                sec_dst[key]["modifiers"] = item["modifiers"]
                updated += 1
            elif isinstance(item.get("mechanisms"), list):
                sec_dst[key]["mechanisms"] = item["mechanisms"]
                updated += 1
            if isinstance(item.get("fallback"), dict):
                sec_dst[key]["fallback"]["has_unmodeled_mechanic"] = bool(item["fallback"].get("has_unmodeled_mechanic", False))
                if "residual_clauses" in item["fallback"]:
                    sec_dst[key]["fallback"]["residual_clauses"] = list(item["fallback"]["residual_clauses"] or [])

    table["stats"] = {
        "card_variants": len(table.get("cards") or {}),
        "unmodeled_card_variants": sum(1 for v in (table.get("cards") or {}).values() if v.get("fallback", {}).get("has_unmodeled_mechanic")),
        "relics": len(table.get("relics") or {}),
        "unmodeled_relics": sum(1 for v in (table.get("relics") or {}).values() if v.get("fallback", {}).get("has_unmodeled_mechanic")),
        "enchantments": len(table.get("enchantments") or {}),
        "unmodeled_enchantments": sum(1 for v in (table.get("enchantments") or {}).values() if v.get("fallback", {}).get("has_unmodeled_mechanic")),
    }
    return table, updated


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Compile raw STS2 ModelDb catalog into causal mechanism JSON")
    parser.add_argument("--catalog", required=True, help="Path to exported ModelDb catalog JSON")
    parser.add_argument("--pool", default="ALL", help="Pool filter (e.g. SILENT, ALL; includes colorless/event/status/curse)")
    parser.add_argument("--out", required=True, help="Output mechanism table JSON path")
    parser.add_argument("--export-llm-batch", default="", help="Optional path to export unmodeled entries for LLM pass")
    parser.add_argument("--llm-batch-pool-only", default="", help="Optional pool filter for exported LLM review batch")
    parser.add_argument("--merge-llm-batch", default="", help="Optional path to LLM-compiled patch JSON to merge")
    args = parser.parse_args(argv)

    with open(args.catalog, "r", encoding="utf-8") as fp:
        catalog = json.load(fp)

    table = compile_catalog(catalog, pool_filter=args.pool)
    if args.merge_llm_batch:
        with open(args.merge_llm_batch, "r", encoding="utf-8") as fp:
            patch = json.load(fp)
        table, cnt = merge_llm_patch(table, patch)
        print(f"[OK] Merged {cnt} curated LLM mechanism entries from {args.merge_llm_batch}")

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fp:
        json.dump(table, fp, indent=2, ensure_ascii=False)
    print(f"[OK] Wrote mechanism table -> {args.out}")
    print(json.dumps(table["stats"], indent=2, ensure_ascii=False))

    if args.export_llm_batch:
        batch = export_llm_review_batch(table, pool_only=args.llm_batch_pool_only)
        os.makedirs(os.path.dirname(os.path.abspath(args.export_llm_batch)), exist_ok=True)
        with open(args.export_llm_batch, "w", encoding="utf-8") as fp:
            json.dump(batch, fp, indent=2, ensure_ascii=False)
        print(f"[OK] Exported unmodeled LLM review batch -> {args.export_llm_batch}")
        print(json.dumps(batch["counts"], indent=2, ensure_ascii=False))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

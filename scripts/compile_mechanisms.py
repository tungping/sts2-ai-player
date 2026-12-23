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

        # ALL enemies lose N Strength this turn
        if not matched:
            m_strdown = re.fullmatch(r"all\s+enemies\s+lose\s+(\d+)\s+strength(?:\s+this\s+turn)?", cl_low)
            if m_strdown:
                extra_mechs.append(
                    _make_mech(
                        [_make_effect("GAIN_STRENGTH", "ALL_ENEMIES", -int(m_strdown.group(1)))],
                        scope="TURN_LOCAL",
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
                extra_mechs.append(_make_mech([_make_effect("OSTY_ATTACK", "SINGLE_ENEMY", int(m_osty_b.group(1)))], scope="PERSISTENT_COMBAT", trigger="ON_OSTY_CHANGE"))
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

    has_unmodeled = bool(remaining_residuals) or (not mechanisms and ctype not in ("Status", "Curse"))

    return {
        "meta": {
            "id": cid,
            "name": str(variant_obj.get("name") or card_root.get("name") or cid),
            "variant": variant_name,
            "pool": pool,
            "is_colorless": bool(card_root.get("is_colorless") or variant_obj.get("is_colorless")),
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
    """Deterministic baseline compilation for STS2 Relics; marks complex relics for LLM pass."""
    rid = _norm_id(relic.get("id"))
    name = str(relic.get("name") or rid)
    desc = str(relic.get("description") or "").strip()
    desc_low = desc.lower()
    mechanisms: List[Dict[str, Any]] = []
    unmodeled = True

    # Well-structured STS2 Silent & shared relic rules
    if rid == "RING_OF_THE_SNAKE":
        mechanisms.append(_make_mech([_make_effect("DRAW_CARD", "SELF", 2)], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START"))
        unmodeled = False
    elif rid == "NINJA_SCROLL":
        mechanisms.append(_make_mech([_make_effect("CREATE_CARD", "HAND", 3, subtype="SHIV")], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START"))
        unmodeled = False
    elif rid == "TWISTED_FUNNEL":
        mechanisms.append(_make_mech([_make_effect("APPLY_POISON", "ALL_ENEMIES", 4, timing="ENEMY_SOT")], scope="PERSISTENT_COMBAT", trigger="ON_COMBAT_START"))
        unmodeled = False
    elif rid == "SNECKO_SKULL":
        mechanisms.append(_make_mech([_make_effect("APPLY_POISON", "SINGLE_ENEMY", 1, timing="ENEMY_SOT")], scope="PERSISTENT_COMBAT", trigger="ON_POISON_APPLY"))
        unmodeled = False
    elif rid == "TOUGH_BANDAGES":
        mechanisms.append(_make_mech([_make_effect("GAIN_BLOCK", "SELF", 3)], scope="PERSISTENT_COMBAT", trigger="ON_DISCARD"))
        unmodeled = False
    elif rid == "TINGSHA":
        mechanisms.append(_make_mech([_make_effect("DEAL_DAMAGE", "RANDOM_ENEMY", 3)], scope="PERSISTENT_COMBAT", trigger="ON_DISCARD"))
        unmodeled = False
    elif rid == "HELICAL_DART":
        mechanisms.append(_make_mech([_make_effect("GAIN_DEXTERITY", "SELF", 1)], scope="TURN_LOCAL", trigger="ON_CARD_PLAYED", trigger_filter="SHIV"))
        unmodeled = False
    elif rid == "PAPER_KRANE":
        mechanisms.append(_make_mech([_make_effect("SPECIAL_RULE", "ALL_ENEMIES", 0.4)], scope="PERSISTENT_COMBAT", trigger="PASSIVE_AURA", trigger_filter="WEAK"))
        unmodeled = False
    else:
        if re.search(r"at the start of each turn.*gain\s+(?:1\s+)?\[[^\]]*energy", desc_low) or "gain 1 energy at the start of" in desc_low:
            mechanisms.append(_make_mech([_make_effect("GAIN_ENERGY", "SELF", 1)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START"))
        if re.search(r"at the end of combat.*heal\s+(\d+)\s+hp", desc_low):
            m = re.search(r"heal\s+(\d+)\s+hp", desc_low)
            if m:
                mechanisms.append(_make_mech([_make_effect("HEAL_HP", "SELF", int(m.group(1)))], scope="META_RUN", trigger="ON_COMBAT_END"))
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

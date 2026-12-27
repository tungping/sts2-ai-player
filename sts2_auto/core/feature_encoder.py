"""
STS2 Online/Offline Unified Feature Encoder (Phase 1).

Deterministic, pure-Python (zero third-party dependencies) feature extractor that
converts a hypothetical or live STS2 run state:
  (deck with upgrades & enchantments, relics, potions, hp/max_hp, ascension,
   act/floor, target encounter profile)
into a fixed-schema numeric feature dictionary/vector shared identically between
offline Colab model training and sub-millisecond local inference.
"""

import copy
import hashlib
import json
import os
from typing import Any, Dict, List, Optional, Tuple

from ..config import is_status_or_curse_id
from .semantic_sieve import sieve_card_text

FEATURE_SCHEMA_VERSION = "1.0.0"

# Ordered canonical feature list to prevent train/inference column drift.
FEATURE_NAMES: Tuple[str, ...] = (
    # 1. Run & Player State
    "act",
    "floor",
    "ascension",
    "hp",
    "max_hp",
    "hp_pct",
    "gold",
    "potion_count",
    "max_potion_slots",
    "usable_combat_potions",
    "relic_count",
    # 2. Deck Size, Composition & Cost Curve
    "deck_size",
    "starter_strike_ratio",
    "starter_defend_ratio",
    "curse_status_count",
    "curse_status_ratio",
    "upgraded_ratio",
    "enchanted_count",
    "cost_0_cnt",
    "cost_1_cnt",
    "cost_2_cnt",
    "cost_3plus_cnt",
    "cost_x_cnt",
    "avg_cost",
    "attack_ratio",
    "block_ratio",
    "power_ratio",
    "skill_ratio",
    # 3. Output, Tempo & Keyword Density
    "avg_dmg_per_card",
    "avg_aoe_dmg_per_card",
    "avg_blk_per_card",
    "draw_density",
    "energy_gen_density",
    "weak_density",
    "vuln_density",
    "poison_density",
    "doom_density",
    "strength_sources",
    "dexterity_sources",
    "focus_sources",
    "exhaust_card_ratio",
    "ethereal_count",
    "innate_count",
    "retain_count",
    "sly_count",
    "replay_total",
    # 4. STS2 Producer <-> Consumer Causal Synergy Loops
    "loop_exhaust_prod",
    "loop_exhaust_cons",
    "loop_exhaust_synergy",
    "loop_discard_prod",
    "loop_discard_cons",
    "loop_discard_synergy",
    "loop_poison_prod",
    "loop_poison_cons",
    "loop_poison_synergy",
    "loop_creation_prod",
    "loop_creation_cons",
    "loop_creation_synergy",
    "loop_orb_prod",
    "loop_orb_cons",
    "loop_orb_synergy",
    "loop_star_prod",
    "loop_star_cons",
    "loop_star_synergy",
    "loop_osty_prod",
    "loop_osty_cons",
    "loop_osty_synergy",
    "loop_arrow_prod",
    "loop_arrow_cons",
    "loop_arrow_synergy",
    "loop_melody_prod",
    "loop_melody_cons",
    "loop_melody_synergy",
    # 5. Encounter Context & Deck x Encounter Interaction Terms
    "room_is_weak",
    "room_is_regular",
    "room_is_elite",
    "room_is_boss",
    "enc_need_aoe",
    "enc_need_burst",
    "enc_need_block",
    "enc_need_scaling",
    "enc_need_debuff",
    "enc_anti_spam",
    "enc_status_pollution",
    "enc_multi_hit",
    "deck_aoe_x_need_aoe",
    "deck_spam_x_anti_spam",
    "deck_size_x_pollution",
    "deck_blk_x_multi_hit",
)


def compute_feature_schema_hash() -> str:
    payload = json.dumps(
        {"version": FEATURE_SCHEMA_VERSION, "features": list(FEATURE_NAMES)},
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _norm_id(raw: Any) -> str:
    s = str(raw or "").upper().strip()
    for pref in ("CARD.", "RELIC.", "POTION.", "ENCHANTMENT.", "ENCOUNTER."):
        if s.startswith(pref):
            s = s[len(pref):]
    return s


def _is_starter_strike(cid: str, name: str = "") -> bool:
    return cid.startswith("STRIKE_") or cid == "STRIKE" or name.replace("+", "").strip().lower() == "strike"


def _is_starter_defend(cid: str, name: str = "") -> bool:
    return cid.startswith("DEFEND_") or cid == "DEFEND" or name.replace("+", "").strip().lower() == "defend"


def load_mechanism_table(path: str) -> Optional[Dict[str, Any]]:
    if not path or not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as fp:
        data = json.load(fp)
    return data if isinstance(data, dict) else None


def compose_card_with_enchantment(
    card_entry: Dict[str, Any],
    enchantment_entry: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Deterministically composes CardBase (+) Enchantment Modifier without Cartesian explosion.
    Returns a fresh composed card entry copy.
    """
    composed = copy.deepcopy(card_entry)
    if not isinstance(enchantment_entry, dict):
        return composed

    meta = composed.setdefault("meta", {})
    kws = list(meta.get("keywords") or [])
    mechs = composed.setdefault("mechanisms", [])
    replay_extra = 0

    for mod in (enchantment_entry.get("modifiers") or []):
        if not isinstance(mod, dict):
            continue
        mtype = str(mod.get("modifier") or "").upper()
        if mtype == "ADD_REPLAY":
            amt = max(1, int(mod.get("amount") or 1))
            replay_extra += amt
            if "REPLAY" not in kws:
                kws.append("REPLAY")
        elif mtype == "MULTIPLY_DAMAGE":
            mult = float(mod.get("amount") or 2.0)
            for m in mechs:
                for eff in (m.get("effects") or []):
                    if eff.get("action") in ("DEAL_DAMAGE", "DEAL_DAMAGE_ALL", "OSTY_ATTACK"):
                        if isinstance(eff.get("amount"), (int, float)):
                            eff["amount"] = round(float(eff["amount"]) * mult, 2)
        elif mtype == "ADD_DAMAGE":
            delta = float(mod.get("amount") or 0.0)
            for m in mechs:
                for eff in (m.get("effects") or []):
                    if eff.get("action") in ("DEAL_DAMAGE", "DEAL_DAMAGE_ALL"):
                        if isinstance(eff.get("amount"), (int, float)):
                            eff["amount"] = round(float(eff["amount"]) + delta, 2)
        elif mtype == "ADD_BLOCK":
            delta = float(mod.get("amount") or 0.0)
            for m in mechs:
                for eff in (m.get("effects") or []):
                    if eff.get("action") == "GAIN_BLOCK":
                        if isinstance(eff.get("amount"), (int, float)):
                            eff["amount"] = round(float(eff["amount"]) + delta, 2)
        elif mtype == "ADD_KEYWORD":
            kw = str(mod.get("keyword") or "").upper()
            if kw and kw not in kws:
                kws.append(kw)
        elif mtype == "REMOVE_KEYWORD":
            kw = str(mod.get("keyword") or "").upper()
            kws = [k for k in kws if k != kw]
        elif mtype == "ADD_EFFECT" and isinstance(mod.get("effect"), dict):
            target_mech = next((m for m in mechs if m.get("trigger") == "ON_PLAY"), None)
            if target_mech is None:
                target_mech = {
                    "scope": "IMMEDIATE",
                    "trigger": "ON_PLAY",
                    "trigger_filter": "NONE",
                    "conditions": [],
                    "effects": [],
                }
                mechs.append(target_mech)
            target_mech.setdefault("effects", []).append(copy.deepcopy(mod["effect"]))
        elif mtype == "RANDOMIZE_COST":
            meta["has_random_cost"] = True

    meta["keywords"] = kws
    if replay_extra > 0:
        meta["replay"] = int(meta.get("replay") or 0) + replay_extra
    return composed


def _resolve_card_entry(
    card: Dict[str, Any],
    mech_table: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    cid = _norm_id(card.get("id") or card.get("card_id"))
    cname = str(card.get("name") or cid)
    is_upg = bool(card.get("is_upgraded") or card.get("upgraded") or "+" in cname)
    variant = "upgraded" if is_upg else "base"

    entry = None
    if isinstance(mech_table, dict):
        cards_map = mech_table.get("cards") or {}
        entry = cards_map.get(f"{cid}::{variant}") or cards_map.get(f"{cid}::base")

    if entry is None:
        # Seamless fallback to semantic_sieve so encoder works even without full compiled table
        sieved = sieve_card_text(card, in_combat=True)
        atom = sieved["atomic"]
        effs: List[Dict[str, Any]] = []
        if int(atom.get("damage") or 0) > 0:
            effs.append(
                {
                    "action": "DEAL_DAMAGE_ALL" if atom.get("is_aoe") else "DEAL_DAMAGE",
                    "target": "ALL_ENEMIES" if atom.get("is_aoe") else "SINGLE_ENEMY",
                    "subtype": "NONE",
                    "amount": int(atom["damage"]),
                    "hits": max(1, int(atom.get("hits") or 1)),
                    "scaling": "X_COST" if atom.get("x_times") else "FIXED",
                    "timing": "NOW",
                }
            )
        if int(atom.get("osty_damage") or 0) > 0:
            effs.append({"action": "OSTY_ATTACK", "target": "SINGLE_ENEMY", "subtype": "NONE", "amount": int(atom["osty_damage"]), "timing": "NOW"})
        if int(atom.get("block") or 0) > 0:
            effs.append({"action": "GAIN_BLOCK", "target": "SELF", "subtype": "NONE", "amount": int(atom["block"]), "timing": "NOW"})
        if int(atom.get("draw") or 0) > 0:
            effs.append({"action": "DRAW_CARD", "target": "SELF", "subtype": "NONE", "amount": int(atom["draw"]), "timing": "NOW"})
        if int(atom.get("energy_gain") or 0) > 0:
            effs.append({"action": "GAIN_ENERGY", "target": "SELF", "subtype": "NONE", "amount": int(atom["energy_gain"]), "timing": "NOW"})
        if int(atom.get("weak") or 0) > 0:
            effs.append({"action": "APPLY_WEAK", "target": "SINGLE_ENEMY", "subtype": "NONE", "amount": int(atom["weak"]), "timing": "NOW"})
        if int(atom.get("vulnerable") or 0) > 0:
            effs.append({"action": "APPLY_VULNERABLE", "target": "SINGLE_ENEMY", "subtype": "NONE", "amount": int(atom["vulnerable"]), "timing": "NOW"})
        if int(atom.get("poison") or 0) > 0:
            effs.append({"action": "APPLY_POISON", "target": "SINGLE_ENEMY", "subtype": "NONE", "amount": int(atom["poison"]), "timing": "ENEMY_SOT"})
        if int(atom.get("doom") or 0) > 0:
            effs.append({"action": "APPLY_DOOM", "target": "SINGLE_ENEMY", "subtype": "NONE", "amount": int(atom["doom"]), "timing": "ENEMY_EOT"})
        if int(atom.get("strength") or 0) > 0:
            effs.append({"action": "GAIN_STRENGTH", "target": "SELF", "subtype": "NONE", "amount": int(atom["strength"]), "timing": "NOW"})
        if int(atom.get("dexterity") or 0) > 0:
            effs.append({"action": "GAIN_DEXTERITY", "target": "SELF", "subtype": "NONE", "amount": int(atom["dexterity"]), "timing": "NOW"})
        if int(atom.get("focus") or 0) > 0:
            effs.append({"action": "GAIN_FOCUS", "target": "ORB_QUEUE", "subtype": "NONE", "amount": int(atom["focus"]), "timing": "NOW"})
        if int(atom.get("star_gain") or 0) > 0:
            effs.append({"action": "GAIN_STARS", "target": "SELF", "subtype": "NONE", "amount": int(atom["star_gain"]), "timing": "NOW"})
        if int(atom.get("summon") or 0) > 0:
            effs.append({"action": "SUMMON_OSTY", "target": "OSTY", "subtype": "NONE", "amount": int(atom["summon"]), "timing": "NOW"})
        for orb in (atom.get("channel") or []):
            effs.append({"action": "CHANNEL_ORB", "target": "ORB_QUEUE", "subtype": str(orb).upper(), "amount": 1, "timing": "NOW"})

        desc_low = str(card.get("description") or "").lower()
        if "discard" in desc_low and "discard pile" not in desc_low and not atom.get("sly"):
            effs.append({"action": "DISCARD_CARD", "target": "HAND", "subtype": "NONE", "amount": 1, "timing": "NOW"})
        if "shiv" in desc_low:
            effs.append({"action": "CREATE_CARD", "target": "HAND", "subtype": "SHIV", "amount": 1, "timing": "NOW"})

        kws = [k.upper() for k in ("exhaust", "ethereal", "innate", "retain", "sly", "eternal", "unplayable") if atom.get(k)]
        if int(atom.get("replay") or 0) > 0:
            kws.append("REPLAY")
        mechs = [{"scope": "PERSISTENT_COMBAT" if card.get("type") == "Power" else "IMMEDIATE", "trigger": "ON_PLAY", "effects": effs}] if effs else []
        if "SLY" in kws:
            mechs.append({"scope": "IMMEDIATE", "trigger": "ON_DISCARD", "effects": [{"action": "REPLAY_EFFECT", "target": "SELF", "subtype": "NONE", "amount": 1, "timing": "NOW"}]})

        entry = {
            "meta": {
                "id": cid,
                "name": cname,
                "variant": variant,
                "type": str(card.get("type") or "Skill"),
                "cost": card.get("cost"),
                "star_cost": card.get("star_cost"),
                "keywords": kws,
                "replay": int(atom.get("replay") or 0),
            },
            "mechanisms": mechs,
        }

    # Compose enchantment modifier if card carries an enchantment
    raw_enc = card.get("enchantment")
    enc_id = _norm_id(raw_enc.get("id") if isinstance(raw_enc, dict) else raw_enc)
    if enc_id:
        ench_entry = None
        if isinstance(mech_table, dict):
            ench_entry = (mech_table.get("enchantments") or {}).get(enc_id)
        if ench_entry is None:
            # Built-in minimal modifier fallback for core STS2 enchantments
            if "SPIRAL" in enc_id or "GLAM" in enc_id:
                ench_entry = {"modifiers": [{"modifier": "ADD_REPLAY", "amount": 1}]}
            elif "INSTINCT" in enc_id:
                ench_entry = {"modifiers": [{"modifier": "MULTIPLY_DAMAGE", "amount": 2.0}]}
            elif "SWIFT" in enc_id:
                ench_entry = {"modifiers": [{"modifier": "ADD_EFFECT", "effect": {"action": "DRAW_CARD", "target": "SELF", "subtype": "NONE", "amount": 1, "timing": "NOW"}}]}
            elif "SOULS_POWER" in enc_id:
                ench_entry = {"modifiers": [{"modifier": "REMOVE_KEYWORD", "keyword": "EXHAUST"}]}
            elif "GOOPY" in enc_id:
                ench_entry = {"modifiers": [{"modifier": "ADD_KEYWORD", "keyword": "EXHAUST"}]}
            elif "SLITHER" in enc_id:
                ench_entry = {"modifiers": [{"modifier": "RANDOMIZE_COST"}]}
        entry = compose_card_with_enchantment(entry, ench_entry)
    return entry


def _extract_encounter_flags(encounter_profile: Optional[Dict[str, Any]], room_type: str = "") -> Dict[str, float]:
    from . import monster_engine

    ep = encounter_profile or {}
    rt = str(room_type or ep.get("room_type") or "").lower()
    eid = _norm_id(ep.get("encounter_id") or ep.get("id") or "")

    # Auto-enrich with STS2 monster_engine elite/boss profiles so train & live inference stay 100% aligned
    ref_prof = None
    if eid:
        if "boss" in rt or eid.endswith("_BOSS"):
            ref_prof = monster_engine.get_boss_prep_profile(eid)
        elif "elite" in rt or eid.endswith("_ELITE"):
            ref_prof = monster_engine.get_elite_encounter_profile(eid)
        if ref_prof is None:
            ref_prof = monster_engine.get_elite_encounter_profile(eid) or monster_engine.get_boss_prep_profile(eid)

    tags = {str(t).upper() for t in (ep.get("tags") or [])}
    needs = {str(n).upper() for n in (ep.get("needs") or [])}
    summary_parts = [str(ep.get("summary") or "").lower()]
    if isinstance(ref_prof, dict):
        tags.update(str(t).upper() for t in (ref_prof.get("tags") or []))
        needs.update(str(n).upper() for n in (ref_prof.get("needs") or []))
        if ref_prof.get("summary"):
            summary_parts.append(str(ref_prof["summary"]).lower())

    tokens = tags | needs
    token_blob = " ".join(sorted(tokens))
    summary_low = " ".join(p for p in summary_parts if p)
    enemies_list = ep.get("enemies") or ep.get("monsters") or []
    is_multi_enemy = isinstance(enemies_list, list) and len(enemies_list) >= 2

    is_weak = ("weak" in rt) or eid.endswith("_WEAK")
    is_elite = ("elite" in rt) or eid.endswith("_ELITE")
    is_boss = ("boss" in rt) or eid.endswith("_BOSS")
    is_regular = (not is_weak) and (not is_elite) and (not is_boss) and (rt in ("monster", "regular", "regular_monster", ""))

    need_aoe = float(
        is_multi_enemy
        or any(k in token_blob for k in ("AOE", "SWARM", "MULTI_ENEMY", "MINION"))
        or "aoe" in summary_low
    )
    need_burst = float(
        any(k in token_blob for k in ("BURST", "FRONTLOAD", "DPS_RACE", "SCALING_ENEMY"))
        or "burst" in summary_low
    )
    need_block = float(
        any(k in token_blob for k in ("BLOCK", "HEAVY_HIT", "DEFENSE"))
        or "block" in summary_low
        or "厚防" in summary_low
    )
    need_scaling = float(
        is_boss
        or "SCAL" in token_blob
        or "scaling" in summary_low
        or "成长" in summary_low
    )
    need_debuff = float(
        any(k in token_blob for k in ("WEAK", "DEBUFF", "STR_DOWN", "ARTIFACT_STRIP"))
        or "weak" in summary_low
        or "减力" in summary_low
    )
    anti_spam = float(
        any(k in eid for k in ("AEONGLASS", "GLOBE_HEAD", "QUEEN"))
        or "ANTI_SPAM" in token_blob
        or "SPAM" in token_blob
        or "galvanic" in summary_low
        or "withering" in summary_low
        or "bound" in summary_low
    )
    status_pollution = float(
        any(k in eid for k in ("AEONGLASS", "ENTOMANCER", "INSATIABLE", "KNOWLEDGE_DEMON", "INFESTED", "MECHA_KNIGHT"))
        or "STATUS" in token_blob
        or any(w in summary_low for w in ("wither", "dazed", "frantic", "status", "burn", "塞状态"))
    )
    multi_hit = float(
        any(k in eid for k in ("TEST_SUBJECT", "LAGAVULIN_MATRIARCH", "QUEEN", "KAISER_CRAB", "SOUL_NEXUS"))
        or "MULTI_HIT" in token_blob
        or "multi" in summary_low
        or "多段" in summary_low
    )

    return {
        "room_is_weak": 1.0 if is_weak else 0.0,
        "room_is_regular": 1.0 if is_regular else 0.0,
        "room_is_elite": 1.0 if is_elite else 0.0,
        "room_is_boss": 1.0 if is_boss else 0.0,
        "enc_need_aoe": need_aoe,
        "enc_need_burst": need_burst,
        "enc_need_block": need_block,
        "enc_need_scaling": need_scaling,
        "enc_need_debuff": need_debuff,
        "enc_anti_spam": anti_spam,
        "enc_status_pollution": status_pollution,
        "enc_multi_hit": multi_hit,
    }


def encode_state_features(
    deck: List[Dict[str, Any]],
    relics: Optional[List[Any]] = None,
    potions: Optional[List[Any]] = None,
    *,
    hp: int = 70,
    max_hp: int = 70,
    gold: int = 0,
    act: int = 1,
    floor: int = 1,
    ascension: int = 10,
    max_potion_slots: int = 3,
    room_type: str = "regular_monster",
    encounter_profile: Optional[Dict[str, Any]] = None,
    mech_table: Optional[Dict[str, Any]] = None,
) -> Dict[str, float]:
    """Encodes full run + hypothetical deck + encounter context into canonical FEATURE_NAMES dict."""
    cards = [c for c in (deck or []) if isinstance(c, dict)]
    n = max(1, len(cards))
    relic_list = list(relics or [])
    potion_list = [p for p in (potions or []) if p]

    usable_pots = 0
    for p in potion_list:
        if isinstance(p, dict):
            if p.get("can_use_in_combat", True) is not False:
                usable_pots += 1
        elif str(p).strip():
            usable_pots += 1

    starter_strikes = 0
    starter_defends = 0
    curse_status = 0
    upgraded_cnt = 0
    enchanted_cnt = 0
    cost_0 = cost_1 = cost_2 = cost_3p = cost_x = 0
    num_costs: List[int] = []
    atk_cnt = blk_cnt = pow_cnt = skl_cnt = 0

    total_dmg = 0.0
    total_aoe_dmg = 0.0
    total_blk = 0.0
    draw_sum = 0.0
    energy_sum = 0.0
    weak_sum = 0.0
    vuln_sum = 0.0
    poison_sum = 0.0
    doom_sum = 0.0
    str_src = dex_src = foc_src = 0
    exhaust_cnt = ethereal_cnt = innate_cnt = retain_cnt = sly_cnt = 0
    replay_total = 0

    # Producer / consumer counters for STS2 synergy loops
    loops = {
        "exhaust": [0, 0],
        "discard": [0, 0],
        "poison": [0, 0],
        "creation": [0, 0],
        "orb": [0, 0],
        "star": [0, 0],
        "osty": [0, 0],
        "arrow": [0, 0],
        "melody": [0, 0],
    }

    for raw_c in cards:
        cid = _norm_id(raw_c.get("id") or raw_c.get("card_id"))
        cname = str(raw_c.get("name") or cid)
        ctype_raw = str(raw_c.get("type") or "")
        if is_status_or_curse_id(cid, ctype_raw):
            curse_status += 1
            continue

        if _is_starter_strike(cid, cname):
            starter_strikes += 1
        elif _is_starter_defend(cid, cname):
            starter_defends += 1

        if raw_c.get("is_upgraded") or raw_c.get("upgraded") or "+" in cname:
            upgraded_cnt += 1
        if raw_c.get("enchantment") or raw_c.get("is_enchanted"):
            enchanted_cnt += 1

        entry = _resolve_card_entry(raw_c, mech_table)
        meta = entry.get("meta") or {}
        ctype = str(meta.get("type") or ctype_raw or "Skill").strip()
        if ctype == "Attack":
            atk_cnt += 1
        elif ctype == "Power":
            pow_cnt += 1
        elif ctype == "Skill":
            skl_cnt += 1

        c_raw = meta.get("cost")
        c_str = str(c_raw).strip().upper() if c_raw is not None else ""
        if c_str == "X":
            cost_x += 1
        elif c_str.lstrip("-").isdigit():
            cv = max(0, int(c_str))
            num_costs.append(cv)
            if cv == 0:
                cost_0 += 1
            elif cv == 1:
                cost_1 += 1
            elif cv == 2:
                cost_2 += 1
            else:
                cost_3p += 1

        kws = set(meta.get("keywords") or [])
        if "EXHAUST" in kws:
            exhaust_cnt += 1
            loops["exhaust"][0] += 1
        if "ETHEREAL" in kws:
            ethereal_cnt += 1
        if "INNATE" in kws:
            innate_cnt += 1
        if "RETAIN" in kws:
            retain_cnt += 1
        if "SLY" in kws:
            sly_cnt += 1
            loops["discard"][1] += 1

        rep = max(0, int(meta.get("replay") or 0))
        replay_total += rep
        mult = 1 + rep
        has_blk_eff = False

        for mech in (entry.get("mechanisms") or []):
            trig = str(mech.get("trigger") or "")
            if trig == "ON_EXHAUST":
                loops["exhaust"][1] += 1
            elif trig == "ON_DISCARD":
                loops["discard"][1] += 1
            elif trig == "ON_POISON_APPLY":
                loops["poison"][1] += 1
            elif trig == "ON_CARD_CREATED":
                loops["creation"][1] += 1
            elif trig in ("ON_ORB_CHANNEL", "ON_ORB_EVOKE"):
                loops["orb"][1] += 1
            elif trig == "ON_STAR_CHANGE":
                loops["star"][1] += 1
            elif trig == "ON_OSTY_CHANGE":
                loops["osty"][1] += 1
            elif trig in ("ON_ARROW_SHOT", "ON_IMPALED_TRIGGER"):
                loops["arrow"][1] += 1
            elif trig == "ON_MELODY_SWITCH":
                loops["melody"][1] += 1

            eff_mult = mult if mech.get("scope") == "IMMEDIATE" else 1
            for eff in (mech.get("effects") or []):
                act_name = str(eff.get("action") or "")
                amt = float(eff.get("amount") or 0.0) if isinstance(eff.get("amount"), (int, float)) else 1.0
                hits = max(1, int(eff.get("hits") or 1))
                val = amt * hits * eff_mult

                if act_name == "DEAL_DAMAGE":
                    total_dmg += val
                elif act_name == "DEAL_DAMAGE_ALL":
                    total_dmg += val * 1.4
                    total_aoe_dmg += val
                elif act_name == "OSTY_ATTACK":
                    total_dmg += val
                    loops["osty"][1] += 1
                elif act_name == "GAIN_BLOCK":
                    total_blk += val
                    has_blk_eff = True
                elif act_name == "DRAW_CARD":
                    draw_sum += val
                elif act_name in ("GAIN_ENERGY", "GAIN_NEXT_TURN_ENERGY"):
                    energy_sum += val
                elif act_name == "APPLY_WEAK":
                    weak_sum += val
                elif act_name == "APPLY_VULNERABLE":
                    vuln_sum += val
                elif act_name == "APPLY_POISON":
                    poison_sum += val
                    loops["poison"][0] += 1
                elif act_name == "APPLY_DOOM":
                    if str(eff.get("target") or "") != "SELF":
                        doom_sum += val
                elif act_name == "GAIN_STRENGTH":
                    if amt > 0:
                        str_src += 1
                elif act_name == "GAIN_DEXTERITY":
                    if amt > 0:
                        dex_src += 1
                elif act_name in ("GAIN_FOCUS", "GAIN_ORB_SLOT"):
                    if amt > 0:
                        foc_src += 1
                        loops["orb"][1] += 1
                elif act_name == "EXHAUST_CARD":
                    loops["exhaust"][0] += 1
                elif act_name == "DISCARD_CARD":
                    loops["discard"][0] += 1
                elif act_name == "CREATE_CARD":
                    loops["creation"][0] += 1
                elif act_name == "CHANNEL_ORB":
                    loops["orb"][0] += 1
                elif act_name == "EVOKE_ORB":
                    loops["orb"][1] += 1
                elif act_name == "GAIN_STARS":
                    loops["star"][0] += 1
                elif act_name == "SPEND_STARS":
                    loops["star"][1] += 1
                elif act_name == "SUMMON_OSTY":
                    loops["osty"][0] += 1
                    has_blk_eff = True
                elif act_name == "GAIN_ARROWS":
                    loops["arrow"][0] += 1
                elif act_name in ("SHOOT_ARROW", "APPLY_IMPALED"):
                    loops["arrow"][1] += 1
                elif act_name == "ACTIVATE_MELODY":
                    loops["melody"][0] += 1

        if has_blk_eff:
            blk_cnt += 1

    # Incorporate relic causal triggers into synergy loops when mechanism table is loaded
    if isinstance(mech_table, dict) and mech_table.get("relics"):
        relic_map = mech_table["relics"]
        for r in relic_list:
            rid = _norm_id(r.get("id") if isinstance(r, dict) else r)
            rentry = relic_map.get(rid)
            if not isinstance(rentry, dict):
                continue
            for mech in (rentry.get("mechanisms") or []):
                trig = str(mech.get("trigger") or "")
                if trig == "ON_EXHAUST":
                    loops["exhaust"][1] += 1
                elif trig == "ON_DISCARD":
                    loops["discard"][1] += 1
                elif trig == "ON_POISON_APPLY":
                    loops["poison"][1] += 1
                elif trig == "ON_CARD_CREATED":
                    loops["creation"][1] += 1
                elif trig in ("ON_ORB_CHANNEL", "ON_ORB_EVOKE"):
                    loops["orb"][1] += 1
                elif trig in ("ON_STAR_CHANGE", "ON_FORGE"):
                    loops["star"][1] += 1
                elif trig == "ON_OSTY_CHANGE":
                    loops["osty"][1] += 1
                elif trig in ("ON_ARROW_SHOT", "ON_IMPALED_TRIGGER"):
                    loops["arrow"][1] += 1
                elif trig == "ON_MELODY_SWITCH":
                    loops["melody"][1] += 1

    safe_max_hp = max(1, int(max_hp or 1))
    hp_pct = round(max(0.0, float(hp or 0)) / safe_max_hp, 4)
    avg_cost = round(sum(num_costs) / len(num_costs), 3) if num_costs else 1.0
    avg_aoe = round(total_aoe_dmg / n, 3)
    avg_blk = round(total_blk / n, 3)

    enc_flags = _extract_encounter_flags(encounter_profile, room_type=room_type)
    zero_cost_ratio = cost_0 / n

    feats: Dict[str, float] = {
        "act": float(act),
        "floor": float(floor),
        "ascension": float(ascension),
        "hp": float(hp),
        "max_hp": float(safe_max_hp),
        "hp_pct": hp_pct,
        "gold": float(gold),
        "potion_count": float(len(potion_list)),
        "max_potion_slots": float(max_potion_slots),
        "usable_combat_potions": float(usable_pots),
        "relic_count": float(len(relic_list)),
        "deck_size": float(len(cards)),
        "starter_strike_ratio": round(starter_strikes / n, 4),
        "starter_defend_ratio": round(starter_defends / n, 4),
        "curse_status_count": float(curse_status),
        "curse_status_ratio": round(curse_status / n, 4),
        "upgraded_ratio": round(upgraded_cnt / n, 4),
        "enchanted_count": float(enchanted_cnt),
        "cost_0_cnt": float(cost_0),
        "cost_1_cnt": float(cost_1),
        "cost_2_cnt": float(cost_2),
        "cost_3plus_cnt": float(cost_3p),
        "cost_x_cnt": float(cost_x),
        "avg_cost": avg_cost,
        "attack_ratio": round(atk_cnt / n, 4),
        "block_ratio": round(blk_cnt / n, 4),
        "power_ratio": round(pow_cnt / n, 4),
        "skill_ratio": round(skl_cnt / n, 4),
        "avg_dmg_per_card": round(total_dmg / n, 3),
        "avg_aoe_dmg_per_card": avg_aoe,
        "avg_blk_per_card": avg_blk,
        "draw_density": round(draw_sum / n, 4),
        "energy_gen_density": round(energy_sum / n, 4),
        "weak_density": round(weak_sum / n, 4),
        "vuln_density": round(vuln_sum / n, 4),
        "poison_density": round(poison_sum / n, 4),
        "doom_density": round(doom_sum / n, 4),
        "strength_sources": float(str_src),
        "dexterity_sources": float(dex_src),
        "focus_sources": float(foc_src),
        "exhaust_card_ratio": round(exhaust_cnt / n, 4),
        "ethereal_count": float(ethereal_cnt),
        "innate_count": float(innate_cnt),
        "retain_count": float(retain_cnt),
        "sly_count": float(sly_cnt),
        "replay_total": float(replay_total),
    }

    for lname, (prod, cons) in loops.items():
        feats[f"loop_{lname}_prod"] = float(prod)
        feats[f"loop_{lname}_cons"] = float(cons)
        feats[f"loop_{lname}_synergy"] = float(min(prod, cons))

    feats.update(enc_flags)
    feats["deck_aoe_x_need_aoe"] = round(avg_aoe * enc_flags["enc_need_aoe"], 4)
    feats["deck_spam_x_anti_spam"] = round((zero_cost_ratio + draw_sum / n) * enc_flags["enc_anti_spam"], 4)
    feats["deck_size_x_pollution"] = round(float(len(cards)) * enc_flags["enc_status_pollution"], 4)
    feats["deck_blk_x_multi_hit"] = round(avg_blk * enc_flags["enc_multi_hit"], 4)
    return feats


def feature_dict_to_vector(feat_dict: Dict[str, float]) -> List[float]:
    return [float(feat_dict.get(name, 0.0)) for name in FEATURE_NAMES]

"""
Pure-Python Zero-Dependency Combat Leaf-Node Value Model V_theta(s) (Refine 1B).

Loads an offline-trained LightGBM flat-array JSON tree bundle
(`sts2_auto/data/combat_value_<build_id>_<char>.json`) and re-ranks the top
surviving non-lethal end-of-turn leaf candidates at the end of single-turn
Beam Search in `combat_engine.beam_search_best_turn_action`.

Core Bellman decomposition (zero train/serve skew, zero future-intent peek):
- Training records every combat turn start `s(t)` (ONLY features observable at
  end of Turn `t-1`: post-turn HP, surviving enemies/HP/Poison/Strength/Weak/
  Vuln/Sandpit/Plow/Slippery, persistent player powers, deck strength summary,
  act/floor/ascension/room_type) paired with exact labels:
    `rem_hp_loss = max(0, hp_turn_start - hp_combat_end)`
    `died        = 1 if combat_died else 0`
- At inference time, each non-lethal end-of-turn Beam Search leaf `A` on Turn `t`
  is projected to its exact Turn `t+1` start feature vector `s_next(A)`, deduplicated
  across pure multi-enemy target-split equivalents (retaining the highest deterministic
  heuristic `h_sc` leaf per strategic equivalence class so `max_enemy_hp` confounding
  never overrides multi-enemy focus-fire heuristics), gated to multi-turn horizons
  (Boss, Elite, or total enemy HP >= `horizon_min_hp`), and scored by:
    `bellman_cost(A) = unblk_weight * unblk(A) + V_loss(s_next(A)) + death_weight * P_die(s_next(A))`
  (with `unblk_weight=0.0` by default since `h_sc` already prices Turn-`t` unblocked damage).
- Anti-cheat & safety invariants:
  - Guaranteed 1-turn lethal sequences NEVER enter leaf re-ranking (always execute lethal).
  - Suicidal / Gambit / Sandpit=1 lethal leaves (`_score <= -50000` or `_unblk >= hp`)
    are strictly excluded from re-ranking.
  - Bounded centered frontier adjustment (`clamp(blend_weight * (median - cost), -120, +120)`)
    ensures smooth synergy with deterministic combat heuristics while enabling true
    cross-turn tradeoffs (e.g. taking chip HP now to play Footwork / Noxious Fumes /
    After Image when it reduces total combat HP loss).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..config import PROJECT_DIR
from . import feature_encoder as fe
from .risk_gate import CompiledTreeEnsemble

DATA_DIR = os.path.join(PROJECT_DIR, "sts2_auto", "data")

DEFAULT_BLEND_WEIGHT = 4.0
DEFAULT_DEATH_WEIGHT = 35.0
DEFAULT_UNBLK_WEIGHT = 0.0
DEFAULT_HORIZON_MIN_HP = 90.0
DEFAULT_ROOM_SCOPE = "all"
DEFAULT_MAX_ADJUSTMENT = 120.0
DEFAULT_MAX_LEAVES = 16

_CV_BUNDLE_CACHE: Dict[str, Optional["CombatValueModel"]] = {}

# Strictly ordered, zero-leakage post-turn / start-of-next-turn combat features (67 dims)
COMBAT_VALUE_FEATURE_NAMES: Tuple[str, ...] = (
    # 1. Context (8)
    "act",
    "floor",
    "ascension",
    "round_num",
    "room_is_monster",
    "room_is_elite",
    "room_is_boss",
    "potions_count",
    # 2. Player Survival & Next-Turn Tempo & Class Resources (12)
    "hp_current",
    "hp_max",
    "hp_ratio",
    "next_turn_block",
    "next_turn_energy_bonus",
    "next_turn_draw_bonus",
    "player_debuff_stacks",
    "player_stars",
    "orb_count",
    "orb_frost_count",
    "orb_dark_max_evoke",
    "osty_hp",
    # 3. Persistent Player Combat Powers (16)
    "pw_strength",
    "pw_dexterity",
    "pw_focus",
    "pw_thorns",
    "pw_plating",
    "pw_after_image",
    "pw_noxious_fumes",
    "pw_envenom",
    "pw_accuracy",
    "pw_infinite_blades",
    "pw_well_laid_plans",
    "pw_tools_of_trade",
    "pw_accelerant",
    "pw_blur",
    "pw_intangible",
    "pw_other_buff_count",
    # 4. Enemy Board State Post-Turn (19)
    "enemies_alive",
    "non_minions_alive",
    "minions_alive",
    "total_enemy_hp",
    "max_enemy_hp",
    "min_enemy_hp",
    "total_enemy_block",
    "enemy_hp_ratio",
    "total_enemy_poison",
    "max_enemy_poison",
    "poison_kill_turns_est",
    "total_enemy_doom",
    "max_enemy_strength",
    "sum_enemy_strength",
    "enemies_weak_count",
    "enemies_vuln_count",
    "max_enemy_slippery",
    "min_enemy_sandpit",
    "enemy_plow_active",
    # 5. Encounter Archetype & Deck Summary (12)
    "enc_is_multi_enemy",
    "enc_is_scaling_boss",
    "enc_is_aoe_check",
    "enc_is_burst_race",
    "enc_is_status_heavy",
    "deck_size",
    "deck_upgraded_ratio",
    "deck_attack_ratio",
    "deck_skill_ratio",
    "deck_power_count",
    "deck_poison_cards",
    "deck_block_cards",
)

_DEBUFF_POWER_IDS = frozenset({
    "WEAK",
    "FRAIL",
    "VULNERABLE",
    "MIND_ROT",
    "SLOTH",
    "WASTE_AWAY",
    "DISINTEGRATION",
    "CONSTRICT",
    "NO_DRAW",
    "NO_BLOCK",
    "NO_ENERGY_GAIN",
    "HEX",
    "TENDER",
    "SHRINK",
    "RINGING",
    "TANGLED",
    "SURROUNDED",
    "DOOM",
    "ENNUI",
    "CONFUSED",
    "CHAINS_OF_BINDING",
})

_TRACKED_BUFF_IDS = frozenset({
    "STRENGTH",
    "DEXTERITY",
    "FOCUS",
    "THORNS",
    "PLATING",
    "AFTERIMAGE",
    "NOXIOUS_FUMES",
    "ENVENOM",
    "ACCURACY",
    "INFINITE_BLADES",
    "WELL_LAID_PLANS",
    "TOOLS_OF_THE_TRADE",
    "ACCELERANT",
    "BLUR",
    "INTANGIBLE",
    "BLOCK_NEXT_TURN",
    "ENERGY_NEXT_TURN",
    "STAR_NEXT_TURN",
    "SUMMON_NEXT_TURN",
    "DRAW_CARDS_NEXT_TURN",
    "CLARITY",
    "ANTICIPATE",
    "VIGOR",
})


def compute_combat_value_schema_hash() -> str:
    payload = "|".join(COMBAT_VALUE_FEATURE_NAMES).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _norm_pid(raw: Any) -> str:
    s = str(raw or "").upper().strip()
    if s.startswith("POWER."):
        s = s[6:]
    if s.endswith("_POWER"):
        s = s[:-6]
    s = re.sub(r"[^A-Z0-9]+", "_", s).strip("_")
    return s


def summarize_deck_for_combat_value(deck: Sequence[Dict[str, Any]]) -> Dict[str, float]:
    """Computes a lightweight 7-field deck summary for combat value estimation."""
    cards = [c for c in (deck or []) if isinstance(c, dict)]
    n = len(cards)
    if n == 0:
        return {
            "deck_size": 0.0,
            "deck_upgraded_ratio": 0.0,
            "deck_attack_ratio": 0.0,
            "deck_skill_ratio": 0.0,
            "deck_power_count": 0.0,
            "deck_poison_cards": 0.0,
            "deck_block_cards": 0.0,
        }
    upg = 0
    atks = 0
    skls = 0
    pwrs = 0
    poi = 0
    blk = 0
    for c in cards:
        if c.get("upgraded") or c.get("is_upgraded") or "+" in str(c.get("name") or ""):
            upg += 1
        ct = str(c.get("type") or "").lower()
        if ct == "attack":
            atks += 1
        elif ct == "skill":
            skls += 1
        elif ct == "power":
            pwrs += 1
        cid_l = str(c.get("id") or "").lower()
        desc_l = str(c.get("description") or "").lower()
        if "poison" in cid_l or "poison" in desc_l or cid_l in ("noxious_fumes", "bouncing_flask", "deadly_poison", "envenom", "bubble_bubble", "accelerant", "snakebite", "haze"):
            poi += 1
        if "block" in desc_l or "defend" in cid_l or cid_l in ("survivor", "backflip", "leg_sweep", "dash", "blur", "deflect", "dodge_and_roll", "footwork", "afterimage", "untouchable", "cloak_and_dagger", "piercing_wail"):
            blk += 1
    inv = 1.0 / float(n)
    return {
        "deck_size": float(n),
        "deck_upgraded_ratio": round(upg * inv, 4),
        "deck_attack_ratio": round(atks * inv, 4),
        "deck_skill_ratio": round(skls * inv, 4),
        "deck_power_count": float(pwrs),
        "deck_poison_cards": float(poi),
        "deck_block_cards": float(blk),
    }


def _estimate_poison_kill_turns(max_hp: float, poison: float) -> float:
    """Estimates turns for current Poison stacks to kill max-HP enemy (capped at 20.0)."""
    if max_hp <= 0.0:
        return 0.0
    if poison <= 0.5:
        return 20.0
    rem = float(max_hp)
    p = float(poison)
    t = 0
    while rem > 0.0 and p > 0.0 and t < 20:
        rem -= p
        p -= 1.0
        t += 1
    return float(t) if rem <= 0.0 else 20.0


def encode_turn_state_features(
    *,
    act: int = 1,
    floor: int = 1,
    ascension: int = 10,
    round_num: int = 1,
    room_type: str = "monster",
    encounter_id: str = "",
    hp: int = 70,
    max_hp: int = 70,
    potions_count: int = 0,
    player_powers: Optional[Dict[str, float]] = None,
    next_turn_block: float = 0.0,
    next_turn_energy_bonus: float = 0.0,
    next_turn_draw_bonus: float = 0.0,
    player_stars: float = 0.0,
    orb_count: float = 0.0,
    orb_frost_count: float = 0.0,
    orb_dark_max_evoke: float = 0.0,
    osty_hp: float = 0.0,
    enemies: Optional[Sequence[Dict[str, Any]]] = None,
    deck_summary: Optional[Dict[str, float]] = None,
    deck: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, float]:
    """
    Canonical zero-leakage encoder for Turn-Start / Projected-Next-Turn combat states.
    Identical schema used during both offline training and live Beam Search leaf re-ranking.
    """
    rt_l = str(room_type or "monster").lower()
    is_boss = 1.0 if "boss" in rt_l else 0.0
    is_elite = 1.0 if ("elite" in rt_l and not is_boss) else 0.0
    is_mon = 1.0 if (not is_boss and not is_elite) else 0.0

    mhp = max(1, int(max_hp or 70))
    chp = max(0, min(mhp, int(hp or 0)))

    # Normalize player powers dict
    pmap: Dict[str, float] = {}
    if isinstance(player_powers, dict):
        for k, v in player_powers.items():
            nk = _norm_pid(k)
            if nk:
                pmap[nk] = pmap.get(nk, 0.0) + float(v or 0.0)

    debuff_stacks = sum(max(0.0, pmap.get(dk, 0.0)) for dk in _DEBUFF_POWER_IDS)
    other_buffs = 0.0
    for pk, pv in pmap.items():
        if pk not in _DEBUFF_POWER_IDS and pk not in _TRACKED_BUFF_IDS and pv > 0:
            other_buffs += 1.0

    pw_str = pmap.get("STRENGTH", 0.0)
    pw_dex = pmap.get("DEXTERITY", 0.0)
    pw_foc = pmap.get("FOCUS", 0.0)
    pw_th = pmap.get("THORNS", 0.0)
    pw_plt = pmap.get("PLATING", 0.0)
    pw_ai = pmap.get("AFTERIMAGE", 0.0)
    pw_nf = pmap.get("NOXIOUS_FUMES", 0.0)
    pw_env = pmap.get("ENVENOM", 0.0)
    pw_acc = pmap.get("ACCURACY", 0.0)
    pw_ib = pmap.get("INFINITE_BLADES", 0.0)
    pw_wlp = pmap.get("WELL_LAID_PLANS", 0.0)
    pw_tot = pmap.get("TOOLS_OF_THE_TRADE", 0.0)
    pw_accel = pmap.get("ACCELERANT", 0.0)
    pw_blur = pmap.get("BLUR", 0.0)
    pw_intan = pmap.get("INTANGIBLE", 0.0)

    nt_blk = float(next_turn_block or 0.0) + pmap.get("BLOCK_NEXT_TURN", 0.0)
    nt_ene = float(next_turn_energy_bonus or 0.0) + pmap.get("ENERGY_NEXT_TURN", 0.0)
    nt_drw = (
        float(next_turn_draw_bonus or 0.0)
        + pmap.get("DRAW_CARDS_NEXT_TURN", 0.0)
        + min(1.0, max(0.0, pmap.get("CLARITY", 0.0)))
    )

    # Enemy board summary
    alive = [e for e in (enemies or []) if isinstance(e, dict) and int(e.get("hp") or 0) > 0 and not e.get("is_dead")]
    en_alive = len(alive)
    non_minions = 0
    minions = 0
    tot_ehp = 0.0
    tot_emax = 0.0
    max_ehp = 0.0
    min_ehp = 0.0
    tot_eblk = 0.0
    tot_poi = 0.0
    max_poi = 0.0
    tot_doom = 0.0
    max_estr = 0.0
    sum_estr = 0.0
    wk_cnt = 0
    vl_cnt = 0
    max_slip = 0.0
    min_sandpit = 0.0
    plow_active = 0.0
    poi_kill_max_t = 0.0

    if alive:
        min_ehp = float(min(int(e.get("hp") or 0) for e in alive))
        sandpits: List[float] = []
        for e in alive:
            ehp = float(max(0, int(e.get("hp") or 0)))
            emax = float(max(int(e.get("max_hp") or ehp), int(ehp), 1))
            eblk = float(max(0, int(e.get("block") or 0)))
            is_m = bool(e.get("is_minion"))
            if not is_m:
                non_minions += 1
            else:
                minions += 1
            tot_ehp += ehp
            tot_emax += emax
            if ehp > max_ehp:
                max_ehp = ehp
            tot_eblk += eblk

            epoi = float(max(0, int(e.get("poison") or 0)))
            edoom = float(max(0, int(e.get("doom") or 0)))
            estr = float(int(e.get("strength") or 0))
            ewk = int(e.get("weak") or 0)
            evl = int(e.get("vuln") or 0)
            eslip = float(max(0, int(e.get("slippery") or 0)))
            esp = float(max(0, int(e.get("sandpit") or 0)))
            eplow = int(e.get("plow_threshold") or 0)

            tot_poi += epoi
            tot_doom += edoom
            if epoi > max_poi:
                max_poi = epoi
            if estr > max_estr:
                max_estr = estr
            sum_estr += max(0.0, estr)
            if ewk > 0:
                wk_cnt += 1
            if evl > 0:
                vl_cnt += 1
            if eslip > max_slip:
                max_slip = eslip
            if esp > 0:
                sandpits.append(esp)
            if eplow > 0 and ehp > eplow:
                plow_active = 1.0
            if not is_m:
                kt = _estimate_poison_kill_turns(ehp, epoi)
                if kt > poi_kill_max_t:
                    poi_kill_max_t = kt
        if sandpits:
            min_sandpit = min(sandpits)
        if non_minions == 0:
            poi_kill_max_t = _estimate_poison_kill_turns(max_ehp, max_poi)

    ehp_ratio = (tot_ehp / max(1.0, tot_emax)) if tot_emax > 0 else 0.0

    # Encounter archetype flags (reuses feature_encoder's zero-cheat encounter profile)
    enc_flags = fe._extract_encounter_flags(
        {"encounter_id": encounter_id, "room_type": rt_l, "enemies": alive},
        room_type=rt_l,
    )
    enc_multi = 1.0 if en_alive >= 2 else float(enc_flags.get("enc_need_aoe", 0.0))

    dsum = deck_summary if isinstance(deck_summary, dict) else summarize_deck_for_combat_value(deck or ())

    return {
        "act": float(int(act or 1)),
        "floor": float(int(floor or 1)),
        "ascension": float(int(ascension if ascension is not None else 10)),
        "round_num": float(max(1, int(round_num or 1))),
        "room_is_monster": is_mon,
        "room_is_elite": is_elite,
        "room_is_boss": is_boss,
        "potions_count": float(max(0, int(potions_count or 0))),
        "hp_current": float(chp),
        "hp_max": float(mhp),
        "hp_ratio": round(chp / float(mhp), 4),
        "next_turn_block": float(max(0.0, nt_blk)),
        "next_turn_energy_bonus": float(max(0.0, nt_ene)),
        "next_turn_draw_bonus": float(max(0.0, nt_drw)),
        "player_debuff_stacks": float(debuff_stacks),
        "player_stars": float(max(0.0, player_stars or 0.0)),
        "orb_count": float(max(0.0, orb_count or 0.0)),
        "orb_frost_count": float(max(0.0, orb_frost_count or 0.0)),
        "orb_dark_max_evoke": float(max(0.0, orb_dark_max_evoke or 0.0)),
        "osty_hp": float(max(0.0, osty_hp or 0.0)),
        "pw_strength": float(pw_str),
        "pw_dexterity": float(pw_dex),
        "pw_focus": float(pw_foc),
        "pw_thorns": float(pw_th),
        "pw_plating": float(pw_plt),
        "pw_after_image": float(pw_ai),
        "pw_noxious_fumes": float(pw_nf),
        "pw_envenom": float(pw_env),
        "pw_accuracy": float(pw_acc),
        "pw_infinite_blades": float(pw_ib),
        "pw_well_laid_plans": float(pw_wlp),
        "pw_tools_of_trade": float(pw_tot),
        "pw_accelerant": float(pw_accel),
        "pw_blur": float(pw_blur),
        "pw_intangible": float(pw_intan),
        "pw_other_buff_count": float(other_buffs),
        "enemies_alive": float(en_alive),
        "non_minions_alive": float(non_minions),
        "minions_alive": float(minions),
        "total_enemy_hp": float(tot_ehp),
        "max_enemy_hp": float(max_ehp),
        "min_enemy_hp": float(min_ehp),
        "total_enemy_block": float(tot_eblk),
        "enemy_hp_ratio": round(ehp_ratio, 4),
        "total_enemy_poison": float(tot_poi),
        "max_enemy_poison": float(max_poi),
        "poison_kill_turns_est": float(poi_kill_max_t),
        "total_enemy_doom": float(tot_doom),
        "max_enemy_strength": float(max_estr),
        "sum_enemy_strength": float(sum_estr),
        "enemies_weak_count": float(wk_cnt),
        "enemies_vuln_count": float(vl_cnt),
        "max_enemy_slippery": float(max_slip),
        "min_enemy_sandpit": float(min_sandpit),
        "enemy_plow_active": float(plow_active),
        "enc_is_multi_enemy": float(enc_multi),
        "enc_is_scaling_boss": float(enc_flags.get("enc_need_scaling", 0.0)),
        "enc_is_aoe_check": float(enc_flags.get("enc_need_aoe", 0.0)),
        "enc_is_burst_race": float(enc_flags.get("enc_need_burst", 0.0)),
        "enc_is_status_heavy": float(enc_flags.get("enc_status_pollution", 0.0)),
        "deck_size": float(dsum.get("deck_size", 0.0)),
        "deck_upgraded_ratio": float(dsum.get("deck_upgraded_ratio", 0.0)),
        "deck_attack_ratio": float(dsum.get("deck_attack_ratio", 0.0)),
        "deck_skill_ratio": float(dsum.get("deck_skill_ratio", 0.0)),
        "deck_power_count": float(dsum.get("deck_power_count", 0.0)),
        "deck_poison_cards": float(dsum.get("deck_poison_cards", 0.0)),
        "deck_block_cards": float(dsum.get("deck_block_cards", 0.0)),
    }


def turn_features_to_vector(fdict: Dict[str, float]) -> List[float]:
    return [float(fdict.get(k, 0.0)) for k in COMBAT_VALUE_FEATURE_NAMES]


def extract_turn_snapshot_from_adapted_state(
    adapted_state: Dict[str, Any],
    *,
    deck_summary: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """
    Extracts a compact raw start-of-turn snapshot from an adapted `sts2_auto` combat state
    (for offline telemetry emission in `headless_sampler.py`). Contains ONLY Turn-start
    observable state (NO hand, NO enemy intents).
    """
    run = adapted_state.get("run") or {}
    player = adapted_state.get("player") or {}
    battle = adapted_state.get("battle") or {}

    pmap: Dict[str, float] = {}
    for st in (player.get("status") or player.get("statuses") or player.get("powers") or []):
        if isinstance(st, dict):
            nk = _norm_pid(st.get("id") or st.get("name"))
            if nk:
                pmap[nk] = pmap.get(nk, 0.0) + float(st.get("amount") or 0.0)

    enemies_out: List[Dict[str, Any]] = []
    for e in (battle.get("enemies") or []):
        if not isinstance(e, dict) or e.get("is_dead") or int(e.get("hp") or 0) <= 0:
            continue
        emap: Dict[str, int] = {}
        is_m = False
        for st in (e.get("status") or e.get("statuses") or e.get("powers") or []):
            if isinstance(st, dict):
                nk = _norm_pid(st.get("id") or st.get("name"))
                if nk:
                    emap[nk] = emap.get(nk, 0) + int(st.get("amount") or 0)
                if nk in ("MINION", "ILLUSION", "SUMMON"):
                    is_m = True
        enemies_out.append({
            "id": str(e.get("id") or ""),
            "hp": int(e.get("hp") or 0),
            "max_hp": max(1, int(e.get("max_hp") or e.get("hp") or 1)),
            "block": int(e.get("block") or 0),
            "is_minion": is_m,
            "poison": emap.get("POISON", 0),
            "doom": emap.get("DOOM", 0),
            "strength": emap.get("STRENGTH", 0),
            "weak": emap.get("WEAK", 0),
            "vuln": emap.get("VULNERABLE", 0),
            "slippery": emap.get("SLIPPERY", 0),
            "sandpit": emap.get("SANDPIT", 0),
            "plow_threshold": emap.get("PLOW", 0),
        })

    dsum = deck_summary if isinstance(deck_summary, dict) else summarize_deck_for_combat_value(player.get("deck") or ())

    # Character-native STS2 resources (Regent Stars, Defect Orbs, Necrobinder Osty)
    orbs_raw = player.get("orbs") or []
    orb_cnt = 0
    orb_frost = 0
    orb_dark_max = 0
    for o in orbs_raw:
        if not isinstance(o, dict):
            continue
        oid = str(o.get("id") or o.get("type") or o.get("name") or "").lower()
        if not oid:
            continue
        orb_cnt += 1
        if "frost" in oid:
            orb_frost += 1
        elif "dark" in oid:
            ev_v = int(o.get("evoke_val") if o.get("evoke_val") is not None else (o.get("evoke") or o.get("amount") or 0))
            if ev_v > orb_dark_max:
                orb_dark_max = ev_v

    osty_hp_val = 0
    for pet in (player.get("pets") or []):
        if isinstance(pet, dict) and "osty" in str(pet.get("id") or pet.get("name") or "").lower() and pet.get("alive"):
            osty_hp_val = max(0, int(pet.get("hp") or 0) + int(pet.get("block") or 0))
            break
    if osty_hp_val == 0 and player.get("osty_hp"):
        osty_hp_val = max(0, int(player.get("osty_hp") or 0))

    return {
        "act": int(run.get("act") or 1),
        "floor": int(run.get("floor") or 1),
        "ascension": int(run.get("ascension") if run.get("ascension") is not None else 10),
        "round_num": max(1, int(battle.get("round") or 1)),
        "room_type": str(battle.get("room_type") or adapted_state.get("state_type") or "monster").lower(),
        "encounter_id": str(battle.get("encounter_id") or ""),
        "hp": int(player.get("hp") or 0),
        "max_hp": max(1, int(player.get("max_hp") or 70)),
        "potions_count": len(player.get("potions") or []),
        "player_powers": pmap,
        "next_turn_block": float(player.get("block") or 0.0),
        "next_turn_energy_bonus": max(0.0, float(player.get("energy") or 0.0) - float(player.get("max_energy") or 3.0)),
        "next_turn_draw_bonus": 0.0,
        "player_stars": float(max(0, int(player.get("stars") or 0))),
        "orb_count": float(orb_cnt),
        "orb_frost_count": float(orb_frost),
        "orb_dark_max_evoke": float(orb_dark_max),
        "osty_hp": float(osty_hp_val),
        "enemies": enemies_out,
        "deck_summary": dsum,
    }


def _apply_played_card_persistent_effects(
    plan_steps: Sequence[Dict[str, Any]],
    pmap: Dict[str, float],
    sim_block: float,
    sim_unblk: float,
    player_dex: float,
) -> Tuple[float, float]:
    """
    Updates persistent player powers (`pmap`) and returns `(next_turn_block_add, next_turn_draw_add)`
    for cards played in a Beam Search leaf (excluding Str/Dex/Focus/AfterImage/Plating/Energized
    which Beam Search already accumulated into `sim`).
    """
    nt_blk_add = 0.0
    nt_drw_add = 0.0
    has_blur_this_turn = pmap.get("BLUR", 0.0) > 0
    for step in (plan_steps or ()):
        if not isinstance(step, dict) or step.get("action") != "play_card":
            continue
        cid = str(step.get("card_id") or "").upper().strip()
        is_upg = bool(step.get("upgraded"))
        if cid == "NOXIOUS_FUMES":
            pmap["NOXIOUS_FUMES"] = pmap.get("NOXIOUS_FUMES", 0.0) + (3.0 if is_upg else 2.0)
        elif cid == "ENVENOM":
            pmap["ENVENOM"] = pmap.get("ENVENOM", 0.0) + 1.0
        elif cid == "WELL_LAID_PLANS":
            pmap["WELL_LAID_PLANS"] = pmap.get("WELL_LAID_PLANS", 0.0) + (2.0 if is_upg else 1.0)
        elif cid == "INFINITE_BLADES":
            pmap["INFINITE_BLADES"] = pmap.get("INFINITE_BLADES", 0.0) + 1.0
        elif cid == "TOOLS_OF_THE_TRADE":
            pmap["TOOLS_OF_THE_TRADE"] = pmap.get("TOOLS_OF_THE_TRADE", 0.0) + 1.0
        elif cid == "ACCURACY":
            pmap["ACCURACY"] = pmap.get("ACCURACY", 0.0) + (6.0 if is_upg else 4.0)
        elif cid == "ACCELERANT":
            pmap["ACCELERANT"] = pmap.get("ACCELERANT", 0.0) + (2.0 if is_upg else 1.0)
        elif cid == "WRAITH_FORM":
            pmap["INTANGIBLE"] = pmap.get("INTANGIBLE", 0.0) + (3.0 if is_upg else 2.0)
        elif cid == "CALTROPS":
            pmap["THORNS"] = pmap.get("THORNS", 0.0) + (5.0 if is_upg else 3.0)
        elif cid == "ABRASIVE":
            pmap["THORNS"] = pmap.get("THORNS", 0.0) + (6.0 if is_upg else 4.0)
        elif cid == "BLUR":
            pmap["BLUR"] = pmap.get("BLUR", 0.0) + 1.0
            has_blur_this_turn = True
        elif cid == "DODGE_AND_ROLL":
            nt_blk_add += max(0.0, (6.0 if is_upg else 4.0) + player_dex)
        elif cid == "PREDATOR":
            nt_drw_add += 2.0
        elif cid in (
            # Silent STS2 Powers
            "MASTER_PLANNER", "SERPENT_FORM", "SPEEDSTER", "TRACKING", "PHANTOM_BLADES", "FAN_OF_KNIVES",
            # Ironclad STS2 Powers
            "AGGRESSION", "BARRICADE", "CORRUPTION", "CRIMSON_MANTLE", "CRUELTY", "DARK_EMBRACE",
            "DEMON_FORM", "FEEL_NO_PAIN", "HELLRAISER", "INFERNO", "JUGGERNAUT", "JUGGLING",
            "PYRE", "RUPTURE", "STAMPEDE", "UNMOVABLE", "VICIOUS",
            # Defect STS2 Powers
            "BUFFER", "CAPACITOR", "CONSUMING_SHADOW", "COOLANT", "CREATIVE_AI", "ECHO_FORM",
            "FERAL", "HAILSTORM", "ITERATION", "LOOP", "MACHINE_LEARNING", "SMOKESTACK",
            "SPINNER", "STORM", "SUBROUTINE", "THUNDER", "TRASH_TO_TREASURE",
            # Regent STS2 Powers
            "ARSENAL", "BLACK_HOLE", "CHILD_OF_THE_STARS", "FURNACE", "GENESIS", "MONARCHS_GAZE",
            "ORBIT", "PALE_BLUE_DOT", "PARRY", "PILLAR_OF_CREATION", "SEEKING_EDGE",
            "SPECTRUM_SHIFT", "SWORD_SAGE", "THE_SEALED_THRONE", "TYRANNY", "VOID_FORM",
            # Necrobinder STS2 Powers
            "CALCIFY", "COUNTDOWN", "DANSE_MACABRE", "DEMESNE", "DEVOUR_LIFE", "HAUNT",
            "LETHALITY", "NECRO_MASTERY", "NEUROSURGE", "PAGESTORM", "REAPER_FORM",
            "SENTRY_MODE", "SHROUD", "SLEIGHT_OF_FLESH", "SPIRIT_OF_ASH",
        ):
            pmap[cid] = pmap.get(cid, 0.0) + 1.0
    if (has_blur_this_turn or pmap.get("BARRICADE", 0.0) > 0) and sim_unblk <= 0.0 and sim_block > 0.0:
        # Remaining unused block carries into next turn via Blur or Barricade
        nt_blk_add += max(0.0, sim_block)
    return nt_blk_add, nt_drw_add


def project_sim_leaf_to_turn_features(
    sim: Dict[str, Any],
    *,
    state: Dict[str, Any],
    player: Dict[str, Any],
    round_num: int,
    accel_amt: int = 0,
    deck_summary: Optional[Dict[str, float]] = None,
    pre_attack_hp_loss_fn: Optional[Any] = None,
) -> Dict[str, float]:
    """
    Projects an end-of-Turn-t Beam Search leaf `sim` into its exact start-of-Turn-(t+1)
    feature dictionary for `CombatValueModel.predict_from_features`.
    """
    run = state.get("run") or {}
    battle = state.get("battle") or {}
    act = int(run.get("act") or state.get("act") or 1)
    floor = int(run.get("floor") or state.get("floor") or 1)
    raw_asc = run.get("ascension")
    asc = int(raw_asc) if raw_asc is not None else 10
    rt = str(battle.get("room_type") or state.get("state_type") or "monster").lower()
    enc_id = str(battle.get("encounter_id") or "")

    hp_now = int(player.get("hp") or 50)
    max_hp = max(1, int(player.get("max_hp") or 70))
    unblk = max(0, int(sim.get("_unblk") or 0))
    hp_next = max(1, hp_now - unblk)

    # Start from current player powers, decaying 1-turn temp debuffs and adding Beam Search deltas
    pmap: Dict[str, float] = {}
    for st in (player.get("status") or player.get("statuses") or player.get("powers") or []):
        if isinstance(st, dict):
            nk = _norm_pid(st.get("id") or st.get("name"))
            amt = float(st.get("amount") or 0.0)
            if not nk:
                continue
            if nk in ("WEAK", "FRAIL", "VULNERABLE", "RINGING", "NO_BLOCK", "TANGLED", "SHRINK", "CLARITY", "BLUR"):
                amt = max(0.0, amt - 1.0)
            elif nk == "ANTICIPATE":
                continue  # Anticipate Dexterity expires at end of turn
            if amt != 0.0:
                pmap[nk] = pmap.get(nk, 0.0) + amt

    # Subtract transient Anticipate Dexterity if it was already baked into player's DEXTERITY
    antic_amt = 0.0
    for st in (player.get("status") or player.get("statuses") or player.get("powers") or []):
        if isinstance(st, dict) and _norm_pid(st.get("id") or st.get("name")) == "ANTICIPATE":
            antic_amt += float(st.get("amount") or 0.0)
    if antic_amt > 0.0:
        pmap["DEXTERITY"] = pmap.get("DEXTERITY", 0.0) - antic_amt

    pmap["STRENGTH"] = pmap.get("STRENGTH", 0.0) + float(sim.get("str") or 0.0)
    pmap["DEXTERITY"] = pmap.get("DEXTERITY", 0.0) + float(sim.get("dex") or 0.0)
    pmap["FOCUS"] = pmap.get("FOCUS", 0.0) + float(sim.get("focus") or 0.0)
    pmap["AFTERIMAGE"] = max(pmap.get("AFTERIMAGE", 0.0), float(sim.get("afterimage") or 0.0))
    pmap["PLATING"] = pmap.get("PLATING", 0.0) + float(sim.get("plating_delta") or 0.0)

    leftover_blk = float(sim["_post_hit_block"]) if "_post_hit_block" in sim else float(sim.get("block") or 0.0)
    nt_blk, nt_drw = _apply_played_card_persistent_effects(
        sim.get("plan_steps") or (),
        pmap,
        sim_block=leftover_blk,
        sim_unblk=float(unblk),
        player_dex=pmap.get("DEXTERITY", 0.0),
    )
    nt_ene = float(sim.get("next_turn_energy") or 0.0)
    # Ice Cream conserves unspent energy into Turn t+1
    has_ice_cream = any(
        "ICE_CREAM" in str(r.get("id") or r.get("name") or "").upper()
        for r in (player.get("relics") or [])
        if isinstance(r, dict)
    )
    if has_ice_cream:
        nt_ene += float(max(0, int(sim.get("energy") or 0)))

    # Project surviving enemies to Turn t+1 start (after Poison tick + Plow wipe + Weak/Vuln/Sandpit decay)
    cur_accel = max(0, int(accel_amt or 0) + int(sim.get("bonus_accel") or 0))
    sp_delta = int(sim.get("sandpit_delta") or 0)
    proj_enemies: List[Dict[str, Any]] = []
    for en in (sim.get("enemies") or ()):
        hp_e = int(en.get("hp") or 0)
        if hp_e <= 0:
            continue
        poi_e = max(0, int(en.get("poison") or 0))
        doom_e = max(0, int(en.get("doom") or 0))
        # Simulate Poison ticks (and Orb / Bomb / Calendar EOT AoE when provided by Beam Search)
        if callable(pre_attack_hp_loss_fn):
            try:
                pre_loss = max(0, int(pre_attack_hp_loss_fn(en, cur_accel, sim_node=sim) or 0))
            except Exception:
                pre_loss = 0
            hp_e -= pre_loss
            ticks = 1 + cur_accel
            poi_e = max(0, poi_e - ticks)
        else:
            ticks = 1 + cur_accel
            is_intan = int(en.get("intangible") or 0) > 0
            for _ in range(ticks):
                if poi_e <= 0 or hp_e <= 0:
                    break
                hp_e -= (1 if is_intan else poi_e)
                poi_e = max(0, poi_e - 1)
        if hp_e <= 0 or doom_e >= hp_e:
            continue
        raw_ref = en.get("raw_ref") or {}
        max_hp_e = max(hp_e, int(raw_ref.get("max_hp") or en.get("init_hp") or hp_e))
        estr_next = 0 if en.get("plow_triggered") else (
            int(en.get("init_strength") or 0) + int(en.get("str_up") or 0)
        )
        esp_cur = int(en.get("sandpit") or 0)
        esp_next = max(1, esp_cur + sp_delta - 1) if esp_cur > 0 else 0
        proj_enemies.append({
            "id": str(en.get("id") or ""),
            "hp": hp_e,
            "max_hp": max_hp_e,
            "block": 0,  # Standard enemy block clears at start of their turn
            "is_minion": bool(en.get("is_minion")),
            "poison": poi_e,
            "doom": max(0, int(en.get("doom") or 0)),
            "strength": estr_next,
            "weak": max(0, int(en.get("weak") or 0) - 1),
            "vuln": max(0, int(en.get("vuln") or 0) - 1),
            "slippery": max(0, int(en.get("slippery") or 0)),
            "sandpit": esp_next,
            "plow_threshold": int(en.get("plow_threshold") or 0),
        })

    # If all non-minions died, remaining fleeing minions abandon combat
    if proj_enemies and all(e["is_minion"] for e in proj_enemies):
        if any(not en.get("is_minion") for en in (sim.get("enemies") or ())):
            proj_enemies = []

    # Project STS2 character resources (Stars, Orbs, Osty HP) to Turn t+1 start
    sim_orbs = sim.get("orbs") or ()
    p_orb_cnt = 0
    p_orb_frost = 0
    p_orb_dark_max = 0
    for o in sim_orbs:
        if not isinstance(o, dict):
            continue
        oid = str(o.get("id") or o.get("type") or o.get("name") or "").lower()
        if not oid:
            continue
        p_orb_cnt += 1
        if "frost" in oid:
            p_orb_frost += 1
        elif "dark" in oid:
            ev_v = int(o.get("evoke_val") if o.get("evoke_val") is not None else (o.get("evoke") or o.get("amount") or 0))
            if ev_v > p_orb_dark_max:
                p_orb_dark_max = ev_v

    p_osty_hp = 0.0
    if sim.get("osty_alive"):
        if "_post_hit_osty_hp" in sim:
            p_osty_hp = float(max(0, int(sim.get("_post_hit_osty_hp") or 0)))
        elif int(sim.get("osty_hp") or 0) > 0:
            p_osty_hp = float(max(0, int(sim.get("osty_hp") or 0)))

    return encode_turn_state_features(
        act=act,
        floor=floor,
        ascension=asc,
        round_num=round_num + 1,
        room_type=rt,
        encounter_id=enc_id,
        hp=hp_next,
        max_hp=max_hp,
        potions_count=len(player.get("potions") or []),
        player_powers=pmap,
        next_turn_block=nt_blk,
        next_turn_energy_bonus=nt_ene,
        next_turn_draw_bonus=nt_drw,
        player_stars=float(max(0, int(sim.get("stars") or 0))),
        orb_count=float(p_orb_cnt),
        orb_frost_count=float(p_orb_frost),
        orb_dark_max_evoke=float(p_orb_dark_max),
        osty_hp=p_osty_hp,
        enemies=proj_enemies,
        deck_summary=deck_summary,
        deck=player.get("deck") or (),
    )


def _strategic_leaf_key(fdict: Dict[str, float], unblk: float) -> Tuple[Any, ...]:
    """
    Target-agnostic strategic equivalence signature for a Beam Search leaf.
    Leaves sharing the exact same immediate unblocked damage, kill counts, total enemy
    HP/block/poison/doom/debuffs, special boss thresholds, next-turn resources, class
    resources (Stars/Orbs/Osty), and player powers differ ONLY in how damage/debuffs were
    distributed across surviving targets. Keeping only the highest deterministic `h_sc`
    leaf per equivalence class prevents spurious `max_enemy_hp` / `min_enemy_hp` tree
    confounding from overriding exact multi-enemy focus-fire heuristics.
    """
    return (
        int(round(unblk)),
        int(round(fdict.get("enemies_alive", 0.0))),
        int(round(fdict.get("non_minions_alive", 0.0))),
        int(round(fdict.get("total_enemy_hp", 0.0))),
        int(round(fdict.get("total_enemy_block", 0.0))),
        int(round(fdict.get("total_enemy_poison", 0.0))),
        int(round(fdict.get("total_enemy_doom", 0.0))),
        int(round(fdict.get("enemies_weak_count", 0.0))),
        int(round(fdict.get("enemies_vuln_count", 0.0))),
        int(round(fdict.get("min_enemy_sandpit", 0.0))),
        int(round(fdict.get("enemy_plow_active", 0.0))),
        int(round(fdict.get("pw_strength", 0.0))),
        int(round(fdict.get("pw_dexterity", 0.0))),
        int(round(fdict.get("pw_focus", 0.0))),
        int(round(fdict.get("pw_thorns", 0.0))),
        int(round(fdict.get("pw_plating", 0.0))),
        int(round(fdict.get("pw_after_image", 0.0))),
        int(round(fdict.get("pw_noxious_fumes", 0.0))),
        int(round(fdict.get("pw_envenom", 0.0))),
        int(round(fdict.get("pw_accuracy", 0.0))),
        int(round(fdict.get("pw_infinite_blades", 0.0))),
        int(round(fdict.get("pw_well_laid_plans", 0.0))),
        int(round(fdict.get("pw_tools_of_trade", 0.0))),
        int(round(fdict.get("pw_accelerant", 0.0))),
        int(round(fdict.get("pw_blur", 0.0))),
        int(round(fdict.get("pw_intangible", 0.0))),
        int(round(fdict.get("pw_other_buff_count", 0.0))),
        int(round(fdict.get("next_turn_block", 0.0))),
        int(round(fdict.get("next_turn_energy_bonus", 0.0))),
        int(round(fdict.get("next_turn_draw_bonus", 0.0))),
        int(round(fdict.get("player_stars", 0.0))),
        int(round(fdict.get("orb_count", 0.0))),
        int(round(fdict.get("orb_frost_count", 0.0))),
        int(round(fdict.get("orb_dark_max_evoke", 0.0))),
        int(round(fdict.get("osty_hp", 0.0))),
    )


class CombatValueModel:
    """Loaded, schema-verified stdlib Combat Leaf-Node Value Model V_theta(s)."""

    def __init__(self, bundle: Dict[str, Any], source_path: str = ""):
        self.source_path = source_path
        self.bundle_version = str(bundle.get("bundle_version") or "1.0.0")
        self.build_id = str(bundle.get("build_id") or "")
        self.character = str(bundle.get("character") or "").upper()
        self.feature_schema_hash = str(bundle.get("feature_schema_hash") or "")
        self.feature_names = list(bundle.get("feature_names") or COMBAT_VALUE_FEATURE_NAMES)
        models = bundle.get("models") or {}
        self.loss_model = CompiledTreeEnsemble(models["rem_hp_loss"])
        self.lethal_model = CompiledTreeEnsemble(models["lethal_prob"]) if "lethal_prob" in models else None

    @classmethod
    def from_file(
        cls,
        bundle_path: str,
        *,
        expected_build_id: Optional[str] = None,
        expected_character: Optional[str] = None,
        allow_build_drift: bool = False,
    ) -> Optional["CombatValueModel"]:
        if not bundle_path or not os.path.isfile(bundle_path):
            return None
        try:
            with open(bundle_path, "r", encoding="utf-8") as fp:
                bundle = json.load(fp)
        except Exception:
            return None
        if not isinstance(bundle, dict) or "models" not in bundle:
            return None
        if str(bundle.get("feature_schema_hash") or "") != compute_combat_value_schema_hash():
            return None
        if expected_character:
            bchar = str(bundle.get("character") or "").upper()
            if bchar and bchar != "ALL" and bchar != str(expected_character).upper():
                return None
        if expected_build_id and not allow_build_drift:
            bbid = str(bundle.get("build_id") or "")
            if bbid and bbid != str(expected_build_id):
                return None
        models = bundle.get("models") or {}
        if "rem_hp_loss" not in models:
            return None
        return cls(bundle, source_path=bundle_path)

    def predict_from_features(self, fdict: Dict[str, float]) -> Dict[str, float]:
        # If no enemies survive into Turn t+1, future combat HP loss & lethal probability are 0!
        if float(fdict.get("enemies_alive", 0.0)) <= 0.0:
            return {"pred_rem_hp_loss": 0.0, "pred_lethal_prob": 0.0}
        vec = turn_features_to_vector(fdict)
        hp_cap = max(1.0, float(fdict.get("hp_current") or 1.0))
        rem_loss = max(0.0, min(hp_cap, float(self.loss_model.predict(vec))))
        let_p = float(self.lethal_model.predict(vec)) if self.lethal_model is not None else (
            1.0 if rem_loss >= hp_cap else 0.0
        )
        let_p = max(0.0, min(1.0, let_p))
        return {
            "pred_rem_hp_loss": round(rem_loss, 3),
            "pred_lethal_prob": round(let_p, 4),
        }

    def rerank_beam_leaves(
        self,
        candidates: Sequence[Dict[str, Any]],
        *,
        state: Dict[str, Any],
        player: Dict[str, Any],
        round_num: int,
        accel_amt: int = 0,
        blend_weight: Optional[float] = None,
        death_weight: Optional[float] = None,
        unblk_weight: Optional[float] = None,
        max_adjustment: float = DEFAULT_MAX_ADJUSTMENT,
        pre_attack_hp_loss_fn: Optional[Any] = None,
    ) -> Tuple[Dict[str, Any], float, Dict[str, Any]]:
        """
        Re-ranks top surviving non-lethal Beam Search leaves using Bellman cost:
          `total_cost(A) = unblk_weight * unblk(A) + V_loss(s_next(A)) + death_weight * P_die(s_next(A))`
        Deduplicates target-split equivalents first (keeping the highest heuristic `h_sc`
        representative per strategic equivalence class) so V_theta only arbitrates real
        strategic trade-offs (block vs scaling vs poison vs kills) and never overrides
        exact multi-enemy focus-fire heuristics via spurious `max_enemy_hp` confounding.
        Returns `(best_sim, best_blended_score, diag_dict)`.
        """
        bw = get_combat_value_blend_weight() if blend_weight is None else float(blend_weight)
        dw = get_combat_value_death_weight() if death_weight is None else float(death_weight)
        uw = get_combat_value_unblk_weight() if unblk_weight is None else float(unblk_weight)
        r_scope = get_combat_value_room_scope()
        h_min = get_combat_value_horizon_min_hp()
        battle = (state or {}).get("battle") or {}
        rt_l = str(battle.get("room_type") or (state or {}).get("state_type") or "monster").lower()
        is_boss = "boss" in rt_l
        is_elite = ("elite" in rt_l) and not is_boss
        if r_scope == "boss" and not is_boss:
            best_h = max(candidates, key=lambda nd: float(nd.get("_score", -1e18)))
            return best_h, float(best_h.get("_score", 0.0)), {
                "leaves_evaluated": 0,
                "chosen_cv_adj": 0.0,
                "short_circuit": "room_scope_boss_only",
            }
        if r_scope == "boss_elite" and not (is_boss or is_elite):
            best_h = max(candidates, key=lambda nd: float(nd.get("_score", -1e18)))
            return best_h, float(best_h.get("_score", 0.0)), {
                "leaves_evaluated": 0,
                "chosen_cv_adj": 0.0,
                "short_circuit": "room_scope_boss_elite",
            }
        if h_min > 0.0 and not (is_boss or is_elite):
            cur_en_hp = sum(
                max(0, int(e.get("hp") or 0))
                for e in (battle.get("enemies") or [])
                if isinstance(e, dict) and int(e.get("hp") or 0) > 0 and not e.get("is_dead")
            )
            if float(cur_en_hp) < h_min:
                best_h = max(candidates, key=lambda nd: float(nd.get("_score", -1e18)))
                return best_h, float(best_h.get("_score", 0.0)), {
                    "leaves_evaluated": 0,
                    "chosen_cv_adj": 0.0,
                    "short_circuit": "short_hallway_horizon_gate",
                }
        dsum = summarize_deck_for_combat_value(player.get("deck") or ())

        # Step 1: Project leaves and keep only the highest-h_sc representative per target-agnostic group
        grouped: Dict[Tuple[Any, ...], Tuple[Dict[str, Any], float, float, Dict[str, float]]] = {}
        for sim in candidates:
            h_sc = float(sim.get("_score", 0.0))
            unblk = float(max(0, int(sim.get("_unblk") or 0)))
            fdict = project_sim_leaf_to_turn_features(
                sim,
                state=state,
                player=player,
                round_num=round_num,
                accel_amt=accel_amt,
                deck_summary=dsum,
                pre_attack_hp_loss_fn=pre_attack_hp_loss_fn,
            )
            gkey = _strategic_leaf_key(fdict, unblk)
            prev = grouped.get(gkey)
            if prev is None or h_sc > prev[1]:
                grouped[gkey] = (sim, h_sc, unblk, fdict)

        reps = list(grouped.values())
        if len(reps) <= 1:
            sole_sim, sole_h, _, _ = reps[0]
            return sole_sim, sole_h, {
                "leaves_evaluated": 1,
                "chosen_cv_adj": 0.0,
                "short_circuit": "single_strategic_group",
            }

        scored_entries: List[Tuple[Dict[str, Any], float, float, float, float]] = []
        costs: List[float] = []
        for sim, h_sc, unblk, fdict in reps:
            pred = self.predict_from_features(fdict)
            cost = uw * unblk + pred["pred_rem_hp_loss"] + dw * pred["pred_lethal_prob"]
            costs.append(cost)
            scored_entries.append((sim, h_sc, cost, pred["pred_rem_hp_loss"], pred["pred_lethal_prob"]))

        sorted_costs = sorted(costs)
        mid = len(sorted_costs) // 2
        median_cost = (
            sorted_costs[mid]
            if (len(sorted_costs) % 2 == 1)
            else 0.5 * (sorted_costs[mid - 1] + sorted_costs[mid])
        )

        best_sim = scored_entries[0][0]
        best_blended = -1e18
        best_meta: Dict[str, Any] = {}
        for sim, h_sc, cost, pred_loss, pred_let in scored_entries:
            raw_adj = bw * (median_cost - cost)
            adj = max(-float(max_adjustment), min(float(max_adjustment), raw_adj))
            blended = h_sc + adj
            if blended > best_blended:
                best_blended = blended
                best_sim = sim
                best_meta = {
                    "leaves_evaluated": len(scored_entries),
                    "raw_candidates": len(candidates),
                    "median_bellman_cost": round(median_cost, 2),
                    "chosen_bellman_cost": round(cost, 2),
                    "chosen_pred_rem_hp_loss": pred_loss,
                    "chosen_pred_lethal_prob": pred_let,
                    "chosen_cv_adj": round(adj, 2),
                }

        return best_sim, best_blended, best_meta


def load_combat_value_model(
    character: str,
    build_id: str = "v0.115.0",
    *,
    bundle_path: Optional[str] = None,
    use_cache: bool = True,
) -> Optional[CombatValueModel]:
    """Resolves and caches the verified combat value model for `(character, build_id)`."""
    char_u = str(character or "").upper().strip()
    bid = str(build_id or "v0.115.0").strip()
    if bundle_path:
        paths = [bundle_path]
    else:
        paths = [
            os.path.join(DATA_DIR, f"combat_value_{bid}_{char_u.lower()}.json"),
            os.path.join(DATA_DIR, f"combat_value_{bid}_all.json"),
        ]
    cache_key = f"{paths[0]}::{bid}::{char_u}"
    if use_cache and cache_key in _CV_BUNDLE_CACHE:
        return _CV_BUNDLE_CACHE[cache_key]
    model = None
    for p in paths:
        model = CombatValueModel.from_file(p, expected_build_id=bid, expected_character=char_u)
        if model is not None:
            break
    if use_cache:
        _CV_BUNDLE_CACHE[cache_key] = model
    return model


def clear_combat_value_cache() -> None:
    _CV_BUNDLE_CACHE.clear()


def is_combat_value_enabled() -> bool:
    """
    Returns True when Beam Search leaf value model V_theta(s) re-ranking is active.
    Controlled by `STS2_COMBAT_VALUE_ENABLED=1|0` env var (highest priority) or
    `strategy_params.json` macro param `combat_value_enabled`, with strict unittest isolation.
    """
    env_v = os.environ.get("STS2_COMBAT_VALUE_ENABLED")
    if env_v is not None and env_v.strip() != "":
        return env_v.strip().lower() in ("1", "true", "yes", "on")
    try:
        from .. import adaptive
        if adaptive.is_test_isolation_active(adaptive.STRATEGY_PARAMS_PATH):
            return False
        return bool(adaptive.get_macro_param("combat_value_enabled", False))
    except Exception:
        return False


def get_combat_value_blend_weight() -> float:
    env_v = os.environ.get("STS2_COMBAT_VALUE_BLEND_WEIGHT")
    if env_v is not None and env_v.strip() != "":
        try:
            return float(env_v)
        except ValueError:
            pass
    try:
        from .. import adaptive
        return float(adaptive.get_macro_param("combat_value_blend_weight", DEFAULT_BLEND_WEIGHT))
    except Exception:
        return DEFAULT_BLEND_WEIGHT


def get_combat_value_death_weight() -> float:
    env_v = os.environ.get("STS2_COMBAT_VALUE_DEATH_WEIGHT")
    if env_v is not None and env_v.strip() != "":
        try:
            return float(env_v)
        except ValueError:
            pass
    try:
        from .. import adaptive
        return float(adaptive.get_macro_param("combat_value_death_weight", DEFAULT_DEATH_WEIGHT))
    except Exception:
        return DEFAULT_DEATH_WEIGHT


def get_combat_value_unblk_weight() -> float:
    env_v = os.environ.get("STS2_COMBAT_VALUE_UNBLK_WEIGHT")
    if env_v is not None and env_v.strip() != "":
        try:
            return float(env_v)
        except ValueError:
            pass
    try:
        from .. import adaptive
        return float(adaptive.get_macro_param("combat_value_unblk_weight", DEFAULT_UNBLK_WEIGHT))
    except Exception:
        return DEFAULT_UNBLK_WEIGHT


def get_combat_value_horizon_min_hp() -> float:
    env_v = os.environ.get("STS2_COMBAT_VALUE_HORIZON_MIN_HP")
    if env_v is not None and env_v.strip() != "":
        try:
            return float(env_v)
        except ValueError:
            pass
    try:
        from .. import adaptive
        return float(adaptive.get_macro_param("combat_value_horizon_min_hp", DEFAULT_HORIZON_MIN_HP))
    except Exception:
        return DEFAULT_HORIZON_MIN_HP


def get_combat_value_room_scope() -> str:
    env_v = os.environ.get("STS2_COMBAT_VALUE_ROOM_SCOPE")
    if env_v is not None and env_v.strip() != "":
        return env_v.strip().lower()
    try:
        from .. import adaptive
        return str(adaptive.get_macro_param("combat_value_room_scope", DEFAULT_ROOM_SCOPE) or DEFAULT_ROOM_SCOPE).strip().lower()
    except Exception:
        return DEFAULT_ROOM_SCOPE

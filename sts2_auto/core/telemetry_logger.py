"""
STS2 Structured JSONL Telemetry Collector (Phase 2).

Shared by both live client runs (`autoplay.py`) and local headless self-play
sampling (`scripts/headless_sampler.py`). Writes append-only JSONL records into
`.local/telemetry/` (git-ignored) and strictly isolates test runs.
"""

import json
import os
import re
import sys
import time
from typing import Any, Dict, List, Optional

from ..config import PROJECT_DIR

TELEMETRY_SCHEMA_VERSION = "1.0.0"
DEFAULT_TELEMETRY_DIR = os.path.join(PROJECT_DIR, ".local", "telemetry")

# Known post-combat healing relics used to recover net combat HP loss on victory
_POST_COMBAT_HEAL_RELICS = {
    "BURNING_BLOOD": 6,
    "BLACK_BLOOD": 12,
}


def _norm_id(raw: Any) -> str:
    s = str(raw or "").upper().strip()
    for pref in ("CARD.", "RELIC.", "POTION.", "ENCHANTMENT.", "ENCOUNTER."):
        if s.startswith(pref):
            s = s[len(pref):]
    return s


def _is_production_telemetry_path(target_dir: str) -> bool:
    if not target_dir:
        return True
    real_t = os.path.realpath(os.path.abspath(target_dir))
    real_def = os.path.realpath(os.path.abspath(DEFAULT_TELEMETRY_DIR))
    return real_t == real_def or real_t.startswith(real_def + os.sep)


def is_telemetry_blocked_by_test(target_dir: Optional[str] = None) -> bool:
    if os.environ.get("STS2_TELEMETRY_ENABLED", "1").strip().lower() in ("0", "false", "no"):
        return True
    in_test = ("unittest" in sys.modules or "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ)
    if in_test and not os.environ.get("STS2_ALLOW_TEST_TELEMETRY"):
        if target_dir is None or _is_production_telemetry_path(target_dir):
            return True
    return False


def slim_deck_snapshot(deck: Optional[List[Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for c in (deck or []):
        if not isinstance(c, dict):
            continue
        cid = _norm_id(c.get("id") or c.get("card_id") or c.get("name"))
        if not cid:
            continue
        cname = str(c.get("name") or "")
        is_upg = bool(c.get("is_upgraded") or c.get("upgraded") or "+" in cname)
        raw_enc = c.get("enchantment")
        enc_id = _norm_id(raw_enc.get("id") if isinstance(raw_enc, dict) else raw_enc) if raw_enc else None
        item: Dict[str, Any] = {"id": cid, "upgraded": is_upg}
        if enc_id:
            item["enchantment"] = enc_id
        if c.get("current_upgrade_level") is not None and int(c.get("current_upgrade_level") or 0) > 1:
            item["upgrade_level"] = int(c["current_upgrade_level"])
        out.append(item)
    return out


def slim_relic_ids(relics: Optional[List[Any]]) -> List[str]:
    out: List[str] = []
    for r in (relics or []):
        rid = _norm_id(r.get("id") or r.get("relic_id") or r.get("name") if isinstance(r, dict) else r)
        if rid:
            out.append(rid)
    return out


def slim_potion_ids(potions: Optional[List[Any]]) -> List[str]:
    out: List[str] = []
    for p in (potions or []):
        pid = _norm_id(p.get("id") or p.get("potion_id") or p.get("name") if isinstance(p, dict) else p)
        if pid and pid not in ("EMPTY", "NONE", "POTION_SLOT"):
            out.append(pid)
    return out


def estimate_post_combat_heal(relic_ids: List[str], hp_after: int, max_hp: int, died: bool) -> int:
    """Estimates relic-driven post-combat HP heal on victory to reconstruct net combat HP loss."""
    if died or hp_after <= 0:
        return 0
    heal = 0
    rset = set(relic_ids)
    for rid, amt in _POST_COMBAT_HEAL_RELICS.items():
        if rid in rset:
            heal += amt
    if "MEAT_ON_THE_BONE" in rset and max_hp > 0:
        # Meat on the Bone heals 12 if HP <= 50% at combat end; approximate safely only if hp_after - 12 <= max_hp/2
        if (hp_after - 12) <= (max_hp / 2.0) and hp_after > 12:
            heal += 12
    return heal


def _diff_potions_used(potions_before: List[str], potions_after: List[str]) -> List[str]:
    remaining = list(potions_after)
    used: List[str] = []
    for p in potions_before:
        if p in remaining:
            remaining.remove(p)
        else:
            used.append(p)
    return used


def _resolve_telemetry_path(
    build_id: str,
    policy_tag: str,
    telemetry_dir: Optional[str] = None,
    filename: Optional[str] = None,
) -> str:
    tdir = telemetry_dir or os.environ.get("STS2_TELEMETRY_DIR") or DEFAULT_TELEMETRY_DIR
    os.makedirs(tdir, exist_ok=True)
    if filename:
        return os.path.join(tdir, filename)
    clean_build = re.sub(r"[^A-Za-z0-9._-]+", "_", str(build_id or "unknown")).strip("_") or "unknown"
    clean_pol = re.sub(r"[^A-Za-z0-9._-]+", "_", str(policy_tag or "default")).strip("_") or "default"
    return os.path.join(tdir, f"telemetry_{clean_build}_{clean_pol}.jsonl")


def _append_jsonl(record: Dict[str, Any], path: str) -> None:
    line = json.dumps(record, separators=(",", ":"), ensure_ascii=False)
    with open(path, "a", encoding="utf-8") as fp:
        fp.write(line + "\n")


def record_combat_outcome(
    *,
    build_id: str,
    seed: str,
    character: str,
    ascension: Optional[int],
    policy_tag: str,
    act: int,
    floor: int,
    room_type: str,
    encounter_id: str,
    enemies: Optional[List[Dict[str, Any]]],
    hp_before: int,
    max_hp: int,
    gold: int,
    deck: List[Any],
    relics: List[Any],
    potions_before: List[Any],
    hp_after: int,
    potions_after: Optional[List[Any]] = None,
    potions_used: Optional[List[str]] = None,
    turns: int = 1,
    died: bool = False,
    telemetry_dir: Optional[str] = None,
    filename: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Appends one structured `combat_outcome` JSONL record. Returns record dict or None if blocked."""
    tdir = telemetry_dir or os.environ.get("STS2_TELEMETRY_DIR")
    if is_telemetry_blocked_by_test(tdir):
        return None

    r_ids = slim_relic_ids(relics)
    p_before = slim_potion_ids(potions_before)
    p_after = slim_potion_ids(potions_after) if potions_after is not None else []
    if potions_used is not None:
        used_list = [_norm_id(x) for x in potions_used if x]
    elif potions_after is not None:
        used_list = _diff_potions_used(p_before, p_after)
    else:
        used_list = []

    raw_hp_delta = int(hp_before) - int(hp_after)
    post_heal = estimate_post_combat_heal(r_ids, int(hp_after), int(max_hp), bool(died))
    combat_hp_loss = max(0, raw_hp_delta + post_heal) if not died else max(int(hp_before), raw_hp_delta)

    slim_enemies = [
        {
            "id": _norm_id(e.get("entity_id") or e.get("id") or e.get("name")),
            "max_hp": int(e.get("max_hp") or e.get("hp") or 0),
        }
        for e in (enemies or [])
        if isinstance(e, dict)
    ]

    record: Dict[str, Any] = {
        "record_type": "combat_outcome",
        "schema_ver": TELEMETRY_SCHEMA_VERSION,
        "ts": int(time.time()),
        "build_id": str(build_id or "unknown"),
        "seed": str(seed or "UNKNOWN"),
        "character": str(character or "UNKNOWN"),
        "ascension": int(ascension) if ascension is not None else -1,
        "policy_tag": str(policy_tag or "unknown"),
        "act": int(act or 1),
        "floor": int(floor or 1),
        "room_type": str(room_type or "monster"),
        "encounter_id": _norm_id(encounter_id),
        "enemies": slim_enemies,
        "hp_before": int(hp_before),
        "max_hp": int(max_hp),
        "gold": int(gold),
        "deck": slim_deck_snapshot(deck),
        "relics": r_ids,
        "potions_before": p_before,
        "hp_after": int(hp_after),
        "raw_hp_delta": int(raw_hp_delta),
        "post_combat_heal_est": int(post_heal),
        "combat_hp_loss": int(combat_hp_loss),
        "potions_used": used_list,
        "used_any_potion": bool(used_list),
        "turns": max(1, int(turns or 1)),
        "died": bool(died),
    }

    path = _resolve_telemetry_path(build_id, policy_tag, telemetry_dir=tdir, filename=filename)
    _append_jsonl(record, path)
    return record


def record_macro_decision(
    *,
    build_id: str,
    seed: str,
    character: str,
    ascension: Optional[int],
    policy_tag: str,
    act: int,
    floor: int,
    screen_type: str,
    hp: int,
    max_hp: int,
    gold: int,
    deck: List[Any],
    relics: List[Any],
    potions: List[Any],
    candidates: List[Any],
    chosen: Any,
    decision_source: str = "heuristic",
    upcoming_pool_profile: Optional[Dict[str, Any]] = None,
    telemetry_dir: Optional[str] = None,
    filename: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Appends one structured `macro_decision` JSONL record (with all offered & unchosen candidates)."""
    tdir = telemetry_dir or os.environ.get("STS2_TELEMETRY_DIR")
    if is_telemetry_blocked_by_test(tdir):
        return None

    record: Dict[str, Any] = {
        "record_type": "macro_decision",
        "schema_ver": TELEMETRY_SCHEMA_VERSION,
        "ts": int(time.time()),
        "build_id": str(build_id or "unknown"),
        "seed": str(seed or "UNKNOWN"),
        "character": str(character or "UNKNOWN"),
        "ascension": int(ascension) if ascension is not None else -1,
        "policy_tag": str(policy_tag or "unknown"),
        "act": int(act or 1),
        "floor": int(floor or 1),
        "screen_type": str(screen_type or ""),
        "hp": int(hp),
        "max_hp": int(max_hp),
        "gold": int(gold),
        "deck": slim_deck_snapshot(deck),
        "relics": slim_relic_ids(relics),
        "potions": slim_potion_ids(potions),
        "candidates": candidates,
        "chosen": chosen,
        "decision_source": str(decision_source or "heuristic"),
        "upcoming_pool_profile": upcoming_pool_profile,
    }

    path = _resolve_telemetry_path(build_id, policy_tag, telemetry_dir=tdir, filename=filename)
    _append_jsonl(record, path)
    return record

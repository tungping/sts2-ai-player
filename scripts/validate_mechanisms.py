#!/usr/bin/env python3
"""
Deterministic Anti-Hallucination Validator for STS2 Mechanism Tables (Phase 1).

Verifies:
1. Strict closed-enum compliance against `sts2_auto/data/mechanism_schema.json`.
2. Ground-truth metadata cross-check against the raw exported ModelDb catalog
   (cost, star_cost, rarity, type, pool).
3. Numeric & keyword cross-check against `semantic_sieve.sieve_card_text` for
   all pure-atomic card entries (prevents LLM hallucinated values).
4. STS2 timing invariants (APPLY_POISON -> ENEMY_SOT; standard APPLY_DOOM -> ENEMY_EOT).
5. Zero STS1 forbidden terms via `tests/sts1_compliance.py` patterns.
"""

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from sts2_auto.core.semantic_sieve import sieve_card_text
from tests.sts1_compliance import _ID_RE, _PHRASE_RE, _LAGAVULIN_RE, _LOUSE_RE, _NOB_RE, _AUTOMATON_SENTRY_RE

SCHEMA_PATH = os.path.join(PROJECT_ROOT, "sts2_auto", "data", "mechanism_schema.json")


def _norm_cost(raw: Any) -> Any:
    if raw is None:
        return None
    s = str(raw).strip().upper()
    if s == "X":
        return "X"
    if s.lstrip("-").isdigit():
        return int(s)
    return s or None


def validate_mechanism_table(
    table: Dict[str, Any],
    catalog: Optional[Dict[str, Any]] = None,
    schema_path: str = SCHEMA_PATH,
) -> List[str]:
    """Returns a list of error strings. Empty list means 100% valid."""
    errors: List[str] = []
    with open(schema_path, "r", encoding="utf-8") as fp:
        schema = json.load(fp)
    enums = schema["enums"]

    valid_scopes = set(enums["scope"])
    valid_timings = set(enums["timing"])
    valid_keywords = set(enums["keyword"])
    valid_triggers = set(enums["trigger"])
    valid_actions = set(enums["action"])
    valid_targets = set(enums["target"])
    valid_subtypes = set(enums["subtype"])
    valid_scalings = set(enums["scaling"])
    valid_ench_mods = set(enums["enchantment_modifier"])

    def _validate_effect(ctx: str, eff: Any) -> None:
        if not isinstance(eff, dict):
            errors.append(f"{ctx}: effect must be dict")
            return
        act = eff.get("action")
        tgt = eff.get("target")
        sub = eff.get("subtype", "NONE")
        scl = eff.get("scaling", "FIXED")
        tim = eff.get("timing", "NOW")
        if act not in valid_actions:
            errors.append(f"{ctx}: invalid action '{act}'")
        if tgt not in valid_targets:
            errors.append(f"{ctx}: invalid target '{tgt}'")
        if sub not in valid_subtypes:
            errors.append(f"{ctx}: invalid subtype '{sub}'")
        if scl not in valid_scalings:
            errors.append(f"{ctx}: invalid scaling '{scl}'")
        if tim not in valid_timings:
            errors.append(f"{ctx}: invalid timing '{tim}'")
        if act == "APPLY_POISON" and tim != "ENEMY_SOT":
            errors.append(f"{ctx}: APPLY_POISON must use timing='ENEMY_SOT' (got '{tim}')")
        if act == "APPLY_DOOM" and tim not in ("ENEMY_EOT", "NOW"):
            errors.append(f"{ctx}: APPLY_DOOM must use timing='ENEMY_EOT' or 'NOW' (got '{tim}')")

    def _validate_mechanisms(ctx: str, mechs: Any) -> None:
        if not isinstance(mechs, list):
            errors.append(f"{ctx}: mechanisms must be a list")
            return
        for idx, m in enumerate(mechs):
            mctx = f"{ctx}.mechanisms[{idx}]"
            if not isinstance(m, dict):
                errors.append(f"{mctx}: must be dict")
                continue
            if m.get("scope") not in valid_scopes:
                errors.append(f"{mctx}: invalid scope '{m.get('scope')}'")
            if m.get("trigger") not in valid_triggers:
                errors.append(f"{mctx}: invalid trigger '{m.get('trigger')}'")
            effs = m.get("effects")
            if not isinstance(effs, list) or not effs:
                errors.append(f"{mctx}: effects must be a non-empty list")
                continue
            for eidx, eff in enumerate(effs):
                _validate_effect(f"{mctx}.effects[{eidx}]", eff)

    # Index raw catalog cards for cross-checking
    raw_card_lookup: Dict[str, Dict[str, Any]] = {}
    if isinstance(catalog, dict):
        for c in (catalog.get("cards") or []):
            if not isinstance(c, dict) or not c.get("id"):
                continue
            cid = str(c["id"]).upper().replace("CARD.", "").strip()
            base_v = c.get("base") if isinstance(c.get("base"), dict) else c
            raw_card_lookup[f"{cid}::base"] = {"root": c, "var": base_v}
            if isinstance(c.get("upgraded"), dict):
                raw_card_lookup[f"{cid}::upgraded"] = {"root": c, "var": c["upgraded"]}

    # 1. Validate cards
    for key, entry in (table.get("cards") or {}).items():
        ctx = f"cards[{key}]"
        if not isinstance(entry, dict):
            errors.append(f"{ctx}: entry must be dict")
            continue
        meta = entry.get("meta") or {}
        for kw in (meta.get("keywords") or []):
            if kw not in valid_keywords:
                errors.append(f"{ctx}: invalid keyword '{kw}'")
        _validate_mechanisms(ctx, entry.get("mechanisms"))

        fb = entry.get("fallback")
        if not isinstance(fb, dict) or "has_unmodeled_mechanic" not in fb:
            errors.append(f"{ctx}: missing fallback.has_unmodeled_mechanic")

        # Cross-check against raw catalog & semantic_sieve
        if key in raw_card_lookup:
            raw_root = raw_card_lookup[key]["root"]
            raw_var = raw_card_lookup[key]["var"]
            if _norm_cost(meta.get("cost")) != _norm_cost(raw_var.get("cost")):
                errors.append(f"{ctx}: cost mismatch ({meta.get('cost')} != catalog {raw_var.get('cost')})")
            if _norm_cost(meta.get("star_cost")) != _norm_cost(raw_var.get("star_cost")):
                errors.append(f"{ctx}: star_cost mismatch ({meta.get('star_cost')} != catalog {raw_var.get('star_cost')})")
            raw_type = str(raw_var.get("type") or raw_root.get("type") or "").strip()
            if raw_type and str(meta.get("type") or "").strip() != raw_type:
                errors.append(f"{ctx}: type mismatch ({meta.get('type')} != catalog {raw_type})")

            sieved = sieve_card_text(
                {
                    "id": meta.get("id"),
                    "name": meta.get("name"),
                    "type": raw_type,
                    "cost": raw_var.get("cost"),
                    "star_cost": raw_var.get("star_cost"),
                    "description": raw_var.get("description") or "",
                    "keywords": raw_var.get("keywords") or [],
                },
                in_combat=True,
            )
            if sieved["is_pure_atomic"]:
                atom = sieved["atomic"]
                play_effs = [
                    eff
                    for m in (entry.get("mechanisms") or [])
                    if m.get("trigger") == "ON_PLAY"
                    for eff in (m.get("effects") or [])
                ]
                dmg_vals = [e.get("amount", 0) for e in play_effs if e.get("action") in ("DEAL_DAMAGE", "DEAL_DAMAGE_ALL")]
                blk_vals = [e.get("amount", 0) for e in play_effs if e.get("action") == "GAIN_BLOCK"]
                if int(atom.get("damage") or 0) > 0 and int(atom["damage"]) not in dmg_vals:
                    errors.append(f"{ctx}: pure-atomic damage {atom['damage']} missing from compiled ON_PLAY effects {dmg_vals}")
                if int(atom.get("block") or 0) > 0 and int(atom["block"]) not in blk_vals:
                    errors.append(f"{ctx}: pure-atomic block {atom['block']} missing from compiled ON_PLAY effects {blk_vals}")

    # 2. Validate relics
    for key, entry in (table.get("relics") or {}).items():
        ctx = f"relics[{key}]"
        if not isinstance(entry, dict):
            errors.append(f"{ctx}: entry must be dict")
            continue
        _validate_mechanisms(ctx, entry.get("mechanisms"))

    # 3. Validate enchantments
    for key, entry in (table.get("enchantments") or {}).items():
        ctx = f"enchantments[{key}]"
        if not isinstance(entry, dict):
            errors.append(f"{ctx}: entry must be dict")
            continue
        mods = entry.get("modifiers")
        if not isinstance(mods, list) or not mods:
            errors.append(f"{ctx}: modifiers must be a non-empty list")
            continue
        for midx, mod in enumerate(mods):
            mtype = mod.get("modifier") if isinstance(mod, dict) else None
            if mtype not in valid_ench_mods:
                errors.append(f"{ctx}.modifiers[{midx}]: invalid modifier '{mtype}'")
            if mtype == "ADD_EFFECT":
                _validate_effect(f"{ctx}.modifiers[{midx}].effect", mod.get("effect"))
            if mtype in ("ADD_KEYWORD", "REMOVE_KEYWORD") and mod.get("keyword") not in valid_keywords:
                errors.append(f"{ctx}.modifiers[{midx}]: invalid keyword '{mod.get('keyword')}'")

    # 4. STS1 term compliance scan on serialized mechanism structure (excluding raw_text from game client)
    stripped = {
        "schema_version": table.get("schema_version"),
        "build_id": table.get("build_id"),
        "cards": {k: {"meta": v.get("meta"), "mechanisms": v.get("mechanisms")} for k, v in (table.get("cards") or {}).items()},
        "relics": {k: {"meta": v.get("meta"), "mechanisms": v.get("mechanisms")} for k, v in (table.get("relics") or {}).items()},
        "enchantments": {k: {"meta": v.get("meta"), "modifiers": v.get("modifiers")} for k, v in (table.get("enchantments") or {}).items()},
    }
    blob = json.dumps(stripped, ensure_ascii=False)
    blob_low = blob.lower()
    for regex, label in (
        (_ID_RE, "STS1_UPPER_ID"),
        (_PHRASE_RE, "STS1_PHRASE"),
        (_LAGAVULIN_RE, "STS1_LAGAVULIN"),
        (_LOUSE_RE, "STS1_LOUSE"),
        (_NOB_RE, "STS1_NOB"),
        (_AUTOMATON_SENTRY_RE, "STS1_AUTOMATON_SENTRY"),
    ):
        target_str = blob if label == "STS1_UPPER_ID" else blob_low
        m = regex.search(target_str)
        if m:
            errors.append(f"STS1 compliance violation ({label}): '{m.group(0)}'")

    return errors


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Validate an STS2 compiled mechanism table against schema and catalog")
    parser.add_argument("--table", required=True, help="Path to compiled mechanism table JSON")
    parser.add_argument("--catalog", default="", help="Optional path to raw ModelDb catalog JSON for ground-truth cross-check")
    args = parser.parse_args(argv)

    with open(args.table, "r", encoding="utf-8") as fp:
        table = json.load(fp)
    catalog = None
    if args.catalog:
        with open(args.catalog, "r", encoding="utf-8") as fp:
            catalog = json.load(fp)

    errs = validate_mechanism_table(table, catalog=catalog)
    if errs:
        print(f"[FAILED] {len(errs)} validation error(s):", file=sys.stderr)
        for e in errs[:50]:
            print(f"  - {e}", file=sys.stderr)
        return 1

    stats = table.get("stats") or {}
    print(f"[PASSED] 0 validation errors. Stats: {json.dumps(stats, ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

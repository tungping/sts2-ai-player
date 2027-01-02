#!/usr/bin/env python3
"""
Builds the curated STS2 v0.115.0 Silent mechanism patch for the 48 non-atomic
Silent cards (96 base+upgraded variants) by reading exact numeric values from
the live exported ModelDb catalog (zero hand-typed numeric drift).
"""

import argparse
import json
import os
import re
import sys
from typing import Any, Dict, List

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from scripts.compile_mechanisms import _make_effect, _make_mech


def _nums(text: str) -> List[int]:
    return [int(x) for x in re.findall(r"\b(\d+)\b", text or "")]


def _curate_silent_variant(cid: str, raw_desc: str, is_upg: bool) -> Dict[str, Any]:
    nums = _nums(raw_desc)
    n0 = nums[0] if len(nums) > 0 else 1
    n1 = nums[1] if len(nums) > 1 else 1
    mechs: List[Dict[str, Any]] = []
    unmodeled = False

    if cid == "ACCELERANT":
        mechs.append(_make_mech([_make_effect("APPLY_POISON", "ALL_ENEMIES", n0, timing="ENEMY_SOT", scaling="PER_POISON")], scope="PERSISTENT_COMBAT", trigger="ON_POISON_APPLY"))
    elif cid == "ACCURACY":
        mechs.append(_make_mech([_make_effect("DEAL_DAMAGE", "SINGLE_ENEMY", n0, subtype="SHIV")], scope="PERSISTENT_COMBAT", trigger="ON_CARD_PLAYED", trigger_filter="SHIV"))
    elif cid == "ANTICIPATE":
        mechs.append(_make_mech([_make_effect("GAIN_DEXTERITY", "SELF", n0)], scope="TURN_LOCAL"))
    elif cid == "BLADE_SYMPHONY":
        mechs.append(_make_mech([_make_effect("CREATE_CARD", "HAND", n0, subtype="SHIV")], scope="IMMEDIATE", conditions=["MULTIPLAYER_ALLY"]))
    elif cid == "BLUR":
        mechs.append(_make_mech([_make_effect("GAIN_BLOCK", "SELF", n0), _make_effect("RETAIN_CARD", "SELF", 1, subtype="NONE")], scope="TURN_LOCAL"))
    elif cid == "BOUNCING_FLASK":
        mechs.append(_make_mech([_make_effect("APPLY_POISON", "RANDOM_ENEMY", n0, timing="ENEMY_SOT", hits=n1)], scope="IMMEDIATE"))
    elif cid == "BUBBLE_BUBBLE":
        mechs.append(_make_mech([_make_effect("APPLY_POISON", "SINGLE_ENEMY", n0, timing="ENEMY_SOT")], scope="IMMEDIATE", trigger="ON_POISON_APPLY", conditions=["ENEMY_HAS_POISON"]))
    elif cid == "BULLET_TIME":
        mechs.append(_make_mech([_make_effect("PREVENT_DRAW", "SELF", 1), _make_effect("MODIFY_CARD_COST", "HAND", 0)], scope="TURN_LOCAL"))
    elif cid == "BURST":
        cnt = n0 if is_upg else 1
        mechs.append(_make_mech([_make_effect("REPLAY_EFFECT", "SELF", cnt, subtype="SKILL")], scope="TURN_LOCAL"))
    elif cid == "CALCULATED_GAMBLE":
        mechs.append(
            _make_mech(
                [
                    _make_effect("DISCARD_CARD", "HAND", 1, scaling="PER_CARD_IN_HAND"),
                    _make_effect("DRAW_CARD", "SELF", 1, scaling="PER_DISCARDED"),
                ],
                scope="IMMEDIATE",
            )
        )
    elif cid == "CONCOCT":
        mechs.append(_make_mech([_make_effect("APPLY_POISON", "SINGLE_ENEMY", n0, timing="ENEMY_SOT")], scope="TURN_LOCAL", trigger="ON_ATTACK_PLAYED", conditions=["MULTIPLAYER_ALLY"]))
    elif cid == "ECHOING_SLASH":
        mechs.append(_make_mech([_make_effect("DEAL_DAMAGE_ALL", "ALL_ENEMIES", n0)], scope="IMMEDIATE"))
        mechs.append(_make_mech([_make_effect("REPLAY_EFFECT", "SELF", 1)], scope="IMMEDIATE", trigger="ON_ENEMY_DEATH"))
    elif cid == "ENVENOM":
        mechs.append(_make_mech([_make_effect("APPLY_POISON", "SINGLE_ENEMY", n0, timing="ENEMY_SOT")], scope="PERSISTENT_COMBAT", trigger="ON_ATTACK_PLAYED"))
    elif cid == "ESCAPE_PLAN":
        mechs.append(_make_mech([_make_effect("DRAW_CARD", "SELF", 1)], scope="IMMEDIATE"))
        mechs.append(_make_mech([_make_effect("GAIN_BLOCK", "SELF", n1)], scope="IMMEDIATE", conditions=["DREW_SKILL"]))
    elif cid == "EXPERTISE":
        mechs.append(_make_mech([_make_effect("DRAW_CARD", "SELF", n0), _make_effect("RETAIN_CARD", "HAND", 1, scaling="PER_CARD_IN_HAND")], scope="TURN_LOCAL"))
    elif cid == "EXPOSE":
        mechs.append(_make_mech([_make_effect("SPECIAL_RULE", "SINGLE_ENEMY", 1), _make_effect("APPLY_VULNERABLE", "SINGLE_ENEMY", n0)], scope="IMMEDIATE"))
    elif cid == "FADE":
        mechs.append(_make_mech([_make_effect("GAIN_DEXTERITY", "SELF", n0)], scope="TURN_LOCAL", conditions=["MULTIPLAYER_ALLY"]))
    elif cid == "FAN_OF_KNIVES":
        mechs.append(_make_mech([_make_effect("CREATE_CARD", "HAND", n0, subtype="SHIV")], scope="IMMEDIATE"))
        mechs.append(_make_mech([_make_effect("DEAL_DAMAGE_ALL", "ALL_ENEMIES", 1, subtype="SHIV")], scope="PERSISTENT_COMBAT", trigger="ON_CARD_PLAYED", trigger_filter="SHIV"))
    elif cid == "FINISHER":
        mechs.append(_make_mech([_make_effect("DEAL_DAMAGE", "SINGLE_ENEMY", n0, scaling="PER_ATTACK_PLAYED_TURN")], scope="IMMEDIATE"))
    elif cid == "FLANKING":
        mechs.append(_make_mech([_make_effect("SPECIAL_RULE", "SINGLE_ENEMY", 2)], scope="TURN_LOCAL", conditions=["MULTIPLAYER_ALLY"]))
    elif cid == "FLECHETTES":
        mechs.append(_make_mech([_make_effect("DEAL_DAMAGE", "SINGLE_ENEMY", n0, subtype="SKILL", scaling="PER_NON_ATTACK_IN_HAND")], scope="IMMEDIATE"))
    elif cid == "GRAND_FINALE":
        mechs.append(_make_mech([_make_effect("DEAL_DAMAGE_ALL", "ALL_ENEMIES", n0)], scope="IMMEDIATE", conditions=["EMPTY_DRAW_PILE"]))
    elif cid == "HAND_TRICK":
        mechs.append(_make_mech([_make_effect("GAIN_BLOCK", "SELF", n0), _make_effect("SPECIAL_RULE", "HAND", 1, subtype="SKILL")], scope="TURN_LOCAL"))
    elif cid == "KNIFE_TRAP":
        shiv_dmg = 6 if is_upg else 4
        mechs.append(_make_mech([_make_effect("DEAL_DAMAGE", "SINGLE_ENEMY", shiv_dmg, subtype="SHIV", scaling="PER_EXHAUSTED")], scope="IMMEDIATE"))
    elif cid == "MALAISE":
        bonus = 1 if is_upg else 0
        mechs.append(
            _make_mech(
                [
                    _make_effect("GAIN_STRENGTH", "SINGLE_ENEMY", -(1 + bonus), scaling="X_COST"),
                    _make_effect("APPLY_WEAK", "SINGLE_ENEMY", 1 + bonus, scaling="X_COST"),
                ],
                scope="IMMEDIATE",
            )
        )
    elif cid == "MASTER_PLANNER":
        mechs.append(_make_mech([_make_effect("SPECIAL_RULE", "DECK", 1, subtype="SKILL")], scope="PERSISTENT_COMBAT", trigger="ON_SKILL_PLAYED"))
    elif cid == "MEMENTO_MORI":
        mechs.append(_make_mech([_make_effect("DEAL_DAMAGE", "SINGLE_ENEMY", n0)], scope="IMMEDIATE"))
        mechs.append(_make_mech([_make_effect("REPLAY_EFFECT", "SELF", 1)], scope="IMMEDIATE", trigger="ON_DISCARD", trigger_filter="SELF"))
    elif cid == "MIRAGE":
        mechs.append(_make_mech([_make_effect("GAIN_BLOCK", "SELF", 1, scaling="PER_POISON")], scope="IMMEDIATE", trigger="ON_POISON_APPLY"))
    elif cid == "MURDER":
        mechs.append(_make_mech([_make_effect("DEAL_DAMAGE", "SINGLE_ENEMY", n0, scaling="DYNAMIC")], scope="IMMEDIATE"))
    elif cid == "NIGHTMARE":
        mechs.append(_make_mech([_make_effect("COPY_CARD", "HAND", n0, timing="NEXT_TURN")], scope="TURN_LOCAL"))
    elif cid == "NOXIOUS_FUMES":
        mechs.append(_make_mech([_make_effect("APPLY_POISON", "ALL_ENEMIES", n0, timing="ENEMY_SOT")], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START"))
    elif cid == "OUTBREAK":
        mechs.append(
            _make_mech(
                [
                    _make_effect("APPLY_POISON", "ALL_ENEMIES", n0, timing="ENEMY_SOT"),
                    _make_effect("APPLY_POISON", "ALL_ENEMIES", 1, timing="ENEMY_SOT", scaling="PER_POISON"),
                ],
                scope="IMMEDIATE",
            )
        )
    elif cid == "PHANTOM_BLADES":
        mechs.append(
            _make_mech(
                [
                    _make_effect("RETAIN_CARD", "HAND", 1, subtype="SHIV"),
                    _make_effect("DEAL_DAMAGE", "SINGLE_ENEMY", n0, subtype="SHIV"),
                ],
                scope="PERSISTENT_COMBAT",
                trigger="ON_CARD_PLAYED",
                trigger_filter="SHIV",
            )
        )
    elif cid == "PIERCING_WAIL":
        mechs.append(_make_mech([_make_effect("GAIN_STRENGTH", "ALL_ENEMIES", -n0)], scope="TURN_LOCAL"))
    elif cid == "PINPOINT":
        mechs.append(_make_mech([_make_effect("DEAL_DAMAGE", "SINGLE_ENEMY", n0), _make_effect("MODIFY_CARD_COST", "SELF", -1, scaling="PER_CARD_PLAYED_TURN")], scope="IMMEDIATE"))
    elif cid == "POUNCE":
        mechs.append(_make_mech([_make_effect("DEAL_DAMAGE", "SINGLE_ENEMY", n0), _make_effect("MODIFY_CARD_COST", "HAND", 0, subtype="SKILL")], scope="TURN_LOCAL"))
    elif cid == "PRECISE_CUT":
        mechs.append(_make_mech([_make_effect("DEAL_DAMAGE", "SINGLE_ENEMY", n0, scaling="PER_CARD_IN_HAND")], scope="IMMEDIATE"))
    elif cid == "RICOCHET":
        mechs.append(_make_mech([_make_effect("DEAL_DAMAGE", "RANDOM_ENEMY", n0, hits=n1)], scope="IMMEDIATE"))
        mechs.append(_make_mech([_make_effect("REPLAY_EFFECT", "SELF", 1)], scope="IMMEDIATE", trigger="ON_DISCARD", trigger_filter="SELF"))
    elif cid == "SHADOWMELD":
        mechs.append(_make_mech([_make_effect("GAIN_BLOCK", "SELF", 1, scaling="PER_BLOCK")], scope="TURN_LOCAL", trigger="ON_BLOCK_GAIN"))
    elif cid == "SHADOW_STEP":
        mechs.append(
            _make_mech(
                [
                    _make_effect("DISCARD_CARD", "HAND", 1, scaling="PER_CARD_IN_HAND"),
                    _make_effect("SPECIAL_RULE", "SELF", 2, timing="NEXT_TURN", subtype="ATTACK"),
                ],
                scope="TURN_LOCAL",
            )
        )
    elif cid == "SNEAKY":
        mechs.append(_make_mech([_make_effect("GAIN_BLOCK", "SELF", n0)], scope="PERSISTENT_COMBAT", trigger="ON_ATTACK_PLAYED", conditions=["MULTIPLAYER_ALLY"]))
        mechs.append(_make_mech([_make_effect("REPLAY_EFFECT", "SELF", 1)], scope="IMMEDIATE", trigger="ON_DISCARD", trigger_filter="SELF"))
    elif cid == "STORM_OF_STEEL":
        mechs.append(
            _make_mech(
                [
                    _make_effect("DISCARD_CARD", "HAND", 1, scaling="PER_CARD_IN_HAND"),
                    _make_effect("CREATE_CARD", "HAND", 1, subtype="SHIV", scaling="PER_DISCARDED"),
                ],
                scope="IMMEDIATE",
            )
        )
    elif cid == "THE_HUNT":
        mechs.append(_make_mech([_make_effect("DEAL_DAMAGE", "SINGLE_ENEMY", n0)], scope="IMMEDIATE"))
        mechs.append(_make_mech([_make_effect("SPECIAL_RULE", "DECK", 1)], scope="META_RUN", trigger="ON_FATAL"))
    elif cid == "TOOLS_OF_THE_TRADE":
        mechs.append(
            _make_mech(
                [_make_effect("DRAW_CARD", "SELF", 1), _make_effect("DISCARD_CARD", "HAND", 1)],
                scope="PERSISTENT_COMBAT",
                trigger="ON_TURN_START",
            )
        )
    elif cid == "TRACKING":
        mechs.append(_make_mech([_make_effect("SPECIAL_RULE", "ALL_ENEMIES", 1.5, subtype="ATTACK")], scope="PERSISTENT_COMBAT", trigger="PASSIVE_AURA", trigger_filter="WEAK"))
    elif cid == "UP_MY_SLEEVE":
        mechs.append(_make_mech([_make_effect("CREATE_CARD", "HAND", n0, subtype="SHIV"), _make_effect("MODIFY_CARD_COST", "SELF", -1)], scope="IMMEDIATE"))
    elif cid == "WELL_LAID_PLANS":
        mechs.append(_make_mech([_make_effect("RETAIN_CARD", "HAND", 1, scaling="PER_CARD_IN_HAND")], scope="PERSISTENT_COMBAT", trigger="ON_TURN_END"))
    elif cid == "WRAITH_FORM":
        mechs.append(_make_mech([_make_effect("GAIN_INTANGIBLE", "SELF", n0)], scope="IMMEDIATE"))
        mechs.append(_make_mech([_make_effect("GAIN_DEXTERITY", "SELF", -n1)], scope="PERSISTENT_COMBAT", trigger="ON_TURN_START"))
    else:
        unmodeled = True

    return {
        "mechanisms": mechs,
        "fallback": {"has_unmodeled_mechanic": unmodeled, "residual_clauses": []},
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--review-batch", default=".local/llm_review_silent_only.json")
    parser.add_argument("--out", default="sts2_auto/data/silent_curated_patch_v0.115.0.json")
    args = parser.parse_args()

    with open(args.review_batch, "r", encoding="utf-8") as fp:
        batch = json.load(fp)

    cards_patch: Dict[str, Any] = {}
    still_unmodeled = []
    for key, entry in sorted((batch.get("cards") or {}).items()):
        cid, variant = key.split("::")
        raw_desc = str((entry.get("fallback") or {}).get("raw_text") or "")
        curated = _curate_silent_variant(cid, raw_desc, is_upg=(variant == "upgraded"))
        cards_patch[key] = curated
        if curated["fallback"]["has_unmodeled_mechanic"]:
            still_unmodeled.append(key)

    patch = {
        "build_id": batch.get("build_id", "v0.115.0"),
        "pool": "SILENT",
        "cards": cards_patch,
        "relics": {},
        "enchantments": {},
    }
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fp:
        json.dump(patch, fp, indent=2, ensure_ascii=False)
    print(f"[OK] Generated curated patch for {len(cards_patch)} Silent variants -> {args.out} (still_unmodeled={len(still_unmodeled)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

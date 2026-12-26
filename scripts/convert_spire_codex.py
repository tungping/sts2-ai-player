#!/usr/bin/env python3
"""
Convert official Spire Codex v0.115.0 bulk JSONL.gz run exports into clean,
vanilla-only, solo `standard` training streams matching `sts2_auto` schemas:
  - `combats_<char>.jsonl`       (`combat_outcome`, for Risk Gate + Synergy Head v3)
  - `card_choices_<char>.jsonl`  (3-choose-1 + skip, for Human Pairwise Draft Ranker)
  - `manifest.json`              (exact filtering & deck reconstruction audit)

Strict hygiene filters:
  - `len(players) == 1`, `game_mode == "standard"`, `not is_custom_game`,
    `not was_abandoned`, `build_id == target_build_id`, no `modifiers`.
  - Official 6 characters only (`IRONCLAD`, `SILENT`, `DEFECT`, `REGENT`, `NECROBINDER`, `FOOL`).
  - Zero modded cards/relics/keys (rejects `save_dict_`, `BaseLib`, `-` mod prefixes,
    or any card/relic ID missing from `catalog_<build_id>.json`).
"""

from __future__ import annotations

import argparse
import collections
import gzip
import json
import os
import time
from typing import Any, Dict, List, Optional, Set, Tuple

OFFICIAL_CHARS: Tuple[str, ...] = (
    "IRONCLAD",
    "SILENT",
    "DEFECT",
    "REGENT",
    "NECROBINDER",
    "FOOL",
)

STARTER_DECKS: Dict[str, List[str]] = {
    "IRONCLAD": ["STRIKE_IRONCLAD"] * 5 + ["DEFEND_IRONCLAD"] * 4 + ["BASH"],
    "SILENT": ["STRIKE_SILENT"] * 5 + ["DEFEND_SILENT"] * 5 + ["NEUTRALIZE", "SURVIVOR"],
    "DEFECT": ["STRIKE_DEFECT"] * 4 + ["DEFEND_DEFECT"] * 4 + ["ZAP", "DUALCAST"],
    "REGENT": ["STRIKE_REGENT"] * 4 + ["DEFEND_REGENT"] * 4 + ["FALLING_STAR", "VENERATE"],
    "NECROBINDER": ["STRIKE_NECROBINDER"] * 4 + ["DEFEND_NECROBINDER"] * 4 + ["BODYGUARD", "UNLEASH"],
    "FOOL": ["STRIKE_FOOL"] * 5 + ["DEFEND_FOOL"] * 4 + ["FOOLISH_SHOT"],
}

STARTER_RELICS: Dict[str, str] = {
    "IRONCLAD": "BURNING_BLOOD",
    "SILENT": "RING_OF_THE_SNAKE",
    "DEFECT": "CRACKED_CORE",
    "REGENT": "DIVINE_RIGHT",
    "NECROBINDER": "BOUND_PHYLACTERY",
    "FOOL": "SONG_BOW",
}


def _strip_prefix(val: Any, prefix: str) -> str:
    s = str(val or "").strip().upper()
    if s.startswith(prefix):
        s = s[len(prefix):]
    return s


def _norm_card_obj(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    cid = _strip_prefix(raw.get("id"), "CARD.")
    if not cid or "-" in cid:
        return None
    upg = int(raw.get("current_upgrade_level") or 0) > 0 or bool(raw.get("upgraded"))
    out: Dict[str, Any] = {"id": cid, "upgraded": upg}
    ench = raw.get("enchantment")
    if isinstance(ench, dict):
        eid = _strip_prefix(ench.get("id"), "ENCHANTMENT.")
        if eid and "-" not in eid:
            out["enchantment"] = {"id": eid, "amount": int(ench.get("amount") or 1)}
    return out


def _remove_one_card(deck: List[Dict[str, Any]], cid: str) -> bool:
    for i, c in enumerate(deck):
        if c["id"] == cid and not c.get("upgraded"):
            deck.pop(i)
            return True
    for i, c in enumerate(deck):
        if c["id"] == cid:
            deck.pop(i)
            return True
    return False


def _upgrade_one_card(deck: List[Dict[str, Any]], cid: str) -> bool:
    for c in deck:
        if c["id"] == cid and not c.get("upgraded"):
            c["upgraded"] = True
            return True
    return False


def _downgrade_one_card(deck: List[Dict[str, Any]], cid: str) -> bool:
    for c in deck:
        if c["id"] == cid and c.get("upgraded"):
            c["upgraded"] = False
            return True
    return False


def _enchant_one_card(deck: List[Dict[str, Any]], cid: str, ench_id: str, amt: int = 1) -> bool:
    for c in deck:
        if c["id"] == cid and "enchantment" not in c:
            c["enchantment"] = {"id": ench_id, "amount": amt}
            return True
    for c in deck:
        if c["id"] == cid:
            c["enchantment"] = {"id": ench_id, "amount": amt}
            return True
    return False


def _estimate_post_combat_heal(relics: List[str], room_type: str, hp_before: int, max_hp: int, hp_after: int, hp_healed_field: int) -> int:
    """
    Estimate post-combat heal included in `hp_healed` so `combat_hp_loss` reflects
    actual damage taken (matching `headless_sampler.py`). Note Spire Codex directly
    provides `damage_taken` per combat, which is already pre-heal!
    """
    if hp_healed_field > 0:
        return int(hp_healed_field)
    est = 0
    if "BURNING_BLOOD" in relics:
        est += 6
    elif "BLACK_BLOOD" in relics:
        est += 12
    if "MEAT_ON_THE_BONE" in relics and hp_after > 0 and hp_after <= max_hp * 0.5:
        est += 12
    return est


def _load_catalog_sets(catalog_path: str) -> Tuple[Set[str], Set[str]]:
    with open(catalog_path, "r", encoding="utf-8") as fp:
        cat = json.load(fp)
    valid_cards = {str(c.get("id") or "").upper() for c in (cat.get("cards") or []) if isinstance(c, dict)}
    valid_relics = {str(r.get("id") or "").upper() for r in (cat.get("relics") or []) if isinstance(r, dict)}
    return valid_cards, valid_relics


def _is_clean_vanilla_run(
    run: Dict[str, Any],
    build_id: str,
    valid_cards: Set[str],
    valid_relics: Set[str],
    drops: collections.Counter,
) -> Optional[str]:
    if run.get("build_id") != build_id:
        drops["wrong_build"] += 1
        return None
    players = run.get("players") or []
    if len(players) != 1:
        drops["multiplayer"] += 1
        return None
    if run.get("game_mode") != "standard" or run.get("is_custom_game"):
        drops["non_standard"] += 1
        return None
    if run.get("was_abandoned"):
        drops["abandoned"] += 1
        return None
    if run.get("modifiers"):
        drops["modifiers"] += 1
        return None
    p = players[0]
    ch = _strip_prefix(p.get("character"), "CHARACTER.")
    if ch not in OFFICIAL_CHARS:
        drops["unofficial_char"] += 1
        return None
    # Check player deck/relics for modded artifacts
    raw_p = json.dumps(p)
    if "save_dict_" in raw_p or "BaseLib" in raw_p:
        drops["modded_marker"] += 1
        return None
    for c in (p.get("deck") or []):
        cid = _strip_prefix(c.get("id"), "CARD.") if isinstance(c, dict) else ""
        if not cid or "-" in cid or cid not in valid_cards:
            drops["unknown_card"] += 1
            return None
    for rl in (p.get("relics") or []):
        rid = _strip_prefix(rl.get("id"), "RELIC.") if isinstance(rl, dict) else ""
        if not rid or "-" in rid or rid not in valid_relics:
            drops["unknown_relic"] += 1
            return None
    mph = run.get("map_point_history") or []
    if not isinstance(mph, list) or not mph:
        drops["empty_mph"] += 1
        return None
    return ch


def _deck_snapshot(deck: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [dict(c) for c in deck]


def convert_export(
    input_gz: str,
    catalog_path: str,
    out_dir: str,
    build_id: str = "v0.115.0",
    max_runs: int = 0,
    policy_tag: str = "spire_codex_human_v0115",
) -> Dict[str, Any]:
    t0 = time.monotonic()
    valid_cards, valid_relics = _load_catalog_sets(catalog_path)
    os.makedirs(out_dir, exist_ok=True)

    combat_fps = {ch: open(os.path.join(out_dir, f"combats_{ch.lower()}.jsonl"), "w", encoding="utf-8") for ch in OFFICIAL_CHARS}
    choice_fps = {ch: open(os.path.join(out_dir, f"card_choices_{ch.lower()}.jsonl"), "w", encoding="utf-8") for ch in OFFICIAL_CHARS}

    drops: collections.Counter = collections.Counter()
    kept_runs: collections.Counter = collections.Counter()
    kept_wins: collections.Counter = collections.Counter()
    combat_counts: collections.Counter = collections.Counter()
    choice_counts: collections.Counter = collections.Counter()
    deck_exact_matches = 0
    deck_total_checked = 0
    deck_size_diff_sum = 0
    seen_hashes: Set[str] = set()
    total_lines = 0

    try:
        with gzip.open(input_gz, "rt", encoding="utf-8") as fp:
            for line in fp:
                total_lines += 1
                run = json.loads(line)
                ch = _is_clean_vanilla_run(run, build_id, valid_cards, valid_relics, drops)
                if ch is None:
                    continue
                rhash = str(run.get("run_hash") or run.get("seed") or total_lines)
                if rhash in seen_hashes:
                    drops["duplicate_hash"] += 1
                    continue
                seen_hashes.add(rhash)

                # Guard against modded entries inside map_point_history
                mph = run["map_point_history"]
                raw_mph = json.dumps(mph)
                if "save_dict_" in raw_mph or "BaseLib" in raw_mph:
                    drops["modded_mph"] += 1
                    continue

                p = run["players"][0]
                asc = int(run.get("ascension") or 0)
                win = bool(run.get("win"))
                acts_list = run.get("acts") or []
                acts_reached = len(mph)
                run_floors_reached = sum(len(a) for a in mph if isinstance(a, list))
                run_acts_cleared = 3 if win else max(0, acts_reached - 1)
                seed_id = f"sc_{str(run.get('seed') or rhash)}_{rhash[:8]}"

                deck: List[Dict[str, Any]] = [{"id": cid, "upgraded": False} for cid in STARTER_DECKS[ch]]
                if asc >= 5:
                    # STS2 v0.115.0 adds Ascender's Bane starting at Ascension 5 (verified 0/45 at A4, 30/30 at A5).
                    deck.append({"id": "ASCENDERS_BANE", "upgraded": False})
                relics: List[str] = [STARTER_RELICS[ch]]

                run_combats: List[Dict[str, Any]] = []
                run_choices: List[Dict[str, Any]] = []
                modded_in_node = False
                floor_idx = 0

                for act_i, act_nodes in enumerate(mph):
                    if not isinstance(act_nodes, list):
                        continue
                    act_num = act_i + 1
                    for node in act_nodes:
                        floor_idx += 1
                        if not isinstance(node, dict):
                            continue
                        pss = node.get("player_stats") or []
                        if not pss or not isinstance(pss[0], dict):
                            continue
                        ps = pss[0]
                        rooms = node.get("rooms") or []
                        rm0 = rooms[0] if (rooms and isinstance(rooms[0], dict)) else {}
                        rm_type = str(rm0.get("room_type") or node.get("map_point_type") or "").lower()

                        hp_after = int(ps.get("current_hp") or 0)
                        max_hp = max(1, int(ps.get("max_hp") or 70))
                        dmg_taken = max(0, int(ps.get("damage_taken") or 0))
                        hp_healed = max(0, int(ps.get("hp_healed") or 0))
                        gold = max(0, int(ps.get("current_gold") or 0))
                        hp_before = min(max_hp, max(1, hp_after + dmg_taken - hp_healed))
                        pots_used_raw = ps.get("potion_used") or []
                        pots_used = [_strip_prefix(x, "POTION.") for x in pots_used_raw if isinstance(x, str)]

                        # Record combat BEFORE applying post-combat deck/relic rewards!
                        if rm_type in ("monster", "elite", "boss"):
                            enc_id = _strip_prefix(rm0.get("model_id"), "ENCOUNTER.")
                            turns = max(1, int(rm0.get("turns_taken") or 1))
                            died = hp_after <= 0
                            # Ensure combat_hp_loss is faithful pre-heal damage taken
                            hp_loss = min(hp_before, dmg_taken) if died else dmg_taken
                            run_combats.append({
                                "record_type": "combat_outcome",
                                "schema_ver": "1.0.0",
                                "build_id": build_id,
                                "seed": seed_id,
                                "character": ch,
                                "ascension": asc,
                                "policy_tag": policy_tag,
                                "act": act_num,
                                "floor": floor_idx,
                                "room_type": rm_type,
                                "encounter_id": enc_id,
                                "enemies": [{"id": _strip_prefix(m, "MONSTER.")} for m in (rm0.get("monster_ids") or []) if isinstance(m, str)],
                                "hp_before": hp_before,
                                "max_hp": max_hp,
                                "hp_after": hp_after,
                                "raw_hp_delta": hp_before - hp_after,
                                "post_combat_heal_est": _estimate_post_combat_heal(relics, rm_type, hp_before, max_hp, hp_after, hp_healed),
                                "combat_hp_loss": hp_loss,
                                "potions_before": list(pots_used),
                                "potions_used": pots_used,
                                "used_any_potion": bool(pots_used),
                                "turns": turns,
                                "died": died,
                                "gold": gold,
                                "deck": _deck_snapshot(deck),
                                "relics": list(relics),
                                "run_won": win,
                                "run_acts_cleared": run_acts_cleared,
                                "run_floors_reached": run_floors_reached,
                            })

                        # Record card_choices on combat rewards BEFORE mutating deck
                        cchoices = ps.get("card_choices")
                        if rm_type in ("monster", "elite", "boss") and isinstance(cchoices, list) and len(cchoices) >= 2:
                            cands: List[Dict[str, Any]] = []
                            picked_idx = -1
                            bad_cc = False
                            for ci, item in enumerate(cchoices):
                                if not isinstance(item, dict):
                                    bad_cc = True
                                    break
                                cobj = _norm_card_obj(item.get("card"))
                                if cobj is None or cobj["id"] not in valid_cards:
                                    bad_cc = True
                                    break
                                cands.append(cobj)
                                if item.get("was_picked"):
                                    picked_idx = ci
                            if bad_cc:
                                modded_in_node = True
                                break
                            # Keep valid single-pick or skip (-1) reward screens
                            if len(cands) >= 2 and hp_after > 0:
                                run_choices.append({
                                    "seed": seed_id,
                                    "character": ch,
                                    "ascension": asc,
                                    "act": act_num,
                                    "floor": floor_idx,
                                    "room_type": rm_type,
                                    "hp": hp_after,
                                    "max_hp": max_hp,
                                    "gold": gold,
                                    "deck": _deck_snapshot(deck),
                                    "relics": list(relics),
                                    "candidates": cands,
                                    "picked_idx": picked_idx,
                                    "run_won": win,
                                    "run_acts_cleared": run_acts_cleared,
                                    "run_floors_reached": run_floors_reached,
                                })

                        # Apply post-node deck & relic mutations
                        for cg in (ps.get("cards_gained") or []):
                            if not isinstance(cg, dict):
                                continue
                            cobj = _norm_card_obj(cg)
                            if cobj is None or cobj["id"] not in valid_cards:
                                modded_in_node = True
                                break
                            deck.append(cobj)
                        if modded_in_node:
                            break
                        for cr in (ps.get("cards_removed") or []):
                            if isinstance(cr, dict):
                                cid = _strip_prefix(cr.get("id"), "CARD.")
                                _remove_one_card(deck, cid)
                        for ct in (ps.get("cards_transformed") or []):
                            if not isinstance(ct, dict):
                                continue
                            orig = ct.get("original_card")
                            fin = ct.get("final_card")
                            if isinstance(orig, dict):
                                _remove_one_card(deck, _strip_prefix(orig.get("id"), "CARD."))
                            cobj = _norm_card_obj(fin)
                            if cobj is not None and cobj["id"] in valid_cards:
                                deck.append(cobj)
                        for cu in (ps.get("upgraded_cards") or []):
                            if isinstance(cu, str):
                                _upgrade_one_card(deck, _strip_prefix(cu, "CARD."))
                        for cd in (ps.get("downgraded_cards") or []):
                            if isinstance(cd, str):
                                _downgrade_one_card(deck, _strip_prefix(cd, "CARD."))
                        for ce in (ps.get("cards_enchanted") or []):
                            if isinstance(ce, dict) and isinstance(ce.get("card"), dict):
                                c_id = _strip_prefix(ce["card"].get("id"), "CARD.")
                                ench_raw = ce.get("enchantment") or (ce["card"].get("enchantment") or {}).get("id")
                                eid = _strip_prefix(ench_raw, "ENCHANTMENT.")
                                amt = int((ce["card"].get("enchantment") or {}).get("amount") or 1)
                                if eid and "-" not in eid:
                                    _enchant_one_card(deck, c_id, eid, amt)

                        for rc in (ps.get("relic_choices") or []):
                            if isinstance(rc, dict) and rc.get("was_picked"):
                                rid = _strip_prefix(rc.get("choice"), "RELIC.")
                                if rid in valid_relics and rid not in relics:
                                    relics.append(rid)
                        for br in (ps.get("bought_relics") or []):
                            if isinstance(br, str):
                                rid = _strip_prefix(br, "RELIC.")
                                if rid in valid_relics and rid not in relics:
                                    relics.append(rid)
                        for rr in (ps.get("relics_removed") or []):
                            if isinstance(rr, str):
                                rid = _strip_prefix(rr, "RELIC.")
                                if rid in relics:
                                    relics.remove(rid)
                    if modded_in_node:
                        break

                if modded_in_node:
                    drops["modded_node"] += 1
                    continue

                # Deck reconstruction fidelity check against final `players[0]["deck"]`
                actual_cnt = collections.Counter(_strip_prefix(c.get("id"), "CARD.") for c in (p.get("deck") or []))
                recon_cnt = collections.Counter(c["id"] for c in deck)
                deck_total_checked += 1
                if actual_cnt == recon_cnt:
                    deck_exact_matches += 1
                deck_size_diff_sum += abs(sum(actual_cnt.values()) - sum(recon_cnt.values()))

                cfp = combat_fps[ch]
                for rec in run_combats:
                    cfp.write(json.dumps(rec, ensure_ascii=False) + "\n")
                rfp = choice_fps[ch]
                for rec in run_choices:
                    rfp.write(json.dumps(rec, ensure_ascii=False) + "\n")

                kept_runs[ch] += 1
                if win:
                    kept_wins[ch] += 1
                combat_counts[ch] += len(run_combats)
                choice_counts[ch] += len(run_choices)

                if max_runs > 0 and sum(kept_runs.values()) >= max_runs:
                    break
    finally:
        for fp in combat_fps.values():
            fp.close()
        for fp in choice_fps.values():
            fp.close()

    elapsed = round(time.monotonic() - t0, 2)
    manifest = {
        "build_id": build_id,
        "policy_tag": policy_tag,
        "input_gz": os.path.abspath(input_gz),
        "elapsed_sec": elapsed,
        "total_lines_scanned": total_lines,
        "kept_runs_total": sum(kept_runs.values()),
        "kept_wins_total": sum(kept_wins.values()),
        "kept_runs_by_char": dict(kept_runs),
        "kept_wins_by_char": dict(kept_wins),
        "combats_by_char": dict(combat_counts),
        "card_choices_by_char": dict(choice_counts),
        "drops": dict(drops),
        "deck_exact_match_rate": round(deck_exact_matches / max(1, deck_total_checked), 4),
        "deck_avg_abs_size_diff": round(deck_size_diff_sum / max(1, deck_total_checked), 3),
    }
    mp = os.path.join(out_dir, "manifest.json")
    with open(mp, "w", encoding="utf-8") as fp:
        json.dump(manifest, fp, indent=2, ensure_ascii=False)
    print(json.dumps(manifest, indent=2, ensure_ascii=False))
    return manifest


def main() -> None:
    ap = argparse.ArgumentParser(description="Convert Spire Codex v0.115.0 bulk JSONL.gz into sts2_auto datasets")
    ap.add_argument("--input", default=".local/external_data/runs-v0.115.0.jsonl.gz")
    ap.add_argument("--catalog", default=".local/catalog_v0.115.0.json")
    ap.add_argument("--out-dir", default=".local/external_data/converted")
    ap.add_argument("--build-id", default="v0.115.0")
    ap.add_argument("--max-runs", type=int, default=0)
    args = ap.parse_args()
    convert_export(
        input_gz=args.input,
        catalog_path=args.catalog,
        out_dir=args.out_dir,
        build_id=args.build_id,
        max_runs=args.max_runs,
    )


if __name__ == "__main__":
    main()

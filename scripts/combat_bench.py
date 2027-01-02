#!/usr/bin/env python3
"""
Act 1-3 balanced pure-combat benchmark powered by real human A10 decks from Spire Codex
and Sts2Headless `set_player` + `enter_room` airdrop.

Subcommands:
  build  Reconstruct exact pre-combat decks (cards, upgrades, enchantments), relics, and
         HP from Spire Codex JSONL.gz using `convert_spire_codex.py`'s per-floor replay,
         and sample a balanced 6-class x 3-act x 3-room_type JSONL benchmark.
  run    Replay every benchmark scenario in parallel via Sts2Headless `set_player` +
         `enter_room` using `sts2_auto`'s combat engine (pure heuristic by default,
         optional `--combat-value` / `--risk-gate`), and compare against human outcomes.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import gzip
import hashlib
import io
import json
import os
import select
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from scripts import convert_spire_codex as csc
from scripts import headless_sampler as hs
from sts2_auto.core import combat_engine as ce
from sts2_auto.state import reset_run_history, set_log_options
from scripts.headless_auditor import CombatAuditTracker, format_samples_by_code, summarize_findings

DEFAULT_INPUT = os.path.join(REPO_ROOT, ".local", "external_data", "runs-v0.115.0.jsonl.gz")
DEFAULT_CATALOG = os.path.join(REPO_ROOT, ".local", "catalog_v0.115.0.json")
DEFAULT_BENCH = os.path.join(REPO_ROOT, ".local", "benchmarks", "combat_bench_v0.115.0.jsonl")
DEFAULT_DLL = os.path.join(
    REPO_ROOT, ".local", "sim_vendor", "sts2-cli", "src", "Sts2Headless", "bin", "Release", "net9.0", "Sts2Headless.dll"
)

CHAR_ORDER = ("IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER", "FOOL")
ROOM_QUOTAS = {"monster": 5, "elite": 4, "boss": 3}  # default 12 per (char, act) -> 216 total


def _det_hash(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


def _load_valid_ids(catalog_path: str) -> Tuple[set, set]:
    with open(catalog_path, "r", encoding="utf-8") as fp:
        cat = json.load(fp)
    cards_raw = cat.get("cards") or {}
    relics_raw = cat.get("relics") or {}
    valid_cards = {
        str(k if isinstance(cards_raw, dict) else k.get("id")).upper()
        for k in cards_raw
    }
    valid_relics = {
        str(k if isinstance(relics_raw, dict) else k.get("id")).upper()
        for k in relics_raw
    }
    return valid_cards, valid_relics


def _load_valid_ench_and_enc(catalog_path: str) -> Tuple[set, set]:
    with open(catalog_path, "r", encoding="utf-8") as fp:
        cat = json.load(fp)
    valid_ench = {
        str(e["id"]).upper()
        for e in (cat.get("enchantments") or [])
        if isinstance(e, dict) and e.get("id")
    }
    valid_enc = set()
    for act in (cat.get("acts") or []):
        if not isinstance(act, dict):
            continue
        for pv in (act.get("pools") or {}).values():
            if not isinstance(pv, list):
                continue
            for item in pv:
                eid = item.get("id") if isinstance(item, dict) else item
                if eid:
                    valid_enc.add(str(eid).replace("ENCOUNTER.", "").upper())
    return valid_ench, valid_enc


def _deck_for_airdrop(deck: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for c in deck:
        entry: Dict[str, Any] = {"id": c["id"], "upgraded": bool(c.get("upgraded"))}
        if isinstance(c.get("enchantment"), dict) and c["enchantment"].get("id"):
            entry["enchantment"] = {
                "id": str(c["enchantment"]["id"]).upper(),
                "amount": int(c["enchantment"].get("amount") or 1),
            }
        if isinstance(c.get("props"), dict) and c["props"].get("ints"):
            entry["props"] = c["props"]
        out.append(entry)
    return out


def _deck_has_valid_mad_science_props(deck: List[Dict[str, Any]]) -> bool:
    for c in deck:
        if c.get("id") != "MAD_SCIENCE":
            continue
        ints = (c.get("props") or {}).get("ints") if isinstance(c.get("props"), dict) else None
        if not isinstance(ints, list):
            return False
        pmap = {x.get("name"): x.get("value") for x in ints if isinstance(x, dict)}
        if pmap.get("TinkerTimeType") not in (1, 2, 3):
            return False
    return True


def cmd_build(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    valid_cards, valid_relics = _load_valid_ids(args.catalog)
    valid_ench, valid_enc = _load_valid_ench_and_enc(args.catalog)
    quotas = {
        "monster": int(args.monster_per_cell),
        "elite": int(args.elite_per_cell),
        "boss": int(args.boss_per_cell),
    }
    buckets: Dict[Tuple[str, int, str], List[Tuple[str, Dict[str, Any]]]] = collections.defaultdict(list)
    seen_hashes = set()
    excluded_sids = set()
    for ex_path in (getattr(args, "exclude_bench", None) or []):
        if ex_path and os.path.isfile(ex_path):
            with open(ex_path, "r", encoding="utf-8") as efp:
                for el in efp:
                    el = el.strip()
                    if not el:
                        continue
                    er = json.loads(el)
                    eh = str(er.get("run_hash") or "")
                    if eh:
                        seen_hashes.add(eh)
                        seen_hashes.add(eh[:12])
                    esid = str(er.get("scenario_id") or "")
                    if esid:
                        excluded_sids.add(esid)
    scanned = 0
    exact_runs = 0

    def _buckets_full() -> bool:
        for ch in CHAR_ORDER:
            for act_n in (1, 2, 3):
                for rt, q in quotas.items():
                    # Keep 4x pool before deterministic trim for encounter diversity
                    if len(buckets[(ch, act_n, rt)]) < q * 4:
                        return False
        return True

    with gzip.open(args.input, "rt", encoding="utf-8") as fp:
        for line in fp:
            if not line.strip():
                continue
            scanned += 1
            run = json.loads(line)
            if (
                run.get("build_id") != args.build_id
                or int(run.get("ascension") if run.get("ascension") is not None else -1) != args.ascension
                or run.get("game_mode") != "standard"
                or run.get("is_custom_game")
                or run.get("was_abandoned")
                or run.get("modifiers")
                or len(run.get("players") or []) != 1
            ):
                continue
            p = run["players"][0]
            ch = csc._strip_prefix(p.get("character"), "CHARACTER.")
            if ch not in CHAR_ORDER:
                continue
            rhash = str(run.get("run_hash") or run.get("seed") or scanned)
            if rhash in seen_hashes or rhash[:12] in seen_hashes:
                continue
            seen_hashes.add(rhash)

            mph = run.get("map_point_history") or []
            if not mph:
                continue

            deck: List[Dict[str, Any]] = [{"id": cid, "upgraded": False} for cid in csc.STARTER_DECKS[ch]]
            if args.ascension >= 5:
                deck.append({"id": "ASCENDERS_BANE", "upgraded": False})
            relics: List[str] = [csc.STARTER_RELICS[ch]]
            modded = False
            floor_idx = 0
            run_candidates: List[Dict[str, Any]] = []

            for act_i, act_nodes in enumerate(mph[:3]):
                act_num = act_i + 1
                if not isinstance(act_nodes, list):
                    continue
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
                    pots_used = [csc._strip_prefix(x, "POTION.") for x in (ps.get("potion_used") or []) if isinstance(x, str)]

                    if quotas.get(rm_type, 0) > 0:
                        enc_id = csc._strip_prefix(rm0.get("model_id"), "ENCOUNTER.")
                        scen_id = f"{ch.lower()}_a{act_num}_{rm_type[:3]}_f{floor_idx}_{rhash[:8]}"
                        if (
                            enc_id
                            and "-" not in enc_id
                            and (not valid_enc or enc_id.upper() in valid_enc)
                            and scen_id not in excluded_sids
                            and _deck_has_valid_mad_science_props(deck)
                            and len(buckets[(ch, act_num, rm_type)]) < quotas[rm_type] * 4
                        ):
                            run_candidates.append({
                                "scenario_id": scen_id,
                                "seed": f"bench_{rhash[:10]}_f{floor_idx}",
                                "run_hash": rhash[:12],
                                "character": ch,
                                "ascension": int(args.ascension),
                                "act": act_num,
                                "floor": floor_idx,
                                "room_type": rm_type,
                                "encounter_id": enc_id,
                                "hp_before": hp_before,
                                "max_hp": max_hp,
                                "gold": gold,
                                "deck": _deck_for_airdrop(deck),
                                "relics": list(relics),
                                "human_hp_loss": min(hp_before, dmg_taken) if hp_after <= 0 else dmg_taken,
                                "human_turns": max(1, int(rm0.get("turns_taken") or 1)),
                                "human_died": hp_after <= 0,
                                "human_used_potion": bool(pots_used),
                                "run_won": bool(run.get("win")),
                            })

                    for cg in (ps.get("cards_gained") or []):
                        if not isinstance(cg, dict):
                            continue
                        cobj = csc._norm_card_obj(cg)
                        if cobj is None or cobj["id"] not in valid_cards:
                            modded = True
                            break
                        deck.append(cobj)
                    if modded:
                        break
                    for cr in (ps.get("cards_removed") or []):
                        if isinstance(cr, dict):
                            csc._remove_one_card(deck, csc._strip_prefix(cr.get("id"), "CARD."))
                    for ct in (ps.get("cards_transformed") or []):
                        if not isinstance(ct, dict):
                            continue
                        orig = ct.get("original_card")
                        fin = ct.get("final_card")
                        if isinstance(orig, dict):
                            csc._remove_one_card(deck, csc._strip_prefix(orig.get("id"), "CARD."))
                        cobj = csc._norm_card_obj(fin)
                        if cobj is not None and cobj["id"] in valid_cards:
                            deck.append(cobj)
                    for cu in (ps.get("upgraded_cards") or []):
                        if isinstance(cu, str):
                            csc._upgrade_one_card(deck, csc._strip_prefix(cu, "CARD."))
                    for cd in (ps.get("downgraded_cards") or []):
                        if isinstance(cd, str):
                            csc._downgrade_one_card(deck, csc._strip_prefix(cd, "CARD."))
                    for ce_ev in (ps.get("cards_enchanted") or []):
                        if isinstance(ce_ev, dict) and isinstance(ce_ev.get("card"), dict):
                            c_id = csc._strip_prefix(ce_ev["card"].get("id"), "CARD.")
                            ench_raw = ce_ev.get("enchantment") or (ce_ev["card"].get("enchantment") or {}).get("id")
                            eid = csc._strip_prefix(ench_raw, "ENCHANTMENT.")
                            amt = int((ce_ev["card"].get("enchantment") or {}).get("amount") or 1)
                            if eid and "-" not in eid:
                                if valid_ench and eid.upper() not in valid_ench:
                                    modded = True
                                    break
                                csc._enchant_one_card(deck, c_id, eid, amt)
                    if modded:
                        break
                    for rc in (ps.get("relic_choices") or []):
                        if isinstance(rc, dict) and rc.get("was_picked"):
                            rid = csc._strip_prefix(rc.get("choice"), "RELIC.")
                            if rid in valid_relics and rid not in relics:
                                relics.append(rid)
                    for br in (ps.get("bought_relics") or []):
                        if isinstance(br, str):
                            rid = csc._strip_prefix(br, "RELIC.")
                            if rid in valid_relics and rid not in relics:
                                relics.append(rid)
                    for rr in (ps.get("relics_removed") or []):
                        if isinstance(rr, str):
                            rid = csc._strip_prefix(rr, "RELIC.")
                            if rid in relics:
                                relics.remove(rid)
                if modded:
                    break
            if modded:
                continue

            # Keep only 100% exact final-deck matches (when run ended within <= 3 acts)
            if len(mph) <= 3:
                actual_cnt = collections.Counter(csc._strip_prefix(c.get("id"), "CARD.") for c in (p.get("deck") or []))
                recon_cnt = collections.Counter(c["id"] for c in deck)
                if actual_cnt != recon_cnt:
                    continue
            exact_runs += 1

            # Take at most 1 scenario per run per (act, room_type) for maximum run diversity
            picked_keys = set()
            for sc in run_candidates:
                k = (sc["character"], sc["act"], sc["room_type"])
                if k in picked_keys:
                    continue
                picked_keys.add(k)
                h = _det_hash(f"{args.salt}:{sc['scenario_id']}")
                buckets[k].append((h, sc))

            if scanned % 1000 == 0 and _buckets_full():
                break

    selected: List[Dict[str, Any]] = []
    missing_cells = []
    for ch in CHAR_ORDER:
        for act_n in (1, 2, 3):
            for rt, q in quotas.items():
                pool = buckets[(ch, act_n, rt)]
                pool.sort(key=lambda x: x[0])
                # Prefer unique encounter_id diversity in first pass, then fill
                chosen: List[Dict[str, Any]] = []
                seen_enc = set()
                rest: List[Dict[str, Any]] = []
                for _h, sc in pool:
                    if sc["encounter_id"] not in seen_enc and len(chosen) < q:
                        seen_enc.add(sc["encounter_id"])
                        chosen.append(sc)
                    else:
                        rest.append(sc)
                for sc in rest:
                    if len(chosen) >= q:
                        break
                    chosen.append(sc)
                selected.extend(chosen)
                if len(chosen) < q:
                    missing_cells.append((ch, act_n, rt, len(chosen), q))

    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as out:
        for sc in selected:
            out.write(json.dumps(sc, ensure_ascii=False) + "\n")

    print(
        f"[combat_bench build] scanned={scanned} exact_runs={exact_runs} "
        f"selected={len(selected)} missing={missing_cells} wall={time.monotonic()-t0:.1f}s -> {args.output}"
    )
    return 0


_W_SIM: Optional[subprocess.Popen] = None
_W_HYDRATOR: Optional[hs.CatalogHydrator] = None
_W_DLL: str = DEFAULT_DLL
_W_TIMEOUT: float = 20.0
_W_AUDIT_ANOMALIES: bool = False
_W_USE_POTIONS: bool = False


def _init_worker(
    dll_path: str,
    catalog_path: str,
    env_overrides: Dict[str, str],
    timeout_sec: float = 20.0,
    audit_anomalies: bool = False,
    use_potions: bool = False,
) -> None:
    global _W_HYDRATOR, _W_DLL, _W_TIMEOUT, _W_AUDIT_ANOMALIES, _W_USE_POTIONS
    for k, v in env_overrides.items():
        os.environ[k] = v
    set_log_options(stream=io.StringIO(), write_files=False)
    _W_DLL = dll_path
    _W_HYDRATOR = hs.CatalogHydrator(catalog_path)
    _W_TIMEOUT = max(2.0, float(timeout_sec))
    _W_AUDIT_ANOMALIES = bool(audit_anomalies)
    _W_USE_POTIONS = bool(use_potions)


def _close_sim() -> None:
    global _W_SIM
    if _W_SIM is not None:
        try:
            _W_SIM.stdin.write('{"cmd":"quit"}\n')
            _W_SIM.stdin.flush()
        except Exception:
            pass
        try:
            _W_SIM.kill()
            _W_SIM.wait(timeout=2)
        except Exception:
            pass
        _W_SIM = None


def _readline_timeout(sim: subprocess.Popen, timeout_sec: float) -> str:
    fd = sim.stdout.fileno()
    rlist, _, _ = select.select([fd], [], [], timeout_sec)
    if not rlist:
        raise TimeoutError(f"Sts2Headless read timeout after {timeout_sec:.1f}s")
    line = sim.stdout.readline()
    if not line:
        raise RuntimeError("Sts2Headless EOF")
    return line


def _get_sim() -> subprocess.Popen:
    global _W_SIM
    if _W_SIM is None or _W_SIM.poll() is not None:
        _W_SIM = subprocess.Popen(
            ["dotnet", _W_DLL],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        # Consume ready banner
        deadline = time.monotonic() + _W_TIMEOUT
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("Sts2Headless ready banner timeout")
            line = _readline_timeout(_W_SIM, rem)
            if line.strip().startswith("{"):
                break
    return _W_SIM


def _sim_send(sim: subprocess.Popen, obj: Dict[str, Any], deadline: Optional[float] = None) -> Dict[str, Any]:
    sim.stdin.write(json.dumps(obj) + "\n")
    sim.stdin.flush()
    end = time.monotonic() + _W_TIMEOUT if deadline is None else min(deadline, time.monotonic() + _W_TIMEOUT)
    while True:
        rem = end - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"Sts2Headless timeout on cmd={obj.get('cmd')} action={obj.get('action')}")
        line = _readline_timeout(sim, rem)
        s = line.strip()
        if s.startswith("{"):
            return json.loads(s)


def _run_one_scenario(sc: Dict[str, Any]) -> Dict[str, Any]:
    t0 = time.monotonic()
    ch = sc["character"]
    ch_title = ch.title()
    reset_run_history(preserve_config=False)
    steps = 0
    decision_turns = 0
    turn_calc_sec = 0.0
    last_round = 1
    cards_played_this_turn = 0
    attacks_played_this_turn = 0
    last_played_card_id = ""
    last_hand_ids: List[str] = []
    last_combat_adapted: Optional[Dict[str, Any]] = None
    potions_used_log: List[str] = []
    max_steps = 220
    audit_tracker = (
        CombatAuditTracker(context={
            "scenario_id": sc["scenario_id"],
            "character": ch,
            "encounter_id": sc["encounter_id"],
            "room_type": sc["room_type"],
        })
        if _W_AUDIT_ANOMALIES
        else None
    )

    try:
        sim = _get_sim()
        r0 = _sim_send(sim, {"cmd": "start_run", "character": ch, "ascension": int(sc["ascension"]), "seed": sc["seed"]})
        if r0.get("type") == "error":
            return {"scenario_id": sc["scenario_id"], "error": f"start_run: {r0.get('message')}"}
        sp_pots = list(sc.get("potions") or []) if _W_USE_POTIONS else []
        sp = _sim_send(sim, {
            "cmd": "set_player",
            "hp": int(sc["hp_before"]),
            "max_hp": int(sc["max_hp"]),
            "gold": int(sc.get("gold") or 0),
            "relics": list(sc.get("relics") or []),
            "deck": list(sc.get("deck") or []),
            "potions": sp_pots,
        })
        if sp.get("type") == "error":
            return {"scenario_id": sc["scenario_id"], "error": f"set_player: {sp.get('message')}"}
        state = _sim_send(sim, {
            "cmd": "enter_room",
            "type": sc["room_type"],
            "encounter": sc["encounter_id"],
        })
        if state.get("type") == "error":
            return {"scenario_id": sc["scenario_id"], "error": f"enter_room: {state.get('message')}"}

        died = False
        won_combat = False
        while steps < max_steps:
            steps += 1
            dec = state.get("decision")
            if dec == "game_over":
                died = True
                break
            if dec in ("rewards", "map_select", "rest_site", "shop", "event_choice"):
                won_combat = True
                break
            if dec == "card_reward":
                enemies = state.get("enemies") or []
                alive_en = [e for e in enemies if int(e.get("hp") or 0) > 0]
                if not alive_en:
                    won_combat = True
                    break
                state = _sim_send(sim, {"cmd": "action", "action": "skip_card_reward"})
                continue
            if dec == "combat_play":
                r_num = int(state.get("round") or 1)
                if r_num != last_round:
                    last_round = r_num
                    cards_played_this_turn = 0
                    attacks_played_this_turn = 0
                    last_played_card_id = ""
                adapted, ent_to_idx = hs.adapt_combat_state(
                    state,
                    _W_HYDRATOR,
                    ch_title,
                    int(sc["ascension"]),
                    sc["seed"],
                    "v0.115.0",
                    cards_played_this_turn=cards_played_this_turn,
                    attacks_played_this_turn=attacks_played_this_turn,
                )
                # Sts2Headless `enter_room` keeps RunState at Act 1 Floor 1; restore real scenario metadata.
                adapted["run"]["act"] = int(sc.get("act") or adapted["run"].get("act") or 1)
                adapted["run"]["floor"] = int(sc.get("floor") or adapted["run"].get("floor") or 1)
                hand_list = adapted["player"].get("hand") or []
                last_hand_ids = [str(c.get("id") or "") for c in hand_list]
                last_combat_adapted = adapted
                box: Dict[str, Any] = {"called": False, "next": None, "err": None, "act": "", "card": None}
                bdet: Optional[Dict[str, Any]] = {} if audit_tracker is not None else None
                draw_cnt_before = int(adapted["player"].get("draw_pile_count") or len(adapted["player"].get("draw_pile") or []))
                hp_before_step = int(adapted["player"].get("hp") or 0)
                has_slow_step = any(ce.enemy_has_status_present(e, "SLOW") for e in ((adapted.get("battle") or {}).get("enemies") or []))
                has_art_step = any(ce.get_enemy_status_amount(e, "ARTIFACT") > 0 for e in ((adapted.get("battle") or {}).get("enemies") or []))

                def _post(payload: Dict[str, Any]) -> Dict[str, Any]:
                    nonlocal cards_played_this_turn, attacks_played_this_turn, last_played_card_id
                    box["called"] = True
                    act = payload.get("action")
                    box["act"] = str(act or "")
                    if act == "play_card":
                        c_idx = int(payload.get("card_index", 0))
                        sim_args: Dict[str, Any] = {"card_index": c_idx}
                        tgt = payload.get("target")
                        if tgt is not None and tgt in ent_to_idx:
                            sim_args["target_index"] = ent_to_idx[tgt]
                        elif ent_to_idx:
                            co = next((c for c in hand_list if int(c.get("index", -1)) == c_idx), None)
                            if co and co.get("target_type") == "AnyEnemy":
                                sim_args["target_index"] = 0
                        resp = _sim_send(sim, {"cmd": "action", "action": "play_card", "args": sim_args})
                        if resp.get("type") == "error":
                            box["err"] = resp.get("message")
                            return {"status": "error", "error": resp.get("message", "play_card_error")}
                        co = next((c for c in hand_list if int(c.get("index", -1)) == c_idx), None)
                        box["card"] = co
                        cards_played_this_turn += 1
                        if co:
                            last_played_card_id = str(co.get("id") or "")
                            if co.get("type") == "Attack":
                                attacks_played_this_turn += 1
                                if audit_tracker is not None:
                                    audit_tracker.note_attack_played(r_num)
                        box["next"] = resp
                        return {"status": "ok"}
                    if act == "use_potion":
                        slot = int(payload.get("slot", 0))
                        sim_args = {"potion_index": slot}
                        tgt = payload.get("target")
                        pot_obj = next((p for p in (adapted["player"].get("potions") or []) if int(p.get("slot", -1)) == slot), None)
                        if tgt is not None and tgt in ent_to_idx:
                            sim_args["target_index"] = ent_to_idx[tgt]
                        elif ent_to_idx and pot_obj and pot_obj.get("target_type") == "AnyEnemy":
                            sim_args["target_index"] = 0
                        resp = _sim_send(sim, {"cmd": "action", "action": "use_potion", "args": sim_args})
                        if resp.get("type") == "error":
                            box["err"] = resp.get("message")
                            return {"status": "error", "error": resp.get("message", "use_potion_error")}
                        potions_used_log.append(str((pot_obj or {}).get("id") or "POTION"))
                        last_played_card_id = str((pot_obj or {}).get("id") or "")
                        box["next"] = resp
                        return {"status": "ok"}
                    if act == "end_turn":
                        last_played_card_id = ""
                        resp = _sim_send(sim, {"cmd": "action", "action": "end_turn"})
                        box["next"] = resp
                        return {"status": "ok"} if resp.get("type") != "error" else {"status": "error", "error": resp.get("message")}
                    resp = _sim_send(sim, {"cmd": "action", "action": act, "args": {k: v for k, v in payload.items() if k != "action"}})
                    box["next"] = resp
                    return {"status": "ok"} if resp.get("type") != "error" else {"status": "error", "error": resp.get("message")}

                tc0 = time.monotonic()
                ce.handle_combat(adapted, api_post_fn=_post, yield_for_agent=False, allow_proactive_potions=_W_USE_POTIONS, beam_details=bdet)
                turn_calc_sec += time.monotonic() - tc0
                decision_turns += 1
                if box["called"] and box["next"] is not None:
                    state = box["next"]
                else:
                    box["act"] = "end_turn"
                    last_played_card_id = ""
                    state = _sim_send(sim, {"cmd": "action", "action": "end_turn"})
                if audit_tracker is not None:
                    rp_after = state.get("player") or {}
                    draw_cnt_after = int(rp_after.get("draw_pile_count") or len(rp_after.get("draw_pile") or []))
                    next_dec = str(state.get("decision") or "")
                    audit_tracker.record_beam_step(
                        r_num,
                        bdet,
                        hand_list,
                        box["act"] or "end_turn",
                        card_played=box["card"],
                        draw_changed=(draw_cnt_after != draw_cnt_before),
                        hand_grew_unexpectedly=(len(rp_after.get("hand") or []) >= len(hand_list)),
                        has_slow=has_slow_step,
                        has_artifact=has_art_step,
                        hp_before=hp_before_step,
                        hp_after=rp_after.get("hp"),
                        next_decision=next_dec,
                        died=(next_dec == "game_over" and not bool(state.get("victory"))),
                    )
                continue
            if dec == "card_select":
                sel_act, sel_indices = hs.choose_card_select_indices(
                    state,
                    _W_HYDRATOR,
                    character=ch_title,
                    last_played_card_id=last_played_card_id,
                    last_hand_ids=last_hand_ids,
                    last_combat_adapted_state=last_combat_adapted,
                )
                if sel_act == "select_cards" and sel_indices:
                    if audit_tracker is not None and last_played_card_id.upper().removeprefix("CARD.") in hs._DISCARD_TRIGGER_CARDS:
                        cand_cards = state.get("cards") or []
                        sel_set = {int(i) for i in sel_indices}
                        unselected_cards = [c for c in cand_cards if int(c.get("index", -1)) not in sel_set]
                        for _si in sel_indices:
                            _sel = next((c for c in cand_cards if int(c.get("index", -1)) == int(_si)), None)
                            if _sel is not None:
                                audit_tracker.record_discard_choice(_sel, unselected_cards, round_num=last_round)
                    state = _sim_send(sim, {
                        "cmd": "action",
                        "action": "select_cards",
                        "args": {"indices": ",".join(str(i) for i in sel_indices)},
                    })
                else:
                    state = _sim_send(sim, {"cmd": "action", "action": "skip_select"})
                continue
            if dec == "bundle_select":
                state = _sim_send(sim, {"cmd": "action", "action": "select_bundle", "args": {"bundle_index": 0}})
                continue
            state = _sim_send(sim, {"cmd": "action", "action": "proceed"})

        if not died and not won_combat:
            return {"scenario_id": sc["scenario_id"], "error": f"max_steps_exceeded(last_dec={state.get('decision')})"}

        hp_after = 0 if died else max(0, int((state.get("player") or {}).get("hp") or 0))
        bot_hp_loss = int(sc["hp_before"]) if died else max(0, int(sc["hp_before"]) - hp_after)
        result = {
            "scenario_id": sc["scenario_id"],
            "character": ch,
            "act": sc["act"],
            "room_type": sc["room_type"],
            "encounter_id": sc["encounter_id"],
            "hp_before": sc["hp_before"],
            "bot_died": died,
            "bot_hp_loss": bot_hp_loss,
            "bot_turns": last_round,
            "decision_calls": decision_turns,
            "calc_ms": round(turn_calc_sec * 1000.0, 2),
            "wall_sec": round(time.monotonic() - t0, 3),
            "human_died": bool(sc["human_died"]),
            "human_hp_loss": int(sc["human_hp_loss"]),
            "human_turns": int(sc["human_turns"]),
            "human_used_potion": bool(sc["human_used_potion"]),
            "potions_carried": list(sp_pots),
            "potions_used": list(potions_used_log),
            "potions_used_count": len(potions_used_log),
        }
        if _W_AUDIT_ANOMALIES and audit_tracker is not None:
            result["audit_findings"] = audit_tracker.finalize()
        return result
    except Exception as exc:
        _close_sim()
        return {"scenario_id": sc["scenario_id"], "error": f"{type(exc).__name__}: {exc}"}


def _fmt_group(rows: List[Dict[str, Any]], label: str) -> str:
    n = len(rows)
    if n == 0:
        return f"  {label:14s} n=0"
    bw = 100.0 * sum(1 for r in rows if not r["bot_died"]) / n
    hw = 100.0 * sum(1 for r in rows if not r["human_died"]) / n
    bl = sum(r["bot_hp_loss"] for r in rows) / n
    hl = sum(r["human_hp_loss"] for r in rows) / n
    bt = sum(r["bot_turns"] for r in rows) / n
    ht = sum(r["human_turns"] for r in rows) / n
    calls = sum(r["decision_calls"] for r in rows)
    ms_per = sum(r["calc_ms"] for r in rows) / max(1, calls)
    pots_str = ""
    if any(r.get("potions_carried") for r in rows):
        bp = sum(int(r.get("potions_used_count") or 0) for r in rows) / n
        pots_str = f" pot={bp:.2f}"
    return (
        f"  {label:14s} n={n:3d} | bot win={bw:5.1f}% loss={bl:5.1f} t={bt:4.1f}{pots_str} ({ms_per:5.1f}ms/act) "
        f"| human win={hw:5.1f}% loss={hl:5.1f} t={ht:4.1f}"
    )


def cmd_run(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    scenarios: List[Dict[str, Any]] = []
    with open(args.bench, "r", encoding="utf-8") as fp:
        for line in fp:
            if line.strip():
                scenarios.append(json.loads(line))
    if args.limit > 0:
        scenarios = scenarios[: args.limit]

    env_overrides = {
        "STS2_RISK_GATE_ENABLED": "1" if args.risk_gate else "0",
        "STS2_COMBAT_VALUE_ENABLED": "1" if args.combat_value else "0",
        "STS2_CRN_RERANKER_ENABLED": "1" if args.crn_reranker else "0",
        "STS2_CRN_RERANKER_ELITE_BOSS_ONLY": "1" if args.crn_reranker_eb_only else "0",
        "STS2_SYNERGY_HEAD_ENABLED": "0",
        "STS2_DRAFT_RANKER_ENABLED": "0",
        "STS2_ANCIENT_RANKER_ENABLED": "0",
        "STS2_TELEMETRY_ENABLED": "0",
    }
    if args.crn_reranker_path:
        env_overrides["STS2_CRN_RERANKER_PATH"] = args.crn_reranker_path

    ok_rows: List[Dict[str, Any]] = []
    errs: List[Dict[str, Any]] = []
    with concurrent.futures.ProcessPoolExecutor(
        max_workers=int(args.workers),
        initializer=_init_worker,
        initargs=(args.dll, args.catalog, env_overrides, float(args.timeout), bool(args.audit_anomalies), bool(args.use_potions)),
    ) as ex:
        futs = [ex.submit(_run_one_scenario, sc) for sc in scenarios]
        done_cnt = 0
        for fut in concurrent.futures.as_completed(futs):
            res = fut.result()
            done_cnt += 1
            if res.get("error"):
                errs.append(res)
            else:
                ok_rows.append(res)
            if done_cnt % 40 == 0 or done_cnt == len(scenarios):
                print(
                    f"  [progress] {done_cnt}/{len(scenarios)} ok={len(ok_rows)} err={len(errs)} wall={time.monotonic()-t0:.1f}s",
                    flush=True,
                )

    if args.output_jsonl:
        os.makedirs(os.path.dirname(os.path.abspath(args.output_jsonl)), exist_ok=True)
        with open(args.output_jsonl, "w", encoding="utf-8") as out:
            for r in sorted(ok_rows, key=lambda x: x["scenario_id"]):
                out.write(json.dumps(r, ensure_ascii=False) + "\n")

    print(
        f"[combat_bench run] completed={len(ok_rows)}/{len(scenarios)} errors={len(errs)} "
        f"cv={int(args.combat_value)} rg={int(args.risk_gate)} wall={time.monotonic()-t0:.1f}s"
    )
    if errs:
        print("  sample errors:", errs[:5])
    print(_fmt_group(ok_rows, "ALL"))
    nopot = [r for r in ok_rows if not r["human_used_potion"]]
    print(_fmt_group(nopot, "NO_HUMAN_POT"))
    print("  --- By Act ---")
    for a in (1, 2, 3):
        print(_fmt_group([r for r in ok_rows if r["act"] == a], f"Act {a}"))
    print("  --- By Room Type ---")
    for rt in ("monster", "elite", "boss"):
        print(_fmt_group([r for r in ok_rows if r["room_type"] == rt], rt))
    print("  --- By Character ---")
    for ch in CHAR_ORDER:
        print(_fmt_group([r for r in ok_rows if r["character"] == ch], ch))
    if args.audit_anomalies:
        findings = [f for row in ok_rows for f in row.get("audit_findings", [])]
        print(f"  [anomaly audit] {summarize_findings(findings)}")
        for sample in format_samples_by_code(findings, per_code=3):
            print(f"    - {sample}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Balanced Act 1-3 pure-combat benchmark (airdrop via Sts2Headless).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    pb = sub.add_parser("build", help="Build JSONL benchmark from Spire Codex export.")
    pb.add_argument("--input", default=DEFAULT_INPUT)
    pb.add_argument("--catalog", default=DEFAULT_CATALOG)
    pb.add_argument("--output", default=DEFAULT_BENCH)
    pb.add_argument("--build-id", default="v0.115.0")
    pb.add_argument("--ascension", type=int, default=10)
    pb.add_argument("--monster-per-cell", type=int, default=ROOM_QUOTAS["monster"])
    pb.add_argument("--elite-per-cell", type=int, default=ROOM_QUOTAS["elite"])
    pb.add_argument("--boss-per-cell", type=int, default=ROOM_QUOTAS["boss"])
    pb.add_argument("--salt", default="bench_v1")
    pb.add_argument("--exclude-bench", action="append", default=[], help="Repeatable JSONL benchmark path(s) whose run_hash/scenario_id must be excluded")

    pr = sub.add_parser("run", help="Run combat benchmark via Sts2Headless airdrop.")
    pr.add_argument("--bench", default=DEFAULT_BENCH)
    pr.add_argument("--catalog", default=DEFAULT_CATALOG)
    pr.add_argument("--dll", default=DEFAULT_DLL)
    pr.add_argument("--workers", type=int, default=4)
    pr.add_argument("--timeout", type=float, default=15.0)
    pr.add_argument("--limit", type=int, default=0)
    pr.add_argument("--combat-value", action="store_true")
    pr.add_argument("--risk-gate", action="store_true")
    pr.add_argument("--crn-reranker", action="store_true")
    pr.add_argument("--crn-reranker-path", default="")
    pr.add_argument("--crn-reranker-eb-only", action="store_true")
    pr.add_argument("--output-jsonl", default="")
    pr.add_argument("--use-potions", action="store_true", help="Inject scenario carried potions and enable proactive combat potion usage")
    pr.add_argument("--audit-anomalies", action="store_true", help="Print opt-in combat anomaly/invariant audit counts")

    args = ap.parse_args()
    return cmd_build(args) if args.cmd == "build" else cmd_run(args)


if __name__ == "__main__":
    raise SystemExit(main())

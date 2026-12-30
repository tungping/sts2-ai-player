#!/usr/bin/env python3
"""
ExIt Top-K Beam Lookahead Solver & CRN Combat Label Collector (`scripts/fork_exit.py`).

Uses `Sts2Headless` Linux `fork(2)` + fair-play `CombatResampler` (`scripts/fork_rollout.py`)
to evaluate the Top-K distinct first actions surfaced by `combat_engine.beam_search_best_turn_action`
using Common Random Numbers (CRN) across reshuffled unknown draw-pile worlds.

Two modes share the exact same candidate extraction, fair-play gate, and rollout engine:
  - `eval`   (Route A): Paired comparison on `combat_bench*.jsonl` between pure heuristic Beam #1
                        and ExIt Top-K CRN lookahead (0 training). Optionally emits CRN labels too.
  - `labels` (Route B): Runs pure-heuristic baseline fights and forks CRN comparisons at up to
                        `--max-turns-per-fight` non-lethal branch points, emitting de-censored
                        JSONL labels (`win_rate`, `mean_hp_loss`, `mean_hp_loss_if_won`,
                        `paired_vs_beam0`, `turn_snapshot`).

Strict fair-play invariant:
  - Every forked child uses `mode="resample"` (canonical sort + UnstableShuffle + RNG reseed).
  - Never reads hidden draw order or future RNG state; skips guaranteed-lethal turns and
    single-candidate turns to conserve CPU.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import re
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

_PURE_HEURISTIC_ENV_VARS: Tuple[str, ...] = (
    "STS2_RISK_GATE_ENABLED",
    "STS2_COMBAT_VALUE_ENABLED",
    "STS2_CRN_RERANKER_ENABLED",
    "STS2_SYNERGY_HEAD_ENABLED",
    "STS2_DRAFT_RANKER_ENABLED",
    "STS2_ANCIENT_RANKER_ENABLED",
)


def _apply_pure_heuristic_env() -> None:
    """Force pure-heuristic combat rollouts (called from CLI `main()`, never on import)."""
    for env_k in _PURE_HEURISTIC_ENV_VARS:
        os.environ.setdefault(env_k, "0")

from scripts import fork_rollout as fr  # noqa: E402
from scripts import headless_sampler as hs  # noqa: E402
from sts2_auto.core import combat_engine as ce  # noqa: E402
from sts2_auto.core import combat_value as cv  # noqa: E402

DEFAULT_BENCH = os.path.join(PROJECT_DIR, ".local", "benchmarks", "combat_bench_v0.115.0.jsonl")
DEFAULT_CATALOG = os.path.join(PROJECT_DIR, ".local", "catalog_v0.115.0.json")
_A4_CHARS: Tuple[str, ...] = ("IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER", "FOOL")
_A4_EXPECTED_FEATURES: List[str] = list(cv.COMBAT_VALUE_FEATURE_NAMES) + [f"char_{c.lower()}" for c in _A4_CHARS]


def _sigmoid_scalar(x: float) -> float:
    if x >= 0.0:
        z = math.exp(-min(x, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -60.0))
    return z / (1.0 + z)


def _eval_compact_tree(node: Any, feats: List[float]) -> float:
    cur = node
    while isinstance(cur, list):
        cur = cur[2] if feats[cur[0]] <= cur[1] else cur[3]
    return float(cur)


class A4TruncValueEvaluator:
    """Pure-stdlib LightGBM evaluator for A4 rollout-truncation value model `V_theta(s_{t+k})`."""

    def __init__(self, json_path: str) -> None:
        with open(json_path, "r", encoding="utf-8") as fp:
            art = json.load(fp)
        if art.get("schema") != "a4_trunc_value_gbdt_v1":
            raise ValueError(f"Unexpected A4 schema: {art.get('schema')}")
        fnames = list(art.get("feature_names") or [])
        if fnames != _A4_EXPECTED_FEATURES:
            raise ValueError(f"A4 feature_names mismatch (got {len(fnames)}, expected {len(_A4_EXPECTED_FEATURES)})")
        self.trees_died: List[Any] = list(art.get("trees_died") or [])
        self.trees_hp: List[Any] = list(art.get("trees_hp") or [])
        if not self.trees_died or not self.trees_hp:
            raise ValueError("A4 model missing trees_died or trees_hp")
        self.path = json_path

    def convert_raw_trunc_snap(self, raw_snap: Dict[str, Any], base_ctx: Dict[str, Any]) -> Dict[str, Any]:
        pmap: Dict[str, float] = {}
        for pw in (raw_snap.get("player_powers") or []):
            if not isinstance(pw, dict):
                continue
            nk = cv._norm_pid(pw.get("id"))
            if nk:
                pmap[nk] = pmap.get(nk, 0.0) + float(pw.get("amount") or 0.0)
        enemies_out: List[Dict[str, Any]] = []
        for e in (raw_snap.get("enemies") or []):
            if not isinstance(e, dict) or int(e.get("hp") or 0) <= 0:
                continue
            emap: Dict[str, int] = {}
            is_m = False
            for pw in (e.get("powers") or []):
                if not isinstance(pw, dict):
                    continue
                nk = cv._norm_pid(pw.get("id"))
                if nk:
                    emap[nk] = emap.get(nk, 0) + int(pw.get("amount") or 0)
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
        return {
            "act": int(base_ctx.get("act") or 1),
            "floor": int(base_ctx.get("floor") or 1),
            "ascension": int(base_ctx.get("ascension") if base_ctx.get("ascension") is not None else 10),
            "round_num": max(1, int(raw_snap.get("round_num") or 1)),
            "room_type": str(base_ctx.get("room_type") or "elite").lower(),
            "encounter_id": str(base_ctx.get("encounter_id") or ""),
            "hp": int(raw_snap.get("hp") or 0),
            "max_hp": max(1, int(raw_snap.get("max_hp") or 70)),
            "potions_count": int(base_ctx.get("potions_count") or 0),
            "player_powers": pmap,
            "next_turn_block": float(raw_snap.get("block") or 0.0),
            "next_turn_energy_bonus": max(0.0, float(raw_snap.get("energy") or 0.0) - float(raw_snap.get("max_energy") or 3.0)),
            "next_turn_draw_bonus": 0.0,
            "player_stars": float(max(0, int(raw_snap.get("stars") or 0))),
            "orb_count": float(raw_snap.get("orb_count") or 0.0),
            "orb_frost_count": float(raw_snap.get("orb_frost_count") or 0.0),
            "orb_dark_max_evoke": float(raw_snap.get("orb_dark_max_evoke") or 0.0),
            "osty_hp": float(raw_snap.get("osty_hp") or 0.0),
            "enemies": enemies_out,
            "deck_summary": base_ctx.get("deck_summary") or {},
        }

    def score_trunc_snap(self, raw_snap: Dict[str, Any], base_ctx: Dict[str, Any]) -> Tuple[float, float]:
        snap = self.convert_raw_trunc_snap(raw_snap, base_ctx)
        fdict = cv.encode_turn_state_features(**snap)
        vec = cv.turn_features_to_vector(fdict)
        ch = str(base_ctx.get("character") or "").upper()
        vec.extend(1.0 if ch == c else 0.0 for c in _A4_CHARS)
        p_die = _sigmoid_scalar(sum(_eval_compact_tree(t, vec) for t in self.trees_died))
        rem_hp = max(0.0, min(150.0, sum(_eval_compact_tree(t, vec) for t in self.trees_hp)))
        return p_die, rem_hp


def _derive_crn_seeds(scenario_id: str, round_num: int, decision_idx: int, n: int, salt: str = "exit_v1") -> List[int]:
    """Deterministic uint64 CRN seeds derived solely from public scenario/turn identity."""
    seeds: List[int] = []
    for i in range(n):
        h = hashlib.sha256(f"{salt}|{scenario_id}|r{round_num}|d{decision_idx}|{i}".encode("utf-8")).digest()
        seeds.append(int.from_bytes(h[:8], "little") & 0x7FFFFFFFFFFFFFFF or (i + 1))
    return seeds


def _resolve_action_to_sim_cmd(
    payload: Dict[str, Any],
    hand_list: Sequence[Dict[str, Any]],
    ent_to_idx: Dict[str, int],
) -> Dict[str, Any]:
    act = str(payload.get("action") or "")
    if act == "play_card":
        c_idx = int(payload.get("card_index", 0))
        sim_args: Dict[str, Any] = {"card_index": c_idx}
        tgt = payload.get("target")
        if tgt is not None and tgt in ent_to_idx:
            sim_args["target_index"] = int(ent_to_idx[tgt])
        elif ent_to_idx:
            co = next((c for c in hand_list if int(c.get("index", -1)) == c_idx), None)
            if co and co.get("target_type") == "AnyEnemy":
                sim_args["target_index"] = 0
        return {"cmd": "action", "action": "play_card", "args": sim_args}
    if act == "use_potion":
        sim_args = {}
        if payload.get("potion_index") is not None:
            sim_args["potion_index"] = int(payload["potion_index"])
        elif payload.get("slot") is not None:
            sim_args["potion_index"] = int(payload["slot"])
        tgt = payload.get("target")
        if payload.get("target_index") is not None:
            sim_args["target_index"] = int(payload["target_index"])
        elif tgt is not None and tgt in ent_to_idx:
            sim_args["target_index"] = int(ent_to_idx[tgt])
        return {"cmd": "action", "action": "use_potion", "args": sim_args}
    if act == "end_turn":
        return {"cmd": "action", "action": "end_turn"}
    extra = {k: v for k, v in payload.items() if k != "action"}
    return {"cmd": "action", "action": act, "args": extra} if extra else {"cmd": "action", "action": act}


def _candidate_to_sim_cmd(
    cand: Dict[str, Any],
    ent_to_idx: Dict[str, int],
) -> Dict[str, Any]:
    sim_args: Dict[str, Any] = {"card_index": int(cand["card_index"])}
    tgt = cand.get("target")
    if tgt is not None and tgt in ent_to_idx:
        sim_args["target_index"] = int(ent_to_idx[tgt])
    elif cand.get("target_type") == "AnyEnemy" and ent_to_idx:
        sim_args["target_index"] = 0
    return {"cmd": "action", "action": "play_card", "args": sim_args}


def choose_best_candidate_from_rollouts(
    candidates: Sequence[Dict[str, Any]],
    outcomes_by_cand: Sequence[Sequence[fr.RolloutOutcome]],
    *,
    min_win_margin: float = 0.0,
    min_hp_margin: float = 1.0,
) -> Dict[str, Any]:
    """
    Summarize CRN rollouts per candidate and pick winner with conservative flip gating.

    Priority:
      1. Strictly higher win_rate (by > `min_win_margin`) vs beam #0;
      2. On tied win_rate, lower paired `hp_loss` (by <= -`min_hp_margin`) vs beam #0;
      3. Otherwise retain beam #0 (prevents noisy flips on near-ties).
    """
    if not candidates or len(candidates) != len(outcomes_by_cand):
        raise ValueError("candidates and outcomes_by_cand must be non-empty and equal length")

    summaries: List[Dict[str, Any]] = []
    paired_vs_0: List[Dict[str, Any]] = []
    for k, (cand, outs) in enumerate(zip(candidates, outcomes_by_cand)):
        s = fr.summarize_rollouts(outs)
        won_losses = [float(o.hp_loss) for o in outs if o.outcome == "won"]
        mean_loss_won = round(sum(won_losses) / len(won_losses), 3) if won_losses else None
        summaries.append({
            "rank_beam": k,
            "card_index": int(cand["card_index"]),
            "card_id": str(cand.get("card_id") or ""),
            "card_name": str(cand.get("card_name") or ""),
            "upgraded": bool(cand.get("upgraded")),
            "cost": cand.get("cost"),
            "card_type": str(cand.get("card_type") or ""),
            "target_type": str(cand.get("target_type") or ""),
            "target": cand.get("target"),
            "beam_score": float(cand.get("beam_score", 0.0)),
            "est_unblk": int(cand.get("est_unblk", 0)),
            "trace": list(cand.get("trace") or []),
            "n": s["n"],
            "wins": s["wins"],
            "wiped": s["wiped"],
            "a4_truncated": s.get("a4_truncated", 0),
            "aborted": s["aborted"],
            "truncated": s["truncated"],
            "errors": s["errors"],
            "win_rate": s["win_rate"],
            "win_se": s["win_se"],
            "mean_hp_loss": s["mean_hp_loss"],
            "hp_loss_se": s["hp_loss_se"],
            "mean_hp_loss_if_won": mean_loss_won,
            "mean_rounds": s["mean_rounds"],
        })
        if k == 0:
            paired_vs_0.append({"cand_idx": 0, "n": s["n"], "win_delta": 0.0, "hp_loss_delta": 0.0, "hp_loss_se": 0.0, "t": 0.0})
        else:
            d = fr.paired_delta(outcomes_by_cand[0], outs)
            d["cand_idx"] = k
            paired_vs_0.append(d)

    # Best raw CRN candidate (for Route B labels, without conservative flip margin)
    best_raw_idx = max(
        range(len(summaries)),
        key=lambda k: (summaries[k]["win_rate"], -summaries[k]["mean_hp_loss"], -k),
    )

    # Conservative ExIt selection (for Route A online evaluation)
    b0 = summaries[0]
    chosen_idx = 0
    for k in range(1, len(summaries)):
        ck = summaries[k]
        if ck["errors"] > 0 or ck["aborted"] > 0 or ck.get("truncated", 0) > 0:
            continue
        best_c = summaries[chosen_idx]
        if ck["win_rate"] > best_c["win_rate"] + 1e-9:
            if ck["win_rate"] > b0["win_rate"] + min_win_margin + 1e-9:
                chosen_idx = k
        elif abs(ck["win_rate"] - b0["win_rate"]) <= 1e-9 and abs(ck["win_rate"] - best_c["win_rate"]) <= 1e-9:
            if paired_vs_0[k]["hp_loss_delta"] <= -min_hp_margin:
                if chosen_idx == 0 or ck["mean_hp_loss"] < best_c["mean_hp_loss"] - 1e-9:
                    chosen_idx = k

    return {
        "summaries": summaries,
        "paired_vs_beam0": paired_vs_0,
        "best_crn_idx": best_raw_idx,
        "chosen_idx": chosen_idx,
        "flipped_from_beam0": chosen_idx != 0,
    }


_UNSAFE_BATCH_RE = re.compile(
    r"\b(draw|create|discover|choose|put\b|shuffle|search|discard|exhaust|random|shiv|"
    r"transform|upgrade|double|replay|additional time|copy|scry|seek|bounce|return|"
    r"steal|summon|kill|energy|star)\b|into your hand|play the top|add\s+\d+|add\s+a\b"
)

_UNSAFE_BATCH_CARD_IDS = frozenset({
    "FIEND_FIRE", "SECOND_WIND", "CALCULATED_GAMBLE", "REBOOT", "HAVOC", "MAYHEM",
    "BEGONE", "ARMAMENTS", "APOTHEOSIS", "SHIV", "BLADE_DANCE", "CLOAK_AND_DAGGER",
    "BURST", "SIGNAL_BOOST", "DOUBLE_ENERGY", "BORROWED_TIME", "UNLEASH", "SACRIFICE",
    "DREDGE", "DISCOVERY", "KI_CHANT", "NEUROSURGE", "OFFERING", "BLOODLETTING",
    "THE_GAMBIT", "ABUNDANCE", "HEIRLOOM_HAMMER", "BEAT_DOWN", "STORM_OF_STEEL",
    "HIDDEN_DAGGERS", "LEADING_STRIKE", "CRUSH_UNDER", "ACCURACY", "ORBIT", "SUBROUTINE",
})

_UNSAFE_BATCH_RELICS = frozenset({
    "MUMMIFIED_HAND", "SNECKO_EYE", "DEAD_BRANCH", "INK_BOTTLE",
    "ORNAMENTAL_FAN", "PEN_NIB", "UNCEASING_TOP", "NUNCHAKU",
    "SHURIKEN", "KUNAI", "ART_OF_WAR",
})


def _hydrate_slim_state(state: Dict[str, Any], desc_cache: Dict[str, str]) -> Dict[str, Any]:
    """Restore card description strings omitted by `fork_serve(slim_state=True)`."""
    if not isinstance(state, dict):
        return state
    for pile_key in ("hand", "draw_pile", "discard_pile"):
        cards = state.get(pile_key)
        if not isinstance(cards, list):
            continue
        for c in cards:
            if not isinstance(c, dict):
                continue
            cid = str(c.get("id") or "")
            if not cid:
                continue
            key = f"{cid}|{1 if c.get('upgraded') else 0}"
            desc = c.get("description")
            if isinstance(desc, str) and desc:
                desc_cache[key] = desc
            elif key in desc_cache:
                c["description"] = desc_cache[key]
    return state


def _is_batch_safe_card(card: Dict[str, Any]) -> bool:
    if not isinstance(card, dict):
        return False
    if card.get("enchantment") or card.get("affliction") or card.get("costs_x"):
        return False
    cid = hs.norm_id(str(card.get("id") or ""))
    if cid in _UNSAFE_BATCH_CARD_IDS:
        return False
    desc = str(card.get("description") or "").lower()
    if _UNSAFE_BATCH_RE.search(desc):
        return False
    for kw in (card.get("keywords") or []):
        kname = (kw.get("name") or kw.get("id") or "") if isinstance(kw, dict) else str(kw)
        if str(kname).strip().lower() in ("exhaust", "sly", "bound", "retain"):
            return False
    return True


def _player_has_unsafe_batch_relic(raw_state: Dict[str, Any]) -> bool:
    player = raw_state.get("player") or {}
    for rel in (player.get("relics") or []):
        rid = (rel.get("id") or rel.get("name") or "") if isinstance(rel, dict) else str(rel)
        if hs.norm_id(str(rid)) in _UNSAFE_BATCH_RELICS:
            return True
    return False


def _build_safe_batch_cmd(
    plan_steps: Sequence[Dict[str, Any]],
    hand_list: Sequence[Dict[str, Any]],
    ent_to_idx: Dict[str, int],
    raw_state: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Build an `exec_batch` command from the longest deterministic safe prefix of Beam's plan."""
    if len(plan_steps) < 2 or _player_has_unsafe_batch_relic(raw_state):
        return None
    # Map (card_id, upgraded) -> candidate hand cards to verify every card in the prefix is safe.
    by_key: Dict[Tuple[str, bool], List[Dict[str, Any]]] = {}
    for c in hand_list:
        k = (hs.norm_id(str(c.get("id") or "")), bool(c.get("upgraded")))
        by_key.setdefault(k, []).append(c)

    actions: List[Dict[str, Any]] = []
    used_indices: set[int] = set()
    for step in plan_steps:
        if step.get("action") != "play_card":
            break
        cid = hs.norm_id(str(step.get("card_id") or ""))
        upg = bool(step.get("upgraded"))
        cands = [c for c in by_key.get((cid, upg), []) if int(c.get("index", -1)) not in used_indices]
        if not cands:
            break
        card = cands[0]
        if not _is_batch_safe_card(card):
            break
        used_indices.add(int(card.get("index", -1)))
        entry: Dict[str, Any] = {
            "action": "play_card",
            "match_id": f"CARD.{cid}",
            "upgraded": upg,
        }
        if step.get("current_cost") is not None:
            entry["cost"] = int(step["current_cost"])
        t_id = step.get("target_id")
        if t_id is not None and str(t_id) in ent_to_idx:
            entry["target_index"] = int(ent_to_idx[str(t_id)])
        elif str(card.get("target_type") or "") == "AnyEnemy":
            break  # Require resolved target index for targeted cards.
        actions.append(entry)

    if len(actions) < 2:
        return None
    return {"cmd": "exec_batch", "actions": actions}


def _compact_card_for_obs(card: Dict[str, Any], *, include_hand_fields: bool) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "id": str(card.get("id") or ""),
        "upgraded": bool(card.get("upgraded") or card.get("is_upgraded")),
        "cost": card.get("cost"),
        "type": str(card.get("type") or ""),
    }
    if card.get("star_cost") is not None:
        out["star_cost"] = card.get("star_cost")
    ench = card.get("enchantment")
    if isinstance(ench, dict) and ench.get("id"):
        out["enchantment"] = {
            "id": str(ench.get("id") or ""),
            "amount": int(ench.get("amount") or 1),
        }
    if isinstance(card.get("props"), dict) and card["props"].get("ints"):
        out["props"] = card["props"]
    if not include_hand_fields:
        return out

    out["index"] = int(card.get("index", 0))
    out["rarity"] = str(card.get("rarity") or "")
    out["target_type"] = str(card.get("target_type") or "")
    out["can_play"] = bool(card.get("can_play", True))
    if card.get("affliction"):
        out["affliction"] = str(card.get("affliction"))
        if card.get("affliction_amount"):
            out["affliction_amount"] = int(card.get("affliction_amount") or 0)
    kws = [
        str(k.get("name") or k.get("id") or "") if isinstance(k, dict) else str(k or "")
        for k in (card.get("keywords") or [])
    ]
    kws = [k for k in kws if k]
    if kws:
        out["keywords"] = kws
    if isinstance(card.get("stats"), dict) and card["stats"]:
        out["stats"] = dict(card["stats"])
    dbt_in = card.get("damage_by_target")
    if isinstance(dbt_in, list) and dbt_in:
        dbt_out: List[Dict[str, Any]] = []
        for row in dbt_in:
            if not isinstance(row, dict):
                continue
            item: Dict[str, Any] = {"target_index": int(row.get("target_index", 0))}
            if row.get("damage") is not None:
                item["damage"] = int(row["damage"])
            if row.get("repeat") is not None:
                item["repeat"] = int(row["repeat"])
            if row.get("total_damage") is not None:
                item["total_damage"] = int(row["total_damage"])
            dbt_out.append(item)
        if dbt_out:
            out["damage_by_target"] = dbt_out
    return out


def _pile_sort_key(card: Dict[str, Any]) -> Tuple[str, int, str, str, int, str]:
    ench = card.get("enchantment") if isinstance(card.get("enchantment"), dict) else {}
    props_ints = (card.get("props") or {}).get("ints") if isinstance(card.get("props"), dict) else None
    props_key = json.dumps(props_ints, sort_keys=True, separators=(",", ":")) if props_ints else ""
    return (
        str(card.get("id") or ""),
        1 if card.get("upgraded") else 0,
        str(card.get("cost") if card.get("cost") is not None else ""),
        str(ench.get("id") or ""),
        int(ench.get("amount") or 0),
        props_key,
    )


def _compact_powers_list(raw_powers: Sequence[Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for pw in (raw_powers or ()):
        if not isinstance(pw, dict):
            continue
        pid = str(pw.get("id") or pw.get("name") or "")
        if not pid:
            continue
        item: Dict[str, Any] = {"id": pid, "amount": int(pw.get("amount") or 0)}
        if pw.get("facing"):
            item["facing"] = str(pw["facing"]).lower()
        out.append(item)
    out.sort(key=lambda x: (x["id"], x["amount"], x.get("facing", "")))
    return out


def extract_full_obs_state(
    adapted_state: Dict[str, Any],
    *,
    cards_played_this_turn: int = 0,
    attacks_played_this_turn: int = 0,
) -> Dict[str, Any]:
    """Extract a complete, compact, order-blind observable combat state for neural/GBDT training.

    `draw_pile`, `discard_pile`, and `exhaust_pile` are canonically sorted so hidden draw order
    can never leak into downstream models. Descriptions are omitted because offline training
    resolves static card text via `catalog_v0.115.0.json` while live resolved `stats`,
    `damage_by_target`, `cost`, `can_play`, `enchantment`, `affliction`, and `props` are kept.
    """
    run = adapted_state.get("run") or {}
    player = adapted_state.get("player") or {}
    battle = adapted_state.get("battle") or {}

    hand_out = [
        _compact_card_for_obs(c, include_hand_fields=True)
        for c in (player.get("hand") or [])
        if isinstance(c, dict)
    ]
    draw_out = sorted(
        (_compact_card_for_obs(c, include_hand_fields=False) for c in (player.get("draw_pile") or []) if isinstance(c, dict)),
        key=_pile_sort_key,
    )
    discard_out = sorted(
        (_compact_card_for_obs(c, include_hand_fields=False) for c in (player.get("discard_pile") or []) if isinstance(c, dict)),
        key=_pile_sort_key,
    )
    relics_out: List[Dict[str, Any]] = []
    for r in (player.get("relics") or []):
        if not isinstance(r, dict):
            continue
        rid = str(r.get("id") or "")
        if not rid:
            continue
        ro: Dict[str, Any] = {"id": rid}
        if r.get("counter") is not None:
            ro["counter"] = int(r["counter"])
        if r.get("used_up"):
            ro["used_up"] = True
        if isinstance(r.get("vars"), dict) and r["vars"]:
            ro["vars"] = dict(r["vars"])
        relics_out.append(ro)
    potions_out = [
        {"id": str(p.get("id") or ""), "slot": int(p.get("slot", i))}
        for i, p in enumerate(player.get("potions") or [])
        if isinstance(p, dict) and p.get("id")
    ]
    enemies_out: List[Dict[str, Any]] = []
    for e in (battle.get("enemies") or []):
        if not isinstance(e, dict) or e.get("is_dead") or int(e.get("hp") or 0) <= 0:
            continue
        epowers = _compact_powers_list(e.get("powers") or e.get("status") or [])
        is_m = any(pw["id"] in ("MINION", "ILLUSION", "SUMMON") for pw in epowers)
        intents_out: List[Dict[str, Any]] = []
        for it in (e.get("intents") or []):
            if not isinstance(it, dict):
                continue
            io: Dict[str, Any] = {"type": str(it.get("type") or "")}
            if it.get("damage") is not None:
                io["damage"] = int(it["damage"])
            if it.get("hits") is not None:
                io["hits"] = int(it["hits"])
            if it.get("total_damage") is not None:
                io["total_damage"] = int(it["total_damage"])
            intents_out.append(io)
        enemies_out.append({
            "index": int(e.get("index", len(enemies_out))),
            "entity_id": str(e.get("entity_id") or ""),
            "id": str(e.get("id") or ""),
            "hp": int(e.get("hp") or 0),
            "max_hp": max(1, int(e.get("max_hp") or e.get("hp") or 1)),
            "block": int(e.get("block") or 0),
            "is_minion": is_m,
            "intends_attack": any("attack" in it["type"].lower() for it in intents_out),
            "intents": intents_out,
            "powers": epowers,
        })

    p_out: Dict[str, Any] = {
        "character": str(player.get("character") or "").upper(),
        "hp": int(player.get("hp") or 0),
        "max_hp": max(1, int(player.get("max_hp") or 70)),
        "block": int(player.get("block") or 0),
        "energy": int(player.get("energy") or 0),
        "max_energy": int(player.get("max_energy") or 3),
        "stars": int(player.get("stars") or 0),
        "cards_played_this_turn": int(cards_played_this_turn),
        "attacks_played_this_turn": int(attacks_played_this_turn),
        "powers": _compact_powers_list(player.get("powers") or player.get("status") or []),
    }
    if player.get("facing"):
        p_out["facing"] = str(player["facing"]).lower()
    if player.get("orbs") is not None or player.get("orb_slots") is not None:
        p_out["orb_slots"] = int(player.get("orb_slots") or 0)
        p_out["orbs"] = [
            {
                "type": str(o.get("type") or o.get("id") or ""),
                "passive_val": int(o.get("passive_val") or 0),
                "evoke_val": int(o.get("evoke_val") or 0),
            }
            for o in (player.get("orbs") or [])
            if isinstance(o, dict)
        ]
    pets = player.get("pets") or []
    for pet in pets:
        if isinstance(pet, dict) and "osty" in str(pet.get("id") or pet.get("name") or "").lower():
            p_out["osty"] = {
                "alive": bool(pet.get("alive")),
                "hp": int(pet.get("hp") or 0),
                "max_hp": int(pet.get("max_hp") or 0),
                "block": int(pet.get("block") or 0),
            }
            break
    if player.get("arrows") is not None or player.get("total_arrows") is not None:
        p_out["arrows"] = int(player.get("arrows") or 0)
        p_out["total_arrows"] = int(player.get("total_arrows") or 0)
    if player.get("melodies_this_turn") is not None or player.get("melodies_played_this_turn") is not None:
        p_out["melodies_this_turn"] = int(player.get("melodies_this_turn") or 0)
        p_out["melodies_played_this_turn"] = list(player.get("melodies_played_this_turn") or [])

    obs: Dict[str, Any] = {
        "act": int(run.get("act") or 1),
        "floor": int(run.get("floor") or 1),
        "ascension": int(run.get("ascension") if run.get("ascension") is not None else 10),
        "round": max(1, int(battle.get("round") or 1)),
        "room_type": str(battle.get("room_type") or adapted_state.get("state_type") or "monster").lower(),
        "encounter_id": str(battle.get("encounter_id") or ""),
        "player": p_out,
        "hand": hand_out,
        "draw_pile": draw_out,
        "discard_pile": discard_out,
        "relics": relics_out,
        "potions": potions_out,
        "enemies": enemies_out,
    }
    if "exhaust_pile" in player:
        obs["exhaust_pile"] = sorted(
            (_compact_card_for_obs(c, include_hand_fields=False) for c in (player.get("exhaust_pile") or []) if isinstance(c, dict)),
            key=_pile_sort_key,
        )
    return obs


def _scenario_floor(sc: Dict[str, Any]) -> int:
    r"""Resolve real scenario floor (`sc['floor']` or `_f(\d+)_` in `scenario_id`)."""
    raw_fl = sc.get("floor")
    if raw_fl is not None:
        try:
            fl = int(raw_fl)
            if fl > 0:
                return fl
        except (TypeError, ValueError):
            pass
    sid = str(sc.get("scenario_id") or "")
    import re as _re_fl
    m = _re_fl.search(r"_f(\d+)_", sid)
    return int(m.group(1)) if m else 1


def _extract_turn_decision_and_candidates(
    raw_state: Dict[str, Any],
    hydrator: hs.CatalogHydrator,
    ch_title: str,
    ascension: int,
    seed: str,
    *,
    cards_played_this_turn: int,
    attacks_played_this_turn: int,
    top_k: int,
    capture_plan: bool = False,
    scenario_act: Optional[int] = None,
    scenario_floor: Optional[int] = None,
) -> Tuple[Dict[str, Any], Dict[str, int], Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """Run pure-heuristic `handle_combat` in dry-run intercept mode to get fallback action + Top-K Beam candidates."""
    adapted, ent_to_idx = hs.adapt_combat_state(
        raw_state,
        hydrator,
        ch_title,
        ascension,
        seed,
        "v0.115.0",
        cards_played_this_turn=cards_played_this_turn,
        attacks_played_this_turn=attacks_played_this_turn,
    )
    if scenario_act is not None and int(scenario_act) > 0:
        adapted["run"]["act"] = int(scenario_act)
    if scenario_floor is not None and int(scenario_floor) > 0:
        adapted["run"]["floor"] = int(scenario_floor)
    hand_list = adapted["player"].get("hand") or []
    captured: Dict[str, Any] = {"payload": None}

    def _intercept(payload: Dict[str, Any]) -> Dict[str, Any]:
        captured["payload"] = dict(payload)
        return {"status": "ok"}

    use_details = (top_k >= 2) or capture_plan
    beam_details: Dict[str, Any] = {"_capture_top_k": int(top_k)} if top_k >= 2 else {}
    orig_log = ce.log
    ce.log = lambda *_a, **_kw: None
    try:
        ce.handle_combat(
            adapted,
            api_post_fn=_intercept,
            yield_for_agent=False,
            allow_proactive_potions=False,
            beam_details=beam_details if use_details else None,
        )
    finally:
        ce.log = orig_log
    payload = captured["payload"] or {"action": "end_turn"}
    fallback_cmd = _resolve_action_to_sim_cmd(payload, hand_list, ent_to_idx)
    return adapted, ent_to_idx, payload, fallback_cmd, beam_details


def _make_child_controller(
    first_cmd: Dict[str, Any],
    hydrator: hs.CatalogHydrator,
    ch_title: str,
    ascension: int,
    seed: str,
    init_cards_played: int,
    init_attacks_played: int,
    init_last_card_id: str,
    init_last_hand_ids: List[str],
    init_last_adapted: Optional[Dict[str, Any]],
    *,
    use_batch: bool = False,
) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
    """Create a stateful per-child controller: play candidate first action, then pure heuristic to end."""
    mem: Dict[str, Any] = {
        "sent_first": False,
        "last_round": -1,
        "cards_played": init_cards_played,
        "attacks_played": init_attacks_played,
        "last_card_id": init_last_card_id,
        "last_hand_ids": list(init_last_hand_ids),
        "last_adapted": init_last_adapted,
        "last_was_batch": False,
        "skip_batch_once": False,
    }

    def _step(state: Dict[str, Any]) -> Dict[str, Any]:
        dec = state.get("decision", "")
        if not mem["sent_first"]:
            mem["sent_first"] = True
            mem["last_round"] = int(state.get("round") or 1)
            if first_cmd.get("cmd") == "action" and first_cmd.get("action") == "play_card":
                c_idx = int((first_cmd.get("args") or {}).get("card_index", -1))
                hand = state.get("hand") or []
                if 0 <= c_idx < len(hand):
                    raw_c = hand[c_idx]
                    mem["cards_played"] += 1
                    mem["last_card_id"] = hs.norm_id(raw_c.get("id") or "")
                    if str(raw_c.get("type") or "") == "Attack":
                        mem["attacks_played"] += 1
            return first_cmd

        if dec == "game_over":
            return {"cmd": "quit"}
        if dec == "card_reward":
            alive = [e for e in (state.get("enemies") or []) if int(e.get("hp") or 0) > 0]
            if not alive:
                return {"cmd": "quit"}
            return {"cmd": "action", "action": "skip_card_reward"}
        if dec == "card_select":
            sel_act, sel_indices = hs.choose_card_select_indices(
                state,
                hydrator,
                character=ch_title,
                last_played_card_id=mem["last_card_id"],
                last_hand_ids=mem["last_hand_ids"],
                last_combat_adapted_state=mem["last_adapted"],
            )
            if sel_act == "select_cards" and sel_indices:
                return {"cmd": "action", "action": "select_cards", "args": {"indices": ",".join(str(i) for i in sel_indices)}}
            return {"cmd": "action", "action": "skip_select"}
        if dec == "bundle_select":
            return {"cmd": "action", "action": "select_bundle", "args": {"bundle_index": 0}}
        if dec != "combat_play":
            return {"cmd": "quit"}

        r_num = int(state.get("round") or 1)
        if r_num != mem["last_round"]:
            mem["last_round"] = r_num
            mem["cards_played"] = 0
            mem["attacks_played"] = 0
            mem["last_was_batch"] = False
        elif mem["last_was_batch"]:
            mem["last_was_batch"] = False
            if int(state.get("batch_executed", -1)) == 0:
                mem["skip_batch_once"] = True
            for bp in (state.get("batch_played_cards") or []):
                mem["cards_played"] += 1
                mem["last_card_id"] = hs.norm_id(str(bp.get("id") or ""))
                if str(bp.get("type") or "") == "Attack":
                    mem["attacks_played"] += 1

        adapted, ent_to_idx, payload, sim_cmd, b_details = _extract_turn_decision_and_candidates(
            state,
            hydrator,
            ch_title,
            ascension,
            seed,
            cards_played_this_turn=mem["cards_played"],
            attacks_played_this_turn=mem["attacks_played"],
            top_k=0,
            capture_plan=use_batch and not mem["skip_batch_once"],
        )
        hand_list = adapted["player"].get("hand") or []
        mem["last_hand_ids"] = [str(c.get("id") or "") for c in hand_list]
        mem["last_adapted"] = adapted
        batch_cmd = None
        if use_batch and not mem["skip_batch_once"] and payload.get("action") == "play_card":
            batch_cmd = _build_safe_batch_cmd(b_details.get("best_plan_steps") or [], hand_list, ent_to_idx, state)
        mem["skip_batch_once"] = False
        if batch_cmd is not None:
            mem["last_was_batch"] = True
            return batch_cmd
        if payload.get("action") == "play_card":
            c_idx = int(payload.get("card_index", -1))
            co = next((c for c in hand_list if int(c.get("index", -1)) == c_idx), None)
            mem["cards_played"] += 1
            if co:
                mem["last_card_id"] = str(co.get("id") or "")
                if co.get("type") == "Attack":
                    mem["attacks_played"] += 1
        return sim_cmd

    return _step


def _compact_cmd_label(cmd: Optional[Dict[str, Any]]) -> str:
    if not isinstance(cmd, dict):
        return "none"
    ctype = str(cmd.get("cmd") or "")
    if ctype == "action":
        act = str(cmd.get("action") or "")
        args = cmd.get("args") or {}
        if act == "play_card":
            return f"play_card(i={args.get('card_index')},t={args.get('target_index')})"
        return f"action:{act}"
    if ctype == "exec_batch":
        return f"exec_batch(n={len(cmd.get('actions') or [])})"
    return ctype or "unknown"


def _probe_linux_proc(
    pid: int,
    meta: Optional[Dict[str, Any]] = None,
    *,
    proc_root: str = "/proc",
) -> str:
    """Best-effort Linux hang snapshot (wchan, state, CPU ticks, last IPC step) before SIGKILL."""
    parts = [f"pid={pid}"]
    if isinstance(meta, dict):
        parts.append(f"steps={meta.get('steps', 0)}")
        parts.append(f"r={meta.get('last_round', -1)}")
        parts.append(f"dec={meta.get('last_dec', '?')}")
        parts.append(f"last={meta.get('last_cmd', 'none')}")
    if pid > 0 and os.path.isdir(proc_root):
        pdir = os.path.join(proc_root, str(pid))
        try:
            with open(os.path.join(pdir, "wchan"), "r", encoding="utf-8", errors="replace") as wf:
                wchan = wf.read().strip()
            if wchan:
                parts.append(f"wchan={wchan}")
        except OSError:
            parts.append("wchan=?")
        try:
            with open(os.path.join(pdir, "stat"), "r", encoding="utf-8", errors="replace") as sf:
                raw = sf.read().strip()
            rp = raw.rfind(")")
            if rp >= 0:
                fields = raw[rp + 2 :].split()
                if fields:
                    parts.append(f"st={fields[0]}")
                if len(fields) > 12:
                    parts.append(f"ticks={fields[11]}+{fields[12]}")
        except OSError:
            pass
    return " ".join(parts)


def _run_fork_batch(
    cli: fr.ForkHeadlessClient,
    seeds: Sequence[int],
    controller_factory: Callable[[int, int], Callable[[Dict[str, Any]], Dict[str, Any]]],
    *,
    tag: int,
    max_steps_per_child: int = 240,
    io_timeout_sec: float = 120.0,
    slim_state: bool = True,
    rollout_policy: str = "external",
    first_cmd: Optional[Dict[str, Any]] = None,
    max_rounds: int = 0,
    a4_scorer: Optional[Callable[[Dict[str, Any]], Tuple[float, float]]] = None,
) -> Tuple[List[fr.RolloutOutcome], Dict[str, Any]]:
    """Run one wave of OS-forked children with independent per-child stateful controllers."""
    t0 = time.perf_counter()
    n = len(seeds)
    if n == 0:
        return [], {"n": 0, "fork_ms": 0.0, "total_ms": 0.0}

    timeout_diags: List[str] = []
    with tempfile.TemporaryDirectory(prefix="sts2_ex_") as tmpdir:
        sock_path = os.path.join(tmpdir, "s.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(sock_path)
            srv.listen(min(256, max(16, n * 2)))
            srv.setblocking(False)

            serve_req: Dict[str, Any] = {
                "cmd": "fork_serve",
                "socket_path": sock_path,
                "seeds": [int(s) for s in seeds],
                "mode": "resample",
                "known_top": 0,
                "known_bottom": 0,
                "die_with_parent": True,
                "tag": int(tag),
                "slim_state": bool(slim_state),
                "rollout_policy": rollout_policy,
                "max_steps": int(max_steps_per_child),
            }
            if max_rounds > 0:
                serve_req["max_rounds"] = int(max_rounds)
            if rollout_policy == "fast_greedy" and first_cmd is not None:
                serve_req["first_cmd"] = first_cmd
            fork_resp = cli.send(serve_req)
            if fork_resp.get("type") != "forked":
                raise RuntimeError(f"fork_serve failed: {fork_resp}")
            t_forked = time.perf_counter()
            child_pids: List[int] = list(fork_resp.get("child_pids") or [])

            conns: Dict[socket.socket, Dict[str, Any]] = {}
            outcomes: Dict[int, fr.RolloutOutcome] = {}
            deadline = time.monotonic() + io_timeout_sec

            try:
                while len(outcomes) < n:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    wait_fds: List[socket.socket] = list(conns.keys())
                    if len(conns) + len(outcomes) < n:
                        wait_fds.append(srv)
                    if not wait_fds:
                        break
                    readable, _, _ = select.select(wait_fds, [], [], min(rem, 0.5))
                    for s in readable:
                        if s is srv:
                            while True:
                                try:
                                    conn, _ = srv.accept()
                                except BlockingIOError:
                                    break
                                conn.setblocking(False)
                                conns[conn] = {
                                    "buf": bytearray(), "index": -1, "seed": 0, "pid": 0,
                                    "steps": 0, "ctrl": None, "last_err": "", "desc_cache": {},
                                    "last_round": -1, "last_dec": "pre_hello", "last_cmd": "none",
                                }
                            continue

                        meta = conns.get(s)
                        if meta is None:
                            continue
                        try:
                            chunk = s.recv(65536)
                        except BlockingIOError:
                            continue
                        except OSError as exc:
                            idx = meta["index"]
                            if idx >= 0 and idx not in outcomes:
                                outcomes[idx] = fr.RolloutOutcome(
                                    index=idx, child_pid=meta["pid"], seed=meta["seed"],
                                    outcome="error", steps=meta["steps"], error=str(exc),
                                )
                            conns.pop(s, None)
                            s.close()
                            continue
                        if not chunk:
                            idx = meta["index"]
                            if idx >= 0 and idx not in outcomes:
                                outcomes[idx] = fr.RolloutOutcome(
                                    index=idx, child_pid=meta["pid"], seed=meta["seed"],
                                    outcome="error", steps=meta["steps"], error=meta["last_err"] or "unexpected EOF",
                                )
                            conns.pop(s, None)
                            s.close()
                            continue

                        meta["buf"].extend(chunk)
                        while True:
                            nl = meta["buf"].find(b"\n")
                            if nl < 0:
                                break
                            line = bytes(meta["buf"][:nl])
                            del meta["buf"][: nl + 1]
                            msg = json.loads(line.decode("utf-8"))
                            mtype = msg.get("type", "")
                            if mtype == "fork_hello":
                                meta["index"] = int(msg["index"])
                                meta["seed"] = int(msg["seed"])
                                meta["pid"] = int(msg["child_pid"])
                                meta["ctrl"] = controller_factory(meta["index"], meta["seed"])
                                state = _hydrate_slim_state(msg.get("state") or {}, meta["desc_cache"])
                            elif mtype == "fight_end":
                                idx = int(msg.get("index", meta["index"]))
                                pid = int(msg.get("child_pid") or meta["pid"] or 0)
                                sd_val = int(msg.get("seed") or meta["seed"] or 0)
                                steps_val = int(msg.get("steps") if msg.get("steps") is not None else meta["steps"])
                                err_val = str(msg.get("error") or meta["last_err"] or "")
                                out_name = str(msg.get("outcome", "error"))
                                if err_val and out_name == "aborted":
                                    out_name = "error"
                                hp_s_val = int(msg.get("hp_start", 0))
                                hp_e_val = int(msg.get("hp_end", 0))
                                est_w: Optional[float] = None
                                est_hl: Optional[float] = None
                                if out_name == "a4_truncated":
                                    tsnap = msg.get("trunc_snap")
                                    if a4_scorer is None or not isinstance(tsnap, dict):
                                        out_name = "error"
                                        err_val = "missing_a4_scorer_or_snap"
                                    else:
                                        p_die, pred_rem = a4_scorer(tsnap)
                                        est_w = max(0.0, min(1.0, 1.0 - p_die))
                                        est_hl = max(0.0, min(float(hp_s_val), float(hp_s_val - hp_e_val) + max(0.0, pred_rem)))
                                outcomes[idx] = fr.RolloutOutcome(
                                    index=idx,
                                    child_pid=pid,
                                    seed=sd_val,
                                    outcome=out_name,
                                    hp_start=hp_s_val,
                                    hp_end=hp_e_val,
                                    hp_delta=int(msg.get("hp_delta", 0)),
                                    rounds=int(msg.get("rounds", 0)),
                                    steps=steps_val,
                                    error=err_val,
                                    est_win=est_w,
                                    est_hp_loss=est_hl,
                                )
                                conns.pop(s, None)
                                s.close()
                                break
                            elif mtype == "error":
                                meta["last_err"] = str(msg.get("message", ""))
                                meta["last_cmd"] = "quit(err)"
                                s.sendall(b'{"cmd":"quit"}\n')
                                break
                            else:
                                state = _hydrate_slim_state(msg, meta["desc_cache"])

                            meta["last_round"] = int(state.get("round") or meta["last_round"])
                            meta["last_dec"] = str(state.get("decision") or mtype or "?")
                            if meta["steps"] >= max_steps_per_child:
                                cmd = {"cmd": "quit"}
                            else:
                                meta["steps"] += 1
                                try:
                                    cmd = meta["ctrl"](state)
                                except Exception as exc:
                                    meta["last_err"] = f"ctrl:{type(exc).__name__}: {exc}"
                                    cmd = {"cmd": "quit"}
                            meta["last_cmd"] = _compact_cmd_label(cmd)
                            s.sendall((json.dumps(cmd, separators=(",", ":")) + "\n").encode("utf-8"))
            finally:
                meta_by_pid = {int(m.get("pid") or 0): m for m in conns.values() if int(m.get("pid") or 0) > 0}
                for pid in child_pids:
                    if any(o.child_pid == pid for o in outcomes.values()):
                        continue
                    timeout_diags.append(_probe_linux_proc(pid, meta_by_pid.get(pid)))
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
                for c in list(conns.keys()):
                    try:
                        c.close()
                    except Exception:
                        pass

            for i, s_val in enumerate(seeds):
                if i not in outcomes:
                    pid = child_pids[i] if i < len(child_pids) else 0
                    outcomes[i] = fr.RolloutOutcome(index=i, child_pid=pid, seed=int(s_val), outcome="truncated", error="timeout")
        finally:
            srv.close()

    t_end = time.perf_counter()
    return [outcomes[i] for i in range(n)], {
        "n": n,
        "fork_ms": round((t_forked - t0) * 1000.0, 2),
        "total_ms": round((t_end - t0) * 1000.0, 2),
        "abnormal_exits": int(fork_resp.get("abnormal_exits") or 0),
        "timeout_diags": timeout_diags,
    }


def _evaluate_candidates_crn(
    cli: fr.ForkHeadlessClient,
    candidates: Sequence[Dict[str, Any]],
    seeds: Sequence[int],
    *,
    batch_size: int,
    ent_to_idx: Dict[str, int],
    hydrator: hs.CatalogHydrator,
    ch_title: str,
    ascension: int,
    scenario_seed: str,
    cards_played_this_turn: int,
    attacks_played_this_turn: int,
    last_played_card_id: str,
    last_hand_ids: List[str],
    last_adapted: Optional[Dict[str, Any]],
    tag_counter: List[int],
    min_win_margin: float,
    min_hp_margin: float,
    use_batch: bool = False,
    slim_state: bool = True,
    wave_timeout: float = 120.0,
    fast_greedy: bool = False,
    a4_max_rounds: int = 0,
    a4_scorer: Optional[Callable[[Dict[str, Any]], Tuple[float, float]]] = None,
    halving_keep: int = 0,
) -> Tuple[Dict[str, Any], float, int]:
    """Fork CRN rollouts in `batch_size` waves for every candidate (optionally with A4 & halving)."""
    tot_ms = 0.0
    total_fights = 0

    def _run_cand_seeds(cand: Dict[str, Any], seed_slice: Sequence[int]) -> List[fr.RolloutOutcome]:
        nonlocal tot_ms, total_fights
        first_cmd = _candidate_to_sim_cmd(cand, ent_to_idx)
        cand_outs: List[fr.RolloutOutcome] = []
        for off in range(0, len(seed_slice), batch_size):
            wave = seed_slice[off : off + batch_size]
            tag_counter[0] += 1

            def _mk_ctrl(_idx: int, _sd: int, _fc: Dict[str, Any] = first_cmd) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
                return _make_child_controller(
                    _fc,
                    hydrator,
                    ch_title,
                    ascension,
                    scenario_seed,
                    cards_played_this_turn,
                    attacks_played_this_turn,
                    last_played_card_id,
                    last_hand_ids,
                    last_adapted,
                    use_batch=use_batch,
                )

            wave_outs, wave_meta = _run_fork_batch(
                cli,
                wave,
                _mk_ctrl,
                tag=tag_counter[0],
                io_timeout_sec=wave_timeout,
                slim_state=slim_state,
                rollout_policy=("fast_greedy" if fast_greedy else "external"),
                first_cmd=(first_cmd if fast_greedy else None),
                max_rounds=(a4_max_rounds if fast_greedy else 0),
                a4_scorer=(a4_scorer if fast_greedy else None),
            )
            _w_err = [o.error for o in wave_outs if o.outcome == "error" and o.error]
            _w_trunc = sum(1 for o in wave_outs if o.outcome == "truncated")
            if _w_err or _w_trunc:
                _t_diags = wave_meta.get("timeout_diags") or []
                _sample = (_w_err[0] if _w_err else ("; ".join(_t_diags) if _t_diags else "timeout"))[:260]
                print(
                    f"[fork_exit] wave_diag cid={cand.get('card_id')} n={len(wave_outs)} "
                    f"err={len(_w_err)} trunc={_w_trunc} ms={wave_meta.get('total_ms')} sample={_sample}",
                    file=sys.stderr,
                )
            cand_outs.extend(wave_outs)
            tot_ms += float(wave_meta.get("total_ms") or 0.0)
            total_fights += len(wave)
        return cand_outs

    outcomes_by_cand: List[List[fr.RolloutOutcome]] = []
    halving_wave_by_k: Dict[int, int] = {}
    use_halving = bool(halving_keep > 0 and len(candidates) > halving_keep and len(seeds) >= 4)
    if use_halving:
        w1 = max(1, len(seeds) // 2)
        seeds_w1 = seeds[:w1]
        seeds_w2 = seeds[w1:]
        for k, cand in enumerate(candidates):
            outcomes_by_cand.append(_run_cand_seeds(cand, seeds_w1))
            halving_wave_by_k[k] = 1
        # Keep beam #0 unconditionally + top (halving_keep - 1) alternatives.
        def _w1_rank(k: int) -> Tuple[int, float, float, int]:
            s = fr.summarize_rollouts(outcomes_by_cand[k])
            bad = 1 if (s["errors"] + s["truncated"] + s["aborted"]) > 0 else 0
            return (-bad, float(s["win_rate"]), -float(s["mean_hp_loss"]), -k)
        alt_ranked = sorted(range(1, len(candidates)), key=_w1_rank, reverse=True)
        survivors = [0] + alt_ranked[: max(0, halving_keep - 1)]
        for k in survivors:
            outcomes_by_cand[k].extend(_run_cand_seeds(candidates[k], seeds_w2))
            halving_wave_by_k[k] = 2
    else:
        for cand in candidates:
            outcomes_by_cand.append(_run_cand_seeds(cand, seeds))

    decision = choose_best_candidate_from_rollouts(
        candidates,
        outcomes_by_cand,
        min_win_margin=min_win_margin,
        min_hp_margin=min_hp_margin,
    )
    if use_halving:
        for k, s in enumerate(decision["summaries"]):
            s["halving_wave"] = halving_wave_by_k.get(k, 1)
    return decision, tot_ms, total_fights


def _enter_scenario(cli: fr.ForkHeadlessClient, sc: Dict[str, Any]) -> Dict[str, Any]:
    ch = str(sc["character"]).lower()
    r0 = cli.send({"cmd": "start_run", "character": ch, "ascension": int(sc["ascension"]), "seed": sc["seed"]})
    if r0.get("type") == "error":
        raise RuntimeError(f"start_run: {r0.get('message')}")
    sp = cli.send({
        "cmd": "set_player",
        "hp": int(sc["hp_before"]),
        "max_hp": int(sc["max_hp"]),
        "gold": int(sc.get("gold") or 0),
        "relics": list(sc.get("relics") or []),
        "deck": list(sc.get("deck") or []),
        "potions": [],
    })
    if sp.get("type") == "error":
        raise RuntimeError(f"set_player: {sp.get('message')}")
    st = cli.send({"cmd": "enter_room", "type": sc["room_type"], "encounter": sc["encounter_id"]})
    if st.get("type") == "error":
        raise RuntimeError(f"enter_room: {st.get('message')}")
    return st


def _warmup_scenario_jit(
    cli: fr.ForkHeadlessClient,
    sc: Dict[str, Any],
    *,
    max_steps: int = 120,
) -> float:
    """Warm CLR/sts2.dll JIT in the parent process using a dummy seed before forking.

    Uses only public scenario metadata (`character`, `relics`, `deck`, `encounter_id`)
    and a synthetic seed (`JIT_WARMUP_<CHAR>`); the real `_enter_scenario` immediately
    calls `CleanUp()` + `StartRun(real_seed)`. Returns elapsed ms.
    """
    t0 = time.perf_counter()
    ch = str(sc["character"]).upper()
    warmup_sc = dict(sc)
    warmup_sc["seed"] = f"JIT_WARMUP_{ch}"
    try:
        _enter_scenario(cli, warmup_sc)
        resp = cli.send({"cmd": "run_fast_greedy", "max_steps": int(max_steps)})
        if resp.get("type") == "error":
            print(f"[fork_exit] warmup_warn {sc.get('scenario_id')}: {resp.get('message')}", file=sys.stderr)
    except Exception as exc:
        print(f"[fork_exit] warmup_warn {sc.get('scenario_id')}: {exc}", file=sys.stderr)
    return round((time.perf_counter() - t0) * 1000.0, 1)


def _balance_scenarios_by_char(scenarios: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Interleave scenarios across characters & room types so workers avoid clustering heavy fights."""
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for sc in scenarios:
        ch = str(sc.get("character") or "").lower()
        buckets.setdefault(ch, []).append(sc)
    for ch_rows in buckets.values():
        bosses = [r for r in ch_rows if str(r.get("room_type") or "").lower() == "boss"]
        others = [r for r in ch_rows if str(r.get("room_type") or "").lower() != "boss"]
        interleaved: List[Dict[str, Any]] = []
        for idx in range(max(len(bosses), len(others))):
            if idx < len(bosses):
                interleaved.append(bosses[idx])
            if idx < len(others):
                interleaved.append(others[idx])
        buckets[ch_rows[0]["character"].lower() if ch_rows and ch_rows[0].get("character") else ""] = interleaved
    out: List[Dict[str, Any]] = []
    keys = sorted(buckets.keys())
    max_len = max((len(v) for v in buckets.values()), default=0)
    for idx in range(max_len):
        for k in keys:
            if idx < len(buckets[k]):
                out.append(buckets[k][idx])
    return out


def run_scenario(
    cli: fr.ForkHeadlessClient,
    sc: Dict[str, Any],
    hydrator: hs.CatalogHydrator,
    *,
    mode: str,  # "baseline" | "exit_topk" | "labels"
    top_k: int,
    rollouts: int,
    batch_size: int,
    min_win_margin: float,
    min_hp_margin: float,
    max_turns_per_fight: int,
    tag_counter: List[int],
    max_forks_per_round: int = 0,
    label_fp: Optional[Any] = None,
    turn_start_fp: Optional[Any] = None,
    use_batch: bool = False,
    slim_state: bool = True,
    wave_timeout: float = 120.0,
    fast_greedy: bool = False,
    warmup_jit: bool = False,
    a4_eval: Optional[A4TruncValueEvaluator] = None,
    a4_max_rounds: int = 0,
    halving_keep: int = 0,
    parent_policy: str = "r20_beam",
) -> Dict[str, Any]:
    t0 = time.monotonic()
    ch = str(sc["character"]).lower()
    ch_title = ch.capitalize()
    asc = int(sc["ascension"])
    warmup_ms = _warmup_scenario_jit(cli, sc) if warmup_jit else 0.0
    state = _enter_scenario(cli, sc)

    last_round = -1
    cards_played = 0
    attacks_played = 0
    last_card_id = ""
    last_hand_ids: List[str] = []
    last_adapted: Optional[Dict[str, Any]] = None
    died = False
    won = False
    steps = 0
    decision_idx = 0
    forked_turns = 0
    forks_this_round = 0
    flipped_turns = 0
    fork_total_ms = 0.0
    fork_fights = 0
    labels_written = 0
    recorded_rounds: set[int] = set()
    turn_starts: List[Dict[str, Any]] = []

    while steps < 240:
        steps += 1
        dec = state.get("decision")
        if dec == "game_over":
            died = True
            break
        if dec in ("rewards", "map_select", "rest_site", "shop", "event_choice"):
            won = True
            break
        if dec == "card_reward":
            alive = [e for e in (state.get("enemies") or []) if int(e.get("hp") or 0) > 0]
            if not alive:
                won = True
                break
            state = cli.send({"cmd": "action", "action": "skip_card_reward"})
            continue
        if dec == "card_select":
            sel_act, sel_indices = hs.choose_card_select_indices(
                state,
                hydrator,
                character=ch_title,
                last_played_card_id=last_card_id,
                last_hand_ids=last_hand_ids,
                last_combat_adapted_state=last_adapted,
            )
            if sel_act == "select_cards" and sel_indices:
                state = cli.send({"cmd": "action", "action": "select_cards", "args": {"indices": ",".join(str(i) for i in sel_indices)}})
            else:
                state = cli.send({"cmd": "action", "action": "skip_select"})
            continue
        if dec == "bundle_select":
            state = cli.send({"cmd": "action", "action": "select_bundle", "args": {"bundle_index": 0}})
            continue
        if dec != "combat_play":
            state = cli.send({"cmd": "action", "action": "proceed"})
            continue

        r_num = int(state.get("round") or 1)
        if r_num != last_round:
            last_round = r_num
            cards_played = 0
            attacks_played = 0
            forks_this_round = 0

        use_beam_cap = top_k if mode in ("exit_topk", "labels") else 0
        sc_act = int(sc["act"])
        sc_floor = _scenario_floor(sc)
        adapted, ent_to_idx, payload, fallback_cmd, b_details = _extract_turn_decision_and_candidates(
            state,
            hydrator,
            ch_title,
            asc,
            sc["seed"],
            cards_played_this_turn=cards_played,
            attacks_played_this_turn=attacks_played,
            top_k=use_beam_cap,
            scenario_act=sc_act,
            scenario_floor=sc_floor,
        )
        hand_list = adapted["player"].get("hand") or []
        last_hand_ids = [str(c.get("id") or "") for c in hand_list]
        last_adapted = adapted
        if turn_start_fp is not None and r_num not in recorded_rounds:
            recorded_rounds.add(r_num)
            turn_starts.append({
                "round": r_num,
                "hp": int((state.get("player") or {}).get("hp") or 0),
                "turn_snapshot": cv.extract_turn_snapshot_from_adapted_state(adapted),
            })
        chosen_cmd = fallback_cmd
        chosen_card_idx: Optional[int] = int(payload["card_index"]) if payload.get("action") == "play_card" else None
        pending_label_rec: Optional[Dict[str, Any]] = None

        cands = list(b_details.get("top_candidates") or [])
        can_fork = (
            mode in ("exit_topk", "labels")
            and len(cands) >= 2
            and not bool(b_details.get("has_guaranteed_lethal"))
            and (max_turns_per_fight <= 0 or forked_turns < max_turns_per_fight)
            and (max_forks_per_round <= 0 or forks_this_round < max_forks_per_round)
        )
        if can_fork:
            decision_idx += 1
            forked_turns += 1
            forks_this_round += 1
            seeds = _derive_crn_seeds(sc["scenario_id"], r_num, decision_idx, rollouts)
            a4_scorer_fn: Optional[Callable[[Dict[str, Any]], Tuple[float, float]]] = None
            if a4_eval is not None and a4_max_rounds > 0:
                _dsum = cv.summarize_deck_for_combat_value(adapted["player"].get("deck") or ())
                _base_ctx = {
                    "character": ch.upper(),
                    "act": sc_act,
                    "floor": sc_floor,
                    "ascension": asc,
                    "room_type": str(sc["room_type"]),
                    "encounter_id": str(sc["encounter_id"]),
                    "potions_count": 0,
                    "deck_summary": _dsum,
                }
                a4_scorer_fn = lambda rs, _ctx=_base_ctx: a4_eval.score_trunc_snap(rs, _ctx)
            crn_res, f_ms, n_fights = _evaluate_candidates_crn(
                cli,
                cands,
                seeds,
                batch_size=batch_size,
                ent_to_idx=ent_to_idx,
                hydrator=hydrator,
                ch_title=ch_title,
                ascension=asc,
                scenario_seed=sc["seed"],
                cards_played_this_turn=cards_played,
                attacks_played_this_turn=attacks_played,
                last_played_card_id=last_card_id,
                last_hand_ids=last_hand_ids,
                last_adapted=last_adapted,
                tag_counter=tag_counter,
                min_win_margin=min_win_margin,
                min_hp_margin=min_hp_margin,
                use_batch=use_batch,
                slim_state=slim_state,
                wave_timeout=wave_timeout,
                fast_greedy=fast_greedy,
                a4_max_rounds=(a4_max_rounds if a4_scorer_fn is not None else 0),
                a4_scorer=a4_scorer_fn,
                halving_keep=halving_keep,
            )
            fork_total_ms += f_ms
            fork_fights += n_fights

            all_bad = bool(crn_res["summaries"]) and all(
                (int(c.get("errors") or 0) + int(c.get("truncated") or 0) + int(c.get("aborted") or 0))
                >= max(1, int(c.get("n") or 0))
                for c in crn_res["summaries"]
            )
            if label_fp is not None and not all_bad:
                snap = cv.extract_turn_snapshot_from_adapted_state(adapted)
                obs = extract_full_obs_state(
                    adapted,
                    cards_played_this_turn=cards_played,
                    attacks_played_this_turn=attacks_played,
                )
                pending_label_rec = {
                    "record_type": "fork_crn_turn_labels",
                    "build_id": "v0.115.0",
                    "parent_policy": parent_policy,
                    "scenario_id": sc["scenario_id"],
                    "character": ch.upper(),
                    "act": sc_act,
                    "floor": sc_floor,
                    "room_type": str(sc["room_type"]),
                    "encounter_id": str(sc["encounter_id"]),
                    "round": r_num,
                    "decision_idx": decision_idx,
                    "hp_before_turn": int((state.get("player") or {}).get("hp") or 0),
                    "max_hp": int((state.get("player") or {}).get("max_hp") or sc["max_hp"]),
                    "energy": int(state.get("energy") or 0),
                    "stars": int(state.get("stars") or 0),
                    "seeds": seeds,
                    "turn_snapshot": snap,
                    "obs_state": obs,
                    "candidates": crn_res["summaries"],
                    "paired_vs_beam0": crn_res["paired_vs_beam0"],
                    "best_crn_idx": crn_res["best_crn_idx"],
                    "chosen_idx": crn_res["chosen_idx"],
                    "flipped_from_beam0": crn_res["flipped_from_beam0"],
                }

            if mode == "exit_topk" and crn_res["flipped_from_beam0"]:
                flipped_turns += 1
                win_cand = cands[crn_res["chosen_idx"]]
                chosen_cmd = _candidate_to_sim_cmd(win_cand, ent_to_idx)
                chosen_card_idx = int(win_cand["card_index"])

        resp = cli.send(chosen_cmd)
        if resp.get("type") == "error":
            if chosen_cmd != fallback_cmd:
                resp = cli.send(fallback_cmd)
                chosen_card_idx = int(payload["card_index"]) if payload.get("action") == "play_card" else None
            if resp.get("type") == "error":
                raise RuntimeError(f"action error ({chosen_cmd}): {resp.get('message')}")
        if label_fp is not None and pending_label_rec is not None:
            label_fp.write(json.dumps(pending_label_rec, ensure_ascii=False) + "\n")
            label_fp.flush()
            labels_written += 1
        if chosen_cmd.get("action") == "play_card" and chosen_card_idx is not None:
            co = next((c for c in hand_list if int(c.get("index", -1)) == chosen_card_idx), None)
            cards_played += 1
            if co:
                last_card_id = str(co.get("id") or "")
                if co.get("type") == "Attack":
                    attacks_played += 1
        state = resp

    if not died and not won:
        raise RuntimeError(f"max_steps_exceeded(last_dec={state.get('decision')})")

    hp_after = 0 if died else max(0, int((state.get("player") or {}).get("hp") or 0))
    hp_loss = int(sc["hp_before"]) if died else max(0, int(sc["hp_before"]) - hp_after)
    if turn_start_fp is not None and turn_starts:
        ts_turns = [
            {
                "round": int(item["round"]),
                "hp": int(item["hp"]),
                "rem_hp_loss": int(item["hp"]) if died else max(0, int(item["hp"]) - hp_after),
                "died": bool(died),
                "turn_snapshot": item["turn_snapshot"],
            }
            for item in turn_starts
        ]
        turn_start_fp.write(json.dumps({
            "record_type": "fight_turn_starts",
            "build_id": "v0.115.0",
            "scenario_id": sc["scenario_id"],
            "character": ch.upper(),
            "act": int(sc["act"]),
            "floor": _scenario_floor(sc),
            "room_type": str(sc["room_type"]),
            "encounter_id": str(sc["encounter_id"]),
            "hp_before": int(sc["hp_before"]),
            "hp_after": hp_after,
            "hp_loss": hp_loss,
            "died": bool(died),
            "total_rounds": int(last_round),
            "turns": ts_turns,
        }, ensure_ascii=False) + "\n")
        turn_start_fp.flush()
    return {
        "scenario_id": sc["scenario_id"],
        "mode": mode,
        "character": ch,
        "act": int(sc["act"]),
        "room_type": str(sc["room_type"]),
        "encounter_id": str(sc["encounter_id"]),
        "hp_before": int(sc["hp_before"]),
        "died": died,
        "hp_loss": hp_loss,
        "turns": last_round,
        "forked_turns": forked_turns,
        "flipped_turns": flipped_turns,
        "fork_fights": fork_fights,
        "fork_ms": round(fork_total_ms, 1),
        "warmup_ms": warmup_ms,
        "labels_written": labels_written,
        "wall_sec": round(time.monotonic() - t0, 2),
        "human_died": bool(sc.get("human_died")),
        "human_hp_loss": int(sc.get("human_hp_loss") or 0),
        "human_used_potion": bool(sc.get("human_used_potion")),
    }


def _load_scenarios(
    bench_path: str,
    room_types: str,
    characters: str,
    limit: int,
    done_ids: set[str],
    *,
    offset: int = 0,
    per_char: int = 0,
    per_char_offset: int = 0,
) -> List[Dict[str, Any]]:
    want_rooms = {r.strip().lower() for r in room_types.split(",") if r.strip()}
    want_chars = {c.strip().lower() for c in characters.split(",") if c.strip()} if characters.upper() != "ALL" else set()
    all_rows: List[Dict[str, Any]] = []
    with open(bench_path, "r", encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            sc = json.loads(line)
            if want_rooms and str(sc.get("room_type") or "").lower() not in want_rooms:
                continue
            if want_chars and str(sc.get("character") or "").lower() not in want_chars:
                continue
            all_rows.append(sc)

    if per_char > 0:
        by_char: Dict[str, List[Dict[str, Any]]] = {}
        for sc in all_rows:
            ch = str(sc.get("character") or "").lower()
            by_char.setdefault(ch, []).append(sc)
        selected: List[Dict[str, Any]] = []
        for ch in sorted(by_char.keys()):
            slice_rows = by_char[ch][per_char_offset : per_char_offset + per_char]
            selected.extend(r for r in slice_rows if r["scenario_id"] not in done_ids)
        return selected[:limit] if limit > 0 else selected

    sliced = all_rows[offset:]
    rows: List[Dict[str, Any]] = []
    for sc in sliced:
        if sc["scenario_id"] in done_ids:
            continue
        rows.append(sc)
        if limit > 0 and len(rows) >= limit:
            break
    return rows


def _load_completed_eval_ids(out_path: str) -> Tuple[set[str], List[Dict[str, Any]]]:
    """Return scenario_ids with BOTH baseline & exit_topk completed, plus existing valid rows."""
    if not out_path or not os.path.isfile(out_path):
        return set(), []
    rows: List[Dict[str, Any]] = []
    modes: Dict[str, set[str]] = {}
    with open(out_path, "r", encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            rows.append(r)
            sid = str(r.get("scenario_id") or "")
            if sid and not r.get("error") and r.get("mode") in ("baseline", "exit_topk"):
                modes.setdefault(sid, set()).add(r["mode"])
    done = {sid for sid, ms in modes.items() if "baseline" in ms and "exit_topk" in ms}
    return done, rows


def summarize_paired_eval(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    by_id_b = {r["scenario_id"]: r for r in rows if r.get("mode") == "baseline" and not r.get("error")}
    by_id_e = {r["scenario_id"]: r for r in rows if r.get("mode") == "exit_topk" and not r.get("error")}
    shared = sorted(set(by_id_b.keys()) & set(by_id_e.keys()))
    n = len(shared)
    if n == 0:
        return {"n": 0}
    w_b = sum(0 if by_id_b[s]["died"] else 1 for s in shared)
    w_e = sum(0 if by_id_e[s]["died"] else 1 for s in shared)
    diffs = [float(by_id_e[s]["hp_loss"] - by_id_b[s]["hp_loss"]) for s in shared]
    mean_d = sum(diffs) / float(n)
    var_d = sum((x - mean_d) ** 2 for x in diffs) / float(n - 1) if n > 1 else 0.0
    se_d = math.sqrt(var_d / float(n)) if n > 1 else 0.0
    wins_vs = sum(1 for s in shared if (not by_id_e[s]["died"] and by_id_b[s]["died"]) or (by_id_e[s]["died"] == by_id_b[s]["died"] and by_id_e[s]["hp_loss"] < by_id_b[s]["hp_loss"]))
    loss_vs = sum(1 for s in shared if (by_id_e[s]["died"] and not by_id_b[s]["died"]) or (by_id_e[s]["died"] == by_id_b[s]["died"] and by_id_e[s]["hp_loss"] > by_id_b[s]["hp_loss"]))
    forked_t = sum(int(by_id_e[s].get("forked_turns") or 0) for s in shared)
    flipped_t = sum(int(by_id_e[s].get("flipped_turns") or 0) for s in shared)
    return {
        "n": n,
        "base_win_rate": round(w_b / float(n), 4),
        "exit_win_rate": round(w_e / float(n), 4),
        "win_delta_pp": round((w_e - w_b) * 100.0 / float(n), 2),
        "base_mean_hp_loss": round(sum(by_id_b[s]["hp_loss"] for s in shared) / float(n), 2),
        "exit_mean_hp_loss": round(sum(by_id_e[s]["hp_loss"] for s in shared) / float(n), 2),
        "hp_loss_delta": round(mean_d, 2),
        "hp_loss_se": round(se_d, 2),
        "t": round(mean_d / se_d, 2) if se_d > 1e-9 else 0.0,
        "wlt": f"{wins_vs}W/{loss_vs}L/{n - wins_vs - loss_vs}T",
        "forked_turns": forked_t,
        "flipped_turns": flipped_t,
        "flip_rate": round(flipped_t / float(forked_t), 3) if forked_t else 0.0,
    }


def _done_sidecar_path(out_path: str) -> str:
    return f"{out_path}.done"


def _turn_starts_sidecar_path(out_path: str) -> str:
    return f"{out_path}.turn_starts.jsonl"


def _load_completed_label_ids(out_path: str) -> set[str]:
    done: set[str] = set()
    sidecar = _done_sidecar_path(out_path)
    if os.path.isfile(sidecar):
        with open(sidecar, "r", encoding="utf-8") as fp:
            for line in fp:
                sid = line.strip()
                if sid:
                    done.add(sid)
    return done


def _append_done_id(out_path: str, scenario_id: str) -> None:
    with open(_done_sidecar_path(out_path), "a", encoding="utf-8") as fp:
        fp.write(f"{scenario_id}\n")
        fp.flush()


def _partition_scenarios(scenarios: Sequence[Dict[str, Any]], workers: int) -> List[List[Dict[str, Any]]]:
    """Distribute scenarios evenly across workers without `mod 6` character aliasing."""
    w = max(1, min(int(workers), len(scenarios)))
    chunks: List[List[Dict[str, Any]]] = [[] for _ in range(w)]
    buckets: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for sc in scenarios:
        key = (str(sc.get("character") or "").lower(), str(sc.get("room_type") or "").lower())
        buckets.setdefault(key, []).append(sc)
    offset = 0
    for key in sorted(buckets.keys()):
        items = buckets[key]
        for j, sc in enumerate(items):
            chunks[(offset + j) % w].append(sc)
        offset = (offset + len(items)) % w
    return chunks


def _run_parallel_workers(args: argparse.Namespace, scenarios: Sequence[Dict[str, Any]]) -> int:
    """Fan out independent single-worker `fork_exit.py` subprocesses across CPU cores."""
    chunks = _partition_scenarios(scenarios, args.workers)
    w_cnt = len(chunks)
    use_label_out = args.cmd == "labels"
    merged_label_path = args.out if use_label_out else args.dump_labels

    with tempfile.TemporaryDirectory(prefix="sts2_ex_w_") as tmpdir:
        procs: List[Tuple[int, subprocess.Popen[bytes], str, str]] = []
        try:
            for wi, chunk in enumerate(chunks):
                bench_w = os.path.join(tmpdir, f"bench_{wi}.jsonl")
                with open(bench_w, "w", encoding="utf-8") as bf:
                    for sc in chunk:
                        bf.write(json.dumps(sc, ensure_ascii=False) + "\n")
                out_w = os.path.join(tmpdir, f"out_{wi}.jsonl")
                lbl_w = out_w if use_label_out else (os.path.join(tmpdir, f"lbl_{wi}.jsonl") if args.dump_labels else "")
                cmd = [
                    sys.executable,
                    "-u",
                    os.path.abspath(__file__),
                    args.cmd,
                    "--bench", bench_w,
                    "--catalog", args.catalog,
                    "--room-types", args.room_types,
                    "--characters", "ALL",
                    "--workers", "1",
                    "--top-k", str(args.top_k),
                    "--rollouts", str(args.rollouts),
                    "--batch-size", str(args.batch_size),
                    "--wave-timeout", str(args.wave_timeout),
                    "--min-win-margin", str(args.min_win_margin),
                    "--min-hp-margin", str(args.min_hp_margin),
                    "--max-turns-per-fight", str(args.max_turns_per_fight),
                    "--max-forks-per-round", str(args.max_forks_per_round),
                    "--dotnet-bin", args.dotnet_bin,
                    "--out", out_w,
                ]
                if not use_label_out and lbl_w:
                    cmd.extend(["--dump-labels", lbl_w])
                if bool(getattr(args, "enable_batch", False) and not getattr(args, "no_batch", False)):
                    cmd.append("--enable-batch")
                if args.no_slim:
                    cmd.append("--no-slim")
                if getattr(args, "fast_greedy", False):
                    cmd.append("--fast-greedy")
                if getattr(args, "warmup_jit", False):
                    cmd.append("--warmup-jit")
                if getattr(args, "no_warmup_jit", False):
                    cmd.append("--no-warmup-jit")
                if getattr(args, "a4_value", ""):
                    cmd.extend(["--a4-value", str(args.a4_value)])
                if int(getattr(args, "a4_max_rounds", 0) or 0) > 0:
                    cmd.extend(["--a4-max-rounds", str(int(args.a4_max_rounds))])
                if int(getattr(args, "halving_keep", 0) or 0) > 0:
                    cmd.extend(["--halving-keep", str(int(args.halving_keep))])
                if getattr(args, "parent_crn_path", ""):
                    cmd.extend(["--parent-crn-path", str(args.parent_crn_path)])
                print(f"[fork_exit] spawning worker {wi + 1}/{w_cnt} (scenarios={len(chunk)}, batch={args.batch_size})")
                procs.append((wi, subprocess.Popen(cmd), out_w, lbl_w))

            rc_any = 0
            for wi, proc, _out_w, _lbl_w in procs:
                rc = proc.wait()
                if rc != 0:
                    print(f"[fork_exit] worker {wi + 1} exited rc={rc}", file=sys.stderr)
                    rc_any = rc
        except BaseException:
            for _wi, proc, _out_w, _lbl_w in procs:
                if proc.poll() is None:
                    proc.terminate()
            for _wi, proc, _out_w, _lbl_w in procs:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            raise

        # Merge worker outputs into target files as workers complete (append when resuming).
        out_mode = "a" if args.resume else "w"
        if args.cmd == "eval":
            with open(args.out, out_mode, encoding="utf-8") as dst:
                for _wi, _proc, out_w, _lbl_w in procs:
                    if os.path.isfile(out_w):
                        with open(out_w, "r", encoding="utf-8") as src:
                            for line in src:
                                dst.write(line)
            if merged_label_path:
                with open(merged_label_path, out_mode, encoding="utf-8") as ldst:
                    for _wi, _proc, _out_w, lbl_w in procs:
                        if lbl_w and os.path.isfile(lbl_w):
                            with open(lbl_w, "r", encoding="utf-8") as src:
                                for line in src:
                                    ldst.write(line)
            _done_all, eval_rows = _load_completed_eval_ids(args.out)
            print(f"[fork_exit] PAIRED SUMMARY: {json.dumps(summarize_paired_eval(eval_rows), ensure_ascii=False)}")
        else:
            merged_rows = 0
            with open(args.out, out_mode, encoding="utf-8") as dst:
                for _wi, _proc, out_w, _lbl_w in procs:
                    if os.path.isfile(out_w):
                        with open(out_w, "r", encoding="utf-8") as src:
                            for line in src:
                                if line.strip():
                                    dst.write(line)
                                    merged_rows += 1
            for _wi, _proc, out_w, _lbl_w in procs:
                done_w = _done_sidecar_path(out_w)
                if os.path.isfile(done_w):
                    with open(done_w, "r", encoding="utf-8") as dsrc:
                        for line in dsrc:
                            sid = line.strip()
                            if sid:
                                _append_done_id(args.out, sid)
            ts_dst_path = _turn_starts_sidecar_path(args.out)
            ts_rows = 0
            with open(ts_dst_path, out_mode, encoding="utf-8") as tsdst:
                for _wi, _proc, out_w, _lbl_w in procs:
                    ts_w = _turn_starts_sidecar_path(out_w)
                    if os.path.isfile(ts_w):
                        with open(ts_w, "r", encoding="utf-8") as tssrc:
                            for line in tssrc:
                                if line.strip():
                                    tsdst.write(line)
                                    ts_rows += 1
            print(f"[fork_exit] MERGED labels={merged_rows} turn_starts={ts_rows} across workers={w_cnt} -> {args.out}")
        return rc_any


def main() -> int:
    _apply_pure_heuristic_env()
    ap = argparse.ArgumentParser(description="ExIt Top-K Beam lookahead & CRN combat label collector")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def _common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--bench", default=DEFAULT_BENCH)
        p.add_argument("--catalog", default=DEFAULT_CATALOG)
        p.add_argument("--room-types", default="elite,boss", help="Comma-separated room types")
        p.add_argument("--characters", default="ALL", help="Comma-separated characters or ALL")
        p.add_argument("--limit", type=int, default=0, help="Max scenarios to run (0=all)")
        p.add_argument("--offset", type=int, default=0, help="Skip first N filtered scenarios")
        p.add_argument("--per-char", type=int, default=0, help="Balanced slice: take N scenarios per character (0=off)")
        p.add_argument("--per-char-offset", type=int, default=0, help="Skip first N scenarios per character")
        p.add_argument("--resume", action="store_true", help="Append and skip already-completed scenario_ids in --out (eval & labels)")
        p.add_argument("--top-k", type=int, default=4, help="Top-K distinct first actions from Beam")
        p.add_argument("--rollouts", type=int, default=8, help="CRN reshuffled worlds per candidate")
        p.add_argument("--batch-size", type=int, default=4, help="Concurrent forked children per wave (per worker)")
        p.add_argument("--wave-timeout", type=float, default=120.0, help="Per-wave I/O timeout seconds before marking truncated")
        p.add_argument("--workers", type=int, default=1, help="Parallel Python worker subprocesses (A3; 4 vCPU sweet spot: --workers 4 --batch-size 1)")
        p.add_argument("--enable-batch", action="store_true", help="Opt-in experimental A1 exec_batch turn-plan batching (NOT step-equivalent to Beam)")
        p.add_argument("--no-batch", action="store_true", help="Deprecated no-op (exec_batch is disabled by default for exact Beam parity)")
        p.add_argument("--no-slim", action="store_true", help="Disable A1 slim_state card description deduplication")
        p.add_argument("--fast-greedy", action="store_true", help="Use in-process C# A2 fast_greedy rollout policy (skips Python/IPC inside child fights)")
        p.add_argument("--warmup-jit", action="store_true", help="Warm sts2.dll JIT in parent via dummy-seed FastGreedy before each scenario (default ON with --fast-greedy)")
        p.add_argument("--no-warmup-jit", action="store_true", help="Disable parent JIT warmup even when --fast-greedy is enabled")
        p.add_argument("--a4-value", default="", help="Path to trained A4 truncation value JSON (a4_trunc_value_gbdt_v1)")
        p.add_argument("--a4-max-rounds", type=int, default=0, help="Truncate FastGreedy rollouts after K rounds and score with --a4-value (0=off)")
        p.add_argument("--halving-keep", type=int, default=0, help="Successive halving: run rollouts/2 on all K, keep beam0 + top (M-1) for remaining rollouts (0=off)")
        p.add_argument("--parent-crn-path", default="", help="Optional CRN reranker JSON for Round-2 on-policy parent trajectory (children stay FastGreedy; candidates stay Beam-ordered)")
        p.add_argument("--min-win-margin", type=float, default=0.0)
        p.add_argument("--min-hp-margin", type=float, default=1.0)
        p.add_argument("--max-turns-per-fight", type=int, default=0, help="Cap forked decisions per fight (0=unlimited)")
        p.add_argument("--max-forks-per-round", type=int, default=0, help="Cap forked decisions per combat round (0=unlimited; set 1 for true multi-round coverage)")
        p.add_argument("--dotnet-bin", default="dotnet")
        p.add_argument("--out", required=True, help="Output JSONL path")

    p_eval = sub.add_parser("eval", help="Paired baseline vs ExIt Top-K CRN evaluation")
    _common(p_eval)
    p_eval.add_argument("--dump-labels", default="", help="Optional JSONL path to emit CRN labels simultaneously")

    p_lbl = sub.add_parser("labels", help="Collect de-censored CRN paired labels under baseline play")
    _common(p_lbl)

    args = ap.parse_args()
    if platform.system() != "Linux":
        print(f"[fork_exit] ERROR: OS fork(2) requires Linux (current OS: {platform.system()})", file=sys.stderr)
        return 2

    done_ids: set[str] = set()
    eval_rows: List[Dict[str, Any]] = []
    if args.resume:
        if args.cmd == "eval":
            done_ids, eval_rows = _load_completed_eval_ids(args.out)
        else:
            done_ids = _load_completed_label_ids(args.out)
    scenarios = _load_scenarios(
        args.bench, args.room_types, args.characters, args.limit, done_ids,
        offset=args.offset, per_char=args.per_char, per_char_offset=args.per_char_offset,
    )
    use_batch = bool(args.enable_batch and not args.no_batch)
    slim_state = not args.no_slim
    fast_greedy = bool(args.fast_greedy)
    warmup_jit = bool((args.warmup_jit or fast_greedy) and not args.no_warmup_jit)
    a4_max_rounds = max(0, int(args.a4_max_rounds or 0))
    halving_keep = max(0, int(args.halving_keep or 0))
    parent_crn_path = str(args.parent_crn_path or "").strip()
    parent_policy = "r20_beam"
    if parent_crn_path:
        if not os.path.isfile(parent_crn_path):
            print(f"[fork_exit] ERROR: --parent-crn-path not found: {parent_crn_path}", file=sys.stderr)
            return 2
        parent_crn_path = os.path.abspath(parent_crn_path)
        os.environ["STS2_CRN_RERANKER_ENABLED"] = "1"
        os.environ["STS2_CRN_RERANKER_PATH"] = parent_crn_path
        os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
        os.environ.setdefault("OMP_NUM_THREADS", "1")
        parent_policy = f"crn:{os.path.basename(parent_crn_path)}"
    a4_eval: Optional[A4TruncValueEvaluator] = None
    if a4_max_rounds > 0:
        if not args.a4_value:
            print("[fork_exit] ERROR: --a4-max-rounds > 0 requires --a4-value <json>", file=sys.stderr)
            return 2
        if not fast_greedy:
            print("[fork_exit] ERROR: --a4-max-rounds currently requires --fast-greedy", file=sys.stderr)
            return 2
        a4_eval = A4TruncValueEvaluator(args.a4_value)
    print(
        f"[fork_exit] mode={args.cmd} scenarios={len(scenarios)} skipped_done={len(done_ids)} "
        f"workers={args.workers} top_k={args.top_k} rollouts={args.rollouts} batch={args.batch_size} "
        f"wave_timeout={args.wave_timeout} exec_batch={use_batch} slim_state={slim_state} "
        f"fast_greedy={fast_greedy} warmup_jit={warmup_jit} a4_k={a4_max_rounds} halving_keep={halving_keep} parent={parent_policy}"
    )
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    label_path = args.out if args.cmd == "labels" else args.dump_labels
    if label_path:
        os.makedirs(os.path.dirname(os.path.abspath(label_path)), exist_ok=True)

    if args.workers > 1 and len(scenarios) > 1:
        return _run_parallel_workers(args, _balance_scenarios_by_char(scenarios))
    if not scenarios:
        if args.cmd == "eval":
            print(f"[fork_exit] PAIRED SUMMARY: {json.dumps(summarize_paired_eval(eval_rows), ensure_ascii=False)}")
        return 0

    hydrator = hs.CatalogHydrator(args.catalog)
    tag_counter = [0]
    with fr.ForkHeadlessClient(dotnet_bin=args.dotnet_bin, fork_env=True, timeout_sec=30.0) as cli:
        init_res = cli.send({"cmd": "fork_init"})
        if not init_res.get("ok"):
            raise RuntimeError(f"fork_init failed: {init_res}")

        label_fp = open(label_path, "a", encoding="utf-8") if label_path else None
        out_mode = "a" if args.resume else "w"
        turn_start_fp = open(_turn_starts_sidecar_path(args.out), out_mode, encoding="utf-8") if args.cmd == "labels" else None
        out_fp = open(args.out, out_mode, encoding="utf-8") if args.cmd == "eval" else None
        warmed_chars: set[str] = set()
        try:
            for i, sc in enumerate(scenarios, start=1):
                ch_key = str(sc.get("character") or "").lower()
                do_warm = warmup_jit and (ch_key not in warmed_chars)
                if args.cmd == "labels":
                    try:
                        res = run_scenario(
                            cli, sc, hydrator,
                            mode="labels",
                            top_k=args.top_k,
                            rollouts=args.rollouts,
                            batch_size=args.batch_size,
                            min_win_margin=args.min_win_margin,
                            min_hp_margin=args.min_hp_margin,
                            max_turns_per_fight=args.max_turns_per_fight,
                            max_forks_per_round=args.max_forks_per_round,
                            tag_counter=tag_counter,
                            label_fp=label_fp,
                            turn_start_fp=turn_start_fp,
                            use_batch=use_batch,
                            slim_state=slim_state,
                            wave_timeout=args.wave_timeout,
                            fast_greedy=fast_greedy,
                            warmup_jit=do_warm,
                            a4_eval=a4_eval,
                            a4_max_rounds=a4_max_rounds,
                            halving_keep=halving_keep,
                            parent_policy=parent_policy,
                        )
                        if do_warm:
                            warmed_chars.add(ch_key)
                        _append_done_id(args.out, sc["scenario_id"])
                        ms_fi = (res["fork_ms"] / res["fork_fights"]) if res["fork_fights"] else 0.0
                        print(
                            f"[{i}/{len(scenarios)}] {sc['scenario_id']} forked={res['forked_turns']} "
                            f"fights={res['fork_fights']} fork_s={res['fork_ms']/1000:.2f} ({ms_fi:.0f}ms/fi) "
                            f"warm_s={res['warmup_ms']/1000:.2f} labels={res['labels_written']} wall={res['wall_sec']}s"
                        )
                    except Exception as exc:
                        print(f"[{i}/{len(scenarios)}] {sc['scenario_id']} ERROR: {exc}", file=sys.stderr)
                else:
                    try:
                        rb = run_scenario(
                            cli, sc, hydrator,
                            mode="baseline",
                            top_k=0,
                            rollouts=0,
                            batch_size=args.batch_size,
                            min_win_margin=args.min_win_margin,
                            min_hp_margin=args.min_hp_margin,
                            max_turns_per_fight=0,
                            max_forks_per_round=0,
                            tag_counter=tag_counter,
                            use_batch=use_batch,
                            slim_state=slim_state,
                            wave_timeout=args.wave_timeout,
                            fast_greedy=fast_greedy,
                            warmup_jit=do_warm,
                            a4_eval=a4_eval,
                            a4_max_rounds=a4_max_rounds,
                            halving_keep=halving_keep,
                            parent_policy=parent_policy,
                        )
                        if do_warm:
                            warmed_chars.add(ch_key)
                        re_ = run_scenario(
                            cli, sc, hydrator,
                            mode="exit_topk",
                            top_k=args.top_k,
                            rollouts=args.rollouts,
                            batch_size=args.batch_size,
                            min_win_margin=args.min_win_margin,
                            min_hp_margin=args.min_hp_margin,
                            max_turns_per_fight=args.max_turns_per_fight,
                            max_forks_per_round=args.max_forks_per_round,
                            tag_counter=tag_counter,
                            label_fp=label_fp,
                            use_batch=use_batch,
                            slim_state=slim_state,
                            wave_timeout=args.wave_timeout,
                            fast_greedy=fast_greedy,
                            warmup_jit=False,
                            a4_eval=a4_eval,
                            a4_max_rounds=a4_max_rounds,
                            halving_keep=halving_keep,
                            parent_policy=parent_policy,
                        )
                        for r in (rb, re_):
                            eval_rows.append(r)
                            if out_fp is not None:
                                out_fp.write(json.dumps(r, ensure_ascii=False) + "\n")
                                out_fp.flush()
                        ms_fi = (re_["fork_ms"] / re_["fork_fights"]) if re_["fork_fights"] else 0.0
                        print(
                            f"[{i}/{len(scenarios)}] {sc['scenario_id']} "
                            f"base={'DEAD' if rb['died'] else rb['hp_loss']} vs "
                            f"exit={'DEAD' if re_['died'] else re_['hp_loss']} "
                            f"flips={re_['flipped_turns']}/{re_['forked_turns']} "
                            f"fights={re_['fork_fights']} fork_s={re_['fork_ms']/1000:.2f} ({ms_fi:.0f}ms/fi) "
                            f"warm_s={rb['warmup_ms']/1000:.2f} wall={re_['wall_sec']}s"
                        )
                    except Exception as exc:
                        print(f"[{i}/{len(scenarios)}] {sc['scenario_id']} ERROR: {exc}", file=sys.stderr)
                        err_row = {"scenario_id": sc["scenario_id"], "error": str(exc)}
                        if out_fp is not None:
                            out_fp.write(json.dumps(err_row, ensure_ascii=False) + "\n")
                            out_fp.flush()
        finally:
            if label_fp is not None:
                label_fp.close()
            if turn_start_fp is not None:
                turn_start_fp.close()
            if out_fp is not None:
                out_fp.close()

    if args.cmd == "eval":
        summ = summarize_paired_eval(eval_rows)
        print(f"[fork_exit] PAIRED SUMMARY: {json.dumps(summ, ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""
Local Headless STS2 Self-Play Sampler (Phase 3).

Bridges the locally compiled `Sts2Headless.dll` (`wuhao21/sts2-cli`, running against
the user's local `v0.115.0` `sts2.dll`) directly to `sts2_auto`'s deterministic combat
engine (`handle_combat` = lethal knapsack + single-turn Beam Search + potion logic)
and out-of-combat macro engines (`handle_map`, `handle_card_reward`, `handle_shop`,
`handle_rest_site`, `handle_event`, `handle_bundle_select`) with optional controlled
OOC exploration (`--explore-rate`).

Emits structured `combat_outcome` and `macro_decision` JSONL records via
`sts2_auto.core.telemetry_logger` into `.local/telemetry/` (git-ignored).
"""

from __future__ import annotations

import argparse
import atexit
from collections import deque
import concurrent.futures
import copy
import io
import json
import os
import queue
import random
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from sts2_auto.core import telemetry_logger  # noqa: E402
from sts2_auto.core.combat_engine import _is_sly_card  # noqa: E402
from scripts.headless_auditor import CombatAuditTracker, format_samples_by_code, summarize_findings  # noqa: E402

DEFAULT_CATALOG_PATH = os.path.join(PROJECT_DIR, ".local", "catalog_v0.115.0.json")
DEFAULT_HEADLESS_RELEASE_DLL = os.path.join(
    PROJECT_DIR,
    ".local",
    "sim_vendor",
    "sts2-cli",
    "src",
    "Sts2Headless",
    "bin",
    "Release",
    "net9.0",
    "Sts2Headless.dll",
)
DEFAULT_HEADLESS_DEBUG_DLL = os.path.join(
    PROJECT_DIR,
    ".local",
    "sim_vendor",
    "sts2-cli",
    "src",
    "Sts2Headless",
    "bin",
    "Debug",
    "net9.0",
    "Sts2Headless.dll",
)

# STS2 v0.115.0 exhaustive in-combat card_select trigger sets (verified against catalog_v0.115.0.json)
_DISCARD_TRIGGER_CARDS = frozenset({
    "SURVIVOR",
    "PREPARED",
    "ACROBATICS",
    "DAGGER_THROW",
    "HIDDEN_DAGGERS",
    "THE_HERMIT",
    "TOOLS_OF_THE_TRADE",
    "GAMBLING_CHIP",
    "GAMBLERS_BREW",
})

_RETAIN_TRIGGER_CARDS = frozenset({
    "SNAP",
    "WELL_LAID_PLANS",
    "EQUILIBRIUM",
})

_EXHAUST_TRIGGER_CARDS = frozenset({
    "TRUE_GRIT",
    "BURNING_PACT",
    "PURITY",
    "CLEANSE",
    "BRAND",
    "SCAVENGE",
    "TYRANNY",
    "TOASTY_MITTENS",
    "ASHWATER",
})

_TRANSFORM_TRIGGER_CARDS = frozenset({
    "BEGONE",
    "FLORESCENCE",
    "GUARDS",
    "CHARGE",
    "SEANCE",
    "ENTROPY",
})

_UPGRADE_IN_HAND_TRIGGER_CARDS = frozenset({
    "ARMAMENTS",
})

_REPLAY_ENCHANT_IN_HAND_TRIGGER_CARDS = frozenset({
    "TRANSFIGURE",
})

_COPY_OR_REPLAY_IN_HAND_TRIGGER_CARDS = frozenset({
    "NIGHTMARE",
    "DECISIONS_DECISIONS",
    "DUAL_WIELD",
    "HEIRLOOM_HAMMER",
})

_HAND_TO_DRAW_PILE_TRIGGER_CARDS = frozenset({
    "PHOTON_CUT",
    "GLIMMER",
    "THINKING_AHEAD",
})

# Discard/Draw pile -> next turn (top of draw pile or next-turn hand).
# NOTE: HOLOGRAM puts the card into your HAND (this turn), NOT the draw pile!
_DISCARD_TO_DRAW_PILE_TRIGGER_CARDS = frozenset({
    "HEADBUTT",
    "COSMIC_INDIFFERENCE",
    "WAH_KI",
    "FOREGONE_CONCLUSION",
})

_TO_DRAW_PILE_TRIGGER_CARDS = _DISCARD_TO_DRAW_PILE_TRIGGER_CARDS | _HAND_TO_DRAW_PILE_TRIGGER_CARDS

_FREE_PLAY_DISCOVER_TRIGGER_CARDS = frozenset({
    "ABUNDANCE",
    "DISCOVERY",
    "SPLASH",
    "ATTACK_POTION",
    "SKILL_POTION",
    "POWER_POTION",
    "COLORLESS_POTION",
    "LIQUID_MEMORIES",
    "TOUCH_OF_INSANITY",
})

_POSITIVE_HAND_SELECT_TRIGGERS = (
    _RETAIN_TRIGGER_CARDS
    | _UPGRADE_IN_HAND_TRIGGER_CARDS
    | _REPLAY_ENCHANT_IN_HAND_TRIGGER_CARDS
    | _COPY_OR_REPLAY_IN_HAND_TRIGGER_CARDS
    | _HAND_TO_DRAW_PILE_TRIGGER_CARDS
    | _TO_DRAW_PILE_TRIGGER_CARDS
    | _FREE_PLAY_DISCOVER_TRIGGER_CARDS
    | frozenset({
        "HOLOGRAM",
        "GRAVEBLAST",
        "DREDGE",
        "NEOWS_FURY",
        "WISH",
        "LOCKED_IN",
        "SECRET_TECHNIQUE",
        "SECRET_WEAPON",
        "SEEKER_STRIKE",
        "KI_CHANT",
        "QUASAR",
        "STRATAGEM",
        "TOOLBOX",
        "DROPLET_OF_PRECOGNITION",
    })
)

_SLY_OR_DISCARD_PAYOFF_IDS = frozenset({
    "REFLEX",
    "TACTICIAN",
})

_ANCIENT_EVENT_IDS = frozenset({
    "NEOW",
    "OROBAS",
    "PAEL",
    "TEZCATARA",
    "TANX",
    "NONUPEIPE",
    "VAKUU",
    "DARV",
})


def norm_id(raw: Any) -> str:
    s = str(raw or "").upper().strip()
    for pref in ("CARD.", "RELIC.", "POTION.", "ENCHANTMENT.", "ENCOUNTER.", "MONSTER.", "POWER.", "EVENT.", "ACT."):
        if s.startswith(pref):
            s = s[len(pref):]
    return s


def _probe_dotnet_candidate(cand: str) -> Tuple[bool, bool]:
    """Returns (is_usable_dotnet, has_supported_runtime).

    Works on both full .NET SDK hosts and lightweight runtime-only Linux hosts
    (where `dotnet --version` fails because no SDK is installed, while
    `dotnet --list-runtimes` succeeds). Accepts .NET 9 and .NET 10 runtimes
    (`Sts2Headless.runtimeconfig.json` enables `rollForward: LatestMajor`).
    """
    try:
        r = subprocess.run([cand, "--list-runtimes"], capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            out = (r.stdout or "") + "\n" + (r.stderr or "")
            has_supported = (
                "Microsoft.NETCore.App 10." in out
                or "Microsoft.NETCore.App 9." in out
            )
            return True, has_supported
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False, False
    try:
        r2 = subprocess.run([cand, "--version"], capture_output=True, text=True, timeout=5)
        if r2.returncode == 0:
            ver = (r2.stdout or "").strip()
            return True, ver.startswith(("10.", "9."))
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    return False, False


def find_dotnet(explicit_bin: Optional[str] = None) -> str:
    raw_candidates: List[str] = []
    if explicit_bin:
        raw_candidates.append(os.path.expanduser(explicit_bin.strip()))
    env_bin = os.environ.get("STS2_DOTNET_BIN", "").strip()
    if env_bin:
        raw_candidates.append(os.path.expanduser(env_bin))
    dotnet_root = os.environ.get("DOTNET_ROOT", "").strip()
    if dotnet_root:
        raw_candidates.append(os.path.join(os.path.expanduser(dotnet_root), "dotnet"))
    raw_candidates.extend([
        os.path.expanduser("~/.dotnet-arm64/dotnet"),
        os.path.expanduser("~/.dotnet10/dotnet"),
        os.path.expanduser("~/.dotnet/dotnet"),
        "dotnet",
    ])
    seen = set()
    fallback: Optional[str] = None
    for cand in raw_candidates:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        usable, has_supported = _probe_dotnet_candidate(cand)
        if usable and has_supported:
            return cand
        if usable and fallback is None:
            fallback = cand
    return fallback or (explicit_bin or "dotnet")


def resolve_headless_dll(explicit_path: Optional[str] = None) -> str:
    if explicit_path:
        return os.path.abspath(explicit_path)
    if os.path.isfile(DEFAULT_HEADLESS_RELEASE_DLL):
        return DEFAULT_HEADLESS_RELEASE_DLL
    if os.path.isfile(DEFAULT_HEADLESS_DEBUG_DLL):
        return DEFAULT_HEADLESS_DEBUG_DLL
    raise FileNotFoundError(
        f"Sts2Headless.dll not found at {DEFAULT_HEADLESS_RELEASE_DLL} or {DEFAULT_HEADLESS_DEBUG_DLL}"
    )


# ─────────────────────────────────────────────────────────────────────────────
# Catalog Hydration & SmartFormat Rendering
# ─────────────────────────────────────────────────────────────────────────────

class CatalogHydrator:
    """Hydrates sts2-cli raw cards/relics/potions with clean live v0.115.0 catalog text."""

    def __init__(self, catalog_data: Optional[Dict[str, Any]] = None):
        self.cards: Dict[str, Dict[str, Any]] = {}
        self.relics: Dict[str, Dict[str, Any]] = {}
        self.potions: Dict[str, Dict[str, Any]] = {}
        self.enchantments: Dict[str, Dict[str, Any]] = {}
        self.acts: Dict[str, Dict[str, Any]] = {}
        self.build_id: str = "v0.115.0"
        if isinstance(catalog_data, dict):
            self.build_id = str(catalog_data.get("build_id") or self.build_id)
            for c in (catalog_data.get("cards") or []):
                if isinstance(c, dict):
                    cid = norm_id(c.get("id"))
                    if cid:
                        base_v = c.get("base") if isinstance(c.get("base"), dict) else {}
                        upg_v = c.get("upgraded") if isinstance(c.get("upgraded"), dict) else {}

                        def _norm_cost(val: Any) -> Any:
                            if val is None:
                                return None
                            s = str(val).strip().upper()
                            if s == "X":
                                return "X"
                            try:
                                return int(s)
                            except (TypeError, ValueError):
                                return val

                        norm_entry = dict(c)
                        if norm_entry.get("cost") is None and base_v.get("cost") is not None:
                            norm_entry["cost"] = _norm_cost(base_v.get("cost"))
                        elif norm_entry.get("cost") is not None:
                            norm_entry["cost"] = _norm_cost(norm_entry.get("cost"))
                        if norm_entry.get("upgraded_cost") is None and upg_v.get("cost") is not None:
                            norm_entry["upgraded_cost"] = _norm_cost(upg_v.get("cost"))
                        elif norm_entry.get("upgraded_cost") is not None:
                            norm_entry["upgraded_cost"] = _norm_cost(norm_entry.get("upgraded_cost"))
                        if norm_entry.get("star_cost") is None and base_v.get("star_cost") is not None:
                            norm_entry["star_cost"] = _norm_cost(base_v.get("star_cost"))
                        elif norm_entry.get("star_cost") is not None:
                            norm_entry["star_cost"] = _norm_cost(norm_entry.get("star_cost"))
                        if norm_entry.get("upgraded_star_cost") is None and upg_v.get("star_cost") is not None:
                            norm_entry["upgraded_star_cost"] = _norm_cost(upg_v.get("star_cost"))
                        elif norm_entry.get("upgraded_star_cost") is not None:
                            norm_entry["upgraded_star_cost"] = _norm_cost(norm_entry.get("upgraded_star_cost"))
                        if not norm_entry.get("description") and base_v.get("description"):
                            norm_entry["description"] = str(base_v.get("description") or "")
                        if not norm_entry.get("upgraded_description") and upg_v.get("description"):
                            norm_entry["upgraded_description"] = str(upg_v.get("description") or "")
                        if not norm_entry.get("keywords") and base_v.get("keywords"):
                            norm_entry["keywords"] = list(base_v.get("keywords") or [])
                        if not norm_entry.get("upgraded_keywords") and upg_v.get("keywords"):
                            norm_entry["upgraded_keywords"] = list(upg_v.get("keywords") or [])
                        if not norm_entry.get("target_type") and base_v.get("target_type"):
                            norm_entry["target_type"] = base_v.get("target_type")
                        self.cards[cid] = norm_entry
            for r in (catalog_data.get("relics") or []):
                if isinstance(r, dict):
                    rid = norm_id(r.get("id"))
                    if rid:
                        self.relics[rid] = r
            for p in (catalog_data.get("potions") or []):
                if isinstance(p, dict):
                    pid = norm_id(p.get("id"))
                    if pid:
                        self.potions[pid] = p
            for e in (catalog_data.get("enchantments") or []):
                if isinstance(e, dict):
                    eid = norm_id(e.get("id"))
                    if eid:
                        self.enchantments[eid] = e
            for a in (catalog_data.get("acts") or []):
                if isinstance(a, dict):
                    aid = norm_id(a.get("id"))
                    if aid:
                        self.acts[aid] = a

    @classmethod
    def from_file(cls, path: Optional[str]) -> "CatalogHydrator":
        if path and os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as fp:
                return cls(json.load(fp))
        return cls({})

    def populate_wiki_cache(self, wiki_cache: Dict[str, Any]) -> None:
        """Pre-populates sts2_auto.state.WIKI_CARD_CACHE so no HTTP lookup is ever needed."""
        for cid, entry in self.cards.items():
            rec = {
                "id": cid,
                "name": entry.get("name") or cid,
                "type": entry.get("type") or "Skill",
                "rarity": entry.get("rarity") or "Common",
                "cost": entry.get("cost"),
                "star_cost": entry.get("star_cost"),
                "description": entry.get("description") or "",
                "upgraded_cost": entry.get("upgraded_cost"),
                "upgraded_description": entry.get("upgraded_description") or "",
            }
            wiki_cache[cid] = rec
            cname = str(entry.get("name") or "").upper().strip()
            if cname:
                wiki_cache[cname] = rec

    def render_smart_text(
        self,
        template: str,
        stats: Optional[Dict[str, Any]] = None,
        is_upgraded: bool = False,
        in_combat: bool = False,
    ) -> str:
        text = str(template or "")
        if not text:
            return ""
        # Strip BBCode tags just in case
        text = re.sub(r"\[/?[a-zA-Z_][a-zA-Z0-9_=]*\]", "", text)
        if "{" not in text:
            return text.strip()

        stat_map = {str(k).lower(): v for k, v in (stats or {}).items() if v is not None}

        # Resolve simple {IfUpgraded:show:A|B} and {InCombat:show:A|B}
        def _repl_cond(m: re.Match) -> str:
            key = m.group(1).lower()
            parts = m.group(2).split("|")
            flag = is_upgraded if key == "ifupgraded" else in_combat
            if flag:
                return parts[0]
            return parts[1] if len(parts) > 1 else ""

        for _ in range(3):
            new_text = re.sub(r"\{(IfUpgraded|InCombat):show:([^{}]*)\}", _repl_cond, text, flags=re.IGNORECASE)
            if new_text == text:
                break
            text = new_text

        # Resolve {Var:energyIcons()} / {Var:starIcons()}
        def _repl_icons(m: re.Match) -> str:
            var = m.group(1).lower()
            kind = m.group(2).lower()
            val = stat_map.get(var, 1)
            try:
                cnt = max(0, int(val))
            except (TypeError, ValueError):
                cnt = 1
            if "star" in kind:
                return f"{cnt} Star"
            return f"{cnt} Energy"

        text = re.sub(r"\{([A-Za-z0-9_]+):(energyIcons|starIcons)\(\)\}", _repl_icons, text, flags=re.IGNORECASE)

        # Resolve {Var:choose(N):match_text|other_text} (e.g. {HitCount:choose(2):twice|{HitCount} times})
        def _repl_choose(m: re.Match) -> str:
            var = m.group(1).lower()
            target_v = m.group(2).strip()
            yes_txt = m.group(3)
            no_txt = m.group(4)
            val = stat_map.get(var)
            if val is None and var.endswith("power"):
                val = stat_map.get(var[:-5])
            if val is not None and str(val).strip() == target_v:
                return yes_txt
            return no_txt

        for _ in range(2):
            new_text = re.sub(
                r"\{([A-Za-z0-9_]+):choose\(([^)]+)\):([^{}|]*)\|([^{}]*)\}",
                _repl_choose,
                text,
                flags=re.IGNORECASE,
            )
            if new_text == text:
                break
            text = new_text

        # Resolve {Var:plural:singular|plural}
        def _repl_plural(m: re.Match) -> str:
            var = m.group(1).lower()
            sing = m.group(2)
            plur = m.group(3)
            val = stat_map.get(var, 1)
            try:
                return sing if int(val) == 1 else plur
            except (TypeError, ValueError):
                return plur

        text = re.sub(r"\{([A-Za-z0-9_]+):plural:([^{}|]*)\|([^{}]*)\}", _repl_plural, text, flags=re.IGNORECASE)

        # Resolve {Var:diff()} / {Var:inverseDiff()} / {Var}
        def _repl_var(m: re.Match) -> str:
            var = m.group(1).lower()
            if var in stat_map:
                return str(stat_map[var])
            # Try stripping trailing 'power' or 'var'
            if var.endswith("power") and var[:-5] in stat_map:
                return str(stat_map[var[:-5]])
            return m.group(0)

        text = re.sub(r"\{([A-Za-z0-9_]+)(?::(?:diff|inverseDiff)\(\))?\}", _repl_var, text)
        return re.sub(r"\s+", " ", text).strip()

    def hydrate_card(self, raw: Dict[str, Any], in_combat: bool = False) -> Dict[str, Any]:
        cid = norm_id(raw.get("id"))
        cat = self.cards.get(cid) or {}
        is_upg = bool(raw.get("upgraded") or raw.get("is_upgraded") or "+" in str(raw.get("name") or ""))
        stats = raw.get("stats") if isinstance(raw.get("stats"), dict) else {}

        # Cost handling (X-cost cards must use "X" for sts2_auto).
        # CRITICAL: In sts2-cli shop JSON, `card_cost` is energy cost and `cost` is gold price!
        # Always check `card_cost` BEFORE `cost` so shop cards never get 75-energy cost.
        cat_cost = cat.get("upgraded_cost") if (is_upg and cat.get("upgraded_cost") is not None) else cat.get("cost")
        costs_x = bool(raw.get("costs_x")) or str(cat_cost or "").upper() == "X"
        if "card_cost" in raw and raw.get("card_cost") is not None:
            raw_cost = raw.get("card_cost")
        else:
            raw_cost = raw.get("cost")
        if costs_x:
            cost_val: Any = "X"
        elif raw_cost is not None:
            if isinstance(raw_cost, (int, float)):
                cost_val = int(raw_cost)
            else:
                s_rc = str(raw_cost).strip().upper()
                try:
                    cost_val = "X" if s_rc == "X" else int(s_rc)
                except (TypeError, ValueError):
                    cost_val = str(raw_cost)
        else:
            cost_val = cat_cost if cat_cost is not None else 1

        # Description hydration:
        # - Out of combat: prefer exact live catalog description (upgraded vs base).
        # - In combat: render live stats into template first (captures Str/Dex/Weak/Frail),
        #   and fall back to catalog text patched with live stats["damage"]/stats["block"] if
        #   unresolved SmartFormat braces remain.
        cat_desc = str((cat.get("upgraded_description") if is_upg else cat.get("description")) or cat.get("description") or "")
        raw_desc = str(raw.get("description") or "")
        if in_combat:
            rendered = self.render_smart_text(raw_desc, stats=stats, is_upgraded=is_upg, in_combat=True)
            if "{" not in rendered and rendered:
                desc = rendered
            else:
                desc = cat_desc or rendered
                # Patch live damage / block preview values onto catalog text when modified in combat
                if desc and stats:
                    live_dmg = stats.get("calculateddamage") or stats.get("damage")
                    if live_dmg is not None and int(live_dmg) >= 0:
                        desc = re.sub(r"\bDeal\s+\d+\s+damage", f"Deal {int(live_dmg)} damage", desc, count=1, flags=re.IGNORECASE)
                    live_blk = stats.get("calculatedblock") or stats.get("block")
                    if live_blk is not None and int(live_blk) >= 0:
                        desc = re.sub(r"\bGain\s+\d+\s+Block", f"Gain {int(live_blk)} Block", desc, count=1, flags=re.IGNORECASE)
        else:
            if cat_desc:
                desc = cat_desc
            else:
                desc = self.render_smart_text(raw_desc, stats=stats, is_upgraded=is_upg, in_combat=False)

        name = str(raw.get("name") or cat.get("name") or cid)
        if is_upg and "+" not in name:
            name = f"{name}+"

        # Enchantment normalization
        enc_obj = None
        enc_id = norm_id(raw.get("enchantment_id") or "")
        enc_name = raw.get("enchantment")
        if enc_id or enc_name:
            if not enc_id and isinstance(enc_name, str):
                # Map localized title back to enchantment ID if possible
                low = enc_name.strip().lower()
                for eid_k, edata in self.enchantments.items():
                    if str(edata.get("name") or "").strip().lower() == low:
                        enc_id = eid_k
                        break
                if not enc_id:
                    enc_id = norm_id(enc_name.replace(" ", "_"))
            enc_obj = {
                "id": enc_id,
                "name": str(enc_name or enc_id),
                "amount": int(raw.get("enchantment_amount") or 1),
            }

        raw_kws = list(raw.get("keywords") or [])
        cat_kws = list((cat.get("upgraded_keywords") if is_upg else cat.get("keywords")) or cat.get("keywords") or [])
        # Normalize keywords into {"name": ...} dicts expected by sts2_auto (merging catalog + live runtime keywords)
        kws: List[Dict[str, Any]] = []
        seen_kw_names = set()
        for kw_item in raw_kws + cat_kws:
            if isinstance(kw_item, dict):
                kname = str(kw_item.get("name") or "").strip()
                if kname and kname.lower() not in seen_kw_names:
                    seen_kw_names.add(kname.lower())
                    kws.append(kw_item)
            elif isinstance(kw_item, str) and kw_item.strip():
                kname = kw_item.strip()
                if kname.lower() not in seen_kw_names:
                    seen_kw_names.add(kname.lower())
                    kws.append({"name": kname})

        out: Dict[str, Any] = {
            "index": raw.get("index", 0),
            "id": cid,
            "name": name,
            "type": str(raw.get("type") or cat.get("type") or "Skill"),
            "rarity": str(raw.get("rarity") or cat.get("rarity") or "Common"),
            "cost": cost_val,
            "is_upgraded": is_upg,
            "upgraded": is_upg,
            "description": desc,
            "keywords": kws,
        }
        cat_sc = cat.get("upgraded_star_cost") if (is_upg and cat.get("upgraded_star_cost") is not None) else cat.get("star_cost")
        raw_sc = raw.get("star_cost") if raw.get("star_cost") is not None else cat_sc
        if raw_sc is not None:
            s_sc = str(raw_sc).strip().upper()
            if s_sc == "X":
                out["star_cost"] = "X"
            else:
                try:
                    sc_int = int(s_sc)
                    if sc_int > 0:
                        out["star_cost"] = sc_int
                except (TypeError, ValueError):
                    pass
        if "can_play" in raw:
            out["can_play"] = bool(raw.get("can_play"))
        if raw.get("target_type"):
            out["target_type"] = str(raw.get("target_type"))
        elif cat.get("target_type"):
            out["target_type"] = str(cat.get("target_type"))
        if enc_obj is not None:
            out["enchantment"] = enc_obj
        if raw.get("affliction"):
            out["affliction"] = str(raw.get("affliction"))
            if raw.get("affliction_amount"):
                out["affliction_amount"] = int(raw.get("affliction_amount") or 0)
        if isinstance(raw.get("props"), dict) and raw["props"].get("ints"):
            out["props"] = raw["props"]
        if stats:
            out["stats"] = stats
        if raw.get("damage_by_target"):
            out["damage_by_target"] = raw.get("damage_by_target")
        return out

    def hydrate_relic(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        rid = norm_id(raw.get("id") or raw.get("relic_id") or "")
        rname = str(raw.get("name") or "")
        if not rid and rname:
            low = rname.strip().lower()
            for k, v in self.relics.items():
                if str(v.get("name") or "").strip().lower() == low:
                    rid = k
                    break
            if not rid:
                rid = norm_id(rname.replace(" ", "_").replace("'", "").replace("-", "_"))
        cat = self.relics.get(rid) or {}
        desc = str(cat.get("description") or "") or self.render_smart_text(
            str(raw.get("description") or ""), stats=raw.get("vars")
        )
        out: Dict[str, Any] = {
            "id": rid,
            "name": rname or str(cat.get("name") or rid),
            "description": desc,
            "rarity": str(cat.get("rarity") or raw.get("rarity") or ""),
        }
        if raw.get("counter") is not None:
            out["counter"] = int(raw["counter"])
        if raw.get("used_up"):
            out["used_up"] = True
        if isinstance(raw.get("vars"), dict) and raw["vars"]:
            out["vars"] = dict(raw["vars"])
        return out

    def hydrate_potion(self, raw: Dict[str, Any], default_slot: int = 0) -> Dict[str, Any]:
        pid = norm_id(raw.get("id") or raw.get("potion_id") or "")
        pname = str(raw.get("name") or "")
        if not pid and pname:
            low = pname.strip().lower()
            for k, v in self.potions.items():
                if str(v.get("name") or "").strip().lower() == low:
                    pid = k
                    break
            if not pid:
                pid = norm_id(pname.replace(" ", "_").replace("'", "").replace("-", "_"))
        cat = self.potions.get(pid) or {}
        desc = str(cat.get("description") or "") or self.render_smart_text(
            str(raw.get("description") or ""), stats=raw.get("vars")
        )
        slot = int(raw.get("index") if raw.get("index") is not None else default_slot)
        tt = str(raw.get("target_type") or cat.get("target_type") or "None")
        return {
            "slot": slot,
            "index": slot,
            "id": pid,
            "name": pname or str(cat.get("name") or pid),
            "description": desc,
            "target_type": tt,
            "can_use_in_combat": True,
        }


# ─────────────────────────────────────────────────────────────────────────────
# State Adaptation: sts2-cli JSON -> STS2_MCP / sts2_auto state dict
# ─────────────────────────────────────────────────────────────────────────────

def adapt_enemy_intents(raw_intents: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for it in (raw_intents or []):
        if not isinstance(it, dict):
            continue
        itype = str(it.get("type") or "")
        dmg = it.get("damage")
        hits = int(it.get("hits") or 1)
        if dmg is not None:
            label = f"{int(dmg)}x{hits}" if hits > 1 else str(int(dmg))
        else:
            label = ""
        out.append({
            "type": itype,
            "label": label,
            "damage": dmg,
            "hits": hits,
            "total_damage": it.get("total_damage"),
        })
    return out


def adapt_powers(raw_powers: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for pw in (raw_powers or []):
        if not isinstance(pw, dict):
            continue
        pid = norm_id(pw.get("id") or pw.get("name") or "")
        # Strip trailing _POWER suffix while preserving exact recognition
        pid_clean = pid[:-6] if pid.endswith("_POWER") else pid
        pw_item = {
            "id": pid_clean,
            "raw_id": pid,
            "name": str(pw.get("name") or pid_clean),
            "amount": int(pw.get("amount") or 0),
            "description": str(pw.get("description") or ""),
        }
        if pw.get("facing"):
            pw_item["facing"] = str(pw["facing"]).lower()
        out.append(pw_item)
    return out


def adapt_player(
    raw_resp: Dict[str, Any],
    hydrator: CatalogHydrator,
    character_override: str = "",
    in_combat: bool = False,
    cards_played_this_turn: int = 0,
    attacks_played_this_turn: int = 0,
) -> Dict[str, Any]:
    rp = raw_resp.get("player") or {}
    char_id = norm_id(rp.get("id") or character_override or rp.get("name") or "SILENT")
    relics = [hydrator.hydrate_relic(r) for r in (rp.get("relics") or []) if isinstance(r, dict)]
    potions = [
        hydrator.hydrate_potion(p, default_slot=i)
        for i, p in enumerate(rp.get("potions") or [])
        if isinstance(p, dict)
    ]
    deck = [hydrator.hydrate_card(c, in_combat=False) for c in (rp.get("deck") or []) if isinstance(c, dict)]

    player: Dict[str, Any] = {
        "character": char_id,
        "name": str(rp.get("name") or char_id),
        "hp": int(rp.get("hp") or 0),
        "max_hp": max(1, int(rp.get("max_hp") or 70)),
        "block": int(rp.get("block") or 0),
        "gold": int(rp.get("gold") or 0),
        "relics": relics,
        "potions": potions,
        "max_potion_slots": int(rp.get("max_potion_slots") or 3),
        "deck": deck,
        "cards_played_this_turn": int(cards_played_this_turn),
        "attacks_played_this_turn": int(attacks_played_this_turn),
    }
    if in_combat:
        hand = [hydrator.hydrate_card(c, in_combat=True) for c in (raw_resp.get("hand") or []) if isinstance(c, dict)]
        draw_pile = [hydrator.hydrate_card(c, in_combat=False) for c in (raw_resp.get("draw_pile") or []) if isinstance(c, dict)]
        discard_pile = [hydrator.hydrate_card(c, in_combat=False) for c in (raw_resp.get("discard_pile") or []) if isinstance(c, dict)]
        powers = adapt_powers(raw_resp.get("player_powers"))
        player["energy"] = int(raw_resp.get("energy") or 0)
        player["max_energy"] = int(raw_resp.get("max_energy") or 3)
        player["hand"] = hand
        player["draw_pile"] = draw_pile
        player["discard_pile"] = discard_pile
        player["draw_pile_count"] = int(raw_resp.get("draw_pile_count") or len(draw_pile))
        player["discard_pile_count"] = int(raw_resp.get("discard_pile_count") or len(discard_pile))
        if raw_resp.get("exhaust_pile") is not None or raw_resp.get("exhaust_pile_count") is not None:
            exhaust_pile = [hydrator.hydrate_card(c, in_combat=False) for c in (raw_resp.get("exhaust_pile") or []) if isinstance(c, dict)]
            player["exhaust_pile"] = exhaust_pile
            player["exhaust_pile_count"] = int(raw_resp.get("exhaust_pile_count") or len(exhaust_pile))
        player["status"] = powers
        player["powers"] = powers
        raw_facing = raw_resp.get("facing")
        if not raw_facing:
            for _pw_f in powers:
                if _pw_f.get("id") == "SURROUNDED" and _pw_f.get("facing"):
                    raw_facing = _pw_f["facing"]
                    break
        if raw_facing:
            player["facing"] = str(raw_facing).lower()
        if raw_resp.get("stars") is not None:
            player["stars"] = int(raw_resp.get("stars") or 0)
        if raw_resp.get("orbs") is not None or raw_resp.get("orb_slots") is not None or char_id == "DEFECT":
            raw_orbs = list(raw_resp.get("orbs") or [])
            orbs: List[Dict[str, Any]] = []
            for oi, ro in enumerate(raw_orbs):
                if not isinstance(ro, dict):
                    continue
                otype = str(ro.get("id") or ro.get("type") or ro.get("name") or "").strip()
                oid = norm_id(otype) if otype else ""
                pval = int(ro.get("passive_val") if ro.get("passive_val") is not None else (ro.get("passive") or 0))
                eval_v = int(ro.get("evoke_val") if ro.get("evoke_val") is not None else (ro.get("evoke") or 0))
                orbs.append({
                    "index": int(ro.get("index") if ro.get("index") is not None else oi),
                    "id": oid,
                    "type": otype,
                    "name": str(ro.get("name") or otype or oid),
                    "passive_val": pval,
                    "evoke_val": eval_v,
                })
            cap = int(raw_resp.get("orb_slots") if raw_resp.get("orb_slots") is not None else (3 if char_id == "DEFECT" else len(orbs)))
            player["orbs"] = orbs
            player["orb_slots"] = max(cap, len(orbs))
            player["orb_empty_slots"] = max(0, cap - len(orbs))
        if isinstance(raw_resp.get("osty"), dict):
            ro = raw_resp["osty"]
            o_alive = bool(ro.get("alive"))
            o_hp = int(ro.get("hp") or 0) if o_alive else 0
            o_blk = int(ro.get("block") or 0) if o_alive else 0
            osty_norm = {
                "id": "OSTY",
                "name": str(ro.get("name") or "Osty"),
                "hp": o_hp,
                "max_hp": int(ro.get("max_hp") or o_hp),
                "block": o_blk,
                "alive": o_alive,
            }
            player["pets"] = [osty_norm]
            player["osty_hp"] = o_hp
        if raw_resp.get("arrows") is not None or raw_resp.get("total_arrows") is not None or char_id == "FOOL":
            player["arrows"] = int(raw_resp.get("arrows") or 0)
            player["total_arrows"] = int(raw_resp.get("total_arrows") or 0)
        if (
            raw_resp.get("melodies_this_turn") is not None
            or raw_resp.get("melodies_played_this_turn") is not None
            or char_id == "FOOL"
        ):
            player["melodies_this_turn"] = int(raw_resp.get("melodies_this_turn") or 0)
            player["melodies_played_this_turn"] = list(raw_resp.get("melodies_played_this_turn") or [])
    return player


def adapt_combat_state(
    raw_resp: Dict[str, Any],
    hydrator: CatalogHydrator,
    character: str,
    ascension: int,
    seed: str,
    build_id: str,
    cards_played_this_turn: int = 0,
    attacks_played_this_turn: int = 0,
) -> Tuple[Dict[str, Any], Dict[str, int]]:
    """
    Adapts a `sts2-cli` `combat_play` message into `sts2_auto` state dict.
    Returns `(state_dict, entity_id_to_target_index_map)`.
    """
    ctx = raw_resp.get("context") or {}
    act = int(ctx.get("act") or 1)
    floor = int(ctx.get("total_floor") or ctx.get("floor") or 1)
    room_type = str(ctx.get("room_type") or "Monster").lower()
    if room_type not in ("monster", "elite", "boss"):
        room_type = "monster"
    encounter_id = norm_id(ctx.get("encounter_id") or "")

    enemies: List[Dict[str, Any]] = []
    entity_to_idx: Dict[str, int] = {}
    for i, re_en in enumerate(raw_resp.get("enemies") or []):
        if not isinstance(re_en, dict):
            continue
        mid = norm_id(re_en.get("id") or re_en.get("name") or f"ENEMY_{i}")
        ent_id = f"{mid}_{i}"
        t_idx = int(re_en.get("index") if re_en.get("index") is not None else i)
        entity_to_idx[ent_id] = t_idx
        powers = adapt_powers(re_en.get("powers"))
        enemies.append({
            "index": t_idx,
            "id": mid,
            "entity_id": ent_id,
            "name": str(re_en.get("name") or mid),
            "hp": int(re_en.get("hp") or 0),
            "max_hp": max(1, int(re_en.get("max_hp") or re_en.get("hp") or 1)),
            "block": int(re_en.get("block") or 0),
            "is_dead": int(re_en.get("hp") or 0) <= 0,
            "intents": adapt_enemy_intents(re_en.get("intents")),
            "status": powers,
            "powers": powers,
        })

    player = adapt_player(
        raw_resp,
        hydrator,
        character_override=character,
        in_combat=True,
        cards_played_this_turn=cards_played_this_turn,
        attacks_played_this_turn=attacks_played_this_turn,
    )

    state = {
        "state_type": room_type,
        "in_combat": True,
        "run": {
            "act": act,
            "act_id": str(ctx.get("act_id") or ""),
            "floor": floor,
            "ascension": int(ctx.get("ascension") if ctx.get("ascension") is not None else ascension),
            "seed": seed,
            "build_id": build_id,
        },
        "player": player,
        "battle": {
            "is_play_phase": True,
            "round": max(1, int(raw_resp.get("round") or 1)),
            "room_type": room_type,
            "encounter_id": encounter_id,
            "enemies": enemies,
            "hand": player.get("hand") or [],
            "cards_played_this_turn": int(cards_played_this_turn),
        },
    }
    return state, entity_to_idx


def adapt_map_state(
    raw_resp: Dict[str, Any],
    full_map: Optional[Dict[str, Any]],
    hydrator: CatalogHydrator,
    character: str,
    ascension: int,
    seed: str,
    build_id: str,
) -> Dict[str, Any]:
    ctx = raw_resp.get("context") or {}
    act = int(raw_resp.get("act") or ctx.get("act") or 1)
    floor = int(ctx.get("total_floor") or raw_resp.get("floor") or ctx.get("floor") or 0)

    nodes: List[Dict[str, Any]] = []
    node_lookup: Dict[Tuple[int, int], Dict[str, Any]] = {}
    boss_info = dict(ctx.get("boss") or {})
    curr_pos = None

    if isinstance(full_map, dict) and full_map.get("type") == "map":
        if isinstance(full_map.get("boss"), dict):
            boss_info = dict(full_map["boss"])
        curr_pos = full_map.get("current_coord")
        for row_nodes in (full_map.get("rows") or []):
            for nd in (row_nodes or []):
                if not isinstance(nd, dict):
                    continue
                col, row = int(nd.get("col", 0)), int(nd.get("row", 0))
                children = [
                    [int(ch.get("col", 0)), int(ch.get("row", 0))]
                    for ch in (nd.get("children") or [])
                    if isinstance(ch, dict)
                ]
                item = {
                    "col": col,
                    "row": row,
                    "type": str(nd.get("type") or "Monster"),
                    "children": children,
                    "visited": bool(nd.get("visited")),
                }
                nodes.append(item)
                node_lookup[(col, row)] = item
        if isinstance(full_map.get("boss"), dict):
            b = full_map["boss"]
            if b.get("col") is not None and b.get("row") is not None:
                b_item = {
                    "col": int(b["col"]),
                    "row": int(b["row"]),
                    "type": "Boss",
                    "children": [],
                    "visited": False,
                }
                nodes.append(b_item)
                node_lookup[(int(b["col"]), int(b["row"]))] = b_item

    next_options: List[Dict[str, Any]] = []
    for i, ch in enumerate(raw_resp.get("choices") or []):
        col, row = int(ch.get("col", 0)), int(ch.get("row", 0))
        nd = node_lookup.get((col, row))
        leads_to = []
        if nd:
            for c_col, c_row in nd.get("children") or []:
                cn = node_lookup.get((c_col, c_row))
                if cn:
                    leads_to.append({"col": c_col, "row": c_row, "type": cn.get("type")})
        next_options.append({
            "index": i,
            "col": col,
            "row": row,
            "type": str(ch.get("type") or "Monster"),
            "leads_to": leads_to,
        })

    return {
        "state_type": "map",
        "run": {
            "act": act,
            "act_id": str(ctx.get("act_id") or ""),
            "floor": floor,
            "ascension": int(ctx.get("ascension") if ctx.get("ascension") is not None else ascension),
            "seed": seed,
            "build_id": build_id,
        },
        "player": adapt_player(raw_resp, hydrator, character_override=character, in_combat=False),
        "map": {
            "act_id": str(ctx.get("act_id") or ""),
            "boss": boss_info,
            "current_position": curr_pos,
            "nodes": nodes,
            "next_options": next_options,
        },
    }


def adapt_shop_state(
    raw_resp: Dict[str, Any],
    hydrator: CatalogHydrator,
    character: str,
    ascension: int,
    seed: str,
    build_id: str,
    blocked_indices: Optional[set] = None,
) -> Tuple[Dict[str, Any], Dict[int, Tuple[str, int]]]:
    """
    Adapts `sts2-cli` `shop` response into unified `sts2_auto` shop items.
    Returns `(state_dict, unified_idx -> (kind, sub_idx))`.
    """
    ctx = raw_resp.get("context") or {}
    player = adapt_player(raw_resp, hydrator, character_override=character, in_combat=False)
    gold = int(player.get("gold") or 0)
    blocked = blocked_indices or set()

    items: List[Dict[str, Any]] = []
    idx_map: Dict[int, Tuple[str, int]] = {}
    u_idx = 0

    for c in (raw_resp.get("cards") or []):
        if not isinstance(c, dict):
            continue
        hc = hydrator.hydrate_card(c, in_combat=False)
        price = int(c.get("cost") or 0)
        stocked = bool(c.get("is_stocked", True)) and (u_idx not in blocked)
        items.append({
            "index": u_idx,
            "category": "card",
            "card_id": hc["id"],
            "id": hc["id"],
            "card_name": hc["name"],
            "name": hc["name"],
            "card_type": hc["type"],
            "card_rarity": hc["rarity"],
            "card_cost": hc["cost"],
            "card_star_cost": hc.get("star_cost"),
            "card_description": hc["description"],
            "description": hc["description"],
            "price": price,
            "cost": price,
            "on_sale": bool(c.get("on_sale")),
            "is_stocked": stocked,
            "can_afford": stocked and gold >= price,
        })
        idx_map[u_idx] = ("buy_card", int(c.get("index", 0)))
        u_idx += 1

    for r in (raw_resp.get("relics") or []):
        if not isinstance(r, dict):
            continue
        hr = hydrator.hydrate_relic(r)
        price = int(r.get("cost") or 0)
        stocked = bool(r.get("is_stocked", True)) and (u_idx not in blocked)
        items.append({
            "index": u_idx,
            "category": "relic",
            "relic_id": hr["id"],
            "id": hr["id"],
            "relic_name": hr["name"],
            "name": hr["name"],
            "relic_description": hr["description"],
            "description": hr["description"],
            "price": price,
            "cost": price,
            "is_stocked": stocked,
            "can_afford": stocked and gold >= price,
        })
        idx_map[u_idx] = ("buy_relic", int(r.get("index", 0)))
        u_idx += 1

    for p in (raw_resp.get("potions") or []):
        if not isinstance(p, dict):
            continue
        hp_item = hydrator.hydrate_potion(p)
        price = int(p.get("cost") or 0)
        stocked = bool(p.get("is_stocked", True)) and (u_idx not in blocked)
        items.append({
            "index": u_idx,
            "category": "potion",
            "potion_id": hp_item["id"],
            "id": hp_item["id"],
            "potion_name": hp_item["name"],
            "name": hp_item["name"],
            "potion_description": hp_item["description"],
            "description": hp_item["description"],
            "price": price,
            "cost": price,
            "is_stocked": stocked,
            "can_afford": stocked and gold >= price,
        })
        idx_map[u_idx] = ("buy_potion", int(p.get("index", 0)))
        u_idx += 1

    rem_cost = raw_resp.get("card_removal_cost")
    if rem_cost is not None:
        price = int(rem_cost)
        stocked = (u_idx not in blocked)
        items.append({
            "index": u_idx,
            "category": "card_removal",
            "id": "CARD_REMOVAL",
            "name": "Card Removal",
            "price": price,
            "cost": price,
            "is_stocked": stocked,
            "can_afford": stocked and gold >= price,
        })
        idx_map[u_idx] = ("remove_card", 0)
        u_idx += 1

    state = {
        "state_type": "shop",
        "can_proceed": True,
        "run": {
            "act": int(ctx.get("act") or 1),
            "act_id": str(ctx.get("act_id") or ""),
            "floor": int(ctx.get("total_floor") or ctx.get("floor") or 1),
            "ascension": int(ctx.get("ascension") if ctx.get("ascension") is not None else ascension),
            "seed": seed,
            "build_id": build_id,
        },
        "player": player,
        "shop": {
            "gold": gold,
            "can_proceed": True,
            "items": items,
        },
    }
    return state, idx_map


def adapt_event_state(
    raw_resp: Dict[str, Any],
    hydrator: CatalogHydrator,
    character: str,
    ascension: int,
    seed: str,
    build_id: str,
) -> Dict[str, Any]:
    ctx = raw_resp.get("context") or {}
    ev_id = norm_id(raw_resp.get("event_id") or raw_resp.get("event_name") or "")
    is_ancient = any(a in ev_id for a in _ANCIENT_EVENT_IDS)
    options: List[Dict[str, Any]] = []
    for o in (raw_resp.get("options") or []):
        if not isinstance(o, dict):
            continue
        tkey = str(o.get("text_key") or "")
        relic_name = ""
        if is_ancient and tkey:
            relic_name = tkey.split(".")[-1]
        desc = hydrator.render_smart_text(str(o.get("description") or ""), stats=o.get("vars"))
        title = str(o.get("title") or "")
        is_proceed = title.strip().lower() in ("leave", "proceed", "continue", "depart") and len(raw_resp.get("options") or []) == 1
        options.append({
            "index": int(o.get("index", 0)),
            "title": title,
            "description": desc,
            "relic_name": relic_name or (title if is_ancient else ""),
            "text_key": tkey,
            "is_locked": bool(o.get("is_locked")),
            "is_proceed": is_proceed,
        })

    return {
        "state_type": "event",
        "run": {
            "act": int(ctx.get("act") or 1),
            "act_id": str(ctx.get("act_id") or ""),
            "floor": int(ctx.get("total_floor") or ctx.get("floor") or 1),
            "ascension": int(ctx.get("ascension") if ctx.get("ascension") is not None else ascension),
            "seed": seed,
            "build_id": build_id,
        },
        "player": adapt_player(raw_resp, hydrator, character_override=character, in_combat=False),
        "event": {
            "event_id": ev_id,
            "event_name": str(raw_resp.get("event_name") or ev_id),
            "is_ancient": is_ancient,
            "description": str(raw_resp.get("description") or ""),
            "options": options,
            "in_dialogue": False,
        },
    }


def adapt_rest_site_state(
    raw_resp: Dict[str, Any],
    hydrator: CatalogHydrator,
    character: str,
    ascension: int,
    seed: str,
    build_id: str,
) -> Dict[str, Any]:
    ctx = raw_resp.get("context") or {}
    options = []
    for o in (raw_resp.get("options") or []):
        if not isinstance(o, dict):
            continue
        oid = str(o.get("option_id") or o.get("name") or "").upper()
        # Normalize sts2-cli option_id HEAL -> REST if needed (sts2_auto checks REST / HEAL)
        options.append({
            "index": int(o.get("index", 0)),
            "id": "REST" if oid == "HEAL" else oid,
            "raw_id": oid,
            "name": str(o.get("name") or oid),
            "is_enabled": bool(o.get("is_enabled", True)),
        })
    return {
        "state_type": "rest_site",
        "run": {
            "act": int(ctx.get("act") or 1),
            "act_id": str(ctx.get("act_id") or ""),
            "floor": int(ctx.get("total_floor") or ctx.get("floor") or 1),
            "ascension": int(ctx.get("ascension") if ctx.get("ascension") is not None else ascension),
            "seed": seed,
            "build_id": build_id,
        },
        "player": adapt_player(raw_resp, hydrator, character_override=character, in_combat=False),
        "rest_site": {
            "options": options,
            "can_proceed": False,
        },
    }


def adapt_card_reward_state(
    raw_resp: Dict[str, Any],
    hydrator: CatalogHydrator,
    character: str,
    ascension: int,
    seed: str,
    build_id: str,
) -> Dict[str, Any]:
    ctx = raw_resp.get("context") or {}
    cards = [hydrator.hydrate_card(c, in_combat=False) for c in (raw_resp.get("cards") or []) if isinstance(c, dict)]
    return {
        "state_type": "card_reward",
        "run": {
            "act": int(ctx.get("act") or 1),
            "act_id": str(ctx.get("act_id") or ""),
            "floor": int(ctx.get("total_floor") or ctx.get("floor") or 1),
            "ascension": int(ctx.get("ascension") if ctx.get("ascension") is not None else ascension),
            "seed": seed,
            "build_id": build_id,
        },
        "player": adapt_player(raw_resp, hydrator, character_override=character, in_combat=False),
        "card_reward": {
            "cards": cards,
            "can_skip": bool(raw_resp.get("can_skip", True)),
            "can_reroll": False,
            "can_sacrifice": False,
        },
    }


# ─────────────────────────────────────────────────────────────────────────────
# Card Selection Resolver (single-shot indices for sts2-cli)
# ─────────────────────────────────────────────────────────────────────────────

def choose_card_select_indices(
    raw_resp: Dict[str, Any],
    hydrator: CatalogHydrator,
    character: str,
    last_played_card_id: str,
    last_hand_ids: List[str],
    last_combat_adapted_state: Optional[Dict[str, Any]] = None,
) -> Tuple[str, List[int]]:
    """
    Resolves `sts2-cli`'s `card_select` prompt in one shot using `sts2_auto` evaluators.
    Returns `("select_cards", [idx, ...])` or `("skip_select", [])`.
    """
    from sts2_auto.cards import (
        evaluate_card,
        evaluate_card_upgrade,
        evaluate_deck_card_retention,
        evaluate_retain_target,
        is_card_upgradable,
    )
    from sts2_auto.config import is_status_or_curse_id
    from sts2_auto.core.event_engine import combat_card_select_score

    raw_cards = raw_resp.get("cards") or []
    if not raw_cards:
        return "skip_select", []

    in_combat = bool(raw_resp.get("in_combat"))
    room_class = str(raw_resp.get("room_class") or "")
    min_sel = max(0, int(raw_resp.get("min_select") if raw_resp.get("min_select") is not None else 1))
    max_sel = max(min_sel, int(raw_resp.get("max_select") if raw_resp.get("max_select") is not None else 1))
    max_sel = min(max_sel, len(raw_cards))
    min_sel = min(min_sel, max_sel)

    player = adapt_player(raw_resp, hydrator, character_override=character, in_combat=False)
    deck = player.get("deck") or []
    cards = [hydrator.hydrate_card(c, in_combat=in_combat) for c in raw_cards if isinstance(c, dict)]

    # 1. Rest Site Smith (Upgrade)
    if room_class == "RestSiteRoom":
        scored = sorted(
            cards,
            key=lambda c: (
                1 if is_card_upgradable(c) else 0,
                evaluate_card_upgrade(c, deck=deck, character=character),
            ),
            reverse=True,
        )
        k = max(min_sel, min(max_sel, 1))
        return "select_cards", [int(c["index"]) for c in scored[:k]]

    # 2. Shop Card Removal
    if room_class == "MerchantRoom":
        scored = sorted(
            cards,
            key=lambda c: evaluate_deck_card_retention(c, deck=deck, character=character, is_transform=False),
        )
        k = max(min_sel, min(max_sel, 1))
        return "select_cards", [int(c["index"]) for c in scored[:k]]

    # 3. In-Combat Card Selection
    if in_combat:
        import sts2_auto.state as sts_state
        from sts2_auto.core.combat_engine import (
            _is_exhaust_pile_replay_card_ce,
            get_card_energy_cost,
            get_card_star_cost,
            get_enemy_status_amount,
            get_player_status_amount,
            is_block_card,
        )
        from sts2_auto.core.draft_engine import (
            get_card_enchantment_bonus,
            get_card_replay_count,
        )

        use_v2 = os.environ.get("STS2_CARD_SELECT_V2", "1") != "0"
        _was_free_select = bool(sts_state.run_history.pop("pending_combat_free_select", False))
        trig = norm_id(last_played_card_id)
        cand_ids = [c["id"] for c in cards]
        hand_overlap = sum(1 for cid in cand_ids if cid in last_hand_ids)
        looks_like_hand = bool(last_hand_ids) and hand_overlap >= max(1, len(cand_ids) // 2) and len(cand_ids) <= max(10, len(last_hand_ids))

        # Build an accurate post-play combat state (deducting the trigger card's energy/star cost
        # and applying live HP/Block from `raw_resp["player"]`) so Hologram/Discard/Hand-to-Draw
        # see true remaining resources instead of stale pre-play energy!
        _lc_state = last_combat_adapted_state or {}
        _lc_player = dict(_lc_state.get("player") or player or {})
        _lc_battle = dict(_lc_state.get("battle") or {})
        _lc_enemies = _lc_battle.get("enemies") or []
        _raw_p = raw_resp.get("player") or {}
        if _raw_p.get("block") is not None:
            _lc_player["block"] = int(_raw_p.get("block") or 0)
        if _raw_p.get("hp") is not None:
            _lc_player["hp"] = int(_raw_p.get("hp") or 0)
        _pre_energy = int(_lc_player.get("energy") if _lc_player.get("energy") is not None else 3)
        _pre_stars = int(_lc_player.get("stars") if _lc_player.get("stars") is not None else 0)
        _rem_energy = _pre_energy
        _rem_stars = _pre_stars
        _post_hand = list(_lc_player.get("hand") or [])
        if use_v2 and trig and _post_hand:
            _match_idx = None
            for _hi, _hc in enumerate(_post_hand):
                if isinstance(_hc, dict) and norm_id(_hc.get("id")) == trig:
                    _match_idx = _hi
                    if _hc.get("can_play"):
                        break
            if _match_idx is not None:
                _played_c = _post_hand.pop(_match_idx)
                _p_ec = get_card_energy_cost(_played_c, _pre_energy)
                _p_sc = get_card_star_cost(_played_c)
                _rem_energy = max(0, _pre_energy - max(0, int(_p_ec)))
                _rem_stars = max(0, _pre_stars - max(0, int(_p_sc)))
        if use_v2:
            _lc_player["energy"] = _rem_energy
            _lc_player["stars"] = _rem_stars
            _lc_player["hand"] = _post_hand

        # Incoming damage & live unblocked calculation
        _incoming_now = 0
        for _e in _lc_enemies:
            if int(_e.get("hp") or 0) > 0:
                if _e.get("threat") is not None:
                    _incoming_now += int(_e.get("threat") or 0)
                else:
                    for _intent in (_e.get("intents") or []):
                        _itype = str(_intent.get("type") or "").lower()
                        _lbl = str(_intent.get("label") or "").strip()
                        if ("attack" in _itype or "blow" in _itype) and any(ch.isdigit() for ch in _lbl):
                            _mx = re.match(r"^(\d+)\s*[xX×]\s*(\d+)", _lbl)
                            if _mx:
                                _incoming_now += int(_mx.group(1)) * int(_mx.group(2))
                            else:
                                _mn = re.match(r"^(\d+)\b", _lbl)
                                _incoming_now += int(_mn.group(1)) if _mn else 6
        _live_block = int(_lc_player.get("block") or 0)
        _live_unblocked = max(0, _incoming_now - _live_block)
        _live_hp = int(_lc_player.get("hp") or 50)

        # Check live enemy Sandpit so Frantic Escape is NEVER discarded during The Insatiable!
        min_sandpit = min(
            (
                get_enemy_status_amount(e, "SANDPIT")
                for e in _lc_enemies
                if int(e.get("hp") or 0) > 0 and get_enemy_status_amount(e, "SANDPIT") > 0
            ),
            default=0,
        )
        _has_hex = (
            get_player_status_amount(_lc_player, "HEX") > 0
            or any(
                int(e.get("hp") or 0) > 0 and get_enemy_status_amount(e, "HEX") > 0
                for e in _lc_enemies
            )
        )
        _has_retain_hand = (
            get_player_status_amount(_lc_player, "WELL_LAID_PLANS") > 0
            or get_player_status_amount(_lc_player, "RETAIN_HAND") > 0
            or get_player_status_amount(_lc_player, "EQUILIBRIUM") > 0
        )
        _player_relic_ids = {
            norm_id(r.get("id") if isinstance(r, dict) else r)
            for r in ((_raw_p.get("relics") or []) + (_lc_player.get("relics") or []))
        }

        # Start-of-turn / passive trigger disambiguation when trig == ""
        _sot_intent = ""
        if use_v2 and not trig:
            if min_sel == 0 and max_sel >= len(cards) and ("GAMBLING_CHIP" in _player_relic_ids or looks_like_hand):
                _sot_intent = "discard"
            elif len(cards) == 3 and (not looks_like_hand) and ("TOOLBOX" in _player_relic_ids):
                _sot_intent = "discover"
            elif get_player_status_amount(_lc_player, "TOOLS_OF_THE_TRADE") > 0 and min_sel == 1 and max_sel == 1:
                _sot_intent = "discard"
            elif (
                (get_player_status_amount(_lc_player, "TYRANNY") > 0 or "TOASTY_MITTENS" in _player_relic_ids)
                and min_sel == 1 and max_sel == 1
            ):
                _sot_intent = "exhaust"
            elif get_player_status_amount(_lc_player, "ENTROPY") > 0 and min_sel == 1 and max_sel == 1:
                _sot_intent = "transform"

        cs_state = {"player": _lc_player, "battle": _lc_battle, "unblocked": _live_unblocked} if use_v2 else (last_combat_adapted_state or {"player": player, "battle": {}})

        # sts2.dll ground truth: Knowledge Demon's Curse of Knowledge calls FromChooseACardScreen(canSkip=false).
        _KD_CURSE_IDS = frozenset({"DISINTEGRATION", "MIND_ROT", "SLOTH", "LETHARGY", "WASTE_AWAY", "HIGH_COST"})
        if any(c.get("id") in _KD_CURSE_IDS for c in cards):
            min_sel = max(1, min_sel)

        def _finalize_cs(heur_act: str, heur_indices: List[int]) -> Tuple[str, List[int]]:
            return heur_act, heur_indices

        # 3a. Free-cost selection (Touch of Insanity / Liquid Memories / etc.): pick highest-cost impactful card!
        if _was_free_select:
            def _free_sel_score(c: Dict[str, Any]) -> Tuple[int, float]:
                cid = c["id"]
                ctype = str(c.get("type") or "")
                if is_status_or_curse_id(cid, ctype):
                    return (-10, -1000.0)
                raw_c = c.get("cost", 0)
                c_cost = 2 if str(raw_c).upper() == "X" else (int(raw_c) if isinstance(raw_c, (int, float)) else 0)
                if c_cost <= 0:
                    return (0, -100.0)
                base_val = float(evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False))
                if cid.startswith("STRIKE_") or cid.startswith("DEFEND_"):
                    base_val -= 45.0
                if ctype == "Power":
                    base_val += 30.0
                return (c_cost, base_val)

            scored = sorted(cards, key=_free_sel_score, reverse=True)
            k = max(min_sel, min(max_sel, 1))
            return _finalize_cs("select_cards", [int(c["index"]) for c in scored[:k]])

        if use_v2 and trig in _UPGRADE_IN_HAND_TRIGGER_CARDS:
            def _upg_hand_score(c: Dict[str, Any]) -> Tuple[int, float]:
                if is_status_or_curse_id(c["id"], c.get("type", "")):
                    return (-1, -1000.0)
                can_u = 1 if is_card_upgradable(c) else 0
                sc = float(evaluate_card_upgrade(c, deck=deck, character=character))
                if get_card_energy_cost(c, _rem_energy) <= _rem_energy and get_card_star_cost(c) <= _rem_stars:
                    sc += 15.0
                return (can_u, sc)

            scored = sorted(cards, key=_upg_hand_score, reverse=True)
            k = max(min_sel, min(max_sel, 1))
            return _finalize_cs("select_cards", [int(c["index"]) for c in scored[:k]])

        if use_v2 and trig in _REPLAY_ENCHANT_IN_HAND_TRIGGER_CARDS:
            def _transfigure_score(c: Dict[str, Any]) -> float:
                cid = c["id"]
                ctype = str(c.get("type") or "")
                if is_status_or_curse_id(cid, ctype) or ctype == "Power":
                    return -5000.0
                base = float(evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False))
                if cid.startswith("STRIKE_") or cid.startswith("DEFEND_"):
                    base -= 45.0
                c_ec = get_card_energy_cost(c, _rem_energy)
                # Transfigure adds +1 Energy cost: strongly prefer 0-1 cost high-impact cards
                if c_ec <= 0:
                    base += 35.0
                elif c_ec == 1:
                    base += 15.0
                elif c_ec >= 3:
                    base -= 40.0
                return base

            scored = sorted(cards, key=_transfigure_score, reverse=True)
            k = max(min_sel, min(max_sel, 1))
            return _finalize_cs("select_cards", [int(c["index"]) for c in scored[:k]])

        if use_v2 and trig in _COPY_OR_REPLAY_IN_HAND_TRIGGER_CARDS:
            is_free_replay = (trig == "DECISIONS_DECISIONS")
            is_next_turn_copy = (trig == "NIGHTMARE")
            scored = sorted(
                cards,
                key=lambda c: combat_card_select_score(
                    c,
                    cs_state,
                    deck=deck,
                    character=character,
                    is_to_draw_pile=is_next_turn_copy,
                    free_play=is_free_replay,
                ),
                reverse=True,
            )
            k = max(min_sel, min(max_sel, 1))
            return _finalize_cs("select_cards", [int(c["index"]) for c in scored[:k]])

        if trig in _RETAIN_TRIGGER_CARDS:
            scored = sorted(
                cards,
                key=lambda c: evaluate_retain_target(c, deck=deck, character=character, state=cs_state),
                reverse=True,
            )
            chosen = [int(c["index"]) for c in scored[:max_sel]]
            return _finalize_cs("select_cards", chosen) if chosen else _finalize_cs("skip_select", [])

        if use_v2 and trig in _HAND_TO_DRAW_PILE_TRIGGER_CARDS:
            def _hand_to_draw_score(c: Dict[str, Any]) -> float:
                cid = c["id"]
                ctype = str(c.get("type") or "")
                desc = str(c.get("description") or "").lower()
                if is_status_or_curse_id(cid, ctype):
                    return -5000.0
                q = float(evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False))
                if cid.startswith("STRIKE_"):
                    q = min(q, 10.0)
                elif cid.startswith("DEFEND_"):
                    q = min(q, 15.0)
                c_ec = get_card_energy_cost(c, _rem_energy)
                c_sc = get_card_star_cost(c)
                unaffordable = (c_ec > _rem_energy or c_sc > _rem_stars)
                if unaffordable:
                    # Putting an unaffordable high-value card on top of Draw Pile costs 0 tempo now and guarantees drawing it next turn!
                    return 400.0 + q + (25.0 if ctype == "Power" else 0.0)
                # Otherwise we CAN play it now: avoid removing needed Block when facing unblocked damage
                if _live_unblocked > 0 and is_block_card(c):
                    return q - 120.0
                # If no incoming damage, putting a redundant Defend/Block card on top of Draw Pile is safer than binning our best Attack
                if _live_unblocked == 0 and is_block_card(c):
                    return 120.0 + q * 0.5
                return q

            scored = sorted(cards, key=_hand_to_draw_score, reverse=True)
            k = max(min_sel, min(max_sel, 1))
            return _finalize_cs("select_cards", [int(c["index"]) for c in scored[:k]])

        if trig in _TRANSFORM_TRIGGER_CARDS or _sot_intent == "transform":
            def _tr_prio(c: Dict[str, Any]) -> float:
                cid = c["id"]
                ctype = str(c.get("type") or "")
                desc = str(c.get("description") or "").lower()
                kw_names = [str(k.get("name", "")).lower() for k in (c.get("keywords") or []) if isinstance(k, dict)]
                replay_protect = get_card_replay_count(c) * 150.0 + get_card_enchantment_bonus(c)
                if "FRANTIC_ESCAPE" in cid and min_sandpit > 0:
                    return 10000.0
                if cid == "SOVEREIGN_BLADE":
                    return 9000.0
                if cid in _SLY_OR_DISCARD_PAYOFF_IDS or _is_sly_card(c):
                    return 8000.0
                if (ctype == "Curse" or "ASCENDERS_BANE" in cid) and (
                    "ASCENDERS_BANE" in cid or "ethereal" in kw_names or "ethereal" in desc
                ):
                    return 55.0
                if is_status_or_curse_id(cid, ctype):
                    return -5000.0
                if cid.startswith("STRIKE_"):
                    return -300.0 + replay_protect
                if cid.startswith("DEFEND_"):
                    return (-150.0 if (use_v2 and _live_unblocked > 0 and _rem_energy >= 1) else -200.0) + replay_protect
                return float(evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False)) + replay_protect

            scored = sorted(cards, key=_tr_prio)
            if min_sel == 0:
                chosen = [int(c["index"]) for c in scored if _tr_prio(c) < 60.0][:max_sel]
                return _finalize_cs("select_cards", chosen) if chosen else _finalize_cs("skip_select", [])
            return _finalize_cs("select_cards", [int(c["index"]) for c in scored[:min_sel]])

        if trig in _EXHAUST_TRIGGER_CARDS or _sot_intent == "exhaust":
            def _ex_prio(c: Dict[str, Any]) -> float:
                cid = c["id"]
                ctype = str(c.get("type") or "")
                desc = str(c.get("description") or "").lower()
                replay_protect = get_card_replay_count(c) * 150.0 + get_card_enchantment_bonus(c)
                if _is_exhaust_pile_replay_card_ce(c):
                    return -6000.0
                if cid in ("BECKON", "TOXIC", "BURN", "DECAY", "REGRET", "INFECTION", "WITHER"):
                    return -5500.0 if _live_hp <= 12 else -4500.0
                if "FRANTIC_ESCAPE" in cid and min_sandpit > 0:
                    return 10000.0
                if is_status_or_curse_id(cid, ctype):
                    return -2000.0
                if _is_sly_card(c):
                    return 8000.0
                if cid.startswith("STRIKE_"):
                    return -300.0 + replay_protect
                if cid.startswith("DEFEND_"):
                    return (-140.0 if (use_v2 and _live_unblocked > 0 and _rem_energy >= 1) else -200.0) + replay_protect
                return float(evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False)) + replay_protect

            scored = sorted(cards, key=_ex_prio)
            if min_sel == 0:
                chosen = [int(c["index"]) for c in scored if _ex_prio(c) < 0][:max_sel]
                return _finalize_cs("select_cards", chosen) if chosen else _finalize_cs("skip_select", [])
            return _finalize_cs("select_cards", [int(c["index"]) for c in scored[:min_sel]])

        _is_opening_optional_discard = (not trig and min_sel == 0 and max_sel >= len(cards))
        _fallback_hand_discard = (
            looks_like_hand
            and trig not in (_POSITIVE_HAND_SELECT_TRIGGERS if use_v2 else _TO_DRAW_PILE_TRIGGER_CARDS)
            and len(cards) != 3
            and _sot_intent != "discover"
        )
        if (
            trig in _DISCARD_TRIGGER_CARDS
            or _sot_intent == "discard"
            or _is_opening_optional_discard
            or _fallback_hand_discard
        ):
            _has_energy_cheat = use_v2 and any(
                get_card_energy_cost(oc, _rem_energy) <= _rem_energy
                and (
                    oc["id"] in (
                        "ADRENALINE", "ALIGNMENT", "BIG_BANG", "BLOODLETTING", "BORROWED_TIME",
                        "BRIGHTEST_FLAME", "BULLET_TIME", "ENLIGHTENMENT", "EXPECT_A_FIGHT",
                        "FORGOTTEN_RITUAL", "FUEL", "JOY", "LUMINESCE", "NEUROSURGE",
                        "OFFERING", "PRODUCTION", "SUPERCRITICAL", "THE_EMPEROR", "THE_SUN",
                        "TURBO", "VENERATE", "WISP",
                    )
                    or "gain [" in str(oc.get("description") or "").lower()
                    or "free to play" in str(oc.get("description") or "").lower()
                )
                for oc in cards
            )

            def _discard_prio(c: Dict[str, Any]) -> float:
                cid = c["id"]
                ctype = str(c.get("type") or "")
                desc = str(c.get("description") or "").lower()
                kw_names = [str(k.get("name", "")).lower() for k in (c.get("keywords") or []) if isinstance(k, dict)]
                replay_protect = get_card_replay_count(c) * 150.0 + get_card_enchantment_bonus(c)
                # 1. End-of-turn self-harm statuses (Wither/Burn/Decay/Beckon/Regret/Toxic)
                if cid in ("BECKON", "TOXIC", "BURN", "DECAY", "REGRET", "INFECTION", "WITHER"):
                    return -5500.0 if _live_hp <= 12 else -4500.0
                # 2. Sly / discard-triggered cards FIRST!
                if (
                    _is_sly_card(c)
                    or "when discarded" in desc
                    or "if this card is discarded" in desc
                ):
                    return -5000.0 if use_v2 else -3000.0
                # 3. NEVER discard Frantic Escape while Sandpit is active!
                if "FRANTIC_ESCAPE" in cid and min_sandpit > 0:
                    return 10000.0
                # 3b. THE_HERMIT exhausts discarded Curses -> gladly discard Curses!
                if use_v2 and trig == "THE_HERMIT" and ctype == "Curse":
                    return -4000.0
                # 4. Ethereal Curses (Ascender's Bane, Clumsy) naturally exhaust at EOT -> protect from cycling back into discard pile
                if (ctype == "Curse" or "ASCENDERS_BANE" in cid) and (
                    "ASCENDERS_BANE" in cid or "ethereal" in kw_names or "ethereal" in desc
                ):
                    return 500.0
                if is_status_or_curse_id(cid, ctype):
                    return -1500.0
                # 5. Live-context unaffordable non-Retain cards: if we cannot cast a card this turn
                #    (and no Retain / Hex / energy cheat), discarding it costs 0 tempo vs losing a playable card!
                if use_v2 and (not _has_hex) and (not _has_retain_hand) and (not _has_energy_cheat) and (not _is_opening_optional_discard):
                    is_retain = ("retain" in desc) or any("retain" in k for k in kw_names)
                    c_ec = get_card_energy_cost(c, _rem_energy)
                    c_sc = get_card_star_cost(c)
                    if (not is_retain) and (c_ec > _rem_energy or c_sc > _rem_stars):
                        unaff_q = float(evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False)) + replay_protect
                        return -350.0 + min(120.0, max(-50.0, unaff_q * 0.25))
                if cid.startswith("STRIKE_"):
                    return (-300.0 if replay_protect == 0 else (65.0 + replay_protect))
                if cid.startswith("DEFEND_"):
                    if replay_protect > 0:
                        return 80.0 + replay_protect + (30.0 if _live_unblocked > 0 else 0.0)
                    return (-120.0 if (use_v2 and _live_unblocked > 0 and _rem_energy >= 1) else -180.0)
                return float(evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False)) + replay_protect

            scored = sorted(cards, key=_discard_prio)
            if min_sel == 0:
                # Gambling Chip / optional discard: discard Sly cards, statuses/curses, and basic Strikes
                chosen = [int(c["index"]) for c in scored if _discard_prio(c) <= -250.0][:max_sel]
                return _finalize_cs("select_cards", chosen) if chosen else _finalize_cs("skip_select", [])
            return _finalize_cs("select_cards", [int(c["index"]) for c in scored[:min_sel]])

        # Otherwise: discover / potion / fetch from draw or discard pile -> pick highest combat score
        if use_v2:
            is_to_draw = trig in _TO_DRAW_PILE_TRIGGER_CARDS
            is_free_play = trig in _FREE_PLAY_DISCOVER_TRIGGER_CARDS
        else:
            is_to_draw = trig in frozenset({"HEADBUTT", "HOLOGRAM", "PHOTON_CUT", "THINKING_AHEAD"})
            is_free_play = False
        scored = sorted(
            cards,
            key=lambda c: combat_card_select_score(
                c,
                cs_state,
                deck=deck,
                character=character,
                is_to_draw_pile=is_to_draw,
                free_play=is_free_play,
            ),
            reverse=True,
        )
        if use_v2 and min_sel == 0 and max_sel > 1:
            # Optional multi-fetch (e.g. Neow's Fury: put up to 2/3 cards from Discard Pile into Hand)
            chosen = [
                int(c["index"]) for c in scored
                if not is_status_or_curse_id(c["id"], c.get("type", ""))
                and combat_card_select_score(
                    c, cs_state, deck=deck, character=character, is_to_draw_pile=is_to_draw, free_play=is_free_play
                ) > -350.0
            ][:max_sel]
            return _finalize_cs("select_cards", chosen) if chosen else _finalize_cs("skip_select", [])
        k = max(min_sel, 1) if max_sel >= 1 else 0
        chosen = [int(c["index"]) for c in scored[:k]]
        return _finalize_cs("select_cards", chosen) if chosen else _finalize_cs("skip_select", [])

    # 4. Out-of-Combat Event / Relic Card Selection
    # Heuristic: if candidate list is mostly deck cards (or large), decide whether it's likely
    # an upgrade vs remove/transform by checking if all cards are already upgraded or not.
    deck_ids = {c["id"] for c in deck}
    from_deck = len(cards) >= 4 and sum(1 for c in cards if c["id"] in deck_ids) >= max(3, len(cards) // 2)
    if from_deck:
        # If no card in options is already upgraded and deck has upgraded cards, likely an Upgrade prompt;
        # otherwise default to low-retention removal/transform protection when min_sel >= 1.
        deck_has_upg = any(c.get("is_upgraded") for c in deck)
        opts_have_upg = any(c.get("is_upgraded") for c in cards)
        if deck_has_upg and not opts_have_upg:
            scored = sorted(cards, key=lambda c: evaluate_card_upgrade(c, deck=deck, character=character), reverse=True)
        else:
            scored = sorted(cards, key=lambda c: evaluate_deck_card_retention(c, deck=deck, character=character, is_transform=True))
    else:
        scored = sorted(cards, key=lambda c: evaluate_card(c, deck=deck, character=character, player=player), reverse=True)

    if min_sel == 0:
        if from_deck:
            chosen = [
                int(c["index"])
                for c in scored
                if evaluate_deck_card_retention(c, deck=deck, character=character, is_transform=True) < 42.0
            ][:max_sel]
            return ("select_cards", chosen) if chosen else ("skip_select", [])
        chosen = [int(c["index"]) for c in scored[:1] if evaluate_card(c, deck=deck, character=character, player=player) >= 62.0]
        return ("select_cards", chosen) if chosen else ("skip_select", [])

    return "select_cards", [int(c["index"]) for c in scored[:min_sel]]


# ─────────────────────────────────────────────────────────────────────────────
# Per-Worker Environment Initialization & Single Run Execution
# ─────────────────────────────────────────────────────────────────────────────

_WORKER_HYDRATOR: Optional[CatalogHydrator] = None


def _init_worker_runtime(catalog_path: str) -> CatalogHydrator:
    global _WORKER_HYDRATOR
    import sts2_auto.state as sts_state

    # Silence console & file logging inside worker processes
    sts_state.set_log_options(stream=io.StringIO(), write_files=False)

    if _WORKER_HYDRATOR is None:
        _WORKER_HYDRATOR = CatalogHydrator.from_file(catalog_path)
        _WORKER_HYDRATOR.populate_wiki_cache(sts_state.WIKI_CARD_CACHE)

        # Ensure get_wiki_card never touches localhost HTTP during offline sampling
        def _offline_get_wiki_card(cid, cname=""):
            key = str(cid or cname or "").upper().strip()
            if key in sts_state.WIKI_CARD_CACHE:
                return sts_state.WIKI_CARD_CACHE[key]
            key2 = norm_id(cid)
            return sts_state.WIKI_CARD_CACHE.get(key2)

        sts_state.get_wiki_card = _offline_get_wiki_card
        import sts2_auto.core.draft_engine as de
        de.get_wiki_card = _offline_get_wiki_card

    return _WORKER_HYDRATOR


def _reset_run_history(character: str, seed: str, ascension: int, build_id: str) -> None:
    import sts2_auto.state as sts_state

    rh = sts_state.run_history
    rh.clear()
    rh.update({
        "start_time": "",
        "character": norm_id(character),
        "seed": seed,
        "act": 1,
        "floor": 1,
        "picked_cards": [],
        "events": [],
        "ancient_choice": "",
        "last_enemy": "",
        "death_cause": "",
        "tracked_deck": [],
        "tracked_relics": [],
        "skipped_card_on_floor": -1,
        "skipped_card_rewards_count": 0,
        "skipped_card_rewards_floor": -1,
        "last_claimed_card_items_count": None,
        "rerolled_pack_sigs": [],
        "sacrificed_pack_sigs": [],
        "next_node_forced_elite": False,
        "route_context": {"has_shop_ahead": False, "has_rest_ahead": False, "shop_distance": 99, "rest_distance": 99},
        "next_node_is_boss": False,
        "last_combat_state": {},
        "act_boss": "",
        "act_bosses": [],
        "act_encounter_model": None,
        "upcoming_pool_profile": None,
        "_last_seen_map_act": 0,
        "entered_card_reward_screen": False,
        "pending_enchant_type": None,
        "shop_cards_bought_on_floor": {},
        "skipped_special_card_floor": -1,
        "skipped_potion_on_floor": -1,
        "decision_journal": [],
        "combat_entry_snapshot": None,
        "shop_session_summary": None,
        "act_digests": [],
        "last_acknowledged_act": 0,
        "loss_recap_pending": False,
        "_journal_digest_cursor": 0,
        "model_version": "headless_heuristic",
        "ascension": ascension,
        "_pending_map_transition": None,
        "_embark_in_flight": None,
        "combat_mode": "heuristic",
        "autonomy_mode": "full_auto",
        "game_mode": "standard",
        "setup_confirmed": True,
        "target_ascension": ascension,
        "target_game_mode": "standard",
        "target_character": norm_id(character),
        "game_version": build_id,
        "seen_architect": False,
    })


class HeadlessProcess:
    """Thin line-JSON client around `dotnet exec Sts2Headless.dll`."""

    def __init__(self, dotnet_bin: str, dll_path: str, timeout_sec: float = 25.0):
        self.timeout_sec = timeout_sec
        self.proc = subprocess.Popen(
            [dotnet_bin, "exec", dll_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._q: "queue.Queue[Optional[str]]" = queue.Queue()
        self._stderr_tail: "deque[str]" = deque(maxlen=20)
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self._reader.start()
        self._stderr_reader.start()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self._q.put(line)
        self._q.put(None)

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            s = line.strip()
            if s:
                self._stderr_tail.append(s)

    def stderr_summary(self, max_chars: int = 600) -> str:
        joined = " | ".join(self._stderr_tail)
        if len(joined) > max_chars:
            return joined[-max_chars:]
        return joined

    def read_json(self) -> Dict[str, Any]:
        while True:
            try:
                line = self._q.get(timeout=self.timeout_sec)
            except queue.Empty:
                tail = self.stderr_summary()
                suffix = f" (stderr: {tail})" if tail else ""
                raise TimeoutError(f"Simulator response timed out after {self.timeout_sec}s{suffix}") from None
            if line is None:
                self._stderr_reader.join(timeout=0.5)
                rc = self.proc.poll()
                tail = self.stderr_summary()
                detail = f"rc={rc}" + (f", stderr={tail}" if tail else "")
                raise RuntimeError(f"Simulator process exited unexpectedly (EOF; {detail})")
            s = line.strip()
            if s.startswith("{"):
                return json.loads(s)

    def send(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
        self.proc.stdin.flush()
        return self.read_json()

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.write('{"cmd":"quit"}\n')
                self.proc.stdin.flush()
        except Exception:
            pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=3)
        except Exception:
            try:
                self.proc.kill()
                self.proc.wait(timeout=1)
            except Exception:
                pass
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass


def build_combat_outcome_dict(
    entry: Dict[str, Any],
    *,
    hp_after: int,
    potions_after: Optional[List[Dict[str, Any]]],
    died: bool,
    build_id: str,
    seed: str,
    character: str,
    ascension: int,
    policy_tag: str,
) -> Dict[str, Any]:
    """Constructs a schema-aligned `combat_outcome` telemetry record in memory."""
    r_ids = telemetry_logger.slim_relic_ids(entry.get("relics"))
    p_before = telemetry_logger.slim_potion_ids(entry.get("potions_before"))
    p_after = telemetry_logger.slim_potion_ids(potions_after) if potions_after is not None else []
    explicit_used = [norm_id(x) for x in (entry.get("potions_used") or []) if x]
    if explicit_used:
        used_list = explicit_used
    elif potions_after is not None:
        used_list = telemetry_logger._diff_potions_used(p_before, p_after)
    else:
        used_list = []

    hp_before = int(entry.get("hp_before") or 0)
    max_hp = max(1, int(entry.get("max_hp") or 70))
    raw_hp_delta = hp_before - int(hp_after)
    post_heal = telemetry_logger.estimate_post_combat_heal(r_ids, int(hp_after), max_hp, bool(died))
    combat_hp_loss = max(0, raw_hp_delta + post_heal) if not died else max(hp_before, raw_hp_delta)

    slim_enemies = [
        {
            "id": norm_id(e.get("id") or e.get("name")),
            "max_hp": int(e.get("max_hp") or e.get("hp") or 0),
        }
        for e in (entry.get("enemies") or [])
        if isinstance(e, dict)
    ]

    return {
        "record_type": "combat_outcome",
        "schema_ver": telemetry_logger.TELEMETRY_SCHEMA_VERSION,
        "ts": int(time.time()),
        "build_id": str(build_id),
        "seed": str(seed),
        "character": norm_id(character),
        "ascension": int(ascension),
        "policy_tag": str(policy_tag),
        "act": int(entry.get("act") or 1),
        "floor": int(entry.get("floor") or 1),
        "room_type": str(entry.get("room_type") or "monster"),
        "encounter_id": norm_id(entry.get("encounter_id") or ""),
        "enemies": slim_enemies,
        "hp_before": hp_before,
        "max_hp": max_hp,
        "gold": int(entry.get("gold") or 0),
        "deck": telemetry_logger.slim_deck_snapshot(entry.get("deck")),
        "relics": r_ids,
        "potions_before": p_before,
        "hp_after": int(hp_after),
        "raw_hp_delta": int(raw_hp_delta),
        "post_combat_heal_est": int(post_heal),
        "combat_hp_loss": int(combat_hp_loss),
        "potions_used": used_list,
        "used_any_potion": bool(used_list),
        "turns": max(1, int(entry.get("turns") or 1)),
        "died": bool(died),
    }


def build_macro_decision_dict(
    *,
    build_id: str,
    seed: str,
    character: str,
    ascension: int,
    policy_tag: str,
    act: int,
    floor: int,
    screen_type: str,
    player: Dict[str, Any],
    candidates: List[Any],
    chosen: Any,
    decision_source: str,
    upcoming_pool_profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "record_type": "macro_decision",
        "schema_ver": telemetry_logger.TELEMETRY_SCHEMA_VERSION,
        "ts": int(time.time()),
        "build_id": str(build_id),
        "seed": str(seed),
        "character": norm_id(character),
        "ascension": int(ascension),
        "policy_tag": str(policy_tag),
        "act": int(act),
        "floor": int(floor),
        "screen_type": str(screen_type),
        "hp": int(player.get("hp") or 0),
        "max_hp": max(1, int(player.get("max_hp") or 70)),
        "gold": int(player.get("gold") or 0),
        "deck": telemetry_logger.slim_deck_snapshot(player.get("deck")),
        "relics": telemetry_logger.slim_relic_ids(player.get("relics")),
        "potions": telemetry_logger.slim_potion_ids(player.get("potions")),
        "candidates": candidates,
        "chosen": chosen,
        "decision_source": str(decision_source),
        "upcoming_pool_profile": dict(upcoming_pool_profile) if isinstance(upcoming_pool_profile, dict) else None,
    }


_WORKER_SIM: Optional[HeadlessProcess] = None
_WORKER_SIM_KEY: Optional[Tuple[str, str]] = None
_WORKER_SIM_RUNS: int = 0


def _close_worker_sim() -> None:
    global _WORKER_SIM, _WORKER_SIM_KEY, _WORKER_SIM_RUNS
    if _WORKER_SIM is not None:
        try:
            _WORKER_SIM.close()
        except Exception:
            pass
    _WORKER_SIM = None
    _WORKER_SIM_KEY = None
    _WORKER_SIM_RUNS = 0


atexit.register(_close_worker_sim)


def _acquire_worker_sim(
    dotnet_bin: str,
    dll_path: str,
    timeout_sec: float,
    recycle_every: int,
) -> Tuple[HeadlessProcess, bool]:
    """
    Returns `(sim, was_reused)`. When `recycle_every > 1`, reuses one persistent
    `Sts2Headless` child process per worker across up to `recycle_every` runs,
    eliminating ~1.5-2.0s of cold .NET CLR + Harmony + sts2.dll boot per run.
    """
    global _WORKER_SIM, _WORKER_SIM_KEY, _WORKER_SIM_RUNS
    key = (dotnet_bin, dll_path)
    if (
        recycle_every > 1
        and _WORKER_SIM is not None
        and _WORKER_SIM_KEY == key
        and _WORKER_SIM_RUNS < recycle_every
        and _WORKER_SIM.proc.poll() is None
    ):
        _WORKER_SIM.timeout_sec = timeout_sec
        return _WORKER_SIM, True

    _close_worker_sim()
    sim = HeadlessProcess(dotnet_bin, dll_path, timeout_sec=timeout_sec)
    ready = sim.read_json()
    if ready.get("type") != "ready":
        sim.close()
        raise RuntimeError(f"bad_ready:{ready}")
    if recycle_every > 1:
        _WORKER_SIM = sim
        _WORKER_SIM_KEY = key
        _WORKER_SIM_RUNS = 0
    return sim, False


def run_single_episode(config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Executes one full headless STS2 run in an isolated worker process and returns
    summary metrics plus collected telemetry records (`combat_outcome` & `macro_decision`).
    """
    t0 = time.monotonic()
    seed = str(config["seed"])
    character = str(config.get("character") or "Silent")
    ascension = int(config.get("ascension") if config.get("ascension") is not None else 10)
    explore_rate = float(config.get("explore_rate") or 0.0)
    policy_tag = str(config.get("policy_tag") or "headless_heuristic")
    build_id = str(config.get("build_id") or "v0.115.0")
    dll_path = str(config["dll_path"])
    dotnet_bin = str(config["dotnet_bin"])
    catalog_path = str(config["catalog_path"])
    max_steps = int(config.get("max_steps") or 2600)
    timeout_sec = float(config.get("timeout_sec") or 25.0)
    recycle_every = max(1, int(config.get("recycle_every") or 50))
    record_macro = bool(config.get("record_macro", True))
    record_turns = bool(config.get("record_turns", False))
    audit_anomalies = bool(config.get("audit_anomalies", False))
    run_audit_findings: List[Dict[str, Any]] = []
    use_risk_gate = bool(config.get("risk_gate", False))
    use_combat_value = bool(config.get("combat_value", False))
    use_synergy_head = bool(config.get("synergy_head", False))
    use_draft_ranker = bool(config.get("draft_ranker", False))
    dr_schedule = str(config.get("draft_ranker_schedule") or "")
    os.environ["STS2_RISK_GATE_ENABLED"] = "1" if use_risk_gate else "0"
    os.environ["STS2_COMBAT_VALUE_ENABLED"] = "1" if use_combat_value else "0"
    os.environ["STS2_SYNERGY_HEAD_ENABLED"] = "1" if use_synergy_head else "0"
    os.environ["STS2_DRAFT_RANKER_ENABLED"] = "1" if use_draft_ranker else "0"
    if use_draft_ranker and dr_schedule:
        os.environ["STS2_DRAFT_RANKER_SCHEDULE"] = dr_schedule
    else:
        os.environ.pop("STS2_DRAFT_RANKER_SCHEDULE", None)

    hydrator = _init_worker_runtime(catalog_path)
    _reset_run_history(character, seed, ascension, build_id)

    import sts2_auto.state as sts_state
    from sts2_auto.core import combat_engine, combat_value, event_engine, monster_engine, route_shop_engine

    rng = random.Random(f"explore::{seed}")
    records: List[Dict[str, Any]] = []
    combat_count = 0
    macro_count = 0
    sim: Optional[HeadlessProcess] = None
    was_reused = False
    keep_sim = False

    # Active combat tracker
    active_combat: Optional[Dict[str, Any]] = None
    last_combat_round = 0
    cards_played_this_turn = 0
    attacks_played_this_turn = 0
    last_played_card_id = ""
    last_hand_ids: List[str] = []
    last_combat_adapted: Optional[Dict[str, Any]] = None

    # Map & loop guards
    cached_full_map: Optional[Dict[str, Any]] = None
    cached_map_act: int = -1
    act_enc_history: Dict[int, Dict[str, List[str]]] = {}
    act_id_by_num: Dict[int, str] = {}
    act_model_dirty: bool = True
    shop_blocked_floor: int = -1
    shop_blocked_indices: set = set()
    shop_step_count_floor: int = 0
    event_step_counts: Dict[Tuple[int, int, str], int] = {}

    def flush_active_combat(resp_after: Dict[str, Any], died: bool) -> None:
        nonlocal active_combat, combat_count
        if active_combat is None:
            return
        rp_after = resp_after.get("player") or {}
        hp_after = 0 if died else int(rp_after.get("hp") or 0)
        potions_after = [
            hydrator.hydrate_potion(p, default_slot=i)
            for i, p in enumerate(rp_after.get("potions") or [])
            if isinstance(p, dict)
        ]
        rec = build_combat_outcome_dict(
            active_combat,
            hp_after=hp_after,
            potions_after=potions_after,
            died=died,
            build_id=build_id,
            seed=seed,
            character=character,
            ascension=ascension,
            policy_tag=policy_tag,
        )
        records.append(rec)
        # Track already-visited encounters strictly from completed combats (read-only history)
        _rec_act = int(rec.get("act") or 1)
        _rec_rt = str(rec.get("room_type") or "monster").lower()
        _rec_eid = norm_id(rec.get("encounter_id") or "")
        if _rec_eid and not _rec_eid.endswith("_EVENT_ENCOUNTER") and "_EVENT_" not in _rec_eid:
            _hist = act_enc_history.setdefault(
                _rec_act, {"normal_encounters": [], "elite_encounters": [], "boss_encounters": []}
            )
            if _rec_rt == "elite":
                _hist["elite_encounters"].append(_rec_eid)
            elif _rec_rt == "boss":
                _hist["boss_encounters"].append(_rec_eid)
            else:
                _hist["normal_encounters"].append(_rec_eid)
            nonlocal act_model_dirty
            act_model_dirty = True
        if record_turns and active_combat.get("turn_snapshots"):
            post_heal = int(rec.get("post_combat_heal_est") or 0)
            hp_combat_end = 0 if died else max(0, hp_after - post_heal)
            tot_turns = max(1, int(active_combat.get("turns") or 1))
            for snap in active_combat["turn_snapshots"]:
                t_hp = max(0, int(snap.get("hp") or 0))
                rem_loss = t_hp if died else max(0, t_hp - hp_combat_end)
                records.append({
                    "record_type": "combat_turn_snapshot",
                    "schema_ver": "1.0",
                    "build_id": str(build_id),
                    "seed": str(seed),
                    "character": norm_id(character),
                    "policy_tag": str(policy_tag),
                    "combat_idx": combat_count,
                    "snapshot": snap,
                    "rem_hp_loss": int(rem_loss),
                    "died": bool(died),
                    "rem_turns": max(1, tot_turns - int(snap.get("round_num") or 1) + 1),
                })
        if active_combat is not None and active_combat.get("audit_tracker") is not None:
            run_audit_findings.extend(active_combat["audit_tracker"].finalize())
        combat_count += 1
        active_combat = None

    step = 0
    try:
        sim, was_reused = _acquire_worker_sim(dotnet_bin, dll_path, timeout_sec, recycle_every)
        start_payload = {
            "cmd": "start_run",
            "character": character,
            "ascension": ascension,
            "seed": seed,
            "lang": "en",
        }
        state = sim.send(start_payload)
        if (
            was_reused
            and state.get("type") == "error"
            and "State is already set" in str(state.get("message") or "")
        ):
            # Backwards-compatibility fallback for older Sts2Headless builds without StartRun CleanUp.
            _close_worker_sim()
            recycle_every = 1
            sim, was_reused = _acquire_worker_sim(dotnet_bin, dll_path, timeout_sec, 1)
            state = sim.send(start_payload)

        stuck_count = 0
        last_state_sig = None

        while step < max_steps:
            step += 1
            if state.get("type") == "error":
                err_msg = str(state.get("message") or "unknown_sim_error")
                return {
                    "seed": seed,
                    "completed": False,
                    "victory": False,
                    "error": err_msg,
                    "steps": step,
                    "act": (state.get("context") or {}).get("act"),
                    "floor": (state.get("context") or {}).get("total_floor") or (state.get("context") or {}).get("floor"),
                    "combats": combat_count,
                    "elapsed_sec": round(time.monotonic() - t0, 3),
                    "records": records,
                }

            decision = str(state.get("decision") or "")
            ctx = state.get("context") or {}
            cur_act = int(ctx.get("act") or state.get("act") or 1)
            cur_floor = int(ctx.get("total_floor") or ctx.get("floor") or state.get("floor") or 0)
            sts_state.run_history["act"] = cur_act
            sts_state.run_history["floor"] = cur_floor
            _ctx_act_id = norm_id(ctx.get("act_id") or "")
            if _ctx_act_id and act_id_by_num.get(cur_act) != _ctx_act_id:
                act_id_by_num[cur_act] = _ctx_act_id
                act_model_dirty = True
            _ctx_boss = ctx.get("boss") if isinstance(ctx.get("boss"), dict) else {}
            if _ctx_boss.get("id"):
                sts_state.run_history["act_boss"] = norm_id(_ctx_boss["id"])
            if act_model_dirty or int(sts_state.run_history.get("_last_pool_act") or -1) != cur_act:
                _aid = act_id_by_num.get(cur_act) or ""
                if _aid:
                    _hist = act_enc_history.get(cur_act) or {}
                    _act_model = monster_engine.build_read_only_act_encounter_model(
                        _aid,
                        normal_encounters=_hist.get("normal_encounters"),
                        elite_encounters=_hist.get("elite_encounters"),
                        boss_encounters=_hist.get("boss_encounters"),
                        build_id=build_id,
                    )
                    if _act_model is not None:
                        sts_state.run_history["act_encounter_model"] = _act_model
                        sts_state.run_history["upcoming_pool_profile"] = monster_engine.compile_upcoming_pool_profile(
                            _act_model, build_id=build_id
                        )
                        sts_state.run_history["_last_pool_act"] = cur_act
                        act_model_dirty = False
                elif int(sts_state.run_history.get("_last_pool_act") or -1) != cur_act:
                    sts_state.run_history["act_encounter_model"] = None
                    sts_state.run_history["upcoming_pool_profile"] = None
                    sts_state.run_history["_last_pool_act"] = cur_act

            # Flush completed combat as soon as we exit combat (not combat_play & not in-combat card_select)
            in_combat_card_select = (decision == "card_select" and bool(state.get("in_combat")))
            if active_combat is not None and decision != "combat_play" and not in_combat_card_select:
                is_death = (decision == "game_over" and not bool(state.get("victory")))
                flush_active_combat(state, died=is_death)

            # Stuck detection
            rp_cur = state.get("player") or {}
            en_hp_sum = sum(int(e.get("hp") or 0) for e in (state.get("enemies") or []) if isinstance(e, dict))
            sig = (
                decision,
                cur_act,
                cur_floor,
                state.get("round"),
                rp_cur.get("hp"),
                rp_cur.get("gold"),
                state.get("energy"),
                len(state.get("hand") or []),
                en_hp_sum,
            )
            if sig == last_state_sig:
                stuck_count += 1
                if stuck_count >= 25:
                    return {
                        "seed": seed,
                        "completed": False,
                        "victory": False,
                        "error": f"stuck_at_{decision}_a{cur_act}_f{cur_floor}",
                        "steps": step,
                        "act": cur_act,
                        "floor": cur_floor,
                        "combats": combat_count,
                        "elapsed_sec": round(time.monotonic() - t0, 3),
                        "records": records,
                    }
            else:
                stuck_count = 0
                last_state_sig = sig

            # ── 1. GAME OVER ────────────────────────────────────────────────
            if decision == "game_over":
                victory = bool(state.get("victory"))
                for _rec in records:
                    if isinstance(_rec, dict) and _rec.get("record_type") == "combat_outcome":
                        _rec["run_won"] = victory
                keep_sim = (recycle_every > 1)
                return {
                    "seed": seed,
                    "completed": True,
                    "victory": victory,
                    "steps": step,
                    "act": cur_act,
                    "floor": cur_floor,
                    "hp": int(rp_cur.get("hp") or 0),
                    "max_hp": int(rp_cur.get("max_hp") or 0),
                    "deck_size": int(rp_cur.get("deck_size") or len(rp_cur.get("deck") or [])),
                    "combats": combat_count,
                    "macros": macro_count,
                    "elapsed_sec": round(time.monotonic() - t0, 3),
                    "records": records,
                    "audit_findings": run_audit_findings,
                }

            # ── 2. COMBAT PLAY (100% deterministic sts2_auto policy pi) ────
            if decision == "combat_play":
                rnd = max(1, int(state.get("round") or 1))
                enc_id = norm_id(ctx.get("encounter_id") or "")
                room_t = str(ctx.get("room_type") or "Monster").lower()
                if room_t not in ("monster", "elite", "boss"):
                    room_t = "monster"

                if active_combat is None:
                    # Capture exact pre-combat snapshot (Turn 1 entry)
                    p_snap = adapt_player(state, hydrator, character_override=character, in_combat=False)
                    active_combat = {
                        "act": cur_act,
                        "floor": cur_floor,
                        "room_type": room_t,
                        "encounter_id": enc_id or "_".join(
                            norm_id(e.get("id") or e.get("name")) for e in (state.get("enemies") or [])
                        ),
                        "enemies": [
                            {"id": norm_id(e.get("id") or e.get("name")), "max_hp": int(e.get("max_hp") or e.get("hp") or 0)}
                            for e in (state.get("enemies") or [])
                            if isinstance(e, dict)
                        ],
                        "hp_before": int(p_snap["hp"]),
                        "max_hp": int(p_snap["max_hp"]),
                        "gold": int(p_snap["gold"]),
                        "deck": list(p_snap["deck"]),
                        "relics": list(p_snap["relics"]),
                        "potions_before": list(p_snap["potions"]),
                        "potions_used": [],
                        "turns": rnd,
                        "deck_summary": combat_value.summarize_deck_for_combat_value(p_snap["deck"]),
                        "turn_snapshots": [],
                        "recorded_rounds": set(),
                        "audit_tracker": (
                            CombatAuditTracker(context={
                                "seed": seed,
                                "character": character,
                                "act": cur_act,
                                "floor": cur_floor,
                                "encounter_id": norm_id(str(state.get("encounter_id") or state.get("encounter") or "")),
                            })
                            if audit_anomalies
                            else None
                        ),
                    }
                    last_combat_round = rnd
                    cards_played_this_turn = 0
                    attacks_played_this_turn = 0
                    last_played_card_id = ""
                else:
                    if rnd != last_combat_round:
                        last_combat_round = rnd
                        cards_played_this_turn = 0
                        attacks_played_this_turn = 0
                        last_played_card_id = ""
                    active_combat["turns"] = max(int(active_combat.get("turns") or 1), rnd)

                adapted, ent_to_idx = adapt_combat_state(
                    state,
                    hydrator,
                    character=character,
                    ascension=ascension,
                    seed=seed,
                    build_id=build_id,
                    cards_played_this_turn=cards_played_this_turn,
                    attacks_played_this_turn=attacks_played_this_turn,
                )
                last_combat_adapted = adapted
                if record_turns and active_combat is not None and cards_played_this_turn == 0:
                    rec_rounds = active_combat.setdefault("recorded_rounds", set())
                    if rnd not in rec_rounds:
                        rec_rounds.add(rnd)
                        active_combat.setdefault("turn_snapshots", []).append(
                            combat_value.extract_turn_snapshot_from_adapted_state(
                                adapted,
                                deck_summary=active_combat.get("deck_summary"),
                            )
                        )
                hand_list = adapted["player"].get("hand") or []
                last_hand_ids = [c["id"] for c in hand_list]

                dispatched: Dict[str, Any] = {"called": False, "next_state": None, "act": "", "card": None}
                _audit_tr = active_combat.get("audit_tracker") if active_combat is not None else None
                _bdet: Optional[Dict[str, Any]] = {} if _audit_tr is not None else None
                _draw_cnt_before = int(adapted["player"].get("draw_pile_count") or len(adapted["player"].get("draw_pile") or []))
                _hp_before_step = int(adapted["player"].get("hp") or 0)
                _has_slow_step = any(combat_engine.enemy_has_status_present(e, "SLOW") for e in ((adapted.get("battle") or {}).get("enemies") or []))
                _has_art_step = any(combat_engine.get_enemy_status_amount(e, "ARTIFACT") > 0 for e in ((adapted.get("battle") or {}).get("enemies") or []))

                def _combat_api_post(payload: Dict[str, Any]) -> Dict[str, Any]:
                    nonlocal cards_played_this_turn, attacks_played_this_turn, last_played_card_id
                    act_name = str(payload.get("action") or "")
                    dispatched["act"] = act_name
                    if act_name == "play_card":
                        c_idx = int(payload.get("card_index", 0))
                        sim_args: Dict[str, Any] = {"card_index": c_idx}
                        tgt_ent = payload.get("target")
                        if tgt_ent is not None and tgt_ent in ent_to_idx:
                            sim_args["target_index"] = ent_to_idx[tgt_ent]
                        elif ent_to_idx:
                            # If card needs AnyEnemy and target wasn't mapped, fall back to enemy 0
                            card_obj = next((c for c in hand_list if int(c.get("index", -1)) == c_idx), None)
                            if card_obj and card_obj.get("target_type") == "AnyEnemy":
                                sim_args["target_index"] = 0
                        resp = sim.send({"cmd": "action", "action": "play_card", "args": sim_args})
                        if resp.get("type") == "error":
                            return {"status": "error", "error": resp.get("message", "play_card_error")}
                        card_obj = next((c for c in hand_list if int(c.get("index", -1)) == c_idx), None)
                        dispatched["card"] = card_obj
                        cards_played_this_turn += 1
                        if card_obj:
                            last_played_card_id = card_obj.get("id") or ""
                            if card_obj.get("type") == "Attack":
                                attacks_played_this_turn += 1
                                if _audit_tr is not None:
                                    _audit_tr.note_attack_played(rnd)
                        dispatched["called"] = True
                        dispatched["next_state"] = resp
                        return {"status": "ok"}

                    if act_name == "use_potion":
                        slot = int(payload.get("slot", 0))
                        sim_args = {"potion_index": slot}
                        tgt_ent = payload.get("target")
                        if tgt_ent is not None and tgt_ent in ent_to_idx:
                            sim_args["target_index"] = ent_to_idx[tgt_ent]
                        elif ent_to_idx:
                            pot_obj = next((p for p in (adapted["player"].get("potions") or []) if int(p.get("slot", -1)) == slot), None)
                            if pot_obj and pot_obj.get("target_type") == "AnyEnemy":
                                sim_args["target_index"] = 0
                        pot_obj = next((p for p in (adapted["player"].get("potions") or []) if int(p.get("slot", -1)) == slot), None)
                        resp = sim.send({"cmd": "action", "action": "use_potion", "args": sim_args})
                        if resp.get("type") == "error":
                            return {"status": "error", "error": resp.get("message", "use_potion_error")}
                        if active_combat is not None and pot_obj:
                            pot_id = pot_obj.get("id") or "POTION"
                            active_combat.setdefault("potions_used", []).append(pot_id)
                            if _audit_tr is not None:
                                _enemies_after = resp.get("enemies") or []
                                _lethal_pot = (str(resp.get("decision") or "") != "combat_play") or (
                                    bool(_enemies_after) and all(int(e.get("hp") or 0) <= 0 for e in _enemies_after)
                                )
                                _audit_tr.record_potion_use(
                                    rnd,
                                    pot_id,
                                    lethal=_lethal_pot,
                                    strict_lethal_incoming=bool((_bdet or {}).get("strict_lethal_incoming", False)),
                                )
                        last_played_card_id = str((pot_obj or {}).get("id") or "")
                        dispatched["called"] = True
                        dispatched["next_state"] = resp
                        return {"status": "ok"}

                    if act_name == "end_turn":
                        resp = sim.send({"cmd": "action", "action": "end_turn"})
                        if resp.get("type") == "error":
                            return {"status": "error", "error": resp.get("message", "end_turn_error")}
                        dispatched["called"] = True
                        dispatched["next_state"] = resp
                        return {"status": "ok"}

                    return {"status": "error", "error": f"unsupported_combat_action:{act_name}"}

                combat_engine.handle_combat(
                    adapted,
                    api_post_fn=_combat_api_post,
                    yield_for_agent=False,
                    allow_proactive_potions=True,
                    beam_details=_bdet,
                )
                if dispatched["called"] and dispatched["next_state"] is not None:
                    state = dispatched["next_state"]
                else:
                    # Safe fallback if combat_engine declined or card failed: end turn cleanly
                    dispatched["act"] = "end_turn"
                    state = sim.send({"cmd": "action", "action": "end_turn"})
                if _audit_tr is not None:
                    _rp_after = state.get("player") or {}
                    _draw_cnt_after = int(_rp_after.get("draw_pile_count") or len(_rp_after.get("draw_pile") or []))
                    _next_dec = str(state.get("decision") or "")
                    _audit_tr.record_beam_step(
                        rnd,
                        _bdet,
                        hand_list,
                        dispatched["act"] or "end_turn",
                        card_played=dispatched["card"],
                        draw_changed=(_draw_cnt_after != _draw_cnt_before),
                        hand_grew_unexpectedly=(len(_rp_after.get("hand") or []) >= len(hand_list)),
                        has_slow=_has_slow_step,
                        has_artifact=_has_art_step,
                        hp_before=_hp_before_step,
                        hp_after=_rp_after.get("hp"),
                        next_decision=_next_dec,
                        died=(_next_dec == "game_over" and not bool(state.get("victory"))),
                    )
                continue

            # ── 3. MAP SELECT ───────────────────────────────────────────────
            if decision == "map_select":
                choices = state.get("choices") or []
                if not choices:
                    state = sim.send({"cmd": "action", "action": "proceed"})
                    continue

                # At Act start (floor == 0), always enter Ancient blessing node if present
                ancient_opt = next((c for c in choices if str(c.get("type") or "") == "Ancient"), None)
                if ancient_opt is not None and cur_floor == 0:
                    cached_full_map = None
                    state = sim.send({
                        "cmd": "action",
                        "action": "select_map_node",
                        "args": {"col": ancient_opt["col"], "row": ancient_opt["row"]},
                    })
                    continue

                if cached_full_map is None or cached_map_act != cur_act:
                    cached_full_map = sim.send({"cmd": "get_map"})
                    cached_map_act = cur_act

                adapted_map = adapt_map_state(
                    state, cached_full_map, hydrator, character, ascension, seed, build_id
                )

                chosen_choice = None
                decision_src = "heuristic"
                if len(choices) > 1 and explore_rate > 0.0 and rng.random() < explore_rate:
                    chosen_choice = rng.choice(choices)
                    decision_src = "explore_random"
                else:
                    picked_idx_box: Dict[str, Optional[int]] = {"idx": None}

                    def _map_api_post(payload: Dict[str, Any]) -> Dict[str, Any]:
                        if payload.get("action") == "choose_map_node":
                            picked_idx_box["idx"] = int(payload.get("index", 0))
                        return {"status": "ok"}

                    route_shop_engine.handle_map(adapted_map, api_post_fn=_map_api_post, yield_for_agent=False)
                    p_idx = picked_idx_box["idx"]
                    if p_idx is not None and 0 <= p_idx < len(choices):
                        chosen_choice = choices[p_idx]
                    else:
                        chosen_choice = choices[0]

                if record_macro and len(choices) > 1:
                    records.append(build_macro_decision_dict(
                        build_id=build_id,
                        seed=seed,
                        character=character,
                        ascension=ascension,
                        policy_tag=policy_tag,
                        act=cur_act,
                        floor=cur_floor,
                        screen_type="map",
                        player=adapted_map["player"],
                        candidates=[{"col": c["col"], "row": c["row"], "type": c.get("type")} for c in choices],
                        chosen={"col": chosen_choice["col"], "row": chosen_choice["row"], "type": chosen_choice.get("type")},
                        decision_source=decision_src,
                        upcoming_pool_profile=sts_state.run_history.get("upcoming_pool_profile"),
                    ))
                    macro_count += 1

                state = sim.send({
                    "cmd": "action",
                    "action": "select_map_node",
                    "args": {"col": chosen_choice["col"], "row": chosen_choice["row"]},
                })
                continue

            # ── 4. CARD REWARD ──────────────────────────────────────────────
            if decision == "card_reward":
                adapted_cr = adapt_card_reward_state(state, hydrator, character, ascension, seed, build_id)
                cards = adapted_cr["card_reward"]["cards"]
                can_skip = bool(adapted_cr["card_reward"]["can_skip"])

                chosen_action: Tuple[str, Optional[int]] = ("skip_card_reward", None)
                decision_src = "heuristic"
                pre_pick_player = dict(adapted_cr["player"])
                pre_pick_player["deck"] = [dict(c) if isinstance(c, dict) else c for c in (adapted_cr["player"].get("deck") or [])]
                if cards and explore_rate > 0.0 and rng.random() < explore_rate:
                    # Controlled exploration: cover greedy takes, random drafts, and skips
                    r_roll = rng.random()
                    if can_skip and r_roll < 0.30:
                        chosen_action = ("skip_card_reward", None)
                        decision_src = "explore_skip"
                    else:
                        c_pick = rng.choice(cards)
                        chosen_action = ("select_card_reward", int(c_pick["index"]))
                        decision_src = "explore_random"
                else:
                    cr_box: Dict[str, Any] = {"action": None, "index": None}

                    def _cr_api_post(payload: Dict[str, Any]) -> Dict[str, Any]:
                        cr_box["action"] = payload.get("action")
                        cr_box["index"] = payload.get("card_index") if payload.get("card_index") is not None else payload.get("index")
                        return {"status": "ok"}

                    event_engine.handle_card_reward(adapted_cr, api_post_fn=_cr_api_post, yield_for_agent=False)
                    if cr_box["action"] == "select_card_reward" and cr_box["index"] is not None:
                        chosen_action = ("select_card_reward", int(cr_box["index"]))
                    elif not can_skip and cards:
                        chosen_action = ("select_card_reward", int(cards[0]["index"]))
                    else:
                        chosen_action = ("skip_card_reward", None)

                if record_macro:
                    cands = [{"id": c["id"], "upgraded": bool(c.get("is_upgraded"))} for c in cards]
                    if can_skip:
                        cands.append({"id": "SKIP"})
                    if chosen_action[0] == "select_card_reward" and chosen_action[1] is not None:
                        picked_c = next((c for c in cards if int(c["index"]) == chosen_action[1]), None)
                        chosen_rec = {"id": picked_c["id"], "upgraded": bool(picked_c.get("is_upgraded"))} if picked_c else {"id": "SKIP"}
                    else:
                        chosen_rec = {"id": "SKIP"}
                    _cr_rec = build_macro_decision_dict(
                        build_id=build_id,
                        seed=seed,
                        character=character,
                        ascension=ascension,
                        policy_tag=policy_tag,
                        act=cur_act,
                        floor=cur_floor,
                        screen_type="card_reward",
                        player=pre_pick_player,
                        candidates=cands,
                        chosen=chosen_rec,
                        decision_source=decision_src,
                        upcoming_pool_profile=sts_state.run_history.get("upcoming_pool_profile"),
                    )
                    _cr_rec["deck_is_pre_pick"] = True
                    records.append(_cr_rec)
                    macro_count += 1

                if chosen_action[0] == "select_card_reward" and chosen_action[1] is not None:
                    state = sim.send({
                        "cmd": "action",
                        "action": "select_card_reward",
                        "args": {"card_index": chosen_action[1]},
                    })
                else:
                    state = sim.send({"cmd": "action", "action": "skip_card_reward"})
                continue

            # ── 5. REST SITE ────────────────────────────────────────────────
            if decision == "rest_site":
                adapted_rs = adapt_rest_site_state(state, hydrator, character, ascension, seed, build_id)
                opts = adapted_rs["rest_site"]["options"]
                enabled = [o for o in opts if o.get("is_enabled", True)]
                if not enabled:
                    state = sim.send({"cmd": "action", "action": "leave_room"})
                    continue

                chosen_opt_idx: Optional[int] = None
                decision_src = "heuristic"
                if len(enabled) > 1 and explore_rate > 0.0 and rng.random() < (explore_rate * 0.5):
                    chosen_opt_idx = int(rng.choice(enabled)["index"])
                    decision_src = "explore_random"
                else:
                    rs_box: Dict[str, Any] = {"action": None, "index": None}

                    def _rs_api_post(payload: Dict[str, Any]) -> Dict[str, Any]:
                        rs_box["action"] = payload.get("action")
                        rs_box["index"] = payload.get("index")
                        return {"status": "ok"}

                    route_shop_engine.handle_rest_site(adapted_rs, api_post_fn=_rs_api_post, yield_for_agent=False)
                    if rs_box["action"] == "choose_rest_option" and rs_box["index"] is not None:
                        chosen_opt_idx = int(rs_box["index"])

                if record_macro and len(enabled) > 1:
                    chosen_obj = next((o for o in enabled if int(o["index"]) == chosen_opt_idx), None)
                    records.append(build_macro_decision_dict(
                        build_id=build_id,
                        seed=seed,
                        character=character,
                        ascension=ascension,
                        policy_tag=policy_tag,
                        act=cur_act,
                        floor=cur_floor,
                        screen_type="rest_site",
                        player=adapted_rs["player"],
                        candidates=[o["id"] for o in enabled],
                        chosen=chosen_obj["id"] if chosen_obj else "PROCEED",
                        decision_source=decision_src,
                        upcoming_pool_profile=sts_state.run_history.get("upcoming_pool_profile"),
                    ))
                    macro_count += 1

                if chosen_opt_idx is not None:
                    state = sim.send({
                        "cmd": "action",
                        "action": "choose_option",
                        "args": {"option_index": chosen_opt_idx},
                    })
                else:
                    state = sim.send({"cmd": "action", "action": "leave_room"})
                continue

            # ── 6. SHOP ─────────────────────────────────────────────────────
            if decision == "shop":
                if shop_blocked_floor != cur_floor:
                    shop_blocked_floor = cur_floor
                    shop_blocked_indices = set()
                    shop_step_count_floor = 0
                shop_step_count_floor += 1
                if shop_step_count_floor > 12:
                    state = sim.send({"cmd": "action", "action": "leave_room"})
                    continue

                adapted_shop, idx_map = adapt_shop_state(
                    state, hydrator, character, ascension, seed, build_id, blocked_indices=shop_blocked_indices
                )
                shop_box: Dict[str, Any] = {"action": None, "payload": None}

                def _shop_api_post(payload: Dict[str, Any]) -> Dict[str, Any]:
                    shop_box["action"] = payload.get("action")
                    shop_box["payload"] = payload
                    return {"status": "ok"}

                route_shop_engine.handle_shop(adapted_shop, api_post_fn=_shop_api_post, yield_for_agent=False)
                s_act = shop_box["action"]
                s_pay = shop_box["payload"] or {}
                if s_act == "shop_purchase":
                    u_idx = int(s_pay.get("index", -1))
                    if u_idx in idx_map:
                        kind, sub_idx = idx_map[u_idx]
                        gold_before_buy = int((state.get("player") or {}).get("gold") or 0)
                        if kind == "buy_card":
                            resp = sim.send({"cmd": "action", "action": "buy_card", "args": {"card_index": sub_idx}})
                        elif kind == "buy_relic":
                            resp = sim.send({"cmd": "action", "action": "buy_relic", "args": {"relic_index": sub_idx}})
                        elif kind == "buy_potion":
                            resp = sim.send({"cmd": "action", "action": "buy_potion", "args": {"potion_index": sub_idx}})
                        else:
                            resp = sim.send({"cmd": "action", "action": "remove_card"})

                        if resp.get("type") == "error":
                            shop_blocked_indices.add(u_idx)
                        else:
                            # If potion purchase silently failed (gold unchanged and still in shop), block that index
                            if (
                                resp.get("decision") == "shop"
                                and int((resp.get("player") or {}).get("gold") or 0) == gold_before_buy
                            ):
                                shop_blocked_indices.add(u_idx)
                            state = resp
                        continue
                elif s_act == "use_potion":
                    resp = sim.send({"cmd": "action", "action": "use_potion", "args": {"potion_index": int(s_pay.get("slot", 0))}})
                    if resp.get("type") != "error":
                        state = resp
                        continue
                elif s_act == "discard_potion":
                    resp = sim.send({"cmd": "action", "action": "discard_potion", "args": {"potion_index": int(s_pay.get("slot", 0))}})
                    if resp.get("type") != "error":
                        state = resp
                        continue

                state = sim.send({"cmd": "action", "action": "leave_room"})
                continue

            # ── 7. EVENT CHOICE ─────────────────────────────────────────────
            if decision == "event_choice":
                adapted_ev = adapt_event_state(state, hydrator, character, ascension, seed, build_id)
                opts = adapted_ev["event"]["options"]
                unlocked = [o for o in opts if not o.get("is_locked")]
                if not unlocked:
                    state = sim.send({"cmd": "action", "action": "leave_room"})
                    continue

                ev_key = (cur_act, cur_floor, adapted_ev["event"]["event_id"])
                ev_hits = event_step_counts.get(ev_key, 0) + 1
                event_step_counts[ev_key] = ev_hits

                chosen_ev_idx: Optional[int] = None
                if ev_hits >= 6:
                    # Break multi-step event loops (e.g. Slippery Bridge Hold On) by choosing last unlocked option
                    chosen_ev_idx = int(unlocked[-1]["index"])
                elif len(unlocked) > 1 and explore_rate > 0.0 and rng.random() < (explore_rate * 0.35):
                    chosen_ev_idx = int(rng.choice(unlocked)["index"])
                else:
                    ev_box: Dict[str, Any] = {"index": None}

                    def _ev_api_post(payload: Dict[str, Any]) -> Dict[str, Any]:
                        if payload.get("action") == "choose_event_option":
                            ev_box["index"] = int(payload.get("index", 0))
                        return {"status": "ok"}

                    event_engine.handle_event(adapted_ev, api_post_fn=_ev_api_post, yield_for_agent=False)
                    chosen_ev_idx = ev_box["index"] if ev_box["index"] is not None else int(unlocked[0]["index"])

                ev_resp = sim.send({
                    "cmd": "action",
                    "action": "choose_option",
                    "args": {"option_index": chosen_ev_idx},
                })
                if ev_resp.get("type") == "error" and "NullReferenceException" in str(ev_resp.get("message") or ""):
                    # Headless Godot UI-overlay event (e.g. Crystal Sphere minigame / Act 3 Trial):
                    # cleanly exit the broken UI room back to the map instead of aborting the run.
                    state = sim.send({"cmd": "action", "action": "leave_room"})
                else:
                    state = ev_resp
                continue

            # ── 8. CARD SELECT ──────────────────────────────────────────────
            if decision == "card_select":
                sel_act, sel_indices = choose_card_select_indices(
                    state,
                    hydrator,
                    character=character,
                    last_played_card_id=last_played_card_id,
                    last_hand_ids=last_hand_ids,
                    last_combat_adapted_state=last_combat_adapted,
                )
                if sel_act == "select_cards" and sel_indices:
                    if active_combat is not None and active_combat.get("audit_tracker") is not None and last_played_card_id.upper().removeprefix("CARD.") in _DISCARD_TRIGGER_CARDS:
                        _cand_cards = state.get("cards") or []
                        _sel_set = {int(i) for i in sel_indices}
                        _unselected = [c for c in _cand_cards if int(c.get("index", -1)) not in _sel_set]
                        for _si in sel_indices:
                            _sel = next((c for c in _cand_cards if int(c.get("index", -1)) == int(_si)), None)
                            if _sel is not None:
                                active_combat["audit_tracker"].record_discard_choice(_sel, _unselected, round_num=last_combat_round)
                    state = sim.send({
                        "cmd": "action",
                        "action": "select_cards",
                        "args": {"indices": ",".join(str(i) for i in sel_indices)},
                    })
                else:
                    state = sim.send({"cmd": "action", "action": "skip_select"})
                continue

            # ── 9. BUNDLE SELECT ────────────────────────────────────────────
            if decision == "bundle_select":
                bundles_raw = state.get("bundles") or []
                if not bundles_raw:
                    state = sim.send({"cmd": "action", "action": "proceed"})
                    continue
                adapted_bd = {
                    "state_type": "bundle_select",
                    "player": adapt_player(state, hydrator, character_override=character, in_combat=False),
                    "bundle_select": {
                        "bundles": [
                            {
                                "index": int(b.get("index", i)),
                                "cards": [hydrator.hydrate_card(c, in_combat=False) for c in (b.get("cards") or [])],
                            }
                            for i, b in enumerate(bundles_raw)
                        ]
                    },
                }
                bd_box: Dict[str, int] = {"idx": 0}

                def _bd_api_post(payload: Dict[str, Any]) -> Dict[str, Any]:
                    if payload.get("action") == "select_bundle":
                        bd_box["idx"] = int(payload.get("index", 0))
                    return {"status": "ok"}

                event_engine.handle_bundle_select(adapted_bd, api_post_fn=_bd_api_post, yield_for_agent=False)
                state = sim.send({
                    "cmd": "action",
                    "action": "select_bundle",
                    "args": {"bundle_index": bd_box["idx"]},
                })
                continue

            # ── 10. UNKNOWN / FALLBACK ──────────────────────────────────────
            state = sim.send({"cmd": "action", "action": "proceed"})

        return {
            "seed": seed,
            "completed": False,
            "victory": False,
            "error": "max_steps_exceeded",
            "steps": step,
            "combats": combat_count,
            "elapsed_sec": round(time.monotonic() - t0, 3),
            "records": records,
        }

    except Exception as exc:
        return {
            "seed": seed,
            "completed": False,
            "victory": False,
            "error": f"{type(exc).__name__}: {exc}",
            "steps": step,
            "combats": combat_count,
            "elapsed_sec": round(time.monotonic() - t0, 3),
            "records": records,
        }
    finally:
        global _WORKER_SIM_RUNS
        if keep_sim and sim is not None and sim is _WORKER_SIM and sim.proc.poll() is None:
            _WORKER_SIM_RUNS += 1
        elif sim is not None:
            if sim is _WORKER_SIM:
                _close_worker_sim()
            else:
                sim.close()


# ─────────────────────────────────────────────────────────────────────────────
# Parallel Batch Driver & CLI
# ─────────────────────────────────────────────────────────────────────────────

def write_records_atomic(records: List[Dict[str, Any]], output_path: str) -> int:
    if not records:
        return 0
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    with open(output_path, "a", encoding="utf-8") as fp:
        for rec in records:
            fp.write(json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n")
    return len(records)


def _build_policy_tag(explore_rate: float, risk_gate: bool, combat_value: bool, synergy_head: bool, explicit_tag: str = "", draft_ranker: bool = False) -> str:
    if explicit_tag and explicit_tag.strip():
        return explicit_tag.strip()
    rg_suffix = ("_rg" if risk_gate else "") + ("_cv" if combat_value else "") + ("_syn" if synergy_head else "") + ("_dr" if draft_ranker else "")
    return (
        f"headless_heuristic{rg_suffix}_exp{int(round(explore_rate * 100)):02d}"
        if explore_rate > 0
        else f"headless_heuristic{rg_suffix}"
    )


def build_batch_jobs(
    batch_specs: List[Dict[str, Any]],
    args: argparse.Namespace,
    dll_path: str,
    dotnet_bin: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Expands a list of task specs into `(task_states, interleaved_jobs)` so a single
    persistent worker pool can execute multiple characters/suites with one cold boot
    and balanced round-robin tail drain.
    """
    task_states: List[Dict[str, Any]] = []
    per_task_jobs: List[List[Dict[str, Any]]] = []
    for t_idx, spec in enumerate(batch_specs):
        char = str(spec["character"])
        asc = int(spec.get("ascension", args.ascension))
        runs = int(spec.get("runs", args.runs))
        start_idx = int(spec.get("start_index", args.start_index))
        seed_prefix = str(spec["seed_prefix"])
        explore_rate = float(spec.get("explore_rate", args.explore_rate))
        build_id = str(spec.get("build_id", args.build_id))
        risk_gate = bool(spec.get("risk_gate", args.risk_gate))
        combat_value = bool(spec.get("combat_value", args.combat_value))
        synergy_head = bool(spec.get("synergy_head", args.synergy_head))
        draft_ranker_on = bool(spec.get("draft_ranker", getattr(args, "draft_ranker", False)))
        draft_ranker_sched = str(spec.get("draft_ranker_schedule") or getattr(args, "draft_ranker_schedule", "") or "")
        no_telemetry = bool(spec.get("no_telemetry", args.no_telemetry))
        no_macro = bool(spec.get("no_macro", args.no_macro))
        record_turns = bool(spec.get("record_turns", args.record_turns))
        audit_anomalies = bool(spec.get("audit_anomalies", getattr(args, "audit_anomalies", False) or bool(getattr(args, "audit_json", ""))))
        policy_tag = _build_policy_tag(explore_rate, risk_gate, combat_value, synergy_head, str(spec.get("policy_tag") or args.policy_tag or ""), draft_ranker=draft_ranker_on)
        output_path = str(spec.get("output_jsonl") or "") or (
            telemetry_logger._resolve_telemetry_path(build_id, policy_tag, telemetry_dir=args.telemetry_dir)
            if not no_telemetry
            else ""
        )
        summary_json = str(spec.get("summary_json") or "")
        name = str(spec.get("name") or f"{char}_a{asc}")

        t_state = {
            "task_idx": t_idx,
            "name": name,
            "character": char,
            "ascension": asc,
            "runs_requested": runs,
            "policy_tag": policy_tag,
            "no_telemetry": no_telemetry,
            "output_path": output_path,
            "summary_json": summary_json,
            "results": [],
            "total_combats": 0,
            "total_macros": 0,
            "wins": 0,
            "completed": 0,
            "errors": 0,
        }
        task_states.append(t_state)

        jobs_i: List[Dict[str, Any]] = []
        for i in range(start_idx, start_idx + runs):
            jobs_i.append({
                "_task_idx": t_idx,
                "seed": f"{seed_prefix}_{i:04d}",
                "character": char,
                "ascension": asc,
                "explore_rate": explore_rate,
                "policy_tag": policy_tag,
                "build_id": build_id,
                "dll_path": dll_path,
                "dotnet_bin": dotnet_bin,
                "catalog_path": str(spec.get("catalog") or args.catalog),
                "timeout_sec": float(spec.get("timeout", args.timeout)),
                "recycle_every": max(1, int(spec.get("recycle_every", args.recycle_every))),
                "record_macro": not no_macro,
                "record_turns": record_turns,
                "audit_anomalies": audit_anomalies,
                "risk_gate": risk_gate,
                "combat_value": combat_value,
                "synergy_head": synergy_head,
                "draft_ranker": draft_ranker_on,
                "draft_ranker_schedule": draft_ranker_sched,
            })
        per_task_jobs.append(jobs_i)

    # Interleave jobs round-robin across tasks so slower chars don't bunch at the tail.
    interleaved: List[Dict[str, Any]] = []
    max_len = max((len(lst) for lst in per_task_jobs), default=0)
    for k in range(max_len):
        for lst in per_task_jobs:
            if k < len(lst):
                interleaved.append(lst[k])
    return task_states, interleaved


def _finalize_task_summary(t_state: Dict[str, Any], wall_sec: float) -> Dict[str, Any]:
    results = t_state["results"]
    completed = t_state["completed"]
    runs_req = t_state["runs_requested"]
    wins = t_state["wins"]
    floors = [int(r.get("floor") or 0) for r in results if r.get("completed")]
    avg_floor = round(sum(floors) / max(1, len(floors)), 2) if floors else 0.0
    max_floor = max(floors) if floors else 0
    summary = {
        "character": t_state["character"],
        "ascension": t_state["ascension"],
        "runs_requested": runs_req,
        "completed": completed,
        "errors": t_state["errors"],
        "wins": wins,
        "win_rate": round(wins / max(1, completed), 4),
        "avg_floor": avg_floor,
        "max_floor": max_floor,
        "total_combat_outcomes": t_state["total_combats"],
        "total_macro_decisions": t_state["total_macros"],
        "wall_sec": round(wall_sec, 2),
        "sec_per_run_wall": round(wall_sec / max(1, runs_req), 3),
        "policy_tag": t_state["policy_tag"],
        "output_jsonl": None if t_state["no_telemetry"] else t_state["output_path"],
        "runs": sorted(results, key=lambda r: r["seed"]),
    }
    if t_state["summary_json"]:
        os.makedirs(os.path.dirname(os.path.abspath(t_state["summary_json"])), exist_ok=True)
        with open(t_state["summary_json"], "w", encoding="utf-8") as fp:
            json.dump(summary, fp, indent=2, ensure_ascii=False)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run local parallel headless STS2 self-play sampling using sts2_auto engines."
    )
    parser.add_argument("--character", default="Silent", choices=["Ironclad", "Silent", "Defect", "Regent", "Necrobinder", "Fool"])
    parser.add_argument("--ascension", type=int, default=10)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--start-index", type=int, default=0)
    parser.add_argument("--seed-prefix", default="silent_a10_p3")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--explore-rate", type=float, default=0.35, help="OOC exploration probability (0.0 = pure heuristic)")
    parser.add_argument("--policy-tag", default="", help="Override telemetry policy_tag (default auto-derived)")
    parser.add_argument("--build-id", default="v0.115.0")
    parser.add_argument("--catalog", default=DEFAULT_CATALOG_PATH)
    parser.add_argument("--dll", default="", help="Explicit path to Sts2Headless.dll")
    parser.add_argument("--dotnet", default="", help="Explicit path to dotnet binary (supports runtime-only .NET 9 hosts)")
    parser.add_argument("--telemetry-dir", default=telemetry_logger.DEFAULT_TELEMETRY_DIR)
    parser.add_argument("--output-jsonl", default="", help="Explicit output JSONL file path")
    parser.add_argument("--no-telemetry", action="store_true", help="Do not write JSONL telemetry")
    parser.add_argument("--no-macro", action="store_true", help="Only emit combat_outcome records")
    parser.add_argument("--record-turns", action="store_true", help="Also emit per-turn combat_turn_snapshot records for V_theta training")
    parser.add_argument("--audit-anomalies", action="store_true", help="Print opt-in combat anomaly/invariant audit counts")
    parser.add_argument("--audit-json", default="", help="Optional path to save full anomaly audit findings JSON")
    parser.add_argument("--timeout", type=float, default=25.0)
    parser.add_argument(
        "--recycle-every",
        type=int,
        default=50,
        help="Reuse one persistent Sts2Headless worker process for N consecutive runs (1 = cold boot every run)",
    )
    parser.add_argument("--risk-gate", action="store_true", help="Enable Track-2 Quantile Risk Gate in OOC cruise")
    parser.add_argument("--combat-value", action="store_true", help="Enable Refine 1B Beam Search Leaf Value Model V_theta(s)")
    parser.add_argument("--synergy-head", action="store_true", help="Enable Refine 4 Set-Attention Synergy & Upside Head")
    parser.add_argument("--draft-ranker", action="store_true", help="Enable R13 Spire Codex Human-Prior Draft Ranker")
    parser.add_argument(
        "--draft-ranker-schedule",
        default="1:0-8=0,1:9-99=3,2:0-99=8,3:0-99=8",
        help="Act:floor_lo-floor_hi=alpha schedule for --draft-ranker",
    )
    parser.add_argument("--summary-json", default="", help="Optional path to save run summary JSON")
    parser.add_argument(
        "--batch-json",
        default="",
        help="Optional JSON file listing multiple character/suite task dicts to run in one persistent worker pool",
    )
    args = parser.parse_args()

    dll_path = resolve_headless_dll(args.dll or None)
    dotnet_bin = find_dotnet(args.dotnet or None)

    if args.batch_json:
        with open(args.batch_json, "r", encoding="utf-8") as fp:
            raw_batch = json.load(fp)
        batch_specs = raw_batch.get("tasks") if isinstance(raw_batch, dict) else raw_batch
        if not isinstance(batch_specs, list) or not batch_specs:
            raise ValueError("--batch-json must contain a non-empty list of task dicts")
        task_states, jobs = build_batch_jobs(batch_specs, args, dll_path, dotnet_bin)
        print(
            f"[headless_sampler] batch tasks={len(task_states)} total_runs={len(jobs)} "
            f"workers={args.workers} recycle_every={max(1, int(args.recycle_every))}"
        )
        print(f"[headless_sampler] dll={dll_path}")
    else:
        single_spec = {
            "name": f"{args.character}_a{args.ascension}",
            "character": args.character,
            "ascension": args.ascension,
            "runs": args.runs,
            "start_index": args.start_index,
            "seed_prefix": args.seed_prefix,
            "explore_rate": args.explore_rate,
            "policy_tag": args.policy_tag,
            "build_id": args.build_id,
            "output_jsonl": args.output_jsonl,
            "no_telemetry": args.no_telemetry,
            "no_macro": args.no_macro,
            "record_turns": args.record_turns,
            "audit_anomalies": args.audit_anomalies,
            "risk_gate": args.risk_gate,
            "combat_value": args.combat_value,
            "synergy_head": args.synergy_head,
            "draft_ranker": args.draft_ranker,
            "draft_ranker_schedule": args.draft_ranker_schedule,
            "summary_json": args.summary_json,
        }
        task_states, jobs = build_batch_jobs([single_spec], args, dll_path, dotnet_bin)
        t0_info = task_states[0]
        print(
            f"[headless_sampler] character={args.character} A{args.ascension} runs={args.runs} "
            f"workers={args.workers} explore={args.explore_rate:.2f} policy_tag={t0_info['policy_tag']}"
        )
        print(f"[headless_sampler] dll={dll_path}")
        if not args.no_telemetry:
            print(f"[headless_sampler] output={t0_info['output_path']}")

    if not jobs:
        for t_state in task_states:
            _finalize_task_summary(t_state, 0.0)
        return 0

    t_wall = time.monotonic()

    def _record_result(t_idx: int, res: Dict[str, Any], done_cnt: int) -> None:
        t_state = task_states[t_idx]
        recs = res.pop("records", [])
        if not t_state["no_telemetry"] and t_state["output_path"]:
            write_records_atomic(recs, t_state["output_path"])
        t_state["results"].append(res)
        t_state["total_combats"] += int(res.get("combats") or 0)
        t_state["total_macros"] += int(res.get("macros") or 0)
        if res.get("completed"):
            t_state["completed"] += 1
        else:
            t_state["errors"] += 1
        if res.get("victory"):
            t_state["wins"] += 1
        status = "WIN" if res.get("victory") else ("LOSS" if res.get("completed") else f"ERR({res.get('error')})")
        print(
            f"  [{done_cnt:3d}/{len(jobs)}] {res['seed']}: {status} | "
            f"A{res.get('act', '?')} F{res.get('floor', '?')} | "
            f"combats={res.get('combats', 0)} steps={res.get('steps', 0)} ({res.get('elapsed_sec', 0):.1f}s)",
            flush=True,
        )

    max_workers = max(1, min(args.workers, len(jobs)))
    if max_workers == 1:
        try:
            for done_cnt, job in enumerate(jobs, 1):
                t_idx = int(job["_task_idx"])
                res = run_single_episode(job)
                _record_result(t_idx, res, done_cnt)
        finally:
            _close_worker_sim()
    else:
        with concurrent.futures.ProcessPoolExecutor(max_workers=max_workers) as pool:
            fut_map = {pool.submit(run_single_episode, job): int(job["_task_idx"]) for job in jobs}
            done_cnt = 0
            for fut in concurrent.futures.as_completed(fut_map):
                done_cnt += 1
                t_idx = fut_map[fut]
                _record_result(t_idx, fut.result(), done_cnt)

    wall_sec = round(time.monotonic() - t_wall, 2)
    total_completed = sum(t["completed"] for t in task_states)
    total_req = sum(t["runs_requested"] for t in task_states)
    total_errors = sum(t["errors"] for t in task_states)
    total_wins = sum(t["wins"] for t in task_states)
    total_combats = sum(t["total_combats"] for t in task_states)
    total_macros = sum(t["total_macros"] for t in task_states)
    all_floors = [int(r.get("floor") or 0) for t in task_states for r in t["results"] if r.get("completed")]
    avg_floor = round(sum(all_floors) / max(1, len(all_floors)), 2) if all_floors else 0.0
    max_floor = max(all_floors) if all_floors else 0

    for t_state in task_states:
        share_wall = wall_sec * (t_state["runs_requested"] / max(1, total_req))
        s_obj = _finalize_task_summary(t_state, share_wall)
        if len(task_states) > 1:
            print(
                f"  [TASK] {t_state['name']} ({t_state['character']} A{t_state['ascension']}): "
                f"completed={s_obj['completed']}/{s_obj['runs_requested']} errors={s_obj['errors']} "
                f"avg_floor={s_obj['avg_floor']} max_floor={s_obj['max_floor']}"
            )

    print("=" * 72)
    print(
        f"[SUMMARY] completed={total_completed}/{total_req} errors={total_errors} wins={total_wins} "
        f"({(total_wins / max(1, total_completed))*100:.1f}%) avg_floor={avg_floor} max_floor={max_floor} "
        f"combats={total_combats} macros={total_macros} wall={wall_sec}s ({wall_sec / max(1, total_req):.3f}s/run)"
    )
    if args.audit_anomalies or args.audit_json:
        all_findings = [f for t in task_states for r in t["results"] for f in r.get("audit_findings", [])]
        summary_aud = summarize_findings(all_findings)
        if args.audit_anomalies:
            print(f"[ANOMALY AUDIT] {summary_aud}")
            for sample in format_samples_by_code(all_findings, per_code=3):
                print(f"  - {sample}")
        if args.audit_json:
            os.makedirs(os.path.dirname(os.path.abspath(args.audit_json)), exist_ok=True)
            with open(args.audit_json, "w", encoding="utf-8") as fp:
                json.dump({"summary": summary_aud, "findings": all_findings}, fp, ensure_ascii=False, indent=2)

    return 0 if total_completed == total_req else 1


if __name__ == "__main__":
    sys.exit(main())

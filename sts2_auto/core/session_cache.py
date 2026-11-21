"""
Dual-Track Temporary Session Cache for STS2 AI Player.

Features:
1. Bound to current run seed (sync_seed clears all entries on seed change).
2. Dual-track caching:
   - Static entries (context_sensitive=False): keyed by (card_id, text_hash).
   - Context-sensitive entries (context_sensitive=True): keyed by (card_id, text_hash, state_bucket).
3. Discrete combat state bucketing: (hp_tier, threat_tier, energy_bucket, draw_bucket, discard_bucket, debuff_flags).
"""

import hashlib
import json
import os
import re
from typing import Any, Dict, List, Optional

try:
    from ..config import PROJECT_DIR
except ImportError:
    PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DEFAULT_SESSION_CACHE_PATH = os.path.join(PROJECT_DIR, ".session_cache.json")


def _parse_intent_damage(val: Any) -> int:
    """
    Parses STS2 enemy intent damage strings into total incoming integer damage.
    Supports flat integers/strings ("12") and multi-hit labels ("6x5", "8X3", "4×2").
    """
    if isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)):
        return max(0, int(val))
    s = str(val or "").strip()
    if not s:
        return 0
    m = re.match(r"^(\d+)\s*[xX×]\s*(\d+)\b", s)
    if m:
        return int(m.group(1)) * int(m.group(2))
    m_num = re.match(r"^(\d+)\b", s)
    if m_num:
        return int(m_num.group(1))
    return 0


def compute_combat_state_bucket(
    player: Optional[Dict[str, Any]],
    alive_enemies: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """
    Discretizes continuous combat telemetry into a stable state bucket:
    (hp_tier, incoming_threat_tier, energy_bucket, draw_pile_bucket, discard_pile_bucket, enemy_debuff_flags)
    """
    player = player or {}
    alive_enemies = alive_enemies or []

    # 1. HP Tier
    raw_hp = player.get("hp")
    hp = int(raw_hp) if raw_hp is not None else 0
    raw_max_hp = player.get("max_hp")
    max_hp = max(1, int(raw_max_hp) if raw_max_hp is not None else 80)
    hp_pct = hp / max_hp
    if hp_pct <= 0.30:
        hp_tier = "HP_CRITICAL"
    elif hp_pct <= 0.65:
        hp_tier = "HP_MID"
    else:
        hp_tier = "HP_HIGH"

    # 2. Threat Tier (incoming damage sum)
    incoming_threat = 0
    for enemy in alive_enemies:
        dmg = _parse_intent_damage(enemy.get("damage") or enemy.get("intent_damage") or 0)
        if dmg > 0:
            incoming_threat += dmg
        else:
            for it in (enemy.get("intents") or []):
                if not isinstance(it, dict):
                    continue
                itype = str(it.get("type") or "")
                itype_low = itype.lower()
                is_attack_type = (
                    "attack" in itype_low
                    or "blow" in itype_low
                    or (
                        itype_low not in ("buff", "debuff", "defend", "block", "sleep", "stun", "escape", "heal", "unknown")
                        and itype_low not in ("statuscard", "status", "summon", "hidden", "carddebuff")
                        and bool(it.get("label"))
                    )
                )
                if is_attack_type:
                    incoming_threat += _parse_intent_damage(it.get("label"))

    if incoming_threat == 0:
        threat_tier = "THREAT_SAFE"
    elif incoming_threat <= 10:
        threat_tier = "THREAT_LOW"
    elif incoming_threat <= 25:
        threat_tier = "THREAT_MID"
    else:
        threat_tier = "THREAT_FATAL"

    # 3. Energy Bucket
    raw_energy = player.get("energy")
    energy = int(raw_energy) if raw_energy is not None else 3
    if energy <= 1:
        energy_bucket = "E_LOW"
    elif energy <= 3:
        energy_bucket = "E_MID"
    else:
        energy_bucket = "E_HIGH"

    # 4. Draw Pile Bucket
    draw_pile = player.get("draw_pile") or []
    draw_cnt = len(draw_pile)
    if draw_cnt <= 3:
        draw_bucket = "DRAW_LOW"
    elif draw_cnt <= 8:
        draw_bucket = "DRAW_MID"
    else:
        draw_bucket = "DRAW_HIGH"

    # 5. Discard Pile Bucket
    discard_pile = player.get("discard_pile") or []
    discard_cnt = len(discard_pile)
    if discard_cnt <= 3:
        discard_bucket = "DISC_LOW"
    elif discard_cnt <= 8:
        discard_bucket = "DISC_MID"
    else:
        discard_bucket = "DISC_HIGH"

    # 6. Enemy Debuff Flags
    debuff_set = set()
    for enemy in alive_enemies:
        all_statuses = (
            list(enemy.get("status") or [])
            + list(enemy.get("statuses") or [])
            + list(enemy.get("powers") or [])
        )
        for s in all_statuses:
            sid = str((s.get("id") or s.get("name") or "") if isinstance(s, dict) else s).upper()
            for kw in ("VULN", "WEAK", "POISON", "DOOM"):
                if kw in sid:
                    debuff_set.add(kw)
    debuff_flags = ",".join(sorted(debuff_set)) if debuff_set else "NO_DEBUFF"

    return f"({hp_tier},{threat_tier},{energy_bucket},{draw_bucket},{discard_bucket},{debuff_flags})"


class SessionCache:
    """
    Session cache managing combat scalar overrides and temporary calculations.
    """

    def __init__(self, cache_path: Optional[str] = None, seed: str = ""):
        self.cache_path = cache_path or os.environ.get("STS2_SESSION_CACHE_PATH") or DEFAULT_SESSION_CACHE_PATH
        self._dir_ensured = False
        self.run_seed: str = str(seed or "").strip()
        self.static_scalars: Dict[str, Dict[str, Any]] = {}
        self.context_scalars: Dict[str, Dict[str, Any]] = {}
        self.transient_combat_decisions: Dict[str, Any] = {}
        self.last_yield: Optional[Dict[str, Any]] = None
        self.run_state: Dict[str, Any] = {}
        self._dirty: bool = False
        self._last_saved_payload_str: Optional[str] = None
        self._load()

    def _hash_text(self, text: str) -> str:
        s = str(text or "").strip()
        return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]

    def _load(self) -> None:
        if not os.path.exists(self.cache_path):
            return
        try:
            with open(self.cache_path, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            loaded_seed = str(data.get("run_seed", "")).strip()
            if self.run_seed and loaded_seed and loaded_seed != self.run_seed:
                # Seed mismatch on init: clear
                self.static_scalars = {}
                self.context_scalars = {}
                self.transient_combat_decisions = {}
                self.last_yield = None
                self.run_state = {}
                self._save()
                return
            if not self.run_seed:
                self.run_seed = loaded_seed
            self.static_scalars = data.get("static_scalars", {})
            self.context_scalars = data.get("context_scalars", {})
            self.transient_combat_decisions = data.get("transient_combat_decisions", {}) or {}
            self.last_yield = data.get("last_yield")
            self.run_state = data.get("run_state", {}) or {}
        except Exception:
            self.static_scalars = {}
            self.context_scalars = {}
            self.transient_combat_decisions = {}
            self.last_yield = None
            self.run_state = {}

    def _save(self) -> None:
        if not self._dirty and os.path.exists(self.cache_path):
            return
        try:
            payload = {
                "run_seed": self.run_seed,
                "static_scalars": self.static_scalars,
                "context_scalars": self.context_scalars,
                "transient_combat_decisions": self.transient_combat_decisions,
                "last_yield": self.last_yield,
                "run_state": self.run_state,
            }
            payload_str = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
            if payload_str == self._last_saved_payload_str and os.path.exists(self.cache_path):
                self._dirty = False
                return
            if not self._dir_ensured:
                cache_dir = os.path.dirname(os.path.abspath(self.cache_path))
                if not os.path.exists(cache_dir):
                    os.makedirs(cache_dir, exist_ok=True)
                self._dir_ensured = True
            tmp_path = f"{self.cache_path}.tmp.{os.getpid()}"
            with open(tmp_path, "w", encoding="utf-8") as fp:
                fp.write(payload_str)
            os.replace(tmp_path, self.cache_path)
            self._dirty = False
            self._last_saved_payload_str = payload_str
        except Exception:
            pass

    def sync_seed(self, current_seed: str) -> None:
        """
        If current_seed is non-empty and differs from cached run_seed,
        instantly flushes all cached scalar entries and resets to current_seed.
        """
        seed_str = str(current_seed or "").strip()
        if not seed_str:
            return
        if self.run_seed != seed_str:
            had_old_seed = bool(self.run_seed)
            self.run_seed = seed_str
            self._dirty = True
            if had_old_seed:
                self.static_scalars.clear()
                self.context_scalars.clear()
                self.transient_combat_decisions.clear()
                self.last_yield = None
                self.run_state.clear()
            self._save()

    def save_run_state(self, snapshot: Dict[str, Any], save: bool = True) -> None:
        """Persists lightweight cross-process run_history snapshot bound to run_seed."""
        snap_dict = dict(snapshot or {})
        if self.run_state == snap_dict:
            return
        self.run_state = snap_dict
        self._dirty = True
        if save:
            self._save()

    def load_run_state(self) -> Dict[str, Any]:
        """Returns persisted run_state dictionary (empty dict if none)."""
        return dict(self.run_state or {})

    def clear_run_state(self, clear_seed: bool = False) -> None:
        """Clears persisted run_state snapshot and transient decisions (and combat scalars on clear_seed)."""
        if (
            not self.run_state
            and not self.transient_combat_decisions
            and self.last_yield is None
            and (not clear_seed or (not self.run_seed and not self.static_scalars and not self.context_scalars))
        ):
            return
        self.run_state.clear()
        self.transient_combat_decisions.clear()
        self.last_yield = None
        if clear_seed:
            self.run_seed = ""
            self.static_scalars.clear()
            self.context_scalars.clear()
        self._dirty = True
        self._save()

    def set_last_yield(self, yield_payload: Optional[Dict[str, Any]]) -> None:
        """Persists the most recent YIELD_FOR_AGENT metadata for CLI inject resolution."""
        if self.last_yield == yield_payload:
            if self._dirty:
                self._save()
            return
        self.last_yield = yield_payload
        self._dirty = True
        self._save()

    def get_last_yield(self) -> Optional[Dict[str, Any]]:
        """Returns the last persisted yield envelope, if any."""
        return self.last_yield

    def clear_last_yield(self) -> None:
        """Clears the persisted last yield metadata."""
        if self.last_yield is not None:
            self.last_yield = None
            self._dirty = True
            self._save()

    def clear_combat_potion_decisions(
        self,
        keep_active: bool = False,
        clear_all_combat_transient: bool = False,
        preserve_run_yields: bool = False,
        clear_ooc: bool = False,
    ) -> int:
        """
        Clears stale in-combat transient decisions (especially `potion::{round}::{bucket}` holds)
        so previous-floor decisions cannot bleed across encounters.
        When `clear_all_combat_transient=True` and `preserve_run_yields=False`, also purges
        cross-act (`act_transition::`) and end-of-run (`loss_recap::`) transient markers.
        When `clear_ooc=True`, purges out-of-combat bindings and transient screen decisions.
        """
        prefixes = ["potion::"]
        if clear_all_combat_transient:
            prefixes.extend([
                "combat_card_reward::",
                "combat_generated_card_choice::",
                "combat_card_select::",
                "combat_hand_select::",
                "combat_turn_plan::",
                "combat_turn_plan_meta::",
            ])
            if not preserve_run_yields:
                prefixes.extend([
                    "act_transition::",
                    "loss_recap::",
                ])
        if clear_ooc:
            prefixes.extend([
                "ooc_binding::",
                "ooc_state::",
                "shop::",
                "fake_merchant::",
                "rest_site::",
                "card_reward::",
                "event::",
                "map::",
                "card_select::",
                "treasure::",
                "rewards::",
                "bundle_select::",
                "relic_select::",
                "menu::",
                "out_of_combat::",
                "shop_degraded::",
            ])
        removed = 0
        for k in list(self.transient_combat_decisions.keys()):
            if keep_active and k == "potion::active":
                continue
            if any(k.startswith(p) for p in prefixes):
                self.transient_combat_decisions.pop(k, None)
                removed += 1
        if removed:
            self._dirty = True
            self._save()
        return removed

    def get_stats(self) -> Dict[str, Any]:
        """Returns read-only telemetry summary of cached entries and active seed."""
        return {
            "cache_path": self.cache_path,
            "run_seed": self.run_seed,
            "static_scalar_count": len(self.static_scalars),
            "context_scalar_count": len(self.context_scalars),
            "transient_decision_keys": sorted(self.transient_combat_decisions.keys()),
            "has_pending_yield": bool(self.last_yield),
        }

    def set_combat_decision(self, decision_type: str, key: str, value: Any, save: bool = True) -> None:
        """Stores a transient in-combat yield decision (potion hold/use or popup pick)."""
        dtype = str(decision_type or "").strip().lower()
        dkey = str(key or "default").strip()
        full_k = f"{dtype}::{dkey}"
        if self.transient_combat_decisions.get(full_k) == value:
            return
        self.transient_combat_decisions[full_k] = value
        self._dirty = True
        if save:
            self._save()

    def get_combat_decision(self, decision_type: str, key: str) -> Optional[Any]:
        """Reads a transient in-combat decision without removing it."""
        dtype = str(decision_type or "").strip().lower()
        dkey = str(key or "default").strip()
        return self.transient_combat_decisions.get(f"{dtype}::{dkey}")

    def consume_combat_decision(self, decision_type: str, key: str, save: bool = True) -> Optional[Any]:
        """Pops and consumes a transient in-combat decision cleanly."""
        dtype = str(decision_type or "").strip().lower()
        dkey = str(key or "default").strip()
        full_k = f"{dtype}::{dkey}"
        if full_k in self.transient_combat_decisions:
            val = self.transient_combat_decisions.pop(full_k)
            self._dirty = True
            if save:
                self._save()
            return val
        return None

    def get_combat_scalar(
        self,
        card_id: str,
        residual_text: str,
        state_bucket: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Fetches cached combat scalar.
        - context_sensitive == False: matches by (card_id, text_hash).
        - context_sensitive == True: matches by (card_id, text_hash, state_bucket).
          If state_bucket changes or is missing, returns None.
        """
        cid = str(card_id or "").upper().strip()
        thash = self._hash_text(residual_text)

        # 1. Check static scalars
        static_key = f"{cid}::{thash}"
        if static_key in self.static_scalars:
            entry = self.static_scalars[static_key]
            return entry.get("scalars")

        # 2. Check context-sensitive scalars
        if state_bucket is not None:
            ctx_key = f"{cid}::{thash}::{state_bucket}"
            if ctx_key in self.context_scalars:
                entry = self.context_scalars[ctx_key]
                return entry.get("scalars")

        return None

    def set_combat_scalar(
        self,
        card_id: str,
        residual_text: str,
        scalar_val: Dict[str, Any],
        context_sensitive: bool = False,
        state_bucket: Optional[str] = None,
    ) -> None:
        """
        Stores combat scalar override.
        """
        cid = str(card_id or "").upper().strip()
        thash = self._hash_text(residual_text)

        static_key = f"{cid}::{thash}"
        if not context_sensitive:
            entry = {
                "card_id": cid,
                "text_hash": thash,
                "scalars": scalar_val,
                "context_sensitive": False,
            }
            if self.static_scalars.get(static_key) == entry:
                return
            to_remove = [k for k in self.context_scalars if k.startswith(f"{static_key}::")]
            for k in to_remove:
                self.context_scalars.pop(k, None)
            self.static_scalars[static_key] = entry
        else:
            popped_static = self.static_scalars.pop(static_key, None)
            b_key = str(state_bucket or "DEFAULT")
            ctx_key = f"{cid}::{thash}::{b_key}"
            entry = {
                "card_id": cid,
                "text_hash": thash,
                "state_bucket": b_key,
                "scalars": scalar_val,
                "context_sensitive": True,
            }
            if self.context_scalars.get(ctx_key) == entry:
                if popped_static is not None:
                    self._dirty = True
                    self._save()
                return
            self.context_scalars[ctx_key] = entry
        self._dirty = True
        self._save()

    def compute_combat_state_bucket(
        self,
        player: Optional[Dict[str, Any]],
        alive_enemies: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        return compute_combat_state_bucket(player, alive_enemies)

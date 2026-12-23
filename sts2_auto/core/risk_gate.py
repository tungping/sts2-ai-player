"""
Pure-Python Zero-Dependency Quantile Risk Gate (Phase 5).

Loads an offline-trained LightGBM flat-array JSON tree bundle
(`sts2_auto/data/risk_gate_<build_id>_<char>.json`) and performs sub-millisecond
P50 / P90 (Split-Conformal calibrated) combat HP-loss & lethal-probability
forecasts using only the Python standard library.

Design guarantees:
- Zero third-party runtime dependencies (`numpy`, `lightgbm`, `torch` NOT required).
- Strict integrity checks on `feature_schema_hash`, `character`, and `build_id`;
  graceful soft fallback (`available=False`) when weights are absent or stale.
- Counterfactual evaluation over the current act's public `upcoming_pool_profile`
  (read-only, zero RNG peek), supporting the decoupled "play for future" protocol:
  hard P90 safety-floor veto first, upside/style ranking only among safe options.
"""

from __future__ import annotations

import copy
import json
import math
import os
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..config import PROJECT_DIR
from . import feature_encoder as fe

DATA_DIR = os.path.join(PROJECT_DIR, "sts2_auto", "data")

# Default configurable safety floor (minimum post-P90 remaining HP)
DEFAULT_SAFETY_FLOOR_HP = 10
DEFAULT_LETHAL_PROB_VETO = 0.22

_BUNDLE_CACHE: Dict[str, Optional["RiskGateModel"]] = {}


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        z = math.exp(-min(x, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -60.0))
    return z / (1.0 + z)


class CompiledTreeEnsemble:
    """Fast stdlib evaluator for a LightGBM flat-array JSON tree ensemble."""

    __slots__ = ("objective", "init_score", "trees")

    def __init__(self, model_dict: Dict[str, Any]):
        self.objective: str = str(model_dict.get("objective") or "quantile")
        self.init_score: float = float(model_dict.get("init_score") or 0.0)
        compiled: List[Tuple[List[int], List[float], List[int], List[int], List[float]]] = []
        for tr in (model_dict.get("trees") or []):
            compiled.append((
                [int(x) for x in tr["f"]],
                [float(x) for x in tr["t"]],
                [int(x) for x in tr["l"]],
                [int(x) for x in tr["r"]],
                [float(x) for x in tr["v"]],
            ))
        self.trees = compiled

    def predict(self, vec: Sequence[float]) -> float:
        total = self.init_score
        for f, t, l, r, v in self.trees:
            node = 0
            while f[node] >= 0:
                node = l[node] if vec[f[node]] <= t[node] else r[node]
            total += v[node]
        if self.objective == "binary":
            return _sigmoid(total)
        return total


class RiskGateModel:
    """Loaded, schema-verified quantile damage-loss & lethal probability risk gate."""

    def __init__(
        self,
        bundle: Dict[str, Any],
        mech_table: Optional[Dict[str, Any]] = None,
        source_path: str = "",
    ):
        self.source_path = source_path
        self.bundle_version = str(bundle.get("bundle_version") or "1.0.0")
        self.build_id = str(bundle.get("build_id") or "")
        self.character = str(bundle.get("character") or "").upper()
        self.feature_schema_hash = str(bundle.get("feature_schema_hash") or "")
        self.feature_names = list(bundle.get("feature_names") or fe.FEATURE_NAMES)
        self.calibration = dict(bundle.get("calibration") or {})
        self.global_p90_offset = float(self.calibration.get("conformal_p90_offset_all") or 0.0)
        raw_room_offs = self.calibration.get("conformal_p90_offset_by_room") or {}
        self.room_p90_offsets: Dict[str, float] = {
            str(k).lower(): float(v) for k, v in raw_room_offs.items()
        }

        models = bundle.get("models") or {}
        self.p50_model = CompiledTreeEnsemble(models["p50_hp_loss"])
        self.p90_model = CompiledTreeEnsemble(models["p90_hp_loss"])
        self.lethal_model = CompiledTreeEnsemble(models["lethal_prob"]) if "lethal_prob" in models else None
        self.mech_table = mech_table

    @classmethod
    def from_file(
        cls,
        bundle_path: str,
        *,
        expected_build_id: Optional[str] = None,
        expected_character: Optional[str] = None,
        mech_table_path: Optional[str] = None,
        allow_build_drift: bool = False,
    ) -> Optional["RiskGateModel"]:
        """
        Loads & verifies a JSON risk-gate bundle. Returns `None` (soft fallback)
        if file is missing, malformed, schema hash mismatches, or build_id drifted.
        """
        if not bundle_path or not os.path.isfile(bundle_path):
            return None
        try:
            with open(bundle_path, "r", encoding="utf-8") as fp:
                bundle = json.load(fp)
        except Exception:
            return None

        if not isinstance(bundle, dict) or "models" not in bundle:
            return None
        if str(bundle.get("feature_schema_hash") or "") != fe.compute_feature_schema_hash():
            return None
        if expected_character:
            bchar = str(bundle.get("character") or "").upper()
            if bchar and bchar != str(expected_character).upper():
                return None
        if expected_build_id and not allow_build_drift:
            bbid = str(bundle.get("build_id") or "")
            if bbid and bbid != str(expected_build_id):
                return None

        models = bundle.get("models") or {}
        if "p50_hp_loss" not in models or "p90_hp_loss" not in models:
            return None

        mech_table = None
        if mech_table_path and os.path.isfile(mech_table_path):
            mech_table = fe.load_mechanism_table(mech_table_path)
        else:
            bchar_l = str(bundle.get("character") or "silent").lower()
            bbid = str(bundle.get("build_id") or "v0.115.0")
            auto_mech = os.path.join(DATA_DIR, f"mechanisms_{bbid}_{bchar_l}.json")
            if os.path.isfile(auto_mech):
                mech_table = fe.load_mechanism_table(auto_mech)

        return cls(bundle, mech_table=mech_table, source_path=bundle_path)

    def predict_combat_risk(
        self,
        *,
        deck: List[Dict[str, Any]],
        relics: Optional[List[Any]] = None,
        potions: Optional[List[Any]] = None,
        hp: int = 70,
        max_hp: int = 70,
        gold: int = 0,
        act: int = 1,
        floor: int = 1,
        ascension: int = 10,
        max_potion_slots: int = 3,
        room_type: str = "monster",
        encounter_profile: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, float]:
        """Predicts calibrated P50 HP loss, P90 HP loss, worst-case remaining HP, and lethal probability."""
        fdict = fe.encode_state_features(
            deck=deck,
            relics=relics,
            potions=potions,
            hp=hp,
            max_hp=max_hp,
            gold=gold,
            act=act,
            floor=floor,
            ascension=ascension,
            max_potion_slots=max_potion_slots,
            room_type=room_type,
            encounter_profile=encounter_profile,
            mech_table=self.mech_table,
        )
        vec = fe.feature_dict_to_vector(fdict)

        p50 = max(0.0, self.p50_model.predict(vec))
        p90_raw = max(0.0, self.p90_model.predict(vec))
        rtype_key = str(room_type or "monster").lower()
        if "elite" in rtype_key:
            rtype_key = "elite"
        elif "boss" in rtype_key:
            rtype_key = "boss"
        else:
            rtype_key = "monster"

        offset = self.room_p90_offsets.get(rtype_key, self.global_p90_offset)
        p90_cal = max(p50, p90_raw + offset)
        p90_cal = min(float(max(1, hp)), p90_cal)
        p50 = min(float(max(1, hp)), p50)

        lethal_p = self.lethal_model.predict(vec) if self.lethal_model is not None else (
            1.0 if p90_cal >= hp else 0.0
        )
        rem_hp_p50 = max(0.0, float(hp) - p50)
        rem_hp_p90 = max(0.0, float(hp) - p90_cal)

        return {
            "p50_hp_loss": round(p50, 2),
            "p90_hp_loss": round(p90_cal, 2),
            "p90_hp_loss_raw": round(p90_raw, 2),
            "rem_hp_p50": round(rem_hp_p50, 2),
            "rem_hp_p90": round(rem_hp_p90, 2),
            "lethal_prob": round(float(lethal_p), 4),
        }

    def evaluate_upcoming_pool(
        self,
        *,
        deck: List[Dict[str, Any]],
        relics: Optional[List[Any]] = None,
        potions: Optional[List[Any]] = None,
        hp: int = 70,
        max_hp: int = 70,
        gold: int = 0,
        act: int = 1,
        floor: int = 1,
        ascension: int = 10,
        max_potion_slots: int = 3,
        upcoming_pool_profile: Optional[Dict[str, Any]] = None,
        safety_floor_hp: int = DEFAULT_SAFETY_FLOOR_HP,
        lethal_prob_veto: float = DEFAULT_LETHAL_PROB_VETO,
    ) -> Dict[str, Any]:
        """
        Evaluates expected (P50) and tail worst-case (P90) damage loss across the
        current act's upcoming monster, elite, and boss targets (read-only public pool).
        """
        pool = upcoming_pool_profile or {}
        eval_targets: List[Tuple[str, float, Dict[str, Any]]] = []

        # Build weighted evaluation targets across monster / elite / boss pools
        elite_pool = pool.get("elite_pool") or pool.get("remaining_elites") or []
        boss_pool = pool.get("boss_pool") or ([pool["act_boss"]] if pool.get("act_boss") else [])
        monster_pool = pool.get("normal_pool") or pool.get("monster_pool") or []

        def _to_prof(item: Any, rtype: str) -> Dict[str, Any]:
            if isinstance(item, dict):
                return item
            return {"encounter_id": str(item or ""), "room_type": rtype}

        if monster_pool:
            w = 0.40 / float(len(monster_pool[:4]))
            for it in monster_pool[:4]:
                eval_targets.append(("monster", w, _to_prof(it, "monster")))
        else:
            eval_targets.append(("monster", 0.40, {"encounter_id": "", "room_type": "monster"}))

        if elite_pool:
            w = 0.35 / float(len(elite_pool[:3]))
            for it in elite_pool[:3]:
                eval_targets.append(("elite", w, _to_prof(it, "elite")))
        else:
            eval_targets.append(("elite", 0.35, {"encounter_id": "", "room_type": "elite"}))

        if boss_pool:
            w = 0.25 / float(len(boss_pool[:2]))
            for it in boss_pool[:2]:
                eval_targets.append(("boss", w, _to_prof(it, "boss")))
        else:
            eval_targets.append(("boss", 0.25, {"encounter_id": "", "room_type": "boss"}))

        weighted_p50 = 0.0
        weighted_p90 = 0.0
        total_w = 0.0
        worst_p90_loss = 0.0
        worst_rem_hp_p90 = float(hp)
        max_lethal_prob = 0.0
        worst_target = ""

        by_room: Dict[str, Dict[str, float]] = {}
        for rtype, weight, prof in eval_targets:
            pred = self.predict_combat_risk(
                deck=deck,
                relics=relics,
                potions=potions,
                hp=hp,
                max_hp=max_hp,
                gold=gold,
                act=act,
                floor=floor,
                ascension=ascension,
                max_potion_slots=max_potion_slots,
                room_type=rtype,
                encounter_profile=prof,
            )
            weighted_p50 += weight * pred["p50_hp_loss"]
            weighted_p90 += weight * pred["p90_hp_loss"]
            total_w += weight

            if pred["p90_hp_loss"] >= worst_p90_loss:
                worst_p90_loss = pred["p90_hp_loss"]
                worst_rem_hp_p90 = pred["rem_hp_p90"]
                worst_target = str(prof.get("encounter_id") or rtype)
            if pred["lethal_prob"] > max_lethal_prob:
                max_lethal_prob = pred["lethal_prob"]

            if rtype not in by_room or pred["p90_hp_loss"] > by_room[rtype]["p90_hp_loss"]:
                by_room[rtype] = pred

        if total_w > 0.0:
            weighted_p50 /= total_w
            weighted_p90 /= total_w

        veto = (worst_rem_hp_p90 < float(safety_floor_hp)) or (max_lethal_prob >= float(lethal_prob_veto))
        veto_reasons: List[str] = []
        if worst_rem_hp_p90 < float(safety_floor_hp):
            veto_reasons.append(f"p90_rem_hp={worst_rem_hp_p90:.1f} < floor({safety_floor_hp}) vs {worst_target}")
        if max_lethal_prob >= float(lethal_prob_veto):
            veto_reasons.append(f"lethal_prob={max_lethal_prob:.2f} >= {lethal_prob_veto:.2f}")

        return {
            "weighted_p50_loss": round(weighted_p50, 2),
            "weighted_p90_loss": round(weighted_p90, 2),
            "worst_p90_loss": round(worst_p90_loss, 2),
            "worst_rem_hp_p90": round(worst_rem_hp_p90, 2),
            "worst_target": worst_target,
            "max_lethal_prob": round(max_lethal_prob, 4),
            "veto": bool(veto),
            "veto_reason": "; ".join(veto_reasons) if veto_reasons else None,
            "by_room": by_room,
        }

    def evaluate_card_candidates(
        self,
        *,
        base_deck: List[Dict[str, Any]],
        candidate_cards: List[Dict[str, Any]],
        relics: Optional[List[Any]] = None,
        potions: Optional[List[Any]] = None,
        hp: int = 70,
        max_hp: int = 70,
        gold: int = 0,
        act: int = 1,
        floor: int = 1,
        ascension: int = 10,
        upcoming_pool_profile: Optional[Dict[str, Any]] = None,
        safety_floor_hp: int = DEFAULT_SAFETY_FLOOR_HP,
        lethal_prob_veto: float = DEFAULT_LETHAL_PROB_VETO,
    ) -> Dict[str, Any]:
        """
        Counterfactual risk evaluation for card-reward candidates + SKIP.
        Returns baseline (SKIP) risk and per-candidate `delta_p50_loss`,
        `delta_p90_loss` (negative = risk reduction!), and `veto` flag.
        """
        skip_eval = self.evaluate_upcoming_pool(
            deck=base_deck,
            relics=relics,
            potions=potions,
            hp=hp,
            max_hp=max_hp,
            gold=gold,
            act=act,
            floor=floor,
            ascension=ascension,
            upcoming_pool_profile=upcoming_pool_profile,
            safety_floor_hp=safety_floor_hp,
            lethal_prob_veto=lethal_prob_veto,
        )

        candidates_out: List[Dict[str, Any]] = []
        for c in candidate_cards:
            hyp_deck = list(base_deck) + [copy.deepcopy(c)]
            c_eval = self.evaluate_upcoming_pool(
                deck=hyp_deck,
                relics=relics,
                potions=potions,
                hp=hp,
                max_hp=max_hp,
                gold=gold,
                act=act,
                floor=floor,
                ascension=ascension,
                upcoming_pool_profile=upcoming_pool_profile,
                safety_floor_hp=safety_floor_hp,
                lethal_prob_veto=lethal_prob_veto,
            )
            candidates_out.append({
                "id": str(c.get("id") or c.get("name") or ""),
                "name": str(c.get("name") or c.get("id") or ""),
                "weighted_p50_loss": c_eval["weighted_p50_loss"],
                "weighted_p90_loss": c_eval["weighted_p90_loss"],
                "delta_p50_loss": round(c_eval["weighted_p50_loss"] - skip_eval["weighted_p50_loss"], 2),
                "delta_p90_loss": round(c_eval["weighted_p90_loss"] - skip_eval["weighted_p90_loss"], 2),
                "worst_rem_hp_p90": c_eval["worst_rem_hp_p90"],
                "max_lethal_prob": c_eval["max_lethal_prob"],
                "veto": c_eval["veto"],
                "veto_reason": c_eval["veto_reason"],
            })

        return {
            "available": True,
            "build_id": self.build_id,
            "character": self.character,
            "safety_floor_hp": int(safety_floor_hp),
            "skip": skip_eval,
            "candidates": candidates_out,
        }


def load_risk_gate(
    character: str,
    build_id: str = "v0.115.0",
    *,
    bundle_path: Optional[str] = None,
    use_cache: bool = True,
) -> Optional[RiskGateModel]:
    """Resolves and caches the verified risk-gate model for `(character, build_id)`."""
    char_u = str(character or "").upper().strip()
    bid = str(build_id or "v0.115.0").strip()
    path = bundle_path or os.path.join(DATA_DIR, f"risk_gate_{bid}_{char_u.lower()}.json")
    cache_key = f"{path}::{bid}::{char_u}"
    if use_cache and cache_key in _BUNDLE_CACHE:
        return _BUNDLE_CACHE[cache_key]
    model = RiskGateModel.from_file(
        path,
        expected_build_id=bid,
        expected_character=char_u,
    )
    if use_cache:
        _BUNDLE_CACHE[cache_key] = model
    return model


def clear_risk_gate_cache() -> None:
    _BUNDLE_CACHE.clear()

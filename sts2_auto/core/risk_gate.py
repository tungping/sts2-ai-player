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


def is_risk_gate_cruise_enabled() -> bool:
    """
    Returns True when Track 2 (autonomous local cruise Risk Gate integration) is active.
    Controlled by `STS2_RISK_GATE_ENABLED=1|0` env var (highest priority, used by
    paired A/B benchmarks) or `strategy_params.json` macro param `risk_gate_enabled`.
    """
    env_v = os.environ.get("STS2_RISK_GATE_ENABLED")
    if env_v is not None and env_v.strip() != "":
        return env_v.strip().lower() in ("1", "true", "yes", "on")
    try:
        from .. import adaptive
        if adaptive.is_test_isolation_active(adaptive.STRATEGY_PARAMS_PATH):
            return False
        return bool(adaptive.get_macro_param("risk_gate_enabled", False))
    except Exception:
        return False


def get_safety_floor_hp() -> int:
    try:
        from ..adaptive import get_macro_param
        return max(1, int(get_macro_param("risk_gate_safety_floor_hp", DEFAULT_SAFETY_FLOOR_HP)))
    except Exception:
        return DEFAULT_SAFETY_FLOOR_HP


def get_lethal_prob_veto() -> float:
    try:
        from ..adaptive import get_macro_param
        return float(get_macro_param("risk_gate_lethal_veto", DEFAULT_LETHAL_PROB_VETO))
    except Exception:
        return DEFAULT_LETHAL_PROB_VETO


def evaluate_map_room_risks(
    model: RiskGateModel,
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
    upcoming_pool_profile: Optional[Dict[str, Any]] = None,
    safety_floor_hp: Optional[int] = None,
    lethal_prob_veto: Optional[float] = None,
) -> Dict[str, Dict[str, Any]]:
    """Computes current-deck P50/P90/lethal risk across monster, elite, and boss rooms."""
    sf = DEFAULT_SAFETY_FLOOR_HP if safety_floor_hp is None else int(safety_floor_hp)
    lv = DEFAULT_LETHAL_PROB_VETO if lethal_prob_veto is None else float(lethal_prob_veto)
    pool = upcoming_pool_profile or {}
    out: Dict[str, Dict[str, Any]] = {}
    for rtype, pool_key in (("monster", "normal_pool"), ("elite", "elite_pool"), ("boss", "boss_pool")):
        entries = pool.get(pool_key) or []
        if rtype == "boss" and not entries and pool.get("act_boss"):
            entries = [pool["act_boss"]]
        if entries:
            preds = []
            for it in entries[:3]:
                ep = it if isinstance(it, dict) else {"encounter_id": str(it), "room_type": rtype}
                preds.append(model.predict_combat_risk(
                    deck=deck, relics=relics, potions=potions,
                    hp=hp, max_hp=max_hp, gold=gold, act=act, floor=floor,
                    ascension=ascension, room_type=rtype, encounter_profile=ep,
                ))
            p50 = sum(p["p50_hp_loss"] for p in preds) / len(preds)
            p90 = max(p["p90_hp_loss"] for p in preds)
            rem90 = min(p["rem_hp_p90"] for p in preds)
            let_p = max(p["lethal_prob"] for p in preds)
        else:
            p = model.predict_combat_risk(
                deck=deck, relics=relics, potions=potions,
                hp=hp, max_hp=max_hp, gold=gold, act=act, floor=floor,
                ascension=ascension, room_type=rtype, encounter_profile={"room_type": rtype},
            )
            p50, p90, rem90, let_p = p["p50_hp_loss"], p["p90_hp_loss"], p["rem_hp_p90"], p["lethal_prob"]
        veto = (rem90 < sf) or (let_p >= lv)
        out[rtype] = {
            "p50_hp_loss": round(p50, 2),
            "p90_hp_loss": round(p90, 2),
            "rem_hp_p90": round(rem90, 2),
            "lethal_prob": round(let_p, 4),
            "veto": bool(veto),
        }
    return out


def evaluate_rest_vs_smith(
    model: RiskGateModel,
    *,
    deck: List[Dict[str, Any]],
    relics: Optional[List[Any]] = None,
    potions: Optional[List[Any]] = None,
    hp: int = 50,
    max_hp: int = 70,
    gold: int = 0,
    act: int = 1,
    floor: int = 1,
    ascension: int = 10,
    heal_amount: Optional[int] = None,
    upgrade_card_index: Optional[int] = None,
    target_room_type: str = "elite",
    encounter_profile: Optional[Dict[str, Any]] = None,
    safety_floor_hp: Optional[int] = None,
    lethal_prob_veto: Optional[float] = None,
) -> Dict[str, Any]:
    """Counterfactual comparison of REST (+heal HP) vs SMITH (upgrading one card) at a campfire."""
    sf = DEFAULT_SAFETY_FLOOR_HP if safety_floor_hp is None else int(safety_floor_hp)
    lv = DEFAULT_LETHAL_PROB_VETO if lethal_prob_veto is None else float(lethal_prob_veto)
    heal_amt = int(heal_amount) if heal_amount is not None else max(1, int(max_hp * 0.30))
    hp_rest = min(max(1, int(max_hp)), int(hp) + max(0, heal_amt))

    smith_deck = [copy.deepcopy(c) for c in (deck or [])]
    upgraded_name = None
    if upgrade_card_index is not None and 0 <= upgrade_card_index < len(smith_deck):
        smith_deck[upgrade_card_index]["is_upgraded"] = True
        smith_deck[upgrade_card_index]["upgraded"] = True
        upgraded_name = str(smith_deck[upgrade_card_index].get("name") or smith_deck[upgrade_card_index].get("id") or "")
    else:
        for c in smith_deck:
            if not (c.get("is_upgraded") or c.get("upgraded")):
                cid = str(c.get("id") or "").upper()
                if not cid.startswith("STRIKE_") and not cid.startswith("DEFEND_"):
                    c["is_upgraded"] = True
                    c["upgraded"] = True
                    upgraded_name = str(c.get("name") or cid)
                    break

    rest_pred = model.predict_combat_risk(
        deck=deck, relics=relics, potions=potions,
        hp=hp_rest, max_hp=max_hp, gold=gold, act=act, floor=floor,
        ascension=ascension, room_type=target_room_type, encounter_profile=encounter_profile,
    )
    smith_pred = model.predict_combat_risk(
        deck=smith_deck, relics=relics, potions=potions,
        hp=hp, max_hp=max_hp, gold=gold, act=act, floor=floor,
        ascension=ascension, room_type=target_room_type, encounter_profile=encounter_profile,
    )
    smith_veto = (smith_pred["rem_hp_p90"] < sf) or (smith_pred["lethal_prob"] >= lv)
    rest_veto = (rest_pred["rem_hp_p90"] < sf) or (rest_pred["lethal_prob"] >= lv)
    lethal_reduction = round(smith_pred["lethal_prob"] - rest_pred["lethal_prob"], 4)
    rem90_gain = round(rest_pred["rem_hp_p90"] - smith_pred["rem_hp_p90"], 2)

    recommend_rest = bool(
        hp < max_hp - 2
        and smith_veto
        and (lethal_reduction >= 0.05 or rem90_gain >= 6.0 or (not rest_veto))
    )
    return {
        "target_room_type": target_room_type,
        "hp_now": int(hp),
        "hp_after_rest": int(hp_rest),
        "smith_sample_card": upgraded_name,
        "rest": {**rest_pred, "veto": rest_veto},
        "smith": {**smith_pred, "veto": smith_veto},
        "rest_lethal_reduction": lethal_reduction,
        "rest_rem90_gain": rem90_gain,
        "recommend_rest": recommend_rest,
    }


def score_card_reward_risk_adjustment(
    model: RiskGateModel,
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
    safety_floor_hp: Optional[int] = None,
    lethal_prob_veto: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Computes Track-2 score adjustments for card-reward candidates from counterfactual
    P50/P90/lethal deltas relative to SKIP.
    """
    sf = get_safety_floor_hp() if safety_floor_hp is None else int(safety_floor_hp)
    lv = get_lethal_prob_veto() if lethal_prob_veto is None else float(lethal_prob_veto)
    cf = model.evaluate_card_candidates(
        base_deck=base_deck,
        candidate_cards=candidate_cards,
        relics=relics,
        potions=potions,
        hp=hp,
        max_hp=max_hp,
        gold=gold,
        act=act,
        floor=floor,
        ascension=ascension,
        upcoming_pool_profile=upcoming_pool_profile,
        safety_floor_hp=sf,
        lethal_prob_veto=lv,
    )
    skip_let = float(cf["skip"].get("max_lethal_prob") or 0.0)
    deck_len = len(base_deck or [])
    adjustments: Dict[int, Dict[str, Any]] = {}
    for pos, (card, cand) in enumerate(zip(candidate_cards, cf["candidates"])):
        c_idx = int(card.get("index", pos))
        dp50 = float(cand["delta_p50_loss"])
        dp90 = float(cand["delta_p90_loss"])
        dlet = float(cand["max_lethal_prob"]) - skip_let
        # Deadband small single-tree split jitter (+/- 0.4 HP, +/- 0.015 lethal)
        eff_dp50 = dp50 if abs(dp50) >= 0.4 else 0.0
        eff_dp90 = dp90 if abs(dp90) >= 0.4 else 0.0
        eff_dlet = dlet if abs(dlet) >= 0.015 else 0.0
        # Negative delta = risk reduction -> positive score bonus
        bonus = (-3.0 * eff_dp50) + (-2.5 * eff_dp90) + (-25.0 * eff_dlet)
        # Bloat/greed veto penalty when deck is already sizable and candidate worsens tail risk
        if deck_len >= 16 and dp90 > 1.0 and dlet > 0.025 and skip_let >= 0.12:
            bonus -= 10.0
        bonus = max(-15.0, min(18.0, bonus))
        adjustments[c_idx] = {
            "bonus": round(bonus, 2),
            "delta_p50_loss": dp50,
            "delta_p90_loss": dp90,
            "delta_lethal_prob": round(dlet, 4),
            "veto": bool(cand["veto"]),
        }
    return {
        "skip": cf["skip"],
        "candidates": cf["candidates"],
        "adjustments": adjustments,
    }


def build_risk_gate_advisory(
    state: Dict[str, Any],
    *,
    run_history_ref: Optional[Dict[str, Any]] = None,
    upcoming_pool_profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Track 1 entry point for `context_compiler.safe_advisory(state)`.
    Returns compact quantile damage forecasts and counterfactual candidate vetoes
    for the external Coach/OOC agent, with clean soft fallback if unavailable.
    """
    if not isinstance(state, dict):
        return {"available": False}
    rh = run_history_ref if isinstance(run_history_ref, dict) else {}
    run_info = state.get("run") or {}
    player = state.get("player") or {}
    character = str(player.get("character") or rh.get("character") or "").upper().strip()
    build_id = str(run_info.get("build_id") or rh.get("game_version") or "v0.115.0").strip()
    if not character:
        return {"available": False}

    model = load_risk_gate(character, build_id=build_id)
    if model is None:
        return {"available": False, "reason": f"no_verified_model_for_{character}_{build_id}"}

    from ..state import get_current_deck
    deck = get_current_deck(state)
    if not deck:
        return {"available": False, "reason": "empty_deck"}

    relics = player.get("relics") or []
    potions = player.get("potions") or []
    hp = int(player.get("hp") or 50)
    max_hp = max(1, int(player.get("max_hp") or 70))
    gold = int(player.get("gold") or 0)
    act = int(run_info.get("act") or rh.get("act") or 1)
    floor = int(run_info.get("floor") or rh.get("floor") or 1)
    raw_asc = run_info.get("ascension") if run_info.get("ascension") is not None else rh.get("ascension")
    ascension = int(raw_asc) if raw_asc is not None else 10
    sf = get_safety_floor_hp()
    lv = get_lethal_prob_veto()

    pool = upcoming_pool_profile
    if pool is None:
        try:
            from . import monster_engine
            pool = monster_engine.resolve_upcoming_pool_profile(state, rh)
        except Exception:
            pool = None

    room_risks = evaluate_map_room_risks(
        model,
        deck=deck, relics=relics, potions=potions,
        hp=hp, max_hp=max_hp, gold=gold, act=act, floor=floor,
        ascension=ascension, upcoming_pool_profile=pool,
        safety_floor_hp=sf, lethal_prob_veto=lv,
    )

    advisory: Dict[str, Any] = {
        "available": True,
        "model": f"{model.build_id}_{model.character.lower()}_lgbm_cqr",
        "safety_floor_hp": sf,
        "lethal_prob_veto": lv,
        "room_risks": room_risks,
        "warnings": [],
    }
    if room_risks["elite"]["veto"]:
        advisory["warnings"].append(
            f"[RiskGate] Elite VETO: P50={room_risks['elite']['p50_hp_loss']:.1f}, "
            f"P90={room_risks['elite']['p90_hp_loss']:.1f} (rem_hp_p90={room_risks['elite']['rem_hp_p90']:.1f}, "
            f"lethal={room_risks['elite']['lethal_prob']:.0%})"
        )
    if room_risks["boss"]["veto"] and (floor >= 12 or act >= 2):
        advisory["warnings"].append(
            f"[RiskGate] Boss ALERT: P50={room_risks['boss']['p50_hp_loss']:.1f}, "
            f"P90={room_risks['boss']['p90_hp_loss']:.1f} (rem_hp_p90={room_risks['boss']['rem_hp_p90']:.1f}, "
            f"lethal={room_risks['boss']['lethal_prob']:.0%})"
        )

    stype = str(state.get("state_type") or "").lower()
    if stype == "card_reward" and isinstance(state.get("card_reward"), dict):
        cards = [c for c in (state["card_reward"].get("cards") or []) if isinstance(c, dict)]
        if cards:
            cf = model.evaluate_card_candidates(
                base_deck=deck, candidate_cards=cards,
                relics=relics, potions=potions, hp=hp, max_hp=max_hp,
                gold=gold, act=act, floor=floor, ascension=ascension,
                upcoming_pool_profile=pool, safety_floor_hp=sf, lethal_prob_veto=lv,
            )
            safe_pool = []
            if not cf["skip"]["veto"]:
                safe_pool.append("SKIP")
            for cand in cf["candidates"]:
                if not cand["veto"]:
                    safe_pool.append(cand["id"])
            best_min_risk = min(
                [{"id": "SKIP", "weighted_p90_loss": cf["skip"]["weighted_p90_loss"]}] + cf["candidates"],
                key=lambda x: x["weighted_p90_loss"],
            )["id"]
            advisory["card_reward_counterfactual"] = {
                "skip": {
                    "weighted_p50_loss": cf["skip"]["weighted_p50_loss"],
                    "weighted_p90_loss": cf["skip"]["weighted_p90_loss"],
                    "worst_rem_hp_p90": cf["skip"]["worst_rem_hp_p90"],
                    "max_lethal_prob": cf["skip"]["max_lethal_prob"],
                    "veto": cf["skip"]["veto"],
                },
                "candidates": cf["candidates"],
                "play_for_future_safe_pool": safe_pool,
                "crisis_mode": len(safe_pool) == 0,
                "min_p90_risk_option": best_min_risk,
            }
    elif stype == "rest_site":
        boss_ahead = bool(rh.get("next_node_is_boss")) or (floor % 17 in (0, 15, 16))
        tgt_rt = "boss" if boss_ahead else "elite"
        advisory["rest_vs_smith"] = evaluate_rest_vs_smith(
            model,
            deck=deck, relics=relics, potions=potions,
            hp=hp, max_hp=max_hp, gold=gold, act=act, floor=floor,
            ascension=ascension, target_room_type=tgt_rt,
            safety_floor_hp=sf, lethal_prob_veto=lv,
        )
    elif stype == "shop" and isinstance(state.get("shop"), dict):
        items = state["shop"].get("items") or state["shop"].get("entries") or []
        aff_cards = [
            {
                "id": it.get("card_id") or it.get("id") or "",
                "name": it.get("card_name") or it.get("name") or "",
                "type": it.get("card_type") or "Skill",
                "cost": it.get("card_cost", 1),
                "description": it.get("card_description") or it.get("description") or "",
            }
            for it in items
            if isinstance(it, dict)
            and str(it.get("category") or it.get("type") or "").lower() == "card"
            and bool(it.get("is_stocked", True))
            and (bool(it.get("can_afford")) if "can_afford" in it else gold >= int(it.get("price") or it.get("cost") or 999))
        ][:5]
        if aff_cards:
            cf = model.evaluate_card_candidates(
                base_deck=deck, candidate_cards=aff_cards,
                relics=relics, potions=potions, hp=hp, max_hp=max_hp,
                gold=gold, act=act, floor=floor, ascension=ascension,
                upcoming_pool_profile=pool, safety_floor_hp=sf, lethal_prob_veto=lv,
            )
            advisory["shop_card_counterfactual"] = cf["candidates"]

    return advisory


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


class BlendedTreeEnsemble:
    """Weighted average wrapper over two compiled tree ensembles (zero runtime deps)."""

    __slots__ = ("primary", "secondary", "weight", "objective")

    def __init__(self, primary: CompiledTreeEnsemble, secondary: CompiledTreeEnsemble, weight: float):
        self.primary = primary
        self.secondary = secondary
        self.weight = max(0.0, min(1.0, float(weight)))
        self.objective = primary.objective

    def predict(self, vec: Sequence[float]) -> float:
        w = self.weight
        return (1.0 - w) * self.primary.predict(vec) + w * self.secondary.predict(vec)


def _normalize_pool_targets(
    pool: Optional[Dict[str, Any]],
    rtype: str,
) -> List[Tuple[float, str, Dict[str, Any]]]:
    """
    Normalizes legacy (`normal_pool`/`monster_pool`, `elite_pool`/`remaining_elites`,
    `boss_pool`/`act_boss`) and live (`next_normal_candidates`, `next_elite_candidates`,
    `act_bosses`, `normal_phase`) pool schemas into `(prob_weight, eff_room_type, profile)`
    tuples preserving binary 0/1 encounter flags matching Risk Gate tree splits.
    """
    p = pool if isinstance(pool, dict) else {}
    is_weak_phase = (rtype == "monster" and str(p.get("normal_phase") or "").strip().lower() == "weak")
    eff_rtype = "weak" if is_weak_phase else rtype
    limit = 6 if rtype == "monster" else (3 if rtype == "elite" else 2)

    raw_items: List[Any] = []
    if rtype == "monster":
        raw_items = list(p.get("normal_pool") or p.get("monster_pool") or p.get("next_normal_candidates") or [])
    elif rtype == "elite":
        raw_items = list(p.get("elite_pool") or p.get("remaining_elites") or p.get("next_elite_candidates") or [])
    elif rtype == "boss":
        raw_items = list(p.get("boss_pool") or p.get("next_boss_candidates") or [])
        if not raw_items and p.get("act_boss"):
            raw_items = [p["act_boss"]]
        elif not raw_items and p.get("act_bosses"):
            raw_items = list(p["act_bosses"])

    if not raw_items:
        return [(1.0, eff_rtype, {"encounter_id": "", "room_type": eff_rtype})]

    # Sort probabilistic entries highest-first before slicing so top candidates are kept.
    if any(isinstance(it, dict) and float(it.get("prob") or 0.0) > 0.0 for it in raw_items):
        raw_items = sorted(raw_items, key=lambda it: float(it.get("prob") or 0.0) if isinstance(it, dict) else 0.0, reverse=True)
    selected = raw_items[:limit]

    profs: List[Tuple[float, str, Dict[str, Any]]] = []
    probs: List[float] = []
    for it in selected:
        if isinstance(it, dict):
            ep = dict(it)
            eid = str(ep.get("encounter_id") or ep.get("id") or "")
            if eid:
                ep["encounter_id"] = eid
            item_rt = "weak" if (is_weak_phase or eid.upper().endswith("_WEAK")) else str(ep.get("room_type") or eff_rtype)
            ep["room_type"] = item_rt
            raw_prob = float(ep.get("prob") or 0.0)
        else:
            eid = str(it or "")
            item_rt = "weak" if (is_weak_phase or eid.upper().endswith("_WEAK")) else eff_rtype
            ep = {"encounter_id": eid, "room_type": item_rt}
            raw_prob = 0.0
        probs.append(raw_prob)
        profs.append((raw_prob, item_rt, ep))

    total_p = sum(probs)
    if total_p > 0.0 and all(pr > 0.0 for pr in probs):
        return [(pr / total_p, rt, ep) for pr, rt, ep in profs]
    uw = 1.0 / float(len(profs))
    return [(uw, rt, ep) for _, rt, ep in profs]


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
        p50_m: Any = CompiledTreeEnsemble(models["p50_hp_loss"])
        p90_m: Any = CompiledTreeEnsemble(models["p90_hp_loss"])
        let_m: Any = CompiledTreeEnsemble(models["lethal_prob"]) if "lethal_prob" in models else None

        sec_models = bundle.get("secondary_models")
        blend_w = float(bundle.get("blend_weight") or 0.0)
        if isinstance(sec_models, dict) and 0.0 < blend_w < 1.0:
            if "p50_hp_loss" in sec_models:
                p50_m = BlendedTreeEnsemble(p50_m, CompiledTreeEnsemble(sec_models["p50_hp_loss"]), blend_w)
            if "p90_hp_loss" in sec_models:
                p90_m = BlendedTreeEnsemble(p90_m, CompiledTreeEnsemble(sec_models["p90_hp_loss"]), blend_w)
            if let_m is not None and "lethal_prob" in sec_models:
                let_m = BlendedTreeEnsemble(let_m, CompiledTreeEnsemble(sec_models["lethal_prob"]), blend_w)

        self.p50_model = p50_m
        self.p90_model = p90_m
        self.lethal_model = let_m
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
        eval_targets: List[Tuple[str, str, float, Dict[str, Any]]] = []

        # Build prob-weighted concrete evaluation targets across monster / elite / boss pools
        for rtype, tier_w in (("monster", 0.40), ("elite", 0.35), ("boss", 0.25)):
            for cand_w, eff_rt, prof in _normalize_pool_targets(pool, rtype):
                eval_targets.append((rtype, eff_rt, tier_w * cand_w, prof))

        weighted_p50 = 0.0
        weighted_p90 = 0.0
        total_w = 0.0
        worst_p90_loss = 0.0
        worst_rem_hp_p90 = float(hp)
        max_lethal_prob = 0.0
        worst_target = ""

        by_room: Dict[str, Dict[str, float]] = {}
        for rtype, eff_rt, weight, prof in eval_targets:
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
                room_type=eff_rt,
                encounter_profile=prof,
            )
            weighted_p50 += weight * pred["p50_hp_loss"]
            weighted_p90 += weight * pred["p90_hp_loss"]
            total_w += weight

            if pred["p90_hp_loss"] >= worst_p90_loss:
                worst_p90_loss = pred["p90_hp_loss"]
                worst_rem_hp_p90 = pred["rem_hp_p90"]
                worst_target = str(prof.get("encounter_id") or prof.get("id") or rtype)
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
            hyp_deck = list(base_deck) + [c]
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

    def evaluate_removal_candidates(
        self,
        *,
        base_deck: List[Dict[str, Any]],
        relics: Optional[List[Any]] = None,
        potions: Optional[List[Any]] = None,
        hp: int = 70,
        max_hp: int = 70,
        gold: int = 0,
        removal_price: int = 75,
        act: int = 1,
        floor: int = 1,
        ascension: int = 10,
        upcoming_pool_profile: Optional[Dict[str, Any]] = None,
        safety_floor_hp: int = DEFAULT_SAFETY_FLOOR_HP,
        lethal_prob_veto: float = DEFAULT_LETHAL_PROB_VETO,
        max_candidates: int = 8,
    ) -> Dict[str, Any]:
        """
        Counterfactual risk evaluation for removing one card from `base_deck`
        (e.g., Shop Card Removal service). Deduplicates identical card copies and
        computes `delta_p50_loss`, `delta_p90_loss`, and `delta_lethal_prob` vs baseline.
        """
        base_eval = self.evaluate_upcoming_pool(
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
        if not base_deck or len(base_deck) <= 5:
            return {
                "available": True,
                "build_id": self.build_id,
                "character": self.character,
                "safety_floor_hp": int(safety_floor_hp),
                "baseline": base_eval,
                "best_removal": None,
                "candidates": [],
            }

        # Deduplicate removable cards; prioritize Curses/Statuses and basic Starters first
        seen_keys = set()
        unique_targets: List[Tuple[int, int, Dict[str, Any]]] = []
        for idx, c in enumerate(base_deck):
            if not isinstance(c, dict):
                continue
            cid = fe._norm_id(c.get("id") or c.get("card_id"))
            cname = str(c.get("name") or cid)
            ctype = str(c.get("type") or "")
            is_upg = bool(c.get("is_upgraded") or c.get("upgraded") or "+" in cname)
            enc = c.get("enchantment")
            enc_id = fe._norm_id(enc.get("id") if isinstance(enc, dict) else enc)
            gkey = (cid, is_upg, enc_id)
            if gkey in seen_keys:
                continue
            seen_keys.add(gkey)
            # Skip unremovable cards (e.g. Eternal / Ascender's Bane / Quest / Guilty) so shop removal never targets them.
            _c_desc_l = str(c.get("description") or "").lower()
            _c_kws_l = " ".join(
                str(k.get("name") or k.get("id") or "" if isinstance(k, dict) else k).lower()
                for k in (c.get("keywords") or [])
            )
            if (
                cid in ("ASCENDERS_BANE", "GUILTY")
                or "eternal" in _c_desc_l
                or "eternal" in _c_kws_l
                or "cannot be removed" in _c_desc_l
                or ctype.strip().lower() == "quest"
            ):
                continue
            # Lower priority number evaluated first
            if fe.is_status_or_curse_id(cid, ctype):
                prio = 0
            elif fe._is_starter_strike(cid, cname) and not enc_id:
                prio = 1
            elif fe._is_starter_defend(cid, cname) and not enc_id:
                prio = 2
            elif not is_upg and not enc_id:
                prio = 3
            else:
                prio = 4
            unique_targets.append((prio, idx, c))

        unique_targets.sort(key=lambda x: (x[0], x[1]))
        gold_after = max(0, int(gold) - max(0, int(removal_price)))
        candidates_out: List[Dict[str, Any]] = []
        for _, rm_pos, card in unique_targets[: max(1, int(max_candidates))]:
            hyp_deck = [c for i, c in enumerate(base_deck) if i != rm_pos]
            c_eval = self.evaluate_upcoming_pool(
                deck=hyp_deck,
                relics=relics,
                potions=potions,
                hp=hp,
                max_hp=max_hp,
                gold=gold_after,
                act=act,
                floor=floor,
                ascension=ascension,
                upcoming_pool_profile=upcoming_pool_profile,
                safety_floor_hp=safety_floor_hp,
                lethal_prob_veto=lethal_prob_veto,
            )
            dp50 = round(c_eval["weighted_p50_loss"] - base_eval["weighted_p50_loss"], 2)
            dp90 = round(c_eval["weighted_p90_loss"] - base_eval["weighted_p90_loss"], 2)
            dlet = round(c_eval["max_lethal_prob"] - base_eval["max_lethal_prob"], 4)
            candidates_out.append({
                "id": fe._norm_id(card.get("id") or card.get("card_id")),
                "name": str(card.get("name") or card.get("id") or ""),
                "deck_index": rm_pos,
                "is_upgraded": bool(card.get("is_upgraded") or card.get("upgraded") or "+" in str(card.get("name") or "")),
                "weighted_p50_loss": c_eval["weighted_p50_loss"],
                "weighted_p90_loss": c_eval["weighted_p90_loss"],
                "delta_p50_loss": dp50,
                "delta_p90_loss": dp90,
                "delta_lethal_prob": dlet,
                "worst_rem_hp_p90": c_eval["worst_rem_hp_p90"],
                "max_lethal_prob": c_eval["max_lethal_prob"],
                "veto": c_eval["veto"],
                "veto_reason": c_eval["veto_reason"],
            })

        candidates_out.sort(key=lambda x: (x["delta_p90_loss"] + x["delta_p50_loss"], x["delta_lethal_prob"]))
        best_rm = candidates_out[0] if candidates_out else None
        return {
            "available": True,
            "build_id": self.build_id,
            "character": self.character,
            "safety_floor_hp": int(safety_floor_hp),
            "removal_price": int(removal_price),
            "baseline": base_eval,
            "best_removal": best_rm,
            "candidates": candidates_out,
        }

    def evaluate_relic_candidates(
        self,
        *,
        base_deck: List[Dict[str, Any]],
        candidate_relics: List[Dict[str, Any]],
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
        Counterfactual risk + mechanism-loop synergy evaluation for purchasable
        shop relics (`relics + candidate_relic`, deducting gold price).
        """
        base_eval = self.evaluate_upcoming_pool(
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
        base_feats = fe.encode_state_features(
            deck=base_deck,
            relics=relics,
            potions=potions,
            hp=hp,
            max_hp=max_hp,
            gold=gold,
            act=act,
            floor=floor,
            ascension=ascension,
            mech_table=self.mech_table,
        )
        relic_map = (self.mech_table.get("relics") or {}) if isinstance(self.mech_table, dict) else {}

        candidates_out: List[Dict[str, Any]] = []
        for r in candidate_relics:
            rid = fe._norm_id(r.get("relic_id") or r.get("id") or r.get("name"))
            rname = str(r.get("relic_name") or r.get("name") or rid)
            price = int(r.get("price") if r.get("price") is not None else r.get("cost", 0) or 0)
            gold_after = max(0, int(gold) - max(0, price))
            hyp_relics = list(relics or []) + [{"id": rid, "name": rname}]
            c_eval = self.evaluate_upcoming_pool(
                deck=base_deck,
                relics=hyp_relics,
                potions=potions,
                hp=hp,
                max_hp=max_hp,
                gold=gold_after,
                act=act,
                floor=floor,
                ascension=ascension,
                upcoming_pool_profile=upcoming_pool_profile,
                safety_floor_hp=safety_floor_hp,
                lethal_prob_veto=lethal_prob_veto,
            )

            # Inspect mechanism table to surface explicit deck <-> relic synergy hooks
            matched_loops: List[str] = []
            triggers: List[str] = []
            rentry = relic_map.get(rid)
            if isinstance(rentry, dict):
                for m in (rentry.get("mechanisms") or []):
                    tr = str(m.get("trigger") or "")
                    if tr and tr not in triggers:
                        triggers.append(tr)
                    if tr == "ON_EXHAUST" and base_feats.get("loop_exhaust_prod", 0.0) > 0:
                        matched_loops.append(f"exhaust({int(base_feats['loop_exhaust_prod'])})")
                    elif tr == "ON_DISCARD" and base_feats.get("loop_discard_prod", 0.0) > 0:
                        matched_loops.append(f"discard({int(base_feats['loop_discard_prod'])})")
                    elif tr == "ON_POISON_APPLY" and base_feats.get("loop_poison_prod", 0.0) > 0:
                        matched_loops.append(f"poison({int(base_feats['loop_poison_prod'])})")
                    elif tr == "ON_CARD_CREATED" and base_feats.get("loop_creation_prod", 0.0) > 0:
                        matched_loops.append(f"creation({int(base_feats['loop_creation_prod'])})")
                    elif tr in ("ON_ORB_CHANNEL", "ON_ORB_EVOKE") and base_feats.get("loop_orb_prod", 0.0) > 0:
                        matched_loops.append(f"orb({int(base_feats['loop_orb_prod'])})")
                    elif tr == "ON_STAR_CHANGE" and (base_feats.get("loop_star_prod", 0.0) + base_feats.get("loop_star_cons", 0.0)) > 0:
                        matched_loops.append("star")
                    elif tr == "ON_OSTY_CHANGE" and (base_feats.get("loop_osty_prod", 0.0) + base_feats.get("loop_osty_cons", 0.0)) > 0:
                        matched_loops.append("osty")
                    elif tr == "ON_POWER_PLAYED" and base_feats.get("power_ratio", 0.0) >= 0.08:
                        matched_loops.append("power_deck")
                    elif tr == "ON_ATTACK_PLAYED" and base_feats.get("attack_ratio", 0.0) >= 0.35:
                        matched_loops.append("attack_tempo")
                    elif tr == "ON_SKILL_PLAYED" and base_feats.get("skill_ratio", 0.0) >= 0.35:
                        matched_loops.append("skill_tempo")

            dp50 = round(c_eval["weighted_p50_loss"] - base_eval["weighted_p50_loss"], 2)
            dp90 = round(c_eval["weighted_p90_loss"] - base_eval["weighted_p90_loss"], 2)
            dlet = round(c_eval["max_lethal_prob"] - base_eval["max_lethal_prob"], 4)
            candidates_out.append({
                "id": rid,
                "name": rname,
                "price": price,
                "weighted_p50_loss": c_eval["weighted_p50_loss"],
                "weighted_p90_loss": c_eval["weighted_p90_loss"],
                "delta_p50_loss": dp50,
                "delta_p90_loss": dp90,
                "delta_lethal_prob": dlet,
                "worst_rem_hp_p90": c_eval["worst_rem_hp_p90"],
                "max_lethal_prob": c_eval["max_lethal_prob"],
                "veto": c_eval["veto"],
                "veto_reason": c_eval["veto_reason"],
                "triggers": triggers,
                "matched_synergy_loops": matched_loops,
            })

        return {
            "available": True,
            "build_id": self.build_id,
            "character": self.character,
            "safety_floor_hp": int(safety_floor_hp),
            "baseline": base_eval,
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
    for rtype in ("monster", "elite", "boss"):
        targets = _normalize_pool_targets(pool, rtype)
        preds: List[Tuple[float, Dict[str, Any]]] = []
        for cand_w, eff_rt, ep in targets:
            preds.append((cand_w, model.predict_combat_risk(
                deck=deck, relics=relics, potions=potions,
                hp=hp, max_hp=max_hp, gold=gold, act=act, floor=floor,
                ascension=ascension, room_type=eff_rt, encounter_profile=ep,
            )))
        p50 = sum(w * p["p50_hp_loss"] for w, p in preds)
        p90 = max(p["p90_hp_loss"] for _, p in preds)
        rem90 = min(p["rem_hp_p90"] for _, p in preds)
        let_p = max(p["lethal_prob"] for _, p in preds)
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
                ctype = str(c.get("type") or "").strip().lower()
                if (
                    not cid.startswith("STRIKE_")
                    and not cid.startswith("DEFEND_")
                    and ctype not in ("curse", "status", "quest")
                    and cid != "ASCENDERS_BANE"
                    and c.get("is_upgradable", True) is not False
                ):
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


def score_shop_risk_adjustments(
    model: RiskGateModel,
    *,
    base_deck: List[Dict[str, Any]],
    card_items: Optional[List[Tuple[Any, Dict[str, Any]]]] = None,
    relic_items: Optional[List[Tuple[Any, Dict[str, Any]]]] = None,
    removal_price: Optional[int] = None,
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
    Computes Track-2 score adjustments for affordable shop cards, relics, and
    card-removal service using counterfactual Risk Gate P50/P90/lethal deltas
    and relic <-> deck mechanism-loop synergy matches.
    """
    sf = get_safety_floor_hp() if safety_floor_hp is None else int(safety_floor_hp)
    lv = get_lethal_prob_veto() if lethal_prob_veto is None else float(lethal_prob_veto)

    card_adjustments: Dict[Any, Dict[str, Any]] = {}
    if card_items:
        cards_only = [c for _, c in card_items]
        cf = model.evaluate_card_candidates(
            base_deck=base_deck, candidate_cards=cards_only,
            relics=relics, potions=potions, hp=hp, max_hp=max_hp,
            gold=gold, act=act, floor=floor, ascension=ascension,
            upcoming_pool_profile=upcoming_pool_profile,
            safety_floor_hp=sf, lethal_prob_veto=lv,
        )
        skip_let = float(cf["skip"].get("max_lethal_prob") or 0.0)
        for (item_idx, _), cand in zip(card_items, cf["candidates"]):
            dp50 = float(cand["delta_p50_loss"])
            dp90 = float(cand["delta_p90_loss"])
            dlet = float(cand["max_lethal_prob"]) - skip_let
            eff_dp50 = dp50 if abs(dp50) >= 0.4 else 0.0
            eff_dp90 = dp90 if abs(dp90) >= 0.4 else 0.0
            eff_dlet = dlet if abs(dlet) >= 0.015 else 0.0
            bonus = (-2.5 * eff_dp50) + (-2.0 * eff_dp90) + (-20.0 * eff_dlet)
            bonus = max(-12.0, min(14.0, bonus))
            card_adjustments[item_idx] = {
                "bonus": round(bonus, 2),
                "delta_p50_loss": dp50,
                "delta_p90_loss": dp90,
                "delta_lethal_prob": round(dlet, 4),
                "veto": bool(cand["veto"]),
            }

    relic_adjustments: Dict[Any, Dict[str, Any]] = {}
    if relic_items:
        rels_only = [r for _, r in relic_items]
        rcf = model.evaluate_relic_candidates(
            base_deck=base_deck, candidate_relics=rels_only,
            relics=relics, potions=potions, hp=hp, max_hp=max_hp,
            gold=gold, act=act, floor=floor, ascension=ascension,
            upcoming_pool_profile=upcoming_pool_profile,
            safety_floor_hp=sf, lethal_prob_veto=lv,
        )
        for (item_idx, _), cand in zip(relic_items, rcf["candidates"]):
            dp50 = float(cand["delta_p50_loss"])
            dp90 = float(cand["delta_p90_loss"])
            dlet = float(cand["delta_lethal_prob"])
            eff_dp50 = dp50 if abs(dp50) >= 0.4 else 0.0
            eff_dp90 = dp90 if abs(dp90) >= 0.4 else 0.0
            eff_dlet = dlet if abs(dlet) >= 0.015 else 0.0
            loop_bonus = min(10.0, 5.0 * len(cand.get("matched_synergy_loops") or []))
            bonus = (-2.0 * eff_dp50) + (-1.5 * eff_dp90) + (-18.0 * eff_dlet) + loop_bonus
            bonus = max(-10.0, min(15.0, bonus))
            relic_adjustments[item_idx] = {
                "bonus": round(bonus, 2),
                "delta_p50_loss": dp50,
                "delta_p90_loss": dp90,
                "delta_lethal_prob": dlet,
                "matched_synergy_loops": list(cand.get("matched_synergy_loops") or []),
                "veto": bool(cand["veto"]),
            }

    removal_eval = None
    recommend_early_removal = False
    if removal_price is not None and len(base_deck or []) >= 8:
        rmcf = model.evaluate_removal_candidates(
            base_deck=base_deck, relics=relics, potions=potions,
            hp=hp, max_hp=max_hp, gold=gold, removal_price=int(removal_price),
            act=act, floor=floor, ascension=ascension,
            upcoming_pool_profile=upcoming_pool_profile,
            safety_floor_hp=sf, lethal_prob_veto=lv, max_candidates=6,
        )
        removal_eval = rmcf
        best_rm = rmcf.get("best_removal")
        if isinstance(best_rm, dict):
            if float(best_rm.get("delta_p90_loss") or 0.0) <= -1.2 or float(best_rm.get("delta_p50_loss") or 0.0) <= -1.0:
                recommend_early_removal = True

    return {
        "card_adjustments": card_adjustments,
        "relic_adjustments": relic_adjustments,
        "removal": removal_eval,
        "recommend_early_removal": recommend_early_removal,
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
    try:
        from . import monster_engine
        pool = monster_engine.resolve_risk_gate_pool_profile(state, rh, base_pool=pool)
    except Exception:
        pass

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

    # Optional Layer-2 Set-Attention Synergy & Upside Head (Track 1 enrichment)
    syn_model = None
    try:
        from . import synergy_head
        syn_model = synergy_head.load_synergy_head(build_id=build_id)
        if syn_model is not None:
            syn_base = syn_model.evaluate_state(
                deck=deck, relics=relics, potions=potions,
                character=character, act=act, floor=floor, ascension=ascension,
                hp=hp, max_hp=max_hp, gold=gold,
            )
            if syn_base.get("available", 1.0) != 0.0:
                advisory["synergy_head"] = {
                    "available": True,
                    "model": f"{syn_model.build_id}_set_attention",
                    **syn_base,
                }
            else:
                syn_model = None
    except Exception:
        syn_model = None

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
            if syn_model is not None:
                try:
                    scf = syn_model.evaluate_card_candidates_upside(
                        base_deck=deck, candidate_cards=cards,
                        relics=relics, potions=potions, character=character,
                        act=act, floor=floor, ascension=ascension, hp=hp, max_hp=max_hp, gold=gold,
                    )
                    if scf.get("available"):
                        for cand, scand in zip(cf["candidates"], scf["candidates"]):
                            cand["delta_upside_p80"] = scand["delta_upside_p80"]
                            cand["delta_next_act_prob"] = scand["delta_next_act_prob"]
                            cand["delta_upside_score"] = scand["delta_upside_score"]
                except Exception:
                    pass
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
            # Decoupled Layer-2 Play-for-Future recommendation strictly within Layer-1 safe_pool
            pff_top = best_min_risk
            if safe_pool:
                safe_scored = []
                if "SKIP" in safe_pool:
                    safe_scored.append(("SKIP", 0.0))
                for cand in cf["candidates"]:
                    if not cand["veto"] and "delta_upside_score" in cand:
                        safe_scored.append((cand["id"], float(cand["delta_upside_score"])))
                if safe_scored:
                    pff_top = max(safe_scored, key=lambda x: x[1])[0]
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
                "play_for_future_top_pick": pff_top,
                "crisis_mode": len(safe_pool) == 0,
                "min_p90_risk_option": best_min_risk,
            }
    elif stype == "rest_site":
        try:
            from . import monster_engine
            floor_boss_ahead = monster_engine.is_boss_ahead_by_floor(act, floor)
        except Exception:
            floor_boss_ahead = False
        boss_ahead = bool(rh.get("next_node_is_boss")) or floor_boss_ahead
        tgt_rt = "boss" if boss_ahead else "elite"
        act_boss = str((pool or {}).get("act_boss") or rh.get("act_boss") or "")
        enc_prof = {"encounter_id": act_boss, "room_type": "boss"} if (boss_ahead and act_boss) else None
        advisory["rest_vs_smith"] = evaluate_rest_vs_smith(
            model,
            deck=deck, relics=relics, potions=potions,
            hp=hp, max_hp=max_hp, gold=gold, act=act, floor=floor,
            ascension=ascension, target_room_type=tgt_rt,
            encounter_profile=enc_prof,
            safety_floor_hp=sf, lethal_prob_veto=lv,
        )
    elif stype in ("shop", "fake_merchant"):
        shop_obj = (state.get("shop") or {}) if stype == "shop" else ((state.get("fake_merchant") or {}).get("shop") or {})
        items = shop_obj.get("items") or shop_obj.get("entries") or []
        shop_gold = int(shop_obj.get("gold") if shop_obj.get("gold") is not None else gold)

        def _is_aff(it: Dict[str, Any]) -> bool:
            if not bool(it.get("is_stocked", True)):
                return False
            if "can_afford" in it:
                return bool(it.get("can_afford"))
            return shop_gold >= int(it.get("price") if it.get("price") is not None else it.get("cost", 999) or 999)

        aff_cards = [
            {
                "id": it.get("card_id") or it.get("id") or "",
                "name": it.get("card_name") or it.get("name") or "",
                "type": it.get("card_type") or "Skill",
                "cost": it.get("card_cost", 1),
                "description": it.get("card_description") or it.get("description") or "",
                "price": int(it.get("price") if it.get("price") is not None else it.get("cost", 0) or 0),
            }
            for it in items
            if isinstance(it, dict)
            and str(it.get("category") or it.get("type") or "").lower() == "card"
            and _is_aff(it)
        ][:5]
        if aff_cards:
            cf = model.evaluate_card_candidates(
                base_deck=deck, candidate_cards=aff_cards,
                relics=relics, potions=potions, hp=hp, max_hp=max_hp,
                gold=shop_gold, act=act, floor=floor, ascension=ascension,
                upcoming_pool_profile=pool, safety_floor_hp=sf, lethal_prob_veto=lv,
            )
            if syn_model is not None:
                try:
                    scf = syn_model.evaluate_card_candidates_upside(
                        base_deck=deck, candidate_cards=aff_cards,
                        relics=relics, potions=potions, character=character,
                        act=act, floor=floor, ascension=ascension, hp=hp, max_hp=max_hp, gold=shop_gold,
                    )
                    if scf.get("available"):
                        for cand, scand in zip(cf["candidates"], scf["candidates"]):
                            cand["delta_upside_p80"] = scand["delta_upside_p80"]
                            cand["delta_next_act_prob"] = scand["delta_next_act_prob"]
                            cand["delta_upside_score"] = scand["delta_upside_score"]
                except Exception:
                    pass
            advisory["shop_baseline"] = cf["skip"]
            advisory["shop_card_counterfactual"] = cf["candidates"]

        aff_relics = [
            it for it in items
            if isinstance(it, dict)
            and str(it.get("category") or it.get("type") or "").lower() == "relic"
            and _is_aff(it)
            and "FAKE_SNECKO" not in str(it.get("relic_id") or it.get("id") or "").upper()
        ][:4]
        if aff_relics:
            rcf = model.evaluate_relic_candidates(
                base_deck=deck, candidate_relics=aff_relics,
                relics=relics, potions=potions, hp=hp, max_hp=max_hp,
                gold=shop_gold, act=act, floor=floor, ascension=ascension,
                upcoming_pool_profile=pool, safety_floor_hp=sf, lethal_prob_veto=lv,
            )
            if syn_model is not None:
                try:
                    srcf = syn_model.evaluate_relic_candidates_upside(
                        base_deck=deck, candidate_relics=aff_relics,
                        relics=relics, potions=potions, character=character,
                        act=act, floor=floor, ascension=ascension, hp=hp, max_hp=max_hp, gold=shop_gold,
                    )
                    if srcf.get("available"):
                        for cand, scand in zip(rcf["candidates"], srcf["candidates"]):
                            cand["delta_upside_p80"] = scand["delta_upside_p80"]
                            cand["delta_next_act_prob"] = scand["delta_next_act_prob"]
                            cand["delta_upside_score"] = scand["delta_upside_score"]
                except Exception:
                    pass
            advisory.setdefault("shop_baseline", rcf["baseline"])
            advisory["shop_relic_counterfactual"] = rcf["candidates"]

        rm_item = next(
            (
                it for it in items
                if isinstance(it, dict)
                and str(it.get("category") or it.get("type") or "").lower() in ("card_removal", "purge", "remove")
                and _is_aff(it)
            ),
            None,
        )
        if rm_item is not None:
            rm_price = int(rm_item.get("price") if rm_item.get("price") is not None else rm_item.get("cost", 75) or 75)
            rmcf = model.evaluate_removal_candidates(
                base_deck=deck, relics=relics, potions=potions,
                hp=hp, max_hp=max_hp, gold=shop_gold, removal_price=rm_price,
                act=act, floor=floor, ascension=ascension,
                upcoming_pool_profile=pool, safety_floor_hp=sf, lethal_prob_veto=lv,
                max_candidates=6,
            )
            if syn_model is not None and rmcf["candidates"]:
                try:
                    t_idxs = [int(c["deck_index"]) for c in rmcf["candidates"]]
                    srm = syn_model.evaluate_removal_candidates_upside(
                        base_deck=deck, target_indices=t_idxs,
                        relics=relics, potions=potions, character=character,
                        act=act, floor=floor, ascension=ascension,
                        hp=hp, max_hp=max_hp, gold=shop_gold, removal_price=rm_price,
                    )
                    if srm.get("available"):
                        for cand, scand in zip(rmcf["candidates"], srm["candidates"]):
                            cand["delta_upside_p80"] = scand["delta_upside_p80"]
                            cand["delta_next_act_prob"] = scand["delta_next_act_prob"]
                            cand["delta_upside_score"] = scand["delta_upside_score"]
                except Exception:
                    pass
            advisory.setdefault("shop_baseline", rmcf["baseline"])
            advisory["shop_removal_counterfactual"] = {
                "price": rm_price,
                "best_removal": rmcf["best_removal"],
                "candidates": rmcf["candidates"],
            }

    return advisory


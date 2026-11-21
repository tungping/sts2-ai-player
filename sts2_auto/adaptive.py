import copy
import json
import math
import os
import re
import sys
import time
from .config import PACKAGE_DIR, PROJECT_DIR, RECAP_DIR, STARTER_CARD_IDS
from .profiles import get_profile

_DEFAULT_STRATEGY_PARAMS_PATH = os.path.join(PROJECT_DIR, "strategy_params.json")
_DEFAULT_PARAMS_DIR = os.path.join(PACKAGE_DIR, "params")
_DEFAULT_SHARED_KNOWLEDGE_PATH = os.path.join(_DEFAULT_PARAMS_DIR, "shared_knowledge.json")

STRATEGY_PARAMS_PATH = os.environ.get("STS2_STRATEGY_PARAMS_PATH") or _DEFAULT_STRATEGY_PARAMS_PATH
PARAMS_DIR = os.environ.get("STS2_PARAMS_DIR") or _DEFAULT_PARAMS_DIR
SHARED_KNOWLEDGE_PATH = os.environ.get("STS2_SHARED_KNOWLEDGE_PATH") or os.path.join(PARAMS_DIR, "shared_knowledge.json")


def is_production_param_path(path: str) -> bool:
    if not path:
        return False
    real_p = os.path.realpath(os.path.abspath(path))
    real_strat = os.path.realpath(os.path.abspath(_DEFAULT_STRATEGY_PARAMS_PATH))
    real_params = os.path.realpath(os.path.abspath(_DEFAULT_PARAMS_DIR))
    return real_p == real_strat or real_p == real_params or real_p.startswith(real_params + os.sep)


def is_test_isolation_active(target_path: str = None) -> bool:
    if os.environ.get("STS2_TEST_ISOLATION") == "1":
        return True
    if ("unittest" in sys.modules or "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ) and not os.environ.get("STS2_ALLOW_PARAM_MUTATION"):
        if target_path:
            return is_production_param_path(target_path)
        return True
    return False

# Safe guardrails (min, max) for macro parameters so automatic tuning never drifts into suicidal extremes
MACRO_BOUNDS = {
    "rest_hp_threshold": (0.40, 0.62),
    "act2_rest_hp_threshold": (0.50, 0.70),
    "boss_rest_hp_threshold": (0.62, 0.82),
    "forced_elite_rest_hp_threshold": (0.60, 0.82),
    "elite_min_hp_pct": (0.64, 0.84),
    "elite_min_deck_power": (2, 5),
    "duplicate_penalty_scale": (0.75, 1.35),
    "acceptable_chip_normal": (1, 4),
    "acceptable_chip_dps_race": (2, 6),
    "event_hp_loss_caution_scale": (0.70, 1.40),
    "event_high_reward_hp_trade_scale": (0.45, 1.15),
    "shop_ahead_gold_synergy_scale": (1.00, 2.00),
    "card_loss_hp_exchange_rate": (1.50, 4.00),
    "act1_tempo_weight": (0.90, 1.65),
    "tempo_saturation_count": (1, 4),
    "scaling_pivot_floor": (6, 13),
    "power_base_soft_cap": (1, 4),
    "shop_hungry_gold_threshold": (100, 150),
    "ucb_exploration_weight": (0.0, 5.0),
    "ema_alpha": (0.08, 0.35),
    "beam_search_width": (8, 48),
    "beam_search_max_depth": (3, 8),
}

DEFAULT_STRATEGY_PARAMS = {
    "version": 2,
    "last_updated": "",
    "total_runs_calibrated": 0,
    "macro_params": {
        "rest_hp_threshold": 0.48,
        "act2_rest_hp_threshold": 0.58,
        "boss_rest_hp_threshold": 0.72,
        "forced_elite_rest_hp_threshold": 0.72,
        "elite_min_hp_pct": 0.72,
        "elite_min_deck_power": 3,
        "card_skip_thresholds": [54, 62, 70, 76],
        "duplicate_penalty_scale": 1.0,
        "acceptable_chip_normal": 2,
        "acceptable_chip_dps_race": 4,
        "event_hp_loss_caution_scale": 0.95,
        "event_high_reward_hp_trade_scale": 0.70,
        "shop_ahead_gold_synergy_scale": 1.45,
        "card_loss_hp_exchange_rate": 2.50,
        "act1_tempo_weight": 1.25,
        "tempo_saturation_count": 2,
        "scaling_pivot_floor": 9,
        "power_base_soft_cap": 2,
        "shop_hungry_gold_threshold": 115,
        "ucb_exploration_weight": 2.2,
        "ema_alpha": 0.18,
        "beam_search_enabled": True,
        "beam_search_width": 24,
        "beam_search_max_depth": 6,
    },
    "character_baselines": {
        "DEFAULT": {"runs": 0, "avg_floor": 12.0, "avg_combat_dmg": 6.5},
        "IRONCLAD": {"runs": 0, "avg_floor": 12.5, "avg_combat_dmg": 7.0},
        "SILENT": {"runs": 0, "avg_floor": 11.5, "avg_combat_dmg": 6.2},
        "DEFECT": {"runs": 0, "avg_floor": 12.0, "avg_combat_dmg": 6.5},
        "REGENT": {"runs": 0, "avg_floor": 13.5, "avg_combat_dmg": 6.0},
        "NECROBINDER": {"runs": 0, "avg_floor": 11.0, "avg_combat_dmg": 6.5},
        "FOOL": {"runs": 0, "avg_floor": 12.0, "avg_combat_dmg": 6.5},
    },
    "batch_history": [],
    "best_batch_snapshot": {
        "batch_num": 0,
        "fitness": 0.0,
        "macro_params": None,
    },
    "processed_run_seeds": [],
}

_CACHED_PARAMS = None
_CACHED_MTIME = 0.0
_CACHED_CHAR_PARAMS = {}
_CACHED_CHAR_MTIME = {}
_CACHED_SHARED = None
_CACHED_SHARED_MTIME = 0.0


def get_char_params_path(character):
    ck = normalize_char_key(character)
    if ck == "DEFAULT":
        ck = "IRONCLAD"
    return os.path.join(PARAMS_DIR, f"{ck.lower()}_params.json")


def load_char_params(character, force_reload=False):
    global _CACHED_CHAR_PARAMS, _CACHED_CHAR_MTIME
    ck = normalize_char_key(character)
    if ck == "DEFAULT":
        ck = "IRONCLAD"
    fpath = get_char_params_path(ck)
    if not os.path.exists(fpath):
        prof = get_profile(ck)
        initial = {
            "character": ck,
            "version": 2,
            "last_updated": "",
            "total_runs_calibrated": 0,
            "macro_params": copy.deepcopy(prof.default_macro_params),
            "pending_runs": [],
            "processed_run_seeds": [],
            "batch_history": [],
            "best_batch_snapshot": {
                "batch_num": 0,
                "fitness": 0.0,
                "macro_params": None,
            },
        }
        os.makedirs(os.path.dirname(fpath), exist_ok=True)
        with open(fpath, "w", encoding="utf-8") as fp:
            json.dump(initial, fp, indent=2, ensure_ascii=False)
        _CACHED_CHAR_PARAMS[ck] = initial
        _CACHED_CHAR_MTIME[ck] = os.path.getmtime(fpath)
        return copy.deepcopy(initial)

    try:
        mtime = os.path.getmtime(fpath)
        if not force_reload and ck in _CACHED_CHAR_PARAMS and mtime <= _CACHED_CHAR_MTIME.get(ck, 0.0):
            return copy.deepcopy(_CACHED_CHAR_PARAMS[ck])
        with open(fpath, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        if data.get("character") == "DEFAULT":
            data["character"] = ck
        _CACHED_CHAR_PARAMS[ck] = data
        _CACHED_CHAR_MTIME[ck] = mtime
        return copy.deepcopy(_CACHED_CHAR_PARAMS[ck])
    except Exception:
        prof = get_profile(ck)
        return {
            "character": ck,
            "version": 2,
            "last_updated": "",
            "total_runs_calibrated": 0,
            "macro_params": copy.deepcopy(prof.default_macro_params),
            "pending_runs": [],
            "processed_run_seeds": [],
            "batch_history": [],
            "best_batch_snapshot": {"batch_num": 0, "fitness": 0.0, "macro_params": None},
        }


def save_char_params(character, params_data):
    global _CACHED_CHAR_PARAMS, _CACHED_CHAR_MTIME
    ck = normalize_char_key(character)
    if ck == "DEFAULT":
        return
    if params_data.get("character") == "DEFAULT":
        params_data["character"] = ck
    fpath = get_char_params_path(ck)
    params_data["last_updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _CACHED_CHAR_PARAMS[ck] = params_data
    if is_test_isolation_active(fpath):
        _CACHED_CHAR_MTIME[ck] = time.time()
        return
    os.makedirs(os.path.dirname(fpath), exist_ok=True)
    tmp_path = f"{fpath}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as fp:
        json.dump(params_data, fp, indent=2, ensure_ascii=False)
    os.replace(tmp_path, fpath)
    _CACHED_CHAR_MTIME[ck] = os.path.getmtime(fpath)


def _clean_pollution_keys(data):
    if not isinstance(data, dict):
        return data
    seeds = data.get("processed_run_seeds")
    if isinstance(seeds, list):
        data["processed_run_seeds"] = [
            s for s in seeds if not (str(s).startswith("necro_seed_") or str(s).startswith("iron_seed_"))
        ]
    return data


def load_shared_knowledge(force_reload=False):
    global _CACHED_SHARED, _CACHED_SHARED_MTIME
    initial_template = {
        "version": 2,
        "last_updated": "",
        "total_runs_calibrated": 0,
        "processed_run_seeds": [],
        "character_baselines": {},
    }

    def _migrate_from_strategy_params():
        migrated = copy.deepcopy(initial_template)
        if os.path.exists(STRATEGY_PARAMS_PATH):
            try:
                with open(STRATEGY_PARAMS_PATH, "r", encoding="utf-8") as sfp:
                    old_data = json.load(sfp)
                _clean_pollution_keys(old_data)
                for k in [
                    "total_runs_calibrated", "processed_run_seeds", "character_baselines"
                ]:
                    if k in old_data:
                        migrated[k] = copy.deepcopy(old_data[k])
            except Exception:
                pass
        return migrated

    if not os.path.exists(SHARED_KNOWLEDGE_PATH):
        data = _migrate_from_strategy_params()
        os.makedirs(os.path.dirname(SHARED_KNOWLEDGE_PATH), exist_ok=True)
        with open(SHARED_KNOWLEDGE_PATH, "w", encoding="utf-8") as fp:
            json.dump(data, fp, indent=2, ensure_ascii=False)
        _CACHED_SHARED = data
        _CACHED_SHARED_MTIME = os.path.getmtime(SHARED_KNOWLEDGE_PATH)
        return copy.deepcopy(data)

    try:
        mtime = os.path.getmtime(SHARED_KNOWLEDGE_PATH)
        if not force_reload and _CACHED_SHARED is not None and mtime <= _CACHED_SHARED_MTIME:
            return copy.deepcopy(_CACHED_SHARED)
        with open(SHARED_KNOWLEDGE_PATH, "r", encoding="utf-8") as fp:
            data = json.load(fp)

        _clean_pollution_keys(data)
        for deprecated_k in [
            "learned_card_deltas", "learned_ancient_deltas",
            "learned_event_deltas", "learned_enemy_focus_deltas", "learned_synergy_deltas",
            "card_signatures", "reworked_cards",
        ]:
            data.pop(deprecated_k, None)
        _CACHED_SHARED = data
        _CACHED_SHARED_MTIME = mtime
        return copy.deepcopy(_CACHED_SHARED)
    except Exception:
        if _CACHED_SHARED is not None:
            return copy.deepcopy(_CACHED_SHARED)
        fallback = copy.deepcopy(initial_template)
        fallback["_unwritable"] = True
        return fallback


def save_shared_knowledge(data=None):
    global _CACHED_SHARED, _CACHED_SHARED_MTIME
    if data is None:
        data = _CACHED_SHARED or {}
    if data.get("_unwritable"):
        return
    # Rule B.2.3 & v2.1: Strictly forbid observed_card_effects, micro EMA dicts, and static signature tables
    data.pop("observed_card_effects", None)
    for deprecated_k in [
        "learned_card_deltas", "learned_ancient_deltas",
        "learned_event_deltas", "learned_enemy_focus_deltas", "learned_synergy_deltas",
        "card_signatures", "reworked_cards",
    ]:
        data.pop(deprecated_k, None)
    data["last_updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _CACHED_SHARED = data
    if is_test_isolation_active(SHARED_KNOWLEDGE_PATH):
        _CACHED_SHARED_MTIME = time.time()
        return
    os.makedirs(os.path.dirname(SHARED_KNOWLEDGE_PATH), exist_ok=True)
    tmp_path = f"{SHARED_KNOWLEDGE_PATH}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as fp:
        json.dump(data, fp, indent=2, ensure_ascii=False)
    os.replace(tmp_path, SHARED_KNOWLEDGE_PATH)
    _CACHED_SHARED_MTIME = os.path.getmtime(SHARED_KNOWLEDGE_PATH)



def normalize_char_key(character):
    c = str(character or "").upper()
    for k in ["IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER", "FOOL"]:
        if k in c:
            return k
    cn_map = {
        "铁甲战士": "IRONCLAD",
        "静默猎手": "SILENT",
        "故障机器人": "DEFECT",
        "摄政王": "REGENT",
        "死灵术士": "NECROBINDER",
        "亡灵契约师": "NECROBINDER",
        "愚者": "FOOL",
    }
    for cn, en in cn_map.items():
        if cn in str(character or ""):
            return en
    return "DEFAULT"


def normalize_card_key(name_or_id):
    s = str(name_or_id or "").upper().replace("CARD.", "").replace("+", "").strip()
    s = re.sub(r"[^A-Z0-9]+", "_", s).strip("_")
    return s


def normalize_entity_key(name_or_id):
    s = str(name_or_id or "").upper()
    for prefix in ["ENCOUNTER.", "EVENT.", "RELIC.", "MONSTER."]:
        s = s.replace(prefix, "")
    for suffix in ["_NORMAL", "_WEAK", "_ELITE", "_BOSS"]:
        if s.endswith(suffix):
            s = s[: -len(suffix)]
    s = re.sub(r"[^A-Z0-9]+", "_", s).strip("_")
    return s


def clamp(val, low, high):
    return max(low, min(high, val))


def check_and_handle_card_rework(card, expected_static_role=None):
    """
    Compatibility stub for legacy M3 callers (`draft_engine.py`) during M1-M2 transition.
    In v2.x, semantic rework & text signature detection is handled on-the-fly by
    `sts2_auto.core.semantic_sieve` and SessionCache without static signature tables.
    """
    return False


def load_strategy_params(force_reload=False):
    global _CACHED_PARAMS, _CACHED_MTIME
    if not os.path.exists(STRATEGY_PARAMS_PATH):
        _CACHED_PARAMS = copy.deepcopy(DEFAULT_STRATEGY_PARAMS)
        shared = load_shared_knowledge()
        if isinstance(shared, dict) and int(shared.get("total_runs_calibrated") or 0) > 0:
            _CACHED_PARAMS["total_runs_calibrated"] = int(shared["total_runs_calibrated"])
            _CACHED_PARAMS["processed_run_seeds"] = list(shared.get("processed_run_seeds") or [])
            if isinstance(shared.get("character_baselines"), dict):
                _CACHED_PARAMS["character_baselines"].update(copy.deepcopy(shared["character_baselines"]))
        save_strategy_params(_CACHED_PARAMS)
        return copy.deepcopy(_CACHED_PARAMS)

    try:
        mtime = os.path.getmtime(STRATEGY_PARAMS_PATH)
        if not force_reload and _CACHED_PARAMS is not None and mtime <= _CACHED_MTIME:
            return copy.deepcopy(_CACHED_PARAMS)
        with open(STRATEGY_PARAMS_PATH, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        for deprecated_k in ("card_signatures", "reworked_cards"):
            data.pop(deprecated_k, None)
        merged = copy.deepcopy(DEFAULT_STRATEGY_PARAMS)
        for k, v in data.items():
            if isinstance(v, dict) and isinstance(merged.get(k), dict):
                merged[k].update(v)
            else:
                merged[k] = v
        _CACHED_PARAMS = merged
        _CACHED_MTIME = mtime
        return copy.deepcopy(_CACHED_PARAMS)
    except Exception:
        _CACHED_PARAMS = copy.deepcopy(DEFAULT_STRATEGY_PARAMS)
        return copy.deepcopy(_CACHED_PARAMS)


def save_strategy_params(params=None):
    global _CACHED_PARAMS, _CACHED_MTIME
    if params is None:
        params = _CACHED_PARAMS or copy.deepcopy(DEFAULT_STRATEGY_PARAMS)
    for deprecated_k in ("card_signatures", "reworked_cards"):
        params.pop(deprecated_k, None)
    params["last_updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _CACHED_PARAMS = params
    if is_test_isolation_active(STRATEGY_PARAMS_PATH):
        _CACHED_MTIME = time.time()
        return
    os.makedirs(os.path.dirname(STRATEGY_PARAMS_PATH), exist_ok=True)
    tmp_path = f"{STRATEGY_PARAMS_PATH}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as fp:
        json.dump(params, fp, indent=2, ensure_ascii=False)
    os.replace(tmp_path, STRATEGY_PARAMS_PATH)
    _CACHED_MTIME = os.path.getmtime(STRATEGY_PARAMS_PATH)


def get_macro_param(key, default=None, character=None):
    if not character:
        try:
            from .state import run_history
            character = run_history.get("character")
        except Exception:
            character = None
    ck = normalize_char_key(character)
    if ck != "DEFAULT":
        if ck in _CACHED_CHAR_PARAMS:
            macro = _CACHED_CHAR_PARAMS[ck].get("macro_params", {})
            if key in macro:
                return macro[key]
        char_data = load_char_params(ck)
        macro = char_data.get("macro_params", {})
        if key in macro:
            return macro[key]
        prof = get_profile(ck)
        if key in prof.default_macro_params:
            return prof.default_macro_params[key]
    if _CACHED_PARAMS is not None:
        macro = _CACHED_PARAMS.get("macro_params", {})
        if key in macro:
            return macro[key]
    params = load_strategy_params()
    macro = params.get("macro_params", {})
    if key in macro:
        return macro[key]
    return DEFAULT_STRATEGY_PARAMS["macro_params"].get(key, default)


def get_actuarial_advisory(state=None):
    """
    Generates the Actuarial Risk Baseline Advisory dictionary for external AI Agent
    based on current macro parameters and run state.
    """
    state = state or {}
    player = state.get("player") or {}
    run_info = state.get("run") or {}
    character = state.get("character") or player.get("character") or run_info.get("character") or "DEFAULT"
    raw_act = state.get("act")
    if raw_act is None:
        raw_act = run_info.get("act")
    if raw_act is None:
        raw_act = player.get("act")
    try:
        act = int(raw_act) if raw_act is not None and str(raw_act).strip() != "" else 1
    except (ValueError, TypeError):
        digits = re.findall(r"\d+", str(raw_act or ""))
        act = int(digits[0]) if digits else 1
    deck = state.get("deck") or player.get("deck") or []
    deck_size = len(deck)

    # Macro thresholds
    if act >= 2:
        rest_hp_threshold = float(get_macro_param("act2_rest_hp_threshold", 0.58, character=character))
    else:
        rest_hp_threshold = float(get_macro_param("rest_hp_threshold", 0.48, character=character))

    boss_rest_hp_threshold = float(get_macro_param("boss_rest_hp_threshold", 0.72, character=character))
    forced_elite_rest_hp_threshold = float(get_macro_param("forced_elite_rest_hp_threshold", 0.72, character=character))
    elite_min_hp_pct = float(get_macro_param("elite_min_hp_pct", 0.72, character=character))
    elite_min_deck_power = int(get_macro_param("elite_min_deck_power", 3, character=character))

    skip_thresholds = get_macro_param("card_skip_thresholds", [54, 62, 70, 76], character=character)
    if not isinstance(skip_thresholds, (list, tuple)) or not skip_thresholds:
        skip_thresholds = [54, 62, 70, 76]

    if deck_size < 15:
        skip_threshold = skip_thresholds[0]
    elif deck_size < 20:
        skip_threshold = skip_thresholds[1] if len(skip_thresholds) > 1 else skip_thresholds[-1]
    elif deck_size < 26:
        skip_threshold = skip_thresholds[2] if len(skip_thresholds) > 2 else skip_thresholds[-1]
    else:
        skip_threshold = skip_thresholds[-1]

    acceptable_chip_normal = int(get_macro_param("acceptable_chip_normal", 2, character=character))
    acceptable_chip_dps_race = int(get_macro_param("acceptable_chip_dps_race", 4, character=character))

    return {
        "character": normalize_char_key(character),
        "act": act,
        "deck_size": deck_size,
        "recommended_rest_hp_pct": rest_hp_threshold,
        "boss_rest_hp_pct": boss_rest_hp_threshold,
        "forced_elite_rest_hp_pct": forced_elite_rest_hp_threshold,
        "elite_min_hp_pct": elite_min_hp_pct,
        "elite_min_deck_power": elite_min_deck_power,
        "card_skip_score_threshold": skip_threshold,
        "acceptable_chip_normal": acceptable_chip_normal,
        "acceptable_chip_dps_race": acceptable_chip_dps_race,
    }


def get_adaptive_card_adjustment(card_id_or_name, include_ucb=True):
    """Pruned micro EMA delta: zeroed out in v2.x architecture."""
    return 0.0


def get_adaptive_ancient_adjustment(relic_name_or_id):
    """Pruned micro EMA delta: zeroed out in v2.x architecture."""
    return 0.0


def get_adaptive_event_adjustment(event_id, option_title=""):
    """Pruned micro EMA delta: zeroed out in v2.x architecture."""
    return 0.0


def get_adaptive_enemy_focus_bonus(enemy_id_or_name):
    """Pruned micro EMA delta: zeroed out in v2.x architecture."""
    return 0.0


def compute_relic_card_synergy(card, relics, deck_arch=None):
    """Pruned micro EMA delta: zeroed out in v2.x architecture."""
    return 0.0


def compute_deck_relic_synergy(relic_item, deck, held_relics=None, character=""):
    """Pruned micro EMA delta: zeroed out in v2.x architecture."""
    return 0.0


def compute_event_synergy_adjustment(opt, event_id, deck=None, held_relics=None, player=None, character="", route_context=None):
    """Pruned micro EMA delta: zeroed out in v2.x architecture."""
    return 0.0



def _evolve_char_macro_params(char_key, char_params, runs):
    n = len(runs)
    if n == 0:
        return
    avg_floor = sum(r["floor"] for r in runs) / n
    act1_boss_reaches = sum(1 for r in runs if r.get("is_win") or r.get("floor", 0) >= 17 or r.get("act", 1) >= 2)
    act1_boss_rate = act1_boss_reaches / n
    avg_major_dmg = sum(r.get("major_dmg", 0) for r in runs) / n

    early_hallway_deaths = sum(
        1 for r in runs if not r.get("is_win") and r.get("floor", 0) <= 11 and "BOSS" not in str(r.get("killer_name", "")).upper()
    )
    boss_deaths = sum(
        1 for r in runs if not r.get("is_win") and ("BOSS" in str(r.get("killer_name", "")).upper() or r.get("floor", 0) == 17)
    )
    heavy_deck_runs = sum(1 for r in runs if r.get("picked_cards_count", 0) >= 11)
    event_self_harm_runs = sum(1 for r in runs if r.get("event_self_harm", False))

    fitness = round(avg_floor + (8.0 * act1_boss_rate) - (0.12 * avg_major_dmg), 2)
    macro = char_params.setdefault("macro_params", {})
    best_snap = char_params.setdefault("best_batch_snapshot", {})
    best_fitness = float(best_snap.get("fitness", 0.0))

    action_notes = []
    batch_num = len(char_params.get("batch_history", [])) + 1

    if best_snap.get("macro_params") and batch_num >= 3 and fitness < (best_fitness - 2.2):
        macro.update(copy.deepcopy(best_snap["macro_params"]))
        action_notes.append(f"Rollback triggered: Batch {batch_num} fitness ({fitness}) < best ({best_fitness})")
    else:
        if fitness >= best_fitness or not best_snap.get("macro_params"):
            best_snap["batch_num"] = batch_num
            best_snap["fitness"] = fitness
            best_snap["macro_params"] = copy.deepcopy(macro)
            action_notes.append(f"New best batch fitness ({fitness})")

        act_norm_dmg = avg_major_dmg / max(1.0, avg_floor / 16.0)
        if early_hallway_deaths / n >= 0.40 or act_norm_dmg >= 38.0:
            macro["rest_hp_threshold"] = round(clamp(macro.get("rest_hp_threshold", 0.48) + 0.03, *MACRO_BOUNDS["rest_hp_threshold"]), 2)
            macro["act2_rest_hp_threshold"] = round(clamp(macro.get("act2_rest_hp_threshold", 0.58) + 0.03, *MACRO_BOUNDS["act2_rest_hp_threshold"]), 2)
            macro["act1_tempo_weight"] = round(clamp(macro.get("act1_tempo_weight", 1.25) + 0.08, *MACRO_BOUNDS["act1_tempo_weight"]), 2)
            macro["scaling_pivot_floor"] = int(clamp(macro.get("scaling_pivot_floor", 9) + 1, *MACRO_BOUNDS["scaling_pivot_floor"]))
            action_notes.append("Hallway attrition adjusted")
        elif early_hallway_deaths / n <= 0.25 and boss_deaths / n >= 0.30:
            macro["rest_hp_threshold"] = round(clamp(macro.get("rest_hp_threshold", 0.48) - 0.02, *MACRO_BOUNDS["rest_hp_threshold"]), 2)
            macro["scaling_pivot_floor"] = int(clamp(macro.get("scaling_pivot_floor", 9) - 1, *MACRO_BOUNDS["scaling_pivot_floor"]))
            action_notes.append("Boss scaling adjusted")

        if heavy_deck_runs / n >= 0.30 and boss_deaths / n >= 0.25:
            old_thresh = macro.get("card_skip_thresholds", [56, 64, 72, 78])
            macro["card_skip_thresholds"] = [min(82, int(x) + 2) for x in old_thresh]
            action_notes.append("Deck bloat adjusted")

        if event_self_harm_runs / n >= 0.25:
            macro["event_hp_loss_caution_scale"] = round(clamp(macro.get("event_hp_loss_caution_scale", 0.95) + 0.10, *MACRO_BOUNDS["event_hp_loss_caution_scale"]), 2)
            action_notes.append("Event self harm adjusted")

    summary = {
        "batch_num": batch_num,
        "runs_count": n,
        "avg_floor": round(avg_floor, 2),
        "act1_boss_rate": round(act1_boss_rate, 2),
        "avg_major_dmg": round(avg_major_dmg, 1),
        "fitness": fitness,
        "adjustments": action_notes,
        "macro_snapshot": copy.deepcopy(macro),
    }
    char_params.setdefault("batch_history", []).append(summary)
    char_params["total_runs_calibrated"] = int(char_params.get("total_runs_calibrated", 0)) + n


def update_from_run_telemetry(
    seed,
    character,
    total_floor,
    is_win=False,
    picked_cards=None,
    ancient_relic="",
    damage_events=None,
    event_choices=None,
    killer_name="",
    killer_dmg=0,
    floor_records=None,
    relics_obtained=None,
    allow_save=True,
):
    """
    Online EMA / Bandit self-calibration from a completed run (.run file or run_history).
    """
    if not allow_save or is_test_isolation_active(STRATEGY_PARAMS_PATH) or is_test_isolation_active(SHARED_KNOWLEDGE_PATH):
        return None
    char_key = normalize_char_key(character)
    seed_str = str(seed or "").strip()

    # 1. Update per-character pending runs & roll over if >= 10
    char_params = load_char_params(char_key, force_reload=True)
    c_seeds = char_params.setdefault("processed_run_seeds", [])
    if not (seed_str and seed_str != "UNKNOWN" and seed_str in c_seeds):
        total_major_dmg = sum(d for d, _ in (damage_events or [])) + int(killer_dmg or 0)
        event_self_harm = any(ev_dmg >= 7 for _, _, ev_dmg in (event_choices or [])) or "BATHS" in str(killer_name or "").upper()
        tf = int(total_floor or 1)
        if is_win or tf >= 34:
            act_val = 3
        elif tf >= 18:
            act_val = 2
        else:
            act_val = 1

        run_summary = {
            "seed": seed_str,
            "character": char_key,
            "act": act_val,
            "floor": int(total_floor or 1),
            "is_win": bool(is_win),
            "major_dmg": int(total_major_dmg),
            "killer_name": str(killer_name or ""),
            "killer_dmg": int(killer_dmg or 0),
            "picked_cards_count": len(picked_cards or []),
            "event_self_harm": bool(event_self_harm),
            "ancient_relic": str(ancient_relic or ""),
        }
        pending = char_params.setdefault("pending_runs", [])
        pending.append(run_summary)
        if seed_str and seed_str != "UNKNOWN":
            c_seeds.append(seed_str)
            if len(c_seeds) > 500:
                char_params["processed_run_seeds"] = c_seeds[-500:]

        if len(char_params["pending_runs"]) >= 10:
            batch_runs = char_params["pending_runs"][:10]
            char_params["pending_runs"] = char_params["pending_runs"][10:]
            _evolve_char_macro_params(char_key, char_params, batch_runs)

        save_char_params(char_key, char_params)

    shared = load_shared_knowledge(force_reload=True)
    seed_str = str(seed or "").strip()
    if seed_str and seed_str != "UNKNOWN" and seed_str in shared.get("processed_run_seeds", []):
        return shared

    char_key = normalize_char_key(character)
    alpha = float(get_macro_param("ema_alpha", 0.18, character=char_key))
    shared_baselines = shared.setdefault("character_baselines", {})
    default_base = shared_baselines.setdefault(
        "DEFAULT", {"runs": 0, "avg_floor": 12.0, "avg_combat_dmg": 12.0}
    )
    char_base = shared_baselines.setdefault(
        char_key, {"runs": 0, "avg_floor": float(default_base.get("avg_floor", 12.0)), "avg_combat_dmg": float(default_base.get("avg_combat_dmg", 12.0))}
    )

    prev_avg_floor = float(char_base.get("avg_floor", default_base.get("avg_floor", 12.0)))
    prev_avg_dmg = float(char_base.get("avg_combat_dmg", default_base.get("avg_combat_dmg", 12.0)))

    effective_floor = max(1, int(total_floor or 1)) + (15 if is_win else 0)
    floor_diff = effective_floor - prev_avg_floor

    card_local_dmg_bonus = {}
    if floor_records:
        combat_dmgs = [
            float(r.get("damage_taken", 0))
            for r in floor_records
            if r.get("is_combat", False)
        ]
        run_avg_combat_dmg = (sum(combat_dmgs) / len(combat_dmgs)) if combat_dmgs else prev_avg_dmg
        for idx, r in enumerate(floor_records):
            gained = r.get("cards_gained", [])
            if not gained:
                continue
            window = floor_records[idx + 1 : idx + 6]
            win_dmgs = [float(w.get("damage_taken", 0)) for w in window if w.get("is_combat", False)]
            if win_dmgs:
                post_dmg = sum(win_dmgs) / len(win_dmgs)
                local_signal = clamp((prev_avg_dmg - post_dmg) * 0.85, -8.0, 8.0)
                for c in gained:
                    ck = normalize_card_key(c)
                    if ck:
                        card_local_dmg_bonus[ck] = card_local_dmg_bonus.get(ck, 0.0) + local_signal
    else:
        total_major_dmg = sum(d for d, _ in (damage_events or [])) + int(killer_dmg or 0)
        run_avg_combat_dmg = max(2.0, total_major_dmg / max(3.0, effective_floor * 0.55))

    # 1. Update character & global baselines
    char_base["runs"] = int(char_base.get("runs", 0)) + 1
    char_base["avg_floor"] = round((1.0 - alpha) * prev_avg_floor + alpha * effective_floor, 2)
    char_base["avg_combat_dmg"] = round((1.0 - alpha) * prev_avg_dmg + alpha * run_avg_combat_dmg, 2)

    default_base["runs"] = int(default_base.get("runs", 0)) + 1
    default_base["avg_floor"] = round(
        (1.0 - alpha * 0.5) * float(default_base.get("avg_floor", 12.0)) + (alpha * 0.5) * effective_floor, 2
    )
    default_base["avg_combat_dmg"] = round(
        (1.0 - alpha * 0.5) * float(default_base.get("avg_combat_dmg", 6.5)) + (alpha * 0.5) * run_avg_combat_dmg, 2
    )

    # 2. Update run counts & seeds (micro EMA tables pruned in v2.x architecture)
    shared["total_runs_calibrated"] = int(shared.get("total_runs_calibrated", 0)) + 1
    if seed_str and seed_str != "UNKNOWN":
        seeds = shared.setdefault("processed_run_seeds", [])
        seeds.append(seed_str)
        if len(seeds) > 500:
            shared["processed_run_seeds"] = seeds[-500:]

    save_shared_knowledge(shared)

    params = load_strategy_params(force_reload=True)
    params["total_runs_calibrated"] = shared["total_runs_calibrated"]
    params["processed_run_seeds"] = shared["processed_run_seeds"]
    params["character_baselines"] = shared["character_baselines"]
    save_strategy_params(params)
    return shared



def parse_recap_markdown_runs(filepath):
    """
    Parses a recap_batch_N.md file to extract structured run telemetry for batch evaluation and bootstrapping.
    """
    if not os.path.exists(filepath):
        return []
    with open(filepath, "r", encoding="utf-8") as fp:
        content = fp.read()

    blocks = content.split("### 对局")
    runs = []
    for blk in blocks[1:]:
        blk_facts = re.sub(r"- \*\*(?:AI 复盘结论|模型版本|游戏版本|运行模式|游戏内模式|进阶)\*\*：[^\n]*", "", blk)
        m_char = re.search(r"\*\*职业\*\*：([^\n]+)", blk_facts)
        m_seed = re.search(r"\*\*种子\*\*：`([^`]+)`", blk_facts)
        is_win = bool(re.search(r"(?:- )?\*\*(?:对局结果|战况|战绩|结果)\*\*：\s*(?:胜利|通关)\b", blk_facts))
        m_floor = re.search(r"(?:\*\*止步层数\*\*：|第)\s*(\d+)\s*幕\s*第\s*(\d+)\s*层", blk_facts)
        m_ref = re.search(r"- \*\*AI 复盘结论\*\*：([^\n]+)", blk)
        m_model = re.search(r"- \*\*模型版本\*\*：([^\n]+)", blk)
        m_game = re.search(r"- \*\*游戏版本\*\*：([^\n]+)", blk)
        m_run_mode = re.search(r"- \*\*运行模式\*\*：([^\n]+)", blk)
        m_ingame_mode = re.search(r"- \*\*游戏内模式\*\*：([^\n]+)", blk)
        m_asc = re.search(r"- \*\*进阶\*\*：([^\n]+)", blk)
        character = m_char.group(1).strip() if m_char else "UNKNOWN"
        seed = m_seed.group(1).strip() if m_seed else "UNKNOWN"
        if m_floor:
            act = int(m_floor.group(1))
            floor = int(m_floor.group(2))
        elif is_win:
            act = 3
            floor = 51
        else:
            act = 1
            floor = 1

        killer_name = ""
        killer_dmg = 0
        ancient_relic = ""
        picked_cards = []
        damage_events = []
        event_choices = []

        m_comment = re.search(
            r"<!--\s*客观记录：败于【([^】]+)】\(-(\d+)血\)\s*\|\s*开局：([^|]+)\|\s*抓牌：([^|]+)\|\s*事件：([^|]+)\|\s*道中大战损：([^-]+)-->",
            blk,
        )
        if m_comment:
            killer_name = m_comment.group(1).strip()
            killer_dmg = int(m_comment.group(2))
            ancient_relic = m_comment.group(3).strip()
            cards_raw = m_comment.group(4).strip()
            if cards_raw and cards_raw != "无":
                picked_cards = [c.strip() for c in cards_raw.split("、") if c.strip()]
            events_raw = m_comment.group(5).strip()
            if events_raw and events_raw != "无":
                for ev_part in events_raw.split("、"):
                    m_ev = re.search(r"第\d+层【([^:：]+)[:：]([^】]+)】(?:\(-(\d+)血\))?", ev_part)
                    if m_ev:
                        event_choices.append((m_ev.group(1), m_ev.group(2), int(m_ev.group(3) or 0)))
            dmg_raw = m_comment.group(6).strip()
            if dmg_raw and dmg_raw != "无":
                for d_part in dmg_raw.split("、"):
                    m_d = re.search(r"第\d+层【([^】]+)】\(-(\d+)血\)", d_part)
                    if m_d:
                        damage_events.append((int(m_d.group(2)), m_d.group(1)))
        else:
            if not is_win:
                m_k_bullet = re.search(r"\*\*战败原因\*\*：(?:【([^】]+)】)?(?:\(-(\d+)血\))?", blk)
                if m_k_bullet and m_k_bullet.group(1):
                    killer_name = m_k_bullet.group(1).strip()
                    killer_dmg = int(m_k_bullet.group(2) or 0)
                else:
                    m_k = re.search(r"面对【([^】]+)】战败\(-(\d+)血\)", blk)
                    if m_k:
                        killer_name = m_k.group(1).strip()
                        killer_dmg = int(m_k.group(2))

            m_a_bullet = re.search(r"\*\*开局遗物\*\*：([^\n]+)", blk)
            if m_a_bullet:
                ancient_relic = m_a_bullet.group(1).strip()
                if ancient_relic == "无":
                    ancient_relic = ""
            else:
                m_a = re.search(r"开局选【([^】]+)】", blk)
                if m_a:
                    ancient_relic = m_a.group(1).strip()

            m_c_bullet = re.search(r"\*\*抓牌记录\*\*：([^\n]+)", blk)
            if m_c_bullet:
                cards_raw = m_c_bullet.group(1).strip()
                if cards_raw and cards_raw != "无":
                    picked_cards = [c.strip() for c in cards_raw.split("、") if c.strip()]
            else:
                m_c = re.search(r"主要抓牌为([^。]+)。", blk)
                if m_c and m_c.group(1).strip() != "无":
                    picked_cards = [c.strip() for c in m_c.group(1).split("、") if c.strip()]

            m_e_bullet = re.search(r"\*\*事件选择\*\*：([^\n]+)", blk)
            if m_e_bullet:
                events_raw = m_e_bullet.group(1).strip()
                if events_raw and events_raw != "无":
                    for ev_part in events_raw.split("、"):
                        m_ev = re.search(r"第\d+层【([^:：]+)[:：]([^】]+)】(?:\(-(\d+)血\))?", ev_part)
                        if m_ev:
                            event_choices.append((m_ev.group(1), m_ev.group(2), int(m_ev.group(3) or 0)))

            if not is_win:
                m_dmg_line = re.search(r"\*\*道中大战损\*\*：([^\n]+)", blk)
                dmg_src = m_dmg_line.group(1) if m_dmg_line else re.sub(r"-\s*\*\*事件选择\*\*：[^\n]*", "", blk_facts)
                for m_d in re.finditer(r"第\s*\d+\s*层【([^】]+)】\(-(\d+)血\)", dmg_src):
                    damage_events.append((int(m_d.group(2)), m_d.group(1)))
        runs.append({
            "seed": seed,
            "character": character,
            "act": act,
            "floor": floor,
            "is_win": is_win,
            "killer_name": killer_name,
            "killer_dmg": killer_dmg,
            "ancient_relic": ancient_relic,
            "picked_cards": picked_cards,
            "damage_events": damage_events,
            "event_choices": event_choices,
            "ai_reflection": m_ref.group(1).strip() if m_ref else "",
            "model_version": m_model.group(1).strip() if m_model else "",
            "game_version": m_game.group(1).strip() if m_game else "",
            "run_mode": m_run_mode.group(1).strip() if m_run_mode else "",
            "ingame_mode": m_ingame_mode.group(1).strip() if m_ingame_mode else "",
            "ascension": m_asc.group(1).strip() if m_asc else "",
        })
    return runs


def evolve_macro_strategy_on_batch_complete(batch_num, recap_filepath=None):
    """
    Evaluates a completed 10-run batch, checks if the current macro parameters improved or regressed
    compared to the best prior batch (rolling back on significant regression), and adapts macro thresholds
    toward fixing the batch's dominant failure modes.
    """
    params = load_strategy_params(force_reload=True)
    if any(b.get("batch_num") == batch_num for b in params.get("batch_history", [])):
        return params, "already_evaluated"

    if recap_filepath is None:
        recap_filepath = os.path.join(RECAP_DIR, f"recap_batch_{batch_num}.md")
    runs = parse_recap_markdown_runs(recap_filepath)
    if not runs:
        return params, "no_runs_found"

    n = len(runs)
    avg_floor = sum(r["floor"] for r in runs) / n
    act1_boss_reaches = sum(1 for r in runs if r.get("is_win") or r["floor"] >= 17 or r["act"] >= 2)
    act1_boss_rate = act1_boss_reaches / n
    avg_major_dmg = sum(sum(d for d, _ in r["damage_events"]) for r in runs) / n

    early_hallway_deaths = sum(1 for r in runs if not r.get("is_win") and r["floor"] <= 11 and "BOSS" not in r["killer_name"].upper())
    boss_deaths = sum(1 for r in runs if not r.get("is_win") and ("BOSS" in r["killer_name"].upper() or r["floor"] == 17))
    heavy_deck_runs = sum(1 for r in runs if len(r["picked_cards"]) >= 11)
    event_self_harm_runs = sum(
        1 for r in runs
        if any(ev_dmg >= 7 for _, _, ev_dmg in r.get("event_choices", []))
        or "BATHS" in r["killer_name"].upper()
    )

    fitness = round(avg_floor + (8.0 * act1_boss_rate) - (0.12 * avg_major_dmg), 2)

    macro = params["macro_params"]
    best_snap = params.get("best_batch_snapshot", {})
    best_fitness = float(best_snap.get("fitness", 0.0))

    action_notes = []

    if best_snap.get("macro_params") and batch_num >= 3 and fitness < (best_fitness - 2.2):
        macro = copy.deepcopy(best_snap["macro_params"])
        params["macro_params"] = macro
        action_notes.append(
            f"Rollback triggered: Batch {batch_num} fitness ({fitness}) dropped below Best Batch {best_snap.get('batch_num')} ({best_fitness}); restored best macro_params"
        )
    else:
        if fitness >= best_fitness or not best_snap.get("macro_params"):
            params["best_batch_snapshot"] = {
                "batch_num": batch_num,
                "fitness": fitness,
                "macro_params": copy.deepcopy(macro),
            }
            action_notes.append(f"New best batch fitness achieved ({fitness})")

        act_norm_dmg = avg_major_dmg / max(1.0, avg_floor / 16.0)
        if early_hallway_deaths / n >= 0.40 or act_norm_dmg >= 38.0:
            macro["rest_hp_threshold"] = round(
                clamp(macro["rest_hp_threshold"] + 0.03, *MACRO_BOUNDS["rest_hp_threshold"]), 2
            )
            macro["act2_rest_hp_threshold"] = round(
                clamp(macro["act2_rest_hp_threshold"] + 0.03, *MACRO_BOUNDS["act2_rest_hp_threshold"]), 2
            )
            macro["act1_tempo_weight"] = round(
                clamp(macro.get("act1_tempo_weight", 1.25) + 0.08, *MACRO_BOUNDS["act1_tempo_weight"]), 2
            )
            macro["scaling_pivot_floor"] = int(
                clamp(macro.get("scaling_pivot_floor", 9) + 1, *MACRO_BOUNDS["scaling_pivot_floor"])
            )
            action_notes.append(
                f"High hallway attrition ({early_hallway_deaths}/{n} early deaths) -> raised rest_hp_threshold to {macro['rest_hp_threshold']} & act1_tempo_weight to {macro['act1_tempo_weight']}"
            )
        elif early_hallway_deaths / n <= 0.25 and boss_deaths / n >= 0.30:
            macro["rest_hp_threshold"] = round(
                clamp(macro["rest_hp_threshold"] - 0.02, *MACRO_BOUNDS["rest_hp_threshold"]), 2
            )
            macro["scaling_pivot_floor"] = int(
                clamp(macro.get("scaling_pivot_floor", 9) - 1, *MACRO_BOUNDS["scaling_pivot_floor"])
            )
            macro["event_hp_loss_caution_scale"] = round(
                clamp(macro.get("event_hp_loss_caution_scale", 0.95) - 0.06, *MACRO_BOUNDS["event_hp_loss_caution_scale"]), 2
            )
            macro["event_high_reward_hp_trade_scale"] = round(
                clamp(macro.get("event_high_reward_hp_trade_scale", 0.70) - 0.05, *MACRO_BOUNDS["event_high_reward_hp_trade_scale"]), 2
            )
            action_notes.append(
                f"Low hallway deaths but high Boss losses ({boss_deaths}/{n}) -> lowered scaling_pivot_floor to {macro['scaling_pivot_floor']} & event caution for stronger Boss scaling"
            )

        if heavy_deck_runs / n >= 0.30 and boss_deaths / n >= 0.25:
            old_thresh = macro.get("card_skip_thresholds", [54, 62, 70, 76])
            macro["card_skip_thresholds"] = [min(82, int(x) + 2) for x in old_thresh]
            macro["duplicate_penalty_scale"] = round(
                clamp(macro.get("duplicate_penalty_scale", 1.0) + 0.08, *MACRO_BOUNDS["duplicate_penalty_scale"]), 2
            )
            macro["tempo_saturation_count"] = int(
                clamp(macro.get("tempo_saturation_count", 2) - 1, *MACRO_BOUNDS["tempo_saturation_count"])
            )
            action_notes.append(
                f"Deck bloat detected ({heavy_deck_runs}/{n} heavy decks) -> raised card_skip_thresholds to {macro['card_skip_thresholds']} & tightened tempo_saturation_count to {macro['tempo_saturation_count']}"
            )

        if event_self_harm_runs / n >= 0.25:
            macro["event_hp_loss_caution_scale"] = round(
                clamp(macro.get("event_hp_loss_caution_scale", 0.95) + 0.10, *MACRO_BOUNDS["event_hp_loss_caution_scale"]), 2
            )
            action_notes.append(
                f"Event HP loss attrition ({event_self_harm_runs}/{n}) -> increased event_hp_loss_caution_scale to {macro['event_hp_loss_caution_scale']}"
            )
        elif event_self_harm_runs == 0 and macro.get("event_hp_loss_caution_scale", 0.95) > 0.90:
            macro["event_hp_loss_caution_scale"] = round(
                clamp(macro.get("event_hp_loss_caution_scale", 0.95) - 0.04, *MACRO_BOUNDS["event_hp_loss_caution_scale"]), 2
            )
    summary = {
        "batch_num": batch_num,
        "runs_count": n,
        "avg_floor": round(avg_floor, 2),
        "act1_boss_rate": round(act1_boss_rate, 2),
        "avg_major_dmg": round(avg_major_dmg, 1),
        "fitness": fitness,
        "adjustments": action_notes,
        "macro_snapshot": copy.deepcopy(params["macro_params"]),
    }
    params.setdefault("batch_history", []).append(summary)
    save_strategy_params(params)
    return params, "; ".join(action_notes) if action_notes else "no_macro_change"


def bootstrap_from_existing_recaps(recap_dir=None):
    """
    Bootstraps strategy_params.json from all existing STS2 Recap/recap_batch_*.md files
    so the AI starts with calibrated weights from the 34+ runs already played.
    """
    params = load_strategy_params(force_reload=True)
    target_dir = recap_dir or RECAP_DIR
    if not os.path.exists(target_dir):
        return params

    recap_files = sorted(
        [f for f in os.listdir(target_dir) if f.startswith("recap_batch_") and f.endswith(".md")],
        key=lambda name: int(name.replace("recap_batch_", "").replace(".md", ""))
        if name.replace("recap_batch_", "").replace(".md", "").isdigit()
        else 999,
    )
    for fname in recap_files:
        b_str = fname.replace("recap_batch_", "").replace(".md", "")
        b_num = int(b_str) if b_str.isdigit() else 1
        fpath = os.path.join(target_dir, fname)
        runs = parse_recap_markdown_runs(fpath)
        for r in runs:
            update_from_run_telemetry(
                seed=r["seed"],
                character=r["character"],
                total_floor=r["floor"],
                is_win=bool(r.get("is_win", False)),
                picked_cards=r["picked_cards"],
                ancient_relic=r["ancient_relic"],
                damage_events=r["damage_events"],
                event_choices=r["event_choices"],
                killer_name=r["killer_name"],
                killer_dmg=r["killer_dmg"],
            )
        if len(runs) >= 10:
            evolve_macro_strategy_on_batch_complete(b_num, fpath)

    return load_strategy_params(force_reload=True)


if __name__ == "__main__":
    p = bootstrap_from_existing_recaps()
    print(f"Calibrated strategy_params.json across {p.get('total_runs_calibrated')} runs.")
    print("Macro params:", json.dumps(p.get("macro_params"), indent=2, ensure_ascii=False))
    print("Character baselines:", json.dumps(p.get("character_baselines"), indent=2, ensure_ascii=False))
    print("Batch history count:", len(p.get("batch_history", [])))

import argparse
import importlib.util
import json
import os
import re
import sys
import time
import urllib.error
from typing import Any, Callable, Dict, List, Optional, Tuple

import sts2_auto.state as _state_mod
from sts2_auto.config import RECAP_DIR, STARTER_CARD_NAMES, STATUS_AND_CURSE_IDS
from sts2_auto.adaptive import (
    load_strategy_params,
    bootstrap_from_existing_recaps,
)
from sts2_auto.state import (
    run_history,
    log,
    set_log_options,
    append_decision_journal,
    api_get,
    api_post,
    api_get_profile,
    reset_run_history,
    init_tracked_deck,
    get_current_deck,
    write_run_recap,
    get_game_version,
    ShopStateSerializationError,
    is_shop_serialization_error_payload,
)
from sts2_auto.cards import evaluate_card  # noqa: F401
from sts2_auto.combat import (
    handle_combat,
    build_combat_advisor,
)
from sts2_auto.core import monster_engine
from sts2_auto.core.turn_planner import (
    should_trigger_smart_turn_plan,
    build_combat_turn_plan_yield,
    execute_turn_plan_step,
)
from sts2_auto.navigation import (
    handle_map,
    handle_rest_site,
    handle_shop,
    handle_fake_merchant,
)
from sts2_auto.core.event_engine import try_auto_drink_fruit_juice
from sts2_auto.core.route_shop_engine import flush_shop_session_summary
from sts2_auto.events import (
    handle_rewards,
    handle_card_reward,
    handle_event,
    handle_bundle_select,
    handle_card_select,
    handle_hand_select,
    handle_relic_select,
    handle_crystal_sphere,
)
from sts2_auto.core.context_compiler import compile_deck_profile
from sts2_auto.core.session_cache import SessionCache
from sts2_auto.core.telemetry_logger import (
    record_combat_outcome,
    slim_deck_snapshot,
    slim_potion_ids,
    slim_relic_ids,
)

_default_api_get = api_get
_default_api_post = api_post
_DEFAULT_RECAP_DIR = RECAP_DIR


VALID_AUTONOMY_MODES = ("full_auto", "coach", "co_pilot", "combat_only", "ooc_only")
VALID_COMBAT_MODES = ("heuristic", "smart", "full_ai")
INTERNAL_COMBAT_MODES = ("heuristic", "smart", "full_ai", "jit")
VALID_GAME_MODES = ("standard", "daily", "custom", "blitz", "dread")
VALID_CHARACTERS = (
    "RANDOM_CHARACTER",
    "IRONCLAD",
    "SILENT",
    "DEFECT",
    "REGENT",
    "NECROBINDER",
    "FOOL",
)

PERSISTENT_RUN_STATE_KEYS = (
    "character",
    "start_time",
    "seed",
    "act",
    "floor",
    "picked_cards",
    "tracked_deck",
    "tracked_relics",
    "events",
    "ancient_choice",
    "act_boss",
    "act_bosses",
    "act_encounter_model",
    "upcoming_pool_profile",
    "_last_seen_map_act",
    "route_context",
    "next_node_is_boss",
    "next_node_forced_elite",
    "skipped_card_on_floor",
    "skipped_card_rewards_floor",
    "skipped_card_rewards_count",
    "current_pack_rerolled",
    "rerolled_pack_sigs",
    "sacrificed_pack_sigs",
    "skipped_potion_on_floor",
    "skipped_special_card_floor",
    "shop_cards_bought_on_floor",
    "pending_enchant_type",
    "harvest_stall_turns",
    "_harvest_last_stall_round",
    "_harvest_prev_round",
    "_harvest_encounter_sig",
    "_potion_held_rounds",
    "last_enemy",
    "death_cause",
    "decision_journal",
    "combat_entry_snapshot",
    "shop_session_summary",
    "act_digests",
    "last_acknowledged_act",
    "loss_recap_pending",
    "_journal_digest_cursor",
    "model_version",
    "ascension",
    "_pending_map_transition",
    "combat_mode",
    "game_mode",
    "setup_confirmed",
    "target_ascension",
    "target_game_mode",
    "target_character",
    "autonomy_mode",
    "seen_architect",
    "last_alive_hp",
    "_turn_plan_acted_round",
    "game_version",
    "pending_combat_free_select",
    "_fruit_juice_failed_floor",
    "_frond_ooc_failed_floor",
)

ANCIENT_STARTING_RELIC_IDS = {
    "CURSED_PEARL", "GOLDEN_PEARL", "NUTRITIOUS_OYSTER", "PRECISE_SCISSORS",
    "ARCANE_SCROLL", "SMALL_CAPSULE", "NEOWS_TALISMAN", "LOST_COFFER",
    "POMANDER", "BOOMING_CONCH", "FISHING_ROD", "LAVA_ROCK", "PHIAL_HOLSTER",
    "KALEIDOSCOPE", "NEW_LEAF", "WINGED_BOOTS", "STONE_HUMIDIFIER",
    "SILVER_CRUCIBLE", "SCROLL_BOXES", "LEAD_PAPERWEIGHT", "DOWSING_ROD",
}

COMBAT_JIT_SCALAR_KEYS = {
    "dmg_delta", "blk_delta", "energy_delta", "star_delta", "self_hp_loss", "utility_delta",
    "post_card_cost_delta", "post_card_dmg_proc", "post_attack_blk_proc", "post_lock_draw",
    "blk_per_rem_non_atk", "dmg_per_rem_card", "consumes_rem_hand",
}

ENEMY_JIT_SCALAR_KEYS = {
    "target_priority_delta", "per_skill_enrage_dmg", "per_unblocked_hit_penalty", "avoid_kill_until_clear",
}

OUT_OF_COMBAT_SCREENS = {
    "rewards", "card_reward", "map", "rest_site", "shop", "fake_merchant",
    "event", "treasure", "relic_select", "bundle_select", "game_over",
}


def _resolve_session_cache(
    session_cache: Optional[SessionCache] = None,
    cache_path: Optional[str] = None,
) -> SessionCache:
    if session_cache is not None:
        return session_cache
    return SessionCache(cache_path=cache_path)


def _normalize_character_option(char_val: Any) -> str:
    norm = str(char_val or "RANDOM_CHARACTER").strip().upper().replace(" ", "_")
    if norm in VALID_CHARACTERS:
        return norm
    return "RANDOM_CHARACTER"


def _clean_model_version(val: Any) -> str:
    """Folds whitespace and strips control characters from a declared AI model version."""
    return re.sub(r"\s+", " ", str(val or "")).strip()


def _extract_model_from_payload(data: Any) -> str:
    """Extracts an explicitly declared AI model version from an agent inject dict."""
    if not isinstance(data, dict):
        return ""
    for key in ("model", "model_version", "ai_model"):
        cleaned = _clean_model_version(data.get(key))
        if cleaned:
            return cleaned
    return ""


def _set_run_model_version(model_val: Any, session_cache: Optional[SessionCache] = None, save: bool = True) -> str:
    """Records a non-empty AI model version into run_history (and persists to cache if provided)."""
    cleaned = _clean_model_version(model_val)
    if cleaned:
        run_history["model_version"] = cleaned
        if save and session_cache is not None and hasattr(session_cache, "save_run_state"):
            save_run_history_to_cache(session_cache)
    return str(run_history.get("model_version") or "")


def _resolve_combat_mode(
    combat_mode: Optional[str] = None,
    session_cache: Optional[SessionCache] = None,
    save: bool = True,
) -> str:
    explicit = str(combat_mode or "").strip().lower()
    if explicit in INTERNAL_COMBAT_MODES:
        run_history["combat_mode"] = explicit
        if save and session_cache is not None and hasattr(session_cache, "save_run_state"):
            save_run_history_to_cache(session_cache)
        return explicit
    persisted = str(run_history.get("combat_mode") or "").strip().lower()
    if persisted in INTERNAL_COMBAT_MODES:
        return persisted
    return "smart"


def _resolve_autonomy_mode(
    mode: Optional[str] = None,
    session_cache: Optional[SessionCache] = None,
    save: bool = True,
) -> str:
    explicit = str(mode or "").strip().lower()
    if explicit in VALID_AUTONOMY_MODES:
        run_history["autonomy_mode"] = explicit
        if save and session_cache is not None and hasattr(session_cache, "save_run_state"):
            save_run_history_to_cache(session_cache)
        return explicit
    persisted = str(run_history.get("autonomy_mode") or "").strip().lower()
    if persisted in VALID_AUTONOMY_MODES:
        return persisted
    return "coach"


def _fetch_profile_safe(api_get_profile_fn: Optional[Callable[[], Optional[Dict[str, Any]]]] = None) -> Optional[Dict[str, Any]]:
    try:
        fn = api_get_profile_fn or api_get_profile
        data = fn()
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def build_unlocked_setup_choices(
    state: Optional[Dict[str, Any]] = None,
    profile_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Resolves ONLY the game modes, characters (including RANDOM_CHARACTER), and ascension levels
    that are unlocked in the current save profile / live menu state. Locked options are omitted.
    """
    st = state if isinstance(state, dict) else {}
    prof = profile_data if isinstance(profile_data, dict) else {}
    menu_opts = _extract_menu_option_names(st.get("options") or [])
    has_continue = ("continue" in menu_opts) or bool(prof.get("has_run_save"))

    # 1. Unlocked STS2 game modes (never list locked daily/custom/blitz/dread)
    unlocked_modes: List[str] = []
    prof_modes = prof.get("unlocked_game_modes")
    state_modes = st.get("unlocked_game_modes")
    if isinstance(prof_modes, list) and prof_modes:
        for m in prof_modes:
            ml = str(m or "").strip().lower()
            if ml in VALID_GAME_MODES and ml not in unlocked_modes:
                unlocked_modes.append(ml)
    elif isinstance(state_modes, list) and state_modes:
        for m in state_modes:
            ml = str(m or "").strip().lower()
            if ml in VALID_GAME_MODES and ml not in unlocked_modes:
                unlocked_modes.append(ml)
    elif str(st.get("menu_screen") or "").lower() == "singleplayer" and st.get("options"):
        for o in (st.get("options") or []):
            if isinstance(o, dict):
                nm = str(o.get("name") or "").strip().lower()
                en = o.get("enabled", True)
            else:
                nm = str(o or "").strip().lower()
                en = True
            if en and nm in VALID_GAME_MODES and nm not in unlocked_modes:
                unlocked_modes.append(nm)
    if not unlocked_modes:
        unlocked_modes = ["standard"]

    # 2. Unlocked characters + RANDOM_CHARACTER unlock status
    unlocked_chars: List[str] = []
    random_unlocked = False
    prof_chars = prof.get("unlocked_characters")
    state_chars = st.get("characters")
    if isinstance(prof_chars, list) and prof_chars:
        for c in prof_chars:
            raw_c = str(c or "").strip().upper().replace(" ", "_")
            if raw_c in ("RANDOM", "RANDOM_CHARACTER", "ROTATING_CHARACTER"):
                continue
            cu = _normalize_character_option(raw_c)
            if cu != "RANDOM_CHARACTER" and cu not in unlocked_chars:
                unlocked_chars.append(cu)
    elif isinstance(state_chars, list) and state_chars:
        for c in state_chars:
            if isinstance(c, dict) and not c.get("locked"):
                raw_c = str(c.get("id") or c.get("name") or "").strip().upper().replace(" ", "_")
                if raw_c in ("RANDOM", "RANDOM_CHARACTER", "ROTATING_CHARACTER"):
                    continue
                cu = _normalize_character_option(raw_c)
                if cu != "RANDOM_CHARACTER" and cu not in unlocked_chars:
                    unlocked_chars.append(cu)
    else:
        # Fallback when neither profile nor character_select metadata is available
        unlocked_chars = [c for c in VALID_CHARACTERS if c != "RANDOM_CHARACTER"]

    if "random_character_unlocked" in prof:
        random_unlocked = bool(prof.get("random_character_unlocked"))
    elif "random_character_unlocked" in st:
        random_unlocked = bool(st.get("random_character_unlocked"))
    elif "random_character" in menu_opts:
        random_unlocked = True

    character_choices: List[str] = (["RANDOM_CHARACTER"] if random_unlocked else []) + list(unlocked_chars)

    # 3. Unlocked ascension levels
    max_asc_by_char: Dict[str, int] = {}
    raw_map = prof.get("max_ascension_by_character")
    if isinstance(raw_map, dict):
        for k, v in raw_map.items():
            cu = str(k or "").strip().upper()
            if cu in unlocked_chars:
                try:
                    max_asc_by_char[cu] = max(0, int(v or 0))
                except Exception:
                    pass
    elif isinstance(prof.get("characters"), list):
        for ch in prof["characters"]:
            if isinstance(ch, dict) and ch.get("id"):
                cu = str(ch["id"]).strip().upper()
                if cu in unlocked_chars:
                    try:
                        max_asc_by_char[cu] = max(0, int(ch.get("max_ascension") or 0))
                    except Exception:
                        pass

    max_asc = 0
    if st.get("max_ascension") is not None:
        try:
            max_asc = max(0, int(st["max_ascension"]))
        except Exception:
            max_asc = 0
    elif prof.get("max_ascension_across_all_characters") is not None:
        try:
            max_asc = max(0, int(prof["max_ascension_across_all_characters"]))
        except Exception:
            max_asc = 0
    elif max_asc_by_char:
        max_asc = max(max_asc_by_char.values())

    ascension_choices: List[str] = (["MAX"] + [str(i) for i in range(max_asc, -1, -1)]) if max_asc > 0 else ["MAX", "0"]
    default_char = "RANDOM_CHARACTER" if random_unlocked else (unlocked_chars[0] if unlocked_chars else "IRONCLAD")
    default_asc = "MAX"

    return {
        "has_continue_save": has_continue,
        "unlocked_game_modes": unlocked_modes,
        "unlocked_characters": unlocked_chars,
        "random_character_unlocked": random_unlocked,
        "character_choices": character_choices,
        "max_ascension": max_asc,
        "max_ascension_by_character": max_asc_by_char,
        "ascension_choices": ascension_choices,
        "run_mode_choices": list(VALID_AUTONOMY_MODES),
        "combat_mode_choices": list(VALID_COMBAT_MODES),
        "default_rules": {
            "run_mode": "coach",
            "game_mode": "standard",
            "combat_mode": "smart",
            "character": default_char,
            "ascension": default_asc,
        },
    }


def build_run_setup_prompt_yield(
    state: Optional[Dict[str, Any]] = None,
    profile_data: Optional[Dict[str, Any]] = None,
    in_progress_run: bool = False,
) -> Dict[str, Any]:
    """Builds the RUN_SETUP_PROMPT payload instructing the AI to ask the user single-choice questions."""
    choices = build_unlocked_setup_choices(state=state, profile_data=profile_data)
    game_mode_opts = list(choices["unlocked_game_modes"])
    if choices["has_continue_save"] and "continue" not in game_mode_opts:
        game_mode_opts = ["continue"] + game_mode_opts
    max_by_char = choices.get("max_ascension_by_character") or {}

    q_run_mode = {
        "id": "run_mode",
        "question": "请选择脚手架运行模式（Run Mode）",
        "type": "single_choice",
        "options": [
            {"value": "coach", "label": "coach — AI教练模式（高方差局外节点请示）"},
            {"value": "full_auto", "label": "full_auto — 全自动模式（AI+脚本自主决策）"},
            {"value": "co_pilot", "label": "co_pilot — 协同模式（所有局外节点均请示）"},
            {"value": "combat_only", "label": "combat_only — 仅战斗模式（你负责局外，AI/脚本只打战斗）"},
            {"value": "ooc_only", "label": "ooc_only — 仅局外模式（你只负责战斗，AI/脚本负责局外）"},
        ],
        "default": "coach",
    }
    q_game_mode = {
        "id": "game_mode",
        "question": "请选择游戏内玩法模式（仅列出当前存档已解锁模式）",
        "type": "single_choice",
        "options": [{"value": gm, "label": gm} for gm in game_mode_opts],
        "default": game_mode_opts[0] if game_mode_opts else "standard",
    }
    q_combat_mode = {
        "id": "combat_mode",
        "question": "请选择游戏内 AI 战斗接管模式（若选 ooc_only 则由你手动战斗）",
        "type": "single_choice",
        "options": [
            {"value": "smart", "label": "smart — 智能门控（简单回合本地，复杂/高压回合AI规划）"},
            {"value": "full_ai", "label": "full_ai — 全AI规划（每回合均挂起序列规划）"},
            {"value": "heuristic", "label": "heuristic — 纯本地算法（极速自动战斗）"},
        ],
        "default": "smart",
    }
    q_character = {
        "id": "character",
        "question": "请选择角色（仅列出当前存档已解锁角色；随机角色仅在全解锁时显示）",
        "type": "single_choice",
        "options": [
            {
                "value": ch,
                "label": (f"{ch} (最高进阶 {max_by_char[ch]})" if ch in max_by_char else ch),
            }
            for ch in choices["character_choices"]
        ],
        "default": choices["default_rules"]["character"],
    }
    q_ascension = {
        "id": "ascension",
        "question": "请选择进阶等级（按当前存档已解锁上限）",
        "type": "single_choice",
        "options": [
            {"value": asc, "label": f"进阶 {asc}" if asc != "MAX" else f"MAX (当前最高 {choices['max_ascension']})"}
            for asc in choices["ascension_choices"]
        ],
        "default": choices["default_rules"]["ascension"],
    }

    if in_progress_run:
        questions = [q_run_mode, q_combat_mode]
        instruction = (
            "A run is already in progress. Ask the user via single-choice questions (radio/select) to choose: "
            "1) 运行模式 (run_mode), 2) 战斗接管模式 (combat_mode)."
        )
    else:
        questions = [q_run_mode, q_game_mode, q_combat_mode, q_character, q_ascension]
        instruction = (
            "Ask the user via single-choice questions (radio/select) to choose: "
            "1) 运行模式 (run_mode), 2) 游戏内模式 (game_mode & combat_mode), 3) 角色 (character), 4) 进阶 (ascension). "
            "ONLY list unlocked options from `unlocked_capabilities`; do NOT show locked game modes or RANDOM_CHARACTER if not unlocked."
        )

    return {
        "status": "YIELD_FOR_AGENT",
        "yield_type": "RUN_SETUP_PROMPT",
        "screen_type": str((state or {}).get("state_type") or "menu"),
        "in_progress_run": bool(in_progress_run),
        "prompt_instruction": instruction,
        "single_choice_questions": questions,
        "unlocked_capabilities": choices,
    }

def _extract_menu_option_names(raw_options: Any) -> List[str]:
    names: List[str] = []
    for o in (raw_options or []):
        if isinstance(o, dict):
            nm = str(o.get("name") or o.get("id") or "").strip().lower()
        else:
            nm = str(o or "").strip().lower()
        if nm:
            names.append(nm)
    return names



def restore_run_history_from_cache(session_cache: Optional[SessionCache]) -> bool:
    """Restores persisted run_history fields from SessionCache across CLI processes."""
    if session_cache is None or not hasattr(session_cache, "load_run_state"):
        return False
    snap = session_cache.load_run_state()
    if not snap:
        return False
    for k in PERSISTENT_RUN_STATE_KEYS:
        if k in snap:
            val = snap[k]
            cur_val = run_history.get(k)
            if cur_val not in (None, "", False, [], {}, -1) and k in (
                "model_version", "autonomy_mode", "combat_mode", "game_mode",
                "target_game_mode", "target_character", "target_ascension", "setup_confirmed"
            ):
                continue
            if isinstance(val, list):
                run_history[k] = list(val)
            elif isinstance(val, dict):
                run_history[k] = dict(val)
            else:
                run_history[k] = val
    return True


def save_run_history_to_cache(session_cache: Optional[SessionCache], save: bool = True) -> None:
    """Persists critical run_history telemetry into SessionCache for next CLI process."""
    if session_cache is None or not hasattr(session_cache, "save_run_state"):
        return
    snap: Dict[str, Any] = {}
    for k in PERSISTENT_RUN_STATE_KEYS:
        if k in run_history:
            val = run_history[k]
            if isinstance(val, list):
                snap[k] = list(val)
            elif isinstance(val, dict):
                snap[k] = dict(val)
            elif isinstance(val, set):
                snap[k] = sorted(val)
            else:
                snap[k] = val
    session_cache.save_run_state(snap, save=save)


def _clear_transient_checkpoint_ui_flags() -> None:
    """Clears per-floor UI popup/skip state when reloading a run checkpoint via Continue."""
    run_history["entered_card_reward_screen"] = False
    run_history["last_claimed_card_items_count"] = None
    run_history["skipped_card_rewards_count"] = 0
    run_history["skipped_card_rewards_floor"] = -1
    run_history["skipped_card_on_floor"] = -1
    run_history["skipped_potion_on_floor"] = -1
    run_history["skipped_special_card_floor"] = -1
    run_history["current_pack_rerolled"] = False


def _restore_if_cold_process(session_cache: Optional[SessionCache]) -> None:
    is_cold = (
        not run_history.get("character")
        and not run_history.get("tracked_deck")
        and not run_history.get("events")
    )
    if is_cold:
        restore_run_history_from_cache(session_cache)


def sync_run_history_from_state(
    state: Dict[str, Any],
    session_cache: Optional[SessionCache] = None,
) -> str:
    """Synchronizes in-memory run_history and SessionCache seed with live game state."""
    run_data = state.get("run", {}) or {}
    raw_seed = str(run_data.get("seed") or state.get("seed") or "").strip()

    if raw_seed and session_cache is not None:
        prev_cache_seed = session_cache.run_seed
        run_hist_seed = run_history.get("seed", "")
        if (run_hist_seed and run_hist_seed != raw_seed) or (
            prev_cache_seed
            and prev_cache_seed != raw_seed
            and not (run_history.get("character") and run_history.get("last_alive_hp"))
        ):
            reset_run_history(preserve_config=True)
            _cleanup_act_handoff_file(session_cache)
            session_cache.sync_seed(raw_seed)
        else:
            session_cache.sync_seed(raw_seed)

    _restore_if_cold_process(session_cache)

    if run_data:
        prev_act_rh = run_history.get("act")
        new_act_rh = run_data.get("act", prev_act_rh or 1)
        if prev_act_rh is not None and run_data.get("act") is not None and int(new_act_rh) != int(prev_act_rh):
            run_history["act_boss"] = ""
            run_history["act_bosses"] = []
            run_history["act_encounter_model"] = None
            run_history["upcoming_pool_profile"] = None
        run_history["act"] = new_act_rh
        run_history["floor"] = run_data.get("floor", run_history.get("floor", 0))
        if isinstance(run_data.get("act_encounter_model"), dict):
            run_history["act_encounter_model"] = run_data["act_encounter_model"]
            _bid_str = str(run_data.get("build_id") or run_history.get("game_version") or "")
            _compiled_pool = monster_engine.compile_upcoming_pool_profile(
                run_data["act_encounter_model"],
                build_id=_bid_str,
            )
            if _compiled_pool is not None:
                run_history["upcoming_pool_profile"] = _compiled_pool
                _rc = run_history.get("route_context")
                if isinstance(_rc, dict):
                    _rc["upcoming_pool_profile"] = _compiled_pool
                _seen_mw = run_history.setdefault("_logged_model_warnings", set())
                if not isinstance(_seen_mw, set):
                    _seen_mw = set()
                    run_history["_logged_model_warnings"] = _seen_mw
                for _mw in (_compiled_pool.get("model_warnings") or ()):
                    _mw_key = (int(new_act_rh or 0), str(_mw))
                    if _mw_key not in _seen_mw:
                        _seen_mw.add(_mw_key)
                        log(f"[MODEL WARNING] {_mw}")
        if run_data.get("ascension") is not None:
            try:
                run_history["ascension"] = int(run_data["ascension"])
            except Exception:
                pass
        if run_data.get("game_mode"):
            run_history["game_mode"] = str(run_data["game_mode"]).strip().lower()
        if run_data.get("build_id"):
            run_history["game_version"] = str(run_data["build_id"]).strip()

    if str(state.get("state_type") or "").lower() == "event":
        ev_obj = state.get("event") if isinstance(state.get("event"), dict) else {}
        ev_id = str(ev_obj.get("event_id") or ev_obj.get("id") or state.get("event_id") or "").upper()
        ev_title = str(ev_obj.get("event_name") or ev_obj.get("title") or state.get("title") or "").upper()
        if "THE_ARCHITECT" in ev_id or "THE ARCHITECT" in ev_title:
            run_history["seen_architect"] = True
    cur_act = int(run_history.get("act") or 1)
    if int(run_history.get("last_acknowledged_act") or 0) <= 0:
        run_history["last_acknowledged_act"] = cur_act

    seed = raw_seed or str(run_history.get("seed") or "").strip()
    if seed:
        run_history["seed"] = seed

    player = state.get("player", {}) or {}
    master_deck = player.get("deck") or state.get("deck") or []
    if player and not run_history["character"]:
        char_name = player.get("character", "Random")
        run_history["character"] = char_name
        run_history["start_time"] = time.strftime("%Y-%m-%d %H:%M")
        init_tracked_deck(char_name)

        for r in player.get("relics", []):
            rid = str(r.get("id", "")).upper()
            if rid in ANCIENT_STARTING_RELIC_IDS:
                run_history["ancient_choice"] = r.get("name", rid)

        if master_deck:
            run_history["tracked_deck"] = list(master_deck)
        all_known_cards = master_deck if master_deck else (
            player.get("hand", [])
            + player.get("draw_pile", [])
            + player.get("discard_pile", [])
            + player.get("exhaust_pile", [])
        )
        token_and_curse_ids = set(STATUS_AND_CURSE_IDS) | {
            "SHIV", "SOVEREIGN_BLADE", "SOUL", "SWEEPING_GAZE", "ASCENDERS_BANE",
        }
        for c in all_known_cards:
            cname = c.get("name", "")
            cid = str(c.get("id", "")).upper().replace("CARD.", "").strip()
            ctype = c.get("type", "")
            if ctype in ("Status", "Curse") or cid in token_and_curse_ids:
                continue
            if (
                cname
                and cname not in STARTER_CARD_NAMES
                and not cid.startswith(("STRIKE_", "DEFEND_"))
                and cname not in run_history["picked_cards"]
            ):
                run_history["picked_cards"].append(cname)

        gv = run_history.get("game_version") or get_game_version()
        if gv:
            run_history["game_version"] = gv
        rm_disp = run_history.get("autonomy_mode") or "coach"
        gm_disp = run_history.get("game_mode") or run_history.get("target_game_mode") or "standard"
        cm_disp = ("manual (ooc_only)" if rm_disp == "ooc_only" else (run_history.get("combat_mode") or "smart"))
        asc_disp = run_history.get("ascension")
        asc_txt = str(asc_disp) if asc_disp is not None else str(run_history.get("target_ascension") if run_history.get("target_ascension") is not None else "unknown")
        model_disp = run_history.get("model_version") or "unknown"
        log(
            f"[Game Version: {gv or 'unknown'}] [Model: {model_disp}] [RunMode: {rm_disp} | InGameMode: {gm_disp} / 战斗:{cm_disp} | Ascension: {asc_txt}] "
            f"Run Identified: Character = {char_name}, Floor = {run_history['floor']}, "
            f"Ancient = {run_history.get('ancient_choice', 'None')}, Cards = {len(run_history['picked_cards'])}"
        )
    elif master_deck:
        # Refresh authoritative master_deck only when live state explicitly includes it
        run_history["tracked_deck"] = list(master_deck)
    if player.get("relics"):
        run_history["tracked_relics"] = list(player.get("relics") or [])
    if player.get("hp") is not None:
        try:
            cur_live_hp = int(player.get("hp") or 0)
            if cur_live_hp > 0:
                run_history["last_alive_hp"] = cur_live_hp
        except Exception:
            pass

    return seed


def _clear_stale_combat_transients(session_cache: Optional[SessionCache], state: Dict[str, Any]) -> None:
    """Clears per-combat potion/popup transient keys when truly outside of combat."""
    stype = str(state.get("state_type", "")).lower()
    if stype not in OUT_OF_COMBAT_SCREENS:
        return
    battle = state.get("battle") or {}
    in_active_battle = bool(battle.get("enemies")) or bool((state.get("card_reward") or {}).get("in_combat"))
    if in_active_battle:
        return

    run_history.pop("_potion_held_buckets", None)
    run_history.pop("_potion_held_rounds", None)
    run_history.pop("_harvest_encounter_sig", None)
    run_history["harvest_stall_turns"] = 0
    run_history["_harvest_last_stall_round"] = 0

    if session_cache is not None and hasattr(session_cache, "clear_combat_potion_decisions"):
        session_cache.clear_combat_potion_decisions(
            keep_active=False,
            clear_all_combat_transient=True,
            preserve_run_yields=True,
        )
    if stype in ("map", "game_over") and session_cache is not None and hasattr(session_cache, "consume_combat_decision"):
        session_cache.consume_combat_decision("ooc_state", "rerolled_pack_sigs")
        session_cache.consume_combat_decision("ooc_state", "sacrificed_pack_sigs")


def is_in_combat_context(state: Dict[str, Any]) -> bool:
    """Returns True when state represents an active battle or an in-combat popup."""
    if not isinstance(state, dict):
        return False
    stype = str(state.get("state_type") or "").lower()
    if stype in ("monster", "elite", "boss", "hand_select"):
        return True
    battle = state.get("battle") or {}
    enemies = battle.get("enemies") or []
    player = state.get("player") or {}
    if stype == "card_reward":
        cr = state.get("card_reward") or {}
        return bool(
            cr.get("in_combat")
            or any(int(e.get("hp") or 0) > 0 for e in enemies)
            or (battle.get("is_play_phase") is True)
        )
    if stype == "card_select":
        cs = state.get("card_select") or {}
        return bool(
            cs.get("in_combat")
            or state.get("battle")
            or player.get("hand")
            or player.get("draw_pile")
            or player.get("discard_pile")
        )
    return False


def _resolve_live_policy_tag() -> str:
    amode = str(run_history.get("autonomy_mode") or "").strip().lower()
    if amode == "ooc_only":
        return "live_ooc_human"
    cmode = str(run_history.get("combat_mode") or "smart").strip().lower() or "smart"
    return f"live_{cmode}"


def _update_combat_journal_snapshot(state: Dict[str, Any]) -> None:
    """
    Captures combat entry telemetry on frame 1 of combat, records heavy HP loss
    (`>= 10` HP) + held potion opportunity cost into `decision_journal` upon leaving combat,
    and emits structured `combat_outcome` JSONL telemetry (strictly isolated in tests).
    """
    stype = str(state.get("state_type") or "").lower()
    player = state.get("player") or {}
    battle = state.get("battle") or {}
    run_info = state.get("run") or {}
    enemies = battle.get("enemies") or []
    alive_enemies = [e for e in enemies if (e.get("hp") or 0) > 0]
    in_combat_screen = stype in ("monster", "elite", "boss")
    in_active_battle = bool(alive_enemies) or (in_combat_screen and bool(enemies))

    if in_combat_screen and in_active_battle:
        cur_act = int(run_history.get("act") or 1)
        cur_floor = int(run_history.get("floor") or 1)
        cur_round = max(1, int(battle.get("round") or 1))
        enc_sig = f"{cur_act}:{cur_floor}:{stype}:" + "|".join(
            f"{e.get('entity_id', e.get('name', ''))}:{int(e.get('max_hp') or 0)}"
            for e in enemies
        )
        snap = run_history.get("combat_entry_snapshot")
        if not isinstance(snap, dict) or snap.get("enc_sig") != enc_sig:
            enc_label = " & ".join(
                str(e.get("name") or e.get("entity_id") or "Monster")
                for e in (alive_enemies or enemies)
            )
            pots = [
                str(p.get("name") or p.get("id") or "").strip()
                for p in (player.get("potions") or [])
                if p and (p.get("name") or p.get("id"))
            ]
            enc_id = str(battle.get("encounter_id") or battle.get("encounter") or enc_label or "UNKNOWN")
            run_history["combat_entry_snapshot"] = {
                "enc_sig": enc_sig,
                "floor": cur_floor,
                "act": cur_act,
                "room_type": stype,
                "hp": int(player.get("hp") or 0),
                "max_hp": int(player.get("max_hp") or 0),
                "gold": int(player.get("gold") or 0),
                "encounter": enc_label or "Enemy",
                "encounter_id": enc_id,
                "enemies_snapshot": [
                    {
                        "entity_id": e.get("entity_id") or e.get("id") or e.get("name"),
                        "max_hp": int(e.get("max_hp") or e.get("hp") or 0),
                    }
                    for e in enemies
                    if isinstance(e, dict)
                ],
                "deck_snapshot": slim_deck_snapshot(get_current_deck(state)),
                "relics_snapshot": slim_relic_ids(player.get("relics") or run_history.get("tracked_relics")),
                "potions_before": slim_potion_ids(player.get("potions")),
                "held_potions": pots,
                "explicit_hold": False,
                "used_potion": False,
                "max_round": cur_round,
            }
        else:
            snap["max_round"] = max(int(snap.get("max_round") or 1), cur_round)
        return

    is_in_combat_popup = bool(enemies) or bool((state.get("card_reward") or {}).get("in_combat"))
    is_game_over = stype == "game_over"
    if (stype in OUT_OF_COMBAT_SCREENS and not is_in_combat_popup) or is_game_over:
        snap = run_history.get("combat_entry_snapshot")
        if isinstance(snap, dict):
            go_info = state.get("game_over") or {}
            victory_flag = bool(go_info.get("victory")) if is_game_over else False
            exit_hp = int(player.get("hp") or 0) if player.get("hp") is not None else (0 if (is_game_over and not victory_flag) else int(snap.get("hp") or 0))
            died_flag = bool(is_game_over and (not victory_flag or exit_hp <= 0))

            if not is_game_over and player.get("hp") is not None:
                hp_lost = int(snap.get("hp") or 0) - exit_hp
                if hp_lost >= 10:
                    room_label = {"monster": "Monster", "elite": "Elite", "boss": "Boss"}.get(
                        str(snap.get("room_type") or ""), "Combat"
                    )
                    exit_pots = [
                        str(p.get("name") or p.get("id") or "").strip()
                        for p in (player.get("potions") or [])
                        if p and (p.get("name") or p.get("id"))
                    ]
                    held_pots = exit_pots
                    if not held_pots and snap.get("held_potions") and (
                        snap.get("explicit_hold") or (not snap.get("used_potion") and "potions" not in player)
                    ):
                        held_pots = list(snap.get("held_potions") or [])
                    held_note = f" (held {', '.join(held_pots)})" if held_pots else ""
                    append_decision_journal(
                        f"F{snap.get('floor', run_history.get('floor', 1))} {room_label} {snap.get('encounter', 'Enemy')}: -{hp_lost} HP{held_note}"
                    )

            try:
                record_combat_outcome(
                    build_id=str(run_info.get("build_id") or run_history.get("game_version") or "unknown"),
                    seed=str(run_info.get("seed") or run_history.get("seed") or "UNKNOWN"),
                    character=str(player.get("character") or run_history.get("character") or "UNKNOWN"),
                    ascension=run_info.get("ascension") if run_info.get("ascension") is not None else run_history.get("ascension"),
                    policy_tag=_resolve_live_policy_tag(),
                    act=int(snap.get("act") or run_history.get("act") or 1),
                    floor=int(snap.get("floor") or run_history.get("floor") or 1),
                    room_type=str(snap.get("room_type") or "monster"),
                    encounter_id=str(snap.get("encounter_id") or snap.get("encounter") or "UNKNOWN"),
                    enemies=snap.get("enemies_snapshot") or [],
                    hp_before=int(snap.get("hp") or 0),
                    max_hp=int(snap.get("max_hp") or player.get("max_hp") or 75),
                    gold=int(snap.get("gold") or player.get("gold") or 0),
                    deck=snap.get("deck_snapshot") or [],
                    relics=snap.get("relics_snapshot") or [],
                    potions_before=snap.get("potions_before") or [],
                    hp_after=exit_hp,
                    potions_after=player.get("potions") if "potions" in player else None,
                    turns=int(snap.get("max_round") or 1),
                    died=died_flag,
                )
            except Exception:
                pass
            run_history["combat_entry_snapshot"] = None


def _extract_shop_gold(raw_yield: Dict[str, Any], state: Dict[str, Any]) -> int:
    manifest = raw_yield.get("shop_manifest") or {}
    if isinstance(manifest.get("player"), dict) and manifest["player"].get("gold") is not None:
        return int(manifest["player"]["gold"] or 0)
    if manifest.get("gold") is not None:
        return int(manifest["gold"] or 0)
    shop = state.get("shop") or {}
    if shop.get("gold") is not None:
        return int(shop.get("gold") or 0)
    return int((state.get("player") or {}).get("gold") or 0)


def _has_heavy_event_risk_or_deck_alteration(raw_yield: Dict[str, Any], state: Dict[str, Any]) -> Optional[str]:
    ev_obj = state.get("event") if isinstance(state.get("event"), dict) else {}
    ev_id = str(raw_yield.get("event_id") or ev_obj.get("event_id") or ev_obj.get("id") or "").upper()
    title = str(raw_yield.get("title") or ev_obj.get("event_name") or ev_obj.get("title") or "")
    desc = str(raw_yield.get("description") or ev_obj.get("body") or ev_obj.get("description") or "")
    options = raw_yield.get("options") or ev_obj.get("options") or []

    if "TINKER" in ev_id or "tinker time" in title.lower():
        return "Tinker Time custom card creation choice"

    combined_parts = [title, desc]
    for o in options:
        if isinstance(o, dict):
            combined_parts.append(str(o.get("title") or ""))
            combined_parts.append(str(o.get("description") or ""))
            if o.get("relic_name"):
                combined_parts.append(str(o.get("relic_name")))
    combined = " \n ".join(combined_parts).lower()

    if any(kw in combined for kw in ("pael's claw", "tanx's claws", "the gambit", "amalgamator", "sea glass", "touch of orobas")):
        return f"High-variance deck-rewriting event ({title or ev_id or 'Event'})"

    m_hp = re.search(r"lose\s+(\d+)\s+hp", combined)
    if m_hp and int(m_hp.group(1)) >= 15:
        return f"Heavy self-harm event option (lose {m_hp.group(1)} HP)"
    if re.search(r"lose\s+\d+%?\s*(?:of\s+)?(?:your\s+)?max\s+hp|lose\s+half", combined):
        return f"Max HP sacrifice event ({title or ev_id or 'Event'})"

    deck_mutations = ("transform", "remove a card", "remove 2 cards", "duplicate", "upgrade all", "combine", "fuse", "enchant all")
    if any(kw in combined for kw in deck_mutations):
        return f"Major deck-altering event ({title or ev_id or 'Event'})"

    return None


def compute_escalation_hint(
    raw_yield: Dict[str, Any],
    state: Dict[str, Any],
    autonomy_mode: str = "coach",
) -> Dict[str, Any]:
    """
    Implements the 5-tier human escalation protocol (`full_auto` / `coach` / `co_pilot` / `combat_only` / `ooc_only`).
    """
    mode = str(autonomy_mode or "coach").strip().lower()
    if mode not in VALID_AUTONOMY_MODES:
        mode = "coach"

    yield_type = str(raw_yield.get("yield_type") or "OUT_OF_COMBAT_DECISION")
    screen = str(raw_yield.get("screen_type") or state.get("state_type") or "")
    if yield_type == "RUN_SETUP_PROMPT":
        return {
            "should_consider_asking_user": True,
            "reason": "Startup configuration: ask user via single-choice questions for run_mode, game_mode, combat_mode, character, and ascension",
        }

    if screen == "menu" and yield_type == "OUT_OF_COMBAT_DECISION":
        return {
            "should_consider_asking_user": mode != "full_auto",
            "reason": "menu screen: confirm run_mode, unlocked game_mode, character, and ascension with user",
        }


    if mode == "full_auto":
        return {
            "should_consider_asking_user": False,
            "reason": "full_auto mode: autonomous run never escalates to user",
        }

    if mode == "co_pilot":
        is_ooc = yield_type in ("OUT_OF_COMBAT_DECISION", "ACT_TRANSITION")
        return {
            "should_consider_asking_user": is_ooc,
            "reason": (
                f"co_pilot mode: confirm out-of-combat strategic node ({screen or 'unknown'})"
                if is_ooc
                else "co_pilot mode: in-combat micro handled by Agent"
            ),
        }

    if mode == "combat_only":
        is_user_ooc = yield_type in ("USER_OUT_OF_COMBAT", "OUT_OF_COMBAT_DECISION", "ACT_TRANSITION")
        return {
            "should_consider_asking_user": is_user_ooc,
            "reason": (
                f"combat_only mode: user handles all out-of-combat decisions ({screen or 'unknown'})"
                if is_user_ooc
                else f"combat_only mode: in-combat decision handled by Agent ({yield_type})"
            ),
        }

    if mode == "ooc_only":
        if yield_type == "USER_IN_COMBAT":
            return {
                "should_consider_asking_user": True,
                "reason": f"ooc_only mode: user handles combat directly in game ({screen or 'unknown'})",
            }
        if yield_type in ("ACT_TRANSITION", "LOSS_RECAP_SUMMARY"):
            return {
                "should_consider_asking_user": False,
                "reason": f"ooc_only mode: {yield_type} handled by Agent",
            }
        # Out-of-combat screens fall through to coach watershed escalation rules

    if yield_type == "ACT_TRANSITION":
        return {
            "should_consider_asking_user": False,
            "reason": "coach mode: cross-act context compaction checkpoint handled by Agent",
        }

    if yield_type == "LOSS_RECAP_SUMMARY":
        return {
            "should_consider_asking_user": False,
            "reason": "coach mode: defeat causal recap written by Agent",
        }
    if yield_type == "COMBAT_TURN_PLAN":
        return {
            "should_consider_asking_user": False,
            "reason": f"{mode} mode: in-combat turn planning handled by Agent",
        }


    # coach mode: escalate only on high-variance watershed decisions
    if screen == "relic_select":
        act = int((state.get("run") or {}).get("act") or run_history.get("act") or 1)
        return {
            "should_consider_asking_user": True,
            "reason": f"Act {act} Boss/Relic choice with run-shaping impact",
        }

    if screen == "event":
        if raw_yield.get("is_ancient"):
            ev_name = raw_yield.get("title") or raw_yield.get("event_id") or "Ancient Relic"
            return {
                "should_consider_asking_user": True,
                "reason": f"Ancient Relic choice ({ev_name}) with high deck-altering variance",
            }
        risk_reason = _has_heavy_event_risk_or_deck_alteration(raw_yield, state)
        if risk_reason:
            return {
                "should_consider_asking_user": True,
                "reason": risk_reason,
            }

    if raw_yield.get("shop_degraded"):
        return {
            "should_consider_asking_user": True,
            "reason": "STS2_MCP BuildShopState HTTP 500: shop inventory unreadable; user may shop manually before leaving",
        }

    if screen in ("shop", "fake_merchant"):
        gold = _extract_shop_gold(raw_yield, state)
        if gold >= 200:
            return {
                "should_consider_asking_user": True,
                "reason": f"Large-budget shop ({gold} gold >= 200) with cross-category trade-offs",
            }

    if screen == "card_select":
        prompt_l = str(raw_yield.get("prompt") or "").lower()
        mode_l = str(raw_yield.get("screen_mode") or "").lower()
        target_cnt = int(raw_yield.get("target_count") or 1)
        if any(kw in prompt_l or kw in mode_l for kw in ("transform", "combine", "fuse", "sea glass", "tanx", "amalgamator")) and (
            target_cnt >= 2 or raw_yield.get("is_up_to")
        ):
            return {
                "should_consider_asking_user": True,
                "reason": f"Multi-card deck rewrite selection ({raw_yield.get('prompt') or mode_l})",
            }

    return {
        "should_consider_asking_user": False,
        "reason": "coach mode: routine decision within autonomous Agent threshold",
    }


def build_required_response_schema(
    yield_type: str,
    screen_type: Optional[str] = None,
    raw_yield: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Describes the structured JSON payload expected via `autoplay.py inject --payload`."""
    yt = str(yield_type or "")
    st = str(screen_type or "")

    if yt == "RUN_SETUP_PROMPT":
        return {
            "type": "RUN_SETUP_PROMPT",
            "options": [
                {
                    "run_mode": "coach | full_auto | co_pilot | combat_only | ooc_only",
                    "game_mode": "standard (unlocked modes only)",
                    "combat_mode": "smart | full_ai | heuristic",
                    "character": "<unlocked character id>",
                    "ascension": "MAX | 0..max",
                    "model": "<your exact model version>",
                }
            ],
        }
    if yt == "USER_IN_COMBAT":
        return {
            "type": "USER_IN_COMBAT",
            "screen_type": st,
            "note": "User plays combat directly in the game client, then resume with `autoplay.py step --mode ooc_only` (or wait with `--wait-combat`).",
            "options": [{"decision": "resume"}],
        }
    if yt == "USER_OUT_OF_COMBAT":
        return {
            "type": "USER_OUT_OF_COMBAT",
            "screen_type": st,
            "note": "User performs out-of-combat actions directly in the game client, then resume with `autoplay.py step --mode combat_only` (or wait with `--wait-ooc`).",
            "options": [{"decision": "resume"}],
        }
    if yt == "COMBAT_TURN_PLAN":
        return {
            "type": "COMBAT_TURN_PLAN",
            "options": [
                {"accept_advisor": True},
                {
                    "plan": [
                        {"action": "use_potion", "slot": 0, "target_id": "<optional enemy_id>"},
                        {
                            "action": "play_card",
                            "card_id": "CARD_ID",
                            "upgraded": False,
                            "enchantment": None,
                            "target_id": "<optional enemy_id>",
                        },
                        {"action": "end_turn", "force": False},
                    ]
                },
            ],
        }
    if yt == "COMBAT_JIT_PRICING":
        return {
            "type": "COMBAT_JIT_PRICING",
            "examples": [
                {
                    "card_scalars": {
                        "CARD_ID": {
                            "dmg_delta": 0.0,
                            "blk_delta": 0.0,
                            "energy_delta": 0.0,
                            "utility_delta": 8.0,
                            "blk_per_rem_non_atk": 0.0,
                            "context_sensitive": False,
                        }
                    },
                    "enemy_statuses": {
                        "STATUS_CACHE_KEY": {
                            "target_priority_delta": 0.0,
                            "per_skill_enrage_dmg": 0.0,
                            "per_unblocked_hit_penalty": 0.0,
                            "avoid_kill_until_clear": 0.0,
                        }
                    },
                }
            ],
            "allowed_card_fields": sorted(COMBAT_JIT_SCALAR_KEYS | {"context_sensitive", "residual_text"}),
            "allowed_enemy_status_fields": sorted(ENEMY_JIT_SCALAR_KEYS | {"context_sensitive"}),
        }
    if yt == "POTION_STOP_LOSS":
        return {
            "type": "POTION_STOP_LOSS",
            "options": [
                {"decision": "use", "slot": 0, "target": "<optional enemy_id>"},
                {"decision": "hold"},
            ],
        }
    if yt == "COMBAT_GENERATED_CARD_CHOICE":
        return {
            "type": "COMBAT_GENERATED_CARD_CHOICE",
            "options": [{"decision": "pick", "index": 0}, {"decision": "skip"}],
        }
    if yt in ("COMBAT_CARD_SELECT_DECISION", "COMBAT_HAND_SELECT_DECISION"):
        return {
            "type": yt,
            "options": [{"indices": [0]}, {"target_card_ids": ["CARD_ID"]}, {"decision": "confirm"}],
        }
    if yt == "ACT_TRANSITION":
        return {
            "type": "ACT_TRANSITION",
            "options": [
                {"decision": "ack", "act_note": "<optional 1-line act strategy memo>"},
                {"decision": "continue"},
            ],
        }
    if yt == "LOSS_RECAP_SUMMARY":
        return {
            "type": "LOSS_RECAP_SUMMARY",
            "max_reflection_chars": 300,
            "options": [
                {"model": "<your exact model version>", "reflection": "<<=300 chars causal summary: killer + key mistake + fix>"},
                {"decision": "skip", "model": "<your exact model version>"},
            ],
        }

    ooc_schemas = {
        "card_reward": [{"decision": "pick", "index": 0}, {"decision": "skip"}, {"decision": "reroll"}, {"decision": "sacrifice"}],
        "shop": [{"shop_plan": [{"action": "use_potion", "slot": 0}, {"action": "buy_relic", "index": 0}, {"action": "remove_card", "index": 8, "target_card_id": "CLUMSY"}, {"action": "leave_shop"}]}],
        "fake_merchant": [{"index": 0}, {"action": "use_potion", "slot": 0}, {"decision": "leave_shop"}],
        "rest_site": [{"decision": "rest"}, {"decision": "smith", "target_card_id": "CARD_ID"}, {"decision": "cook", "target_card_ids": ["CARD_A", "CARD_B"]}, {"decision": "dig"}, {"decision": "lift"}, {"decision": "kindle"}, {"decision": "clone"}, {"decision": "hatch"}, {"decision": "evolve"}, {"decision": "restore"}, {"option_index": 0}, {"decision": "proceed"}],
        "map": [{"node_index": 0}],
        "event": [{"option_index": 0, "target_card_ids": ["<optional follow-up card_id>"]}],
        "bundle_select": [{"bundle_index": 0}],
        "card_select": [{"target_card_ids": ["CARD_ID"]}, {"indices": [0]}, {"indices": []}, {"decision": "confirm"}],
        "relic_select": [{"relic_index": 0}, {"decision": "skip"}],
        "menu": [
            {"decision": "start_run", "character": "RANDOM_CHARACTER | IRONCLAD | SILENT | DEFECT | REGENT | NECROBINDER | FOOL", "model": "<your exact model version>"},
            {"decision": "continue", "model": "<your exact model version>"},
            {"decision": "quit"},
        ],
        "popup": [
            {"decision": "yes"},
            {"decision": "no"},
        ],
    }
    if st == "map" and isinstance(raw_yield, dict) and isinstance(raw_yield.get("route_outlook"), list):
        map_opts = [
            {"node_index": int(o["option_idx"])}
            for o in raw_yield["route_outlook"]
            if isinstance(o, dict) and o.get("option_idx") is not None
        ]
        if map_opts:
            return {
                "type": "OUT_OF_COMBAT_DECISION",
                "screen_type": st,
                "options": map_opts,
            }

    return {
        "type": "OUT_OF_COMBAT_DECISION",
        "screen_type": st,
        "options": ooc_schemas.get(st, [{"decision": "pick", "index": 0}]),
    }


def _is_default_cache_path(session_cache: Optional[SessionCache]) -> bool:
    if session_cache is None or not getattr(session_cache, "cache_path", None):
        return True
    default_cache = os.path.abspath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), ".session_cache.json")
    )
    return os.path.abspath(session_cache.cache_path) == default_cache


def _handoff_file_path_for_cache(session_cache: Optional[SessionCache]) -> str:
    if session_cache is not None and getattr(session_cache, "cache_path", None):
        base_dir = os.path.dirname(os.path.abspath(session_cache.cache_path))
    else:
        base_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_dir, ".sts2_act_handoff.md")


def _should_write_handoff_file(session_cache: Optional[SessionCache], is_mock: bool = False) -> bool:
    return (not is_mock) or (not _is_default_cache_path(session_cache))


def _cleanup_act_handoff_file(session_cache: Optional[SessionCache], is_mock: bool = False) -> None:
    if is_mock and _is_default_cache_path(session_cache):
        return
    path = _handoff_file_path_for_cache(session_cache)
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def _slim_deck_profile_for_context(dp: Any) -> Any:
    if not isinstance(dp, dict):
        return dp
    out = {k: v for k, v in dp.items() if k not in ("non_starter_counts", "relic_names")}
    if isinstance(out.get("relics"), list):
        slim_relics = []
        for r in out["relics"]:
            if isinstance(r, dict):
                item = {"id": r.get("id"), "name": r.get("name")}
                if r.get("counter") is not None:
                    item["counter"] = r["counter"]
                slim_relics.append(item)
            else:
                slim_relics.append(r)
        out["relics"] = slim_relics
    return out


def _slim_combat_context(cctx: Any) -> Any:
    if not isinstance(cctx, dict):
        return cctx
    out = dict(cctx)
    if isinstance(out.get("hand"), list):
        out["hand"] = [
            {k: v for k, v in c.items() if k != "keywords"} if isinstance(c, dict) else c
            for c in out["hand"]
        ]
    if isinstance(out.get("enemies"), list):
        slim_en = []
        for e in out["enemies"]:
            if isinstance(e, dict):
                ec = dict(e)
                for sk in ("status", "statuses", "powers"):
                    if isinstance(ec.get(sk), list):
                        ec[sk] = [
                            {k: v for k, v in s.items() if k != "keywords"} if isinstance(s, dict) else s
                            for s in ec[sk]
                        ]
                slim_en.append(ec)
            else:
                slim_en.append(e)
        out["enemies"] = slim_en
    return out


def build_act_handoff_summary(
    state: Optional[Dict[str, Any]] = None,
    session_cache: Optional[SessionCache] = None,
    deck_profile: Optional[Dict[str, Any]] = None,
    act_note: Optional[str] = None,
    to_act: Optional[int] = None,
) -> str:
    """
    Builds a compact, harness-agnostic (< ~650 chars) cross-Act strategic handoff capsule
    for Subagent-per-Act handoffs or host context compaction across omp/Claude Code/Codex/Antigravity.
    """
    st = state if isinstance(state, dict) else {}
    player = st.get("player") or {}
    run_data = st.get("run") or {}
    seed = str(run_data.get("seed") or st.get("seed") or run_history.get("seed") or (getattr(session_cache, "run_seed", "") if session_cache else "") or "UNKNOWN")
    char = str(player.get("character") or run_history.get("character") or "Unknown")
    asc = run_data.get("ascension") if run_data.get("ascension") is not None else run_history.get("ascension")
    cur_act = int(to_act or run_data.get("act") or run_history.get("act") or 1)
    floor = int(run_data.get("floor") or run_history.get("floor") or 1)
    hp = player.get("hp")
    max_hp = player.get("max_hp")
    gold = player.get("gold")
    autonomy = str(run_history.get("autonomy_mode") or "coach")
    combat_mode = str(run_history.get("combat_mode") or "smart")
    game_mode = str(run_history.get("game_mode") or run_history.get("target_game_mode") or "standard")
    model_ver = _clean_model_version(run_history.get("model_version")) or ""

    dp = deck_profile
    if dp is None:
        dp = compile_deck_profile(
            get_current_deck(st) if st else get_current_deck(),
            relics=player.get("relics") or run_history.get("tracked_relics"),
            character=char,
        )
    relics_str = ", ".join(dp.get("relic_names") or []) or "None"
    potions_raw = player.get("potions") or []
    pots_str = ", ".join(
        str(p.get("name") or p.get("id") or "") for p in potions_raw if isinstance(p, dict)
    ) or "None"
    cards_str = ", ".join(dp.get("non_starter_cards") or []) or "Starter only"
    asc_disp = f"A{asc}" if asc is not None else "A?"
    hp_disp = f"{hp}/{max_hp}" if hp is not None and max_hp is not None else "?"
    gold_disp = f"{gold}g" if gold is not None else "?g"

    lines = [
        f"[STS2 ACT {cur_act} HANDOFF] {char} {asc_disp} | Seed={seed} | Mode={autonomy}/{combat_mode}/{game_mode}" + (f" | Model={model_ver}" if model_ver else ""),
        f"State: Act {cur_act} F{floor} | HP {hp_disp} | Gold {gold_disp} | Potions: {pots_str} | Relics: {relics_str}",
        f"Deck ({dp.get('total_cards', 0)}, avgCost={dp.get('avg_cost', 0)}): Atk={dp.get('attack_count', 0)} Blk={dp.get('block_count', 0)} Pow={dp.get('power_count', 0)} Draw={dp.get('draw_cards', 0)} E={dp.get('energy_cards', 0)} | Non-Starter: {cards_str}",
    ]
    digests = list(run_history.get("act_digests") or [])
    for d in digests:
        if not isinstance(d, dict):
            continue
        note = str(act_note if (act_note and d.get("act") == cur_act - 1) else (d.get("agent_note") or "")).strip()
        hl = "; ".join(str(x) for x in (d.get("highlights") or [])[-4:])
        seg = f"Act{d.get('act')} end {d.get('end_hp')}/{d.get('max_hp')}HP {d.get('gold')}g"
        if note:
            seg += f" | Note: {note}"
        if hl:
            seg += f" | Key: {hl}"
        lines.append(seg)
    if act_note and not any(isinstance(d, dict) and d.get("act") == cur_act - 1 for d in digests):
        lines.append(f"ActNote: {act_note}")
    journal = list(run_history.get("decision_journal") or [])
    cursor = int(run_history.get("_journal_digest_cursor", 0) or 0)
    recent_j = (journal[cursor:] if 0 <= cursor < len(journal) else journal)[-5:]
    if recent_j:
        lines.append("Recent: " + " ; ".join(recent_j))
    lines.append(f"Resume: python3 autoplay.py step --mode {autonomy} --combat-mode {combat_mode}")
    return "\n".join(lines)


def _write_act_handoff_file(
    summary: str,
    session_cache: Optional[SessionCache],
    is_mock: bool = False,
) -> Optional[str]:
    if not summary or not _should_write_handoff_file(session_cache, is_mock=is_mock):
        return None
    path = _handoff_file_path_for_cache(session_cache)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fp:
            fp.write(summary.strip() + "\n")
        return path
    except Exception:
        return None


def build_yield_envelope(
    raw_yield: Dict[str, Any],
    state: Dict[str, Any],
    autonomy_mode: str = "coach",
    steps_executed: int = 0,
    combat_mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Formats any engine YIELD_FOR_AGENT payload into the standardized M4 CLI envelope."""
    mode = str(autonomy_mode or "coach").strip().lower()
    if mode not in VALID_AUTONOMY_MODES:
        mode = "coach"
    yield_type = str(raw_yield.get("yield_type") or "OUT_OF_COMBAT_DECISION")
    screen_type = str(raw_yield.get("screen_type") or state.get("state_type") or "")

    if yield_type in ("USER_OUT_OF_COMBAT", "USER_IN_COMBAT"):
        state_context: Dict[str, Any] = {
            "screen_type": screen_type,
            "state_type": state.get("state_type", ""),
            "act": run_history.get("act", 1),
            "floor": run_history.get("floor", 1),
        }
        if run_history.get("seed"):
            state_context["seed"] = run_history["seed"]
        if raw_yield.get("menu_screen") is not None:
            state_context["menu_screen"] = raw_yield.get("menu_screen")
        if raw_yield.get("message"):
            state_context["message"] = raw_yield.get("message")
    else:
        state_context = {
            k: v for k, v in raw_yield.items() if k not in ("status", "yield_type")
        }
        if "deck_profile" in state_context:
            state_context["deck_profile"] = _slim_deck_profile_for_context(state_context["deck_profile"])
        if "combat_context" in state_context:
            state_context["combat_context"] = _slim_combat_context(state_context["combat_context"])
        state_context.setdefault("state_type", state.get("state_type", ""))
        state_context.setdefault("act", run_history.get("act", 1))
        state_context.setdefault("floor", run_history.get("floor", 1))
        if run_history.get("seed"):
            state_context.setdefault("seed", run_history["seed"])

    eff_combat_mode = str(combat_mode or raw_yield.get("combat_mode") or _resolve_combat_mode(None, None)).strip().lower()
    if eff_combat_mode not in INTERNAL_COMBAT_MODES:
        eff_combat_mode = "smart"

    return {
        "status": "YIELD_FOR_AGENT",
        "yield_type": yield_type,
        "autonomy_mode": mode,
        "combat_mode": eff_combat_mode,
        "screen_type": screen_type,
        "escalation_hint": compute_escalation_hint(raw_yield, state, autonomy_mode=mode),
        "state_context": state_context,
        "required_response_schema": build_required_response_schema(yield_type, screen_type, raw_yield=raw_yield),
        "steps_executed": steps_executed,
    }


def _normalize_game_mode_option(gm_val: Any) -> str:
    gm = str(gm_val or "standard").strip().lower()
    if gm in VALID_GAME_MODES or gm == "continue":
        return gm
    return "standard"


def _normalize_ascension_option(asc_val: Any) -> Optional[Any]:
    if asc_val is None or asc_val == "":
        return None
    s = str(asc_val).strip().upper()
    if s == "MAX":
        return "MAX"
    try:
        return max(0, int(s))
    except Exception:
        return None


def start_new_run(
    state=None,
    api_post_fn=None,
    character: str = "RANDOM_CHARACTER",
    clear_cache: Optional[SessionCache] = None,
    model_version: Optional[str] = None,
    combat_mode: Optional[str] = None,
    autonomy_mode: Optional[str] = None,
    game_mode: Optional[str] = None,
    ascension: Optional[Any] = None,
):
    api_post = api_post_fn or _default_api_post
    _should_sleep = api_post is _default_api_post
    menu_screen = str((state or {}).get("menu_screen") or "").lower()
    options = _extract_menu_option_names((state or {}).get("options", []))
    preserved_model = (
        _clean_model_version(model_version)
        or _clean_model_version(run_history.get("model_version"))
        or _clean_model_version(os.environ.get("STS2_AI_MODEL"))
    )
    raw_cm = str(combat_mode or run_history.get("combat_mode") or "").strip().lower()
    preserved_combat_mode = raw_cm if raw_cm in INTERNAL_COMBAT_MODES else ""
    raw_am = str(autonomy_mode or run_history.get("autonomy_mode") or "").strip().lower()
    preserved_autonomy_mode = raw_am if raw_am in VALID_AUTONOMY_MODES else ""
    raw_gm = str(game_mode or run_history.get("target_game_mode") or run_history.get("game_mode") or "standard").strip().lower()
    preserved_game_mode = raw_gm if raw_gm in VALID_GAME_MODES else "standard"
    preserved_asc = _normalize_ascension_option(ascension if ascension is not None else run_history.get("target_ascension"))
    preserved_setup_confirmed = bool(run_history.get("setup_confirmed"))
    preserved_char_target = str(character or run_history.get("target_character") or "RANDOM_CHARACTER")

    if "continue" in options and str(game_mode or "").strip().lower() == "continue":
        _clear_transient_checkpoint_ui_flags()
        if preserved_model:
            run_history["model_version"] = preserved_model
        if preserved_combat_mode:
            run_history["combat_mode"] = preserved_combat_mode
        if preserved_autonomy_mode:
            run_history["autonomy_mode"] = preserved_autonomy_mode
        res = api_post({"action": "menu_select", "option": "continue"})
        log(f"Resuming saved run from menu (continue): {res.get('status')}")
        if _should_sleep:
            time.sleep(1.5)
        return

    reset_run_history(preserve_config=True)
    if clear_cache is not None:
        if hasattr(clear_cache, "clear_run_state"):
            clear_cache.clear_run_state(clear_seed=True)
        if hasattr(clear_cache, "clear_combat_potion_decisions"):
            clear_cache.clear_combat_potion_decisions(keep_active=False, clear_all_combat_transient=True, clear_ooc=True)
    run_history["game_mode"] = preserved_game_mode
    run_history["target_game_mode"] = preserved_game_mode
    run_history["target_character"] = preserved_char_target
    run_history["setup_confirmed"] = preserved_setup_confirmed
    if preserved_asc is not None:
        run_history["target_ascension"] = preserved_asc
        if isinstance(preserved_asc, int):
            run_history["ascension"] = preserved_asc
    if preserved_model:
        run_history["model_version"] = preserved_model
    if preserved_combat_mode:
        run_history["combat_mode"] = preserved_combat_mode
    if preserved_autonomy_mode:
        run_history["autonomy_mode"] = preserved_autonomy_mode
    if clear_cache is not None and hasattr(clear_cache, "save_run_state"):
        save_run_history_to_cache(clear_cache)

    char_opt = _normalize_character_option(character)
    if char_opt == "RANDOM_CHARACTER" and state and state.get("random_character_unlocked") is False:
        st_chars = [c.get("id") for c in (state.get("characters") or []) if isinstance(c, dict) and not c.get("locked") and c.get("id")]
        char_opt = _normalize_character_option(st_chars[0]) if st_chars else "IRONCLAD"

    def _apply_asc_if_set():
        if preserved_game_mode == "dread" or menu_screen == "dread":
            return
        if preserved_asc == "MAX":
            asc_res = api_post({"action": "menu_select", "option": "ascension_max"})
            if isinstance(asc_res, dict) and asc_res.get("status") == "error":
                log(f"[WARNING] ascension_max error: {asc_res}")
            if _should_sleep:
                time.sleep(0.25)
        elif isinstance(preserved_asc, int):
            asc_res = api_post({"action": "menu_select", "option": f"ascension_{preserved_asc}", "ascension": preserved_asc})
            if isinstance(asc_res, dict) and asc_res.get("status") == "error":
                log(f"[WARNING] ascension_{preserved_asc} error: {asc_res}")
            if _should_sleep:
                time.sleep(0.25)

    def _mark_embark_in_flight(embark_res):
        if isinstance(embark_res, dict) and embark_res.get("status") == "ok":
            run_history["_embark_in_flight"] = {"ts": time.monotonic(), "polls": 0}

    if menu_screen in ("daily_run", "daily"):
        res2 = api_post({"action": "menu_select", "option": "embark"})
        log(f"Embarked on daily run: {res2.get('status')}")
        _mark_embark_in_flight(res2)
        if _should_sleep:
            time.sleep(1.5)
        return

    if menu_screen in ("character_select", "custom_run", "blitz", "dread"):
        res1 = api_post({"action": "menu_select", "option": char_opt})
        log(f"Selected Character ({char_opt}): {res1.get('status')}")
        if _should_sleep:
            time.sleep(0.5)
        _apply_asc_if_set()
        res2 = api_post({"action": "menu_select", "option": "embark"})
        log(f"Embarked on run: {res2.get('status')}")
        _mark_embark_in_flight(res2)
        if _should_sleep:
            time.sleep(1.5)
        return
    log(f"Initiating new run from menu (game_mode={preserved_game_mode}, character={char_opt}, ascension={preserved_asc})...")
    if menu_screen != "singleplayer":
        if "abandon_run" in options and "singleplayer" not in options:
            ab_res = api_post({"action": "menu_select", "option": "abandon_run"})
            log(f"Abandoning previous saved run before starting new run -> {ab_res.get('status')}")
            if _should_sleep:
                time.sleep(0.5)
            if isinstance(ab_res, dict) and ab_res.get("status") == "error":
                log(f"[WARNING] abandon_run error: {ab_res}")
                return
            yes_res = api_post({"action": "menu_select", "option": "yes"})
            log(f"Confirmed abandon_run -> {yes_res.get('status')}")
            if _should_sleep:
                time.sleep(0.6)
            if isinstance(yes_res, dict) and yes_res.get("status") == "error":
                log(f"[WARNING] confirm abandon_run error: {yes_res}")
                return
        sp_res = api_post({"action": "menu_select", "option": "singleplayer"})
        if isinstance(sp_res, dict) and sp_res.get("status") == "error":
            log(f"[WARNING] singleplayer menu_select error: {sp_res}")
            return
        if _should_sleep:
            time.sleep(0.6)
    gm_res = api_post({"action": "menu_select", "option": preserved_game_mode})
    if isinstance(gm_res, dict) and gm_res.get("status") == "error":
        log(f"[WARNING] {preserved_game_mode} menu_select error: {gm_res}")
        return
    if _should_sleep:
        time.sleep(0.6)
    if preserved_game_mode == "daily":
        res2 = api_post({"action": "menu_select", "option": "embark"})
        log(f"Embarked on daily run: {res2.get('status')}")
        _mark_embark_in_flight(res2)
        run_history["target_character"] = None
        run_history["target_game_mode"] = None
        if _should_sleep:
            time.sleep(1.5)
        return
    res1 = api_post({"action": "menu_select", "option": char_opt})
    log(f"Selected Character ({char_opt}): {res1.get('status')}")
    if _should_sleep:
        time.sleep(0.6)
    _apply_asc_if_set()
    res2 = api_post({"action": "menu_select", "option": "embark"})
    log(f"Embarked on run: {res2.get('status')}")
    _mark_embark_in_flight(res2)
    run_history["target_character"] = None
    run_history["target_game_mode"] = None
    if _should_sleep:
        time.sleep(1.5)
def _archive_act_digest(act_num: int, state: Dict[str, Any]) -> Dict[str, Any]:
    """Archives an end-of-act summary snapshot into `run_history['act_digests']` idempotently."""
    digests = run_history.setdefault("act_digests", [])
    existing = next((d for d in digests if d.get("act") == act_num), None)
    if existing is not None:
        return existing
    player = state.get("player") or {}
    deck = get_current_deck(state)
    char = player.get("character", run_history.get("character", ""))
    deck_profile = compile_deck_profile(deck, relics=player.get("relics"), character=char)
    journal = list(run_history.get("decision_journal") or [])
    cursor = int(run_history.get("_journal_digest_cursor", 0) or 0)
    highlights = journal[cursor:] if 0 <= cursor <= len(journal) else journal[-8:]
    digest_entry = {
        "act": act_num,
        "end_hp": int(player.get("hp") or 0),
        "max_hp": int(player.get("max_hp") or 0),
        "gold": int(player.get("gold") or 0),
        "deck_size": int(deck_profile.get("total_cards") or len(deck)),
        "key_cards": list(deck_profile.get("non_starter_cards") or run_history.get("picked_cards") or []),
        "highlights": highlights,
    }
    digests.append(digest_entry)
    return digest_entry


def _resolve_game_over_victory(state: Dict[str, Any], run_hist: Optional[Dict[str, Any]] = None) -> Tuple[bool, int]:
    hp = int((state.get("player") or {}).get("hp") or 0)
    go_data = state.get("game_over") or {}
    if "is_victory" in go_data and go_data["is_victory"] is not None:
        return bool(go_data["is_victory"]), hp
    if "victory" in go_data and go_data["victory"] is not None:
        return bool(go_data["victory"]), hp
    if bool(go_data.get("was_abandoned")):
        return False, hp
    killed_by = str(go_data.get("killer") or go_data.get("killed_by") or "").strip().upper()
    if killed_by and killed_by not in ("NONE", "NONE.NONE"):
        return False, hp
    rh = run_hist if isinstance(run_hist, dict) else run_history
    if bool(rh.get("seen_architect")):
        return True, hp
    events_list = [str(ev).upper() for ev in (rh.get("events") or [])]
    if any("THE_ARCHITECT" in ev for ev in events_list):
        return True, hp
    journal_list = [str(j).upper() for j in (rh.get("decision_journal") or [])]
    if any("THE_ARCHITECT" in j for j in journal_list):
        return True, hp
    return (hp > 0), hp

def dispatch_state(
    state: Dict[str, Any],
    api_post_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    session_cache: Optional[SessionCache] = None,
    yield_for_agent: bool = True,
    auto_start: bool = False,
    character: Optional[str] = None,
    no_act_yield: bool = False,
    model_version: Optional[str] = None,
    combat_mode: Optional[str] = None,
    autonomy_mode: Optional[str] = None,
    game_mode: Optional[str] = None,
    ascension: Optional[Any] = None,
    api_get_profile_fn: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
    api_get_fn: Optional[Callable[[], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Executes one frame against the appropriate engine.
    Returns `{"kind": "YIELD", "payload": ...}`, `{"kind": "GAME_OVER", ...}`,
    `{"kind": "MENU", ...}`, or `{"kind": "STEP"}`.
    """
    api_post = api_post_fn or _default_api_post
    _should_sleep = api_post is _default_api_post
    stype = state.get("state_type", "unknown")
    eff_autonomy = str(autonomy_mode or run_history.get("autonomy_mode") or "coach").strip().lower()
    if eff_autonomy not in VALID_AUTONOMY_MODES:
        eff_autonomy = "coach"
    if stype != "map":
        run_history["_pending_map_transition"] = None
    if stype != "menu":
        run_history["_embark_in_flight"] = None
    if stype not in ("monster", "elite", "boss"):
        run_history["_empty_enemies_play_polls"] = 0
        run_history["_turn_plan_acted_round"] = 0

    if stype == "menu":
        menu_screen = str(state.get("menu_screen", "") or "").lower()
        if eff_autonomy == "combat_only":
            return {
                "kind": "YIELD",
                "payload": {
                    "status": "YIELD_FOR_AGENT",
                    "yield_type": "USER_OUT_OF_COMBAT",
                    "screen_type": "menu",
                    "menu_screen": menu_screen,
                    "message": "combat_only mode: user manages menu and run start directly in game.",
                },
            }
        options = _extract_menu_option_names(state.get("options") or [])

        if session_cache is not None and hasattr(session_cache, "consume_combat_decision"):
            inj_menu = session_cache.consume_combat_decision("menu", "active")
            if inj_menu is not None:
                run_history["_embark_in_flight"] = None
                if isinstance(inj_menu, dict):
                    dec = str(inj_menu.get("decision") or inj_menu.get("action") or "").strip().lower()
                    inj_char = inj_menu.get("character") or character
                    inj_model = _extract_model_from_payload(inj_menu) or model_version
                    inj_gm = inj_menu.get("game_mode") or game_mode
                    inj_asc = inj_menu.get("ascension") if "ascension" in inj_menu else ascension
                else:
                    dec = str(inj_menu).strip().lower()
                    inj_char = character
                    inj_model = model_version
                    inj_gm = game_mode
                    inj_asc = ascension
                if dec in ("continue", "resume"):
                    _clear_transient_checkpoint_ui_flags()
                    if inj_model:
                        _set_run_model_version(inj_model, session_cache=session_cache)
                    res = api_post({"action": "menu_select", "option": "continue"})
                    log(f"Injected Menu Decision -> continue ({res.get('status')})")
                    if _should_sleep:
                        time.sleep(1.5)
                    return {"kind": "STEP"}
                if dec in ("quit", "exit"):
                    q_res = exit_game_to_desktop(
                        initial_state=state,
                        api_get_fn=api_get_fn,
                        api_post_fn=api_post,
                        is_mock=(api_post_fn is not None),
                    )
                    log(f"Injected Menu Decision -> quit ({q_res.get('actions')})")
                    return {"kind": "QUIT", "actions": q_res.get("actions", []), "exited": q_res.get("exited", True)}
                if menu_screen == "popup":
                    if dec in ("yes", "confirm", "ok") and ("yes" in options or "confirm" in options):
                        res = api_post({"action": "menu_select", "option": "yes"})
                        log(f"Injected Menu Decision -> popup yes ({res.get('status')})")
                        if _should_sleep:
                            time.sleep(0.5)
                        return {"kind": "STEP"}
                    if dec in ("no", "cancel") and ("no" in options or "cancel" in options):
                        res = api_post({"action": "menu_select", "option": "no"})
                        log(f"Injected Menu Decision -> popup no ({res.get('status')})")
                        if _should_sleep:
                            time.sleep(0.5)
                        return {"kind": "STEP"}
                if dec in ("start_run", "new_run", "start", "embark") or (isinstance(inj_menu, dict) and inj_menu.get("character")):
                    new_run_state = dict(state) if isinstance(state, dict) else {}
                    new_run_state["menu_screen"] = menu_screen
                    new_run_state["options"] = [o for o in options if o != "continue"]
                    start_new_run(
                        new_run_state,
                        api_post_fn=api_post_fn,
                        character=inj_char,
                        clear_cache=session_cache,
                        model_version=inj_model,
                        combat_mode=combat_mode,
                        autonomy_mode=eff_autonomy,
                        game_mode=inj_gm,
                        ascension=inj_asc,
                    )
                    return {"kind": "STEP"}
        embark_flight = run_history.get("_embark_in_flight")
        if isinstance(embark_flight, dict):
            age = time.monotonic() - float(embark_flight.get("ts") or 0.0)
            polls = int(embark_flight.get("polls") or 0)
            if (
                age < 10.0
                and polls < 6
                and menu_screen in ("character_select", "daily_run", "daily", "custom_run", "blitz", "dread", "singleplayer", "main", "")
            ):
                embark_flight["polls"] = polls + 1
                log(f"Waiting for embark transition from menu ({menu_screen or 'main'}, poll {polls + 1})...")
                if _should_sleep:
                    time.sleep(0.5)
                return {"kind": "STEP"}
            run_history["_embark_in_flight"] = None
        eff_character = str(character or "").strip().upper()
        eff_gm = str(game_mode or "").strip().lower()
        has_new_run_intent = (
            bool(auto_start)
            or bool(eff_character)
            or (bool(eff_gm) and eff_gm != "continue")
        )
        if "continue" in options and not has_new_run_intent:
            _clear_transient_checkpoint_ui_flags()
            res = api_post({"action": "menu_select", "option": "continue"})
            log(f"Resuming saved run from menu (continue): {res.get('status')}")
            if _should_sleep:
                time.sleep(1.5)
            return {"kind": "STEP"}

        if menu_screen == "compendium":
            log("At compendium menu, sending Escape to return to main menu...")
            if api_post_fn is None and sys.platform == "darwin":
                import subprocess
                subprocess.run(
                    ["osascript", "-e", 'tell application "SlayTheSpire2" to activate', "-e", "delay 0.3", "-e", 'tell application "System Events" to key code 53'],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            if _should_sleep:
                time.sleep(1.0)
            return {"kind": "STEP"}

        if (not yield_for_agent) or auto_start:
            if menu_screen in ("main", "singleplayer", "settings", "character_select", "daily_run", "custom_run", "blitz", "dread", ""):
                start_new_run(
                    state,
                    api_post_fn=api_post_fn,
                    character=character,
                    clear_cache=session_cache,
                    model_version=model_version,
                    combat_mode=combat_mode,
                    autonomy_mode=eff_autonomy,
                    game_mode=game_mode,
                    ascension=ascension,
                )
                return {"kind": "STEP"}
            return {"kind": "MENU", "menu_screen": menu_screen}

        prof_data = _fetch_profile_safe(api_get_profile_fn) if (api_get_profile_fn is not None or api_post_fn is None) else None
        unlocked_choices = build_unlocked_setup_choices(state=state, profile_data=prof_data)
        has_unlock_meta = (
            prof_data is not None
            or any(k in state for k in ("unlocked_game_modes", "characters", "random_character_unlocked", "max_ascension"))
        )
        avail_chars = list(unlocked_choices["character_choices"]) if has_unlock_meta else list(VALID_CHARACTERS)
        def_rules = (
            {"character": unlocked_choices["default_rules"]["character"], "ascension": unlocked_choices["default_rules"]["ascension"]}
            if has_unlock_meta
            else {"character": "RANDOM_CHARACTER", "ascension": "MAX"}
        )
        return {
            "kind": "YIELD",
            "payload": {
                "status": "YIELD_FOR_AGENT",
                "yield_type": "OUT_OF_COMBAT_DECISION",
                "screen_type": "menu",
                "menu_screen": menu_screen,
                "options": state.get("options") or [],
                "available_characters": avail_chars,
                "unlocked_capabilities": unlocked_choices,
                "default_rules": def_rules,
            },
        }

    sync_run_history_from_state(state, session_cache=session_cache)
    if stype != "map":
        run_history["_pending_map_transition"] = None
    if stype not in ("monster", "elite", "boss") and session_cache is not None and hasattr(session_cache, "get_combat_decision"):
        if session_cache.get_combat_decision("combat_turn_plan", "active") is not None:
            session_cache.consume_combat_decision("combat_turn_plan", "active")
            in_combat_card_reward = (stype == "card_reward" and bool((state.get("card_reward") or {}).get("in_combat")))
            if stype in ("hand_select", "card_select") or in_combat_card_reward:
                _p_pop = state.get("player") or {}
                _b_pop = state.get("battle") or {}
                _h_pop = list(_p_pop.get("hand") if _p_pop.get("hand") is not None else (_b_pop.get("hand") or []))
                _e_pop = _p_pop.get("energy")
                _skip_zero_e_popup = False
                # Never suppress card_select / in-combat card_reward (e.g. Abundance+, Wish) which can add 0-cost cards;
                # only suppress hand_select at 0E when no currently playable or Sly/Tactician/Reflex card can generate resources.
                if stype == "hand_select" and _e_pop is not None and int(_e_pop or 0) <= 0 and _h_pop:
                    _hs_cards = list((state.get("hand_select") or {}).get("cards") or [])
                    _has_discard_gen = any(
                        isinstance(c, dict)
                        and (
                            any(k in str(c.get("id") or "").upper() for k in ("TACTICIAN", "REFLEX"))
                            or "sly" in str(c.get("description") or "").lower()
                            or any(
                                "sly" in str(kw.get("name") or kw.get("id") or "" if isinstance(kw, dict) else kw).lower()
                                for kw in (c.get("keywords") or [])
                            )
                        )
                        for c in (_h_pop + _hs_cards)
                    )
                    if not _has_discard_gen and not any(bool(c.get("can_play")) for c in _h_pop if isinstance(c, dict)):
                        _skip_zero_e_popup = True
                if not _skip_zero_e_popup:
                    session_cache.set_combat_decision(
                        "combat_turn_plan_meta",
                        "popup_interrupt",
                        f"SUB_INTERACTION_POPUP:{stype}",
                    )
    _update_combat_journal_snapshot(state)
    _clear_stale_combat_transients(session_cache, state)

    cur_act = int(run_history.get("act") or 1)
    last_ack = int(run_history.get("last_acknowledged_act") or cur_act)
    in_active_battle = bool((state.get("battle") or {}).get("enemies"))
    if cur_act > last_ack and stype == "map" and not in_active_battle:
        digest_entry = _archive_act_digest(last_ack, state)
        inj_act = None
        if session_cache is not None and hasattr(session_cache, "consume_combat_decision"):
            for _act_key in (f"to_{cur_act}", "pending_ack", "active"):
                cand = session_cache.consume_combat_decision("act_transition", _act_key)
                if inj_act is None and cand is not None:
                    inj_act = cand
        if no_act_yield or (not yield_for_agent) or eff_autonomy == "combat_only":
            run_history["last_acknowledged_act"] = cur_act
            run_history["_journal_digest_cursor"] = len(run_history.get("decision_journal") or [])
        elif inj_act is not None:
            dec = str(inj_act.get("decision") or inj_act.get("action") or "ack").strip().lower() if isinstance(inj_act, dict) else str(inj_act).strip().lower()
            if dec in ("ack", "acknowledge", "continue", "continue_act", "ok", "proceed", ""):
                note = str(inj_act.get("act_note") or inj_act.get("note") or "").strip() if isinstance(inj_act, dict) else ""
                if note:
                    digest_entry["agent_note"] = note
                run_history["last_acknowledged_act"] = cur_act
                run_history["_journal_digest_cursor"] = len(run_history.get("decision_journal") or [])
        else:
            player = state.get("player") or {}
            deck_profile = compile_deck_profile(
                get_current_deck(state),
                relics=player.get("relics"),
                character=player.get("character", run_history.get("character", "")),
            )
            handoff_sum = build_act_handoff_summary(
                state=state,
                session_cache=session_cache,
                deck_profile=deck_profile,
                to_act=cur_act,
            )
            handoff_path = _write_act_handoff_file(
                handoff_sum,
                session_cache=session_cache,
                is_mock=(not _should_sleep),
            )
            full_journal = list(run_history.get("decision_journal") or [])
            cursor = int(run_history.get("_journal_digest_cursor", 0) or 0)
            recent_journal = (full_journal[cursor:] if 0 <= cursor < len(full_journal) else full_journal)[-12:]
            if not recent_journal and full_journal:
                recent_journal = full_journal[-8:]
            act_payload = {
                "status": "YIELD_FOR_AGENT",
                "yield_type": "ACT_TRANSITION",
                "screen_type": "act_transition",
                "from_act": last_ack,
                "to_act": cur_act,
                "act_digest": digest_entry,
                "act_digests": list(run_history.get("act_digests") or []),
                "decision_journal": recent_journal,
                "deck_profile": deck_profile,
                "compaction_recommended": True,
                "handoff_summary": handoff_sum,
            }
            if handoff_path:
                act_payload["act_handoff_file"] = handoff_path
            return {
                "kind": "YIELD",
                "payload": act_payload,
            }
    elif cur_act <= last_ack and session_cache is not None and hasattr(session_cache, "consume_combat_decision"):
        for _stale_act_key in (f"to_{cur_act}", "pending_ack", "active"):
            session_cache.consume_combat_decision("act_transition", _stale_act_key)

    res = None
    if eff_autonomy == "combat_only" and stype != "game_over" and not is_in_combat_context(state):
        if stype == "rewards":
            items = (state.get("rewards") or {}).get("items") or []
            gold_item = next((it for it in items if isinstance(it, dict) and it.get("type") == "gold"), None)
            if gold_item is not None:
                g_idx = gold_item.get("index", 0)
                g_res = api_post({"action": "claim_reward", "index": g_idx})
                log(f"[combat_only] Auto-looted gold reward (idx {g_idx}) -> {g_res.get('status') if isinstance(g_res, dict) else g_res}")
                if _should_sleep:
                    time.sleep(0.5)
                return {"kind": "STEP"}
        return {
            "kind": "YIELD",
            "payload": {
                "status": "YIELD_FOR_AGENT",
                "yield_type": "USER_OUT_OF_COMBAT",
                "screen_type": stype,
                "message": f"combat_only mode: waiting for user out-of-combat action ({stype}).",
            },
        }

    if eff_autonomy == "ooc_only" and is_in_combat_context(state):
        return {
            "kind": "YIELD",
            "payload": {
                "status": "YIELD_FOR_AGENT",
                "yield_type": "USER_IN_COMBAT",
                "screen_type": stype,
                "message": f"ooc_only mode: waiting for user to finish combat ({stype}).",
            },
        }
    if (
        eff_autonomy != "combat_only"
        and not is_in_combat_context(state)
        and stype in ("rewards", "map", "rest_site", "event", "card_reward", "shop", "fake_merchant")
    ):
        if try_auto_drink_fruit_juice(state, api_post_fn=api_post):
            return {"kind": "STEP"}


    eff_combat_mode = _resolve_combat_mode(combat_mode, session_cache=session_cache) if yield_for_agent else "heuristic"
    if stype in ("monster", "elite", "boss"):
        if eff_combat_mode == "heuristic":
            res = handle_combat(state, api_post_fn=api_post_fn, session_cache=session_cache, yield_for_agent=False)
        elif eff_combat_mode == "jit":
            res = handle_combat(state, api_post_fn=api_post_fn, session_cache=session_cache, yield_for_agent=yield_for_agent)
        else:
            battle = state.get("battle") or {}
            enemies = battle.get("enemies") or []
            alive_enemies = [e for e in enemies if int(e.get("hp") or 0) > 0 and not e.get("is_dead")]
            has_pending_revive = bool(battle.get("has_pending_revive") or battle.get("reviving_enemies"))
            in_card_play = bool(battle.get("in_card_play", False))
            is_play_phase = bool(battle.get("is_play_phase", False))
            empty_polls = 0
            if is_play_phase and not alive_enemies:
                if not in_card_play:
                    empty_polls = int(run_history.get("_empty_enemies_play_polls", 0) or 0) + 1
                    run_history["_empty_enemies_play_polls"] = empty_polls
                else:
                    empty_polls = int(run_history.get("_empty_enemies_play_polls", 0) or 0)
            elif alive_enemies:
                run_history["_empty_enemies_play_polls"] = 0

            if (not is_play_phase) or (not alive_enemies and not has_pending_revive and empty_polls < 4):
                if _should_sleep:
                    time.sleep(0.3)
                res = None
            else:
                round_num = battle.get("round", 1)
                run_history["last_enemy"] = " & ".join([e.get("name", "Monster") for e in alive_enemies]) if alive_enemies else (run_history.get("last_enemy") or "Enemy")
                _enc_sig = "|".join(
                    f"{e.get('entity_id', e.get('name', ''))}:{int(e.get('max_hp') or 0)}"
                    for e in enemies
                )
                _prev_round = int(run_history.get("_harvest_prev_round", 0) or 0)
                _prev_sig = run_history.get("_harvest_encounter_sig")
                if (round_num <= 1 and (_prev_round > 1 or _prev_sig != _enc_sig)) or (_prev_sig and _prev_sig != _enc_sig) or (round_num < _prev_round):
                    run_history["harvest_stall_turns"] = 0
                    run_history["_harvest_last_stall_round"] = 0
                    run_history.pop("_potion_held_buckets", None)
                    run_history.pop("_potion_held_rounds", None)
                    if session_cache is not None and hasattr(session_cache, "clear_combat_potion_decisions"):
                        session_cache.clear_combat_potion_decisions(keep_active=True)
                    if _prev_sig and _prev_sig != _enc_sig and session_cache is not None and hasattr(session_cache, "consume_combat_decision"):
                        _active_tp = session_cache.get_combat_decision("combat_turn_plan", "active")
                        _tp_snap = _active_tp.get("expected_snapshot") if isinstance(_active_tp, dict) else None
                        _cur_act = int((state.get("run") or {}).get("act") or run_history.get("act") or 1)
                        _cur_floor = int((state.get("run") or {}).get("floor") or run_history.get("floor") or 1)
                        _is_mid_turn_split = (
                            isinstance(_tp_snap, dict)
                            and _tp_snap.get("round") == round_num
                            and _tp_snap.get("act") == _cur_act
                            and _tp_snap.get("floor") == _cur_floor
                        )
                        if not _is_mid_turn_split:
                            session_cache.consume_combat_decision("combat_turn_plan", "active")
                            session_cache.consume_combat_decision("combat_turn_plan_meta", "popup_interrupt")
                elif _prev_round and round_num != _prev_round:
                    run_history.pop("_potion_held_rounds", None)
                    run_history["_turn_plan_acted_round"] = 0
                    if session_cache is not None and hasattr(session_cache, "consume_combat_decision"):
                        session_cache.consume_combat_decision("potion", str(_prev_round))
                run_history["_harvest_prev_round"] = round_num
                run_history["_harvest_encounter_sig"] = _enc_sig

                has_popup_int = bool(
                    session_cache is not None
                    and hasattr(session_cache, "get_combat_decision")
                    and session_cache.get_combat_decision("combat_turn_plan_meta", "popup_interrupt") is not None
                )
                has_active_plan = bool(
                    session_cache is not None
                    and hasattr(session_cache, "get_combat_decision")
                    and session_cache.get_combat_decision("combat_turn_plan", "active") is not None
                )
                if has_popup_int or has_active_plan:
                    res = execute_turn_plan_step(
                        state,
                        api_post_fn=api_post_fn,
                        session_cache=session_cache,
                        combat_mode=eff_combat_mode,
                    )
                if res is None:
                    advisor = build_combat_advisor(state, session_cache=session_cache)
                    if not alive_enemies:
                        run_history["_empty_enemies_play_polls"] = 0
                        res = build_combat_turn_plan_yield(
                            state,
                            advisor,
                            combat_mode=eff_combat_mode,
                            trigger_reasons=["pending_enemy_revive" if has_pending_revive else "no_alive_enemies_in_play_phase"],
                            interrupt_reason="awaiting_enemy_revive",
                        )
                    elif eff_combat_mode == "full_ai":
                        res = build_combat_turn_plan_yield(
                            state,
                            advisor,
                            combat_mode=eff_combat_mode,
                            trigger_reasons=["full_ai_mode"],
                        )
                    else:
                        should_yield, trigger_reasons = should_trigger_smart_turn_plan(
                            state, advisor, session_cache=session_cache
                        )
                        if should_yield:
                            res = build_combat_turn_plan_yield(
                                state,
                                advisor,
                                combat_mode=eff_combat_mode,
                                trigger_reasons=trigger_reasons,
                            )
                        else:
                            res = handle_combat(
                                state,
                                api_post_fn=api_post_fn,
                                session_cache=session_cache,
                                yield_for_agent=False,
                                allow_proactive_potions=(run_history.get("_turn_plan_acted_round") != round_num),
                            )
    elif stype == "hand_select":
        res = handle_hand_select(
            state,
            api_post_fn=api_post_fn,
            yield_for_agent=(yield_for_agent if eff_combat_mode != "heuristic" else False),
            session_cache=session_cache,
        )
    elif stype == "rewards":
        res = handle_rewards(state, api_post_fn=api_post_fn, yield_for_agent=yield_for_agent, session_cache=session_cache)
    elif stype == "card_reward":
        res = handle_card_reward(
            state,
            api_post_fn=api_post_fn,
            yield_for_agent=(yield_for_agent if not is_in_combat_context(state) or eff_combat_mode != "heuristic" else False),
            session_cache=session_cache,
        )
    elif stype == "map":
        res = handle_map(state, api_post_fn=api_post_fn, yield_for_agent=yield_for_agent, session_cache=session_cache)
    elif stype == "rest_site":
        res = handle_rest_site(state, api_post_fn=api_post_fn, yield_for_agent=yield_for_agent, session_cache=session_cache)
    elif stype == "shop":
        res = handle_shop(state, api_post_fn=api_post_fn, yield_for_agent=yield_for_agent, session_cache=session_cache)
    elif stype == "fake_merchant":
        res = handle_fake_merchant(state, api_post_fn=api_post_fn, yield_for_agent=yield_for_agent, session_cache=session_cache)
    elif stype == "crystal_sphere":
        res = handle_crystal_sphere(state, api_post_fn=api_post_fn)
    elif stype == "card_select":
        res = handle_card_select(
            state,
            api_post_fn=api_post_fn,
            yield_for_agent=(yield_for_agent if not is_in_combat_context(state) or eff_combat_mode != "heuristic" else False),
            session_cache=session_cache,
        )
    elif stype == "bundle_select":
        res = handle_bundle_select(state, api_post_fn=api_post_fn, yield_for_agent=yield_for_agent, session_cache=session_cache)
    elif stype == "event":
        res = handle_event(state, api_post_fn=api_post_fn, yield_for_agent=yield_for_agent, session_cache=session_cache)
    elif stype == "treasure":
        api_post({"action": "claim_treasure_relic", "index": 0})
        if _should_sleep:
            time.sleep(0.5)
        api_post({"action": "proceed"})
        log("Claimed treasure relic and proceeding")
        if _should_sleep:
            time.sleep(0.8)
    elif stype == "relic_select":
        res = handle_relic_select(state, api_post_fn=api_post_fn, yield_for_agent=yield_for_agent, session_cache=session_cache)
    elif stype == "overlay":
        api_post({"action": "proceed"})
        if _should_sleep:
            time.sleep(0.8)
    elif stype == "game_over":
        victory, hp = _resolve_game_over_victory(state)
        return {"kind": "GAME_OVER", "victory": victory, "final_hp": hp}
    else:
        if _should_sleep:
            time.sleep(0.5)

    if isinstance(res, dict) and res.get("status") == "YIELD_FOR_AGENT":
        return {"kind": "YIELD", "payload": res}
    return {"kind": "STEP"}



def _detect_shop_serialization_error(obj: Any) -> Tuple[bool, str]:
    if isinstance(obj, ShopStateSerializationError):
        return True, str(obj)
    if isinstance(obj, urllib.error.HTTPError):
        body = getattr(obj, "_cached_err_body", None)
        if body is None:
            try:
                body = obj.read().decode("utf-8", errors="replace")
            except Exception:
                body = ""
            try:
                setattr(obj, "_cached_err_body", body)
            except Exception:
                pass
        parsed = None
        if body:
            try:
                parsed = json.loads(body)
            except Exception:
                parsed = None
        if is_shop_serialization_error_payload(parsed if isinstance(parsed, dict) else body) or is_shop_serialization_error_payload(str(obj)):
            detail = str((parsed or {}).get("error") if isinstance(parsed, dict) else (body or obj))
            return True, detail
        return False, ""
    if is_shop_serialization_error_payload(obj):
        detail = str(obj.get("error") if isinstance(obj, dict) else obj)
        return True, detail
    return False, ""

def _advance_game_over_to_main_menu(
    initial_state: Dict[str, Any],
    *,
    api_get_fn: Callable[[], Dict[str, Any]],
    api_post_fn: Callable[[Dict[str, Any]], Dict[str, Any]],
    is_mock: bool = False,
    max_attempts: int = 35,
    poll_delay: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Advances through STS2's multi-step NGameOverScreen (intro -> continue ->
    summary animation -> optional daily leaderboard -> main_menu) and verifies
    transition back to the main menu.

    For legacy payloads without `stage` / `actionable_options` (e.g. older mod
    builds or static unit-test mocks), sends a single `main_menu` select.
    """
    actions_sent: List[str] = []
    go_init = (initial_state or {}).get("game_over") or {}
    has_stage_telemetry = isinstance(go_init, dict) and (
        "stage" in go_init or "actionable_options" in go_init
    )
    if not has_stage_telemetry:
        api_post_fn({"action": "menu_select", "option": "main_menu"})
        actions_sent.append("main_menu")
        return {"returned_to_menu": True, "final_state_type": "menu", "actions": actions_sent}

    delay = 0.0 if is_mock else (0.4 if poll_delay is None else max(0.0, float(poll_delay)))
    cur_state = initial_state
    click_counts = {"continue": 0, "leaderboard": 0, "main_menu": 0}
    consecutive_errors = 0

    for _ in range(max(1, int(max_attempts))):
        stype = str((cur_state or {}).get("state_type") or "").lower()
        if stype != "game_over":
            return {
                "returned_to_menu": stype in ("menu", "main"),
                "final_state_type": stype,
                "actions": actions_sent,
            }

        go = (cur_state or {}).get("game_over") or {}
        stage = str(go.get("stage") or "").lower()
        actionable = [str(o).lower() for o in (go.get("actionable_options") or [])]

        option_to_click: Optional[str] = None
        if "main_menu" in actionable or stage == "main_menu_ready":
            if click_counts["main_menu"] < 5:
                option_to_click = "main_menu"
        elif "leaderboard" in actionable or stage == "leaderboard_ready":
            if click_counts["leaderboard"] < 5:
                option_to_click = "leaderboard"
        elif "continue" in actionable or stage == "continue_ready":
            if click_counts["continue"] < 5:
                option_to_click = "continue"

        if option_to_click is not None:
            resp = api_post_fn({"action": "menu_select", "option": option_to_click})
            actions_sent.append(option_to_click)
            click_counts[option_to_click] += 1
            if isinstance(resp, dict) and resp.get("status") == "error":
                consecutive_errors += 1
                if consecutive_errors >= 3 and option_to_click != "main_menu":
                    api_post_fn({"action": "menu_select", "option": "main_menu"})
                    actions_sent.append("main_menu")
                    click_counts["main_menu"] += 1
            else:
                consecutive_errors = 0

        if delay > 0:
            time.sleep(delay)
        try:
            cur_state = api_get_fn()
        except StopIteration:
            break
        except Exception as exc:
            log(f"GAME_OVER advance poll error: {exc}")
            break

    final_stype = str((cur_state or {}).get("state_type") or "").lower()
    if final_stype == "game_over" and click_counts["main_menu"] < 5:
        api_post_fn({"action": "menu_select", "option": "main_menu"})
        actions_sent.append("main_menu")
        click_counts["main_menu"] += 1
        if delay > 0:
            time.sleep(delay)
        try:
            cur_state = api_get_fn()
            final_stype = str((cur_state or {}).get("state_type") or "").lower()
        except Exception:
            pass

    return {
        "returned_to_menu": final_stype in ("menu", "main"),
        "final_state_type": final_stype,
        "actions": actions_sent,
    }


def exit_game_to_desktop(
    initial_state: Optional[Dict[str, Any]] = None,
    *,
    api_get_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    api_post_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    poll_delay: Optional[float] = None,
    max_attempts: int = 5,
    is_mock: bool = False,
) -> Dict[str, Any]:
    """
    Executes main-menu quit and automatically confirms the modal exit confirmation
    popup (menu_screen: popup, options: yes/no) to cleanly terminate STS2 to desktop.
    """
    api_get = api_get_fn or _default_api_get
    api_post = api_post_fn or _default_api_post
    delay = 0.0 if is_mock else (0.4 if poll_delay is None else max(0.0, float(poll_delay)))
    actions_sent: List[str] = []

    cur_state = initial_state
    if cur_state is None:
        try:
            cur_state = api_get()
        except Exception as exc:
            log(f"Initial state check during quit failed (game may already be closed): {exc}")
            return {"exited": True, "actions": actions_sent}

    menu_screen = str((cur_state or {}).get("menu_screen") or "").lower()
    raw_opts = (cur_state or {}).get("options") or []
    opt_names = _extract_menu_option_names(raw_opts)

    # 1. If we are already on the exit confirmation popup, confirm directly
    if menu_screen == "popup" and ("yes" in opt_names or "confirm" in opt_names):
        try:
            resp = api_post({"action": "menu_select", "option": "yes"})
            actions_sent.append("yes")
            log(f"Auto-confirmed exit popup (yes): {resp.get('status') if isinstance(resp, dict) else 'sent'}")
        except Exception as exc:
            actions_sent.append("yes")
            log(f"Exit confirmed (connection dropped as expected): {exc}")
            return {"exited": True, "actions": actions_sent}

        if delay > 0:
            time.sleep(delay)
        return {"exited": True, "actions": actions_sent}

    # 2. On main menu, send 'quit'
    try:
        resp = api_post({"action": "menu_select", "option": "quit"})
        actions_sent.append("quit")
        log(f"Sent menu quit action: {resp.get('status') if isinstance(resp, dict) else 'sent'}")
    except Exception as exc:
        actions_sent.append("quit")
        log(f"Quit action sent (connection closed immediately): {exc}")
        return {"exited": True, "actions": actions_sent}

    if delay > 0:
        time.sleep(delay)

    # 3. Poll for the confirmation popup and auto-confirm 'yes'
    for attempt in range(max(1, int(max_attempts))):
        try:
            cur_state = api_get()
        except StopIteration:
            break
        except Exception as exc:
            log(f"Game process exited (API unreachable as expected): {exc}")
            return {"exited": True, "actions": actions_sent}

        ms = str((cur_state or {}).get("menu_screen") or "").lower()
        opts = _extract_menu_option_names((cur_state or {}).get("options") or [])

        if ms == "popup" and ("yes" in opts or "confirm" in opts):
            try:
                resp = api_post({"action": "menu_select", "option": "yes"})
                actions_sent.append("yes")
                log(f"Auto-confirmed exit popup (yes) on attempt {attempt + 1}: {resp.get('status') if isinstance(resp, dict) else 'sent'}")
            except Exception as exc:
                actions_sent.append("yes")
                log(f"Exit confirmed (connection dropped as expected): {exc}")
            break

        if delay > 0:
            time.sleep(delay)

    return {
        "exited": True,
        "actions": actions_sent,
    }


def _compute_progress_sig(st: Dict[str, Any]) -> Any:
    """State fingerprint used by step_autopilot and run_continuous to catch zero-progress loops (incl. combat)."""
    stype_loc = str(st.get("state_type") or "unknown").lower()
    if stype_loc in ("monster", "elite", "boss", "combat"):
        battle = st.get("battle") or {}
        player = st.get("player") or {}
        enemies = battle.get("enemies") or []
        hand = player.get("hand") or ()
        return (
            stype_loc,
            int(battle.get("round") or 0),
            bool(battle.get("is_play_phase")),
            int(player.get("hp") or 0),
            int(player.get("block") or 0),
            int(player.get("energy") or 0),
            int(player.get("stars") or 0),
            tuple(
                (str(c.get("id") or c.get("name") or ""), bool(c.get("is_upgraded") or c.get("upgraded")))
                for c in hand
                if isinstance(c, dict)
            ),
            tuple(
                (e.get("entity_id") or e.get("id"), int(e.get("hp") or 0), int(e.get("block") or 0))
                for e in enemies
                if isinstance(e, dict)
            ),
        )
    if stype_loc == "shop":
        shop = st.get("shop") or {}
        items = shop.get("items") or shop.get("entries") or []
        stocked_cnt = sum(1 for it in items if isinstance(it, dict) and it.get("is_stocked", True))
        return (stype_loc, int((st.get("player") or {}).get("gold") or 0), stocked_cnt)
    return (stype_loc, (st.get("run") or {}).get("floor"), int((st.get("player") or {}).get("hp") or 0))


def step_autopilot(
    mode: Optional[str] = None,
    max_steps: int = 100,
    api_get_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    api_post_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    session_cache: Optional[SessionCache] = None,
    cache_path: Optional[str] = None,
    auto_start: bool = False,
    character: Optional[str] = None,
    no_act_yield: bool = False,
    recap_dir: Optional[str] = None,
    model_version: Optional[str] = None,
    combat_mode: Optional[str] = None,
    wait_ooc: float = 0.0,
    poll_interval: float = 0.5,
    wait_combat: float = 0.0,
    ask_setup: bool = False,
    game_mode: Optional[str] = None,
    ascension: Optional[Any] = None,
    api_get_profile_fn: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """
    Fast-forwards deterministic game states until hitting a YIELD_FOR_AGENT node,
    game_over (`RUN_COMPLETE`), or `max_steps`.
    """
    api_get = api_get_fn or _default_api_get
    cache = _resolve_session_cache(session_cache, cache_path=cache_path)
    max_steps = max(1, int(max_steps or 100))

    _restore_if_cold_process(cache)
    has_saved_mode = bool(str(run_history.get("autonomy_mode") or "").strip())
    need_setup_prompt = (bool(ask_setup) and not bool(run_history.get("setup_confirmed"))) or (
        mode is None
        and not has_saved_mode
        and not bool(run_history.get("setup_confirmed"))
    )

    autonomy_mode = _resolve_autonomy_mode(mode, session_cache=cache, save=False)
    eff_combat_mode = _resolve_combat_mode(combat_mode, session_cache=cache, save=False)
    if game_mode:
        ngm = _normalize_game_mode_option(game_mode)
        run_history["game_mode"] = ngm
        run_history["target_game_mode"] = ngm
    if ascension is not None:
        nasc = _normalize_ascension_option(ascension)
        if nasc is not None:
            run_history["target_ascension"] = nasc
            if isinstance(nasc, int):
                run_history["ascension"] = nasc
    if character is not None:
        run_history["target_character"] = _normalize_character_option(character)

    cli_or_env_model = _clean_model_version(model_version) or _clean_model_version(os.environ.get("STS2_AI_MODEL"))
    if cli_or_env_model:
        _set_run_model_version(cli_or_env_model, session_cache=cache, save=False)
    save_run_history_to_cache(cache)

    is_mock = (api_post_fn is not None or api_get_fn is not None)
    if need_setup_prompt:
        setup_state: Dict[str, Any] = {}
        try:
            setup_state = api_get()
        except Exception:
            setup_state = {"state_type": "menu", "menu_screen": "main"}
        prof_data = _fetch_profile_safe(api_get_profile_fn) if (api_get_profile_fn is not None or not is_mock) else None
        is_mid_run = isinstance(setup_state, dict) and str(setup_state.get("state_type") or "menu").lower() not in ("menu", "unknown", "")
        raw_setup = build_run_setup_prompt_yield(state=setup_state, profile_data=prof_data, in_progress_run=is_mid_run)
        envelope = build_yield_envelope(
            raw_setup,
            setup_state if isinstance(setup_state, dict) else {"state_type": "menu"},
            autonomy_mode=autonomy_mode,
            steps_executed=0,
            combat_mode=eff_combat_mode,
        )
        cache.set_last_yield(envelope)
        return envelope

    wait_val = float(wait_ooc or 0.0)
    wait_ooc_enabled = (wait_val != 0.0) and (autonomy_mode == "combat_only")
    wait_cmb_val = float(wait_combat or 0.0)
    wait_cmb_enabled = (wait_cmb_val != 0.0) and (autonomy_mode == "ooc_only")
    active_wait_val = wait_val if wait_ooc_enabled else (wait_cmb_val if wait_cmb_enabled else 0.0)
    wait_deadline = (time.monotonic() + active_wait_val) if ((wait_ooc_enabled or wait_cmb_enabled) and active_wait_val > 0.0 and not is_mock) else None
    poll_delay = max(0.05, float(poll_interval or 0.5))

    steps = 0
    ooc_polls = 0
    stuck_counter = 0
    last_state_type = None
    post_for_dispatch = api_post_fn
    transient_5xx_retries = 0
    while steps < max_steps:
        is_shop_err = False
        shop_err_detail = ""
        try:
            state = api_get()
            is_shop_err, shop_err_detail = _detect_shop_serialization_error(state)
            transient_5xx_retries = 0
        except Exception as exc:
            is_shop_err, shop_err_detail = _detect_shop_serialization_error(exc)
            if not is_shop_err:
                if isinstance(exc, urllib.error.HTTPError) and int(getattr(exc, "code", 0) or 0) >= 500 and transient_5xx_retries < 3:
                    transient_5xx_retries += 1
                    log(f"[API Retry] Transient HTTP {exc.code} during state fetch ({transient_5xx_retries}/3), retrying...")
                    if not is_mock:
                        time.sleep(0.35)
                    continue
                return {
                    "status": "ERROR",
                    "error": f"Failed to fetch game state: {exc}",
                    "autonomy_mode": autonomy_mode,
                    "steps_executed": steps,
                }
            state = None


        if is_shop_err and autonomy_mode == "combat_only":
            synthetic_shop_state = {
                "state_type": "shop",
                "act": run_history.get("act", 1),
                "floor": run_history.get("floor", 1),
            }
            if wait_ooc_enabled and ((not is_mock and (wait_deadline is None or time.monotonic() < wait_deadline)) or (is_mock and ooc_polls < max_steps)):
                ooc_polls += 1
                if not is_mock:
                    time.sleep(poll_delay)
                continue
            save_run_history_to_cache(cache)
            raw_ooc_shop = {
                "status": "YIELD_FOR_AGENT",
                "yield_type": "USER_OUT_OF_COMBAT",
                "screen_type": "shop",
                "message": "combat_only mode: waiting for user out-of-combat action (shop).",
            }
            envelope = build_yield_envelope(
                raw_ooc_shop,
                synthetic_shop_state,
                autonomy_mode=autonomy_mode,
                steps_executed=steps,
                combat_mode=eff_combat_mode,
            )
            cache.set_last_yield(envelope)
            return envelope
        if is_shop_err:
            inj_deg = None
            if hasattr(cache, "consume_combat_decision"):
                inj_deg = cache.consume_combat_decision("shop_degraded", "active")
                if inj_deg is None:
                    inj_deg = cache.consume_combat_decision("shop", "active")
            if inj_deg is not None:
                dec = ""
                if isinstance(inj_deg, dict):
                    if isinstance(inj_deg.get("shop_plan"), list) and inj_deg["shop_plan"]:
                        acts = [
                            str(s.get("action") or s.get("decision") or "").strip().lower()
                            for s in inj_deg["shop_plan"]
                            if isinstance(s, dict)
                        ]
                        if any(a in ("leave_shop", "leave", "proceed", "skip") for a in acts):
                            dec = "leave_shop"
                    if not dec:
                        dec = str(inj_deg.get("decision") or inj_deg.get("action") or "").strip().lower()
                else:
                    dec = str(inj_deg).strip().lower()
                if dec in ("leave_shop", "leave", "proceed", "skip", "continue", ""):
                    post_fn = post_for_dispatch or _default_api_post
                    _should_sleep_deg = post_fn is _default_api_post
                    res1 = post_fn({"action": "proceed"})
                    log(f"[Shop Degraded] Exiting unreadable shop via proceed -> {res1.get('status') if isinstance(res1, dict) else res1}")
                    if _should_sleep_deg:
                        time.sleep(0.6)
                    still_err = False
                    try:
                        probe = api_get()
                        still_err, _ = _detect_shop_serialization_error(probe)
                    except Exception as exc2:
                        still_err, _ = _detect_shop_serialization_error(exc2)
                    if still_err:
                        res2 = post_fn({"action": "proceed"})
                        log(f"[Shop Degraded] Second proceed to leave MerchantRoom -> {res2.get('status') if isinstance(res2, dict) else res2}")
                        if _should_sleep_deg:
                            time.sleep(0.6)
                    steps += 1
                    continue

            synthetic_shop_state = {
                "state_type": "shop",
                "act": run_history.get("act", 1),
                "floor": run_history.get("floor", 1),
            }
            save_run_history_to_cache(cache)
            raw_deg_yield = {
                "status": "YIELD_FOR_AGENT",
                "yield_type": "OUT_OF_COMBAT_DECISION",
                "screen_type": "shop",
                "shop_degraded": True,
                "mod_error": shop_err_detail,
                "message": (
                    "STS2_MCP BuildShopState HTTP 500 (MerchantRoom.GetLocalInventory missing). "
                    "Shop manually in-game and inject {\"decision\": \"continue\"} or inject {\"decision\": \"leave_shop\"} to exit via proceed."
                ),
                "degraded_actions": [
                    {"decision": "leave_shop"},
                    {"decision": "proceed"},
                    {"decision": "continue"},
                ],
                "deck_profile": compile_deck_profile(
                    get_current_deck(),
                    relics=run_history.get("tracked_relics"),
                    character=run_history.get("character", ""),
                ),
                "route_context": dict(run_history.get("route_context") or {}),
            }
            envelope = build_yield_envelope(
                raw_deg_yield,
                synthetic_shop_state,
                autonomy_mode=autonomy_mode,
                steps_executed=steps,
                combat_mode=_resolve_combat_mode(combat_mode, None),
            )
            cache.set_last_yield(envelope)
            return envelope

        if hasattr(cache, "consume_combat_decision"):
            cache.consume_combat_decision("shop_degraded", "active")
        stype = state.get("state_type", "unknown")
        if stype == "menu" and hasattr(cache, "consume_combat_decision"):
            pending_menu_recap = cache.consume_combat_decision("loss_recap", "active")
            if pending_menu_recap is not None:
                is_mock = (api_post_fn is not None or api_get_fn is not None)
                effective_recap_dir = recap_dir or (_state_mod.RECAP_DIR if _state_mod.RECAP_DIR != _DEFAULT_RECAP_DIR else None)
                should_write_recap = (not is_mock) or (effective_recap_dir is not None)
                snap = pending_menu_recap.get("yield_snapshot") if isinstance(pending_menu_recap, dict) else None
                if isinstance(snap, dict):
                    for _k in ("act", "floor", "character", "seed", "death_cause", "ancient_choice"):
                        if snap.get(_k) not in (None, "") and run_history.get(_k) in (None, "", 0):
                            run_history[_k] = snap[_k]
                    if snap.get("killer") and (not run_history.get("last_enemy") or run_history.get("last_enemy") == "未知敌人"):
                        run_history["last_enemy"] = snap["killer"]
                    if snap.get("picked_cards") and not run_history.get("picked_cards"):
                        run_history["picked_cards"] = list(snap["picked_cards"])
                    if snap.get("act_digests") and not run_history.get("act_digests"):
                        run_history["act_digests"] = list(snap["act_digests"])
                    if snap.get("decision_journal") and not run_history.get("decision_journal"):
                        run_history["decision_journal"] = list(snap["decision_journal"])
                    if snap.get("model_version") and not run_history.get("model_version"):
                        run_history["model_version"] = snap["model_version"]
                raw_ref = ""
                recap_model = _extract_model_from_payload(pending_menu_recap)
                resolved_model = recap_model or _clean_model_version(run_history.get("model_version")) or cli_or_env_model
                if resolved_model:
                    run_history["model_version"] = resolved_model
                if isinstance(pending_menu_recap, dict) and pending_menu_recap.get("decision") != "skip":
                    raw_ref = str(pending_menu_recap.get("reflection") or pending_menu_recap.get("ai_reflection") or pending_menu_recap.get("summary") or "")
                clean_ref = re.sub(r"\s+", " ", raw_ref).strip()[:300]
                ai_reflection_recorded = bool(clean_ref)
                run_history["loss_recap_pending"] = False
                eff_cm = "manual (ooc_only)" if autonomy_mode == "ooc_only" else _resolve_combat_mode(combat_mode, None)
                if should_write_recap:
                    write_run_recap(
                        is_win=False,
                        ai_reflection=clean_ref or None,
                        model_version=resolved_model or None,
                        recap_dir=effective_recap_dir,
                        sleep_delay=(0.0 if is_mock else None),
                        autonomy_mode=autonomy_mode,
                        game_mode=run_history.get("game_mode") or run_history.get("target_game_mode"),
                        combat_mode=eff_cm,
                        ascension=run_history.get("ascension"),
                    )
                res_summary = {
                    "status": "RUN_COMPLETE",
                    "victory": False,
                    "final_hp": 0,
                    "act": run_history.get("act", 1),
                    "floor": run_history.get("floor", 1),
                    "ascension": run_history.get("ascension"),
                    "game_mode": run_history.get("game_mode") or run_history.get("target_game_mode") or "standard",
                    "combat_mode": eff_cm,
                    "character": run_history.get("character", ""),
                    "seed": run_history.get("seed", ""),
                    "model_version": resolved_model or "未注明",
                    "autonomy_mode": autonomy_mode,
                    "steps_executed": steps,
                    "ai_reflection_recorded": ai_reflection_recorded,
                    "returned_to_menu": True,
                    "recap_written_from_snapshot": True,
                }
                cache.clear_combat_potion_decisions(keep_active=False, clear_all_combat_transient=True, clear_ooc=True)
                cache.clear_run_state(clear_seed=False)
                cache.clear_last_yield()
                _cleanup_act_handoff_file(cache, is_mock=is_mock)
                reset_run_history(preserve_config=True)
                return res_summary
        in_cmb = is_in_combat_context(state)
        if in_cmb:
            ly_prev = cache.get_last_yield()
            if isinstance(ly_prev, dict) and ly_prev.get("yield_type") == "USER_OUT_OF_COMBAT":
                cache.clear_last_yield()
        else:
            ly_prev = cache.get_last_yield()
            if isinstance(ly_prev, dict) and ly_prev.get("yield_type") == "USER_IN_COMBAT":
                cache.clear_last_yield()
        _is_waiting_for_user = (
            (autonomy_mode == "combat_only" and not in_cmb)
            or (autonomy_mode == "ooc_only" and in_cmb)
        )
        progress_sig = _compute_progress_sig(state)
        if _is_waiting_for_user:
            stuck_counter = 0
            last_state_type = progress_sig
        elif progress_sig == last_state_type:
            stuck_counter += 1
            if stuck_counter >= 30:
                log(f"[CIRCUIT_BREAKER] Stuck loop detected in state '{stype}' (stuck_counter={stuck_counter}). Halting.")
                return {
                    "status": "ERROR",
                    "error": f"Circuit breaker tripped: stuck in state '{stype}' for >= 30 iterations",
                    "autonomy_mode": autonomy_mode,
                    "steps_executed": steps,
                }
            elif stuck_counter > 25:
                post_fn = post_for_dispatch or _default_api_post
                if (not in_cmb) and stype in ("rewards", "rest_site", "shop", "fake_merchant", "treasure", "overlay"):
                    log(f"[WARNING] Potential soft-lock in {stype} (stuck_counter={stuck_counter}), trying proceed...")
                    post_fn({"action": "proceed"})
                else:
                    log(f"[WARNING] Potential soft-lock in {stype} (stuck_counter={stuck_counter}), waiting for circuit breaker...")
        else:
            stuck_counter = 0
            last_state_type = progress_sig

        eff_char = character or run_history.get("target_character") or None
        if auto_start and not eff_char:
            eff_char = "RANDOM_CHARACTER"
        eff_gm = game_mode or run_history.get("target_game_mode") or None
        eff_asc = ascension if ascension is not None else run_history.get("target_ascension")
        outcome = dispatch_state(
            state,
            api_post_fn=post_for_dispatch,
            session_cache=cache,
            yield_for_agent=True,
            auto_start=auto_start,
            character=eff_char,
            no_act_yield=no_act_yield,
            model_version=(cli_or_env_model or run_history.get("model_version") or None),
            combat_mode=(combat_mode if (combat_mode and str(combat_mode).strip().lower() in INTERNAL_COMBAT_MODES) else None),
            autonomy_mode=autonomy_mode,
            game_mode=eff_gm,
            ascension=eff_asc,
            api_get_profile_fn=api_get_profile_fn,
            api_get_fn=api_get,
        )
        if cli_or_env_model and not run_history.get("model_version"):
            _set_run_model_version(cli_or_env_model)
        kind = outcome["kind"]

        if kind == "YIELD":
            yt_pay = outcome["payload"].get("yield_type")
            should_wait_poll = (yt_pay == "USER_OUT_OF_COMBAT" and wait_ooc_enabled) or (yt_pay == "USER_IN_COMBAT" and wait_cmb_enabled)
            if should_wait_poll:
                can_continue_wait = (
                    (ooc_polls < max_steps)
                    if is_mock
                    else (wait_deadline is None or time.monotonic() < wait_deadline)
                )
                if can_continue_wait:
                    ooc_polls += 1
                    if stype != "menu":
                        save_run_history_to_cache(cache)
                    if not is_mock:
                        time.sleep(poll_delay)
                    continue
            if stype != "menu":
                save_run_history_to_cache(cache, save=True)
            envelope = build_yield_envelope(
                outcome["payload"],
                state,
                autonomy_mode=autonomy_mode,
                steps_executed=steps,
                combat_mode=eff_combat_mode,
            )
            cache.set_last_yield(envelope)
            return envelope

        if kind == "GAME_OVER":
            flush_shop_session_summary()
            is_mock = (api_post_fn is not None or api_get_fn is not None)
            effective_recap_dir = recap_dir or (_state_mod.RECAP_DIR if _state_mod.RECAP_DIR != _DEFAULT_RECAP_DIR else None)
            should_write_recap = (not is_mock) or (effective_recap_dir is not None)
            go_data = state.get("game_over") or {}
            raw_killer = str(go_data.get("killer") or go_data.get("killed_by") or "").strip()
            if (not outcome["victory"]) and raw_killer and raw_killer.upper() not in ("NONE", "NONE.NONE"):
                run_history["last_enemy"] = raw_killer

            ai_reflection_recorded = False
            if not outcome["victory"]:
                inj_recap = (
                    cache.consume_combat_decision("loss_recap", "active")
                    if hasattr(cache, "consume_combat_decision")
                    else None
                )
                if inj_recap is None:
                    run_history["loss_recap_pending"] = True
                    save_run_history_to_cache(cache, save=True)
                    player = state.get("player") or {}
                    deck_profile = compile_deck_profile(
                        get_current_deck(state),
                        relics=player.get("relics"),
                        character=player.get("character", run_history.get("character", "")),
                    )
                    recap_yield = {
                        "status": "YIELD_FOR_AGENT",
                        "yield_type": "LOSS_RECAP_SUMMARY",
                        "screen_type": "game_over",
                        "act": run_history.get("act", 1),
                        "floor": run_history.get("floor", 1),
                        "character": run_history.get("character", ""),
                        "seed": run_history.get("seed", ""),
                        "killer": run_history.get("last_enemy", "未知敌人"),
                        "death_cause": run_history.get("death_cause", ""),
                        "ancient_choice": run_history.get("ancient_choice", ""),
                        "picked_cards": list(run_history.get("picked_cards") or []),
                        "act_digests": list(run_history.get("act_digests") or []),
                        "decision_journal": list(run_history.get("decision_journal") or []),
                        "deck_profile": deck_profile,
                        "model_version": _clean_model_version(run_history.get("model_version")) or cli_or_env_model,
                        "max_reflection_chars": 300,
                    }
                    envelope = build_yield_envelope(
                        recap_yield,
                        state,
                        autonomy_mode=autonomy_mode,
                        steps_executed=steps,
                        combat_mode=_resolve_combat_mode(combat_mode, None),
                    )
                    cache.set_last_yield(envelope)
                    return envelope

                raw_ref = ""
                recap_model = _extract_model_from_payload(inj_recap)
                resolved_model = recap_model or _clean_model_version(run_history.get("model_version")) or cli_or_env_model
                if resolved_model:
                    run_history["model_version"] = resolved_model
                if isinstance(inj_recap, dict) and inj_recap.get("decision") != "skip":
                    raw_ref = str(inj_recap.get("reflection") or inj_recap.get("ai_reflection") or inj_recap.get("summary") or "")
                clean_ref = re.sub(r"\s+", " ", raw_ref).strip()[:300]
                ai_reflection_recorded = bool(clean_ref)
                run_history["loss_recap_pending"] = False
                if should_write_recap:
                    write_run_recap(
                        is_win=False,
                        ai_reflection=clean_ref or None,
                        model_version=resolved_model or None,
                        recap_dir=effective_recap_dir,
                        sleep_delay=(0.0 if is_mock else None),
                        autonomy_mode=autonomy_mode,
                        game_mode=run_history.get("game_mode") or run_history.get("target_game_mode"),
                        combat_mode=("manual (ooc_only)" if autonomy_mode == "ooc_only" else eff_combat_mode),
                        ascension=run_history.get("ascension"),
                    )
            else:
                resolved_model = _clean_model_version(run_history.get("model_version")) or cli_or_env_model
                if resolved_model:
                    run_history["model_version"] = resolved_model
                if should_write_recap:
                    write_run_recap(
                        is_win=True,
                        model_version=resolved_model or None,
                        recap_dir=effective_recap_dir,
                        sleep_delay=(0.0 if is_mock else None),
                        autonomy_mode=autonomy_mode,
                        game_mode=run_history.get("game_mode") or run_history.get("target_game_mode"),
                        combat_mode=("manual (ooc_only)" if autonomy_mode == "ooc_only" else eff_combat_mode),
                        ascension=run_history.get("ascension"),
                    )

            disp_final_hp = outcome["final_hp"]
            if outcome["victory"] and disp_final_hp == 0 and int(run_history.get("last_alive_hp") or 0) > 0:
                disp_final_hp = int(run_history["last_alive_hp"])
            res_summary = {
                "status": "RUN_COMPLETE",
                "victory": outcome["victory"],
                "final_hp": disp_final_hp,
                "act": run_history.get("act", 1),
                "floor": run_history.get("floor", 1),
                "ascension": run_history.get("ascension"),
                "game_mode": run_history.get("game_mode") or run_history.get("target_game_mode") or "standard",
                "combat_mode": ("manual (ooc_only)" if autonomy_mode == "ooc_only" else eff_combat_mode),
                "character": run_history.get("character", ""),
                "seed": run_history.get("seed", ""),
                "model_version": resolved_model or "未注明",
                "autonomy_mode": autonomy_mode,
                "steps_executed": steps,
            }
            if not outcome["victory"]:
                res_summary["ai_reflection_recorded"] = ai_reflection_recorded
            if autonomy_mode != "combat_only":
                try:
                    adv_res = _advance_game_over_to_main_menu(
                        state,
                        api_get_fn=api_get,
                        api_post_fn=(post_for_dispatch or _default_api_post),
                        is_mock=is_mock,
                    )
                    res_summary["returned_to_menu"] = bool(adv_res.get("returned_to_menu", False))
                    res_summary["game_over_actions"] = list(adv_res.get("actions") or [])
                except Exception as exc:
                    log(f"GAME_OVER main_menu return skipped: {exc}")
            cache.clear_combat_potion_decisions(keep_active=False, clear_all_combat_transient=True, clear_ooc=True)
            cache.clear_run_state(clear_seed=False)
            cache.clear_last_yield()
            _cleanup_act_handoff_file(cache, is_mock=is_mock)
            reset_run_history(preserve_config=True)
            return res_summary

        if kind == "QUIT":
            return {
                "status": "QUIT",
                "actions": list(outcome.get("actions") or []),
                "exited": bool(outcome.get("exited", True)),
                "autonomy_mode": autonomy_mode,
                "steps_executed": steps,
            }

        if kind == "MENU":
            return {
                "status": "AT_MENU",
                "menu_screen": outcome.get("menu_screen", ""),
                "autonomy_mode": autonomy_mode,
                "steps_executed": steps,
            }

        steps += 1

    save_run_history_to_cache(cache)
    return {
        "status": "MAX_STEPS_REACHED",
        "autonomy_mode": autonomy_mode,
        "steps_executed": steps,
        "last_state_type": last_state_type or "",
    }


def _find_matching_unknown_card(
    card_id: str,
    unknown_cards: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    cid_norm = str(card_id or "").upper().replace("CARD.", "").strip()
    for uc in unknown_cards or []:
        uc_id = str(uc.get("card_id") or "").upper().replace("CARD.", "").strip()
        if cid_norm and uc_id == cid_norm:
            return uc
    return None


def _store_card_scalar_entry(
    session_cache: SessionCache,
    card_id: str,
    scalar_entry: Dict[str, Any],
    unknown_cards: List[Dict[str, Any]],
    default_bucket: str,
) -> Dict[str, Any]:
    norm_cid = str(card_id or "").upper().replace("CARD.", "").strip()
    clean_entry = dict(scalar_entry or {})
    ctx_sens_explicit = clean_entry.pop("context_sensitive", None)
    explicit_rtext = clean_entry.pop("residual_text", None) or clean_entry.pop("description", None)
    bucket = str(clean_entry.pop("state_bucket", "") or default_bucket or "DEFAULT")

    matched = _find_matching_unknown_card(norm_cid, unknown_cards)
    if ctx_sens_explicit is not None:
        ctx_sens = bool(ctx_sens_explicit)
    elif matched is not None:
        ctx_sens = bool(matched.get("context_sensitive", False))
    else:
        ctx_sens = False

    scalars = dict(clean_entry.get("scalars")) if isinstance(clean_entry.get("scalars"), dict) else clean_entry
    residual_text = explicit_rtext
    if not residual_text and matched is not None:
        residual_text = matched.get("residual_key") or matched.get("description") or ""
    if residual_text is None:
        residual_text = ""

    session_cache.set_combat_scalar(
        norm_cid,
        residual_text,
        scalars,
        context_sensitive=ctx_sens,
        state_bucket=bucket,
    )
    # Also seed raw description key when distinct from residual_key so lookup always hits cleanly
    if matched is not None and not explicit_rtext:
        raw_desc = str(matched.get("description") or "")
        if raw_desc and raw_desc != residual_text:
            session_cache.set_combat_scalar(
                norm_cid,
                raw_desc,
                scalars,
                context_sensitive=ctx_sens,
                state_bucket=bucket,
            )

    return {"card_id": norm_cid, "context_sensitive": ctx_sens, "bucket": bucket}


def _store_enemy_scalar_entry(
    session_cache: SessionCache,
    status_key: str,
    scalar_entry: Dict[str, Any],
    unknown_statuses: List[Dict[str, Any]],
    default_bucket: str,
) -> Dict[str, Any]:
    clean = dict(scalar_entry or {})
    ctx_sens = bool(clean.pop("context_sensitive", False))
    explicit_rtext = clean.pop("residual_text", None) or clean.pop("description", None)
    bucket = str(clean.pop("state_bucket", "") or default_bucket or "DEFAULT")
    scalars = dict(clean.get("scalars")) if isinstance(clean.get("scalars"), dict) else clean

    matched = None
    for st in unknown_statuses or []:
        if status_key in (st.get("cache_key"), st.get("status_id"), st.get("name")):
            matched = st
            break

    ckey = (matched.get("cache_key") if matched else status_key) or status_key
    rtext = explicit_rtext or (
        (matched.get("description") or matched.get("name") or matched.get("status_id") or "")
        if matched
        else status_key
    )
    session_cache.set_combat_scalar(
        ckey, rtext, scalars, context_sensitive=ctx_sens, state_bucket=bucket
    )
    if matched is not None and matched.get("status_id") and matched["status_id"] != rtext:
        session_cache.set_combat_scalar(
            ckey, matched["status_id"], scalars, context_sensitive=ctx_sens, state_bucket=bucket
        )
    return {"status_key": ckey, "context_sensitive": ctx_sens}


def _infer_ooc_decision_key(
    payload: Any,
    screen_hint: Optional[str] = None,
) -> str:
    if screen_hint and screen_hint in OUT_OF_COMBAT_SCREENS | {"card_select", "bundle_select", "hand_select", "menu", "popup"}:
        return screen_hint
    if isinstance(payload, dict):
        if "shop_plan" in payload:
            return "shop"
        if "node_index" in payload or "option_idx" in payload:
            return "map"
        if "bundle_index" in payload:
            return "bundle_select"
        if "relic_index" in payload:
            return "relic_select"
        dec = str(payload.get("decision") or payload.get("action") or "").lower()
        if dec in ("start_run", "new_run", "start", "embark", "continue", "resume", "quit", "exit", "yes", "no") or (
            "character" in payload and "card_id" not in payload
        ):
            return "menu"
        if dec in ("smith", "rest", "upgrade", "heal", "dig", "lift", "train", "cook", "kindle", "clone", "hatch", "evolve", "restore", "mend"):
            return "rest_site"
        if "option_index" in payload:
            return "event"
        if "target_card_ids" in payload or "indices" in payload or "target_card_id" in payload:
            return "card_select"
        if dec in ("replace_potion", "skip_potion", "discard_and_claim", "claim_reward") or "discard_slot" in payload or "replace_slot" in payload:
            return "rewards"
        if dec in ("reroll", "reroll_card_reward", "sacrifice", "sacrifice_card_reward", "paels_wing", "pick", "skip", "skip_card_reward"):
            return "card_reward"
    return "out_of_combat"


def normalize_and_apply_injection(
    payload: Any,
    session_cache: SessionCache,
    last_yield: Optional[Dict[str, Any]] = None,
    current_state: Optional[Dict[str, Any]] = None,
    write_handoff: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Normalizes an AI Agent JSON payload and stores scalars / decisions in SessionCache.
    """
    data = json.loads(payload) if isinstance(payload, str) else payload
    ly = last_yield if last_yield is not None else session_cache.get_last_yield()
    ly_ctx = (ly or {}).get("state_context") or {}
    ly_type = str((ly or {}).get("yield_type") or "")
    ly_screen = str((ly or {}).get("screen_type") or "")
    cur_stype = str((current_state or {}).get("state_type") or "")

    explicit_type = str(data.get("yield_type") or "") if isinstance(data, dict) else ""
    explicit_screen = str(data.get("screen_type") or "") if isinstance(data, dict) else ""

    target_yield_type = explicit_type or ly_type
    target_screen = explicit_screen or ly_screen or (cur_stype if cur_stype in OUT_OF_COMBAT_SCREENS | {"card_select", "bundle_select", "menu", "popup"} else "")

    unknown_cards = ly_ctx.get("unknown_cards") or []
    unknown_statuses = ly_ctx.get("unknown_enemy_statuses") or []
    default_bucket = str(ly_ctx.get("state_bucket") or "DEFAULT")

    inj_model = _extract_model_from_payload(data)
    if inj_model:
        _set_run_model_version(inj_model, session_cache=session_cache)

    # 0A. Cross-Act Context Compaction Checkpoint (ACT_TRANSITION)
    act_dec = str(data.get("decision") or data.get("action") or "").strip().lower() if isinstance(data, dict) else str(data or "").strip().lower()
    is_act_payload = (
        target_yield_type == "ACT_TRANSITION"
        or target_screen == "act_transition"
        or (isinstance(data, dict) and "act_note" in data)
        or act_dec in ("ack", "acknowledge", "continue_act")
    )
    if is_act_payload:
        act_note = str(data.get("act_note") or data.get("note") or "").strip() if isinstance(data, dict) else ""
        to_act_val = ly_ctx.get("to_act") or (data.get("to_act") if isinstance(data, dict) else None)
        from_act_val = ly_ctx.get("from_act") or (data.get("from_act") if isinstance(data, dict) else None)
        to_act_int: Optional[int] = None
        if to_act_val is not None:
            try:
                to_act_int = int(to_act_val)
                run_history["last_acknowledged_act"] = max(
                    int(run_history.get("last_acknowledged_act") or 0),
                    to_act_int,
                )
            except Exception:
                to_act_int = None

        digests = run_history.get("act_digests") or []
        if act_note and digests:
            target_from_act: Optional[int] = None
            if from_act_val is not None:
                try:
                    target_from_act = int(from_act_val)
                except Exception:
                    target_from_act = None
            elif to_act_int is not None:
                target_from_act = to_act_int - 1

            matched_digest = None
            if target_from_act is not None:
                for d in digests:
                    if isinstance(d, dict) and d.get("act") == target_from_act:
                        matched_digest = d
                        break
            if matched_digest is not None:
                matched_digest["agent_note"] = act_note
            else:
                digests[-1]["agent_note"] = act_note

        if to_act_int is not None:
            for _act_key in (f"to_{to_act_int}", "pending_ack", "active"):
                session_cache.consume_combat_decision("act_transition", _act_key)
        else:
            norm_act = {"decision": "ack", "act_note": act_note}
            session_cache.set_combat_decision("act_transition", "pending_ack", norm_act)
        handoff_sum = build_act_handoff_summary(
            state=current_state,
            session_cache=session_cache,
            act_note=act_note,
            to_act=to_act_int or run_history.get("last_acknowledged_act"),
        )
        run_history["_journal_digest_cursor"] = len(run_history.get("decision_journal") or [])
        save_run_history_to_cache(session_cache)
        is_test_env = ("unittest" in sys.modules or "pytest" in sys.modules)
        handoff_path = _write_act_handoff_file(
            handoff_sum,
            session_cache=session_cache,
            is_mock=(not bool(write_handoff)) if write_handoff is not None else is_test_env,
        )
        session_cache.clear_last_yield()
        applied_act: Dict[str, Any] = {
            "applied_type": "ACT_TRANSITION",
            "acknowledged_act": run_history.get("last_acknowledged_act"),
            "act_note": act_note,
            "handoff_summary": handoff_sum,
        }
        if handoff_path:
            applied_act["act_handoff_file"] = handoff_path
        return applied_act

    # 0B. Defeat Causal Recap Summary (LOSS_RECAP_SUMMARY)
    is_loss_recap_payload = (
        target_yield_type == "LOSS_RECAP_SUMMARY"
        or target_screen == "game_over"
        or (isinstance(data, dict) and any(k in data for k in ("reflection", "ai_reflection")))
    )
    if is_loss_recap_payload:
        if isinstance(data, dict):
            raw_ref = data.get("reflection")
            if raw_ref is None:
                raw_ref = data.get("ai_reflection")
            if raw_ref is None:
                raw_ref = data.get("summary")
            rec_dec = str(data.get("decision") or data.get("action") or "").strip().lower()
            if rec_dec in ("skip", "none") and raw_ref is None:
                norm_recap = {"decision": "skip", "reflection": "", "model": inj_model}
            else:
                clean_ref = re.sub(r"\s+", " ", str(raw_ref or "")).strip()[:300]
                norm_recap = {"decision": "submit" if clean_ref else "skip", "reflection": clean_ref, "model": inj_model}
        else:
            clean_ref = re.sub(r"\s+", " ", str(data or "")).strip()[:300]
            norm_recap = {"decision": "submit" if clean_ref else "skip", "reflection": clean_ref, "model": inj_model}
        if ly_type == "LOSS_RECAP_SUMMARY" and isinstance(ly_ctx, dict):
            norm_recap["yield_snapshot"] = {
                k: (list(ly_ctx[k]) if isinstance(ly_ctx.get(k), list) else ly_ctx.get(k))
                for k in (
                    "act", "floor", "character", "seed", "killer",
                    "death_cause", "ancient_choice", "picked_cards",
                    "act_digests", "decision_journal", "model_version",
                )
                if ly_ctx.get(k) not in (None, "")
            }
        run_history["loss_recap_pending"] = False
        save_run_history_to_cache(session_cache)
        session_cache.set_combat_decision("loss_recap", "active", norm_recap)
        session_cache.clear_last_yield()
        return {
            "applied_type": "LOSS_RECAP_SUMMARY",
            "decision": norm_recap["decision"],
            "reflection_chars": len(norm_recap["reflection"]),
            "model_version": inj_model or run_history.get("model_version", ""),
        }

    # 0C. Combat Turn Plan (COMBAT_TURN_PLAN)
    is_turn_plan_payload = (
        target_yield_type == "COMBAT_TURN_PLAN"
        or (isinstance(data, dict) and ("accept_advisor" in data or "plan" in data))
    )
    if is_turn_plan_payload and isinstance(data, dict):
        if data.get("accept_advisor"):
            advisor = ly_ctx.get("combat_advisor")
            if not isinstance(advisor, dict) and current_state is not None:
                advisor = build_combat_advisor(current_state, session_cache=session_cache)
            advisor = advisor or {}
            if advisor.get("has_guaranteed_lethal") and advisor.get("lethal_sequence"):
                seq = list(advisor["lethal_sequence"])
            else:
                seq = list(advisor.get("recommended_sequence") or [{"action": "end_turn", "force": False, "label": "End Turn"}])
            plan_obj = {
                "steps": seq,
                "source": "advisor",
                "round": ly_ctx.get("round"),
                "expected_snapshot": None,
            }
            session_cache.set_combat_decision("combat_turn_plan", "active", plan_obj)
            session_cache.clear_last_yield()
            return {
                "applied_type": "COMBAT_TURN_PLAN",
                "source": "advisor",
                "steps_queued": len(seq),
            }
        if isinstance(data.get("plan"), list):
            seq = [dict(s) for s in data["plan"] if isinstance(s, dict)]
            plan_obj = {
                "steps": seq,
                "source": "agent",
                "round": ly_ctx.get("round"),
                "expected_snapshot": None,
            }
            session_cache.set_combat_decision("combat_turn_plan", "active", plan_obj)
            session_cache.clear_last_yield()
            return {
                "applied_type": "COMBAT_TURN_PLAN",
                "source": "agent",
                "steps_queued": len(seq),
            }


    # 0S. Startup Single-Choice Setup Configuration (RUN_SETUP_PROMPT)
    is_setup_payload = (
        target_yield_type == "RUN_SETUP_PROMPT"
        or (isinstance(data, dict) and any(k in data for k in ("run_mode", "setup_confirmed")))
    )
    if is_setup_payload and isinstance(data, dict):
        at_menu = (ly_screen == "menu" or cur_stype == "menu")
        has_explicit_gm = ("game_mode" in data and data.get("game_mode") not in (None, ""))
        chosen_rm = str(data.get("run_mode") or data.get("mode") or run_history.get("autonomy_mode") or "coach").strip().lower()
        if chosen_rm not in VALID_AUTONOMY_MODES:
            chosen_rm = "coach"
        if at_menu or has_explicit_gm:
            chosen_gm = _normalize_game_mode_option(data.get("game_mode") or "standard")
        else:
            chosen_gm = str(run_history.get("game_mode") or "standard").strip().lower() or "standard"
        chosen_cm = str(data.get("combat_mode") or run_history.get("combat_mode") or "smart").strip().lower()
        if chosen_cm not in VALID_COMBAT_MODES:
            chosen_cm = "smart"
        chosen_char = _normalize_character_option(data.get("character") or run_history.get("target_character") or "RANDOM_CHARACTER")
        chosen_asc = _normalize_ascension_option(data.get("ascension"))

        run_history["autonomy_mode"] = chosen_rm
        run_history["combat_mode"] = chosen_cm
        if chosen_gm == "continue":
            if run_history.get("target_game_mode") == "continue":
                run_history["target_game_mode"] = ""
        elif at_menu or has_explicit_gm:
            run_history["target_game_mode"] = chosen_gm
            run_history["game_mode"] = chosen_gm
        if at_menu or ("character" in data):
            run_history["target_character"] = chosen_char
        if chosen_gm != "continue" and (at_menu or ("ascension" in data)):
            run_history["target_ascension"] = chosen_asc
            if isinstance(chosen_asc, int):
                run_history["ascension"] = chosen_asc
        run_history["setup_confirmed"] = True
        save_run_history_to_cache(session_cache)

        # If we were at menu during setup prompt, forward start/continue intent cleanly
        if at_menu and chosen_rm != "combat_only":
            menu_dec = "continue" if chosen_gm == "continue" else "start_run"
            session_cache.set_combat_decision("menu", "active", {
                "decision": menu_dec,
                "character": chosen_char,
                "game_mode": chosen_gm,
                "ascension": chosen_asc,
                "model": inj_model or run_history.get("model_version", ""),
            })

        log(
            f"[Setup] RunMode={chosen_rm} | InGameMode={chosen_gm} / 战斗:{'manual (ooc_only)' if chosen_rm == 'ooc_only' else chosen_cm} "
            f"| Character={chosen_char} | Ascension={chosen_asc}"
        )
        session_cache.clear_last_yield()
        return {
            "applied_type": "RUN_SETUP_PROMPT",
            "run_mode": chosen_rm,
            "game_mode": chosen_gm,
            "combat_mode": chosen_cm,
            "character": chosen_char,
            "ascension": chosen_asc,
        }
    # 0D. Combat-Only / OOC-Only User Resume (USER_OUT_OF_COMBAT / USER_IN_COMBAT)
    ooc_res_dec = str(data.get("decision") or data.get("action") or "").strip().lower() if isinstance(data, dict) else str(data or "").strip().lower()
    if target_yield_type in ("USER_OUT_OF_COMBAT", "USER_IN_COMBAT") or (
        ooc_res_dec == "resume" and target_screen != "menu" and target_yield_type != "OUT_OF_COMBAT_DECISION"
    ):
        session_cache.clear_last_yield()
        return {
            "applied_type": target_yield_type or "USER_OUT_OF_COMBAT",
            "decision": ooc_res_dec or "resume",
        }

    is_explicit_ooc_context = (
        target_yield_type == "OUT_OF_COMBAT_DECISION"
        or target_screen in (OUT_OF_COMBAT_SCREENS | {"card_select", "bundle_select", "menu", "rest_site", "shop", "fake_merchant", "event", "map", "rewards", "treasure"})
    )

    # 1. Potion Stop-Loss Decision
    is_potion_payload = False
    if not is_explicit_ooc_context or target_yield_type == "POTION_STOP_LOSS":
        if isinstance(data, dict):
            pot_dec = str(data.get("decision") or data.get("action") or "").lower()
            if target_yield_type == "POTION_STOP_LOSS" or (
                not is_explicit_ooc_context and (
                    pot_dec in ("use_potion", "hold_potions")
                    or (pot_dec in ("use", "hold") and ("slot" in data or target_yield_type == "POTION_STOP_LOSS"))
                )
            ):
                is_potion_payload = True
        elif target_yield_type == "POTION_STOP_LOSS" and isinstance(data, str):
            is_potion_payload = True

    if is_potion_payload:
        session_cache.set_combat_decision("potion", "active", data)
        session_cache.clear_last_yield()
        return {"applied_type": "POTION_STOP_LOSS", "decision_key": "potion"}

    # 2. Combat JIT Scalar Pricing
    is_jit_payload = False
    if isinstance(data, dict):
        has_direct_scalar_keys = any(k in data for k in COMBAT_JIT_SCALAR_KEYS | ENEMY_JIT_SCALAR_KEYS)
        has_pure_jit_envelope = any(k in data for k in ("card_scalars", "enemy_scalars", "unknown_cards", "unknown_enemy_statuses"))
        ooc_action_decisions = {
            "smith", "rest", "upgrade", "cook", "dig", "lift", "kindle", "clone", "hatch", "evolve", "restore",
            "pick", "skip", "reroll", "sacrifice", "leave", "leave_shop", "proceed", "confirm", "ack", "continue",
            "replace_potion", "skip_potion", "discard_and_claim", "claim_reward",
        }
        dec_token = str(data.get("decision") or data.get("action") or "").strip().lower()
        if target_yield_type == "COMBAT_JIT_PRICING":
            is_jit_payload = True
        elif not is_explicit_ooc_context and dec_token not in ooc_action_decisions:
            has_jit_envelope_keys = any(
                k in data for k in ("card_scalars", "cards", "unknown_cards", "enemy_scalars", "enemy_statuses", "unknown_enemy_statuses", "scalars", "card_id")
            )
            if has_jit_envelope_keys or has_direct_scalar_keys:
                is_jit_payload = True
        elif has_pure_jit_envelope or has_direct_scalar_keys:
            is_jit_payload = True

    if is_jit_payload and isinstance(data, dict):
        recorded_cards: List[Dict[str, Any]] = []
        recorded_statuses: List[Dict[str, Any]] = []
        top_bucket = str(data.get("state_bucket") or default_bucket or "DEFAULT")

        for list_key in ("cards", "unknown_cards"):
            raw_c = data.get(list_key)
            if isinstance(raw_c, list):
                for item in raw_c:
                    if isinstance(item, dict) and item.get("card_id"):
                        recorded_cards.append(
                            _store_card_scalar_entry(session_cache, item["card_id"], item, unknown_cards, top_bucket)
                        )
            elif isinstance(raw_c, dict):
                for cid, entry in raw_c.items():
                    if isinstance(entry, dict):
                        recorded_cards.append(
                            _store_card_scalar_entry(session_cache, cid, entry, unknown_cards, top_bucket)
                        )

        if isinstance(data.get("card_scalars"), dict):
            for cid, entry in data["card_scalars"].items():
                if isinstance(entry, dict):
                    recorded_cards.append(
                        _store_card_scalar_entry(session_cache, cid, entry, unknown_cards, top_bucket)
                    )

        for st_key in ("enemy_statuses", "enemy_scalars", "unknown_enemy_statuses"):
            raw_es = data.get(st_key)
            if isinstance(raw_es, list):
                for item in raw_es:
                    if isinstance(item, dict):
                        skey = item.get("cache_key") or item.get("status_id") or item.get("name") or ""
                        if skey:
                            recorded_statuses.append(
                                _store_enemy_scalar_entry(session_cache, skey, item, unknown_statuses, top_bucket)
                            )
            elif isinstance(raw_es, dict):
                for skey, entry in raw_es.items():
                    if isinstance(entry, dict):
                        recorded_statuses.append(
                            _store_enemy_scalar_entry(session_cache, skey, entry, unknown_statuses, top_bucket)
                        )

        if data.get("card_id"):
            recorded_cards.append(
                _store_card_scalar_entry(session_cache, data["card_id"], data, unknown_cards, top_bucket)
            )
        elif isinstance(data.get("scalars"), dict):
            sc = data["scalars"]
            if sc and all(isinstance(v, dict) for v in sc.values()):
                for cid, entry in sc.items():
                    recorded_cards.append(
                        _store_card_scalar_entry(session_cache, cid, entry, unknown_cards, top_bucket)
                    )
            elif unknown_cards:
                merged = dict(sc)
                if "context_sensitive" in data:
                    merged["context_sensitive"] = data["context_sensitive"]
                for uc in unknown_cards[:1]:
                    recorded_cards.append(
                        _store_card_scalar_entry(session_cache, uc["card_id"], merged, unknown_cards, top_bucket)
                    )
        elif not recorded_cards and not recorded_statuses:
            if any(k in data for k in ENEMY_JIT_SCALAR_KEYS) and unknown_statuses:
                for st in unknown_statuses[:1]:
                    recorded_statuses.append(
                        _store_enemy_scalar_entry(session_cache, st["cache_key"], data, unknown_statuses, top_bucket)
                    )
            elif unknown_cards:
                for uc in unknown_cards[:1]:
                    recorded_cards.append(
                        _store_card_scalar_entry(session_cache, uc["card_id"], data, unknown_cards, top_bucket)
                    )

        session_cache.clear_last_yield()
        return {
            "applied_type": "COMBAT_JIT_PRICING",
            "cards_cached": recorded_cards,
            "enemy_statuses_cached": recorded_statuses,
        }

    # 3. Handover Hint #2: Normalize empty `{"indices": []}` for card_select -> `{"decision": "confirm"}`
    norm_data = dict(data) if isinstance(data, dict) else data
    is_card_select_target = (
        target_screen == "card_select"
        or target_yield_type == "COMBAT_CARD_SELECT_DECISION"
        or (isinstance(norm_data, dict) and "indices" in norm_data and target_screen not in ("hand_select",))
    )
    if (
        is_card_select_target
        and isinstance(norm_data, dict)
        and isinstance(norm_data.get("indices"), list)
        and len(norm_data["indices"]) == 0
        and not norm_data.get("decision")
        and not norm_data.get("action")
    ):
        norm_data = {"decision": "confirm"}

    # 4. Route combat popup vs out-of-combat decision key
    if target_yield_type == "COMBAT_GENERATED_CARD_CHOICE":
        dec_key = "combat_generated_card_choice"
    elif target_yield_type == "COMBAT_CARD_SELECT_DECISION":
        dec_key = "combat_card_select"
    elif target_yield_type == "COMBAT_HAND_SELECT_DECISION":
        dec_key = "combat_hand_select"
    else:
        if ly_ctx.get("shop_degraded") or explicit_screen == "shop_degraded":
            dec_key = "shop_degraded"
        else:
            dec_key = _infer_ooc_decision_key(norm_data, screen_hint=target_screen)
    session_cache.set_combat_decision(dec_key, "active", norm_data)
    session_cache.clear_last_yield()
    return {
        "applied_type": target_yield_type or "OUT_OF_COMBAT_DECISION",
        "decision_key": dec_key,
        "normalized_payload": norm_data,
    }


def _is_stale_ooc_yield(
    last_y: Optional[Dict[str, Any]],
    current_state: Optional[Dict[str, Any]],
) -> bool:
    """Return True when a persisted OUT_OF_COMBAT_DECISION no longer matches live state_type."""
    if not isinstance(last_y, dict) or not isinstance(current_state, dict):
        return False
    if str(last_y.get("yield_type") or "") != "OUT_OF_COMBAT_DECISION":
        return False
    ly_screen = str(last_y.get("screen_type") or "").strip().lower()
    cur_stype = str(current_state.get("state_type") or "").strip().lower()
    if not ly_screen or not cur_stype:
        return False
    checkable = {
        "map", "shop", "fake_merchant", "rest_site", "event",
        "card_reward", "relic_select", "crystal_sphere", "menu",
        "popup", "bundle_select", "card_select",
    }
    if ly_screen not in checkable:
        return False
    if ly_screen == "card_reward":
        if cur_stype == "card_reward":
            return False
        if bool(current_state.get("card_reward")):
            return False
        rewards = current_state.get("rewards")
        if isinstance(rewards, dict) and isinstance(rewards.get("card_reward"), dict):
            return False
        return True
    if ly_screen == "menu":
        return cur_stype not in ("menu", "character_select", "main_menu")
    if ly_screen == "popup":
        return cur_stype != "popup" and not bool(current_state.get("popup"))
    if ly_screen == "card_select":
        return cur_stype != "card_select" and not bool(current_state.get("card_select"))
    return cur_stype != ly_screen


def inject_and_continue(
    payload: Any,
    continue_run: bool = True,
    mode: Optional[str] = None,
    max_steps: int = 100,
    api_get_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    api_post_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    session_cache: Optional[SessionCache] = None,
    cache_path: Optional[str] = None,
    auto_start: bool = False,
    character: Optional[str] = None,
    no_act_yield: bool = False,
    recap_dir: Optional[str] = None,
    model_version: Optional[str] = None,
    combat_mode: Optional[str] = None,
    wait_ooc: float = 0.0,
    poll_interval: float = 0.5,
    wait_combat: float = 0.0,
    ask_setup: bool = False,
    game_mode: Optional[str] = None,
    ascension: Optional[Any] = None,
    api_get_profile_fn: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """
    Injects Agent decision/scalars into SessionCache and (unless `continue_run=False`)
    immediately resumes autopilot fast-forward until the next yield or run end.
    """
    cache = _resolve_session_cache(session_cache, cache_path=cache_path)
    _restore_if_cold_process(cache)
    dirty = False
    if mode:
        _resolve_autonomy_mode(mode, session_cache=cache, save=False)
        dirty = True
    if combat_mode:
        _resolve_combat_mode(combat_mode, session_cache=cache, save=False)
        dirty = True
    if _clean_model_version(model_version):
        _set_run_model_version(model_version, session_cache=cache, save=False)
        dirty = True
    if dirty and cache is not None and hasattr(cache, "save_run_state"):
        save_run_history_to_cache(cache)
    cur_state = None
    last_y = cache.get_last_yield()
    stale_yield_cleared: Optional[str] = None

    if last_y is None and api_get_fn is not None:
        try:
            cur_state = api_get_fn()
            sync_run_history_from_state(cur_state, session_cache=cache)
        except Exception:
            cur_state = None
    elif api_get_fn is None and api_post_fn is None:
        try:
            cur_state = _default_api_get()
            if isinstance(cur_state, dict):
                sync_run_history_from_state(cur_state, session_cache=cache)
                last_y = cache.get_last_yield()
                if last_y is not None and _is_stale_ooc_yield(last_y, cur_state):
                    stale_yield_cleared = str(last_y.get("screen_type") or "")
                    log(
                        f"[Inject] Cleared stale cached yield '{stale_yield_cleared}' "
                        f"(live state_type='{cur_state.get('state_type')}')."
                    )
                    cache.clear_last_yield()
                    last_y = None
        except Exception:
            cur_state = None

    # Avoid writing a clearly mismatched payload into the new screen slot after clearing a stale yield.
    parsed_payload = json.loads(payload) if isinstance(payload, str) else payload
    skip_apply = False
    if stale_yield_cleared and isinstance(cur_state, dict) and isinstance(parsed_payload, dict):
        has_explicit = bool(parsed_payload.get("yield_type") or parsed_payload.get("screen_type"))
        if not has_explicit and not any(k in parsed_payload for k in ("act_note", "reflection", "ai_reflection")):
            inferred_key = _infer_ooc_decision_key(parsed_payload, screen_hint=None)
            live_stype = str(cur_state.get("state_type") or "").strip().lower()
            if inferred_key != "out_of_combat" and live_stype and inferred_key != live_stype:
                skip_apply = True

    if skip_apply:
        applied: Dict[str, Any] = {
            "applied_type": "NONE",
            "stale_yield_cleared": stale_yield_cleared,
            "live_screen_type": str((cur_state or {}).get("state_type") or ""),
        }
        if not continue_run:
            return {
                "status": "STALE_YIELD_CLEARED",
                **applied,
                "cache_stats": cache.get_stats(),
            }
    else:
        applied = normalize_and_apply_injection(
            parsed_payload,
            session_cache=cache,
            last_yield=last_y,
            current_state=cur_state,
            write_handoff=_should_write_handoff_file(cache, is_mock=(api_get_fn is not None or api_post_fn is not None)),
        )
        if stale_yield_cleared:
            applied["stale_yield_cleared"] = stale_yield_cleared
        if not continue_run:
            return {
                "status": "INJECTED",
                **applied,
                "cache_stats": cache.get_stats(),
            }

    result = step_autopilot(
        mode=mode,
        max_steps=max_steps,
        api_get_fn=api_get_fn,
        api_post_fn=api_post_fn,
        session_cache=cache,
        cache_path=cache_path,
        auto_start=auto_start,
        character=character,
        no_act_yield=no_act_yield,
        recap_dir=recap_dir,
        model_version=model_version or run_history.get("model_version") or None,
        combat_mode=combat_mode,
        wait_ooc=wait_ooc,
        poll_interval=poll_interval,
        wait_combat=wait_combat,
        ask_setup=ask_setup,
        game_mode=game_mode,
        ascension=ascension,
        api_get_profile_fn=api_get_profile_fn,
    )
    return result


def get_status_report(
    api_get_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    session_cache: Optional[SessionCache] = None,
    cache_path: Optional[str] = None,
    handoff_only: bool = False,
) -> Dict[str, Any]:
    """Read-only snapshot of live game state summary, run seed, floor, and SessionCache stats."""
    cache = _resolve_session_cache(session_cache, cache_path=cache_path)
    _restore_if_cold_process(cache)
    api_get = api_get_fn or _default_api_get

    game_state_summary: Dict[str, Any] = {"connected": False}
    try:
        state = api_get()
        run_data = state.get("run") or {}
        player = state.get("player") or {}
        seed = str(run_data.get("seed") or state.get("seed") or cache.run_seed or "")
        game_state_summary = {
            "connected": True,
            "state_type": state.get("state_type", "unknown"),
            "act": run_data.get("act", run_history.get("act", 1)),
            "floor": run_data.get("floor", run_history.get("floor", 1)),
            "ascension": run_data.get("ascension", run_history.get("ascension")),
            "seed": seed,
            "character": player.get("character", run_history.get("character", "")),
            "hp": player.get("hp"),
            "max_hp": player.get("max_hp"),
            "gold": player.get("gold"),
        }
    except Exception as exc:
        is_shop_err, shop_err_detail = _detect_shop_serialization_error(exc)
        if is_shop_err:
            game_state_summary = {
                "connected": True,
                "state_type": "shop",
                "shop_degraded": True,
                "error": shop_err_detail,
                "act": run_history.get("act", 1),
                "floor": run_history.get("floor", 1),
                "ascension": run_history.get("ascension"),
                "seed": cache.run_seed or run_history.get("seed", ""),
                "character": run_history.get("character", ""),
            }
        else:
            game_state_summary = {
                "connected": False,
                "error": str(exc),
            }

    stats = cache.get_stats()
    seed_val = game_state_summary.get("seed") or stats.get("run_seed") or run_history.get("seed", "")
    floor_val = game_state_summary.get("floor", run_history.get("floor", 1))
    act_val = game_state_summary.get("act", run_history.get("act", 1))
    pending_yt = (cache.get_last_yield() or {}).get("yield_type")
    if handoff_only:
        live_st = state if ("state" in locals() and isinstance(state, dict)) else None
        return {
            "status": "OK",
            "seed": seed_val,
            "act": act_val,
            "floor": floor_val,
            "pending_yield_type": pending_yt,
            "handoff_summary": build_act_handoff_summary(state=live_st, session_cache=cache, to_act=act_val),
        }
    return {
        "status": "OK",
        "game": game_state_summary,
        "seed": seed_val,
        "floor": floor_val,
        "act": act_val,
        "ascension": game_state_summary.get("ascension", run_history.get("ascension")),
        "model_version": run_history.get("model_version", ""),
        "combat_mode": _resolve_combat_mode(None, cache),
        "autonomy_mode": _resolve_autonomy_mode(None, cache),
        "game_mode": run_history.get("game_mode") or run_history.get("target_game_mode") or "standard",
        "last_acknowledged_act": int(run_history.get("last_acknowledged_act") or 0),
        "act_digests": list(run_history.get("act_digests") or []),
        "decision_journal": list(run_history.get("decision_journal") or []),
        "cache_stats": stats,
        "pending_yield_type": pending_yt,
    }


def run_continuous(target_runs: int = 1) -> None:
    """Legacy continuous autoplayer loop preserved for backwards compatibility."""
    completed_runs = 0
    cache = _resolve_session_cache()
    run_history["autonomy_mode"] = "full_auto"
    run_history["combat_mode"] = "heuristic"

    params = load_strategy_params()
    if params.get("total_runs_calibrated", 0) == 0:
        params = bootstrap_from_existing_recaps()
    macro = params.get("macro_params", {})
    log(
        f"=== Slay the Spire 2 AI Autoplayer Started (Target Runs: {target_runs}, "
        f"Calibrated Runs: {params.get('total_runs_calibrated', 0)}, "
        f"RestHP: {macro.get('rest_hp_threshold')}, SkipThresh: {macro.get('card_skip_thresholds')}) ==="
    )

    stuck_counter = 0
    shop_err_counter = 0
    last_progress_sig = None

    while True:
        try:
            state = _default_api_get()
            is_shop_err, shop_err_detail = _detect_shop_serialization_error(state)
            if is_shop_err:
                shop_err_counter += 1
                if shop_err_counter >= 30:
                    raise RuntimeError(f"Circuit breaker tripped: persistent shop serialization error ({shop_err_detail})")
                log(f"[Shop Serialization] Detected {shop_err_detail}, backing off 1.0s...")
                time.sleep(1.0)
                continue
        except Exception as e:
            is_shop_err, shop_err_detail = _detect_shop_serialization_error(e)
            if is_shop_err:
                shop_err_counter += 1
                if shop_err_counter >= 30:
                    raise RuntimeError(f"Circuit breaker tripped: persistent shop serialization error ({shop_err_detail})")
                log(f"[Shop Serialization] Detected {shop_err_detail}, backing off 1.0s...")
                time.sleep(1.0)
                continue
            log(f"Waiting for game API connection: {e}")
            time.sleep(1.5)
            continue

        shop_err_counter = 0
        stype = state.get("state_type", "unknown")
        progress_sig = _compute_progress_sig(state)
        if progress_sig == last_progress_sig:
            stuck_counter += 1
            if stuck_counter >= 30:
                log(f"[CIRCUIT_BREAKER] Stuck loop detected in state '{stype}' (stuck_counter={stuck_counter}). Tripping circuit breaker.")
                raise RuntimeError(f"Circuit breaker tripped: stuck in state '{stype}' for >= 30 iterations")
            elif stuck_counter > 25:
                if stype not in ("monster", "elite", "boss", "combat"):
                    log(f"[WARNING] Potential soft-lock in {stype}, trying fallback proceed...")
                    _default_api_post({"action": "proceed"})
                time.sleep(1)
        else:
            stuck_counter = 0
            last_progress_sig = progress_sig

        outcome = dispatch_state(state, session_cache=cache, yield_for_agent=False)
        if outcome["kind"] == "MENU":
            log(f"At menu screen: {outcome.get('menu_screen')}. Stopping.")
            break
        if outcome["kind"] == "GAME_OVER":
            completed_runs += 1
            log(
                f"!!! GAME OVER [{completed_runs}/{target_runs}] reached: "
                f"{'VICTORY' if outcome['victory'] else 'DEFEAT'} (Final HP: {outcome['final_hp']}) !!!"
            )
            write_run_recap(
                is_win=outcome["victory"],
                autonomy_mode="full_auto",
                game_mode=run_history.get("game_mode") or "standard",
                combat_mode="heuristic",
                ascension=run_history.get("ascension"),
                model_version=(run_history.get("model_version") or None),
            )
            try:
                _advance_game_over_to_main_menu(
                    state,
                    api_get_fn=_default_api_get,
                    api_post_fn=_default_api_post,
                    is_mock=False,
                )
            except Exception as exc:
                log(f"GAME_OVER main_menu return skipped: {exc}")
            cache.clear_combat_potion_decisions(keep_active=False, clear_all_combat_transient=True, clear_ooc=True)
            reset_run_history()
            run_history["autonomy_mode"] = "full_auto"
            run_history["combat_mode"] = "heuristic"
            log(f"Returned to main menu ({completed_runs}/{target_runs} runs finished).")
            if completed_runs >= target_runs:
                break
            time.sleep(2.5)



def _handle_watch_game_over(
    state: Dict[str, Any],
    cache: SessionCache,
    last_game_over_sig: Optional[str],
    cli_or_env_model: Optional[str],
    should_write_recap: bool,
    effective_recap_dir: Optional[str],
    is_mock: bool,
    autonomy_mode: str,
    combat_mode: str,
    default_game_mode: str = "standard",
    log_tag: str = "[watch]",
) -> Tuple[Optional[str], bool]:
    """
    Shared game_over handler for companion watch loops (watch_combat_only and watch_ooc_only).
    Synchronizes state, flushes shop summary, records run recap, and resets transient state once.
    Returns (updated_game_over_sig, run_just_completed).
    """
    run_data = state.get("run") or {}
    if last_game_over_sig is not None and not run_data:
        return last_game_over_sig, False
    r_seed = run_data.get("seed") or run_history.get("seed") or ""
    r_act = run_data.get("act") or run_history.get("act") or 1
    r_floor = run_data.get("floor") or run_history.get("floor") or 1
    go_sig = f"{r_seed}:{r_act}:{r_floor}"
    if go_sig == last_game_over_sig:
        return go_sig, False

    sync_run_history_from_state(state, session_cache=cache)
    if cli_or_env_model and not run_history.get("model_version"):
        run_history["model_version"] = cli_or_env_model
    flush_shop_session_summary()
    go_data = state.get("game_over") or {}
    is_win, _ = _resolve_game_over_victory(state)
    raw_killer = str(go_data.get("killer") or go_data.get("killed_by") or "").strip()
    if (not is_win) and raw_killer and raw_killer.upper() not in ("NONE", "NONE.NONE"):
        run_history["last_enemy"] = raw_killer
    resolved_model = _clean_model_version(run_history.get("model_version")) or cli_or_env_model
    if should_write_recap:
        write_run_recap(
            is_win=is_win,
            model_version=resolved_model or None,
            recap_dir=effective_recap_dir,
            sleep_delay=(0.0 if is_mock else None),
            autonomy_mode=autonomy_mode,
            game_mode=run_history.get("game_mode") or default_game_mode,
            combat_mode=combat_mode,
            ascension=run_history.get("ascension"),
        )
    log(f"{log_tag} Run complete ({'VICTORY' if is_win else 'DEFEAT'}, Floor {run_history.get('floor', 1)}) — leaving game_over screen for user.")
    cache.clear_combat_potion_decisions(keep_active=False, clear_all_combat_transient=True, clear_ooc=True)
    cache.clear_run_state(clear_seed=False)
    cache.clear_last_yield()
    _cleanup_act_handoff_file(cache, is_mock=is_mock)
    reset_run_history()
    _resolve_autonomy_mode(autonomy_mode, session_cache=cache)
    if autonomy_mode == "combat_only":
        _resolve_combat_mode("heuristic", session_cache=cache)
    elif autonomy_mode == "ooc_only":
        run_history["target_game_mode"] = default_game_mode
        run_history["game_mode"] = default_game_mode
    return go_sig, True


def _poll_watch_state(
    api_get: Callable[[], Dict[str, Any]],
    tag: str,
    disconnected_logged: bool,
    delay: float,
    is_mock: bool,
) -> Tuple[Optional[Dict[str, Any]], bool, bool]:
    """
    Common polling helper for watch loops:
    Returns (state, is_shop_err, disconnected_logged).
    If state is None, connection failed and caller should continue next cycle.
    """
    try:
        raw_state = api_get()
        is_shop_err, _ = _detect_shop_serialization_error(raw_state)
        return ({"state_type": "shop"} if is_shop_err or not isinstance(raw_state, dict) else raw_state), is_shop_err, False
    except Exception as exc:
        is_shop_err, _ = _detect_shop_serialization_error(exc)
        if is_shop_err:
            return {"state_type": "shop"}, True, False
        if not disconnected_logged:
            log(f"{tag} Waiting for game API connection: {exc}")
            disconnected_logged = True
        if not is_mock:
            time.sleep(delay)
        return None, False, disconnected_logged


def watch_combat_only(
    api_get_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    api_post_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    session_cache: Optional[SessionCache] = None,
    cache_path: Optional[str] = None,
    poll_interval: float = 0.5,
    combat_poll_interval: float = 0.15,
    auto_loot_gold: bool = True,
    recap_dir: Optional[str] = None,
    model_version: Optional[str] = None,
    max_cycles: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Dedicated companion loop for `combat_only` mode:
    - Out of combat: purely passive read-only sync (optionally auto-claims gold on `rewards`,
      never picks cards/relics/potions, never clicks `proceed`, never navigates `map`/`shop`/`event`/`menu`).
    - In combat: handles all combat actions locally via Python (`handle_combat` + tactical solvers).
    - On `game_over`: writes objective run recap once without forcing return to `main_menu`.
    """
    api_get = api_get_fn or _default_api_get
    post_fn = api_post_fn or _default_api_post
    cache = _resolve_session_cache(session_cache, cache_path=cache_path)
    is_mock = (api_get_fn is not None or api_post_fn is not None)
    ooc_delay = max(0.05, float(poll_interval or 0.5))
    cmb_delay = max(0.02, float(combat_poll_interval or 0.15))

    _restore_if_cold_process(cache)
    _resolve_autonomy_mode("combat_only", session_cache=cache, save=False)
    _resolve_combat_mode("heuristic", session_cache=cache, save=False)
    cli_or_env_model = _clean_model_version(model_version) or _clean_model_version(os.environ.get("STS2_AI_MODEL"))
    if cli_or_env_model:
        _set_run_model_version(cli_or_env_model, session_cache=cache, save=False)
    if cache is not None and hasattr(cache, "save_run_state"):
        save_run_history_to_cache(cache)

    effective_recap_dir = recap_dir or (_state_mod.RECAP_DIR if _state_mod.RECAP_DIR != _DEFAULT_RECAP_DIR else None)
    should_write_recap = (not is_mock) or (effective_recap_dir is not None)

    cycles = 0
    combats_acted = 0
    gold_looted = 0
    runs_completed = 0
    last_ooc_label: Optional[str] = None
    last_game_over_sig: Optional[str] = None
    disconnected_logged = False
    last_progress_sig = None
    stuck_counter = 0

    log("=== Slay the Spire 2 Combat-Only Watch Started (user handles out-of-combat, script handles combat) ===")
    try:
        while max_cycles is None or cycles < max_cycles:
            cycles += 1
            state, is_shop_err, disconnected_logged = _poll_watch_state(
                api_get, "[watch]", disconnected_logged, ooc_delay, is_mock
            )
            if state is None:
                continue

            stype = str(state.get("state_type") or "unknown").lower()
            if stype == "menu":
                last_game_over_sig = None
                _cleanup_act_handoff_file(cache, is_mock=is_mock)
                label = "menu"
                if last_ooc_label != label:
                    log("[watch] At menu — waiting for user to start or continue a run...")
                    last_ooc_label = label
                if not is_mock:
                    time.sleep(ooc_delay)
                continue

            if stype == "game_over":
                last_game_over_sig, just_done = _handle_watch_game_over(
                    state=state,
                    cache=cache,
                    last_game_over_sig=last_game_over_sig,
                    cli_or_env_model=cli_or_env_model,
                    should_write_recap=should_write_recap,
                    effective_recap_dir=effective_recap_dir,
                    is_mock=is_mock,
                    autonomy_mode="combat_only",
                    combat_mode="heuristic",
                    default_game_mode="standard",
                    log_tag="[watch]",
                )
                if just_done:
                    runs_completed += 1
                last_ooc_label = "game_over"
                if not is_mock:
                    time.sleep(ooc_delay)
                continue

            sync_run_history_from_state(state, session_cache=cache)
            if cli_or_env_model and not run_history.get("model_version"):
                run_history["model_version"] = cli_or_env_model
            _update_combat_journal_snapshot(state)
            _clear_stale_combat_transients(cache, state)

            last_game_over_sig = None

            if is_in_combat_context(state):
                last_ooc_label = None
                _psig = _compute_progress_sig(state)
                if _psig == last_progress_sig:
                    stuck_counter += 1
                    if stuck_counter >= 30:
                        log(f"[CIRCUIT_BREAKER] [watch] Combat state repeated {stuck_counter} times ({_psig}); halting.")
                        return {
                            "status": "CIRCUIT_BREAKER",
                            "autonomy_mode": "combat_only",
                            "combat_mode": "heuristic",
                            "cycles": cycles,
                            "combats_acted": combats_acted,
                            "gold_looted": gold_looted,
                            "runs_completed": runs_completed,
                            "stuck_counter": stuck_counter,
                            "progress_sig": _psig,
                        }
                else:
                    last_progress_sig = _psig
                    stuck_counter = 0
                combats_acted += 1
                dispatch_state(
                    state,
                    api_post_fn=post_fn,
                    session_cache=cache,
                    yield_for_agent=False,
                    model_version=(cli_or_env_model or run_history.get("model_version") or None),
                    combat_mode="heuristic",
                    autonomy_mode="combat_only",
                )
                save_run_history_to_cache(cache)
                if not is_mock:
                    time.sleep(cmb_delay)
                continue
            last_progress_sig = None
            stuck_counter = 0

            if stype == "rewards" and auto_loot_gold:
                items = (state.get("rewards") or {}).get("items") or []
                gold_item = next((it for it in items if isinstance(it, dict) and it.get("type") == "gold"), None)
                if gold_item is not None:
                    g_idx = gold_item.get("index", 0)
                    g_res = post_fn({"action": "claim_reward", "index": g_idx})
                    gold_looted += 1
                    log(f"[watch] Auto-looted gold reward (idx {g_idx}) -> {g_res.get('status') if isinstance(g_res, dict) else g_res}")
                    save_run_history_to_cache(cache)
                    if not is_mock:
                        time.sleep(0.4)
                    continue

            label = f"{stype}:{run_history.get('act', 1)}:{run_history.get('floor', 1)}"
            if last_ooc_label != label:
                log(f"[watch] Out of combat ({stype}, Act {run_history.get('act', 1)} F{run_history.get('floor', 1)}) — waiting for user...")
                last_ooc_label = label
            save_run_history_to_cache(cache)
            if not is_mock:
                time.sleep(ooc_delay)
    except KeyboardInterrupt:
        log("[watch] Stopped by user (KeyboardInterrupt).")

    return {
        "status": "WATCH_STOPPED",
        "autonomy_mode": "combat_only",
        "combat_mode": "heuristic",
        "cycles": cycles,
        "combats_acted": combats_acted,
        "gold_looted": gold_looted,
        "runs_completed": runs_completed,
    }


def watch_ooc_only(
    api_get_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    api_post_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    session_cache: Optional[SessionCache] = None,
    cache_path: Optional[str] = None,
    poll_interval: float = 0.5,
    ooc_poll_interval: float = 0.2,
    auto_start: bool = False,
    character: str = "RANDOM_CHARACTER",
    game_mode: Optional[str] = None,
    ascension: Optional[Any] = None,
    recap_dir: Optional[str] = None,
    model_version: Optional[str] = None,
    max_cycles: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Dedicated companion loop for `ooc_only` mode (reverse of `watch`):
    - In combat: purely passive read-only wait (0 api_post; user plays every battle).
    - Out of combat: local script automatically handles rewards, card_reward, map, shop,
      rest_site, event, treasure, card_select, relic_select, bundle_select, overlay.
    - On `game_over`: writes objective run recap once (with RunMode/GameMode/Ascension)
      without forcing return to `main_menu`.
    """
    api_get = api_get_fn or _default_api_get
    post_fn = api_post_fn or _default_api_post
    cache = _resolve_session_cache(session_cache, cache_path=cache_path)
    is_mock = (api_get_fn is not None or api_post_fn is not None)
    cmb_delay = max(0.05, float(poll_interval or 0.5))
    ooc_delay = max(0.05, float(ooc_poll_interval or 0.2))

    _restore_if_cold_process(cache)
    _resolve_autonomy_mode("ooc_only", session_cache=cache)
    eff_gm = _normalize_game_mode_option(game_mode or run_history.get("target_game_mode") or "standard")
    run_history["target_game_mode"] = eff_gm
    run_history["game_mode"] = eff_gm
    if ascension is not None:
        nasc = _normalize_ascension_option(ascension)
        if nasc is not None:
            run_history["target_ascension"] = nasc
            if isinstance(nasc, int):
                run_history["ascension"] = nasc
    cli_or_env_model = _clean_model_version(model_version) or _clean_model_version(os.environ.get("STS2_AI_MODEL"))
    if cli_or_env_model:
        _set_run_model_version(cli_or_env_model, session_cache=cache)

    effective_recap_dir = recap_dir or (_state_mod.RECAP_DIR if _state_mod.RECAP_DIR != _DEFAULT_RECAP_DIR else None)
    should_write_recap = (not is_mock) or (effective_recap_dir is not None)

    cycles = 0
    ooc_acted = 0
    runs_completed = 0
    last_combat_label: Optional[str] = None
    last_game_over_sig: Optional[str] = None
    disconnected_logged = False
    last_progress_sig = None
    stuck_counter = 0

    log("=== Slay the Spire 2 OOC-Only Watch Started (user handles combat, script handles out-of-combat) ===")
    try:
        while max_cycles is None or cycles < max_cycles:
            cycles += 1
            state, is_shop_err, disconnected_logged = _poll_watch_state(
                api_get, "[watch-ooc]", disconnected_logged, cmb_delay, is_mock
            )
            if state is None:
                continue

            if is_shop_err:
                if last_combat_label != "shop_err":
                    log("[watch-ooc] Shop serialization error detected; waiting for user to exit shop in-game...")
                    last_combat_label = "shop_err"
                if not is_mock:
                    time.sleep(cmb_delay)
                continue

            stype = str(state.get("state_type") or "unknown").lower()
            if stype == "menu":
                last_game_over_sig = None
                _cleanup_act_handoff_file(cache, is_mock=is_mock)
                if auto_start:
                    dispatch_state(
                        state,
                        api_post_fn=post_fn,
                        session_cache=cache,
                        yield_for_agent=False,
                        auto_start=True,
                        character=character,
                        model_version=(cli_or_env_model or run_history.get("model_version") or None),
                        autonomy_mode="ooc_only",
                        game_mode=eff_gm,
                        ascension=ascension,
                    )
                    ooc_acted += 1
                else:
                    if last_combat_label != "menu":
                        log("[watch-ooc] At menu — waiting for user to start/continue a run (or pass --auto-start)...")
                        last_combat_label = "menu"
                if not is_mock:
                    time.sleep(cmb_delay)
                continue

            if stype == "game_over":
                last_game_over_sig, just_done = _handle_watch_game_over(
                    state=state,
                    cache=cache,
                    last_game_over_sig=last_game_over_sig,
                    cli_or_env_model=cli_or_env_model,
                    should_write_recap=should_write_recap,
                    effective_recap_dir=effective_recap_dir,
                    is_mock=is_mock,
                    autonomy_mode="ooc_only",
                    combat_mode="manual (ooc_only)",
                    default_game_mode=eff_gm,
                    log_tag="[watch-ooc]",
                )
                if just_done:
                    runs_completed += 1
                last_combat_label = "game_over"
                if not is_mock:
                    time.sleep(cmb_delay)
                continue

            sync_run_history_from_state(state, session_cache=cache)
            if cli_or_env_model and not run_history.get("model_version"):
                run_history["model_version"] = cli_or_env_model
            _update_combat_journal_snapshot(state)
            _clear_stale_combat_transients(cache, state)

            last_game_over_sig = None

            if is_in_combat_context(state):
                last_progress_sig = None
                stuck_counter = 0
                label = f"{stype}:{run_history.get('act', 1)}:{run_history.get('floor', 1)}"
                if last_combat_label != label:
                    log(f"[watch-ooc] In combat ({stype}, Act {run_history.get('act', 1)} F{run_history.get('floor', 1)}) — waiting for user...")
                    last_combat_label = label
                save_run_history_to_cache(cache)
                if not is_mock:
                    time.sleep(cmb_delay)
                continue

            last_combat_label = None
            _psig = _compute_progress_sig(state)
            if _psig == last_progress_sig:
                stuck_counter += 1
                if stuck_counter >= 30:
                    log(f"[CIRCUIT_BREAKER] [watch-ooc] OOC state repeated {stuck_counter} times ({_psig}); halting.")
                    return {
                        "status": "CIRCUIT_BREAKER",
                        "autonomy_mode": "ooc_only",
                        "game_mode": eff_gm,
                        "combat_mode": "manual (ooc_only)",
                        "cycles": cycles,
                        "ooc_acted": ooc_acted,
                        "runs_completed": runs_completed,
                        "stuck_counter": stuck_counter,
                        "progress_sig": _psig,
                    }
            else:
                last_progress_sig = _psig
                stuck_counter = 0
            ooc_acted += 1
            dispatch_state(
                state,
                api_post_fn=post_fn,
                session_cache=cache,
                yield_for_agent=False,
                auto_start=auto_start,
                character=character,
                no_act_yield=True,
                model_version=(cli_or_env_model or run_history.get("model_version") or None),
                autonomy_mode="ooc_only",
                game_mode=eff_gm,
                ascension=ascension,
            )
            save_run_history_to_cache(cache)
            if not is_mock:
                time.sleep(ooc_delay)
    except KeyboardInterrupt:
        log("[watch-ooc] Stopped by user (KeyboardInterrupt).")

    return {
        "status": "WATCH_OOC_STOPPED",
        "autonomy_mode": "ooc_only",
        "game_mode": eff_gm,
        "combat_mode": "manual (ooc_only)",
        "cycles": cycles,
        "ooc_acted": ooc_acted,
        "runs_completed": runs_completed,
    }

def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autoplay.py",
        description="Slay the Spire 2 Agent-Callable Breakpoint Coroutine CLI",
    )
    sub = parser.add_subparsers(dest="command")

    p_step = sub.add_parser("step", help="Fast-forward deterministic steps until yield or run end")
    p_step.add_argument("--mode", choices=VALID_AUTONOMY_MODES, default=None)
    p_step.add_argument("--max-steps", type=int, default=100)
    p_step.add_argument("--cache-path", default=None)
    p_step.add_argument("--auto-start", action="store_true", default=False)
    p_step.add_argument("--character", choices=VALID_CHARACTERS, default=None)
    p_step.add_argument("--no-act-yield", action="store_true", default=False)
    p_step.add_argument("--model", default=None, help="Declared AI model version written into run recaps")
    p_step.add_argument("--combat-mode", choices=VALID_COMBAT_MODES, default=None, help="Combat control mode (heuristic | smart | full_ai)")
    p_step.add_argument("--wait-ooc", type=float, default=0.0, help="In combat_only mode, poll out-of-combat up to N seconds (-1 = wait indefinitely) until combat starts")
    p_step.add_argument("--poll-interval", type=float, default=0.5, help="Polling interval in seconds when waiting out-of-combat")
    p_step.add_argument("--wait-combat", type=float, default=0.0, help="In ooc_only mode, poll in-combat up to N seconds (-1 = wait indefinitely) until combat ends")
    p_step.add_argument("--ask-setup", action="store_true", default=False, help="Prompt AI to ask user single-choice startup configuration (run_mode, game_mode, combat_mode, character, ascension)")
    p_step.add_argument("--game-mode", choices=VALID_GAME_MODES, default=None, help="STS2 in-game mode when starting a new run")
    p_step.add_argument("--ascension", default=None, help="Target ascension level (MAX or 0..max_unlocked)")
    p_step.add_argument("--pretty", action="store_true", default=False, help="Pretty-print JSON output (default is token-compact JSON)")
    p_inj = sub.add_parser("inject", help="Inject Agent scalar/decision payload and resume")
    p_inj.add_argument("--payload", required=True, help="JSON string payload")
    cont_group = p_inj.add_mutually_exclusive_group()
    cont_group.add_argument("--continue", dest="do_continue", action="store_true", default=True)
    cont_group.add_argument("--no-continue", dest="do_continue", action="store_false")
    p_inj.add_argument("--mode", choices=VALID_AUTONOMY_MODES, default=None)
    p_inj.add_argument("--max-steps", type=int, default=100)
    p_inj.add_argument("--cache-path", default=None)
    p_inj.add_argument("--auto-start", action="store_true", default=False)
    p_inj.add_argument("--character", choices=VALID_CHARACTERS, default=None)
    p_inj.add_argument("--no-act-yield", action="store_true", default=False)
    p_inj.add_argument("--model", default=None, help="Declared AI model version written into run recaps")
    p_inj.add_argument("--combat-mode", choices=VALID_COMBAT_MODES, default=None, help="Combat control mode (heuristic | smart | full_ai)")
    p_inj.add_argument("--wait-ooc", type=float, default=0.0, help="In combat_only mode, poll out-of-combat up to N seconds (-1 = wait indefinitely) until combat starts")
    p_inj.add_argument("--poll-interval", type=float, default=0.5, help="Polling interval in seconds when waiting out-of-combat")
    p_inj.add_argument("--wait-combat", type=float, default=0.0, help="In ooc_only mode, poll in-combat up to N seconds (-1 = wait indefinitely) until combat ends")
    p_inj.add_argument("--ask-setup", action="store_true", default=False)
    p_inj.add_argument("--game-mode", choices=VALID_GAME_MODES, default=None, help="STS2 in-game mode when starting a new run")
    p_inj.add_argument("--ascension", default=None, help="Target ascension level (MAX or 0..max_unlocked)")
    p_inj.add_argument("--pretty", action="store_true", default=False, help="Pretty-print JSON output (default is token-compact JSON)")

    p_stat = sub.add_parser("status", help="Read-only telemetry & SessionCache summary")
    p_stat.add_argument("--cache-path", default=None)
    p_stat.add_argument("--handoff", action="store_true", default=False, help="Return compact cross-Act handoff summary only")
    p_stat.add_argument("--pretty", action="store_true", default=False, help="Pretty-print JSON output (default is token-compact JSON)")
    p_watch = sub.add_parser("watch", help="Persistent combat-only companion: user handles out-of-combat, script auto-fights every battle")
    p_watch.add_argument("--cache-path", default=None)
    p_watch.add_argument("--poll-interval", type=float, default=0.5, help="Out-of-combat polling interval in seconds")
    p_watch.add_argument("--combat-poll-interval", type=float, default=0.15, help="In-combat polling interval in seconds")
    p_watch.add_argument("--no-gold-loot", action="store_true", default=False, help="Disable auto-looting gold on rewards screen")
    p_watch.add_argument("--max-cycles", type=int, default=None, help="Optional max polling cycles (mainly for tests)")
    p_watch.add_argument("--model", default=None, help="Declared AI model version written into run recaps")
    p_watch.add_argument("--recap-dir", default=None, help="Custom run recaps directory (mainly for tests)")
    p_watch.add_argument("--pretty", action="store_true", default=False)
    p_wooc = sub.add_parser("watch-ooc", help="Persistent ooc-only companion: user plays combat, script handles all out-of-combat decisions")
    p_wooc.add_argument("--cache-path", default=None)
    p_wooc.add_argument("--poll-interval", type=float, default=0.5, help="In-combat polling interval in seconds")
    p_wooc.add_argument("--ooc-poll-interval", type=float, default=0.2, help="Out-of-combat polling interval in seconds")
    p_wooc.add_argument("--auto-start", action="store_true", default=False)
    p_wooc.add_argument("--character", choices=VALID_CHARACTERS, default=None)
    p_wooc.add_argument("--game-mode", choices=VALID_GAME_MODES, default=None)
    p_wooc.add_argument("--ascension", default=None)
    p_wooc.add_argument("--max-cycles", type=int, default=None, help="Optional max polling cycles (mainly for tests)")
    p_wooc.add_argument("--model", default=None, help="Declared AI model version written into run recaps")
    p_wooc.add_argument("--recap-dir", default=None, help="Custom run recaps directory (mainly for tests)")
    p_wooc.add_argument("--pretty", action="store_true", default=False)
    p_quit = sub.add_parser("quit", help="Cleanly exit game to desktop (auto-confirms exit popup)")
    p_quit.add_argument("--cache-path", default=None)
    p_quit.add_argument("--pretty", action="store_true", default=False)
    return parser


def main(
    argv: Optional[List[str]] = None,
    api_get_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    api_post_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    session_cache: Optional[SessionCache] = None,
) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    # Legacy continuous mode: `python3 autoplay.py` or `python3 autoplay.py 3`
    if not raw_argv or raw_argv[0].isdigit():
        target_runs = int(raw_argv[0]) if raw_argv and raw_argv[0].isdigit() else 1
        run_continuous(target_runs=target_runs)
        return 0

    parser = build_cli_parser()
    args = parser.parse_args(raw_argv)

    # Route operational logs to stderr in coroutine CLI mode so stdout stays pure JSON
    write_logs = (api_get_fn is None and api_post_fn is None)
    set_log_options(stream=sys.stderr, write_files=write_logs)
    _dump_json = (lambda obj: json.dumps(obj, ensure_ascii=False, indent=2)) if getattr(args, "pretty", False) else (lambda obj: json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
    try:
        asc_val = getattr(args, "ascension", None)
        if asc_val is not None:
            s_asc = str(asc_val).strip().upper()
            if s_asc != "MAX" and not (s_asc.isdigit() and 0 <= int(s_asc) <= 20):
                print(_dump_json({"status": "ERROR", "error": f"Invalid --ascension '{asc_val}'. Expected 'MAX' or 0..20."}), flush=True)
                return 1

        if args.command == "step":
            res = step_autopilot(
                mode=args.mode,
                max_steps=args.max_steps,
                api_get_fn=api_get_fn,
                api_post_fn=api_post_fn,
                session_cache=session_cache,
                cache_path=args.cache_path,
                auto_start=args.auto_start,
                character=args.character,
                no_act_yield=args.no_act_yield,
                model_version=args.model,
                combat_mode=args.combat_mode,
                wait_ooc=args.wait_ooc,
                poll_interval=args.poll_interval,
                wait_combat=args.wait_combat,
                ask_setup=args.ask_setup,
                game_mode=args.game_mode,
                ascension=args.ascension,
            )
            print(_dump_json(res), flush=True)
            return 1 if res.get("status") == "ERROR" else 0

        if args.command == "inject":
            try:
                parsed_payload = json.loads(args.payload)
                if not isinstance(parsed_payload, (dict, list)):
                    raise ValueError("Payload must be a JSON object or array")
            except Exception as exc:
                err_out = {
                    "status": "ERROR",
                    "error": f"Invalid --payload JSON: {exc}. Hint: use valid JSON (no \\x27 escapes; e.g. python3 json.dumps). Pending yield state was preserved.",
                }
                print(_dump_json(err_out), flush=True)
                return 1
            res = inject_and_continue(
                parsed_payload,
                continue_run=args.do_continue,
                mode=args.mode,
                max_steps=args.max_steps,
                api_get_fn=api_get_fn,
                api_post_fn=api_post_fn,
                session_cache=session_cache,
                cache_path=args.cache_path,
                auto_start=args.auto_start,
                character=args.character,
                no_act_yield=args.no_act_yield,
                model_version=args.model,
                combat_mode=args.combat_mode,
                wait_ooc=args.wait_ooc,
                poll_interval=args.poll_interval,
                wait_combat=args.wait_combat,
                ask_setup=args.ask_setup,
                game_mode=args.game_mode,
                ascension=args.ascension,
            )
            print(_dump_json(res), flush=True)
            return 1 if res.get("status") == "ERROR" else 0

        if args.command == "status":
            res = get_status_report(
                api_get_fn=api_get_fn,
                session_cache=session_cache,
                cache_path=args.cache_path,
                handoff_only=bool(getattr(args, "handoff", False)),
            )
            print(_dump_json(res), flush=True)
            return 0
        if args.command == "watch":
            res = watch_combat_only(
                api_get_fn=api_get_fn,
                api_post_fn=api_post_fn,
                session_cache=session_cache,
                cache_path=args.cache_path,
                poll_interval=args.poll_interval,
                combat_poll_interval=args.combat_poll_interval,
                auto_loot_gold=(not args.no_gold_loot),
                model_version=args.model,
                max_cycles=args.max_cycles,
                recap_dir=getattr(args, "recap_dir", None),
            )
            print(_dump_json(res), flush=True)
            return 0
        if args.command == "watch-ooc":
            res = watch_ooc_only(
                api_get_fn=api_get_fn,
                api_post_fn=api_post_fn,
                session_cache=session_cache,
                cache_path=args.cache_path,
                poll_interval=args.poll_interval,
                ooc_poll_interval=args.ooc_poll_interval,
                auto_start=args.auto_start,
                character=args.character,
                game_mode=args.game_mode,
                ascension=args.ascension,
                model_version=args.model,
                max_cycles=args.max_cycles,
                recap_dir=getattr(args, "recap_dir", None),
            )
            print(_dump_json(res), flush=True)
            return 0
        if args.command == "quit":
            res = exit_game_to_desktop(
                api_get_fn=api_get_fn,
                api_post_fn=api_post_fn,
                is_mock=(api_post_fn is not None),
            )
            print(_dump_json({"status": "OK", "result": res}), flush=True)
            return 0
    except Exception as exc:
        print(_dump_json({"status": "ERROR", "error": f"Autopilot command failed: {exc}"}), flush=True)
        return 1
    finally:
        set_log_options(stream=None, write_files=True)

    return 0


def _maybe_reexec_into_project_venv(
    raw_argv: Optional[List[str]] = None,
    *,
    project_root: Optional[str] = None,
    execv_fn: Optional[Callable[[str, List[str]], Any]] = None,
) -> bool:
    """Re-exec CLI into `<repo>/.venv` when current Python lacks `numpy` and CRN reranker is enabled.

    Keeps `python3 autoplay.py watch/step` on the ~10x faster numpy BLAS path for Elite/Boss R30
    without requiring manual venv activation or modifying system-wide Python.
    """
    if os.environ.get("STS2_NO_VENV_REEXEC") == "1" or os.environ.get("_STS2_VENV_REEXECED") == "1":
        return False
    if os.environ.get("STS2_CRN_RERANKER_ENABLED", "1") != "1":
        return False
    args_list = list(sys.argv[1:] if raw_argv is None else raw_argv)
    if args_list and args_list[0] in ("status", "quit", "-h", "--help"):
        return False
    if importlib.util.find_spec("numpy") is not None:
        return False
    root = project_root or os.path.dirname(os.path.abspath(__file__))
    venv_py = (
        os.path.join(root, ".venv", "Scripts", "python.exe")
        if os.name == "nt"
        else os.path.join(root, ".venv", "bin", "python")
    )
    if not (os.path.isfile(venv_py) and os.access(venv_py, os.X_OK)):
        return False
    if os.path.abspath(venv_py) == os.path.abspath(sys.executable):
        return False
    os.environ["_STS2_VENV_REEXECED"] = "1"
    (execv_fn or os.execv)(venv_py, [venv_py, os.path.abspath(__file__), *args_list])
    return True


if __name__ == "__main__":
    _maybe_reexec_into_project_venv()
    sys.exit(main())

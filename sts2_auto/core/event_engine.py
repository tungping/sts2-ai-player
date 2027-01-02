import re
import sys
import time
from typing import Any, List
from ..config import is_status_or_curse_id


def _is_turn_transform_prompt(prompt: str) -> bool:
    if not prompt:
        return False
    p = str(prompt).lower()
    return bool(re.search(r"\bturn\s+(?:a|an|one|\d+|all|every|your)\b.*\binto\b", p))
from ..combat import estimate_card_damage, estimate_card_block, solve_lethal_knapsack, beam_search_best_turn_action
from .combat_engine import (
    _SHIV_GENERATOR_IDS,
    _card_shoots_arrow,
    _card_dislodges_arrow,
    _is_attack_intent,
    _is_exhaust_shiv_card,
    _is_sly_card,
    _norm_card_id,
    player_has_relic,
    get_enemy_status_amount,
    get_player_status_amount,
    enemy_has_status,
)
from . import monster_engine
from ..state import log, api_post as _default_api_post, run_history, get_current_deck, append_decision_journal
from ..cards import (
    evaluate_card,
    evaluate_card_upgrade,
    evaluate_enchant_target_gain,
    evaluate_retain_target,
    evaluate_potion_quality,
    evaluate_deck_card_retention,
    get_card_energy_cost,
    get_card_star_cost,
    get_card_replay_count,
    get_card_enchantment_bonus,
    is_block_card,
    is_card_upgradable,
    analyze_deck_archetype,
)
from ..adaptive import (
    get_macro_param,
    normalize_char_key,
)
from .context_compiler import (
    compile_deck_profile,
    safe_advisory,
    consume_ooc_decision,
    set_ooc_binding,
    consume_ooc_binding,
    match_card_indices_by_id,
    record_deck_additions,
    record_deck_removal,
)

def _slim_ooc_card(card: Any) -> Any:
    if not isinstance(card, dict):
        return card
    out = {k: v for k, v in card.items() if k != "keywords"}
    raw_kw = card.get("keywords")
    if isinstance(raw_kw, list) and raw_kw:
        kw_names = [
            str(k.get("name") or k.get("id") or "").strip() if isinstance(k, dict) else str(k).strip()
            for k in raw_kw
        ]
        kw_names = [k for k in kw_names if k]
        if kw_names:
            out["keywords"] = kw_names
    return out


def _slim_ooc_cards(cards: Any) -> List[Any]:
    return [_slim_ooc_card(c) for c in (cards or [])]



def try_auto_drink_fruit_juice(state, api_post_fn=None):
    """Immediately drinks Fruit Juice out of combat to gain +5 Max HP and free a potion slot."""
    if not isinstance(state, dict):
        return False
    stype = str(state.get("state_type") or "").lower()
    if stype in ("menu", "game_over", "monster", "elite", "boss", "hand_select", ""):
        return False
    battle = state.get("battle") or {}
    if any(int(e.get("hp") or 0) > 0 for e in (battle.get("enemies") or [])) or (battle.get("is_play_phase") is True):
        return False
    player = state.get("player") or {}
    potions = player.get("potions") or []
    cur_floor = run_history.get("floor", -2)
    if run_history.get("_fruit_juice_failed_floor") == cur_floor:
        return False
    api_post = api_post_fn or _default_api_post
    _should_sleep = api_post is _default_api_post
    for p in list(potions):
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or "").upper().replace("POTION.", "").strip()
        pname = str(p.get("name") or "").lower()
        if pid == "FRUIT_JUICE" or "fruit juice" in pname:
            slot = p.get("slot", 0)
            d_res = api_post({"action": "use_potion", "slot": slot})
            status_str = str((d_res or {}).get("status") or "").lower()
            if status_str == "error":
                run_history["_fruit_juice_failed_floor"] = cur_floor
                log(f"[Auto-Use] Failed to drink Fruit Juice (slot {slot}): {(d_res or {}).get('error')}")
                return False
            log(f"[Auto-Use] Drank Fruit Juice (slot {slot}) -> {(d_res or {}).get('status')}")
            if _should_sleep:
                time.sleep(0.5)
            return True
    if player_has_relic(player, "DELICATE_FROND"):
        hp = int(player.get("hp") or 0)
        max_hp = max(1, int(player.get("max_hp") or 75))
        missing_hp = max(0, max_hp - hp)
        character = player.get("character", run_history.get("character", ""))
        if run_history.get("_frond_ooc_failed_floor") != cur_floor:
            for p in list(potions):
                if not isinstance(p, dict):
                    continue
                pid = str(p.get("potion_id") or p.get("id") or "").upper().replace("POTION.", "").strip()
                pname = str(p.get("potion_name") or p.get("name") or "").lower()
                slot = p.get("slot", 0)
                if ("BLOOD_POTION" in pid or "blood potion" in pname) and missing_hp >= max(10, int(max_hp * 0.16)):
                    d_res = api_post({"action": "use_potion", "slot": slot})
                    if str((d_res or {}).get("status") or "").lower() == "error":
                        run_history["_frond_ooc_failed_floor"] = cur_floor
                        return False
                    log(f"[Delicate Frond] Drank Blood Potion out of combat (slot {slot}, missing {missing_hp} HP) to heal & free slot -> {(d_res or {}).get('status')}")
                    if _should_sleep:
                        time.sleep(0.5)
                    return True
            for p in list(potions):
                if not isinstance(p, dict):
                    continue
                pq = evaluate_potion_quality(p, character)
                if pq <= 25:
                    slot = p.get("slot", 0)
                    d_res = api_post({"action": "discard_potion", "slot": slot})
                    if str((d_res or {}).get("status") or "").lower() == "error":
                        run_history["_frond_ooc_failed_floor"] = cur_floor
                        return False
                    log(f"[Delicate Frond] Discarded low-value/off-kit potion '{p.get('name') or p.get('id')}' (q={pq} <= 25) to reroll slot {slot} -> {(d_res or {}).get('status')}")
                    if _should_sleep:
                        time.sleep(0.4)
                    return True
    return False


def _is_fake_snecko_eye_reward(it):
    if not isinstance(it, dict):
        return False
    rid = str(it.get("relic_id") or it.get("id") or "").upper().replace("RELIC.", "").replace(" ", "_").replace("-", "_").strip()
    rname_raw = str(it.get("relic_name") or it.get("name") or "")
    rdesc_raw = str(it.get("relic_description") or it.get("description") or "")
    rname = rname_raw.upper().replace(" ", "_").replace("-", "_").strip()
    if "FAKE_SNECKO_EYE" in rid or "FAKE_SNECKO_EYE" in rname:
        return True
    if ("SNECKO" in rid or "SNECKO" in rname or "snecko" in rdesc_raw.lower() or "蛇眼" in rname_raw or "蛇眼" in rdesc_raw) and (
        "FAKE" in rid
        or "FAKE" in rname
        or "???" in rname_raw
        or "???" in rdesc_raw
        or "？？？" in rname_raw
        or "？？？" in rdesc_raw
    ):
        return True
    return False


def handle_rewards(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    api_post = api_post_fn or _default_api_post
    _should_sleep = api_post is _default_api_post
    rewards = state.get("rewards", {})
    items = rewards.get("items", [])
    player = state.get("player", {})
    character = player.get("character", run_history.get("character", ""))
    potions = player.get("potions", [])
    max_potions = player.get("max_potion_slots", 3)
    potions_full = len(potions) >= max_potions
    cur_floor = run_history.get("floor", -2)
    skipped_pot_floor = run_history.get("skipped_potion_on_floor", -1)
    skipped_special_floor = run_history.get("skipped_special_card_floor", -1)
    if try_auto_drink_fruit_juice(state, api_post_fn=api_post):
        return
    if run_history.get("skipped_card_rewards_floor", -1) != cur_floor:
        run_history["skipped_card_rewards_floor"] = cur_floor
        run_history["skipped_card_rewards_count"] = 0
        run_history["last_claimed_card_items_count"] = None
        run_history["rerolled_pack_sigs"] = []
        run_history["sacrificed_pack_sigs"] = []

    # Check injected Coach decision for potion replacement / skip on rewards screen
    inj_rew = consume_ooc_decision(
        state,
        session_cache,
        ("rewards", "out_of_combat"),
        ("reward_decision", "potion_reward_decision"),
    )
    if inj_rew is not None:
        r_act = (
            str(inj_rew.get("action") or inj_rew.get("decision") or "").strip().lower()
            if isinstance(inj_rew, dict)
            else str(inj_rew).strip().lower()
        )
        if r_act in ("skip", "skip_potion", "decline", "pass"):
            run_history["skipped_potion_on_floor"] = cur_floor
            log("Coach skipped potion reward on rewards screen")
        elif r_act in ("claim", "claim_reward", "take", "replace", "replace_potion", "discard_and_claim"):
            rep_slot = None
            rew_idx = None
            if isinstance(inj_rew, dict):
                rep_slot = inj_rew.get("replace_slot")
                if rep_slot is None:
                    rep_slot = inj_rew.get("discard_slot")
                rew_idx = inj_rew.get("index")
                if rew_idx is None:
                    rew_idx = inj_rew.get("reward_index")
            if rew_idx is None:
                pot_it = next((it for it in items if it.get("type") == "potion"), None)
                if pot_it is not None:
                    rew_idx = pot_it.get("index", 0)
            if rep_slot is not None:
                d_res = api_post({"action": "discard_potion", "slot": int(rep_slot)})
                log(f"Coach discarded potion slot {int(rep_slot)} for reward -> {d_res.get('status')}")
                if _should_sleep:
                    time.sleep(0.4)
                if isinstance(d_res, dict) and d_res.get("status") == "error":
                    return
            if rew_idx is not None:
                res = api_post({"action": "claim_reward", "index": int(rew_idx)})
                log(f"Coach claimed reward (idx {int(rew_idx)}) -> {res.get('status')}")
                if _should_sleep:
                    time.sleep(0.6)
                return
        skipped_pot_floor = run_history.get("skipped_potion_on_floor", -1)

    # 1. First evaluate special_card rewards (Thieving Hopper stolen card return)
    deck = get_current_deck(state)
    special_card_items = [it for it in items if it.get("type") == "special_card"]
    for sc_it in special_card_items:
        if skipped_special_floor == cur_floor:
            continue
        sc_idx = sc_it.get("index", 0)
        card_obj = sc_it.get("card")
        if not isinstance(card_obj, dict):
            cid = sc_it.get("card_id") or sc_it.get("id") or sc_it.get("name")
            if cid:
                card_obj = {"id": cid, "name": sc_it.get("name") or cid}

        # Safety gate: if cannot identify the card, reclaim it immediately
        if not card_obj or not (card_obj.get("id") or card_obj.get("name")):
            res = api_post({"action": "claim_reward", "index": sc_idx})
            log(f"Reclaimed unidentified special card (idx {sc_idx}) -> {res.get('status')}")
            if _should_sleep:
                time.sleep(0.6)
            return

        ret_score = evaluate_deck_card_retention(card_obj, deck=deck, character=character, is_transform=False)
        if ret_score < 28:
            run_history["skipped_special_card_floor"] = cur_floor
            log(f"[Hopper Purge] Intentionally skipped reclaiming low-retention stolen card: {card_obj.get('name') or card_obj.get('id')} (retention={ret_score} < 28)")
            continue
        else:
            res = api_post({"action": "claim_reward", "index": sc_idx})
            log(f"Reclaimed high-value stolen card {card_obj.get('name') or card_obj.get('id')} (retention={ret_score}) (idx {sc_idx}) -> {res.get('status')}")
            if _should_sleep:
                time.sleep(0.6)
            return

    card_items = [it for it in items if it.get("type") == "card"]
    last_card_cnt = run_history.get("last_claimed_card_items_count")
    if last_card_cnt is not None:
        # Returning from card_reward screen:
        # If the reward button was NOT removed (i.e. normal Skip rather than Pick or Pael's Wing Sacrifice),
        # len(card_items) is still >= last_card_cnt, so advance past this skipped pack.
        if (
            isinstance(last_card_cnt, int)
            and last_card_cnt > 0
            and len(card_items) >= last_card_cnt
            and run_history.get("entered_card_reward_screen")
        ):
            run_history["skipped_card_rewards_count"] = run_history.get("skipped_card_rewards_count", 0) + 1
            run_history["last_claimed_card_items_count"] = None
            run_history["entered_card_reward_screen"] = False
        elif run_history.get("entered_card_reward_screen") is False:
            # 1-frame animation debounce: haven't entered card_reward yet, do not skip
            pass
        else:
            run_history["last_claimed_card_items_count"] = None
            run_history["entered_card_reward_screen"] = False

    skipped_card_cnt = max(0, int(run_history.get("skipped_card_rewards_count", 0)))

    non_card_claimable = []
    coach_potion_candidates = []
    has_belt_buckle_empty = bool(player_has_relic(player, "BELT_BUCKLE") and len(potions) == 0)
    for it in items:
        itype = it.get("type")
        if itype in ["card", "special_card"]:
            continue
        if itype == "relic" and _is_fake_snecko_eye_reward(it):
            log(f"Intentionally skipped Fake Snecko Eye relic reward (idx {it.get('index', 0)})")
            continue
        if itype == "potion":
            if skipped_pot_floor == cur_floor:
                continue
            if player_has_relic(player, "SOZU"):
                log("Intentionally skipped potion reward due to SOZU relic")
                continue
            if potions_full or (yield_for_agent and has_belt_buckle_empty):
                if yield_for_agent:
                    coach_potion_candidates.append(it)
                    continue
                if potions_full:
                    new_q = evaluate_potion_quality(it, character)
                    worst_pot = min(potions, key=lambda p: evaluate_potion_quality(p, character)) if potions else None
                    worst_q = evaluate_potion_quality(worst_pot, character) if worst_pot else 100
                    has_frond = player_has_relic(player, "DELICATE_FROND")
                    if worst_pot and ((new_q >= worst_q + (5 if has_frond else 12) and worst_q < (85 if has_frond else 80))):
                        it["_replace_slot"] = worst_pot.get("slot", 0)
                        it["_replace_log"] = f"Replaced low-tier potion '{worst_pot.get('name')}' (q={worst_q}) for '{it.get('potion_name') or it.get('name')}' (q={new_q})"
                        non_card_claimable.append(it)
                    else:
                        run_history["skipped_potion_on_floor"] = cur_floor
                    continue
        non_card_claimable.append(it)

    # Strict claiming order: Relics FIRST (so Bowler Hat / Dragon Fruit trigger on room Gold!),
    # then Gold, then open-slot Potions, then any other non-card reward (e.g. card_removal).
    _reward_order = {"relic": 0, "gold": 1, "potion": 2}
    non_card_claimable.sort(key=lambda x: (_reward_order.get(str(x.get("type") or ""), 3), int(x.get("index") or 0)))

    if non_card_claimable:
        item = non_card_claimable[0]
        idx = item.get("index", 0)
        itype = item.get("type")
        if itype == "potion" and item.get("_replace_slot") is not None:
            slot = int(item["_replace_slot"])
            d_res = api_post({"action": "discard_potion", "slot": slot})
            log(f"{item.get('_replace_log')} -> {d_res.get('status')}")
            if _should_sleep:
                time.sleep(0.4)
            if isinstance(d_res, dict) and d_res.get("status") == "error":
                return
        res = api_post({"action": "claim_reward", "index": idx})
        log(f"Claimed reward {itype} (idx {idx}) -> {res.get('status')}")
        if _should_sleep:
            time.sleep(0.6)
        return

    if yield_for_agent and coach_potion_candidates:
        pot_it = coach_potion_candidates[0]
        return {
            "status": "YIELD_FOR_AGENT",
            "yield_type": "OUT_OF_COMBAT_DECISION",
            "screen_type": "rewards",
            "decision_focus": "potion_replacement",
            "reward_potion": pot_it,
            "held_potions": list(potions),
            "max_potion_slots": int(max_potions),
            "potions_full": bool(potions_full),
            "has_belt_buckle_empty": bool(has_belt_buckle_empty),
            "items": items,
            "actuarial_advisory": safe_advisory(state),
        }

    unvisited_card_items = card_items[skipped_card_cnt:]
    if unvisited_card_items:
        item = unvisited_card_items[0]
        idx = item.get("index", 0)
        itype = item.get("type")
        res = api_post({"action": "claim_reward", "index": idx})
        log(f"Claimed reward {itype} (idx {idx}, pack {skipped_card_cnt + 1}/{len(card_items)}) -> {res.get('status')}")
        if isinstance(res, dict) and res.get("status") == "ok":
            run_history["last_claimed_card_items_count"] = len(card_items)
            run_history["entered_card_reward_screen"] = False
        run_history["current_pack_rerolled"] = False
        if _should_sleep:
            time.sleep(0.6)
    elif rewards.get("can_proceed"):
        run_history["skipped_card_rewards_count"] = 0
        run_history["last_claimed_card_items_count"] = None
        res = api_post({"action": "proceed"})
        log(f"Proceeding from rewards -> {res.get('status')}")
        if _should_sleep:
            time.sleep(0.8)


def _trigger_card_reward_alternative(card_reward, option_id, api_post_fn=None):
    api_post = api_post_fn or _default_api_post
    """
    Triggers a card reward alternative ("REROLL" for Driftwood, "SACRIFICE" for Pael's Wing, or "Skip").
    Uses the native MCP option parameter when available, and falls back to the game's built-in
    alternative hotkey ('x', macOS key code 7) if running against an older in-memory STS2_MCP.dll.
    """
    if (
        api_post is _default_api_post
        and option_id.upper() in ["REROLL", "SACRIFICE"]
        and "alternatives" not in card_reward
        and "can_reroll" not in card_reward
        and "can_sacrifice" not in card_reward
    ):
        if sys.platform == "darwin":
            import subprocess
            subprocess.run(
                ["osascript", "-e", 'tell application "SlayTheSpire2" to activate', "-e", "delay 0.12", "-e", 'tell application "System Events" to key code 7'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        return {"status": "ok", "option_id": option_id, "via": "hotkey_x"}
    return api_post({"action": "skip_card_reward", "option": option_id})


def _consume_injected_popup_decision(state, session_cache, decision_kinds, extra_state_keys=()):
    """Reads and consumes a one-shot popup decision from `state` or `session_cache`."""
    if isinstance(state, dict):
        for sk in ("injected_decision", "combat_select_decision") + tuple(extra_state_keys):
            if state.get(sk) is not None:
                return state.pop(sk)
    if session_cache is not None and hasattr(session_cache, "consume_combat_decision"):
        for dk in decision_kinds:
            dec = session_cache.consume_combat_decision(dk, "active")
            if dec is not None:
                return dec
    return None


def _resolve_card_index_in_pool(pool, raw_idx):
    """Maps an injected card index (by `card['index']` or positional offset) to the pool's `index`."""
    if raw_idx is None:
        return None
    try:
        idx_int = int(raw_idx)
    except (TypeError, ValueError):
        return None
    for c in pool:
        if c.get("index") == idx_int:
            return c.get("index")
    if 0 <= idx_int < len(pool):
        return pool[idx_int].get("index", idx_int)
    return None


def _record_skipped_card_reward():
    cur_floor = run_history.get("floor", 0)
    run_history["skipped_card_on_floor"] = cur_floor
    if run_history.get("skipped_card_rewards_floor", -1) != cur_floor:
        run_history["skipped_card_rewards_floor"] = cur_floor
        run_history["skipped_card_rewards_count"] = 0
    run_history["skipped_card_rewards_count"] = int(run_history.get("skipped_card_rewards_count", 0) or 0) + 1
    run_history["last_claimed_card_items_count"] = None
    run_history["entered_card_reward_screen"] = False


def handle_card_reward(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    api_post = api_post_fn or _default_api_post
    _should_sleep = api_post is _default_api_post
    run_history["entered_card_reward_screen"] = True
    card_reward = state.get("card_reward", {})
    cards = card_reward.get("cards", [])
    battle = state.get("battle") or {}
    in_combat_reward = bool(
        card_reward.get("in_combat")
        or any(int(e.get("hp") or 0) > 0 for e in (battle.get("enemies") or []))
        or (battle.get("is_play_phase") is True)
    )
    pack_sig = "|".join(f"{c.get('id', c.get('name', ''))}:{int(bool(c.get('is_upgraded')))}" for c in cards)
    rerolled_sigs = run_history.setdefault("rerolled_pack_sigs", [])
    sacrificed_sigs = run_history.setdefault("sacrificed_pack_sigs", [])
    if session_cache is not None and hasattr(session_cache, "get_combat_decision"):
        cached_rerolls = session_cache.get_combat_decision("ooc_state", "rerolled_pack_sigs")
        if isinstance(cached_rerolls, list):
            for _s in cached_rerolls:
                if _s not in rerolled_sigs:
                    rerolled_sigs.append(_s)
        cached_sacs = session_cache.get_combat_decision("ooc_state", "sacrificed_pack_sigs")
        if isinstance(cached_sacs, list):
            for _s in cached_sacs:
                if _s not in sacrificed_sigs:
                    sacrificed_sigs.append(_s)
    already_rerolled = bool(run_history.get("current_pack_rerolled", False)) or (pack_sig in rerolled_sigs)

    _injected = _consume_injected_popup_decision(
        state, session_cache, ("combat_card_reward", "combat_generated_card_choice", "card_reward", "out_of_combat"), ("card_reward_decision",)
    )
    if _injected is not None:
        _act = str(_injected.get("action") or _injected.get("decision") or "").lower() if isinstance(_injected, dict) else str(_injected).lower()
        if _act in ("skip", "skip_card_reward"):
            run_history["current_pack_rerolled"] = False
            if not in_combat_reward:
                _record_skipped_card_reward()
            api_post({"action": "skip_card_reward", "option": "Skip"})
            if _should_sleep:
                time.sleep(0.6)
            return
        if _act in ("reroll", "reroll_card_reward"):
            run_history["current_pack_rerolled"] = True
            if pack_sig and pack_sig not in rerolled_sigs:
                rerolled_sigs.append(pack_sig)
            if session_cache is not None and hasattr(session_cache, "set_combat_decision"):
                session_cache.set_combat_decision("ooc_state", "rerolled_pack_sigs", list(rerolled_sigs))
            _trigger_card_reward_alternative(card_reward, "REROLL", api_post_fn=api_post)
            if _should_sleep:
                time.sleep(0.6)
            return
        if _act in ("sacrifice", "sacrifice_card_reward", "paels_wing"):
            run_history["current_pack_rerolled"] = False
            run_history["last_claimed_card_items_count"] = None
            run_history["entered_card_reward_screen"] = False
            if pack_sig and pack_sig not in sacrificed_sigs:
                sacrificed_sigs.append(pack_sig)
            if session_cache is not None and hasattr(session_cache, "set_combat_decision"):
                session_cache.set_combat_decision("ooc_state", "sacrificed_pack_sigs", list(sacrificed_sigs))
            _trigger_card_reward_alternative(card_reward, "SACRIFICE", api_post_fn=api_post)
            if _should_sleep:
                time.sleep(0.6)
            return
        if isinstance(_injected, dict):
            _raw_idx = _injected.get("index")
            if _raw_idx is None:
                _raw_idx = _injected.get("card_index")
            if _raw_idx is None and isinstance(_injected.get("decision"), (int, str)) and str(_injected.get("decision")).strip().isdigit():
                _raw_idx = _injected.get("decision")
        else:
            _raw_idx = _injected
        _chosen = _resolve_card_index_in_pool(cards, _raw_idx)
        if _chosen is not None:
            run_history["current_pack_rerolled"] = False
            run_history["last_claimed_card_items_count"] = None
            run_history["entered_card_reward_screen"] = False
            api_post({"action": "select_card_reward", "card_index": _chosen, "index": _chosen})
            if not in_combat_reward:
                chosen_card = next((c for c in cards if c.get("index") == _chosen), None)
                if chosen_card is not None:
                    record_deck_additions([chosen_card])
            if _should_sleep:
                time.sleep(0.8)
            return
    if yield_for_agent and cards:
        player_ctx = state.get("player", {}) or {}
        if in_combat_reward:
            return {
                "status": "YIELD_FOR_AGENT",
                "yield_type": "COMBAT_GENERATED_CARD_CHOICE",
                "cards": cards,
                "combat_context": {
                    "round": int(battle.get("round", 1)),
                    "player": {
                        "hp": player_ctx.get("hp"),
                        "max_hp": player_ctx.get("max_hp"),
                        "block": player_ctx.get("block", 0),
                        "energy": player_ctx.get("energy", 0),
                        "stars": player_ctx.get("stars", 0),
                    },
                    "hand": player_ctx.get("hand") or [],
                    "enemies": [e for e in (battle.get("enemies") or []) if int(e.get("hp") or 0) > 0],
                },
            }
        relics_ctx = player_ctx.get("relics", []) or []
        has_pw = any(
            "PAELS_WING" in str(r.get("id", "")).upper() or "PAEL'S WING" in str(r.get("name", "")).upper()
            for r in relics_ctx if isinstance(r, dict)
        )
        has_dw = any(
            "DRIFTWOOD" in str(r.get("id", "")).upper() or "DRIFTWOOD" in str(r.get("name", "")).upper()
            for r in relics_ctx if isinstance(r, dict)
        )
        raw_can_reroll = bool(card_reward.get("can_reroll")) if "can_reroll" in card_reward else (has_dw and bool(card_reward.get("can_skip", True)))
        can_reroll_y = raw_can_reroll and (not already_rerolled)
        raw_can_sac = bool(card_reward.get("can_sacrifice")) if "can_sacrifice" in card_reward else (has_pw and bool(card_reward.get("can_skip", True)))
        can_sacrifice_y = raw_can_sac and (pack_sig not in sacrificed_sigs)
        rc = dict(state.get("route_context") or run_history.get("route_context") or {})
        if not rc and run_history.get("act_boss"):
            rc = {
                "act_boss": str(run_history.get("act_boss") or "").upper(),
                "boss_prep": monster_engine.get_boss_prep_profile(run_history.get("act_boss") or ""),
            }
        ev_pool_prof = monster_engine.resolve_upcoming_pool_profile(state, run_history)
        if ev_pool_prof is not None and "upcoming_pool_profile" not in rc:
            rc["upcoming_pool_profile"] = ev_pool_prof
        return {
            "status": "YIELD_FOR_AGENT",
            "yield_type": "OUT_OF_COMBAT_DECISION",
            "screen_type": "card_reward",
            "cards": _slim_ooc_cards(cards),
            "can_skip": bool(card_reward.get("can_skip", True)),
            "can_reroll": can_reroll_y,
            "can_sacrifice": can_sacrifice_y,
            "deck_profile": compile_deck_profile(
                get_current_deck(state),
                relics=relics_ctx,
                character=player_ctx.get("character", run_history.get("character", "")),
            ),
            "route_context": rc,
            "actuarial_advisory": safe_advisory(state),
        }
    if not cards:
        run_history["current_pack_rerolled"] = False
        if not in_combat_reward:
            _record_skipped_card_reward()
        api_post({"action": "skip_card_reward", "option": "Skip"})
        if _should_sleep:
            time.sleep(0.6)
        return

    player = state.get("player", {})
    character = player.get("character", run_history.get("character", ""))
    relics = player.get("relics", []) or []
    deck = get_current_deck(state)
    deck_size = len(deck)
    skip_thresholds = get_macro_param("card_skip_thresholds", [54, 62, 70, 76])
    if not isinstance(skip_thresholds, list) or len(skip_thresholds) < 4:
        skip_thresholds = [54, 62, 70, 76]

    if deck_size <= 14:
        min_score = skip_thresholds[0]
    elif deck_size <= 18:
        min_score = skip_thresholds[1]
    elif deck_size <= 23:
        min_score = skip_thresholds[2]
    else:
        min_score = skip_thresholds[3]

    paels_wing = next(
        (
            r for r in relics
            if "PAELS_WING" in str(r.get("id", "")).upper()
            or "PAEL'S WING" in str(r.get("name", "")).upper()
            or "PAELS WING" in str(r.get("name", "")).upper()
        ),
        None,
    )
    has_driftwood = any(
        "DRIFTWOOD" in str(r.get("id", "")).upper() or "DRIFTWOOD" in str(r.get("name", "")).upper()
        for r in relics
    )

    pack_sig = "|".join(f"{c.get('id', c.get('name', ''))}:{int(bool(c.get('is_upgraded')))}" for c in cards)
    rerolled_sigs = run_history.setdefault("rerolled_pack_sigs", [])
    sacrificed_sigs = run_history.setdefault("sacrificed_pack_sigs", [])

    already_rerolled = bool(run_history.get("current_pack_rerolled", False)) or (pack_sig in rerolled_sigs)
    if "can_reroll" in card_reward:
        can_reroll = bool(card_reward.get("can_reroll")) and not already_rerolled
    else:
        can_reroll = has_driftwood and bool(card_reward.get("can_skip", True)) and not already_rerolled
    if "can_sacrifice" in card_reward:
        can_sacrifice = bool(card_reward.get("can_sacrifice"))
    else:
        can_sacrifice = (paels_wing is not None) and bool(card_reward.get("can_skip", True))

    # Pael's Wing opportunity cost: sacrificing 2 card rewards grants a Relic.
    # Raise the pick threshold slightly so mediocre filler cards are sacrificed for a Relic instead.
    pael_bonus = 0
    if can_sacrifice or paels_wing is not None:
        pw_counter = paels_wing.get("counter") if isinstance(paels_wing, dict) else None
        if pw_counter == 1 and deck_size >= 14:
            pael_bonus = 8
        else:
            pael_bonus = 5
    effective_min_score = min_score + pael_bonus

    rg_card_adj = {}
    syn_card_adj = {}
    cr_run = state.get("run") or {}
    cr_bid = str(cr_run.get("build_id") or run_history.get("game_version") or "v0.115.0")
    cr_asc = cr_run.get("ascension") if cr_run.get("ascension") is not None else run_history.get("ascension")
    cr_asc_i = int(cr_asc) if cr_asc is not None else 10
    cr_act_i = int(cr_run.get("act") or run_history.get("act") or 1)
    cr_fl_i = int(cr_run.get("floor") or run_history.get("floor") or 1)
    try:
        from . import risk_gate
        if risk_gate.is_risk_gate_cruise_enabled() and deck and cards:
            rg_model = risk_gate.load_risk_gate(character, build_id=cr_bid)
            if rg_model is not None:
                cr_pool = monster_engine.resolve_risk_gate_pool_profile(state, run_history)
                rg_eval = risk_gate.score_card_reward_risk_adjustment(
                    rg_model,
                    base_deck=deck,
                    candidate_cards=cards,
                    relics=relics,
                    potions=player.get("potions"),
                    hp=int(player.get("hp") or 50),
                    max_hp=max(1, int(player.get("max_hp") or 70)),
                    gold=int(player.get("gold") or 0),
                    act=cr_act_i,
                    floor=cr_fl_i,
                    ascension=cr_asc_i,
                    upcoming_pool_profile=cr_pool,
                )
                rg_card_adj = rg_eval.get("adjustments") or {}
    except Exception:
        rg_card_adj = {}

    try:
        from . import synergy_head
        if synergy_head.is_synergy_head_cruise_enabled() and deck and cards:
            syn_model = synergy_head.load_synergy_head(build_id=cr_bid)
            if syn_model is not None:
                syn_card_adj = synergy_head.score_card_reward_upside_adjustment(
                    syn_model,
                    base_deck=deck,
                    candidate_cards=cards,
                    relics=relics,
                    potions=player.get("potions"),
                    character=character,
                    act=cr_act_i,
                    floor=cr_fl_i,
                    ascension=cr_asc_i,
                    hp=int(player.get("hp") or 50),
                    max_hp=max(1, int(player.get("max_hp") or 70)),
                    gold=int(player.get("gold") or 0),
                    rg_adjustments=rg_card_adj,
                )
    except Exception:
        syn_card_adj = {}

    dr_card_adj = {}
    dr_alpha = 0.0
    try:
        from . import draft_ranker
        if draft_ranker.is_draft_ranker_enabled() and deck and cards:
            dr_alpha = draft_ranker.get_draft_ranker_alpha(default=0.0, act=cr_act_i, floor=cr_fl_i)
            if dr_alpha != 0.0:
                dr_model = draft_ranker.load_draft_ranker(build_id=cr_bid)
                if dr_model is not None:
                    dr_card_adj = draft_ranker.score_card_reward_ranker_adjustment(
                        dr_model,
                        deck=deck,
                        candidate_cards=cards,
                        relics=relics,
                        character=character,
                        act=cr_act_i,
                        floor=cr_fl_i,
                        ascension=cr_asc_i,
                        hp=int(player.get("hp") or 50),
                        max_hp=max(1, int(player.get("max_hp") or 70)),
                        gold=int(player.get("gold") or 0),
                        room_type=str(cr_run.get("room_type") or "monster"),
                        alpha=dr_alpha,
                    )
    except Exception:
        dr_card_adj = {}

    adv_card_adj = {}
    try:
        from . import advantage_head
        _syn_fool_fallback = (
            (not syn_card_adj)
            and str(character or "").upper().strip() == "FOOL"
            and synergy_head.is_synergy_head_cruise_enabled()
        )
        if (advantage_head.is_advantage_head_enabled() or _syn_fool_fallback) and deck and cards:
            adv_model = advantage_head.load_advantage_head(build_id=cr_bid)
            if adv_model is not None:
                adv_card_adj = advantage_head.score_card_reward_advantage_adjustment(
                    adv_model,
                    base_deck=deck,
                    candidate_cards=cards,
                    relics=relics,
                    potions=player.get("potions"),
                    character=character,
                    act=cr_act_i,
                    floor=cr_fl_i,
                    ascension=cr_asc_i,
                    hp=int(player.get("hp") or 50),
                    max_hp=max(1, int(player.get("max_hp") or 70)),
                    gold=int(player.get("gold") or 0),
                    rg_adjustments=rg_card_adj,
                )
    except Exception:
        adv_card_adj = {}

    best_card = None
    best_score = -999
    best_pre_syn_score = -999
    best_rg_worsened_risk = False
    for pos_c, c in enumerate(cards):
        score = evaluate_card(c, deck=deck, character=character, player=player)
        c_idx_k = int(c.get("index", pos_c))
        c_adj = rg_card_adj.get(c_idx_k)
        c_rg_worsened_risk = False
        if isinstance(c_adj, dict):
            score += float(c_adj.get("bonus") or 0.0)
            c_rg_worsened_risk = bool(
                float(c_adj.get("delta_p90_loss") or 0.0) > 1.2
                or float(c_adj.get("delta_lethal_prob") or 0.0) > 0.02
            )
        pre_syn_score = score
        s_adj = syn_card_adj.get(c_idx_k)
        if isinstance(s_adj, dict):
            score += float(s_adj.get("bonus") or 0.0)
        a_adj = adv_card_adj.get(c_idx_k)
        if isinstance(a_adj, dict):
            score += float(a_adj.get("bonus") or 0.0)
        d_adj = dr_card_adj.get(c_idx_k)
        if isinstance(d_adj, dict):
            score += float(d_adj.get("bonus") or 0.0)
        if score > best_score:
            best_score = score
            best_card = c
            best_pre_syn_score = pre_syn_score
            best_rg_worsened_risk = c_rg_worsened_risk

    # Layer-3 synergy_head preserves full card-vs-card ranking, but on thin/building decks (<=16 cards)
    # must not single-handedly push a Layer-1-safe card below effective_min_score into SKIP.
    pick_gate_score = best_score
    if best_card and len(deck) <= 16 and not best_rg_worsened_risk and best_pre_syn_score >= effective_min_score:
        pick_gate_score = max(best_score, best_pre_syn_score)

    # Driftwood reroll strategy: if no card meets effective_min_score, or the best card is only
    # borderline filler (< max(effective_min_score + 6, 68)), use our free reroll to see 3 new cards!
    reroll_satisfied_score = max(effective_min_score + 6, 68)
    if can_reroll and best_score < reroll_satisfied_score:
        run_history["current_pack_rerolled"] = True
        rerolled_sigs.append(pack_sig)
        res = _trigger_card_reward_alternative(card_reward, "REROLL", api_post_fn=api_post)
        log(
            f"[Driftwood] Rerolled card reward (best was {best_card.get('name') if best_card else 'None'} "
            f"score {best_score:.1f} < reroll target {reroll_satisfied_score}) -> {res.get('status')}"
        )
        if _should_sleep:
            time.sleep(0.6)
        return

    if best_card and pick_gate_score >= effective_min_score:
        run_history["current_pack_rerolled"] = False
        run_history["last_claimed_card_items_count"] = None
        run_history["entered_card_reward_screen"] = False
        res = api_post({"action": "select_card_reward", "card_index": best_card["index"]})
        log(f"Selected card reward: {best_card['name']} (score {best_score}, thresh {effective_min_score}) -> {res.get('status')}")
        if not in_combat_reward:
            run_history["picked_cards"].append(best_card["name"])
            run_history["tracked_deck"].append(best_card)
    elif can_sacrifice and pack_sig not in sacrificed_sigs:
        run_history["current_pack_rerolled"] = False
        run_history["last_claimed_card_items_count"] = None
        run_history["entered_card_reward_screen"] = False
        sacrificed_sigs.append(pack_sig)
        res = _trigger_card_reward_alternative(card_reward, "SACRIFICE", api_post_fn=api_post)
        log(
            f"[Pael's Wing] Sacrificed card reward to Pael (best was {best_card.get('name') if best_card else 'None'} "
            f"score {best_score}, threshold {effective_min_score}) -> {res.get('status')}"
        )
    else:
        run_history["current_pack_rerolled"] = False
        if not in_combat_reward:
            _record_skipped_card_reward()
        res = api_post({"action": "skip_card_reward", "option": "Skip"})
        log(f"Skipped card reward (best was {best_card.get('name') if best_card else 'None'} score {best_score}, threshold {effective_min_score}) -> {res.get('status')}")
    if _should_sleep:
        time.sleep(0.6)


def evaluate_ancient_option(opt, event_id, act, character, player):
    relic_name = opt.get("relic_name", "").upper().replace(" ", "_").replace("-", "_")
    desc = opt.get("description", "").lower()
    hp_pct = player.get("hp", 50) / max(1, player.get("max_hp", 75))
    deck = get_current_deck({"player": player}) if player else get_current_deck()
    score = 50
    if "MINIATURE_TENT" in relic_name and "FAKE_" not in relic_name:
        return 999


    if "NEOW" in event_id or (act == 1 and not any(a in event_id for a in ["DARV", "OROBAS", "PAEL", "TEZCATARA", "TANX", "NONUPEIPE", "VAKUU"])):
        if "LARGE_CAPSULE" in relic_name:
            score = 130
        elif "SMALL_CAPSULE" in relic_name:
            score = 128
        elif "NEW_LEAF" in relic_name:
            score = 124
        elif "LEAFY_POULTICE" in relic_name:
            score = 122
        elif "SCROLL_BOXES" in relic_name:
            score = 120
        elif "HEFTY_TABLET" in relic_name:
            score = 68
        elif "LOST_COFFER" in relic_name:
            score = 116
        elif "SILVER_CRUCIBLE" in relic_name:
            score = 114
        elif "NEOWS_TALISMAN" in relic_name:
            score = 112
        elif "GOLDEN_PEARL" in relic_name:
            score = 110
        elif "POMANDER" in relic_name:
            score = 105
        elif "LEAD_PAPERWEIGHT" in relic_name:
            score = 102
        elif "BOOMING_CONCH" in relic_name:
            score = 100
        elif "ARCANE_SCROLL" in relic_name:
            # A10 telemetry (n=739): random Rare underperforms guaranteed Relics/Upgrades (-1.46 dF, 5.8 sigma)
            score = 98
        elif "FISHING_ROD" in relic_name:
            score = 96
        elif "PRECISE_SCISSORS" in relic_name:
            score = 88
        elif "PRECARIOUS_SHEARS" in relic_name:
            score = 86 if hp_pct >= 0.75 else -30
        elif "CURSED_PEARL" in relic_name:
            score = 85
        elif "WINGED_BOOTS" in relic_name:
            # A10 telemetry (n=290): path-skip utility adds zero Act 1 combat power (-1.62 dF, A1=27.6%)
            score = 84
        elif "STONE_HUMIDIFIER" in relic_name:
            score = 82
        elif "NUTRITIOUS_OYSTER" in relic_name:
            score = 78
        elif "DOWSING_ROD" in relic_name:
            score = 76
        elif "NEOWS_TORMENT" in relic_name:
            score = 74
        elif "PHIAL_HOLSTER" in relic_name:
            score = 58
        elif "KALEIDOSCOPE" in relic_name:
            score = 52
        elif "NEOWS_BONES" in relic_name:
            score = 45
        elif "LAVA_ROCK" in relic_name:
            score = 20
        elif "NEOWS_SACRIFICE" in relic_name:
            score = 15
        elif "SILKEN_TRESS" in relic_name:
            score = 15

    elif "OROBAS" in event_id:
        if "TOUCH_OF_OROBAS" in relic_name:
            score = 135
        elif "ALCHEMICAL_COFFER" in relic_name:
            score = 120
        elif "SAND_CASTLE" in relic_name:
            score = 115
        elif "PRISMATIC_GEM" in relic_name:
            score = 110
        elif "DRIFTWOOD" in relic_name:
            score = 95
        elif "RADIANT_PEARL" in relic_name:
            score = 90
        elif "ELECTRIC_SHRYMP" in relic_name:
            score = 85
        elif "GLASS_EYE" in relic_name:
            score = 80
        elif "SEA_GLASS" in relic_name:
            score = 70
        elif "ARCHAIC_TOOTH" in relic_name:
            score = 75

    elif "PAEL" in event_id:
        is_necro = "necro" in character.lower()
        if "PAELS_LEGION" in relic_name:
            score = 125 if is_necro else 105
        elif "PAELS_GROWTH" in relic_name:
            score = 115
        elif "PAELS_WING" in relic_name:
            score = 105
        elif "PAELS_BLOOD" in relic_name:
            score = 100
        elif "PAELS_EYE" in relic_name:
            score = 95
        elif "PAELS_CLAW" in relic_name:
            non_basic_block_cnt = 0
            for dc in (deck or []):
                dc_id = str(dc.get("id", "")).upper()
                dc_name = str(dc.get("name", "")).replace("+", "").strip()
                dc_desc = str(dc.get("description", "")).lower()
                if not dc_id.startswith("DEFEND_") and dc_name != "Defend":
                    if is_block_card(dc) or any(w in dc_desc for w in ["frost", "channel", "barricade", "blur", "intangible", "buffer", "feel no pain", "afterimage"]):
                        non_basic_block_cnt += 1
            if deck and len(deck) >= 8 and non_basic_block_cnt < 3:
                score = -70.0
            elif non_basic_block_cnt >= 3:
                score = 115.0 + min(20.0, (non_basic_block_cnt - 3) * 5.0)
            else:
                score = 85
        elif "PAELS_TEARS" in relic_name:
            score = 80
        elif "PAELS_FLESH" in relic_name:
            score = 75
        elif "PAELS_TOOTH" in relic_name:
            score = 70
        elif "PAELS_HORN" in relic_name:
            score = 65

    elif "TEZCATARA" in event_id:
        if "YUMMY_COOKIE" in relic_name:
            if deck:
                upg_gains = sorted(
                    [evaluate_card_upgrade(dc, deck=deck, character=character) for dc in deck if is_card_upgradable(dc)],
                    reverse=True
                )
                score = 55.0 + sum(upg_gains[:4]) * 0.30
            else:
                score = 125
        elif "VERY_HOT_COCOA" in relic_name:
            score = 120
        elif "NUTRITIOUS_SOUP" in relic_name:
            score = 115.0
            char_norm = normalize_char_key(character)
            if char_norm in ("NECROBINDER", "SILENT", "DEFECT") and deck and len(deck) >= 14:
                score -= 25.0
            relic_ids = [str(r.get("id") or r.get("name") if isinstance(r, dict) else r).upper() for r in (player.get("relics") or [])]
            deck_ids = [str(dc.get("id", "")).upper() for dc in (deck or [])]
            if any("STRIKE_DUMMY" in r for r in relic_ids) or any("PERFECTED_STRIKE" in cid for cid in deck_ids):
                score += 25.0
        elif "SEAL_OF_GOLD" in relic_name:
            score = 105
        elif "PUMPKIN_CANDLE" in relic_name:
            score = 100
        elif "BIIIG_HUG" in relic_name:
            score = 95
        elif "GOLDEN_COMPASS" in relic_name:
            score = 90
        elif "STORYBOOK" in relic_name:
            score = 85
        elif "TOASTY_MITTENS" in relic_name:
            score = 80
        elif "TOY_BOX" in relic_name:
            score = 75

    elif "TANX" in event_id:
        if "WAR_HAMMER" in relic_name:
            score = 120
        elif "TRI_BOOMERANG" in relic_name:
            if deck:
                instinct_gains = sorted(
                    [evaluate_enchant_target_gain(dc, "INSTINCT", deck=deck, character=character) for dc in deck if dc.get("type") == "Attack"],
                    reverse=True
                )
                top3_instinct = sum(g for g in instinct_gains[:3] if g > 0)
                score = 65.0 + top3_instinct * 0.45
            else:
                score = 115
        elif "IRON_CLUB" in relic_name:
            score = 110
        elif "CROSSBOW" in relic_name:
            score = 105
        elif "SAI" in relic_name:
            score = 100
        elif "CLAWS" in relic_name:
            if deck and len(deck) >= 5:
                junk_cards = [
                    dc for dc in deck
                    if "eternal" not in str(dc.get("description", "")).lower()
                    and str(dc.get("enchantment", "")).upper() != "TEZCATARAS_EMBER"
                    and evaluate_deck_card_retention(dc, deck=deck, character=character, is_transform=True) < 42.0
                ]
                k_junk = min(6, len(junk_cards))
                k_upg_junk = sum(1 for dc in junk_cards[:6] if dc.get("is_upgraded") or "+" in str(dc.get("name", "")))
                if k_junk < 3:
                    score = -50.0
                else:
                    score = 28.0 * k_junk + 6.5 * (k_junk ** 2) + 18.0 * k_upg_junk
            else:
                score = 95
        elif "THROWING_AXE" in relic_name:
            score = 90
        elif "SPIKED_GAUNTLETS" in relic_name:
            score = 80

    elif "NONUPEIPE" in event_id:
        if "SIGNET_RING" in relic_name:
            score = 125
        elif "LOOMING_FRUIT" in relic_name:
            score = 120
        elif "BEAUTIFUL_BRACELET" in relic_name:
            score = 115
        elif "JEWELRY_BOX" in relic_name:
            score = 110
        elif "DIAMOND_DIADEM" in relic_name:
            score = 105
        elif "GLITTER" in relic_name:
            score = 95
        elif "BLESSED_ANTLER" in relic_name:
            score = 90

    elif "VAKUU" in event_id:
        if "PRESERVED_FOG" in relic_name:
            score = 115
        elif "CHOICES_PARADOX" in relic_name:
            score = 110
        elif "MUSIC_BOX" in relic_name:
            score = 100
        elif "BLOOD_SOAKED_ROSE" in relic_name:
            score = 95 if hp_pct >= 0.70 else 40
        elif "DISTINGUISHED_CAPE" in relic_name:
            # Catalog v0.115.0: add 2 random Curses and 3 Apparitions (no Max HP loss)
            score = 65
        elif "SERE_TALON" in relic_name:
            # Catalog v0.115.0: lose 9 Max HP, add 3 Wishes
            cur_max_hp = int(player.get("max_hp", 66)) if isinstance(player, dict) else 66
            post_max_hp = cur_max_hp - 9
            if post_max_hp < 36:
                score = -80.0
            elif post_max_hp < 46:
                score = 78.0
            else:
                score = 122.0

    elif "DARV" in event_id:
        if "RUNIC_PYRAMID" in relic_name:
            score = 130
        elif "BLACK_STAR" in relic_name:
            score = 120
        elif "ASTROLABE" in relic_name:
            score = 115
        elif "EMPTY_CAGE" in relic_name:
            score = 110
        elif "PANDORAS_BOX" in relic_name:
            score = 105
        elif "SNECKO_EYE" in relic_name:
            score = 100
        elif "DUSTY_TOME" in relic_name:
            score = 95
        elif "CALLING_BELL" in relic_name:
            score = 90
        elif "PHILOSOPHERS_STONE" in relic_name:
            score = 85
        elif "SOZU" in relic_name:
            score = 80
        elif "VELVET_CHOKER" in relic_name:
            score = 75
        elif "ECTOPLASM" in relic_name:
            score = 70

    if score == 50:
        if "energy" in desc:
            score += 25
        if "draw" in desc:
            score += 20
        if "strength" in desc or "dexterity" in desc or "focus" in desc:
            score += 15
        if "gold" in desc:
            score += 35
        if "relic" in desc or opt.get("relic_name"):
            score += 30
        if "remove" in desc or "purge" in desc:
            score += 25
        if "max hp" in desc and "lose" not in desc:
            score += 20
        if "curse" in desc:
            score -= 50
        if ("lose" in desc and "hp" in desc) or ("take" in desc and "damage" in desc):
            score -= 30

    return score


def _pick_best_ancient_option(options, event_id, act, character, player, state=None):
    if not options:
        return None
    if len(options) == 1:
        return options[0]
    base_scores = [evaluate_ancient_option(o, event_id, act, character, player) for o in options]
    try:
        from . import ancient_ranker as ar
        if ar.is_ancient_ranker_enabled():
            run = (state or {}).get("run") or {}
            bid = str(run.get("build_id") or "v0.115.0")
            model = ar.load_ancient_ranker(build_id=bid)
            if model is not None:
                cands = [str(o.get("relic_name") or o.get("id") or o.get("title") or "") for o in options]
                res = model.score_options(
                    candidate_relics=cands,
                    deck=get_current_deck(state) if state else get_current_deck({"player": player}),
                    relics=(player or {}).get("relics") or [],
                    character=character,
                    ancient_id=event_id,
                    act=int(act or 1),
                    floor=int(run.get("floor") or 1),
                    ascension=int(run.get("ascension") if run.get("ascension") is not None else 10),
                    hp=int((player or {}).get("hp") or 50),
                    max_hp=max(1, int((player or {}).get("max_hp") or 70)),
                    gold=int((player or {}).get("gold") or 0),
                )
                if res.get("available") and all(res.get("known_mask") or []):
                    logits = res["logits"]
                    mean_l = sum(logits) / len(logits)
                    alpha = ar.get_ancient_ranker_alpha(default=25.0)
                    blended = []
                    for bs, lg in zip(base_scores, logits):
                        # Keep hard safety/special overrides intact (MINIATURE_TENT, lethal HP/brick guards)
                        if bs >= 900 or bs <= -20:
                            blended.append(bs)
                        elif alpha >= 100.0:
                            blended.append(lg)
                        else:
                            blended.append(bs + alpha * (lg - mean_l))
                    best_i = max(range(len(options)), key=lambda i: blended[i])
                    return options[best_i]
    except Exception:
        pass
    best_i = max(range(len(options)), key=lambda i: base_scores[i])
    return options[best_i]


def handle_event(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    api_post = api_post_fn or _default_api_post
    _should_sleep = api_post is _default_api_post
    event_data = state.get("event", {})
    if event_data.get("in_dialogue"):
        api_post({"action": "advance_dialogue"})
        log("Advanced event dialogue")
        if _should_sleep:
            time.sleep(0.6)
        return

    options = event_data.get("options", [])
    if not options:
        if _should_sleep:
            time.sleep(0.5)
        return

    proceed_opt = next((o for o in options if o.get("is_proceed")), None)
    if proceed_opt:
        api_post({"action": "choose_event_option", "index": proceed_opt["index"]})
        log("Event: Proceeding")
        if _should_sleep:
            time.sleep(0.8)
        return

    unlocked_options = [o for o in options if not o.get("is_locked")]
    if not unlocked_options:
        unlocked_options = options

    is_ancient = event_data.get("is_ancient", False)
    event_id = str(event_data.get("event_id") or event_data.get("id") or "").upper()
    ev_title = str(event_data.get("event_name") or event_data.get("title") or "").strip()
    ev_body = str(event_data.get("body") or event_data.get("description") or "").strip()
    is_ancient_ev = bool(
        is_ancient or any(a in event_id for a in ["NEOW", "OROBAS", "PAEL", "TEZCATARA", "TANX", "NONUPEIPE", "VAKUU", "DARV"])
    )
    is_architect_ev = ("THE_ARCHITECT" in event_id or "THE ARCHITECT" in ev_title.upper())
    act = run_history.get("act", 1)
    floor = run_history.get("floor", 1)
    character = run_history.get("character", "")
    player = state.get("player", {})

    def _ev_opt_label(opt_dict, prefer_relic=False):
        if prefer_relic:
            return str(opt_dict.get("relic_name") or opt_dict.get("title") or "Option").strip()
        return str(opt_dict.get("title") or opt_dict.get("relic_name") or "Option").strip()

    inj_ev = consume_ooc_decision(state, session_cache, ("event", "out_of_combat"), ("event_decision",))
    if inj_ev is not None:
        follow_ids = None
        if isinstance(inj_ev, dict):
            raw_follow = inj_ev.get("target_card_ids") or inj_ev.get("follow_up_card_ids")
            if isinstance(raw_follow, list):
                follow_ids = list(raw_follow)
            opt_idx = inj_ev.get("option_index") if inj_ev.get("option_index") is not None else inj_ev.get("index")
        elif isinstance(inj_ev, int):
            opt_idx = inj_ev
        else:
            opt_idx = None
        if opt_idx is not None:
            raw_target = next((o for o in options if o.get("index") == opt_idx), None)
            if raw_target is not None and raw_target.get("is_locked"):
                log(f"Event: Injected option index {opt_idx} is locked! Rejecting selection.")
                return
            chosen = next((o for o in unlocked_options if o.get("index") == opt_idx), None)
            if chosen is None and isinstance(opt_idx, int) and 0 <= opt_idx < len(unlocked_options):
                if not any(o.get("index") == opt_idx and o.get("is_locked") for o in options):
                    chosen = unlocked_options[opt_idx]
            if chosen is not None:
                res = api_post({"action": "choose_event_option", "index": chosen["index"]})
                if isinstance(res, dict) and res.get("status") == "error":
                    log(f"Event: Option selection failed -> {res}")
                    return
                if follow_ids is not None:
                    set_ooc_binding(session_cache, "event_card_select", {"target_card_ids": follow_ids})
                run_history["events"].append(chosen.get("title", "EventOption"))
                chosen_label = _ev_opt_label(chosen, prefer_relic=is_ancient_ev)
                alt_labels = [_ev_opt_label(o, prefer_relic=is_ancient_ev) for o in unlocked_options if o is not chosen]
                ev_name = str(ev_title or event_id or ("Ancient" if is_ancient_ev else "Event")).strip()
                prefix = f"F{floor} {'Ancient' if is_ancient_ev else 'Event'} {ev_name}: picked {chosen_label}"
                if alt_labels:
                    prefix += f" over [{', '.join(alt_labels)}]"
                append_decision_journal(prefix)
                if is_ancient_ev:
                    run_history["ancient_choice"] = chosen_label
                if _should_sleep:
                    time.sleep(0.8)
                return
    if is_architect_ev and unlocked_options:
        run_history["seen_architect"] = True
        chosen = next(
            (o for o in unlocked_options if "proceed" in str(o.get("title") or "").lower()),
            None,
        ) or next(
            (o for o in unlocked_options if "continue" in str(o.get("title") or "").lower()),
            None,
        ) or next(
            (o for o in unlocked_options if "answer" in str(o.get("title") or "").lower()),
            None,
        ) or unlocked_options[0]
        api_post({"action": "choose_event_option", "index": chosen["index"]})
        chosen_label = _ev_opt_label(chosen)
        run_history["events"].append(chosen_label)
        append_decision_journal(f"F{floor} Event THE_ARCHITECT: auto-picked {chosen_label}")
        log(f"Architect Event: auto-picked '{chosen_label}'")
        if _should_sleep:
            time.sleep(0.4)
        return


    if yield_for_agent:
        deck_for_ev = get_current_deck(state)
        yield_ev = {
            "status": "YIELD_FOR_AGENT",
            "yield_type": "OUT_OF_COMBAT_DECISION",
            "screen_type": "event",
            "event_id": event_id,
            "event_name": ev_title,
            "title": ev_title,
            "body": ev_body,
            "description": ev_body,
            "is_ancient": is_ancient_ev,
            "options": [
                {
                    "index": o.get("index"),
                    "title": o.get("title", ""),
                    "description": o.get("description", ""),
                    "relic_name": o.get("relic_name"),
                    "is_locked": bool(o.get("is_locked", False)),
                }
                for o in unlocked_options
            ],
            "deck_profile": compile_deck_profile(deck_for_ev, relics=player.get("relics"), character=character),
            "route_context": {
                **dict(state.get("route_context") or run_history.get("route_context") or {}),
                **(
                    {"upcoming_pool_profile": ev_pool_p}
                    if (ev_pool_p := monster_engine.resolve_upcoming_pool_profile(state, run_history)) is not None
                    and "upcoming_pool_profile" not in (state.get("route_context") or run_history.get("route_context") or {})
                    else {}
                ),
            },
            "actuarial_advisory": safe_advisory(state),
        }
        if "DROWNING_BEACON" in event_id:
            non_starter_blk_skills = sum(
                1
                for dc in (deck_for_ev or [])
                if str(dc.get("type") or "") == "Skill"
                and not str(dc.get("id") or "").upper().startswith("DEFEND_")
                and str(dc.get("name") or "").replace("+", "").strip() != "Defend"
                and (is_block_card(dc) or "stretch" in str(dc.get("description") or "").lower())
            )
            yield_ev["event_advisory"] = (
                f"DROWNING_BEACON: Climb grants Fresnel Lens (permanent Nimble 2 enchant on future Block cards added to deck); "
                f"strongly favored over Bottle when HP > 35% and non-starter block skills <= 3 (currently {non_starter_blk_skills})."
            )
        return yield_ev

    if is_ancient_ev:
        best_opt = _pick_best_ancient_option(unlocked_options, event_id, act, character, player, state=state)
        choice_name = best_opt.get("relic_name") or best_opt.get("title") or "Unknown"
        run_history["ancient_choice"] = choice_name
        log(f"Ancient Choice ({event_id} Act {act}): Picked '{best_opt.get('title')}' (Relic: {best_opt.get('relic_name')})")
    else:
        recent_events = [e.lower() for e in run_history.get("events", [])[-6:]]
        caution_scale = float(get_macro_param("event_hp_loss_caution_scale", 0.95))
        high_reward_hp_scale = float(get_macro_param("event_high_reward_hp_trade_scale", 0.70))
        card_loss_exchange = float(get_macro_param("card_loss_hp_exchange_rate", 2.50))
        route_context = state.get("route_context") or state.get("map", {}).get("route_lookahead") or run_history.get("route_context", {}) or {}
        deck = get_current_deck(state)
        arch = analyze_deck_archetype(deck, character) if deck else {"total_cards": 10, "attacks": 4, "blocks": 4, "powers": 0, "draw_energy": 0, "synergies": set(), "card_counts": {}}

        # Pre-inspect Slippery Bridge Overcome card if in SLIPPERY_BRIDGE
        bridge_lost_ret_score = None
        if "SLIPPERY_BRIDGE" in event_id:
            for uo in unlocked_options:
                utitle = (uo.get("title") or "").lower()
                udesc = (uo.get("description") or "")
                if "overcome" in utitle or ("lose" in udesc.lower() and "hp" not in udesc.lower()):
                    udesc_low = udesc.lower()
                    matched_c = None
                    sorted_deck = sorted(
                        (deck or []),
                        key=lambda c: len((c.get("name") or "").replace("+", "").strip()),
                        reverse=True
                    )
                    for dc in sorted_deck:
                        dc_name = (dc.get("name") or "").strip()
                        dc_clean = dc_name.replace("+", "").strip()
                        if dc_clean and re.search(r"\b" + re.escape(dc_clean.lower()) + r"\b", udesc_low):
                            matched_c = dc
                            break
                    if matched_c is not None:
                        bridge_lost_ret_score = evaluate_deck_card_retention(matched_c, deck=deck, character=character, is_transform=False)
                    elif "strike" in udesc_low:
                        bridge_lost_ret_score = -5
                    elif "defend" in udesc_low:
                        bridge_lost_ret_score = 15
                    else:
                        bridge_lost_ret_score = 72
                    break

        def score_event_option(opt):
            title = opt.get("title", "").lower()
            desc = opt.get("description", "").lower()
            hp = int(player.get("hp", 50))
            max_hp = max(1, int(player.get("max_hp", 75)))
            hp_pct = hp / max_hp

            score = 50.0
            if "COLORFUL_PHILOSOPHERS" in event_id:
                combined_opt = f"{title} {desc}"
                if re.search(r"\b(?:green|silent)\b", combined_opt):
                    score += 28
                elif re.search(r"\b(?:red|ironclad)\b", combined_opt):
                    score += 24
                elif re.search(r"\b(?:blue|defect)\b", combined_opt):
                    score += 14
                elif re.search(r"\b(?:gold|orange|yellow|white|regent)\b", combined_opt):
                    score += 4
                elif re.search(r"\b(?:pink|purple|necrobinder)\b", combined_opt):
                    score -= 18

            # === TWO-STAGE ENCHANTMENT MARGINAL GAIN & EVENT MODEL ===
            if "WOOD_CARVINGS" in event_id:
                if any(w in title for w in ["snake", "slither"]):
                    gains = [evaluate_enchant_target_gain(c, "SLITHER", deck=deck, character=character) for c in (deck or [])]
                    max_gain = max(gains) if gains else -500.0
                    if max_gain >= 80:
                        score += 95.0
                    elif max_gain >= 40:
                        score += 50.0
                    else:
                        score -= 100.0  # Prohibit polluting low-cost decks
                elif any(w in title for w in ["bird", "peck"]):
                    score += 28.0
                elif any(w in title for w in ["torus", "toric"]):
                    score += 26.0

            if "SELF_HELP_BOOK" in event_id:
                if "sharp" in title or "sharp" in desc:
                    gains = [evaluate_enchant_target_gain(c, "SHARP", deck=deck, character=character) for c in (deck or [])]
                    score += max(gains) if gains else 0.0
                elif "nimble" in title or "nimble" in desc:
                    gains = [evaluate_enchant_target_gain(c, "NIMBLE", deck=deck, character=character) for c in (deck or [])]
                    score += max(gains) if gains else 0.0
                elif "swift" in title or "swift" in desc:
                    gains = [evaluate_enchant_target_gain(c, "SWIFT", deck=deck, character=character) for c in (deck or [])]
                    score += max(gains) if gains else 0.0

            if "SPIRALING_WHIRLPOOL" in event_id:
                if any(w in title for w in ["observe", "spiral"]):
                    gains = [evaluate_enchant_target_gain(c, "SPIRAL", deck=deck, character=character) for c in (deck or [])]
                    max_spiral = max(gains) if gains else 0.0
                    if hp_pct >= 0.45 or route_context.get("has_rest_ahead"):
                        score += 45.0 + max_spiral * 0.2
                    else:
                        score -= 20.0
                elif any(w in title for w in ["drink", "heal"]):
                    score += 55.0 if hp_pct < 0.45 else 15.0

            if "MORPHIC_GROVE" in event_id:
                gold_cnt = int(player.get("gold", 0))
                if any(w in title for w in ["group", "all gold"]):
                    # Explicit gold opportunity cost: -min(110.0, gold * 0.35)
                    gold_loss_cost = min(110.0, gold_cnt * 0.35)
                    score -= gold_loss_cost
                    if route_context.get("has_shop_ahead"):
                        score -= 35.0
                elif any(w in title for w in ["loner", "max hp"]):
                    score += 35.0

            if "WATERLOGGED_SCRIPTORIUM" in event_id:
                gold_cnt = int(player.get("gold", 0))
                gains = sorted([evaluate_enchant_target_gain(c, "STEADY", deck=deck, character=character) for c in (deck or [])], reverse=True)
                m_ws_cost = re.search(r"(?:pay|lose|spend)\s+(\d+)\s+gold", desc)
                if any(w in title for w in ["bloody ink", "ink", "max hp"]):
                    score += 48.0
                elif any(w in title for w in ["tentacle quill", "quill"]):
                    quill_cost = int(m_ws_cost.group(1)) if m_ws_cost else 65
                    if gold_cnt < quill_cost:
                        score -= 500.0
                    else:
                        steady_gain = (gains[0] if gains else 0.0) - (quill_cost * 0.28)
                        if route_context.get("has_shop_ahead") and (gold_cnt - quill_cost) < 120:
                            steady_gain -= 25.0
                        score += steady_gain
                elif any(w in title for w in ["prickly sponge", "sponge"]):
                    sponge_cost = int(m_ws_cost.group(1)) if m_ws_cost else 155
                    if gold_cnt < sponge_cost:
                        score -= 500.0
                    else:
                        top2_sum = sum(gains[:2]) if len(gains) >= 2 else (gains[0] if gains else 0.0)
                        steady_gain = top2_sum - (sponge_cost * 0.28)
                        if route_context.get("has_shop_ahead") and (gold_cnt - sponge_cost) < 120:
                            steady_gain -= 35.0
                        score += steady_gain

            if "SYMBIOTE" in event_id:
                if any(w in title for w in ["approach", "corrupted"]):
                    gains = [evaluate_enchant_target_gain(c, "CORRUPTED", deck=deck, character=character) for c in (deck or [])]
                    max_gain = max(gains) if gains else 0.0
                    if normalize_char_key(character) != "IRONCLAD" and hp_pct < 0.55:
                        max_gain -= 25.0
                    score += max_gain
                elif any(w in title for w in ["kill with fire", "fire", "transform"]):
                    score += 25.0

            if "FIELD_OF_MAN_SIZED_HOLES" in event_id:
                if any(w in title for w in ["resist", "normality"]):
                    score -= 90.0
                elif any(w in title for w in ["enter", "hole", "perfect_fit"]):
                    gains = [evaluate_enchant_target_gain(c, "PERFECT_FIT", deck=deck, character=character) for c in (deck or [])]
                    score += max(gains) if gains else 0.0

            if "GRAVE_OF_THE_FORGOTTEN" in event_id:
                if any(w in title for w in ["confront", "truth", "soul"]):
                    has_high_exhaust = any(c.get("id", "").upper() in ["APPARITION", "MIRAGE", "FORGOTTEN_RITUAL", "FIEND_FIRE"] for c in (deck or []))
                    if has_high_exhaust and (route_context.get("has_shop_ahead") or hp_pct >= 0.65):
                        score += 65.0
                    else:
                        score -= 65.0
                elif any(w in title for w in ["accept", "forgotten soul"]):
                    score += 42.0

            if "STONE_OF_ALL_TIME" in event_id:
                if "push" in title or "vigorous" in desc:
                    gains = [evaluate_enchant_target_gain(c, "VIGOROUS", deck=deck, character=character) for c in (deck or [])]
                    max_vigorous = max(gains) if gains else 0.0
                    if max_vigorous > 0:
                        score += min(95.0, max_vigorous) - (18.0 if hp <= 14 else 0.0)
                    else:
                        score -= 30.0
                elif "drink and lift" in title or "max hp" in desc:
                    score += 36.0

            if "TINKER_TIME" in event_id:
                # Intro step
                if "accept" in title or "create a custom card" in desc:
                    score += 80.0
                # Step 1: Base card selection
                elif "protector" in title or "make a skill" in desc or "create a skill" in desc:
                    score += 85.0
                    if arch.get("draw_energy", 0) < 2 or any(get_card_energy_cost(dc, 1) >= 2 for dc in (deck or [])):
                        score += 20.0
                elif "weapon" in title or "make an attack" in desc or "create an attack" in desc:
                    score += 75.0
                    relic_ids = [str(r.get("id") or r.get("name") if isinstance(r, dict) else r).upper() for r in (player.get("relics") or [])]
                    has_str_synergy = (
                        "IRONCLAD_STRENGTH" in arch.get("synergies", set())
                        or "strength" in arch.get("synergies", set())
                        or any("strength" in str(dc.get("description", "")).lower() for dc in (deck or []))
                        or any(k in r for r in relic_ids for k in ["VAJRA", "GIRYA", "RED_SKULL", "SHURIKEN"])
                    )
                    if has_str_synergy:
                        score += 28.0
                elif "gadget" in title or "make a power" in desc or "create a power" in desc:
                    score += 68.0
                    if arch.get("powers", 0) >= 3:
                        score += 22.0
                # Step 2: Riders
                # Attack Riders
                elif "violence" in title or "2 additional times" in desc or "3 times" in desc:
                    score += 110.0
                elif "sapping" in title or ("weak" in desc and "vulnerable" in desc):
                    score += 85.0
                elif "choking" in title or "loses 6 hp" in desc:
                    score += (92.0 if arch.get("zero_cost_cards", 0) >= 3 else 70.0)
                # Skill Riders
                elif "wisdom" in title or "draw 3" in desc:
                    score += (120.0 if arch.get("draw_energy", 0) < 2 else 105.0)
                elif "energized" in title or "gain 2" in desc or desc.count("energy_icon") >= 2 or "gain 2 energy" in desc:
                    score += 102.0
                elif "chaos" in title or "random card" in desc:
                    score += 55.0
                # Power Riders
                elif "expertise" in title or ("strength" in desc and "dexterity" in desc):
                    score += 95.0
                elif "curious" in title or "powers cost 1" in desc:
                    score += (105.0 if arch.get("powers", 0) >= 3 else 80.0)
                elif "improvement" in title or "upgrade a random card" in desc:
                    score += 60.0

            if "AMALGAMATOR" in event_id:
                n_strikes = sum(1 for dc in (deck or []) if (str(dc.get("id", "")).upper().startswith("STRIKE_") or str(dc.get("name", "")).replace("+", "").strip() == "Strike") and not dc.get("enchantment"))
                n_defends = sum(1 for dc in (deck or []) if (str(dc.get("id", "")).upper().startswith("DEFEND_") or str(dc.get("name", "")).replace("+", "").strip() == "Defend") and not dc.get("enchantment"))
                relic_ids = [str(r.get("id") or r.get("name") if isinstance(r, dict) else r).upper() for r in (player.get("relics") or [])]
                has_dex_synergy = (
                    any("dexterity" in str(dc.get("description", "")).lower() for dc in (deck or []))
                    or any(any(k in r for k in ["KUNAI", "ODDLY_SMOOTH_STONE", "FOOTWORK"]) for r in relic_ids)
                    or any("FOOTWORK" in str(dc.get("id", "")).upper() for dc in (deck or []))
                )
                has_strike_dummy = any("STRIKE_DUMMY" in r for r in relic_ids)
                if "combine strikes" in title or "ultimate strike" in desc:
                    score += 30.0 + (n_strikes - n_defends) * 14.0 + (25.0 if has_strike_dummy else 0.0)
                elif "combine defends" in title or "ultimate defend" in desc:
                    score += 30.0 + (n_defends - n_strikes) * 14.0 - (18.0 if has_dex_synergy else 0.0) + (22.0 if arch.get("blocks", 0) <= 4 and not has_dex_synergy else 0.0)

            # Note: "overcome" is intentionally excluded here because Slippery Bridge Overcome loses a card from deck!
            if opt.get("is_proceed") or any(w in title for w in ["leave", "proceed", "exit", "abstain", "extract", "walk away", "ignore", "decline"]):
                score += 14

            if "heal" in desc:
                if hp_pct >= 0.88:
                    score += 0
                else:
                    score += 35 if hp_pct < 0.70 else 15
            if "DENSE_VEGETATION" in event_id and "rest" in title:
                score -= 45
            m_gold_ev = re.search(r"(\d+)\s+gold", desc)
            is_losing_gold = bool(
                re.search(r"\b(?:pay|spend|lose|lost|cost|costs|give|offer|sacrifice)\s+(?:all\s+|your\s+|\d+\s+)?gold\b", desc)
                or re.search(r"\b(?:pay|spend|lose|lost)\s+(?:all\s+|your\s+|\d+\s+)?gold\b", title)
                or re.search(r"-\s*\d+\s*gold\b", desc)
            )
            if m_gold_ev:
                g_amt = int(m_gold_ev.group(1))
                if is_losing_gold:
                    if "WATERLOGGED_SCRIPTORIUM" not in event_id and "MORPHIC_GROVE" not in event_id:
                        score -= min(60.0, max(15.0, g_amt * 0.25))
                else:
                    score += min(72.0, max(22.0, g_amt * 0.26))
            elif ("gold" in desc or "gold" in title):
                if is_losing_gold:
                    if "WATERLOGGED_SCRIPTORIUM" not in event_id and "MORPHIC_GROVE" not in event_id:
                        score -= 25.0
                else:
                    score += 32.0

            grants_relic = (
                "relic" in desc
                or "relic" in title
                or bool(opt.get("relic_name"))
                or ("DROWNING_BEACON" in event_id and ("climb" in title or "fresnel lens" in desc))
                or any(rk in desc for rk in [
                    "fresnel lens", "chosen cheese", "sword of stone", "dream catcher",
                    "whetstone", "war paint", "reptile trinket", "mr. struggles",
                    "daughter of the wind", "bing bong", "potion belt"
                ])
            )
            if "DROWNING_BEACON" in event_id and ("climb" in title or "fresnel lens" in desc):
                non_starter_blk_skills = sum(
                    1
                    for dc in (deck or [])
                    if str(dc.get("type") or "") == "Skill"
                    and not str(dc.get("id") or "").upper().startswith("DEFEND_")
                    and str(dc.get("name") or "").replace("+", "").strip() != "Defend"
                    and (is_block_card(dc) or "stretch" in str(dc.get("description") or "").lower())
                )
                if hp_pct > 0.35:
                    if non_starter_blk_skills <= 3:
                        score += 75.0
                    elif non_starter_blk_skills <= 5:
                        score += 40.0
                    else:
                        score += 20.0
            if grants_relic:
                score += 48
                if "DOLL_ROOM" in event_id:
                    if "take some time" in title or "2 " in desc:
                        score += 18
                    elif "examine" in title or "3 " in desc or "all " in desc:
                        score += 26 if hp >= 45 else 8

            if "remove" in desc or "transform" in desc or "purge" in desc:
                score += 32
            if "upgrade" in desc or "enchant" in desc:
                score += 26

            is_colorless_choice = ("colorless" in desc or ("BRAIN_LEECH" in event_id and "rip" in title))
            if is_colorless_choice:
                score += 44
            elif "rare card" in desc or "rare cards" in desc:
                score += 28
            elif "random card" in desc and "choose" not in desc:
                # Uncontrolled random card added directly to deck (e.g. Trash Heap: Grab Random Junk) risks deck bloat
                score -= 6
            elif any(w in desc for w in ["card reward", "add a card", "obtain a card", "choose a card", "cards to your deck", "3 card"]):
                score += 22

            if "THE_LEGENDS_WERE_TRUE" in event_id:
                if "nab" in title or "map" in title or "spoils map" in desc:
                    # Spoils Map is a dead-draw unplayable Quest card throughout Act 1!
                    score -= 32 if (hp >= 36 and hp_pct >= 0.50) else 12
                elif "exit" in title or "potion" in desc:
                    score += 18

            if "potion" in desc and "lose" not in desc:
                score += 22
            if "max hp" in desc:
                is_losing_max_hp = bool(
                    ("lose" in desc and "max hp" in desc)
                    or ("reduce" in desc and "max hp" in desc)
                    or re.search(r"-\s*\d+\s*max\s*hp", desc)
                )
                if is_losing_max_hp:
                    if grants_relic and hp_pct > 0.45:
                        # Trading small Max HP for a permanent Relic (e.g., Drowning Beacon: Climb -> Fresnel Lens) is high EV!
                        score -= 18 * high_reward_hp_scale
                    else:
                        score -= (120 if hp_pct <= 0.50 else 45) * caution_scale
                else:
                    if "WATERLOGGED_SCRIPTORIUM" not in event_id:
                        score += 24

            if "curse" in desc or "injury" in desc or "regret" in desc or "writhe" in desc or "clumsy" in desc:
                score -= 60

            dmg_match = re.search(r"(?:lose|take|suffer)\s+(\d+)\s+(?:hp|damage|health)", desc)
            dmg_val = int(dmg_match.group(1)) if dmg_match else 0
            is_repeatable_self_harm = any(w in title for w in ["linger", "hold on", "reach deeper", "immerse"])
            is_hp_loss = (
                dmg_val > 0
                or ("lose" in desc and "hp" in desc and "max hp" not in desc)
                or ("take" in desc and "damage" in desc)
                or is_repeatable_self_harm
            )

            # === SLIPPERY BRIDGE DYNAMIC CARD-RETENTION VS. HP EVALUATION ===
            if "SLIPPERY_BRIDGE" in event_id and bridge_lost_ret_score is not None:
                safe_hp_floor = 16 if route_context.get("has_rest_ahead") else 22
                if "overcome" in title:
                    if bridge_lost_ret_score <= 22:
                        # Free removal of a Curse, Status, or basic Strike/Defend!
                        score += 95
                    else:
                        card_val_delta = max(0.0, bridge_lost_ret_score - 15.0)
                        score -= card_val_delta * 0.95
                elif "hold on" in title:
                    est_hold_dmg = dmg_val if dmg_val > 0 else 3
                    if bridge_lost_ret_score <= 22:
                        # Never pay HP to reroll when Overcome already removes a basic Strike/Defend/Curse!
                        score -= 120
                    else:
                        card_val_delta = max(0.0, bridge_lost_ret_score - 15.0)
                        max_willing_dmg = max(4.0, min(9.0, card_val_delta / max(1.0, card_loss_exchange * 3.5)))
                        if (hp - est_hold_dmg) >= safe_hp_floor and est_hold_dmg <= max_willing_dmg:
                            score += 68
                        else:
                            score -= 250
                return score

            if is_hp_loss:
                est_dmg = dmg_val if dmg_val > 0 else (5 if ("BRAIN_LEECH" in event_id and "rip" in title) else (8 if is_repeatable_self_harm else 10))
                is_high_reward_trade = grants_relic or is_colorless_choice or ("max hp" in desc and "gain" in desc)
                eff_scale = high_reward_hp_scale if is_high_reward_trade else caution_scale
                rest_cushion = 0.85 if route_context.get("has_rest_ahead") else 1.0
                safe_floor = 14 if route_context.get("has_rest_ahead") else 18

                if est_dmg >= hp or (hp - est_dmg) <= 10:
                    score -= 9999
                elif hp <= 20 or hp_pct <= 0.32 or (hp - est_dmg) <= safe_floor:
                    score -= 300 * caution_scale
                elif hp_pct <= 0.50 or (hp - est_dmg) <= 25:
                    score -= (42 if is_high_reward_trade else 75) * eff_scale * rest_cushion
                else:
                    score -= (18 if is_high_reward_trade else 28) * eff_scale * rest_cushion

                if est_dmg > 8 and (hp - est_dmg) > safe_floor and hp_pct > 0.32:
                    dmg_excess = est_dmg - 8
                    per_hp_w = 1.8 if is_high_reward_trade else 3.2
                    score -= dmg_excess * per_hp_w * eff_scale * rest_cushion

                if (
                    est_dmg >= 7
                    and hp_pct < 0.72
                    and not is_high_reward_trade
                    and not ("remove" in desc or "transform" in desc or "purge" in desc)
                ):
                    score -= 28 * caution_scale * rest_cushion

                if is_repeatable_self_harm:
                    repeat_cnt = sum(1 for e in recent_events if any(w in e for w in ["linger", "immerse", "hold on", "reach deeper"]))
                    score -= repeat_cnt * 25
                    if repeat_cnt >= 2 or hp <= 36 or hp_pct <= 0.52:
                        score -= 300
                    elif "ABYSSAL_BATHS" in event_id and repeat_cnt == 0 and hp >= 48 and hp_pct >= 0.68:
                        score += 28

            return score

        best_opt = max(unlocked_options, key=score_event_option)
        log(f"Event Choice ({event_id}): Picked '{best_opt.get('title')}' (HP: {player.get('hp')}/{player.get('max_hp')}, RouteShop={route_context.get('has_shop_ahead')}, RouteRest={route_context.get('has_rest_ahead')})")

        # Record pending enchant type for phase 2 card selection
        b_title = (best_opt.get("title") or "").lower()
        b_desc = (best_opt.get("description") or "").lower()
        b_text = f"{b_title} {b_desc}"
        if "WOOD_CARVINGS" in event_id and any(w in b_title for w in ["snake", "slither"]):
            run_history["pending_enchant_type"] = "SLITHER"
        elif "SELF_HELP_BOOK" in event_id:
            if "sharp" in b_text:
                run_history["pending_enchant_type"] = "SHARP"
            elif "nimble" in b_text:
                run_history["pending_enchant_type"] = "NIMBLE"
            elif "swift" in b_text:
                run_history["pending_enchant_type"] = "SWIFT"
        elif "SPIRALING_WHIRLPOOL" in event_id and any(w in b_title for w in ["observe", "spiral"]):
            run_history["pending_enchant_type"] = "SPIRAL"
        elif "WATERLOGGED_SCRIPTORIUM" in event_id and any(w in b_text for w in ["tentacle", "sponge", "steady", "quill"]):
            run_history["pending_enchant_type"] = "STEADY"
        elif "SYMBIOTE" in event_id and any(w in b_text for w in ["approach", "corrupted"]):
            run_history["pending_enchant_type"] = "CORRUPTED"
        elif "FIELD_OF_MAN_SIZED_HOLES" in event_id and any(w in b_text for w in ["enter", "hole", "perfect_fit", "fit"]):
            run_history["pending_enchant_type"] = "PERFECT_FIT"
        elif "GRAVE_OF_THE_FORGOTTEN" in event_id and any(w in b_text for w in ["confront", "truth", "soul"]):
            run_history["pending_enchant_type"] = "SOULS_POWER"
        elif "STONE_OF_ALL_TIME" in event_id and any(w in b_text for w in ["push", "vigorous"]):
            run_history["pending_enchant_type"] = "VIGOROUS"

    run_history["skipped_card_rewards_count"] = 0
    run_history["last_claimed_card_items_count"] = None
    api_post({"action": "choose_event_option", "index": best_opt["index"]})
    run_history["events"].append(best_opt.get("title", "EventOption"))
    if _should_sleep:
        time.sleep(0.8)


def handle_bundle_select(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    api_post = api_post_fn or _default_api_post
    _should_sleep = api_post is _default_api_post
    bundle_data = state.get("bundle_select", {})
    if bundle_data.get("preview_showing") or bundle_data.get("can_confirm"):
        res = api_post({"action": "confirm_bundle_selection"})
        log(f"Confirmed bundle selection -> {res.get('status')}")
        if _should_sleep:
            time.sleep(1.0)
        return

    bundles = bundle_data.get("bundles", [])
    if not bundles:
        api_post({"action": "proceed"})
        if _should_sleep:
            time.sleep(0.8)
        return

    player = state.get("player", {})
    character = player.get("character", run_history.get("character", ""))
    deck = get_current_deck(state)

    inj_bd = consume_ooc_decision(state, session_cache, ("bundle_select", "out_of_combat"), ("bundle_decision",))
    if inj_bd is not None:
        raw_b = inj_bd if isinstance(inj_bd, int) else (inj_bd.get("bundle_index") if isinstance(inj_bd, dict) and inj_bd.get("bundle_index") is not None else (inj_bd.get("index") if isinstance(inj_bd, dict) else None))
        if raw_b is not None:
            api_post({"action": "select_bundle", "index": raw_b})
            api_post({"action": "confirm_bundle_selection"})
            chosen_b = next((b for b in bundles if b.get("index") == raw_b), None)
            if chosen_b is None and isinstance(raw_b, int) and 0 <= raw_b < len(bundles):
                chosen_b = bundles[raw_b]
            if chosen_b is not None:
                record_deck_additions(chosen_b.get("cards") or [])
            return

    if yield_for_agent:
        return {
            "status": "YIELD_FOR_AGENT",
            "yield_type": "OUT_OF_COMBAT_DECISION",
            "screen_type": "bundle_select",
            "bundles": [
                {**b, "cards": _slim_ooc_cards(b.get("cards"))} if isinstance(b, dict) else b
                for b in (bundles or [])
            ],
            "deck_profile": compile_deck_profile(deck, relics=player.get("relics"), character=character),
            "actuarial_advisory": safe_advisory(state),
        }

    cur_deck_len = len(deck) if deck else 10
    if cur_deck_len <= 15:
        skip_thresh = 48.0
    elif cur_deck_len <= 22:
        skip_thresh = 54.0
    elif cur_deck_len <= 30:
        skip_thresh = 60.0
    else:
        skip_thresh = 66.0

    def score_bundle(b):
        bcards = b.get("cards", [])
        if not bcards:
            return -999.0
        baseline = skip_thresh - 8.0
        return sum(max(-60.0, evaluate_card(c, deck=deck, character=character, player=player)) - baseline for c in bcards)

    best_bundle = max(bundles, key=score_bundle)
    b_idx = best_bundle.get("index", 0)
    card_names = [c.get("name", "Card") for c in best_bundle.get("cards", [])]
    log(f"Selected card bundle {b_idx}: {', '.join(card_names)}")
    api_post({"action": "select_bundle", "index": b_idx})
    if _should_sleep:
        time.sleep(0.6)
    res2 = api_post({"action": "confirm_bundle_selection"})
    log(f"Confirmed bundle {b_idx} -> {res2.get('status')}")
    for c in best_bundle.get("cards", []):
        run_history["picked_cards"].append(c.get("name", "Card"))
        run_history["tracked_deck"].append(c)
    if _should_sleep:
        time.sleep(1.0)


def combat_card_select_score(c, state, deck=None, character="", is_to_draw_pile=False, free_play=False):
    """战斗内从弃牌堆/抽牌堆/药水奖励中选牌：按本回合剩余能量能否打出、斩杀价值与实际伤害/格挡打分，且绝不触发同名卡重复惩罚！"""
    last_combat = run_history.get("last_combat_state", {}) or {}
    lc_player = last_combat.get("player") or {}
    if state.get("player"):
        player = dict(state["player"])
        for _mk in ("max_energy", "status", "powers"):
            if not player.get(_mk) and lc_player.get(_mk) is not None:
                player[_mk] = lc_player[_mk]
    else:
        player = lc_player
    battle = state.get("battle") or last_combat.get("battle") or {}
    energy = int(player.get("energy") if player.get("energy") is not None else last_combat.get("energy", 0))
    hand = player.get("hand") or last_combat.get("hand") or []
    alive_enemies = [e for e in (battle.get("enemies") or []) if e.get("hp", 0) > 0]
    orbs = player.get("orbs") or last_combat.get("orbs") or []
    round_num = int(battle.get("round", 1))
    stars = int(player.get("stars") if player.get("stars") is not None else last_combat.get("stars", 0))
    unblocked = int(state.get("unblocked") if state.get("unblocked") is not None else last_combat.get("unblocked", 0))

    c_eval = dict(c)
    if free_play:
        if str(c_eval.get("cost", "")).upper() != "X":
            c_eval["cost"] = 0
        c_eval["can_play"] = True
        c_eval["is_free_this_turn"] = True

    cid = c_eval.get("id", "").upper().replace("CARD.", "").strip()
    cname = c_eval.get("name", "")
    ctype = c_eval.get("type", "")
    c_cost = 0 if (free_play and str(c_eval.get("cost", "")).upper() != "X") else get_card_energy_cost(c_eval, energy)
    s_cost = get_card_star_cost(c_eval)
    desc = (c_eval.get("description") or "").lower()
    replay_mult = 1 + get_card_replay_count(c_eval)
    if cid in {"DISINTEGRATION", "MIND_ROT", "SLOTH", "WASTE_AWAY"}:
        kd_eval = monster_engine.evaluate_knowledge_demon_curse_choice(
            [c_eval], player=player, deck=deck, enemies=alive_enemies
        )
        if kd_eval.get("is_curse_of_knowledge"):
            return float((kd_eval.get("scores") or {}).get(cid, -50.0))
    if ctype == "Quest" or is_status_or_curse_id(cid, ctype) or "SPOILS_MAP" in cid:
        return -2000
    if is_to_draw_pile:
        if (cid.startswith("STRIKE_") or cname.replace("+", "").strip() == "Strike") and replay_mult == 1:
            return -300
        if (cid.startswith("DEFEND_") or cname.replace("+", "").strip() == "Defend") and replay_mult == 1:
            return -200 if unblocked == 0 else 15
        # evaluate_card already includes upgrade (+15) and enchantment bonuses
        base_td = evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False)
        if ctype == "Power" and round_num <= 5:
            base_td += 20.0
        return base_td

    score = 0.0
    can_afford_now = (c_cost <= energy and s_cost <= stars)
    if not can_afford_now and "retain" not in desc:
        # Cannot play this card this turn! Still rank by intrinsic card quality (without duplicate penalty) so if all choices cost > energy, we pick the best card rather than Strike!
        base_q = evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False)
        if cid.startswith("STRIKE_") and replay_mult == 1:
            base_q = 5
        elif cid.startswith("DEFEND_") and replay_mult == 1:
            base_q = 12
        return -400 + base_q * 0.5

    fetch_played = any(
        x.get("index") != c.get("index") and x.get("id", "").upper() == "FETCH"
        for x in (player.get("discard_pile", []) or [])
    )
    if cid == "FETCH" and fetch_played:
        score -= 60

    if cid == "COLOSSUS" and not any(
        any("VULNERABLE" in str(st.get("id", "")).upper() for st in (en.get("status") or en.get("statuses") or en.get("powers") or []))
        for en in alive_enemies
    ):
        score -= 45

    if alive_enemies and can_afford_now:
        hand_plus = list(hand) + [dict(c_eval, can_play=True)]
        is_lethal_any = False
        lethal_dmg = 0
        for e in alive_enemies:
            if monster_engine.does_enemy_split_on_death(e) or monster_engine.does_enemy_respawn_on_death(e):
                continue
            is_l, _, dmg, _, _ = solve_lethal_knapsack(
                hand_plus, energy, stars, e, orbs=orbs, alive_enemy_count=len(alive_enemies),
                alive_enemies=alive_enemies, player=player, round_num=round_num, allow_post_attack_doom=False,
            )
            if is_l:
                is_lethal_any = True
                lethal_dmg = max(lethal_dmg, dmg)
        if is_lethal_any:
            return 2000 + lethal_dmg

        # M2 Tactic 2: Hologram / Fetch Beam Search rollout for hand + candidate net turn gain
        enemy_threats = {}
        for e in alive_enemies:
            eid = e.get("entity_id") or e.get("id")
            et = e.get("threat")
            if et is None:
                et_calc = 0
                for intent in (e.get("intents") or []):
                    if not _is_attack_intent(intent):
                        continue
                    lbl = str(intent.get("label") or "").strip()
                    m_x = re.match(r"^(\d+)\s*[xX×]\s*(\d+)", lbl)
                    if m_x:
                        et_calc += int(m_x.group(1)) * int(m_x.group(2))
                    else:
                        m_num = re.match(r"^(\d+)\b", lbl)
                        if m_num:
                            et_calc += int(m_num.group(1))
                et = et_calc
            enemy_threats[eid] = int(et or 0)

        def _default_en_prio(en):
            eid = en.get("entity_id") or en.get("id")
            return float(enemy_threats.get(eid, 0)) + monster_engine.get_monster_combat_focus_bonus(en, round_num)

        def _default_is_minion(en):
            return any("MINION" in str(st.get("id") or "").upper() for st in (en.get("status") or en.get("statuses") or en.get("powers") or []))

        eff_blk = int(player.get("block") or 0)
        hp_val = max(1, int(player.get("hp") or 50))
        _, _, base_bs_score, _, _ = beam_search_best_turn_action(
            hand=hand,
            energy=energy,
            stars=stars,
            player=player,
            alive_enemies=alive_enemies,
            enemy_threats=dict(enemy_threats),
            enemy_priority_fn=_default_en_prio,
            is_minion_fn=_default_is_minion,
            effective_block=eff_blk,
            hand_status_dmg=0,
            orbs=orbs,
            orb_empty_slots=int(player.get("orb_empty_slots") or 0),
            round_num=round_num,
        )
        if base_bs_score is None:
            init_unblk_sim = max(0, sum(enemy_threats.values()) - eff_blk)
            if init_unblk_sim <= 2:
                base_bs_score = -(init_unblk_sim * 3.2)
            else:
                danger_m = 26.0 if (hp_val - init_unblk_sim <= 18) else 13.5
                base_bs_score = -(2 * 3.2 + (init_unblk_sim - 2) * danger_m)

        _, _, plus_bs_score, _, _ = beam_search_best_turn_action(
            hand=hand_plus,
            energy=energy,
            stars=stars,
            player=player,
            alive_enemies=alive_enemies,
            enemy_threats=dict(enemy_threats),
            enemy_priority_fn=_default_en_prio,
            is_minion_fn=_default_is_minion,
            effective_block=eff_blk,
            hand_status_dmg=0,
            orbs=orbs,
            orb_empty_slots=int(player.get("orb_empty_slots") or 0),
            round_num=round_num,
        )
        if plus_bs_score is not None:
            net_bs_gain = float(plus_bs_score) - float(base_bs_score)
            score += net_bs_gain * 1.5

    dmg = 0
    for e in (alive_enemies or [None]):
        dmg = max(dmg, estimate_card_damage(c_eval, current_energy=energy, enemy=e, player=player))
    blk = estimate_card_block(c_eval, current_energy=energy, player=player)
    intrinsic = evaluate_card(c_eval, deck=deck, character=character, include_duplicate_penalty=False) * 0.35
    if cid.startswith("STRIKE_") and replay_mult == 1:
        intrinsic = 2.0
    elif cid.startswith("DEFEND_") and replay_mult == 1:
        intrinsic = 4.0

    w_blk = 4.2 if unblocked > 0 else 2.0
    score += dmg * 3.5 + blk * w_blk + intrinsic + get_card_enchantment_bonus(c) * 0.5
    return score


def _execute_card_select_request(
    req_indices,
    unselected,
    selected_indices,
    cards,
    target_count,
    screen_type,
    can_confirm,
    is_up_to,
    api_post,
    is_exact_list=False,
    is_confirm_only=False,
    is_remove_like=False,
    session_cache=None,
):
    """
    Executes card_select clicks, tracks cross-frame confirmation if `can_confirm` refreshes
    on a subsequent frame, syncs tracked_deck removals, and enforces up-to-K / Sea Glass confirm.
    """
    allow_confirm = (screen_type != "choose") or bool(can_confirm) or bool(is_up_to)
    if is_confirm_only:
        api_post({"action": "confirm_selection"})
        run_history["pending_enchant_type"] = None
        consume_ooc_binding(session_cache, "card_select_pending")
        return True

    resolved_all = []
    newly_picked_cards = []
    pool_by_idx = {c.get("index"): c for c in (cards or []) if isinstance(c, dict)}
    for ri in req_indices:
        res_idx = _resolve_card_index_in_pool(cards, ri)
        if res_idx is not None:
            resolved_all.append(res_idx)
            if res_idx not in selected_indices:
                api_post({"action": "select_card", "index": res_idx})
                selected_indices.add(res_idx)
                picked_obj = pool_by_idx.get(res_idx)
                if picked_obj is not None:
                    newly_picked_cards.append(picked_obj)

    if is_remove_like:
        shop_sum = run_history.get("shop_session_summary")
        for rc in newly_picked_cards:
            record_deck_removal(rc)
            if isinstance(shop_sum, dict) and shop_sum.get("expecting_removal"):
                shop_sum.setdefault("removed", []).append(str(rc.get("id") or rc.get("name") or "Card"))
                shop_sum["expecting_removal"] = False
                shop_sum.pop("pending_remove_target", None)

    if newly_picked_cards or ((is_exact_list or is_up_to) and resolved_all and all(idx in selected_indices for idx in resolved_all)):
        all_targets_selected = bool(resolved_all) and all(idx in selected_indices for idx in resolved_all)
        should_confirm = allow_confirm and (
            (len(selected_indices) >= target_count)
            or (bool(can_confirm) and all_targets_selected and (is_exact_list or is_up_to))
        )
        if should_confirm:
            api_post({"action": "confirm_selection"})
            run_history["pending_enchant_type"] = None
            consume_ooc_binding(session_cache, "card_select_pending")
        elif is_exact_list or is_up_to:
            # Game has not yet refreshed selected_cards / can_confirm -> persist pending targets for next frame
            set_ooc_binding(
                session_cache,
                "card_select_pending",
                {
                    "target_indices": resolved_all,
                    "is_up_to": bool(is_up_to),
                    "is_exact_list": bool(is_exact_list),
                    "is_remove_like": bool(is_remove_like),
                    "confirm_when_done": True,
                },
            )
        return True
    return False


_FREE_PLAY_SELECT_TRIGGERS = frozenset({
    "ATTACK_POTION",
    "SKILL_POTION",
    "POWER_POTION",
    "COLORLESS_POTION",
    "LIQUID_MEMORIES",
    "TOUCH_OF_INSANITY",
    "ABUNDANCE",
    "DISCOVERY",
    "SPLASH",
})


def _get_active_combat_trigger(state):
    """Return the active in-combat card/potion trigger ID if it occurred in the current round."""
    trig = str(run_history.get("last_combat_trigger_id") or "").upper().replace("CARD.", "").replace("POTION.", "").strip()
    if not trig:
        return ""
    trig_round = int(run_history.get("last_combat_trigger_round") or 0)
    battle = (state.get("battle") if isinstance(state, dict) else None) or {}
    cur_round = int(battle.get("round") or 0)
    if trig_round > 0 and cur_round > 0 and trig_round != cur_round:
        return ""
    return trig


def handle_card_select(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    api_post = api_post_fn or _default_api_post
    _should_sleep = api_post is _default_api_post
    card_select = state.get("card_select", {})
    cards = card_select.get("cards", [])
    if not cards:
        api_post({"action": "confirm_selection"})
        consume_ooc_binding(session_cache, "card_select_pending")
        run_history["last_combat_trigger_id"] = ""
        if _should_sleep:
            time.sleep(0.5)
        return

    prompt = (card_select.get("prompt") or "").lower()
    _active_trig = _get_active_combat_trigger(state)
    is_free_play_select = (
        bool(run_history.pop("pending_combat_free_select", False))
        or (_active_trig in _FREE_PLAY_SELECT_TRIGGERS)
        or ("free to play" in prompt)
        or ("free" in prompt and ("play" in prompt or "turn" in prompt))
        or ("costs 0" in prompt)
        or ("cost 0" in prompt)
    )
    is_to_draw_pile = ("draw pile" in prompt and "from your draw pile" not in prompt) or ("on top of" in prompt)
    screen_type = (card_select.get("screen_type") or "").lower()
    selected_cards = card_select.get("selected_cards") or []
    selected_indices = {c.get("index") if isinstance(c, dict) else c for c in selected_cards}
    if not selected_indices and card_select.get("selected_indices"):
        selected_indices = set(card_select.get("selected_indices"))

    target_count = int(card_select.get("target_count") or 1)
    match = re.search(r"(?:choose|select)\s+(?:up\s+to\s+)?(\d+)", prompt)
    if match:
        target_count = int(match.group(1))

    unselected = [c for c in cards if c.get("index") not in selected_indices]
    can_confirm = bool(card_select.get("can_confirm"))
    is_up_to = ("up to" in prompt or "up to" in screen_type or "any number" in prompt)
    is_upgrade_screen = ("upgrade" in prompt or "smith" in prompt or screen_type == "upgrade")
    is_remove_screen = (any(w in prompt for w in ("remove", "purge")) or screen_type in ("remove", "purge"))
    is_remove_like = (
        is_remove_screen
        or any(w in prompt for w in ("transform", "replace", "sacrifice", "combine"))
        or _is_turn_transform_prompt(prompt)
        or screen_type in ("transform", "remove", "purge", "combine")
    )

    # 1. Cross-frame continuation binding from previous partial card_select frame (never double-yields)
    pending_cs = consume_ooc_binding(session_cache, "card_select_pending")
    if isinstance(pending_cs, dict):
        p_targets = list(pending_cs.get("target_indices") or [])
        rem_targets = [idx for idx in p_targets if idx not in selected_indices]
        if rem_targets or (p_targets and all(idx in selected_indices for idx in p_targets)):
            if _execute_card_select_request(
                p_targets,
                unselected,
                selected_indices,
                cards,
                target_count,
                screen_type,
                can_confirm=can_confirm,
                is_up_to=bool(pending_cs.get("is_up_to", is_up_to)),
                api_post=api_post,
                is_exact_list=bool(pending_cs.get("is_exact_list", True)),
                is_remove_like=bool(pending_cs.get("is_remove_like", is_remove_like)),
                session_cache=session_cache,
            ):
                if _should_sleep:
                    time.sleep(0.5)
                return

    # 2. Multi-step M3 bindings (Campfire smith -> card_select, Shop removal -> card_select, Event -> card_select)
    bound_dec = None
    if is_upgrade_screen:
        bound_dec = consume_ooc_binding(session_cache, "rest_smith") or consume_ooc_binding(session_cache, "event_card_select")
    elif is_remove_screen:
        bound_dec = consume_ooc_binding(session_cache, "shop_removal") or consume_ooc_binding(session_cache, "event_card_select")
    else:
        bound_dec = consume_ooc_binding(session_cache, "event_card_select")

    bound_miss_warning = None
    if isinstance(bound_dec, dict):
        b_indices = []
        avail_pool = unselected or cards
        avail_idx_set = {c.get("index") for c in (avail_pool or []) if isinstance(c, dict)}
        if isinstance(bound_dec.get("target_card_ids"), list):
            b_indices = match_card_indices_by_id(avail_pool, bound_dec["target_card_ids"], prefer_plain=is_remove_like)
        elif bound_dec.get("target_card_id"):
            b_indices = match_card_indices_by_id(avail_pool, [bound_dec["target_card_id"]], prefer_plain=is_remove_like)
        elif bound_dec.get("target_card_index") is not None and bound_dec.get("target_card_index") in avail_idx_set:
            b_indices = [bound_dec["target_card_index"]]
        elif bound_dec.get("target_card_index") is not None:
            b_indices = [bound_dec["target_card_index"]]
        if b_indices:
            if bound_dec.get("log_greedy_smith"):
                gctx = bound_dec["log_greedy_smith"]
                pool_map = {c.get("index"): c for c in (unselected or cards or []) if isinstance(c, dict)}
                picked_c = pool_map.get(b_indices[0]) or {}
                cname = str(picked_c.get("name") or picked_c.get("id") or "Card")
                append_decision_journal(
                    f"F{gctx.get('floor', 1)} RestSite ({gctx.get('hp')}/{gctx.get('max_hp')} HP): chose Smith ({cname}) over Rest"
                )
            if _execute_card_select_request(
                b_indices,
                unselected,
                selected_indices,
                cards,
                target_count,
                screen_type,
                can_confirm=can_confirm,
                is_up_to=is_up_to,
                api_post=api_post,
                is_exact_list=True,
                is_remove_like=is_remove_like,
                session_cache=session_cache,
            ):
                if _should_sleep:
                    time.sleep(0.5)
                return
        else:
            bound_miss_warning = (
                f"Bound card_select target {bound_dec.get('target_card_id') or bound_dec.get('target_card_ids') or bound_dec.get('target_card_index')} "
                f"not found in available card_select pool ({len(unselected or cards)} cards)"
            )
            log(f"WARNING: {bound_miss_warning}")

    _injected_cs = _consume_injected_popup_decision(
        state, session_cache, ("combat_card_select", "combat_generated_card_choice", "card_select", "out_of_combat"), ("card_select_decision",)
    )
    if _injected_cs is not None:
        _cs_act = str(_injected_cs.get("action") or _injected_cs.get("decision") or "").lower() if isinstance(_injected_cs, dict) else str(_injected_cs).lower()
        if _cs_act in ("confirm", "skip", "confirm_selection"):
            _execute_card_select_request(
                [], unselected, selected_indices, cards, target_count, screen_type,
                can_confirm=True, is_up_to=is_up_to, api_post=api_post, is_confirm_only=True, session_cache=session_cache,
            )
            if _should_sleep:
                time.sleep(0.5)
            return
        if isinstance(_injected_cs, dict) and isinstance(_injected_cs.get("target_card_ids"), list):
            req_ids = list(_injected_cs["target_card_ids"])
            if not req_ids:
                _execute_card_select_request(
                    [], unselected, selected_indices, cards, target_count, screen_type,
                    can_confirm=True, is_up_to=True, api_post=api_post, is_confirm_only=True, session_cache=session_cache,
                )
                return
            _req_idxs = match_card_indices_by_id(unselected or cards, req_ids, prefer_plain=is_remove_like)
            if _execute_card_select_request(
                _req_idxs,
                unselected,
                selected_indices,
                cards,
                target_count,
                screen_type,
                can_confirm=can_confirm,
                is_up_to=is_up_to,
                api_post=api_post,
                is_exact_list=True,
                is_remove_like=is_remove_like,
                session_cache=session_cache,
            ):
                if _should_sleep:
                    time.sleep(0.5)
                return
        if isinstance(_injected_cs, int):
            _req_idxs = [_injected_cs]
            is_list_req = True
        elif isinstance(_injected_cs, dict):
            if _injected_cs.get("target_card_id"):
                _req_idxs = match_card_indices_by_id(unselected or cards, [_injected_cs["target_card_id"]], prefer_plain=is_remove_like)
                is_list_req = True
            elif isinstance(_injected_cs.get("indices"), list):
                _req_idxs = list(_injected_cs["indices"])
                is_list_req = True
            else:
                _single = _injected_cs.get("index") if _injected_cs.get("index") is not None else _injected_cs.get("card_index")
                _req_idxs = [_single] if _single is not None else []
                is_list_req = False
        else:
            _req_idxs = []
            is_list_req = False
        if _execute_card_select_request(
            _req_idxs,
            unselected,
            selected_indices,
            cards,
            target_count,
            screen_type,
            can_confirm=can_confirm,
            is_up_to=is_up_to,
            api_post=api_post,
            is_exact_list=is_list_req,
            is_remove_like=is_remove_like,
            session_cache=session_cache,
        ):
            if _should_sleep:
                time.sleep(0.5)
            return

    if not unselected or (can_confirm and len(selected_indices) >= target_count):
        api_post({"action": "confirm_selection"})
        log("Confirmed card selection")
        run_history["pending_enchant_type"] = None
        if _should_sleep:
            time.sleep(0.8)
        return

    player = state.get("player", {}) or {}
    deck = get_current_deck(state)
    character = player.get("character", run_history.get("character", ""))

    battle = state.get("battle") or {}
    alive_enemies = [e for e in (battle.get("enemies") or []) if int(e.get("hp") or 0) > 0]
    is_in_combat = (
        bool(state.get("in_combat"))
        or bool(card_select.get("in_combat"))
        or bool(state.get("combat_state"))
        or bool(battle.get("is_play_phase"))
        or bool(alive_enemies)
        or bool(player.get("hand"))
        or bool(player.get("draw_pile"))
        or bool(player.get("discard_pile"))
    )
    if yield_for_agent and not is_in_combat and unselected:
        yield_payload = {
            "status": "YIELD_FOR_AGENT",
            "yield_type": "OUT_OF_COMBAT_DECISION",
            "screen_type": "card_select",
            "screen_mode": screen_type,
            "prompt": card_select.get("prompt", ""),
            "target_count": target_count,
            "is_up_to": is_up_to,
            "can_confirm": can_confirm,
            "cards": _slim_ooc_cards(cards),
            "selected_cards": _slim_ooc_cards(selected_cards),
            "deck_profile": compile_deck_profile(deck, relics=player.get("relics"), character=character),
            "route_context": dict(
                state.get("route_context")
                or run_history.get("route_context")
                or (
                    {
                        "act_boss": str(run_history.get("act_boss") or "").upper(),
                        "boss_prep": monster_engine.get_boss_prep_profile(run_history.get("act_boss") or ""),
                    }
                    if run_history.get("act_boss")
                    else {}
                )
            ),
            "actuarial_advisory": safe_advisory(state),
        }
        if bound_miss_warning:
            yield_payload["warning"] = bound_miss_warning
        return yield_payload

    # Special case: "up to N" cards selection (e.g., Purity, remove up to 3 cards; Claws transform up to 6 cards)
    if can_confirm and is_up_to and len(selected_indices) >= 1:
        if any(w in prompt for w in ["exhaust", "remove", "purge"]) or screen_type in ["exhaust", "remove", "purge"]:
            worth_removing = any(
                is_status_or_curse_id(c)
                or str(c.get("id", "")).upper().startswith("STRIKE_")
                or str(c.get("id", "")).upper().startswith("DEFEND_")
                for c in unselected
            )
            if not worth_removing:
                api_post({"action": "confirm_selection"})
                log("Confirmed card selection early (no more junk to remove/exhaust)")
                run_history["pending_enchant_type"] = None
                if _should_sleep:
                    time.sleep(0.8)
                return
        elif any(w in prompt for w in ["transform", "maul"]) or _is_turn_transform_prompt(prompt) or screen_type == "transform":
            worth_transforming = any(
                evaluate_deck_card_retention(c, deck=deck, character=character, is_transform=True) < 42.0
                for c in unselected
            )
            if not worth_transforming:
                api_post({"action": "confirm_selection"})
                log("Confirmed card selection early (no more low-retention junk to transform)")
                run_history["pending_enchant_type"] = None
                if _should_sleep:
                    time.sleep(0.8)
                return

    # Early stop guard for "any number" / "sea glass" / optional additive selection (E.1)
    if (not is_in_combat) and can_confirm and ("any number" in prompt or "sea glass" in prompt or (is_up_to and any(w in prompt for w in ["add", "choose", "obtain"]))):
        if unselected:
            best_c = max(unselected, key=lambda c: evaluate_card(c, deck=deck, character=character, player=player))
            best_sc = evaluate_card(best_c, deck=deck, character=character, player=player)
            if best_sc < 62.0:
                api_post({"action": "confirm_selection"})
                log(f"Confirmed card selection early (best candidate {best_c.get('name')} score {best_sc} < 62.0)")
                run_history["pending_enchant_type"] = None
                if _should_sleep:
                    time.sleep(0.8)
                return
    elif is_in_combat and can_confirm and is_up_to and len(selected_indices) >= 1 and not (
        any(w in prompt for w in ["exhaust", "remove", "purge", "transform", "maul"]) or _is_turn_transform_prompt(prompt)
    ):
        if unselected:
            best_c = max(
                unselected,
                key=lambda c: combat_card_select_score(
                    c,
                    state,
                    deck=deck,
                    character=character,
                    is_to_draw_pile=is_to_draw_pile,
                    free_play=is_free_play_select,
                ),
            )
            best_sc = combat_card_select_score(
                best_c,
                state,
                deck=deck,
                character=character,
                is_to_draw_pile=is_to_draw_pile,
                free_play=is_free_play_select,
            )
            if best_sc < 0:
                api_post({"action": "confirm_selection"})
                log(f"Confirmed combat card selection early (remaining best {best_c.get('name')} score {best_sc:.1f} < 0)")
                run_history["pending_enchant_type"] = None
                if _should_sleep:
                    time.sleep(0.6)
                return

    ok = True
    if "upgrade" in prompt or "smith" in prompt or screen_type == "upgrade":
        unselected_upg = [c for c in unselected if is_card_upgradable(c)]
        pool = unselected_upg if unselected_upg else unselected
        best_card = max(pool, key=lambda c: evaluate_card_upgrade(c, deck=deck, character=character))
        upg_score = evaluate_card_upgrade(best_card, deck=deck, character=character)
        api_post({"action": "select_card", "index": best_card["index"]})
        log(f"Selected card to upgrade: {best_card.get('name')} (upgrade score {upg_score:.1f})")
        if _should_sleep:
            time.sleep(0.4)
    elif any(w in prompt for w in ["exhaust", "recycle"]) or screen_type == "exhaust":
        # Combat draw/discard pile Exhaust (e.g. Cleanse): exhaust Statuses/Curses/Spoils Map/unenchanted Strikes FIRST, NEVER Reaper Form!
        def combat_exhaust_priority(c):
            ctype = c.get("type", "")
            cid = c.get("id", "").upper().replace("CARD.", "").strip()
            cname = c.get("name", "").replace("+", "").strip()
            if is_status_or_curse_id(cid, ctype):
                return -2000
            if ctype == "Quest" or "SPOILS_MAP" in cid:
                return -1500
            enc_b = get_card_enchantment_bonus(c)
            rep_c = get_card_replay_count(c)
            if cid.startswith("STRIKE_") or cname == "Strike":
                return (-300 if not c.get("is_upgraded") else -180) + enc_b + rep_c * 140
            if cid.startswith("DEFEND_") or cname == "Defend":
                return (-200 if not c.get("is_upgraded") else -90) + enc_b + rep_c * 140
            return evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False) + enc_b + rep_c * 140

        target_card = min(unselected, key=combat_exhaust_priority)
        ex_score = combat_exhaust_priority(target_card)
        api_post({"action": "select_card", "index": target_card["index"]})
        log(f"Selected card to exhaust: {target_card.get('name')} (exhaust priority {ex_score:.1f})")
        if _should_sleep:
            time.sleep(0.4)
    elif not is_in_combat and (any(w in prompt for w in ["remove", "purge", "transform", "replace", "sacrifice", "combine"]) or _is_turn_transform_prompt(prompt) or screen_type in ["transform", "remove", "purge", "combine"]):
        is_transform = ("transform" in prompt or "maul" in prompt or _is_turn_transform_prompt(prompt) or screen_type == "transform")
        if "maul" in prompt:
            def _maul_transform_key(c):
                ret = evaluate_deck_card_retention(c, deck=deck, character=character, is_transform=True)
                cid_up = str(c.get("id", "")).upper()
                cname_clean = str(c.get("name", "")).replace("+", "").strip()
                is_upg = bool(c.get("is_upgraded")) or "+" in str(c.get("name", ""))
                if ret < 42.0 and (cid_up.startswith("STRIKE_") or cname_clean == "Strike") and is_upg:
                    return ret - 35.0
                return ret
            target_card = min(unselected, key=_maul_transform_key)
        else:
            target_card = min(
                unselected,
                key=lambda c: evaluate_deck_card_retention(c, deck=deck, character=character, is_transform=is_transform),
            )
        ret_score = evaluate_deck_card_retention(target_card, deck=deck, character=character, is_transform=is_transform)
        api_post({"action": "select_card", "index": target_card["index"]})
        log(f"Selected card to {'transform' if is_transform else 'remove'}: {target_card.get('name')} (retention score {ret_score})")
        if not is_in_combat:
            # Sync removal with tracked_deck (C.3)
            t_deck = run_history.get("tracked_deck", [])
            tgt_cid = str(target_card.get("id", "")).upper()
            tgt_name = target_card.get("name", "")
            for idx_d, dc in enumerate(t_deck):
                if str(dc.get("id", "")).upper() == tgt_cid or dc.get("name") == tgt_name:
                    t_deck.pop(idx_d)
                    break
        if _should_sleep:
            time.sleep(0.4)
    elif "enchant" in prompt or "spiral" in prompt or "steady" in prompt or "instinct" in prompt or "goopy" in prompt or "vigorous" in prompt or screen_type == "enchant" or run_history.get("pending_enchant_type"):
        enchant_type = run_history.get("pending_enchant_type")
        if not enchant_type:
            p_up = prompt.upper()
            for et in ["SLITHER", "SHARP", "NIMBLE", "SWIFT", "SPIRAL", "STEADY", "CORRUPTED", "PERFECT_FIT", "SOULS_POWER", "INSTINCT", "GOOPY", "VIGOROUS"]:
                if et in p_up:
                    enchant_type = et
                    break
        best_card = max(
            unselected,
            key=lambda c: evaluate_enchant_target_gain(c, enchant_type or "GENERAL", deck=deck, character=character),
        )
        api_post({"action": "select_card", "index": best_card["index"]})
        log(f"Selected card to enchant with {enchant_type}: {best_card.get('name')}")
        if _should_sleep:
            time.sleep(0.4)
    elif "retain" in prompt:
        best_card = max(unselected, key=lambda c: evaluate_retain_target(c, deck=deck, character=character, state=state))
        api_post({"action": "select_card", "index": best_card["index"]})
        log(f"Selected card for Retain: {best_card.get('name')}")
        if _should_sleep:
            time.sleep(0.4)
    else:
        if is_in_combat:
            if yield_for_agent:
                m_prompt_cnt = re.search(r"\b(?:choose|select)\s+(\d+)\s+cards?\b", prompt)
                effective_target_count = max(target_count, int(m_prompt_cnt.group(1))) if m_prompt_cnt else target_count
                if effective_target_count >= 2 or is_to_draw_pile:
                    return {
                        "status": "YIELD_FOR_AGENT",
                        "yield_type": "COMBAT_CARD_SELECT_DECISION",
                        "cards": unselected,
                        "target_count": effective_target_count,
                        "is_to_draw_pile": is_to_draw_pile,
                        "prompt": card_select.get("prompt", ""),
                    }
                battle_ctx = state.get("battle") or (run_history.get("last_combat_state") or {}).get("battle") or {}
                alive_en_ctx = [e for e in (battle_ctx.get("enemies") or []) if int(e.get("hp") or 0) > 0]
                _kd_lc_p = (run_history.get("last_combat_state") or {}).get("player") or {}
                _kd_p = dict(player) if isinstance(player, dict) else {}
                for _mk in ("max_energy", "status", "powers"):
                    if not _kd_p.get(_mk) and _kd_lc_p.get(_mk) is not None:
                        _kd_p[_mk] = _kd_lc_p[_mk]
                kd_adv = monster_engine.evaluate_knowledge_demon_curse_choice(
                    unselected, player=_kd_p, deck=deck, enemies=alive_en_ctx
                )
                is_discard_prompt = (
                    "discard pile" in prompt
                    or "put back" in prompt
                )
                is_from_draw_pile = (
                    not kd_adv.get("is_curse_of_knowledge")
                    and not is_discard_prompt
                    and "exhaust pile" not in prompt
                    and (
                        ("from your draw pile" in prompt)
                        or ("draw pile" in prompt and not is_to_draw_pile)
                        or ("put" in prompt and "hand" in prompt)
                        or (
                            prompt.strip(" .!").lower() in ("choose a card", "select a card", "choose 1 card", "select 1 card")
                            and not is_to_draw_pile
                        )
                    )
                )
                if screen_type == "choose" or is_from_draw_pile or kd_adv.get("is_curse_of_knowledge") or "put back" in prompt or "discover" in prompt or "create" in prompt or ("add " in prompt and "hand" in prompt and not "discard pile" in prompt):
                    payload_choice = {
                        "status": "YIELD_FOR_AGENT",
                        "yield_type": "COMBAT_GENERATED_CARD_CHOICE",
                        "cards": unselected,
                        "prompt": card_select.get("prompt", ""),
                    }
                    if is_from_draw_pile:
                        payload_choice["is_from_draw_pile"] = True
                    if kd_adv.get("is_curse_of_knowledge"):
                        payload_choice["curse_of_knowledge_advisory"] = kd_adv
                    if run_history.get("act_boss"):
                        bp = monster_engine.get_boss_prep_profile(run_history.get("act_boss") or "")
                        if bp:
                            payload_choice["act_boss_prep"] = bp
                    return payload_choice
            best_card = max(
                unselected,
                key=lambda c: combat_card_select_score(
                    c,
                    state,
                    deck=deck,
                    character=character,
                    is_to_draw_pile=is_to_draw_pile,
                    free_play=is_free_play_select,
                ),
            )
            selection_log_prefix = f"Selected card (combat{' free-play' if is_free_play_select else ''})"
        else:
            best_card = max(unselected, key=lambda c: evaluate_card(c, deck=deck, character=character))
            selection_log_prefix = "Selected card"
        res = api_post({"action": "select_card", "index": best_card["index"]})
        ok = not isinstance(res, dict) or str(res.get("status") or "").lower() in ("", "ok")
        if not is_in_combat and ok and not any(w in prompt for w in ["deck", "enchant", "upgrade"]):
            run_history["tracked_deck"].append(best_card)
        log(
            f"{selection_log_prefix}: {best_card.get('name')} -> "
            f"{(res.get('status') or 'ok') if isinstance(res, dict) else 'ok'}"
        )
        if ok and _should_sleep:
            time.sleep(0.4)
    if screen_type != "choose" and len(selected_indices) + 1 >= target_count and ok:
        api_post({"action": "confirm_selection"})
        log("Confirmed card selection")
        run_history["pending_enchant_type"] = None
        run_history["last_combat_trigger_id"] = ""
        if _should_sleep:
            time.sleep(0.8)
    elif screen_type == "choose" and ok:
        run_history["last_combat_trigger_id"] = ""


def handle_hand_select(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    api_post = api_post_fn or _default_api_post
    _should_sleep = api_post is _default_api_post
    hand_select = state.get("hand_select", {})
    cards = hand_select.get("cards", [])
    prompt = (hand_select.get("prompt") or "").lower()
    mode = (hand_select.get("mode") or "").lower()
    selected_cards = hand_select.get("selected_cards") or []
    can_confirm = hand_select.get("can_confirm", False)
    raw_min = hand_select.get("min_select")
    raw_max = hand_select.get("max_select")
    _is_any_text = ("any number" in prompt) or ("replace" in prompt)
    try:
        min_select = max(0, int(raw_min)) if raw_min is not None else (0 if _is_any_text else 1)
    except (TypeError, ValueError):
        min_select = 0 if _is_any_text else 1
    try:
        max_select = max(min_select, int(raw_max)) if raw_max is not None else (max(1, len(cards)) if _is_any_text else 1)
    except (TypeError, ValueError):
        max_select = max(1, len(cards)) if _is_any_text else 1
    is_any_number = _is_any_text or (min_select == 0 and max_select > 1)
    is_multi_select = (max_select > 1) or is_any_number

    if can_confirm and (
        mode == "upgrade_select"
        or (selected_cards and (not is_multi_select or len(selected_cards) >= max_select or not cards))
    ):
        api_post({"action": "combat_confirm_selection"})
        log("Confirmed hand selection")
        if _should_sleep:
            time.sleep(0.5)
        return

    _injected_hs = _consume_injected_popup_decision(
        state, session_cache, ("combat_hand_select", "hand_select"), ("hand_select_decision",)
    )
    if _injected_hs is not None and cards:
        if isinstance(_injected_hs, dict) and (
            str(_injected_hs.get("decision") or _injected_hs.get("action") or "").lower() in ("confirm", "combat_confirm_selection")
            or (isinstance(_injected_hs.get("indices"), list) and len(_injected_hs["indices"]) == 0)
        ):
            api_post({"action": "combat_confirm_selection"})
            log("Injected hand select confirmed (0 cards)")
            if _should_sleep:
                time.sleep(0.5)
            return
        if isinstance(_injected_hs, int):
            _hs_idxs = [_injected_hs]
        elif isinstance(_injected_hs, (list, tuple)):
            _hs_idxs = list(_injected_hs)
        elif isinstance(_injected_hs, dict):
            if isinstance(_injected_hs.get("indices"), list):
                _hs_idxs = list(_injected_hs["indices"])
            else:
                _hs_one = _injected_hs.get("card_index") if _injected_hs.get("card_index") is not None else _injected_hs.get("index")
                _hs_idxs = [_hs_one] if _hs_one is not None else []
        else:
            _hs_idxs = []
        _resolved_hs = []
        for _ri in _hs_idxs:
            _res_idx = _resolve_card_index_in_pool(cards, _ri)
            if _res_idx is not None and _res_idx not in _resolved_hs:
                _resolved_hs.append(_res_idx)
        # First slice by remaining selectable capacity, then sort descending by index
        # to ensure ActiveHolders index shifts don't disrupt multi-card selection.
        allowed_count = max(0, max_select - len(selected_cards))
        targets_to_pick = list(_resolved_hs[:allowed_count])
        targets_to_pick.sort(reverse=True)
        _hs_picked = 0
        _hs_failed = False
        for _res_idx in targets_to_pick:
            _hs_res = api_post({"action": "combat_select_card", "card_index": _res_idx})
            if isinstance(_hs_res, dict) and _hs_res.get("status") == "error":
                log(f"Injected hand select failed (idx {_res_idx}): {_hs_res.get('error')}")
                _hs_failed = True
                break
            _hs_picked += 1
        if (not _hs_failed) and (_hs_picked > 0 or min_select == 0):
            api_post({"action": "combat_confirm_selection"})
            log(f"Injected hand select confirmed ({_hs_picked} card(s))")
            if _should_sleep:
                time.sleep(0.5)
            return
        if _hs_failed:
            return

    def _is_exhaust_pile_replay_card(c):
        """Returns True ONLY for cards that auto-play themselves from the Exhaust Pile (Howl from Beyond / Bombardment), NOT Eidolon or Knife Trap."""
        if not isinstance(c, dict):
            return False
        cid_e = str(c.get("id") or "").upper().replace("CARD.", "").strip()
        if cid_e in ("HOWL_FROM_BEYOND", "BOMBARDMENT"):
            return True
        if cid_e in ("EIDOLON", "KNIFE_TRAP"):
            return False
        desc_e = str(c.get("description") or "").lower()
        return "if this is in your exhaust pile, play it" in desc_e

    if yield_for_agent and cards:
        if is_multi_select and len(cards) >= 2:
            return {
                "status": "YIELD_FOR_AGENT",
                "yield_type": "COMBAT_HAND_SELECT_DECISION",
                "cards": cards,
                "prompt": hand_select.get("prompt", ""),
                "mode": hand_select.get("mode", ""),
                "min_select": min_select,
                "max_select": max_select,
                "is_multi_select": True,
            }
        _is_exhaust_prompt = (
            ("exhaust" in prompt)
            and ("discard" not in prompt)
            and ("replace" not in prompt)
            and ("transform" not in prompt)
            and ("transform" not in mode)
        )
        if _is_exhaust_prompt and any(_is_exhaust_pile_replay_card(c) for c in cards):
            return {
                "status": "YIELD_FOR_AGENT",
                "yield_type": "COMBAT_HAND_SELECT_DECISION",
                "cards": cards,
                "prompt": hand_select.get("prompt", ""),
                "mode": hand_select.get("mode", ""),
                "min_select": min_select,
                "max_select": max_select,
                "is_multi_select": is_multi_select,
            }
        _is_simple_purge = (
            any(w in prompt for w in ["discard", "exhaust", "recycle", "transform", "replace"])
            or _is_turn_transform_prompt(prompt)
            or "transform" in mode
            or mode == "upgrade_select"
            or "upgrade" in prompt
        )
        _clean_prompt = prompt.strip(" .!").lower()
        _is_generic_copy_prompt = _clean_prompt in (
            "choose a card",
            "select a card",
            "choose a card to copy",
            "select a card to copy",
        )
        _is_high_value_choice = (not _is_simple_purge) and (
            _is_generic_copy_prompt
            or any(
                kw in prompt
                for kw in (
                    "retain",
                    "put",
                    "top",
                    "draw pile",
                    "make free",
                    "free",
                    "cost 0",
                    "0 cost",
                    "copy",
                    "duplicate",
                    "replay",
                    "play",
                )
            )
        )
        if _is_high_value_choice:
            _func_cands = [
                c for c in cards
                if not is_status_or_curse_id(c)
                and not str(c.get("id", "")).upper().startswith("STRIKE_")
                and not str(c.get("id", "")).upper().startswith("DEFEND_")
                and c.get("name", "").replace("+", "").strip() not in ("Strike", "Defend")
            ]
            if len(_func_cands) >= 2:
                return {
                    "status": "YIELD_FOR_AGENT",
                    "yield_type": "COMBAT_HAND_SELECT_DECISION",
                    "cards": cards,
                    "functional_candidates": _func_cands,
                    "prompt": hand_select.get("prompt", ""),
                    "mode": hand_select.get("mode", ""),
                    "min_select": min_select,
                    "max_select": max_select,
                    "is_multi_select": is_multi_select,
                }

    if cards:
        deck = get_current_deck(state)
        character = state.get("player", {}).get("character", run_history.get("character", ""))
        _active_hand_trig = _get_active_combat_trigger(state)
        selected_targets = None
        if mode == "upgrade_select" or "upgrade" in prompt:
            unupgraded = [c for c in cards if is_card_upgradable(c)]
            pool = unupgraded if unupgraded else cards
            target = max(pool, key=lambda c: evaluate_card_upgrade(c, deck=deck, character=character))
        elif (
            any(w in prompt for w in ["exhaust", "discard", "recycle", "transform", "replace"])
            or _is_turn_transform_prompt(prompt)
            or "transform" in mode
            or _active_hand_trig in ("GAMBLERS_BREW", "ASHWATER")
        ):
            is_discard = ("discard" in prompt) or ("replace" in prompt) or (_active_hand_trig == "GAMBLERS_BREW")

            battle = state.get("battle", {})
            player_st = state.get("player", {})
            arrows_avail = player_st.get("arrows")
            try:
                arrows_avail_int = int(arrows_avail) if arrows_avail is not None else None
            except (TypeError, ValueError):
                arrows_avail_int = None
            has_arrow_recovery = any(
                _card_dislodges_arrow(oc) or str(oc.get("id") or "").upper() == "QUIVER"
                for oc in cards
            )
            cur_energy = int(player_st.get("energy", 3) or 0)
            cur_stars = int(player_st.get("stars", 0) or 0)
            has_retain_hand = (
                get_player_status_amount(player_st, "WELL_LAID_PLANS") > 0
                or get_player_status_amount(player_st, "RETAIN_HAND") > 0
                or get_player_status_amount(player_st, "EQUILIBRIUM") > 0
            )
            has_energy_cheat_in_hand = any(
                isinstance(oc, dict)
                and get_card_energy_cost(oc, cur_energy) <= cur_energy
                and (
                    str(oc.get("id") or "").upper() in (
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
            incoming_now = 0
            for e in (battle.get("enemies") or []):
                if e.get("hp", 0) > 0:
                    for intent in e.get("intents", []):
                        itype = str(intent.get("type", ""))
                        label = str(intent.get("label", ""))
                        if ("attack" in itype.lower() or "blow" in itype.lower()) and any(ch.isdigit() for ch in label):
                            lbl_s = str(label or "").strip()
                            m_x = re.match(r"^(\d+)\s*[xX×]\s*(\d+)", lbl_s)
                            if m_x:
                                incoming_now += int(m_x.group(1)) * int(m_x.group(2))
                            else:
                                m_num = re.match(r"^(\d+)\b", lbl_s)
                                if m_num:
                                    incoming_now += int(m_num.group(1))
                                else:
                                    incoming_now += 6
            facing_damage = incoming_now > (player_st.get("block", 0) or 0)
            min_sandpit = min(
                (
                    get_enemy_status_amount(e, "SANDPIT")
                    for e in (battle.get("enemies") or [])
                    if int(e.get("hp") or 0) > 0 and get_enemy_status_amount(e, "SANDPIT") > 0
                ),
                default=0,
            )
            has_hex = (
                get_player_status_amount(player_st, "HEX") > 0
                or any(
                    int(e.get("hp") or 0) > 0 and enemy_has_status(e, "HEX")
                    for e in (battle.get("enemies") or [])
                )
            )
            exh_shiv_cnt = sum(
                1 for c_ex in (player_st.get("exhaust_pile") or []) if _is_exhaust_shiv_card(c_ex)
            )
            _shiv_pool = (
                list(deck or [])
                + list(cards or [])
                + list(player_st.get("draw_pile") or [])
                + list(player_st.get("discard_pile") or [])
            )
            has_shiv_enabler = any(
                isinstance(sc, dict)
                and (
                    _norm_card_id(sc.get("id")) in _SHIV_GENERATOR_IDS
                    or _norm_card_id(sc.get("id")) in ("INFINITE_BLADES", "SHIV")
                )
                for sc in _shiv_pool
            )

            def _is_ethereal_curse_card(c):
                if not isinstance(c, dict):
                    return False
                ctype_e = str(c.get("type") or "")
                cid_e = str(c.get("id") or "").upper()
                cdesc_e = str(c.get("description") or "").lower()
                kw_e = [str(k.get("name", "")).lower() for k in (c.get("keywords") or []) if isinstance(k, dict)]
                return (
                    (ctype_e == "Curse" or "ASCENDERS_BANE" in cid_e)
                    and (
                        "ASCENDERS_BANE" in cid_e
                        or "ethereal" in cdesc_e
                        or any("ethereal" in k for k in kw_e)
                    )
                )

            def discard_priority(c):
                ctype = c.get("type", "")
                cid = c.get("id", "").upper()
                cname = c.get("name", "")
                cdesc = (c.get("description") or "").lower()
                kw_names = [str(k.get("name", "")).lower() for k in (c.get("keywords") or []) if isinstance(k, dict)]
                is_upg = bool(c.get("is_upgraded") or cname.endswith("+"))
                enc_bonus = get_card_enchantment_bonus(c)
                replay_cnt = get_card_replay_count(c)
                replay_protect = replay_cnt * 150.0 + enc_bonus

                # Ethereal curses (e.g. Ascender's Bane, Clumsy) naturally exhaust at end of turn,
                # so prioritize them below Status cards, basic Strikes/Defends, and low-value cards
                # during exhaust, discard, and transform (while still protecting high-value cards).
                _is_ethereal_curse = _is_ethereal_curse_card(c)

                # BEGONE! / transform 保护：优先变形自残/非虚无诅咒/状态牌，其次未升级基础 Strike/Defend 和低价值牌，
                # 虚无诅咒（自动虚无消耗）优先级低于状态牌与低收益牌，严禁变形高分主力卡或附魔/Replay卡
                if "transform" in prompt or "transform" in mode:
                    if _is_ethereal_curse:
                        return 55
                    if is_status_or_curse_id(cid, ctype):
                        return -5000
                    ec = evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False) + replay_protect
                    if ec >= 70 or replay_cnt > 0:
                        return ec + 300
                    if cid.startswith("STRIKE_") or cname.replace("+", "").strip() == "Strike":
                        return (-300 if not is_upg else -180) + replay_protect
                    if cid.startswith("DEFEND_") or cname.replace("+", "").strip() == "Defend":
                        return (-240 if facing_damage else -200) + replay_protect
                    return ec

                # 0. Exhaust-pile replay cards (e.g. Howl from Beyond): ALWAYS exhaust first when exhausting!
                if (not is_discard) and _is_exhaust_pile_replay_card(c):
                    return -6000
                # 1. End-of-turn self-harm status cards (BECKON, TOXIC, BURN, DECAY, REGRET):
                # When hp <= 12, prioritize above Sly (-5000) with -5500; otherwise -4500 (just after Sly)
                if cid in ["BECKON", "TOXIC", "BURN", "DECAY", "REGRET", "INFECTION", "WITHER"] or (
                    ctype in ["Status", "Curse"] and any(w in cdesc for w in ["take ", "lose hp", "damage at the end of your turn"])
                ):
                    player_hp = state.get("player", {}).get("hp", 50)
                    return -5500 if player_hp <= 12 else -4500

                # 2. Sly / discard-triggered cards: ALWAYS discard first when discarding!
                if is_discard and _is_sly_card(c):
                    return -5000
                # 2b. Protect Frantic Escape under Sandpit so we don't discard our survival card!
                if "FRANTIC_ESCAPE" in cid and min_sandpit > 0:
                    return 10000 if min_sandpit <= 3 else 300
                # 3. Ethereal Curses (e.g. Ascender's Bane / Clumsy) naturally exhaust at end of turn:
                #    - Discard: protect at 500 so they aren't cycled back into the Discard Pile.
                #    - Exhaust: rank at 55 (strictly below Status cards, basic Strikes/Defends, and low-value cards,
                #      while still preferring to exhaust them over high-value core cards).
                #    Non-curse Ethereal Statuses (e.g. Dazed): protect from discard, gladly exhaust.
                if _is_ethereal_curse:
                    return 500 if is_discard else 55
                if "ethereal" in cdesc and ctype == "Status":
                    return 500 if is_discard else -1500
                if is_status_or_curse_id(cid, ctype):
                    return -1000
                if ctype == "Quest" or "SPOILS_MAP" in cid:
                    return -600
                # 3b. Under HEX_POWER (all cards Ethereal), discarding an unaffordable high-value non-Exhaust card
                #     saves it into the discard pile instead of letting it Ethereal-Exhaust at end of turn!
                if is_discard and has_hex and get_card_energy_cost(c, cur_energy) > cur_energy:
                    has_self_exhaust = any("exhaust" in k for k in kw_names) or bool(re.search(r"(?:^|[.\n]\s*)exhaust\b", cdesc))
                    if not has_self_exhaust:
                        is_basic_fodder = (
                            (cid.startswith("STRIKE_") or cname.replace("+", "").strip() == "Strike" or cid.startswith("DEFEND_") or cname.replace("+", "").strip() == "Defend")
                            and replay_cnt == 0
                            and enc_bonus == 0
                        )
                        if is_basic_fodder:
                            return 300
                        rescue_val = evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False) + replay_protect + (60.0 if ctype == "Power" else 0.0)
                        return -1500.0 - rescue_val
                # 3c. When discarding (no Hex, no Retain Hand, no playable energy/cost cheat in hand),
                #     a non-Retain card we CANNOT afford this turn goes to the discard pile at EOT anyway!
                #     Prefer discarding it over playable cards we can actually cast this turn.
                if is_discard and (not has_hex) and (not has_retain_hand) and (not has_energy_cheat_in_hand):
                    is_card_retain = ("retain" in cdesc) or any("retain" in k for k in kw_names)
                    c_ecost = get_card_energy_cost(c, cur_energy)
                    c_scost = get_card_star_cost(c)
                    if (not is_card_retain) and (c_ecost > cur_energy or c_scost > cur_stars):
                        unaff_q = evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False) + replay_protect
                        return -350.0 + min(120.0, max(-50.0, unaff_q * 0.25))
                # 4. Protect Replay / Enchanted starter cards so Replay Defend/Strike is NEVER discarded/exhausted as fodder!
                if cid.startswith("STRIKE_") or cname.replace("+", "").strip() == "Strike":
                    if replay_cnt > 0 or enc_bonus > 0:
                        return (80 if is_upg else 65) + replay_protect
                    return -220 if not is_upg else -140
                if cid.startswith("DEFEND_") or cname.replace("+", "").strip() == "Defend":
                    if replay_cnt > 0 or enc_bonus > 0:
                        return (95 if is_upg else 80) + replay_protect + (30 if facing_damage else 0)
                    base = -160 if not is_upg else -60
                    if facing_damage:
                        base += 40
                    return base
                ec_val = evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False) + replay_protect
                if _norm_card_id(cid) == "KNIFE_TRAP":
                    kt_cost = get_card_energy_cost(c, cur_energy)
                    if exh_shiv_cnt > 0:
                        ec_val = max(ec_val, (70.0 if is_upg else 56.0) + replay_protect) + 35.0 * min(exh_shiv_cnt, 8)
                    elif (not is_discard) and has_shiv_enabler:
                        ec_val = max(ec_val, (70.0 if is_upg else 56.0) + replay_protect) + 40.0
                    elif is_discard and has_shiv_enabler and cur_energy >= kt_cost:
                        ec_val = max(ec_val, (70.0 if is_upg else 56.0) + replay_protect) + 55.0 + (15.0 if is_upg else 0.0)
                # Keep upgraded Bash+ (3 Vulnerable, 2E) over unupgraded 1-Vulnerable AoE (e.g. Thunderclap) when exhausting
                if (not is_discard) and cid == "BASH" and is_upg:
                    ec_val += 12.0
                return ec_val

            if is_multi_select:
                def _should_multi_discard(c):
                    ctype_c = str(c.get("type") or "")
                    cid_c = str(c.get("id") or "").upper()
                    cname_c = str(c.get("name") or "")
                    cdesc_c = str(c.get("description") or "").lower()
                    is_upg_c = bool(c.get("is_upgraded") or cname_c.endswith("+"))
                    enc_b = get_card_enchantment_bonus(c)
                    rep_b = get_card_replay_count(c)
                    prio = discard_priority(c)
                    if prio < 0:
                        return True
                    if _is_ethereal_curse_card(c):
                        return False
                    if _card_shoots_arrow(c) and arrows_avail_int == 0 and not has_arrow_recovery:
                        return True
                    if "unplayable" in cdesc_c or str(c.get("cost", "")) in ("-1", "-2"):
                        return True
                    if c.get("can_play") is False:
                        return True
                    if get_card_energy_cost(c, cur_energy) > cur_energy and is_discard:
                        return True
                    if (cid_c.startswith("STRIKE_") or cname_c.replace("+", "").strip() == "Strike") and not is_upg_c and rep_b == 0 and enc_b == 0:
                        return True
                    if (cid_c.startswith("DEFEND_") or cname_c.replace("+", "").strip() == "Defend") and not is_upg_c and rep_b == 0 and enc_b == 0 and not facing_damage:
                        return True
                    if prio < 48:
                        return True
                    return False

                picked = [c for c in cards if _should_multi_discard(c)]
                picked.sort(key=discard_priority)
                if len(picked) < min_select:
                    picked_ids = {id(c) for c in picked}
                    extras = sorted((c for c in cards if id(c) not in picked_ids), key=discard_priority)
                    picked.extend(extras[: min_select - len(picked)])
                selected_targets = picked[:max(0, max_select - len(selected_cards))]
                target = None
            else:
                target = min(cards, key=discard_priority)
        elif "retain" in prompt or "put" in prompt or "top" in prompt:
            def _retain_score(c):
                if is_status_or_curse_id(c):
                    return -1000.0
                return evaluate_retain_target(c, deck=deck, character=character, state=state)

            if is_multi_select:
                valid_cands = [c for c in cards if _retain_score(c) > 0]
                valid_cands.sort(key=_retain_score, reverse=True)
                if len(valid_cands) < min_select:
                    rem_cands = sorted((c for c in cards if c not in valid_cands), key=_retain_score, reverse=True)
                    valid_cands.extend(rem_cands[: min_select - len(valid_cands)])
                allowed_count = max(0, max_select - len(selected_cards))
                selected_targets = valid_cands[:allowed_count]
                target = None
            else:
                best_c = max(cards, key=_retain_score)
                if min_select == 0 and _retain_score(best_c) <= 0:
                    target = None
                else:
                    target = best_c
        elif (
            any(w in prompt for w in ("make free", "free", "cost 0", "0 cost"))
            or _active_hand_trig == "TOUCH_OF_INSANITY"
            or bool(run_history.pop("pending_combat_free_select", False))
        ):
            def _make_free_score(c):
                if is_status_or_curse_id(c):
                    return -5000.0
                raw_cost = str(c.get("cost", "1")).strip().upper()
                try:
                    c_cost = int(raw_cost)
                except ValueError:
                    c_cost = 0
                if c_cost <= 0:
                    return -500.0 + evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False) * 0.1
                cid = str(c.get("id", "")).upper()
                cname = str(c.get("name", "")).replace("+", "").strip()
                starter_pen = -30.0 if (cid.startswith(("STRIKE_", "DEFEND_")) or cname in ("Strike", "Defend")) else 0.0
                return c_cost * 45.0 + evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False) + starter_pen

            if is_multi_select:
                ranked = sorted(cards, key=_make_free_score, reverse=True)
                allowed_count = max(0, max_select - len(selected_cards))
                selected_targets = ranked[:allowed_count]
                target = None
            else:
                target = max(cards, key=_make_free_score)
        else:
            if is_multi_select:
                ranked = sorted(cards, key=lambda c: evaluate_card(c, deck=deck, character=character), reverse=True)
                allowed_count = max(0, max_select - len(selected_cards))
                selected_targets = ranked[:allowed_count]
                target = None
            else:
                target = max(cards, key=lambda c: evaluate_card(c, deck=deck, character=character))

        if selected_targets is not None:
            # Submit multi-card selections in descending card_index order to avoid ActiveHolders index shifts
            ordered_targets = sorted(selected_targets, key=lambda c: int(c.get("index", 0)), reverse=True)
            for tc in ordered_targets:
                idx = tc.get("index", 0)
                api_post({"action": "combat_select_card", "card_index": idx})
                log(f"Hand select ({prompt or mode}): picked {tc.get('name')} (idx {idx})")
                if _should_sleep:
                    time.sleep(0.25)
        elif target is not None:
            idx = target.get("index", 0)
            api_post({"action": "combat_select_card", "card_index": idx})
            log(f"Hand select ({prompt or mode}): picked {target.get('name')} (idx {idx})")
            if _should_sleep:
                time.sleep(0.4)

    api_post({"action": "combat_confirm_selection"})
    run_history["last_combat_trigger_id"] = ""
    log("Confirmed hand selection")
    if _should_sleep:
        time.sleep(0.5)


def handle_relic_select(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    api_post = api_post_fn or _default_api_post
    _should_sleep = api_post is _default_api_post
    relic_select = state.get("relic_select", {})
    relics = relic_select.get("relics", [])
    if not relics:
        api_post({"action": "skip_relic_selection"})
        if _should_sleep:
            time.sleep(0.8)
        return
    player = state.get("player", {})
    act = run_history.get("act", 1)
    character = run_history.get("character", "")
    floor = run_history.get("floor", 1)
    inj_rel = consume_ooc_decision(state, session_cache, ("relic_select", "out_of_combat"), ("relic_decision",))
    if inj_rel is not None:
        r_act = str(inj_rel.get("action") or inj_rel.get("decision") or "").lower() if isinstance(inj_rel, dict) else str(inj_rel).lower()
        if r_act in ("skip", "skip_relic_selection"):
            api_post({"action": "skip_relic_selection"})
            alt_rels = [str(r.get("name") or r.get("id") or "Relic") for r in relics]
            append_decision_journal(f"F{floor} RelicSelect: skipped over [{', '.join(alt_rels)}]")
            return
        r_idx = inj_rel if isinstance(inj_rel, int) else (inj_rel.get("relic_index") if isinstance(inj_rel, dict) and inj_rel.get("relic_index") is not None else (inj_rel.get("index") if isinstance(inj_rel, dict) else None))
        if r_idx is not None:
            api_post({"action": "select_relic", "index": r_idx})
            chosen_rel = next((r for r in relics if r.get("index") == r_idx), None)
            chosen_name = str((chosen_rel or {}).get("name") or (chosen_rel or {}).get("id") or f"index {r_idx}").strip()
            alt_rels = [str(r.get("name") or r.get("id") or "Relic").strip() for r in relics if r.get("index") != r_idx]
            msg = f"F{floor} RelicSelect: picked {chosen_name}"
            if alt_rels:
                msg += f" over [{', '.join(alt_rels)}]"
            append_decision_journal(msg)
            return
    tent_rel = next(
        (
            r for r in relics
            if isinstance(r, dict)
            and "MINIATURE_TENT" in str(r.get("id") or r.get("name") or "").upper().replace(" ", "_")
            and "FAKE_" not in str(r.get("id") or r.get("name") or "").upper()
        ),
        None,
    )
    if tent_rel is not None:
        idx = tent_rel.get("index", 0)
        res = api_post({"action": "select_relic", "index": idx})
        log(f"Auto-selected must-take relic: {tent_rel.get('name') or 'Miniature Tent'} (idx {idx}) -> {res.get('status')}")
        if _should_sleep:
            time.sleep(0.8)
        return
    if yield_for_agent:
        return {
            "status": "YIELD_FOR_AGENT",
            "yield_type": "OUT_OF_COMBAT_DECISION",
            "screen_type": "relic_select",
            "relics": relics,
            "deck_profile": compile_deck_profile(get_current_deck(state), relics=player.get("relics"), character=character),
            "actuarial_advisory": safe_advisory(state),
        }
    wrapped_relics = [
        {"relic_name": r.get("id") or r.get("name", ""), "title": r.get("name", ""), "description": r.get("description", ""), "_orig": r}
        for r in relics
    ]
    best_wrapped = _pick_best_ancient_option(wrapped_relics, "DARV", act, character, player, state=state)
    best_relic = best_wrapped["_orig"] if best_wrapped is not None else relics[0]
    idx = best_relic.get("index", 0)
    res = api_post({"action": "select_relic", "index": idx})
    log(f"Selected Boss relic: {best_relic.get('name')} (idx {idx}) -> {res.get('status')}")
    if _should_sleep:
        time.sleep(1.0)


def handle_crystal_sphere(state, api_post_fn=None):
    api_post = api_post_fn or _default_api_post
    _should_sleep = api_post is _default_api_post
    cs = state.get("crystal_sphere", {})
    clickable = cs.get("clickable_cells", [])
    if cs.get("can_proceed") or not clickable:
        api_post({"action": "crystal_sphere_proceed"})
        log("Crystal Sphere: proceeding")
        if _should_sleep:
            time.sleep(0.8)
        return
    mid_x = cs.get("grid_width", 5) / 2.0
    mid_y = cs.get("grid_height", 5) / 2.0
    cell = min(clickable, key=lambda c: abs(c.get("x", 0) - mid_x) + abs(c.get("y", 0) - mid_y))
    api_post({"action": "crystal_sphere_click_cell", "x": cell["x"], "y": cell["y"]})
    log(f"Crystal Sphere: clicked cell ({cell['x']}, {cell['y']})")
    if _should_sleep:
        time.sleep(0.5)

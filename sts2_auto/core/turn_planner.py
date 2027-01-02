"""
COMBAT_TURN_PLAN Gate, Yield Builder, and CombatSequenceExecutor (v2.7.0).

Implements:
- `should_trigger_smart_turn_plan`: smart-mode gating for complex/dangerous turns
- `build_combat_turn_plan_yield`: structured COMBAT_TURN_PLAN yield payload
- `CombatSequenceExecutor` / `execute_turn_plan_step`: safe step-by-step turn plan
  execution with dynamic card resolution, new-info/popup/target interrupts, and
  fatal self-harm / thorns / missed-lethal guardrails.
"""

import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..config import is_status_or_curse_id

from ..cards import (
    get_card_energy_cost,
    get_card_replay_count,
    get_card_star_cost,
    is_block_card,
)
from ..state import api_post as _default_api_post, log, run_history
from . import monster_engine
from .combat_engine import (
    _card_shoots_arrow,
    _check_harvest_lock_context,
    _extract_card_enchantment,
    _is_bound_card,
    _is_finisher_card,
    _norm_card_id,
    build_combat_advisor,
    check_combat_jit_requirements,
    enemy_has_status,
    estimate_card_damage,
    extract_card_self_take_damage,
    estimate_card_block,
    get_enemy_status_amount,
    get_enemy_thorns,
    get_player_status_amount,
    get_remaining_card_play_limit,
    player_has_relic,
)
from .semantic_sieve import sieve_card_text
from .session_cache import SessionCache


def _is_card_playable(card: Dict[str, Any]) -> bool:
    if not isinstance(card, dict):
        return False
    if "can_play" in card:
        return bool(card["can_play"])
    if "unplayable" in str(card.get("description") or "").lower():
        return False
    return str(card.get("cost", "")) not in ("-1", "-2")


def _has_playable_card_in_hand(hand: List[Dict[str, Any]], player: Dict[str, Any]) -> bool:
    cur_e = int(player.get("energy") or 0)
    cur_s = int(player.get("stars") or 0)
    for card in (hand or []):
        if not isinstance(card, dict):
            continue
        if "can_play" in card:
            if bool(card["can_play"]):
                return True
        elif _is_card_playable(card):
            if get_card_energy_cost(card, cur_e) <= cur_e and get_card_star_cost(card) <= cur_s:
                return True
    return False


def _is_potion_usable(pot: Dict[str, Any]) -> bool:
    if not isinstance(pot, dict) or not (pot.get("id") or pot.get("name")):
        return False
    if "can_use_in_combat" in pot:
        return bool(pot["can_use_in_combat"])
    if "can_use" in pot:
        return bool(pot["can_use"])
    return True


def _is_enemy_asleep(enemy: Dict[str, Any]) -> bool:
    return (
        monster_engine.get_beetle_slumber(enemy) > 0
        or monster_engine.get_enemy_asleep_amount(enemy) > 0
    )

def _card_has_exhaust(card: Dict[str, Any]) -> bool:
    if "exhaust" in str(card.get("description") or "").lower():
        return True
    for kw in (card.get("keywords") or []):
        kw_s = str(kw.get("name") or kw.get("id") or "" if isinstance(kw, dict) else kw).lower()
        if "exhaust" in kw_s:
            return True
    return False


def _has_usable_combat_potion(player: Dict[str, Any]) -> bool:
    for p in (player.get("potions") or []):
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or p.get("name") or "").strip().lower()
        if not pid or pid in ("empty", "none", "potion_slot"):
            continue
        if p.get("can_use_in_combat") is False:
            continue
        return True
    return False


def _extract_target_id(enemy_obj: Any) -> Optional[str]:
    if not isinstance(enemy_obj, dict):
        return str(enemy_obj) if enemy_obj is not None else None
    if enemy_obj.get("combat_id") is not None:
        return str(enemy_obj["combat_id"])
    if enemy_obj.get("entity_id") is not None:
        return str(enemy_obj["entity_id"])
    if enemy_obj.get("id") is not None:
        return str(enemy_obj["id"])
    return None


def _resolve_alive_enemy_target(
    req_tid_str: str,
    alive_enemies: List[Dict[str, Any]],
    target_alias_map: Optional[Dict[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    if target_alias_map and req_tid_str in target_alias_map:
        mapped_cid = str(target_alias_map[req_tid_str]).strip()
        return next(
            (
                e for e in alive_enemies
                if e.get("combat_id") is not None and str(e["combat_id"]).strip() == mapped_cid
            ),
            None,
        )
    return next(
        (
            e for e in alive_enemies
            if (e.get("combat_id") is not None and str(e["combat_id"]).strip() == req_tid_str)
            or (e.get("entity_id") is not None and str(e["entity_id"]).strip() == req_tid_str)
            or (e.get("id") is not None and str(e["id"]).strip() == req_tid_str)
        ),
        None,
    )


def _card_sig(card: Dict[str, Any]) -> str:
    cid = _norm_card_id(card.get("id"))
    upg = 1 if bool(card.get("is_upgraded", False)) else 0
    enc = _extract_card_enchantment(card)
    return f"{cid}|{upg}|{enc}"


def _hand_sig_counts(hand: List[Dict[str, Any]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for c in hand or []:
        sig = _card_sig(c)
        counts[sig] = counts.get(sig, 0) + 1
    return counts


def _get_draw_pile_len(player: Dict[str, Any]) -> Optional[int]:
    if "draw_pile" in player and player.get("draw_pile") is not None:
        return len(player.get("draw_pile") or [])
    if "draw_pile_count" in player and player.get("draw_pile_count") is not None:
        try:
            return int(player["draw_pile_count"])
        except Exception:
            return None
    return None


def _get_discard_pile_len(player: Dict[str, Any]) -> Optional[int]:
    if "discard_pile" in player and player.get("discard_pile") is not None:
        return len(player.get("discard_pile") or [])
    if "discard_pile_count" in player and player.get("discard_pile_count") is not None:
        try:
            return int(player["discard_pile_count"])
        except Exception:
            return None
    return None


def should_trigger_smart_turn_plan(
    state: Dict[str, Any],
    advisor: Dict[str, Any],
    session_cache: Optional[SessionCache] = None,
) -> Tuple[bool, List[str]]:
    """
    Smart-mode turn gating for COMBAT_TURN_PLAN.
    Returns `(should_yield, trigger_reasons)` without making any network calls.
    """
    reasons: List[str] = []
    stype = str(state.get("state_type") or "monster").lower()
    battle = state.get("battle") or {}
    player = state.get("player") or {}
    hand = list(player.get("hand") if player.get("hand") is not None else (battle.get("hand") or []))
    alive_enemies = [
        e for e in (battle.get("enemies") or [])
        if int(e.get("hp") or 0) > 0 and not e.get("is_dead")
    ]

    if stype in ("elite", "boss"):
        reasons.append("elite_or_boss_combat")

    if int(advisor.get("est_unblocked") or 0) > int(advisor.get("acceptable_chip") or 0):
        reasons.append("predicted_hp_loss")

    hp = int(player.get("hp") or 0)
    max_hp = max(1, int(player.get("max_hp") or 75))
    if (hp / max_hp) <= 0.40:
        reasons.append("low_hp_danger")

    for c in hand:
        if not _is_card_playable(c):
            continue
        sv = sieve_card_text(c, in_combat=True)
        if not sv.get("is_pure_atomic"):
            if "complex_residual_card" not in reasons:
                reasons.append("complex_residual_card")
        if str(c.get("type") or "").strip().lower() == "skill" and _card_has_exhaust(c):
            if "tactical_exhaust_skill" not in reasons:
                reasons.append("tactical_exhaust_skill")

    has_counter = False
    for e in alive_enemies:
        eid_u = str(e.get("entity_id") or e.get("id") or "").upper()
        ename_u = str(e.get("name") or "").upper()
        if (
            get_enemy_thorns(e) > 0
            or _is_enemy_asleep(e)
            or monster_engine.does_enemy_split_on_death(e)
            or monster_engine.does_enemy_respawn_on_death(e)
            or "DECIMILLIPEDE" in eid_u
            or "DECIMILLIPEDE" in ename_u
            or enemy_has_status(e, "REATTACH")
            or enemy_has_status(e, "LIFE_LINK")
            or enemy_has_status(e, "GALVANIC")
        ):
            has_counter = True
            break

    if not has_counter and alive_enemies:
        jit_check = check_combat_jit_requirements(state, session_cache=session_cache)
        if jit_check and jit_check.get("unknown_enemy_statuses"):
            has_counter = True

    if has_counter:
        reasons.append("enemy_counter_mechanic")

    if not advisor.get("has_guaranteed_lethal") and (hp / max_hp) <= 0.65 and alive_enemies:
        next_max_sum = 0
        for e in alive_enemies:
            fc = monster_engine.summarize_enemy_next_turn_forecast(e)
            if fc:
                next_max_sum += int(fc.get("max_damage") or 0)
        if next_max_sum >= hp and next_max_sum > 0:
            reasons.append("next_turn_lethal_threat")

    return (bool(reasons), reasons)


def _slim_status_list(raw_statuses: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for st in (raw_statuses or []):
        if not isinstance(st, dict):
            continue
        item: Dict[str, Any] = {}
        for k in ("id", "name", "amount", "type", "description"):
            if st.get(k) is not None and st.get(k) != "":
                item[k] = st[k]
        if item:
            out.append(item)
    return out


def _slim_potion_list(raw_potions: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for p in (raw_potions or []):
        if not isinstance(p, dict):
            continue
        item: Dict[str, Any] = {}
        for k in ("slot", "id", "name", "description", "can_use_in_combat", "target_type"):
            if k in p and p[k] is not None and p[k] != "":
                item[k] = p[k]
        if item:
            out.append(item)
    return out


def _slim_intent_list(raw_intents: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for intent in (raw_intents or []):
        if not isinstance(intent, dict):
            continue
        item: Dict[str, Any] = {}
        for k in ("type", "label", "title", "description"):
            if intent.get(k) is not None and intent.get(k) != "":
                item[k] = intent[k]
        if item:
            out.append(item)
    return out


def build_combat_turn_plan_yield(
    state: Dict[str, Any],
    advisor: Dict[str, Any],
    combat_mode: str = "smart",
    trigger_reasons: Optional[List[str]] = None,
    interrupt_reason: Optional[str] = None,
    guardrail_warning: Optional[str] = None,
) -> Dict[str, Any]:
    """Builds the standardized `YIELD_FOR_AGENT / COMBAT_TURN_PLAN` payload."""
    stype = str(state.get("state_type") or "monster").lower()
    battle = state.get("battle") or {}
    player = state.get("player") or {}
    hand = list(player.get("hand") if player.get("hand") is not None else (battle.get("hand") or []))
    alive_enemies = [
        e for e in (battle.get("enemies") or [])
        if int(e.get("hp") or 0) > 0 and not e.get("is_dead")
    ]
    round_num = int(battle.get("round") or 1)

    draw_pile = list(player.get("draw_pile") or [])
    discard_pile = list(player.get("discard_pile") or [])
    exhaust_pile = list(player.get("exhaust_pile") or [])

    osty_info: Any = None
    for p in (player.get("pets") or []):
        if "osty" in str(p.get("name") or p.get("id") or "").lower() or p.get("alive"):
            osty_info = {
                "name": p.get("name", "Osty"),
                "alive": bool(p.get("alive")),
                "hp": int(p.get("hp") or 0),
                "block": int(p.get("block") or 0),
            }
            break
    if osty_info is None and player.get("osty_hp") is not None:
        ohp = int(player.get("osty_hp") or 0)
        osty_info = {"name": "Osty", "alive": ohp > 0, "hp": ohp, "block": 0}

    payload: Dict[str, Any] = {
        "status": "YIELD_FOR_AGENT",
        "yield_type": "COMBAT_TURN_PLAN",
        "screen_type": stype,
        "round": round_num,
        "combat_mode": str(combat_mode or "smart"),
        "trigger_reasons": list(trigger_reasons or []),
        "player": {
            "hp": int(player.get("hp") or 0),
            "max_hp": int(player.get("max_hp") or 0),
            "block": int(player.get("block") or 0),
            "effective_block": int(advisor.get("effective_block") or 0),
            "energy": int(player.get("energy") or 0),
            "stars": int(player.get("stars") or 0),
            "orbs": list(player.get("orbs") or []),
            "osty": osty_info,
            "arrows": int(player.get("arrows") or 0),
            "total_arrows": int(player.get("total_arrows") or 0),
            "melodies_this_turn": int(player.get("melodies_this_turn") or 0),
            "melodies_played_this_turn": list(player.get("melodies_played_this_turn") or []),
            "facing": str(player.get("facing") or player.get("direction") or (state.get("player") or {}).get("facing") or "right"),
            "statuses": _slim_status_list(player.get("status") or player.get("statuses") or player.get("powers")),
            "relics": [
                (r.get("id") or r.get("name")) if isinstance(r, dict) else r
                for r in (player.get("relics") or [])
            ],
            "potions": _slim_potion_list(player.get("potions")),
        },
        "enemies": [
            {
                "id": _extract_target_id(e) or e.get("name", "Enemy"),
                "combat_id": str(e["combat_id"]) if e.get("combat_id") is not None else None,
                "entity_id": e.get("entity_id") or e.get("id"),
                "name": e.get("name", "Enemy"),
                "hp": int(e.get("hp") or 0),
                "max_hp": int(e.get("max_hp") or 0),
                "block": int(e.get("block") or 0),
                "intents": _slim_intent_list(e.get("intents")),
                "statuses": _slim_status_list(e.get("status") or e.get("statuses") or e.get("powers")),
                "thorns": get_enemy_thorns(e),
                **({"next_turn_forecast": fc} if (fc := monster_engine.summarize_enemy_next_turn_forecast(e)) is not None else {}),
            }
            for e in alive_enemies
        ],
        "hand": [
            {
                "index": c.get("index"),
                "card_id": _norm_card_id(c.get("id")),
                "name": c.get("name", ""),
                "type": c.get("type", ""),
                "cost": c.get("cost"),
                "star_cost": get_card_star_cost(c),
                "can_play": _is_card_playable(c),
                "upgraded": bool(c.get("is_upgraded", False)),
                "enchantment": _extract_card_enchantment(c) or None,
                "target_type": c.get("target_type"),
                "description": c.get("description", ""),
            }
            for c in hand
        ],
        "pile_summary": {
            "draw_pile": [c.get("name") or _norm_card_id(c.get("id")) for c in draw_pile],
            "draw_count": len(draw_pile) if "draw_pile" in player else int(player.get("draw_pile_count") or 0),
            "discard_pile": [c.get("name") or _norm_card_id(c.get("id")) for c in discard_pile],
            "discard_count": len(discard_pile) if "discard_pile" in player else int(player.get("discard_pile_count") or 0),
            "exhaust_pile": [c.get("name") or _norm_card_id(c.get("id")) for c in exhaust_pile],
            "exhaust_count": len(exhaust_pile) if "exhaust_pile" in player else int(player.get("exhaust_pile_count") or 0),
        },
        "combat_advisor": advisor,
    }
    if interrupt_reason:
        payload["interrupt_reason"] = str(interrupt_reason)
    if guardrail_warning:
        payload["guardrail_warning"] = str(guardrail_warning)
    return payload


class CombatSequenceExecutor:
    """
    Executes a queued COMBAT_TURN_PLAN one API action per step with strict
    dynamic resolution, new-info/popup/target interrupts, and lethal/thorns guardrails.
    """

    def _clear_and_yield(
        self,
        state: Dict[str, Any],
        session_cache: Optional[SessionCache],
        combat_mode: str,
        interrupt_reason: Optional[str] = None,
        guardrail_warning: Optional[str] = None,
        trigger_reasons: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        if session_cache is not None and hasattr(session_cache, "consume_combat_decision"):
            session_cache.consume_combat_decision("combat_turn_plan", "active")
        advisor = build_combat_advisor(state, session_cache=session_cache)
        reasons = list(trigger_reasons or [])
        if not reasons:
            if interrupt_reason:
                reasons.append(str(interrupt_reason))
            elif guardrail_warning:
                reasons.append("GUARDRAIL_INTERCEPT")
        return build_combat_turn_plan_yield(
            state,
            advisor,
            combat_mode=combat_mode,
            trigger_reasons=reasons,
            interrupt_reason=interrupt_reason,
            guardrail_warning=guardrail_warning,
        )

    def _compute_card_hits(
        self,
        card: Dict[str, Any],
        energy: int,
        player: Dict[str, Any],
        attacks_played_this_turn: int = 0,
    ) -> int:
        cid = _norm_card_id(card.get("id"))
        desc_low = str(card.get("description") or "").lower()
        is_upg = bool(card.get("is_upgraded", False))
        m_dyn_hits = re.search(r"\(hits\s+(\d+)\s+times?\)", desc_low)
        if "BLADE_DANCE" in cid:
            return 4 if is_upg else 3
        if "CLOAK_AND_DAGGER" in cid:
            return 2 if is_upg else 1
        if cid in ("HIDDEN_DAGGERS", "SHIV"):
            return 1
        if "FIEND_FIRE" in cid or "exhaust your hand" in desc_low:
            cur_hand = list(player.get("hand") or [])
            return max(1, len(cur_hand) - 1)
        if cid == "BARRAGE":
            return max(1, len(player.get("orbs") or []))
        if _is_finisher_card(cid, desc_low):
            dyn_h = int(m_dyn_hits.group(1)) if m_dyn_hits else 0
            return max(1, max(dyn_h, int(attacks_played_this_turn or 0)))
        if m_dyn_hits:
            return max(1, int(m_dyn_hits.group(1)))
        if "twice" in desc_low and "evoke" not in desc_low and "lightning" not in desc_low:
            return 2
        if "thrice" in desc_low or "three times" in desc_low:
            return 3
        if str(card.get("cost", "")).upper() == "X" and "x times" in desc_low and "evoke" not in desc_low:
            x_val = energy + (2 if player_has_relic(player, "CHEMICAL_X") else 0)
            return max(0, x_val)
        desc_for_hits = re.sub(r"aim\s+affects\s+this\s+card\s+\d+\s+times?", "", desc_low)
        m_times = re.search(r"(\d+)\s+times", desc_for_hits)
        if m_times and "evoke" not in desc_low:
            return max(1, int(m_times.group(1)))
        return 1

    def execute_step(
        self,
        state: Dict[str, Any],
        api_post_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        session_cache: Optional[SessionCache] = None,
        combat_mode: str = "smart",
    ) -> Optional[Dict[str, Any]]:
        api_post = api_post_fn or _default_api_post
        _should_sleep = api_post is _default_api_post

        battle = state.get("battle") or {}
        if not battle.get("is_play_phase", False) or battle.get("in_card_play", False):
            if _should_sleep:
                time.sleep(0.25 if battle.get("in_card_play") else 0.3)
            return {"kind": "STEP"}

        enemies = battle.get("enemies") or []
        alive_enemies = [
            e for e in enemies if int(e.get("hp") or 0) > 0 and not e.get("is_dead")
        ]
        has_pending_revive = bool(battle.get("has_pending_revive") or battle.get("reviving_enemies"))
        empty_polls = int(run_history.get("_empty_enemies_play_polls", 0) or 0)
        if not alive_enemies and not has_pending_revive and empty_polls < 4:
            if _should_sleep:
                time.sleep(0.3)
            return {"kind": "STEP"}

        # 1. Popup interrupt check upon returning from hand_select / card_select / in-combat card_reward
        player = state.get("player") or {}
        hand = list(player.get("hand") if player.get("hand") is not None else (battle.get("hand") or []))
        if session_cache is not None and hasattr(session_cache, "consume_combat_decision"):
            popup_int = session_cache.consume_combat_decision("combat_turn_plan_meta", "popup_interrupt")
            if popup_int:
                if (
                    combat_mode != "full_ai"
                    and int(player.get("energy") or 0) <= 0
                    and not _has_playable_card_in_hand(hand, player)
                    and not _has_usable_combat_potion(player)
                ):
                    session_cache.consume_combat_decision("combat_turn_plan", "active")
                    res = api_post({"action": "end_turn"})
                    log(f"[TurnPlan] Post-popup 0E with no playable cards -> Ending turn -> {res.get('status')}")
                    if _should_sleep:
                        time.sleep(0.8)
                    return {"kind": "STEP"}
                return self._clear_and_yield(
                    state,
                    session_cache,
                    combat_mode,
                    interrupt_reason=str(popup_int),
                )

        queue_obj = (
            session_cache.get_combat_decision("combat_turn_plan", "active")
            if session_cache is not None and hasattr(session_cache, "get_combat_decision")
            else None
        )
        if not isinstance(queue_obj, dict):
            return None

        round_num = int(battle.get("round") or 1)
        enc_sig = "|".join(
            f"{e.get('entity_id', e.get('name', ''))}:{int(e.get('max_hp') or 0)}"
            for e in enemies
        )
        cur_act = int((state.get("run") or {}).get("act") or run_history.get("act") or 1)
        cur_floor = int((state.get("run") or {}).get("floor") or run_history.get("floor") or 1)

        # 2. Pre-step snapshot validation
        snap = queue_obj.get("expected_snapshot")
        if snap is None:
            q_round = queue_obj.get("round")
            if q_round is not None and int(q_round) != round_num:
                session_cache.consume_combat_decision("combat_turn_plan", "active")
                return None
        else:
            if snap.get("round") != round_num or snap.get("act") != cur_act or snap.get("floor") != cur_floor:
                session_cache.consume_combat_decision("combat_turn_plan", "active")
                return None

            cur_alive_ids = {str(_extract_target_id(e)) for e in alive_enemies if _extract_target_id(e) is not None}
            prev_alive_ids = {str(eid) for eid in (snap.get("alive_enemy_ids") or [])}
            if cur_alive_ids - prev_alive_ids:
                return self._clear_and_yield(
                    state,
                    session_cache,
                    combat_mode,
                    interrupt_reason="TARGET_SPLIT_OR_SPAWNED",
                )

            if snap.get("enc_sig") != enc_sig:
                if not (cur_alive_ids and cur_alive_ids <= prev_alive_ids):
                    session_cache.consume_combat_decision("combat_turn_plan", "active")
                    return None

            cur_draw_len = _get_draw_pile_len(player)
            draw_pile_prev = snap.get("draw_pile_len")
            draw_changed = (
                draw_pile_prev is not None
                and cur_draw_len is not None
                and cur_draw_len < draw_pile_prev
            )
            cur_counts = _hand_sig_counts(hand)
            exp_counts = snap.get("expected_hand_counts") or {}
            allow_shiv = int(snap.get("allow_shiv_add") or 0)
            allow_whistling = int(snap.get("allow_whistling_add") or 0)
            allow_debris = int(snap.get("allow_debris_add") or 0)
            allow_forge_sb = int(snap.get("allow_forge_sb_add") or 0)
            unexpected_card = False
            for sig, cnt in cur_counts.items():
                exp_cnt = int(exp_counts.get(sig, 0))
                if cnt > exp_cnt:
                    diff = cnt - exp_cnt
                    if sig.startswith("SHIV|") and allow_shiv > 0 and not draw_changed and diff <= allow_shiv:
                        allow_shiv -= diff
                        continue
                    if sig.startswith("WHISTLING_ARROWS|") and allow_whistling > 0 and not draw_changed and diff <= allow_whistling:
                        allow_whistling -= diff
                        continue
                    if sig.startswith("DEBRIS|") and allow_debris > 0 and not draw_changed and diff <= allow_debris:
                        allow_debris -= diff
                        continue
                    if sig.startswith("SOVEREIGN_BLADE|") and allow_forge_sb > 0 and not draw_changed and diff <= allow_forge_sb:
                        allow_forge_sb -= diff
                        continue
                    unexpected_card = True
                    break
            if bool(snap.get("step_triggers_new_info")) or draw_changed or unexpected_card:
                steps_peek = list(queue_obj.get("steps") or [])
                no_playable_left = (
                    int(player.get("energy") or 0) <= 0
                    and not _has_playable_card_in_hand(hand, player)
                    and (
                        not steps_peek
                        or all(
                            isinstance(s, dict) and str(s.get("action") or "").strip().lower() == "end_turn"
                            for s in steps_peek
                        )
                    )
                )
                if not no_playable_left:
                    return self._clear_and_yield(
                        state,
                        session_cache,
                        combat_mode,
                        interrupt_reason="NEW_CARD_INFO",
                    )

        steps = list(queue_obj.get("steps") or [])
        if not steps:
            if (
                combat_mode != "full_ai"
                and int(player.get("energy") or 0) <= 0
                and not _has_playable_card_in_hand(hand, player)
                and not _has_usable_combat_potion(player)
            ):
                session_cache.consume_combat_decision("combat_turn_plan", "active")
                res = api_post({"action": "end_turn"})
                log(f"[TurnPlan] Plan completed at 0E with no playable cards -> Ending turn -> {res.get('status')}")
                if _should_sleep:
                    time.sleep(0.8)
                return {"kind": "STEP"}
            return self._clear_and_yield(
                state,
                session_cache,
                combat_mode,
                interrupt_reason="PLAN_COMPLETED_AWAITING_NEXT_ACTION",
            )

        step = dict(steps[0]) if isinstance(steps[0], dict) else {}
        remaining_steps = steps[1:]
        act = str(step.get("action") or "").strip().lower()
        prev_atks = int((snap or {}).get("attacks_played_this_turn") or 0)
        source = str(queue_obj.get("source") or "agent")
        target_alias_map: Dict[str, str] = dict((snap or {}).get("entity_to_combat_id") or {})
        if snap is None:
            raw_id_counts: Dict[str, int] = {}
            for e in alive_enemies:
                if e.get("id") is not None:
                    rid_s = str(e["id"]).strip()
                    raw_id_counts[rid_s] = raw_id_counts.get(rid_s, 0) + 1
            for e in alive_enemies:
                if e.get("combat_id") is None:
                    continue
                cid_s = str(e["combat_id"]).strip()
                if e.get("entity_id") is not None:
                    target_alias_map[str(e["entity_id"]).strip()] = cid_s
                if e.get("id") is not None:
                    rid_s = str(e["id"]).strip()
                    if raw_id_counts.get(rid_s, 0) == 1:
                        target_alias_map[rid_s] = cid_s

        # 3A. Potion execution
        if act == "use_potion":
            potions = list(player.get("potions") or [])
            req_slot = step.get("slot")
            chosen_pot = None
            if req_slot is not None:
                req_slot_str = str(req_slot).strip()
                for p in potions:
                    if isinstance(p, dict) and _is_potion_usable(p):
                        p_slot = p.get("slot")
                        if p_slot is not None and str(p_slot).strip() == req_slot_str:
                            chosen_pot = p
                            break
                if chosen_pot is None:
                    try:
                        s_idx = int(req_slot)
                        if 0 <= s_idx < len(potions) and _is_potion_usable(potions[s_idx]) and potions[s_idx].get("slot") is None:
                            chosen_pot = potions[s_idx]
                    except Exception:
                        chosen_pot = None

            if chosen_pot is None:
                return self._clear_and_yield(
                    state,
                    session_cache,
                    combat_mode,
                    interrupt_reason="ACTION_OR_RESOURCE_MISMATCH",
                )

            pot_id_u = str(chosen_pot.get("id") or chosen_pot.get("potion_id") or "").upper()
            pot_name_l = str(chosen_pot.get("name") or "").lower()
            if "FOUL_POTION" in pot_id_u or "foul potion" in pot_name_l:
                if int(player.get("hp") or 0) <= 12:
                    return self._clear_and_yield(
                        state,
                        session_cache,
                        combat_mode,
                        interrupt_reason="FATAL_SELF_HARM",
                    )

            req_tid = step.get("target_id") if step.get("target_id") is not None else step.get("target")
            pot_ttype = str(chosen_pot.get("target_type") or "").strip().lower()
            is_non_enemy_potion = pot_ttype in ("anyplayer", "self", "none", "allplayers", "allenemies")
            req_is_self_placeholder = (
                isinstance(req_tid, str)
                and req_tid.strip().lower() in ("anyplayer", "self", "player", "allplayers", "allenemies", "none", "")
            )
            needs_target = (pot_ttype == "anyenemy") or (
                bool(chosen_pot.get("requires_target")) and not is_non_enemy_potion
            )
            bound_tid = None
            if is_non_enemy_potion or (req_is_self_placeholder and not needs_target):
                bound_tid = None
            elif req_tid is not None:
                req_tid_str = str(req_tid).strip()
                t_en = _resolve_alive_enemy_target(req_tid_str, alive_enemies, target_alias_map)
                if t_en is None:
                    return self._clear_and_yield(
                        state,
                        session_cache,
                        combat_mode,
                        interrupt_reason="TARGET_ALREADY_DEAD",
                    )
                bound_tid = _extract_target_id(t_en)
            elif needs_target:
                if len(alive_enemies) == 1:
                    bound_tid = _extract_target_id(alive_enemies[0])
                else:
                    return self._clear_and_yield(
                        state,
                        session_cache,
                        combat_mode,
                        interrupt_reason="AMBIGUOUS_TARGET",
                    )

            pdesc_low = str(chosen_pot.get("description") or "").lower()
            pot_new_info = any(k in pdesc_low for k in ("draw", "add", "choose", "return", "discover", "random", "cards"))
            next_snap = {
                "act": cur_act,
                "floor": cur_floor,
                "round": round_num,
                "enc_sig": enc_sig,
                "alive_enemy_ids": sorted(str(_extract_target_id(e)) for e in alive_enemies if _extract_target_id(e) is not None),
                "draw_pile_len": _get_draw_pile_len(player),
                "expected_hand_counts": _hand_sig_counts(hand),
                "allow_shiv_add": 0,
                "step_triggers_new_info": pot_new_info,
                "attacks_played_this_turn": prev_atks,
                "entity_to_combat_id": target_alias_map,
            }

            post_payload: Dict[str, Any] = {"action": "use_potion", "slot": chosen_pot.get("slot", req_slot)}
            if bound_tid is not None:
                post_payload["target"] = str(bound_tid)
            res = api_post(post_payload)
            if not isinstance(res, dict) or res.get("status") != "ok":
                return self._clear_and_yield(
                    state,
                    session_cache,
                    combat_mode,
                    interrupt_reason="ACTION_REJECTED",
                )
            pot_id_up = str(chosen_pot.get("id") or "").upper().replace("POTION.", "").strip()
            run_history["last_combat_trigger_id"] = pot_id_up
            run_history["last_combat_trigger_round"] = int((battle or {}).get("round") or 0)
            if (
                pot_id_up in ("ATTACK_POTION", "SKILL_POTION", "POWER_POTION", "COLORLESS_POTION", "LIQUID_MEMORIES", "TOUCH_OF_INSANITY")
                or "LIQUID_MEMORIES" in pot_id_up
                or "free to play" in pdesc_low
                or "costs 0" in pdesc_low
                or "cost 0" in pdesc_low
            ):
                run_history["pending_combat_free_select"] = True
            if step.get("target_card_id") or step.get("target_card_ids") or (step.get("target_card_index") is not None):
                if session_cache is not None and hasattr(session_cache, "set_combat_decision"):
                    cs_bind = {}
                    if step.get("target_card_id"):
                        cs_bind["target_card_id"] = step["target_card_id"]
                    if step.get("target_card_ids"):
                        cs_bind["target_card_ids"] = step["target_card_ids"]
                    if step.get("target_card_index") is not None:
                        cs_bind["index"] = step["target_card_index"]
                    session_cache.set_combat_decision("combat_card_select", "active", cs_bind)

            csnap = run_history.get("combat_entry_snapshot")
            if isinstance(csnap, dict):
                csnap["used_potion"] = True
                used_pname = str(chosen_pot.get("name") or chosen_pot.get("id") or "").strip()
                hpots = list(csnap.get("held_potions") or [])
                if used_pname and used_pname in hpots:
                    hpots.remove(used_pname)
                csnap["held_potions"] = hpots

            log(f"[TurnPlan] Used potion slot {post_payload['slot']} -> ok")
            session_cache.set_combat_decision(
                "combat_turn_plan",
                "active",
                {
                    "steps": remaining_steps,
                    "source": source,
                    "round": round_num,
                    "expected_snapshot": next_snap,
                },
            )
            if _should_sleep:
                time.sleep(0.5)
            run_history["_turn_plan_acted_round"] = round_num
            return {"kind": "STEP"}

        # 3B. Dynamic Card Resolution & Play
        if act == "play_card":
            rem_plays, _ = get_remaining_card_play_limit(player, hand=hand, battle=battle)
            if rem_plays is not None and rem_plays <= 0:
                return self._clear_and_yield(
                    state,
                    session_cache,
                    combat_mode,
                    interrupt_reason="ACTION_OR_RESOURCE_MISMATCH",
                )
            playable = [c for c in hand if _is_card_playable(c)]
            req_cid = _norm_card_id(step.get("card_id") or step.get("id"))
            req_name = str(step.get("name") or "").replace("+", "").strip().lower()

            if req_cid:
                matches = [c for c in playable if _norm_card_id(c.get("id")) == req_cid]
            elif req_name:
                matches = [
                    c for c in playable
                    if str(c.get("name") or "").replace("+", "").strip().lower() == req_name
                ]
            else:
                matches = []

            if "enchantment" in step and step["enchantment"] is not None:
                req_enc = str(step["enchantment"]).upper().replace("ENCHANTMENT.", "").strip()
                matches = [c for c in matches if _extract_card_enchantment(c) == req_enc]

            pre_upg_matches = list(matches)
            if "upgraded" in step and step["upgraded"] is not None:
                req_upg = bool(step["upgraded"])
                matches = [c for c in matches if bool(c.get("is_upgraded", False)) == req_upg]
            elif "is_upgraded" in step and step["is_upgraded"] is not None:
                req_upg = bool(step["is_upgraded"])
                matches = [c for c in matches if bool(c.get("is_upgraded", False)) == req_upg]
            else:
                req_upg = None

            if (not matches) and (req_upg is False) and pre_upg_matches and (
                player_has_relic(player, "RAZOR_TOOTH") or bool((snap or {}).get("upgraded_all_hand"))
            ):
                matches = pre_upg_matches

            req_idx = step.get("hand_index")
            if req_idx is None:
                req_idx = step.get("card_index")
            if req_idx is None:
                req_idx = step.get("index")
            if req_idx is not None:
                try:
                    req_idx_int = int(req_idx)
                    matches = [c for c in matches if c.get("index") is not None and int(c.get("index")) == req_idx_int]
                except (TypeError, ValueError):
                    matches = []

            if "bound" in step and step["bound"] is not None:
                req_bound = bool(step["bound"])
                matches = [c for c in matches if _is_bound_card(c) == req_bound]

            if not matches:
                return self._clear_and_yield(
                    state,
                    session_cache,
                    combat_mode,
                    interrupt_reason="ACTION_OR_RESOURCE_MISMATCH",
                )

            energy = int(player.get("energy") or 0)
            stars = int(player.get("stars") or 0)
            req_cost = step.get("current_cost")

            def _is_dynamic_cost_reduction_card(c: Dict[str, Any]) -> bool:
                cid_u = _norm_card_id(c.get("id"))
                if cid_u in ("PINPOINT", "CODA", "CHO_LIMBS", "FLATTEN"):
                    return True
                dl = str(c.get("description") or "").lower()
                return ("costs " in dl and "less" in dl)

            def _matches_expected_cost(c: Dict[str, Any]) -> bool:
                if req_cost is None:
                    return True
                c_raw = str(c.get("cost", "")).strip().upper()
                req_cost_str = str(req_cost).strip().upper()
                if req_cost_str == "X":
                    return c_raw == "X"
                if req_cost_str.isdigit():
                    c_e = get_card_energy_cost(c, energy)
                    if _is_dynamic_cost_reduction_card(c):
                        return c_e <= int(req_cost_str)
                    return c_e == int(req_cost_str)
                return True

            cost_matching_cards = [c for c in matches if _matches_expected_cost(c)]
            if req_cost is not None and not cost_matching_cards:
                return self._clear_and_yield(
                    state,
                    session_cache,
                    combat_mode,
                    interrupt_reason="ACTION_OR_RESOURCE_MISMATCH",
                )
            if cost_matching_cards:
                matches = cost_matching_cards

            def _rank_match(c: Dict[str, Any]) -> Tuple[int, int, int]:
                c_e = get_card_energy_cost(c, energy)
                return (c_e, 1 if _is_bound_card(c) else 0, int(c.get("index") or 0))

            matches.sort(key=_rank_match)
            resolved_card = matches[0]

            c_cost = get_card_energy_cost(resolved_card, energy)
            is_x_star = (
                str(resolved_card.get("star_cost", "")).strip().upper() == "X"
                or str(resolved_card.get("id", "")).upper().replace("CARD.", "") == "STARDUST"
            )
            s_cost = max(1, stars) if is_x_star else get_card_star_cost(resolved_card)
            if c_cost > energy or s_cost > stars:
                return self._clear_and_yield(
                    state,
                    session_cache,
                    combat_mode,
                    interrupt_reason="INSUFFICIENT_RESOURCES",
                )

            bound_target_id = None
            target_enemy_obj = None
            if resolved_card.get("target_type") == "AnyEnemy":
                req_tid = step.get("target_id") if step.get("target_id") is not None else step.get("target")
                if req_tid is not None:
                    req_tid_str = str(req_tid).strip()
                    target_enemy_obj = _resolve_alive_enemy_target(req_tid_str, alive_enemies, target_alias_map)
                    if target_enemy_obj is None:
                        return self._clear_and_yield(
                            state,
                            session_cache,
                            combat_mode,
                            interrupt_reason="TARGET_ALREADY_DEAD",
                        )
                    bound_target_id = _extract_target_id(target_enemy_obj)
                else:
                    if len(alive_enemies) == 1:
                        target_enemy_obj = alive_enemies[0]
                        bound_target_id = _extract_target_id(target_enemy_obj)
                    else:
                        return self._clear_and_yield(
                            state,
                            session_cache,
                            combat_mode,
                            interrupt_reason="AMBIGUOUS_TARGET",
                        )

            # Hard Guardrail 3A: Fatal Self-Harm / Thorns Intercept
            norm_cid = _norm_card_id(resolved_card.get("id"))
            ctype = str(resolved_card.get("type") or "")
            desc_low = str(resolved_card.get("description") or "").lower()
            is_upg = bool(resolved_card.get("is_upgraded", False))
            replay_mult = 1 + get_card_replay_count(resolved_card)

            m_self = re.search(r"lose\s+(\d+)\s+hp", desc_low)
            self_hp_loss = 0
            is_eot_hand_hazard = (
                norm_cid in ("BECKON", "BAD_LUCK", "REGRET", "TOXIC")
                or "at the end of your turn" in desc_low
                or "if this is in your hand" in desc_low
            )
            if (m_self and ctype != "Power" and not is_eot_hand_hazard) or norm_cid in ("BLOODLETTING", "OFFERING", "HEMOKINESIS"):
                base_loss = (
                    int(m_self.group(1))
                    if m_self
                    else (6 if norm_cid == "OFFERING" else (3 if norm_cid == "BLOODLETTING" else 2))
                )
                self_hp_loss = base_loss * replay_mult

            self_take_dmg = extract_card_self_take_damage(resolved_card, alive_enemies=alive_enemies) * replay_mult
            thorns_dmg = 0
            if ctype == "Attack":
                card_hits = self._compute_card_hits(resolved_card, energy, player, attacks_played_this_turn=prev_atks)
                is_aoe = (resolved_card.get("target_type") == "AllEnemies") or ("all enemies" in desc_low)
                if is_aoe:
                    hit_enemies = alive_enemies
                elif target_enemy_obj is not None:
                    hit_enemies = [target_enemy_obj]
                elif alive_enemies and (resolved_card.get("target_type") == "RandomEnemy" or "random" in desc_low):
                    hit_enemies = [max(alive_enemies, key=get_enemy_thorns)]
                else:
                    hit_enemies = alive_enemies[:1] if alive_enemies else []

                thorns_dmg = sum(
                    get_enemy_thorns(en) * max(1, card_hits) * replay_mult
                    for en in hit_enemies
                )
            unblocked_thorns = 0
            if thorns_dmg > 0 or self_take_dmg > 0:
                player_block = int(player.get("block") or 0)
                instant_blk = (
                    estimate_card_block(resolved_card, current_energy=energy, player=player, alive_enemies=alive_enemies)
                    if is_block_card(resolved_card)
                    else 0
                )
                if norm_cid == "FISTICUFFS" or "gain block equal to" in desc_low:
                    instant_blk = 0
                unblocked_thorns = max(0, thorns_dmg + self_take_dmg - (player_block + instant_blk))

            total_fatal_risk = self_hp_loss + unblocked_thorns
            player_hp = int(player.get("hp") or 0)
            if total_fatal_risk >= player_hp and total_fatal_risk > 0 and not bool(step.get("force", False)):
                warn = (
                    f"FATAL_SELF_OR_THORNS_INTERCEPTED: {resolved_card.get('name', norm_cid)} "
                    f"would deal {total_fatal_risk} fatal damage (self_hp_loss={self_hp_loss}, "
                    f"unblocked_thorns={unblocked_thorns}) >= HP {player_hp}"
                )
                return self._clear_and_yield(
                    state,
                    session_cache,
                    combat_mode,
                    guardrail_warning=warn,
                )

            # Build expected_snapshot before dispatching play_card
            has_no_draw = get_player_status_amount(player, "NO_DRAW") > 0
            sv = sieve_card_text(resolved_card, in_combat=True)
            sieve_draw = int((sv.get("atomic") or {}).get("draw") or 0)
            is_passive_draw_card = (
                ctype == "Power"
                or "whenever " in desc_low
                or "at the start of your turn" in desc_low
                or "at the end of your turn" in desc_low
                or "next turn" in desc_low
            )
            has_immediate_draw_text = False
            if "SWIFT" in _extract_card_enchantment(resolved_card):
                has_immediate_draw_text = True
            elif ctype != "Power" and "draw" in desc_low:
                immediate_clauses = [
                    cl.strip()
                    for cl in re.split(r"[.;!\n]+", desc_low)
                    if cl.strip()
                    and not any(
                        tok in cl
                        for tok in (
                            "next turn",
                            "whenever ",
                            "when you ",
                            "at the start of your turn",
                            "at the end of your turn",
                            "cannot draw",
                        )
                    )
                ]
                has_immediate_draw_text = any(re.search(r"\bdraw\s+(?:\d+|a|an)\s+cards?\b", cl) for cl in immediate_clauses)
            is_impaled_conditional_draw = (
                norm_cid in ("WREST", "KI_HOP")
                or "if the enemy is impaled" in desc_low
            )
            draws_cards = (not has_no_draw) and (
                (sieve_draw > 0 and ctype != "Power")
                or (has_immediate_draw_text and "cannot draw" not in desc_low)
            )
            if is_impaled_conditional_draw and (
                target_enemy_obj is None or get_enemy_status_amount(target_enemy_obj, "IMPALED") <= 0
            ):
                draws_cards = False
            returns_self_to_hand = (
                (norm_cid == "TRICK_SHOT" and (not desc_low or "return" in desc_low))
                or ("return this card to your hand" in desc_low and "next turn" not in desc_low)
            ) and norm_cid != "BOUNCE"
            if norm_cid == "STEADY_CADENCE" or "draw 1 card for each melody" in desc_low:
                mel_cnt_now = player.get("melodies_this_turn")
                if "(draw 0 cards)" in desc_low or (mel_cnt_now is not None and int(mel_cnt_now or 0) <= 0):
                    draws_cards = False
            _dp_len_now = _get_draw_pile_len(player)
            _disc_len_now = _get_discard_pile_len(player)
            if _dp_len_now == 0 and _disc_len_now == 0:
                draws_cards = False
            if len(hand) >= (10 if returns_self_to_hand else 11):
                draws_cards = False
            allow_shiv_add = 0
            if norm_cid == "CLOAK_AND_DAGGER":
                allow_shiv_add = (2 if is_upg else 1) * replay_mult
            elif norm_cid == "BLADE_DANCE":
                allow_shiv_add = (4 if is_upg else 3) * replay_mult
            elif norm_cid == "HIDDEN_DAGGERS":
                allow_shiv_add = 2 * replay_mult
            elif norm_cid == "FAN_OF_KNIVES":
                allow_shiv_add = (5 if is_upg else 4) * replay_mult
            elif norm_cid == "UP_MY_SLEEVE":
                allow_shiv_add = (4 if is_upg else 3) * replay_mult
            elif norm_cid == "BLADE_OF_INK":
                allow_shiv_add = (3 if is_upg else 2) * replay_mult
            elif norm_cid == "LEADING_STRIKE":
                allow_shiv_add = 2 * replay_mult
            elif norm_cid == "STORM_OF_STEEL":
                allow_shiv_add = max(0, len(hand) - 1) * replay_mult
            allow_debris_add = 0
            if norm_cid == "CRASH_LANDING" or "fill your hand with debris" in desc_low:
                allow_debris_add = max(0, 10 - max(0, len(hand) - 1))
            allow_forge_sb_add = 0
            has_more_play_steps = any(
                isinstance(rs, dict) and str(rs.get("action") or "").strip().lower() == "play_card"
                for rs in remaining_steps
            )
            if (norm_cid == "BULWARK" or "forge " in desc_low) and not has_more_play_steps:
                allow_forge_sb_add = 1

            if norm_cid in ("CLOAK_AND_DAGGER", "BLADE_DANCE", "HIDDEN_DAGGERS", "FAN_OF_KNIVES", "UP_MY_SLEEVE", "BLADE_OF_INK", "LEADING_STRIKE", "STORM_OF_STEEL", "CRASH_LANDING", "MAKE_IT_SO") or "fill your hand with debris" in desc_low:
                fetches_or_creates_random = False
            elif allow_forge_sb_add > 0 and "choose " not in desc_low and "random" not in desc_low:
                fetches_or_creates_random = False
            else:
                fetches_or_creates_random = (ctype != "Power") and (
                    bool(sv.get("creates_random_card")) or any(
                        k in desc_low
                        for k in (
                            "add a random",
                            "create a random",
                            "discover",
                            "choose ",
                            "into your hand",
                            "from your discard pile",
                            "from your draw pile",
                            "from your exhaust pile",
                        )
                    )
                )
                if ("from your discard" in desc_low and "shoot" in desc_low) or (
                    norm_cid == "ARROW_STAB" and (not desc_low or "discard" in desc_low)
                ):
                    if len(hand) >= 11:
                        fetches_or_creates_random = False
                    else:
                        has_shoot_in_discard = True
                        if "discard_pile" in player and player.get("discard_pile") is not None:
                            has_shoot_in_discard = any(_card_shoots_arrow(dc) for dc in (player.get("discard_pile") or []))
                        elif _disc_len_now == 0:
                            has_shoot_in_discard = False
                        has_post_atk_arrow = True
                        if player.get("arrows") is not None:
                            cur_arr = int(player.get("arrows") or 0)
                            has_post_atk_arrow = cur_arr > 0
                            if not has_post_atk_arrow and target_enemy_obj is not None:
                                tgt_imp = get_enemy_status_amount(target_enemy_obj, "IMPALED")
                                if tgt_imp > 0:
                                    post_imp = max(0, tgt_imp - max(1, replay_mult))
                                    if ((tgt_imp + 2) // 3) > ((post_imp + 2) // 3):
                                        has_post_atk_arrow = True
                                    else:
                                        est_d = estimate_card_damage(
                                            resolved_card,
                                            current_energy=int(player.get("energy") or 0),
                                            enemy=target_enemy_obj,
                                            player=player,
                                            alive_enemies=alive_enemies,
                                        )
                                        tgt_ehp = int(target_enemy_obj.get("hp") or 0) + int(target_enemy_obj.get("block") or 0)
                                        if est_d >= tgt_ehp:
                                            has_post_atk_arrow = True
                        if not has_shoot_in_discard or not has_post_atk_arrow:
                            fetches_or_creates_random = False

            exp_counts = _hand_sig_counts(hand)
            rsig = _card_sig(resolved_card)
            if returns_self_to_hand:
                if (not is_upg) and player_has_relic(player, "RAZOR_TOOTH"):
                    if exp_counts.get(rsig, 0) > 1:
                        exp_counts[rsig] -= 1
                    else:
                        exp_counts.pop(rsig, None)
                    upg_sig = f"{norm_cid}|1|{_extract_card_enchantment(resolved_card)}"
                    exp_counts[upg_sig] = exp_counts.get(upg_sig, 0) + 1
            else:
                if exp_counts.get(rsig, 0) > 1:
                    exp_counts[rsig] -= 1
                else:
                    exp_counts.pop(rsig, None)
            upgraded_all_hand = bool((snap or {}).get("upgraded_all_hand"))
            if norm_cid == "APOTHEOSIS" or "upgrade all your cards" in desc_low:
                upgraded_all_hand = True
                new_exp: Dict[str, int] = {}
                for esig, ecnt in exp_counts.items():
                    parts = esig.split("|", 2)
                    if len(parts) == 3:
                        card_id_part = parts[0]
                        if is_status_or_curse_id(card_id_part):
                            new_sig = esig
                        else:
                            new_sig = f"{parts[0]}|1|{parts[2]}"
                    else:
                        new_sig = esig
                    new_exp[new_sig] = new_exp.get(new_sig, 0) + ecnt
                exp_counts = new_exp

            allow_whistling_add = 0
            has_more_plays = any(
                isinstance(rs, dict) and str(rs.get("action") or "").strip().lower() == "play_card"
                for rs in remaining_steps
            )
            if _card_shoots_arrow(resolved_card) and has_more_plays:
                if isinstance(player.get("discard_pile"), list):
                    allow_whistling_add = sum(
                        1
                        for dc in player["discard_pile"]
                        if isinstance(dc, dict)
                        and (
                            _norm_card_id(dc.get("id")) == "WHISTLING_ARROWS"
                            or "whistling arrows" in str(dc.get("name") or "").lower()
                        )
                    )
                else:
                    allow_whistling_add = 1

            next_snap = {
                "act": cur_act,
                "floor": cur_floor,
                "round": round_num,
                "enc_sig": enc_sig,
                "alive_enemy_ids": sorted(str(_extract_target_id(e)) for e in alive_enemies if _extract_target_id(e) is not None),
                "draw_pile_len": _get_draw_pile_len(player),
                "expected_hand_counts": exp_counts,
                "allow_shiv_add": allow_shiv_add,
                "allow_whistling_add": allow_whistling_add,
                "allow_debris_add": allow_debris_add,
                "allow_forge_sb_add": allow_forge_sb_add,
                "step_triggers_new_info": bool(draws_cards or fetches_or_creates_random),
                "attacks_played_this_turn": prev_atks + (replay_mult if ctype == "Attack" else 0),
                "upgraded_all_hand": upgraded_all_hand,
                "entity_to_combat_id": target_alias_map,
            }

            post_payload = {"action": "play_card", "card_index": resolved_card["index"]}
            if bound_target_id is not None:
                post_payload["target"] = str(bound_target_id)
            res = api_post(post_payload)
            if not isinstance(res, dict) or res.get("status") != "ok":
                return self._clear_and_yield(
                    state,
                    session_cache,
                    combat_mode,
                    interrupt_reason="ACTION_REJECTED",
                )
            run_history["last_combat_trigger_id"] = norm_cid
            run_history["last_combat_trigger_round"] = int((battle or {}).get("round") or 0)

            if step.get("target_card_id") or step.get("target_card_ids") or (step.get("target_card_index") is not None):
                if session_cache is not None and hasattr(session_cache, "set_combat_decision"):
                    cs_bind = {}
                    if step.get("target_card_id"):
                        cs_bind["target_card_id"] = step["target_card_id"]
                    if step.get("target_card_ids"):
                        cs_bind["target_card_ids"] = step["target_card_ids"]
                    if step.get("target_card_index") is not None:
                        cs_bind["index"] = step["target_card_index"]
                    session_cache.set_combat_decision("combat_card_select", "active", cs_bind)
            log(
                f"[TurnPlan] Played {resolved_card.get('name', norm_cid)} (idx={resolved_card['index']}"
                f"{f', target={bound_target_id}' if bound_target_id else ''}) -> ok"
            )
            session_cache.set_combat_decision(
                "combat_turn_plan",
                "active",
                {
                    "steps": remaining_steps,
                    "source": source,
                    "round": round_num,
                    "expected_snapshot": next_snap,
                },
            )
            if _should_sleep:
                if resolved_card.get("target_type") == "AllEnemies" or "all enemies" in desc_low:
                    time.sleep(0.65)
                else:
                    time.sleep(0.4)
            run_history["_turn_plan_acted_round"] = round_num
            return {"kind": "STEP"}

        # 3C. End Turn & Missed Guaranteed Lethal Guardrail
        if act == "end_turn":
            if source != "advisor" and not bool(step.get("force", False)):
                fresh_adv = build_combat_advisor(state, session_cache=session_cache)
                if fresh_adv.get("has_guaranteed_lethal"):
                    lethal_seq = list(fresh_adv.get("lethal_sequence") or [])
                    has_non_end_turn_lethal = any(
                        isinstance(s, dict) and str(s.get("action") or "").strip().lower() != "end_turn"
                        for s in lethal_seq
                    )
                    _harvest_active = bool(fresh_adv.get("harvest_lock_active"))
                    _lethal_has_harvest = any(
                        isinstance(s, dict)
                        and str(s.get("card_id") or "").upper().replace("CARD.", "").strip() in ("FEED", "HAND_OF_GREED", "THE_HUNT")
                        for s in lethal_seq
                    )
                    if has_non_end_turn_lethal and not (_harvest_active and not _lethal_has_harvest):
                        session_cache.consume_combat_decision("combat_turn_plan", "active")
                        seq_str = " -> ".join(
                            str(s.get("label") or s.get("card_id") or s.get("action") or "")
                            for s in lethal_seq
                        )
                        warn = f"MISSED_GUARANTEED_LETHAL_INTERCEPTED: guaranteed lethal exists ({seq_str})"
                        return build_combat_turn_plan_yield(
                            state,
                            fresh_adv,
                            combat_mode=combat_mode,
                            trigger_reasons=["GUARDRAIL_INTERCEPT"],
                            guardrail_warning=warn,
                        )

            res = api_post({"action": "end_turn"})
            if isinstance(res, dict) and "status" in res and res.get("status") != "ok":
                advisor = build_combat_advisor(state, session_cache=session_cache)
                return build_combat_turn_plan_yield(
                    state,
                    advisor,
                    combat_mode=combat_mode,
                    trigger_reasons=["ACTION_REJECTED"],
                    interrupt_reason="ACTION_REJECTED",
                )
            run_history.pop("pending_combat_free_select", None)
            session_cache.consume_combat_decision("combat_turn_plan", "active")
            h_ctx = _check_harvest_lock_context(hand, player, alive_enemies)
            if h_ctx.get("active") and run_history.get("_harvest_last_stall_round", 0) != round_num:
                run_history["harvest_stall_turns"] = int(run_history.get("harvest_stall_turns", 0) or 0) + 1
                run_history["_harvest_last_stall_round"] = round_num
            log(f"[TurnPlan] Ending turn -> {res.get('status') if isinstance(res, dict) else 'ok'}")
            if _should_sleep:
                time.sleep(0.8)
            return {"kind": "STEP"}

        # Unknown step action
        return self._clear_and_yield(
            state,
            session_cache,
            combat_mode,
            interrupt_reason="ACTION_OR_RESOURCE_MISMATCH",
        )


def execute_turn_plan_step(
    state: Dict[str, Any],
    api_post_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    session_cache: Optional[SessionCache] = None,
    combat_mode: str = "smart",
) -> Optional[Dict[str, Any]]:
    """Module-level helper delegating to `CombatSequenceExecutor().execute_step(...)`."""
    return CombatSequenceExecutor().execute_step(
        state,
        api_post_fn=api_post_fn,
        session_cache=session_cache,
        combat_mode=combat_mode,
    )

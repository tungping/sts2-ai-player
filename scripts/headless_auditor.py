"""Pure anomaly and invariant checks for STS2 v0.115.0 headless combat data."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Dict, Iterable, List, Optional

from sts2_auto.core.combat_engine import _is_sly_card


Finding = Dict[str, Any]


def _finding(code: str, detail: str, **extra: Any) -> Finding:
    return {"code": code, "severity": "warning", "detail": detail, **extra}


def _value(step: Dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in step:
            return step[name]
    return None


def _has_random_event(*steps: Dict[str, Any]) -> bool:
    random_words = ("random", "draw", "generate", "generation", "rng")
    for step in steps:
        for key in ("random_event", "random_draw", "generated", "generation_event"):
            if step.get(key):
                return True
        events = step.get("events") or step.get("event") or []
        if isinstance(events, dict):
            events = [events]
        if isinstance(events, str):
            events = [events]
        for event in events:
            text = str(event if isinstance(event, str) else event.get("type", event.get("id", ""))).lower()
            if any(word in text for word in random_words):
                return True
    return False


def audit_beam_transition(prev_step: Dict[str, Any], cur_step: Dict[str, Any]) -> List[Finding]:
    if _value(prev_step, "round", "turn") != _value(cur_step, "round", "turn"):
        return []
    if _has_random_event(prev_step, cur_step):
        return []
    findings: List[Finding] = []
    prev_score = _value(prev_step, "score", "beam_score")
    cur_score = _value(cur_step, "score", "beam_score")
    if prev_score is not None and cur_score is not None and float(prev_score) > 0 and float(cur_score) <= -50000:
        findings.append(_finding("BEAM_SCORE_CLIFF", "beam score fell from positive to <= -50000 in one non-random round transition"))
    prev_unblk = _value(prev_step, "unblk", "unblocked", "unblocked_damage")
    cur_unblk = _value(cur_step, "unblk", "unblocked", "unblocked_damage")
    if prev_unblk is not None and cur_unblk is not None and float(cur_unblk) > float(prev_unblk):
        findings.append(_finding("BEAM_UNBLOCKED_REGRESSION", "estimated unblocked damage increased in one non-random round transition"))
    return findings


def _card_id(card: Dict[str, Any]) -> str:
    return str(card.get("id", "")).upper().removeprefix("CARD.")


def _zero_cost_playable(card: Dict[str, Any], hand: Iterable[Dict[str, Any]]) -> bool:
    if not isinstance(card, dict) or not card.get("can_play", True):
        return False
    cost = card.get("cost", card.get("energy_cost"))
    try:
        if int(cost) != 0:
            return False
    except (TypeError, ValueError):
        return False
    return any(_card_id(h) == _card_id(card) for h in hand)


def audit_crn_flip(
    beam0_unblk: Any,
    chosen_unblk: Any,
    beam0_cards: Iterable[Dict[str, Any]],
    chosen_cards: Iterable[Dict[str, Any]],
    hand: Iterable[Dict[str, Any]],
    *,
    has_slow: bool = False,
    has_artifact: bool = False,
) -> List[Finding]:
    findings: List[Finding] = []
    if chosen_unblk > beam0_unblk:
        findings.append(_finding("CRN_UNBLOCKED_REGRESSION", "chosen CRN candidate has higher estimated unblocked damage than beam-0"))
    chosen_ids = {_card_id(card) for card in chosen_cards}
    neutralize_dropped = False
    for card in beam0_cards:
        if _zero_cost_playable(card, hand) and _card_id(card) not in chosen_ids:
            neutralize_dropped = neutralize_dropped or _card_id(card) == "NEUTRALIZE"
            findings.append(_finding(
                "CRN_DROPPED_PLAYABLE_ZERO_COST",
                "beam-0 dropped a playable 0-cost card",
                card_id=_card_id(card),
                neutralize=_card_id(card) == "NEUTRALIZE",
                has_slow=has_slow,
                has_artifact=has_artifact,
            ))
    return findings


def audit_turn_end(
    est_unblocked: Optional[int],
    actual_hp_loss: Optional[int],
    *,
    lethal_claimed: bool = False,
    enemy_alive_after: bool = False,
) -> List[Finding]:
    findings: List[Finding] = []
    if est_unblocked is not None and actual_hp_loss is not None and actual_hp_loss != est_unblocked:
        findings.append(_finding("EST_UNBLOCKED_HP_MISMATCH", "estimated unblocked damage differs from actual HP loss"))
    if lethal_claimed and enemy_alive_after:
        findings.append(_finding("KNAPSACK_LETHAL_MISMATCH", "lethal was claimed but an enemy remained alive"))
    return findings


def audit_potion_events(events: Iterable[Dict[str, Any]]) -> List[Finding]:
    by_round: Dict[Any, List[Dict[str, Any]]] = defaultdict(list)
    findings: List[Finding] = []
    for event in events:
        eid = str(event.get("id", event.get("potion", ""))).upper().removeprefix("POTION.")
        if not event.get("used", True):
            continue
        round_no = event.get("round", event.get("turn"))
        by_round[round_no].append({**event, "_id": eid})
        if eid == "FOUL_POTION" and not bool(event.get("lethal", event.get("killed", False))):
            findings.append(_finding("POTION_RED_LINE", "FOUL_POTION was used on a non-lethal turn", potion=eid, round=round_no))
        if eid == "VULNERABLE_POTION" and int(event.get("attacks_played", event.get("attack_count", 0)) or 0) == 0:
            findings.append(_finding("POTION_RED_LINE", "pure VULNERABLE_POTION was used with no attacks played", potion=eid, round=round_no))
    for round_no, used in by_round.items():
        nonlethal = any(not bool(event.get("lethal", event.get("killed", False))) for event in used)
        if nonlethal and len(used) > 1:
            findings.append(_finding("POTION_RED_LINE", "more than one potion was used in one non-lethal round", round=round_no, potion_count=len(used)))
    return findings


def audit_discard_choice(selected_card: Dict[str, Any], hand_candidates: Iterable[Dict[str, Any]]) -> List[Finding]:
    selected_id = _card_id(selected_card)
    if selected_id not in {"HAND_TRICK", "MASTER_PLANNER"}:
        return []
    available = list(hand_candidates)
    better = any(
        _card_id(card) == "STRIKE" or _card_id(card).startswith("STRIKE_") or _is_sly_card(card)
        for card in available
    )
    if not better:
        return []
    return [_finding("BAD_SLY_DISCARD", "discarded HAND_TRICK or MASTER_PLANNER ahead of Strike or a real Sly card", selected_card=selected_id)]


def summarize_findings(findings: Iterable[Finding]) -> Dict[str, int]:
    counts = Counter(str(f.get("code", "")) for f in findings if f.get("code"))
    result = dict(counts)
    result["total"] = sum(counts.values())
    return result

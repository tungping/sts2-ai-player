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
                "chosen CRN candidate dropped a playable 0-cost card that beam-0 played",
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
        nonlethal = any(
            not (
                bool(event.get("lethal", event.get("killed", False)))
                or bool(event.get("strict_lethal_incoming", False))
            )
            for event in used
        )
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


def _match_cards_by_id(card_ids: Iterable[str], hand: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    pool: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for card in hand:
        if isinstance(card, dict):
            pool[_card_id(card)].append(card)
    matched: List[Dict[str, Any]] = []
    for raw_id in card_ids:
        cid = str(raw_id or "").upper().removeprefix("CARD.")
        if not cid:
            continue
        bucket = pool.get(cid)
        if bucket:
            matched.append(bucket.pop(0))
        else:
            matched.append({"id": cid, "can_play": False})
    return matched


def _card_may_draw_or_generate(card: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(card, dict):
        return False
    desc = str(card.get("description") or "").lower()
    if any(tok in desc for tok in ("draw ", "add ", "discover", "random", "choose ", "channel", "scry", "evoke")):
        return True
    cid = _card_id(card)
    return cid in ("PREPARED", "ACROBATICS", "BACKFLIP", "CALCULATED_GAMBLE", "EXPERTISE", "SCRAWL", "JACK_OF_ALL_TRADES")


def format_samples_by_code(findings: Iterable[Finding], per_code: int = 3) -> List[Finding]:
    seen: Dict[str, int] = defaultdict(int)
    out: List[Finding] = []
    for f in findings:
        code = str(f.get("code") or "")
        if seen[code] < per_code:
            seen[code] += 1
            out.append(f)
    return out


class CombatAuditTracker:
    """Tracks per-combat structured decisions and emits read-only anomaly findings."""

    def __init__(self, *, context: Optional[Dict[str, Any]] = None) -> None:
        self._context: Dict[str, Any] = dict(context or {})
        self._findings: List[Finding] = []
        self._prev_beam_step: Optional[Dict[str, Any]] = None
        self._last_est_unblocked: Optional[int] = None
        self._last_est_round: Optional[int] = None
        self._round_lethal_claimed: Dict[int, bool] = {}
        self._round_attacks_played: Dict[int, int] = defaultdict(int)
        self._potion_events: List[Dict[str, Any]] = []

    def _tag(self, items: List[Finding], **extra: Any) -> None:
        for item in items:
            item.update({k: v for k, v in {**self._context, **extra}.items() if v is not None})
            self._findings.append(item)

    def note_attack_played(self, round_num: int) -> None:
        self._round_attacks_played[int(round_num)] += 1

    def record_potion_use(
        self,
        round_num: int,
        potion_id: str,
        *,
        lethal: bool = False,
        strict_lethal_incoming: bool = False,
    ) -> None:
        self._potion_events.append({
            "id": str(potion_id or ""),
            "round": int(round_num),
            "used": True,
            "lethal": bool(lethal),
            "strict_lethal_incoming": bool(strict_lethal_incoming),
        })

    def record_discard_choice(self, selected_card: Dict[str, Any], hand_candidates: Iterable[Dict[str, Any]], *, round_num: Optional[int] = None) -> None:
        self._tag(audit_discard_choice(selected_card, hand_candidates), round=round_num)

    def record_beam_step(
        self,
        round_num: int,
        beam_details: Optional[Dict[str, Any]],
        hand: Iterable[Dict[str, Any]],
        action_taken: str,
        *,
        card_played: Optional[Dict[str, Any]] = None,
        draw_changed: bool = False,
        hand_grew_unexpectedly: bool = False,
        has_slow: bool = False,
        has_artifact: bool = False,
        hp_before: Optional[int] = None,
        hp_after: Optional[int] = None,
        next_decision: Optional[str] = None,
        died: bool = False,
    ) -> None:
        rnd = int(round_num)
        hand_list = [c for c in hand if isinstance(c, dict)]
        if isinstance(beam_details, dict) and beam_details:
            best_score = beam_details.get("best_score")
            best_unblk = beam_details.get("best_unblocked")
            is_empty_stub = (
                not (beam_details.get("best_plan_steps") or [])
                and not (beam_details.get("harvest_ctx") or {})
                and (best_unblk == 0)
                and (float(best_score or 0.0) == 0.0)
            )
            if best_unblk is not None and not is_empty_stub:
                self._last_est_unblocked = int(best_unblk)
                self._last_est_round = rnd
            if beam_details.get("has_guaranteed_lethal"):
                self._round_lethal_claimed[rnd] = True
            cur_step: Dict[str, Any] = {
                "round": rnd,
                "score": best_score,
                "unblocked": best_unblk,
                "random_draw": False,
            }
            cdiag = beam_details.get("crn_reranker_diag")
            crn_flipped = bool(isinstance(cdiag, dict) and cdiag.get("flipped"))
            if (not is_empty_stub) and (not crn_flipped) and self._prev_beam_step is not None and action_taken != "end_turn":
                self._tag(audit_beam_transition(self._prev_beam_step, cur_step), round=rnd)
            if crn_flipped:
                b0_cards = _match_cards_by_id(cdiag.get("beam0_card_ids") or [], hand_list)
                ck_cards = _match_cards_by_id(cdiag.get("chosen_card_ids") or [], hand_list)
                if cdiag.get("beam0_unblk") is not None and cdiag.get("chosen_unblk") is not None:
                    self._tag(
                        audit_crn_flip(
                            int(cdiag["beam0_unblk"]),
                            int(cdiag["chosen_unblk"]),
                            b0_cards,
                            ck_cards,
                            hand_list,
                            has_slow=has_slow,
                            has_artifact=has_artifact,
                        ),
                        round=rnd,
                        beam0_unblk=int(cdiag["beam0_unblk"]),
                        chosen_unblk=int(cdiag["chosen_unblk"]),
                        crn_pred=cdiag.get("pred"),
                    )
            if action_taken == "play_card":
                rand_flag = bool(draw_changed or hand_grew_unexpectedly or _card_may_draw_or_generate(card_played))
                self._prev_beam_step = {**cur_step, "random_draw": rand_flag}
            elif action_taken == "use_potion":
                self._prev_beam_step = None
        if action_taken == "end_turn":
            if (not died) and next_decision == "combat_play" and hp_before is not None and hp_after is not None:
                actual_loss = max(0, int(hp_before) - int(hp_after))
                est = self._last_est_unblocked if self._last_est_round == rnd else None
                lethal_claimed = bool(self._round_lethal_claimed.get(rnd, False))
                self._tag(
                    audit_turn_end(
                        est,
                        actual_loss,
                        lethal_claimed=lethal_claimed,
                        enemy_alive_after=True,
                    ),
                    round=rnd,
                    est_unblocked=est,
                    actual_hp_loss=actual_loss,
                )
            self._prev_beam_step = None
            self._last_est_unblocked = None
            self._last_est_round = None

    def finalize(self) -> List[Finding]:
        if self._potion_events:
            enriched = [
                {**ev, "attacks_played": int(self._round_attacks_played.get(int(ev["round"]), 0))}
                for ev in self._potion_events
            ]
            self._tag(audit_potion_events(enriched))
            self._potion_events.clear()
        return list(self._findings)

"""
STS2 v0.115.0 ΔBeam Combat Potion Engine & Cross-Floor Reservation Price (`STS2_POTION_DBEAM_V1`).

Unifies tactical turn-level potion evaluation (`ΔBeam` on shallow-cloned combat state) with
multi-turn scaling projection and cross-floor opportunity cost (Reservation Price), including
native STS2 v0.115.0 relic-potion synergies (`REPTILE_TRINKET`, `BELT_BUCKLE`, `DELICATE_FROND`,
`WHITE_BEAST_STATUE`, `PETRIFIED_TOAD`, `SOZU`).
"""

from __future__ import annotations

import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple


# Potions that directly modify combat state and can be evaluated via exact cloned-state ΔBeam.
_SELF_BUFF_POTION_EFFECTS: Dict[str, Dict[str, Any]] = {
    "BLOCK_POTION": {"block": 12},
    "SHIP_IN_A_BOTTLE": {"block": 10, "next_turn_block": 10},
    "FORTIFIER": {"triple_block": True},
    "ENERGY_POTION": {"energy": 2},
    "RADIANT_TINCTURE": {"energy": 1, "radiance": 3},
    "CURE_ALL": {"energy": 1, "draw": 2},
    "STAR_POTION": {"stars": 3},
    "STRENGTH_POTION": {"status": ("STRENGTH_POWER", 2), "perm_str": 2},
    "FLEX_POTION": {"status": ("STRENGTH_POWER", 5), "temp_str": 5},
    "DEXTERITY_POTION": {"status": ("DEXTERITY_POWER", 2), "perm_dex": 2},
    "SPEED_POTION": {"status": ("DEXTERITY_POWER", 5), "temp_dex": 5},
    "FYSH_OIL": {"multi_status": (("STRENGTH_POWER", 1), ("DEXTERITY_POWER", 1)), "perm_str": 1, "perm_dex": 1},
    "FOCUS_POTION": {"status": ("FOCUS_POWER", 2), "perm_focus": 2},
    "HEART_OF_IRON": {"status": ("PLATING_POWER", 7), "plating": 7},
    "LIQUID_BRONZE": {"status": ("THORNS_POWER", 3), "thorns": 3},
    "LUCKY_TONIC": {"status": ("BUFFER_POWER", 1), "buffer": 1},
    "GHOST_IN_A_JAR": {"intangible": 1},
    "PRECISION_POTION": {"status": ("AIM_POWER", 21)},
    "BONE_BREW": {"summon": 15},
    "KINGS_COURAGE": {"forge": 15},
    "DUPLICATOR": {"status": ("DUPLICATION_POWER", 1), "duplicator": True},
    "GIGANTIFICATION_POTION": {"status": ("GIGANTIFICATION_POWER", 1), "gigantification": True},
    "MAZALETHS_GIFT": {"ritual": 1},
    "SOLDIERS_STEW": {"soldiers_stew": True},
    "CUNNING_POTION": {"add_shivs_upg": 3},
    "POT_OF_GHOULS": {"add_souls": 2},
    "POTION_OF_CAPACITY": {"orb_slots": 2},
    "ESSENCE_OF_DARKNESS": {"channel_dark_all": True},
    "BLESSING_OF_THE_FORGE": {"upgrade_hand": True},
    "REGEN_POTION": {"regen": 5},
    "BLOOD_POTION": {"heal_pct": 0.20},
    "AMBERGRIS": {"heal_pct": 0.50, "extra_turn": True},
    "FRUIT_JUICE": {"heal_flat": 5, "max_hp": 5},
}

_ENEMY_POTION_EFFECTS: Dict[str, Dict[str, Any]] = {
    "FIRE_POTION": {"dmg": 20, "aoe": False},
    "POTION_SHAPED_ROCK": {"dmg": 15, "aoe": False},
    "EXPLOSIVE_AMPOULE": {"dmg": 10, "aoe": True},
    "POISON_POTION": {"poison": 6, "aoe": False},
    "POTION_OF_DOOM": {"doom": 33, "aoe": False},
    "POWDERED_DEMISE": {"demise": 9, "aoe": False},
    "VULNERABLE_POTION": {"vuln": 3, "aoe": False},
    "WEAK_POTION": {"weak": 3, "aoe": False},
    "POTION_OF_BINDING": {"weak": 1, "vuln": 1, "aoe": True},
    "BEETLE_JUICE": {"shrink": 4, "aoe": False},
    "SHACKLING_POTION": {"shackle": 7, "aoe": True},
    "FOUL_POTION": {"dmg": 12, "aoe": True, "self_dmg": 12},
}

_CARD_GEN_POTION_IDS = frozenset({
    "ATTACK_POTION",
    "SKILL_POTION",
    "POWER_POTION",
    "COLORLESS_POTION",
    "OROBIC_ACID",
    "BOTTLED_SONG",
    "COSMIC_CONCOCTION",
    "CRYSTALLINE_EUPHORIA",
})


def _norm_pot_id(pot: Dict[str, Any]) -> str:
    raw = str(pot.get("potion_id") or pot.get("id") or "").upper().strip()
    if raw.startswith("POTION."):
        raw = raw[7:]
    if raw:
        return raw
    pname = str(pot.get("name") or "").strip().upper().replace(" ", "_").replace("'", "").replace("-", "_")
    return pname


def _add_status(statuses: List[Dict[str, Any]], status_id: str, amount: int) -> List[Dict[str, Any]]:
    """Returns a shallow-copied status list with `amount` added to `status_id`."""
    if amount == 0:
        return [dict(s) for s in statuses if isinstance(s, dict)]
    out = [dict(s) for s in statuses if isinstance(s, dict)]
    key = status_id.upper().replace("_POWER", "")
    for st in out:
        sid = str(st.get("id") or st.get("name") or "").upper().replace("_POWER", "")
        if sid == key:
            st["amount"] = int(st.get("amount") or 0) + int(amount)
            return out
    out.append({"id": status_id, "name": key.title(), "amount": int(amount)})
    return out


def _apply_potion_dmg_to_enemy_dict(
    en: Dict[str, Any],
    dmg: int,
    *,
    get_enemy_status_amount: Callable[..., int],
    single_hit: bool = True,
) -> bool:
    """Mutates cloned enemy dict with potion damage; returns True if enemy died."""
    if dmg <= 0 or int(en.get("hp") or 0) <= 0:
        return False
    eff = int(dmg)
    if get_enemy_status_amount(en, "INTANGIBLE") > 0 and eff > 1:
        eff = 1
    eblk = int(en.get("block") or 0)
    if eff <= eblk:
        en["block"] = eblk - eff
        return False
    en["block"] = 0
    hp_loss = eff - eblk
    if single_hit and get_enemy_status_amount(en, "SLIPPERY") > 0 and hp_loss > 1:
        hp_loss = 1
    new_hp = max(0, int(en.get("hp") or 0) - hp_loss)
    en["hp"] = new_hp
    return new_hp <= 0


def _apply_debuff_to_enemy_dict(
    en: Dict[str, Any],
    status_id: str,
    amount: int,
    *,
    get_enemy_status_amount: Callable[..., int],
) -> bool:
    """Applies a debuff respecting Artifact; returns True if applied (not blocked by Artifact)."""
    if amount <= 0 or int(en.get("hp") or 0) <= 0:
        return False
    statuses = [dict(s) for s in (en.get("status") or en.get("statuses") or en.get("powers") or []) if isinstance(s, dict)]
    art = get_enemy_status_amount(en, "ARTIFACT")
    if art > 0:
        for st in statuses:
            sid = str(st.get("id") or st.get("name") or "").upper()
            if "ARTIFACT" in sid and int(st.get("amount") or 0) > 0:
                st["amount"] = int(st["amount"]) - 1
                break
        en["status"] = statuses
        return False
    en["status"] = _add_status(statuses, status_id, amount)
    return True


def _scale_enemy_threat_for_weak(
    cur_threat: int,
    enemy: Dict[str, Any],
    has_krane: bool,
    ce: Any,
) -> int:
    if cur_threat <= 0 or ce.enemy_has_status(enemy, "WEAK"):
        return cur_threat
    weak_m = 0.60 if has_krane else 0.75
    # Parse hits to preserve integer floor per hit
    hits = 1
    for it in (enemy.get("intents") or []):
        if isinstance(it, dict) and "attack" in str(it.get("type") or "").lower():
            _, _, h = ce._parse_attack_intent_label(it.get("label") or it.get("damage"))
            if it.get("hits"):
                h = max(1, int(it["hits"]))
            hits = max(1, h)
            break
    per_hit = cur_threat // hits
    new_per = max(0, int(per_hit * weak_m))
    return new_per * hits


def _enemy_hits_and_per_hit(enemy: Dict[str, Any], cur_threat: int, ce: Any) -> Tuple[int, int]:
    if cur_threat <= 0:
        return 1, 0
    hits = 1
    for it in (enemy.get("intents") or []):
        if isinstance(it, dict) and "attack" in str(it.get("type") or "").lower():
            if it.get("hits"):
                hits = max(1, int(it["hits"]))
            else:
                _, _, h = ce._parse_attack_intent_label(it.get("label") or "")
                hits = max(1, h)
            break
    return hits, max(0, cur_threat // hits)


def _select_candidate_targets(
    pid: str,
    spec: Dict[str, Any],
    alive_enemies: List[Dict[str, Any]],
    enemy_threats: Dict[Any, int],
    attack_target: Optional[Dict[str, Any]],
    ce: Any,
) -> List[Optional[Dict[str, Any]]]:
    """Selects up to 2 high-leverage targets for an AnyEnemy potion."""
    if spec.get("aoe"):
        return [None]
    live = [e for e in alive_enemies if int(e.get("hp") or 0) > 0 and e.get("entity_id") is not None]
    if not live:
        return [attack_target]

    cands: List[Dict[str, Any]] = []
    seen_ids = set()

    def _add(en: Optional[Dict[str, Any]]) -> None:
        if en is None:
            return
        eid = en.get("entity_id")
        if eid is not None and eid not in seen_ids:
            seen_ids.add(eid)
            cands.append(en)

    if spec.get("weak") or spec.get("shrink"):
        # Defensive debuff: prioritize highest-threat attacker WITHOUT Artifact and not already debuffed.
        def _def_rank(e: Dict[str, Any]) -> Tuple[int, int, int, int]:
            eid = e.get("entity_id")
            thr = int(enemy_threats.get(eid, 0) or 0)
            has_art = 1 if ce.get_enemy_status_amount(e, "ARTIFACT") > 0 else 0
            already = 1 if (
                (spec.get("weak") and ce.enemy_has_status(e, "WEAK"))
                or (spec.get("shrink") and ce.get_enemy_status_amount(e, "SHRINK") > 0)
            ) else 0
            return (-has_art, -already, thr, int(e.get("hp") or 0))
        ranked = sorted(live, key=_def_rank, reverse=True)
        for e in ranked[:2]:
            _add(e)
    elif spec.get("dmg"):
        pdmg = int(spec["dmg"])
        # Prioritize attacking enemy that dies instantly from this potion (preventing its attack!), then attack_target
        killable = [
            e for e in live
            if (int(e.get("hp") or 0) + int(e.get("block") or 0)) <= pdmg
            and not (ce.get_enemy_status_amount(e, "SLIPPERY") > 0 and int(e.get("hp") or 0) > 1)
            and not (ce.get_enemy_status_amount(e, "INTANGIBLE") > 0 and int(e.get("hp") or 0) > 1)
        ]
        if killable:
            killable.sort(key=lambda e: (int(enemy_threats.get(e.get("entity_id"), 0) or 0), not ce.is_minion_enemy(e), int(e.get("hp") or 0)), reverse=True)
            _add(killable[0])
        _add(attack_target)
        if len(cands) < 2:
            by_thr = sorted(live, key=lambda e: (int(enemy_threats.get(e.get("entity_id"), 0) or 0), -int(e.get("hp") or 0)), reverse=True)
            for e in by_thr:
                if len(cands) >= 2:
                    break
                _add(e)
    elif spec.get("doom"):
        d_amt = int(spec["doom"])
        # Prioritize enemy where existing_doom + 33 >= hp (instant Doom execution!)
        doomed = [
            e for e in live
            if ce.get_enemy_status_amount(e, "ARTIFACT") == 0
            and (ce.get_enemy_status_amount(e, "DOOM") + d_amt) >= int(e.get("hp") or 0)
        ]
        if doomed:
            doomed.sort(key=lambda e: (not ce.is_minion_enemy(e), int(e.get("hp") or 0)), reverse=True)
            _add(doomed[0])
        _add(attack_target)
    elif spec.get("demise") or spec.get("poison"):
        # Multi-turn DoT: highest HP non-minion without Artifact + attack_target
        non_min = [e for e in live if not ce.is_minion_enemy(e)] or live
        ranked = sorted(
            non_min,
            key=lambda e: (ce.get_enemy_status_amount(e, "ARTIFACT") == 0, int(e.get("hp") or 0)),
            reverse=True,
        )
        _add(ranked[0])
        _add(attack_target)
    else:
        # Vulnerable or generic target
        _add(attack_target)
        non_min = [e for e in live if not ce.is_minion_enemy(e)] or live
        ranked = sorted(non_min, key=lambda e: (ce.get_enemy_status_amount(e, "ARTIFACT") == 0, int(e.get("hp") or 0)), reverse=True)
        for e in ranked:
            if len(cands) >= 2:
                break
            _add(e)

    return cands[:2] if cands else [attack_target]


def _estimate_remaining_turns(
    alive_enemies: List[Dict[str, Any]],
    stype: str,
    round_num: int,
    ce: Any,
) -> float:
    non_min = [e for e in alive_enemies if int(e.get("hp") or 0) > 0 and not ce.is_minion_enemy(e)]
    pool = non_min or [e for e in alive_enemies if int(e.get("hp") or 0) > 0]
    rem_ehp = sum(max(0, int(e.get("hp") or 0) + int(e.get("block") or 0) - ce.get_enemy_status_amount(e, "POISON")) for e in pool)
    if rem_ehp <= 0:
        return 0.5
    if stype == "boss":
        est = max(3.5 if round_num <= 2 else 2.0, min(9.5, rem_ehp / 36.0))
    elif stype == "elite":
        est = max(2.8 if round_num <= 2 else 1.5, min(7.0, rem_ehp / 28.0))
    else:
        est = max(1.0, min(4.0, rem_ehp / 26.0))
    # Slight discount late in an already-decided fight
    if round_num >= 5 and rem_ehp <= 25:
        est = min(est, 1.2)
    return est


def compute_reservation_hp_cost(
    pot: Dict[str, Any],
    pot_q: int,
    *,
    stype: str,
    act_num: int,
    floor_num: int,
    hp_pct: float,
    potions_full: bool,
    has_delicate_frond: bool,
    is_frond_protected: bool,
    has_sozu: bool,
    has_white_beast: bool,
    has_petrified_toad: bool,
    has_alchemize: bool,
    is_near_boss: bool,
    is_final_boss: bool,
) -> float:
    """
    Unified cross-floor opportunity cost of consuming `pot` now instead of carrying it
    to future floors, measured in HP-equivalent units.
    """
    pid = _norm_pot_id(pot)

    # 1. Base intrinsic floor value by quality tier
    if pot_q >= 88:
        base_res = 22.0
    elif pot_q >= 75:
        base_res = 16.5
    elif pot_q >= 60:
        base_res = 12.0
    else:
        base_res = 8.5

    # 2. Room & Act stakes multiplier
    if is_final_boss:
        # No future floors after Act 3 Boss! Only a small within-fight timing reserve remains.
        room_mult = 0.12
    elif stype == "boss":
        room_mult = 0.28
    elif stype == "elite":
        room_mult = 0.44
    else:
        # Monster hallway: conserve strong potions, especially right before an Act Boss
        room_mult = 1.15
        if is_near_boss and hp_pct > 0.48 and pot_q >= 68:
            room_mult = 1.45

    res = base_res * room_mult

    # 3. Belt-slot replenishment & relic economy modifiers (unless final boss)
    if not is_final_boss:
        if has_delicate_frond and not is_frond_protected:
            # Slot refills automatically at the start of the next combat -> near-zero cross-floor cost!
            res *= 0.12
        elif has_sozu:
            # Irreplaceable belt! Protect fiercely outside Boss / emergencies.
            res *= 1.55 if stype != "boss" else 1.15
        else:
            if pid == "POTION_SHAPED_ROCK" and has_petrified_toad:
                # Regenerates automatically at the start of next combat (sts2.dll PetrifiedToad) -> free to throw!
                res *= 0.12
            elif has_white_beast and potions_full:
                res *= 0.45
            elif has_white_beast:
                res *= 0.72
            elif has_petrified_toad and potions_full:
                res *= 0.58
            elif potions_full:
                res *= 0.68
            if has_alchemize:
                res *= 0.70

    # 4. S-tier strict hallway lock (matches project invariant: never casually burn q>=75 in routine hallways)
    if stype not in ("elite", "boss") and pot_q >= 75 and not (has_delicate_frond and not is_frond_protected):
        res = max(res, 24.0)

    # 5. Low-HP urgency discount (surviving current fight beats hoarding for a future floor you won't reach)
    if hp_pct <= 0.40:
        res *= 0.72

    return max(1.0, res)


def _min_turn_leverage_floor(pid: str, stype: str, is_final_boss: bool) -> float:
    """
    Minimum immediate/multi-turn HP-equivalent gain required so that even in Act 3 Boss
    (where future-floor Reservation Price is ~0), reactive/burst potions wait for a
    meaningful turn instead of firing on a 0-damage or 0-attack turn.
    """
    if pid in ("GHOST_IN_A_JAR", "LUCKY_TONIC"):
        return 12.0 if not is_final_boss else 8.0
    if pid in ("SHACKLING_POTION",):
        return 9.0 if not is_final_boss else 6.0
    if pid in ("FORTIFIER",):
        return 8.0 if not is_final_boss else 5.0
    if pid in ("BLOCK_POTION", "SHIP_IN_A_BOTTLE", "SPEED_POTION", "WEAK_POTION"):
        return 4.0 if not is_final_boss else 3.0
    if pid in ("FLEX_POTION", "GIGANTIFICATION_POTION", "DUPLICATOR", "VULNERABLE_POTION", "PRECISION_POTION"):
        return 4.5 if not is_final_boss else 3.0
    if pid in ("BLOOD_POTION", "REGEN_POTION", "AMBERGRIS"):
        return 8.0 if not is_final_boss else 5.0
    if pid == "POTION_SHAPED_ROCK":
        return 1.5
    return 2.5


def _clone_player_for_sim(player: Dict[str, Any]) -> Dict[str, Any]:
    cp = dict(player)
    cp["status"] = [dict(s) for s in (player.get("status") or player.get("statuses") or player.get("powers") or []) if isinstance(s, dict)]
    if "statuses" in cp:
        cp["statuses"] = cp["status"]
    if "powers" in cp:
        cp["powers"] = cp["status"]
    return cp


def _deck_attack_and_block_density(player: Dict[str, Any], hand: List[Dict[str, Any]], ce: Any) -> Tuple[float, float, float]:
    pile = list(hand or []) + list(player.get("draw_pile") or []) + list(player.get("discard_pile") or [])
    if not pile:
        return 0.45, 0.40, 0.25
    n = max(1, len(pile))
    atks = sum(1 for c in pile if isinstance(c, dict) and str(c.get("type") or "") == "Attack")
    blks = sum(1 for c in pile if isinstance(c, dict) and ce.is_block_card(c))
    strikes = sum(
        1 for c in pile
        if isinstance(c, dict) and ("strike" in str(c.get("name") or "").lower() or "STRIKE" in str(c.get("id") or "").upper())
    )
    return atks / n, blks / n, strikes / n


def _eval_beam_snapshot(
    *,
    hand: List[Dict[str, Any]],
    energy: int,
    stars: int,
    player: Dict[str, Any],
    alive_enemies: List[Dict[str, Any]],
    enemy_threats: Dict[Any, int],
    enemy_priority_fn: Any,
    is_minion_fn: Any,
    effective_block: int,
    hand_status_dmg: int,
    orbs: Any,
    orb_empty_slots: int,
    round_num: int,
    is_dps_race: bool,
    has_enrage_enemy: bool,
    has_fogmog_alive: bool,
    rem_card_plays_pot: Optional[int],
    combat_state: Dict[str, Any],
    ce: Any,
) -> Dict[str, Any]:
    live_en = [e for e in alive_enemies if int(e.get("hp") or 0) > 0]
    if not live_en:
        return {"score": 5000.0, "unblk": 0, "all_dead": True, "kills": len(alive_enemies), "dmg": 0}
    has_playable = any(
        isinstance(c, dict)
        and c.get("can_play")
        and not ce.is_status_or_curse_id(c.get("id", ""), c.get("type", ""))
        and ce.get_card_energy_cost(c, energy) <= energy
        and ce.get_card_star_cost(c) <= stars
        for c in (hand or [])
    ) and (rem_card_plays_pot is None or rem_card_plays_pot > 0)
    if not has_playable:
        # Beam search returns empty/0 unblk when no playable cards exist; compute exact unblocked directly!
        inc = sum(max(0, int(enemy_threats.get(e.get("entity_id"), 0) or 0)) for e in live_en)
        eot_auto = ce.get_player_status_amount(player, "PLATING") if isinstance(player, dict) else 0
        raw_unblk = max(0, inc + int(hand_status_dmg or 0) - (int(effective_block or 0) + eot_auto))
        buf = ce.get_player_status_amount(player, "BUFFER") if isinstance(player, dict) else 0
        if buf > 0 and raw_unblk > 0:
            # Estimate Buffer absorbing largest single hit event(s)
            hits_ev: List[int] = []
            for e in live_en:
                th = max(0, int(enemy_threats.get(e.get("entity_id"), 0) or 0))
                if th > 0:
                    hs, ph = _enemy_hits_and_per_hit(e, th, ce)
                    hits_ev.extend([ph] * hs)
            rem_b = int(effective_block or 0) + eot_auto
            rem_buf = int(buf)
            adj_u = 0
            for h_val in hits_ev:
                ab = min(rem_b, h_val)
                rem_b -= ab
                rem_h = h_val - ab
                if rem_h > 0:
                    if rem_buf > 0:
                        rem_buf -= 1
                    else:
                        adj_u += rem_h
            raw_unblk = adj_u + int(hand_status_dmg or 0)
        return {"score": -raw_unblk * 15.0, "unblk": raw_unblk, "all_dead": False, "kills": 0, "dmg": 0}
    det: Dict[str, Any] = {}
    try:
        ce.beam_search_best_turn_action(
            hand=hand,
            energy=energy,
            stars=stars,
            player=player,
            alive_enemies=live_en,
            enemy_threats=dict(enemy_threats),
            enemy_priority_fn=enemy_priority_fn,
            is_minion_fn=is_minion_fn,
            effective_block=effective_block,
            hand_status_dmg=hand_status_dmg,
            orbs=orbs,
            orb_empty_slots=orb_empty_slots,
            round_num=round_num,
            is_dps_race=is_dps_race,
            has_enrage=has_enrage_enemy,
            acceptable_chip=2,
            has_fogmog_alive=has_fogmog_alive,
            session_cache=None,
            state_bucket=None,
            _out_details=det,
            max_cards_to_play=rem_card_plays_pot,
            combat_state=combat_state,
            _disable_crn=True,
        )
    except Exception:
        inc = sum(max(0, int(enemy_threats.get(e.get("entity_id"), 0) or 0)) for e in live_en)
        return {"score": 0.0, "unblk": max(0, inc - effective_block), "all_dead": False, "kills": 0, "dmg": 0}

    unblk = int(det.get("best_unblocked", det.get("init_unblk", 0)) or 0)
    score = float(det.get("best_score", 0.0) or 0.0)
    all_dead = bool(det.get("has_guaranteed_lethal", False))
    kills = int(det.get("best_non_minion_kills", 0) or 0)
    dmg = int(det.get("best_total_dmg", 0) or 0)
    return {"score": score, "unblk": unblk, "all_dead": all_dead, "kills": kills, "dmg": dmg}


def choose_combat_potion_dbeam(
    *,
    state: Dict[str, Any],
    player: Dict[str, Any],
    alive_enemies: List[Dict[str, Any]],
    attack_target: Optional[Dict[str, Any]],
    target_id: Optional[Any],
    hand: List[Dict[str, Any]],
    energy: int,
    stars: int,
    unblocked: int,
    effective_block: int,
    hand_status_dmg: int,
    round_num: int,
    is_dps_race: bool,
    has_enrage_enemy: bool,
    has_fogmog_alive: bool,
    allow_proactive_potions: bool,
    enemy_priority_fn: Any,
    is_minion_fn: Any,
    enemy_threats: Dict[Any, int],
    enemy_will_die_before_attack_fn: Any,
    potions: List[Dict[str, Any]],
    orbs: Any,
    orb_empty_slots: int,
    rem_card_plays_pot: Optional[int],
    playable_hand_block: int,
    effective_unblocked_after_hand: int,
    is_strict_lethal_incoming: bool,
    is_near_lethal_incoming: bool,
    is_emergency: bool,
    enemy_already_doomed_post_attack_fn: Any,
    ce: Any,
) -> Optional[Tuple[Dict[str, Any], Optional[Any], str]]:
    """
    Evaluates all combat-usable potions via ΔBeam + multi-turn scaling vs unified
    cross-floor Reservation Price.
    Returns `(chosen_potion, chosen_target_entity_id, reason_str)` or `None`.
    """
    if not potions or not alive_enemies:
        return None
    if (not allow_proactive_potions) and (not is_emergency):
        return None

    hp = max(1, int(player.get("hp") or 1))
    max_hp = max(1, int(player.get("max_hp") or 75))
    hp_pct = hp / max_hp
    missing_hp = max(0, max_hp - hp)
    block = int(player.get("block") or 0)
    character = str(player.get("character") or ce.run_history.get("character", "") or "")
    char_low = character.lower()
    stype = str(state.get("screen_type") or state.get("state_type") or "").lower()
    floor_num = int(state.get("floor") or (state.get("run") or {}).get("floor") or ce.run_history.get("floor", 1) or 1)
    act_num = int(state.get("act") or (state.get("run") or {}).get("act") or ce.run_history.get("act") or 0)
    is_final_boss = (act_num >= 3 or floor_num >= 45) and stype == "boss"
    is_high_stakes = stype in ("elite", "boss")
    max_potions = int(player.get("max_potion_slots") or 3)
    potions_full = len(potions) >= max_potions

    has_delicate_frond = ce.player_has_relic(player, "DELICATE_FROND")
    has_sozu = ce.player_has_relic(player, "SOZU")
    has_white_beast = ce.player_has_relic(player, "WHITE_BEAST_STATUE")
    has_petrified_toad = ce.player_has_relic(player, "PETRIFIED_TOAD")
    has_reptile_trinket = ce.player_has_relic(player, "REPTILE_TRINKET")
    has_belt_buckle = ce.player_has_relic(player, "BELT_BUCKLE")
    has_krane = ce.player_has_relic(player, "PAPER_KRANE")
    has_snecko_skull = ce.player_has_relic(player, "SNECKO_SKULL")
    no_draw_active = (ce.get_player_status_amount(player, "NO_DRAW") > 0) or ce.player_has_relic(player, "FIDDLE")

    all_deck_cards = list(hand or []) + list(player.get("draw_pile") or []) + list(player.get("discard_pile") or [])
    has_alchemize = any(
        isinstance(c, dict) and ce._norm_card_id(c.get("id")) == "ALCHEMIZE"
        for c in all_deck_cards
    )
    is_near_boss = (
        ce.monster_engine.compute_act_relative_floor(floor_num, act=act_num or ce.run_history.get("act")) >= 11
    ) or bool(ce.run_history.get("next_node_is_boss", False))

    usable_pots = [p for p in potions if isinstance(p, dict) and p.get("can_use_in_combat", True)]
    if not usable_pots:
        return None
    # Belt Buckle triggers when drinking the LAST potion in the entire belt (total len(potions) == 1)
    triggers_belt_buckle_on_use = bool(has_belt_buckle and len(potions) == 1)

    # Fast-path latency guard:
    # 1) Never burn potions in a 0-unblocked Monster hallway (unless Delicate Frond, Belt Buckle last-potion, or Petrified Toad free Rock).
    has_free_toad_rock = bool(has_petrified_toad and any(_norm_pot_id(p) == "POTION_SHAPED_ROCK" for p in usable_pots))
    if (
        (not is_high_stakes)
        and effective_unblocked_after_hand <= 0
        and unblocked <= 0
        and (not is_emergency)
        and (not has_delicate_frond)
        and (not triggers_belt_buckle_on_use)
        and (not has_free_toad_rock)
    ):
        return None
    # 2) Mid-turn after playing cards: only re-run full ΔBeam if facing emergency, holding Fortifier with block>=6,
    #    or holding energy/draw/heal/star potions that unlock further plays at low energy.
    cards_played_now = max(0, int(player.get("cards_played_this_turn") or 0))
    if cards_played_now > 0 and not is_emergency:
        _mid_ids = {_norm_pot_id(p) for p in usable_pots}
        _has_mid_trigger = (
            ("FORTIFIER" in _mid_ids and block >= 6 and unblocked > 2)
            or (is_high_stakes and energy == 0 and bool(_mid_ids & {"ENERGY_POTION", "RADIANT_TINCTURE", "CURE_ALL", "STAR_POTION", "ENTROPIC_BREW"}))
        )
        if not _has_mid_trigger:
            return None

    # Baseline pure-Beam evaluation once
    base_res = _eval_beam_snapshot(
        hand=hand,
        energy=energy,
        stars=stars,
        player=player,
        alive_enemies=alive_enemies,
        enemy_threats=enemy_threats,
        enemy_priority_fn=enemy_priority_fn,
        is_minion_fn=is_minion_fn,
        effective_block=effective_block,
        hand_status_dmg=hand_status_dmg,
        orbs=orbs,
        orb_empty_slots=orb_empty_slots,
        round_num=round_num,
        is_dps_race=is_dps_race,
        has_enrage_enemy=has_enrage_enemy,
        has_fogmog_alive=has_fogmog_alive,
        rem_card_plays_pot=rem_card_plays_pot,
        combat_state=state,
        ce=ce,
    )
    if base_res["all_dead"]:
        return None

    base_unblk = base_res["unblk"]
    # Tighten strict lethal check with baseline Beam
    eff_unblk_now = min(effective_unblocked_after_hand, base_unblk) if any(isinstance(c, dict) and c.get("can_play") for c in hand) else effective_unblocked_after_hand
    strict_lethal_now = (eff_unblk_now >= hp) or is_strict_lethal_incoming
    near_lethal_now = (eff_unblk_now >= max(1, hp - 4)) or is_near_lethal_incoming

    est_rem_turns = _estimate_remaining_turns(alive_enemies, stype, round_num, ce)
    future_turns = max(0.0, est_rem_turns - 1.0)
    atk_dens, blk_dens, strike_dens = _deck_attack_and_block_density(player, hand, ce)
    total_enemy_hp = sum(max(0, int(e.get("hp") or 0) + int(e.get("block") or 0)) for e in alive_enemies)
    total_cur_threat = sum(max(0, int(enemy_threats.get(e.get("entity_id"), 0) or 0)) for e in alive_enemies)

    # HP urgency multiplier (higher when low HP or near-lethal)
    if near_lethal_now or (hp - base_unblk) <= 5:
        hp_urg = 2.25
    elif hp - base_unblk <= 12 or hp_pct <= 0.35:
        hp_urg = 1.65
    elif hp_pct <= 0.58:
        hp_urg = 1.25
    else:
        hp_urg = 1.0

    # Collect candidate decisions: (is_lethal_save, net_hp_equiv, -res_cost, total_hp_equiv, pot, target_eid, reason)
    best_choice: Optional[Tuple[int, float, float, float, Dict[str, Any], Optional[Any], str]] = None

    for pot in usable_pots:
        pid = _norm_pot_id(pot)
        pname = str(pot.get("name") or pid).lower()
        pdesc = str(pot.get("description") or "").lower()
        pot_q = int(ce.evaluate_potion_quality(pot, character))
        is_frond_protected = ce._is_delicate_frond_protected_potion(pot, player=player, character=character)
        frond_expendable = bool(has_delicate_frond and not is_frond_protected and not is_final_boss)

        # === HARD SAFETY GUARDS (STS2 v0.115.0 native invariants) ===
        if pid in ("FAIRY_IN_A_BOTTLE", "DEPRECATED_POTION", "MOCK_DISCARD_AND_ADD_SHIVS_POTION") or "fairy" in pname or "revive" in pdesc:
            continue
        if pid == "FOUL_POTION" or "foul" in pname:
            # Worth 100G at Merchant + deals 12 self-damage: ONLY strict lethal save where hp > 12!
            if (not is_strict_lethal_incoming) or (base_unblk < hp) or hp <= 12:
                continue
        if pid == "FRUIT_JUICE":
            # Out-of-combat safe; only drink mid-combat if Belt Buckle triggers +2 Dex or emergency +5 HP saves lethal!
            if not (triggers_belt_buckle_on_use and future_turns >= 2.5) and not (strict_lethal_now and (hp + 5) > base_unblk):
                continue
        if pid == "ENTROPIC_BREW":
            empty_slots = max(0, max_potions - len(potions) + 1)
            if empty_slots < 2 and not strict_lethal_now:
                continue
            if not is_emergency and not is_high_stakes and not frond_expendable:
                continue
        if pid == "AMBERGRIS":
            if not is_emergency and stype != "boss":
                continue
        if pid in ("POTION_OF_CAPACITY", "FOCUS_POTION", "ESSENCE_OF_DARKNESS") and "defect" not in char_low and not orbs:
            continue
        if pid == "STAR_POTION" and "regent" not in char_low and not any(ce.get_card_star_cost(c) > 0 for c in hand):
            continue
        if pid == "BONE_BREW" and "necrobinder" not in char_low:
            continue
        if pid == "FORTIFIER":
            # Never triple 0/tiny block; wait if hand still has Block cards that will yield far more Block before tripling!
            if block < 6 or unblocked <= 2:
                continue
            if (
                playable_hand_block >= 5
                and (block * 3) < (unblocked + block)
                and (rem_card_plays_pot is None or rem_card_plays_pot >= 2)
                and not strict_lethal_now
            ):
                continue
        if pid in ("SWIFT_POTION", "GLOWWATER_POTION", "SNECKO_OIL", "GAMBLERS_BREW", "CLARITY") and no_draw_active:
            continue
        if pid == "SWIFT_POTION" and len(hand) >= 7:
            continue
        if pid == "GLOWWATER_POTION":
            if not (
                (is_emergency or (eff_unblk_now >= 18 and hp_pct <= 0.65) or eff_unblk_now >= max(12, hp // 3))
                and playable_hand_block < unblocked
                and (len(hand) >= 2 or unblocked >= hp - 4)
            ):
                continue
        if pid == "SNECKO_OIL":
            if eff_unblk_now <= 0 and not strict_lethal_now:
                continue
            if len(hand) >= 7 and not strict_lethal_now:
                continue
            if not is_emergency:
                if is_high_stakes:
                    if not ((round_num <= 2 and energy >= 2 and len(hand) <= 5) or (eff_unblk_now >= 12 and len(hand) <= 5)):
                        continue
                elif not (potions_full and eff_unblk_now >= 14 and len(hand) <= 4):
                    continue
        if pid == "STABLE_SERUM":
            if strict_lethal_now or eff_unblk_now <= 0:
                continue
            ret_cnt = sum(
                1 for c in hand
                if isinstance(c, dict)
                and not ce.is_status_or_curse_id(c.get("id", ""), c.get("type", ""))
                and "retain" not in str(c.get("description") or "").lower()
            )
            if ret_cnt < 2:
                continue
            if is_high_stakes:
                if not ((round_num <= 2 and energy <= 1) or (potions_full and ret_cnt >= 3)):
                    continue
            elif not (potions_full and ret_cnt >= 3):
                continue
        if pid == "LIQUID_MEMORIES":
            disc_pile = list(player.get("discard_pile") or [])
            if not disc_pile or round_num <= 1:
                continue
        if pid == "DROPLET_OF_PRECOGNITION":
            if not (player.get("draw_pile") or []):
                continue
        if pid == "WEAK_POTION" and unblocked <= 0 and not is_emergency:
            continue
        if pid == "FLEX_POTION":
            nm_alive = [e for e in alive_enemies if not ce.is_minion_enemy(e)] or alive_enemies
            if nm_alive and all(ce.get_enemy_status_amount(e, "SLIPPERY") > 0 and int(e.get("hp") or 0) > 1 for e in nm_alive):
                continue
        if pid == "REGEN_POTION":
            regen_lethal_save = (eff_unblk_now >= hp and eff_unblk_now < hp + 5)
            expected_long = (
                stype == "boss"
                or (stype == "elite" and total_enemy_hp >= 55)
                or (total_enemy_hp >= 45 and round_num <= 2)
                or (has_delicate_frond and total_enemy_hp >= 22 and round_num <= 3)
            )
            min_miss = 10 if has_delicate_frond else 12
            if not regen_lethal_save and (missing_hp < min_miss or not expected_long):
                continue
        if pid == "BLOOD_POTION":
            min_miss_b = max(10, int(max_hp * 0.16)) if has_delicate_frond else max(12, int(max_hp * 0.22))
            if not strict_lethal_now and (missing_hp < min_miss_b or (not has_delicate_frond and hp_pct > 0.65)):
                continue

        # Compute Reservation Price for this potion in HP-equivalent units
        res_hp = compute_reservation_hp_cost(
            pot,
            pot_q,
            stype=stype,
            act_num=act_num,
            floor_num=floor_num,
            hp_pct=hp_pct,
            potions_full=potions_full,
            has_delicate_frond=has_delicate_frond,
            is_frond_protected=is_frond_protected,
            has_sozu=has_sozu,
            has_white_beast=has_white_beast,
            has_petrified_toad=has_petrified_toad,
            has_alchemize=has_alchemize,
            is_near_boss=is_near_boss,
            is_final_boss=is_final_boss,
        )
        # Belt Buckle discount: emptying our final slot permanently unlocks +2 Dexterity!
        belt_buckle_mt_hp = (future_turns * 2.8 * max(0.5, blk_dens * 2.0)) if triggers_belt_buckle_on_use else 0.0

        # Candidate targets: [None] for Self/AoE potions, up to 2 targets for AnyEnemy potions
        if pid in _ENEMY_POTION_EFFECTS:
            es = _ENEMY_POTION_EFFECTS[pid]
            cand_targets = _select_candidate_targets(pid, es, alive_enemies, enemy_threats, attack_target, ce)
        elif pot.get("target_type") == "AnyEnemy":
            cand_targets = [attack_target]
        else:
            cand_targets = [None]

        for tgt_en in cand_targets:
            tgt_eid = tgt_en.get("entity_id") if isinstance(tgt_en, dict) else None
            # Single-hit damage potion vs SLIPPERY guard
            if pid in ("FIRE_POTION", "POTION_SHAPED_ROCK") and isinstance(tgt_en, dict):
                if ce.get_enemy_status_amount(tgt_en, "SLIPPERY") > 0 and int(tgt_en.get("hp") or 0) > 1:
                    continue

            # Clone combat state for ΔBeam simulation
            c_player = _clone_player_for_sim(player)
            c_hand = [dict(c) for c in hand]
            c_energy = int(energy)
            c_stars = int(stars)
            c_eff_blk = int(effective_block)
            c_enemies = [dict(e) for e in alive_enemies]
            c_threats = dict(enemy_threats)
            c_orbs = [dict(o) for o in (orbs or [])]
            c_orb_empty = int(orb_empty_slots)
            need_beam = False
            multiturn_hp = belt_buckle_mt_hp
            special_hp = 0.0
            heal_amt = 0
            self_dmg_pot = 0

            # Relic synergy #1: Reptile Trinket (+3 Strength this turn on ANY potion use!)
            if has_reptile_trinket:
                c_player["_sim_str_delta"] = int(c_player.get("_sim_str_delta") or 0) + 3
                need_beam = True
            # Relic synergy #2: Belt Buckle (+2 Dexterity immediately on last potion!)
            if triggers_belt_buckle_on_use:
                c_player["_sim_dex_delta"] = int(c_player.get("_sim_dex_delta") or 0) + 2
                need_beam = True

            # Apply exact potion mechanics
            if pid in _SELF_BUFF_POTION_EFFECTS:
                sp = _SELF_BUFF_POTION_EFFECTS[pid]
                if sp.get("block"):
                    add_b = int(sp["block"])
                    c_player["block"] = int(c_player.get("block") or 0) + add_b
                    c_eff_blk += add_b
                    need_beam = True
                if sp.get("next_turn_block"):
                    multiturn_hp += min(1.0, future_turns) * 5.2
                if sp.get("triple_block"):
                    add_b = int(c_player.get("block") or 0) * 2
                    c_player["block"] = int(c_player.get("block") or 0) + add_b
                    c_eff_blk += add_b
                    need_beam = True
                if sp.get("energy"):
                    c_energy += int(sp["energy"])
                    # Mark cards that become playable with extra energy
                    for cc in c_hand:
                        if not cc.get("can_play") and not ce.is_status_or_curse_id(cc.get("id", ""), cc.get("type", "")):
                            if ce.get_card_energy_cost(cc, c_energy) <= c_energy and ce.get_card_star_cost(cc) <= c_stars:
                                cc["can_play"] = True
                    need_beam = True
                if sp.get("radiance"):
                    multiturn_hp += min(3.0, future_turns) * 3.0
                if sp.get("draw"):
                    if not no_draw_active:
                        special_hp += float(sp["draw"]) * (2.2 if c_energy >= 1 else 0.7)
                if sp.get("stars"):
                    c_stars += int(sp["stars"])
                    for cc in c_hand:
                        if not cc.get("can_play") and not ce.is_status_or_curse_id(cc.get("id", ""), cc.get("type", "")):
                            if ce.get_card_energy_cost(cc, c_energy) <= c_energy and ce.get_card_star_cost(cc) <= c_stars:
                                cc["can_play"] = True
                    # Stars persist across turns in STS2! Credit persistent value if deck has Star spenders.
                    has_star_spender = any(isinstance(dc, dict) and ce.get_card_star_cost(dc) > 0 for dc in all_deck_cards)
                    if has_star_spender:
                        multiturn_hp += min(3.0, future_turns) * 2.2
                    need_beam = True
                if sp.get("status"):
                    st_id, st_amt = sp["status"]
                    st_n = int(st_amt)
                    if st_id == "STRENGTH_POWER":
                        c_player["_sim_str_delta"] = int(c_player.get("_sim_str_delta") or 0) + st_n
                    elif st_id == "DEXTERITY_POWER":
                        c_player["_sim_dex_delta"] = int(c_player.get("_sim_dex_delta") or 0) + st_n
                    elif st_id == "FOCUS_POWER":
                        c_player["_sim_focus_delta"] = int(c_player.get("_sim_focus_delta") or 0) + st_n
                    elif st_id == "AIM_POWER":
                        c_player["_sim_aim_delta"] = int(c_player.get("_sim_aim_delta") or 0) + st_n
                        # Aim (+21) persists across turns until consumed by a Shoot card on Fool!
                        has_shoot_in_hand = any(isinstance(cc, dict) and ce._card_shoots_arrow(cc) for cc in c_hand)
                        if not has_shoot_in_hand and ("fool" in char_low or any(isinstance(dc, dict) and ce._card_shoots_arrow(dc) for dc in all_deck_cards)):
                            multiturn_hp += min(3.5, future_turns) * 2.6
                    else:
                        c_player["status"] = _add_status(c_player["status"], st_id, st_n)
                    if sp.get("gigantification"):
                        c_player["_sim_gigantification_unbaked"] = True
                        # Gigantification persists across turns until next Attack (sts2.dll IL verified)!
                        multiturn_hp += min(3.0, future_turns) * 2.0
                    need_beam = True
                if sp.get("multi_status"):
                    for st_id, st_amt in sp["multi_status"]:
                        st_n = int(st_amt)
                        if st_id == "STRENGTH_POWER":
                            c_player["_sim_str_delta"] = int(c_player.get("_sim_str_delta") or 0) + st_n
                        elif st_id == "DEXTERITY_POWER":
                            c_player["_sim_dex_delta"] = int(c_player.get("_sim_dex_delta") or 0) + st_n
                        elif st_id == "FOCUS_POWER":
                            c_player["_sim_focus_delta"] = int(c_player.get("_sim_focus_delta") or 0) + st_n
                        else:
                            c_player["status"] = _add_status(c_player["status"], st_id, st_n)
                    need_beam = True
                if sp.get("perm_str"):
                    multiturn_hp += future_turns * float(sp["perm_str"]) * 1.45 * max(0.6, atk_dens * 2.1)
                if sp.get("perm_dex"):
                    multiturn_hp += future_turns * float(sp["perm_dex"]) * 1.75 * max(0.6, blk_dens * 2.1)
                if sp.get("perm_focus"):
                    orb_factor = 1.25 if (c_orbs or "defect" in char_low) else 0.0
                    multiturn_hp += future_turns * float(sp["perm_focus"]) * 2.25 * orb_factor
                if sp.get("plating"):
                    # Turn-0 plating is simulated directly inside Beam's EOT auto-block; add decayed future turns
                    p_amt = int(sp["plating"])
                    fut_p = sum(max(0, p_amt - k) for k in range(1, min(p_amt, int(future_turns) + 1)))
                    multiturn_hp += fut_p * 0.65
                if sp.get("thorns"):
                    multiturn_hp += future_turns * max(1.0, len(alive_enemies) * 1.2) * 1.35
                if sp.get("intangible"):
                    for en in c_enemies:
                        eid = en.get("entity_id")
                        th = int(c_threats.get(eid, 0) or 0)
                        if th > 0:
                            hits, per_h = _enemy_hits_and_per_hit(en, th, ce)
                            c_threats[eid] = min(1, per_h) * hits
                    need_beam = True
                if sp.get("summon"):
                    add_o = int(sp["summon"])
                    c_player["osty_hp"] = int(c_player.get("osty_hp") or 0) + add_o
                    c_player["osty_max_hp"] = max(int(c_player.get("osty_max_hp") or 0), c_player["osty_hp"])
                    c_player["osty_alive"] = True
                    c_eff_blk += add_o
                    # Osty +15 HP persists as a permanent 15-HP shield + +15 Osty attack scaling across turns!
                    multiturn_hp += 6.5 + min(4.0, future_turns) * 1.6
                    need_beam = True
                if sp.get("forge"):
                    # Forges 15 into Sovereign Blade (+15 permanent damage every time Sovereign Blade is played!)
                    has_sb = any(ce._norm_card_id(cc.get("id")) == "SOVEREIGN_BLADE" for cc in c_hand)
                    if has_sb:
                        special_hp += 6.5 + min(5.0, future_turns) * 2.2
                    else:
                        special_hp += 4.5 + min(5.0, future_turns) * 2.2
                if sp.get("ritual"):
                    # Quadratic scaling over remaining turns: 1 + 2 + ... + T strength
                    t_r = min(7.0, future_turns)
                    multiturn_hp += 0.5 * t_r * (t_r + 1.0) * 1.35 * max(0.6, atk_dens * 2.0)
                if sp.get("soldiers_stew"):
                    for cc in c_hand:
                        if "strike" in str(cc.get("name") or "").lower() or "STRIKE" in str(cc.get("id") or "").upper():
                            cc["replay_count"] = int(cc.get("replay_count") or 0) + 1
                    need_beam = True
                    multiturn_hp += future_turns * max(0.18, strike_dens) * 10.5
                if sp.get("add_shivs_upg"):
                    space = max(0, 10 - len(c_hand))
                    n_add = min(int(sp["add_shivs_upg"]), space)
                    for k in range(n_add):
                        c_hand.append({
                            "index": 100 + k,
                            "id": "SHIV",
                            "name": "Shiv+",
                            "type": "Attack",
                            "cost": "0",
                            "star_cost": 0,
                            "can_play": True,
                            "is_upgraded": True,
                            "target_type": "AnyEnemy",
                            "description": "Deal 6 damage. Exhaust.",
                        })
                    need_beam = True
                if sp.get("add_souls"):
                    special_hp += (5.5 if (not no_draw_active and c_energy >= 1) else 2.0)
                if sp.get("orb_slots"):
                    multiturn_hp += future_turns * 3.8
                if sp.get("channel_dark_all"):
                    slots = max(1, int(c_player.get("orb_slots") or (len(c_orbs) + c_orb_empty) or 3))
                    multiturn_hp += 3.0 + min(5.5, future_turns) * slots * 1.75
                if sp.get("upgrade_hand"):
                    unupg = [
                        c for c in c_hand
                        if isinstance(c, dict)
                        and not c.get("is_upgraded")
                        and not ce.is_status_or_curse_id(c.get("id", ""), c.get("type", ""))
                    ]
                    if len(unupg) >= 2:
                        special_hp += len(unupg) * (1.2 + 0.55 * min(5.0, future_turns))
                if sp.get("regen"):
                    # Heals 5 + 4 + 3 + 2 + 1 over 5 turns
                    turns_h = min(5, max(1, int(round(est_rem_turns))))
                    est_heal = min(missing_hp, sum(5 - k for k in range(turns_h)))
                    heal_amt = 5 if (eff_unblk_now >= hp and eff_unblk_now < hp + 5) else 0
                    special_hp += est_heal * 0.95 * hp_urg
                if sp.get("heal_pct"):
                    heal_amt = max(1, int(max_hp * float(sp["heal_pct"])))
                    eff_heal = min(missing_hp, heal_amt)
                    special_hp += eff_heal * 1.0 * hp_urg
                    if sp.get("extra_turn"):
                        special_hp += 14.0 + min(12.0, total_cur_threat * 0.4)
                if sp.get("heal_flat"):
                    heal_amt = int(sp["heal_flat"])
                    special_hp += min(missing_hp, heal_amt) * 1.0 + 3.0

            elif pid in _ENEMY_POTION_EFFECTS:
                es = _ENEMY_POTION_EFFECTS[pid]
                if es.get("self_dmg"):
                    self_dmg_pot = int(es["self_dmg"])
                affected = c_enemies if es.get("aoe") else [e for e in c_enemies if e.get("entity_id") == tgt_eid]
                any_eff = False
                for en in affected:
                    eid = en.get("entity_id")
                    if es.get("dmg"):
                        died = _apply_potion_dmg_to_enemy_dict(
                            en, int(es["dmg"]), get_enemy_status_amount=ce.get_enemy_status_amount, single_hit=True
                        )
                        if died:
                            c_threats[eid] = 0
                        any_eff = True
                    if es.get("poison"):
                        p_add = int(es["poison"]) + (1 if has_snecko_skull else 0)
                        if _apply_debuff_to_enemy_dict(en, "POISON_POWER", p_add, get_enemy_status_amount=ce.get_enemy_status_amount):
                            any_eff = True
                            # Multi-turn poison ticks
                            multiturn_hp += min(4.0, future_turns) * max(1.0, p_add * 0.35)
                    if es.get("doom"):
                        if _apply_debuff_to_enemy_dict(en, "DOOM_POWER", int(es["doom"]), get_enemy_status_amount=ce.get_enemy_status_amount):
                            any_eff = True
                    if es.get("demise"):
                        if _apply_debuff_to_enemy_dict(en, "DEMISE_POWER", int(es["demise"]), get_enemy_status_amount=ce.get_enemy_status_amount):
                            any_eff = True
                            multiturn_hp += future_turns * 9.0 * 0.24
                    if es.get("vuln"):
                        if _apply_debuff_to_enemy_dict(en, "VULNERABLE_POWER", int(es["vuln"]), get_enemy_status_amount=ce.get_enemy_status_amount):
                            any_eff = True
                            multiturn_hp += min(float(es["vuln"]) - 1.0, future_turns) * 2.2
                    if es.get("weak"):
                        was_weak_pre = ce.enemy_has_status(en, "WEAK")
                        if _apply_debuff_to_enemy_dict(en, "WEAK_POWER", int(es["weak"]), get_enemy_status_amount=ce.get_enemy_status_amount):
                            if not was_weak_pre:
                                cur_t = int(c_threats.get(eid, 0) or 0)
                                hits_w, per_w = _enemy_hits_and_per_hit(en, cur_t, ce)
                                weak_m = 0.60 if has_krane else 0.75
                                c_threats[eid] = max(0, int(per_w * weak_m)) * hits_w
                            any_eff = True
                            multiturn_hp += min(float(es["weak"]) - 1.0, future_turns) * 2.0
                    if es.get("shrink"):
                        if _apply_debuff_to_enemy_dict(en, "SHRINK_POWER", int(es["shrink"]), get_enemy_status_amount=ce.get_enemy_status_amount):
                            cur_t = int(c_threats.get(eid, 0) or 0)
                            c_threats[eid] = int(cur_t * 0.70)
                            any_eff = True
                            est_avg_dmg = max(12.0 if stype == "boss" else 9.0, float(cur_t) * 0.8)
                            multiturn_hp += min(3.0, future_turns) * est_avg_dmg * 0.30 * 0.80
                    if es.get("shackle"):
                        if ce.get_enemy_status_amount(en, "ARTIFACT") == 0:
                            cur_t = int(c_threats.get(eid, 0) or 0)
                            if cur_t > 0:
                                hits, per_h = _enemy_hits_and_per_hit(en, cur_t, ce)
                                c_threats[eid] = max(0, per_h - int(es["shackle"])) * hits
                                any_eff = True
                if any_eff:
                    need_beam = True

            elif pid == "TOUCH_OF_INSANITY":
                # Simulate making the highest-cost non-curse card in hand free (0E) this combat!
                best_i = -1
                best_c = 0
                for idx_h, cc in enumerate(c_hand):
                    if not isinstance(cc, dict) or ce.is_status_or_curse_id(cc.get("id", ""), cc.get("type", "")):
                        continue
                    cc_cost = ce.get_card_energy_cost(cc, c_energy)
                    if cc_cost >= 2 and cc_cost > best_c:
                        best_c = cc_cost
                        best_i = idx_h
                if best_i >= 0:
                    c_hand[best_i] = dict(c_hand[best_i])
                    c_hand[best_i]["cost"] = "0"
                    c_hand[best_i]["can_play"] = True
                    need_beam = True
                    multiturn_hp += min(3.0, future_turns) * best_c * 1.3
                elif not is_emergency:
                    continue

            elif pid in ("LIQUID_MEMORIES", "DROPLET_OF_PRECOGNITION"):
                pile_src = list(player.get("discard_pile") or []) if pid == "LIQUID_MEMORIES" else list(player.get("draw_pile") or [])
                free_flag = (pid == "LIQUID_MEMORIES")
                best_cand_card = None
                best_cand_sc = -1e9
                for dc in pile_src:
                    if not isinstance(dc, dict) or ce.is_status_or_curse_id(dc.get("id", ""), dc.get("type", "")):
                        continue
                    dc_e = 0 if free_flag else ce.get_card_energy_cost(dc, c_energy)
                    dc_s = ce.get_card_star_cost(dc)
                    if dc_e > c_energy or dc_s > c_stars:
                        continue
                    dc_eval = dict(dc)
                    if free_flag:
                        dc_eval["cost"] = "0"
                    sc = float(ce._score_live_pile_card(dc_eval, c_energy, c_stars, eff_unblk_now, player, alive_enemies, orbs=orbs))
                    if sc > best_cand_sc:
                        best_cand_sc = sc
                        best_cand_card = dc_eval
                if best_cand_card is not None and len(c_hand) < 10:
                    best_cand_card["index"] = 110
                    best_cand_card["can_play"] = True
                    c_hand.append(best_cand_card)
                    need_beam = True

            elif pid == "CLARITY":
                multiturn_hp += min(3.0, future_turns) * 2.6
                special_hp += (2.4 if c_energy >= 1 else 0.6)

            elif pid == "SWIFT_POTION":
                if c_energy >= 1 or is_emergency:
                    special_hp += (6.5 if is_emergency else (4.2 + 1.4 * min(3, c_energy))) * (1.2 if eff_unblk_now >= 10 else 0.85)

            elif pid == "GAMBLERS_BREW":
                if is_emergency and eff_unblk_now >= 10:
                    special_hp += min(16.0, eff_unblk_now * 0.65)
                elif is_high_stakes and eff_unblk_now >= 14 and playable_hand_block < unblocked:
                    special_hp += 8.5

            elif pid in _CARD_GEN_POTION_IDS:
                if pid == "POWER_POTION":
                    special_hp += (4.5 + min(6.0, max(future_turns, 2.5 if is_high_stakes else future_turns)) * 2.1) if (is_high_stakes or frond_expendable or is_emergency) else 3.0
                elif pid == "OROBIC_ACID":
                    special_hp += 7.5 + min(5.0, future_turns) * 1.8
                elif pid in ("BOTTLED_SONG", "COSMIC_CONCOCTION", "CRYSTALLINE_EUPHORIA"):
                    special_hp += 6.5 + min(4.0, future_turns) * 1.2
                else:
                    # Attack / Skill / Colorless Potion (free to play this turn)
                    if eff_unblk_now >= 8 or is_high_stakes or potions_full or frond_expendable:
                        special_hp += (6.5 if (is_high_stakes or eff_unblk_now >= 8) else 4.5) + (1.5 if is_dps_race else 0.0)

            elif pid in ("DISTILLED_CHAOS", "BOTTLED_POTENTIAL", "GLOWWATER_POTION", "SNECKO_OIL", "STABLE_SERUM", "ASHWATER", "ENTROPIC_BREW"):
                if pid == "GLOWWATER_POTION":
                    special_hp += max(14.0, eff_unblk_now * 0.75)
                elif pid == "ENTROPIC_BREW":
                    empty_slots = max(1, max_potions - len(potions) + 1)
                    special_hp += empty_slots * (9.5 if is_high_stakes else 5.0)
                elif pid == "DISTILLED_CHAOS":
                    special_hp += 8.0 + (2.5 if is_high_stakes else 0.0)
                elif pid == "BOTTLED_POTENTIAL":
                    if is_emergency or (eff_unblk_now >= 14 and playable_hand_block < unblocked):
                        special_hp += 11.0
                elif pid == "SNECKO_OIL":
                    special_hp += 10.0 if is_emergency else 8.0
                elif pid == "STABLE_SERUM":
                    special_hp += 7.5
                elif pid == "ASHWATER":
                    bad_in_hand = sum(
                        1 for c in c_hand
                        if isinstance(c, dict) and ce.is_status_or_curse_id(c.get("id", ""), c.get("type", ""))
                    )
                    if bad_in_hand >= 2:
                        special_hp += bad_in_hand * 3.5

            # Run ΔBeam if combat state changed!
            if need_beam:
                post_res = _eval_beam_snapshot(
                    hand=c_hand,
                    energy=c_energy,
                    stars=c_stars,
                    player=c_player,
                    alive_enemies=c_enemies,
                    enemy_threats=c_threats,
                    enemy_priority_fn=enemy_priority_fn,
                    is_minion_fn=is_minion_fn,
                    effective_block=c_eff_blk,
                    hand_status_dmg=hand_status_dmg,
                    orbs=c_orbs,
                    orb_empty_slots=c_orb_empty,
                    round_num=round_num,
                    is_dps_race=is_dps_race,
                    has_enrage_enemy=has_enrage_enemy,
                    has_fogmog_alive=has_fogmog_alive,
                    rem_card_plays_pot=rem_card_plays_pot,
                    combat_state=state,
                    ce=ce,
                )
            else:
                post_res = base_res

            post_unblk = post_res["unblk"] + self_dmg_pot
            eff_hp_after_pot = min(max_hp, hp + heal_amt)
            lethal_saved = bool(base_unblk >= hp and post_unblk < eff_hp_after_pot)
            # Also treat healing / draw / rescue potions as emergency saves when strictly facing lethal
            if (not lethal_saved) and strict_lethal_now and pid in ("GLOWWATER_POTION", "SWIFT_POTION", "GAMBLERS_BREW", "BOTTLED_POTENTIAL", "SNECKO_OIL", "ENTROPIC_BREW", "AMBERGRIS"):
                lethal_saved = True

            # Under allow_proactive_potions=False, ONLY fire if emergency AND potion meaningfully saves HP / kills threat / heals!
            delta_unblk = max(0, base_unblk - post_unblk)
            delta_kills = max(0, post_res["kills"] - base_res["kills"])
            lethal_created = bool(post_res["all_dead"] and not base_res["all_dead"])
            delta_dmg = max(0, post_res["dmg"] - base_res["dmg"])
            # Also account for direct potion damage removed from enemy HP/block before Beam ran
            if pid in _ENEMY_POTION_EFFECTS and _ENEMY_POTION_EFFECTS[pid].get("dmg"):
                pre_hp_sum = sum(int(e.get("hp") or 0) + int(e.get("block") or 0) for e in alive_enemies)
                post_pre_beam_hp = sum(int(e.get("hp") or 0) + int(e.get("block") or 0) for e in c_enemies)
                delta_dmg += max(0, pre_hp_sum - post_pre_beam_hp)
                pre_dead = sum(1 for e in alive_enemies if int(e.get("hp") or 0) <= 0)
                post_dead = sum(1 for e in c_enemies if int(e.get("hp") or 0) <= 0)
                delta_kills = max(delta_kills, post_dead - pre_dead)

            if not allow_proactive_potions:
                if not (lethal_saved or (is_emergency and (delta_unblk >= 4 or lethal_created or delta_kills > 0 or heal_amt >= 5 or special_hp >= 8.0))):
                    continue

            # Foul Potion: ONLY if it literally saves strict lethal!
            if pid == "FOUL_POTION" and not lethal_saved:
                continue

            # Compute Immediate HP-Equivalent Gain
            imm_hp = float(delta_unblk) * hp_urg
            if lethal_created:
                # Winning the entire fight THIS turn saves all future damage!
                future_fight_save = min(18.0, float(total_enemy_hp) * 0.14 + (5.0 if is_high_stakes else 2.5))
                imm_hp += future_fight_save
            elif delta_kills > 0:
                imm_hp += float(delta_kills) * (7.5 if is_high_stakes else 5.5)
            # Non-kill extra damage shortens fight duration; higher HP value per dmg in Elite/Boss races!
            if delta_dmg > 0 and not lethal_created:
                dmg_rate = 0.36 if stype == "boss" else (0.30 if stype == "elite" else 0.16)
                dmg_cap = 16.0 if is_high_stakes else 10.0
                imm_hp += min(dmg_cap, float(delta_dmg) * dmg_rate)
            # Also reflect beam utility delta (e.g. Duplicator doubling a Power or Energy unlocking a Power/Draw!)
            delta_score = float(post_res["score"]) - float(base_res["score"])
            if delta_score > 14.0 and not lethal_created and not lethal_saved:
                # Non-HP beam utility jump (Powers, Orbs, Draw, Retain) without double-counting delta_unblk/dmg/kills
                residual_beam_pts = max(0.0, delta_score - float(delta_unblk) * 14.0 - float(delta_dmg) * 2.4 - float(delta_kills) * 175.0)
                if residual_beam_pts > 6.0:
                    conv = 0.28 if pid in ("DUPLICATOR", "ENERGY_POTION", "RADIANT_TINCTURE", "CURE_ALL", "LIQUID_MEMORIES", "DROPLET_OF_PRECOGNITION", "TOUCH_OF_INSANITY") else 0.14
                    imm_hp += min(16.0, residual_beam_pts * conv)

            total_hp_equiv = imm_hp + multiturn_hp + special_hp - (float(self_dmg_pot) * hp_urg)
            if total_hp_equiv <= 0.0 and not lethal_saved:
                continue

            # Enforce within-fight timing leverage floor (even in Act 3 Final Boss)
            min_lev = _min_turn_leverage_floor(pid, stype, is_final_boss)
            if (not lethal_saved) and total_hp_equiv < min_lev:
                continue

            if lethal_saved:
                eff_res = 0.0
            elif near_lethal_now or (hp - base_unblk) <= 6:
                eff_res = res_hp * 0.25
            elif is_emergency:
                eff_res = res_hp * 0.45
            else:
                eff_res = res_hp
            net_hp = (1000.0 + total_hp_equiv - res_hp) if lethal_saved else (total_hp_equiv - eff_res)
            if net_hp <= 0.0 and not lethal_saved:
                continue

            reason = (
                f"LETHAL_SAVE Δu={delta_unblk} tot={total_hp_equiv:.1f}"
                if lethal_saved
                else f"ΔBeam val={total_hp_equiv:.1f} > res={eff_res:.1f} (Δu={delta_unblk},k={delta_kills},mt={multiturn_hp:.1f})"
            )
            # Ranking tuple:
            # 1) lethal_saved first (among lethal saves, prefer CHEAPEST reservation potion so we don't waste Ghost when Block saves us!)
            # 2) otherwise highest net_hp = total_hp_equiv - res_hp!
            rank_key = (
                1 if lethal_saved else 0,
                (-res_hp if lethal_saved else net_hp),
                total_hp_equiv,
            )
            cand_entry = (rank_key[0], rank_key[1], -res_hp, total_hp_equiv, pot, tgt_eid, reason)
            if best_choice is None or cand_entry[:4] > best_choice[:4]:
                best_choice = cand_entry

    if best_choice is None:
        return None
    _, _, _, _, chosen_pot, chosen_tid, chosen_reason = best_choice
    if chosen_pot.get("target_type") == "AnyEnemy" and chosen_tid is None:
        chosen_tid = target_id
    return chosen_pot, chosen_tid, chosen_reason

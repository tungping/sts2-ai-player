import os
import re
import math
import time
from typing import Any, Dict, List, Optional, Tuple
from ..state import log, api_post as _default_api_post, run_history
from ..config import is_status_or_curse_id
from ..cards import (
    get_card_energy_cost,
    get_card_star_cost,
    get_card_replay_count,
    is_block_card,
    applies_vulnerable,
    applies_weak_or_str_down,
    evaluate_card,
    evaluate_potion_quality,
)
from ..adaptive import get_macro_param
from . import monster_engine
from .semantic_sieve import sieve_card_text
from .session_cache import SessionCache, compute_combat_state_bucket

_RE_LOSE_HP = re.compile(r"lose\s+(\d+)\s+hp")
_RE_EXHAUST_HAND = re.compile(r"exhaust (?:all .* in )?your hand")
_RE_EXHAUST_N = re.compile(r"exhaust\s+(\d+)")
_RE_DISC_CLEAN = re.compile(r"\b(?:from|into|in)\s+your\s+discard(?:\s+pile)?\b|\bdiscard\s+pile\b")
_RE_DISC_HAND = re.compile(r"\bdiscard\s+(?:(\d+)|a|an|any|up\s+to\s+(\d+))\s+cards?\b")
_RE_SUMMON_N = re.compile(r"[Ss]ummon\s+(\d+)")
_RE_COST_ADD = re.compile(r"cards cost an additional (?:(\d+)|(\[(?:[a-z_]*_)?energy[^\]]*\](?:\s*\[(?:[a-z_]*_)?energy[^\]]*\])*)).*this turn")
_RE_ENERGY_ICONS = re.compile(r"\[(?:[a-z_]*_)?energy[^\]]*\]")
_RE_GAIN_BLOCK = re.compile(r"gain\s+(\d+)\s+block")
_RE_GAIN_ENERGY = re.compile(r"\bgain\s+(\d+)(?:\s+energy\b|\s*\[[^\]]*energy)")
_RE_GAIN_ENERGY_ICONS = re.compile(r"\bgain\s+((?:\[(?:[a-z_]*_)?energy[^\]]*\]\s*(?:(?:,|and)\s*)?)+)")
_RE_NEXT_TURN_E = re.compile(r"next turn,\s*gain\s+\d+(?:\s+energy\b|\s*\[[^\]]*energy)")
_RE_NEXT_TURN_E_ICONS = re.compile(r"next turn,\s*gain\s+(?:\[(?:[a-z_]*_)?energy[^\]]*\]\s*)+")
_RE_GAIN_STAR = re.compile(r"\bgain\s+(\d+)(?:\s+star|\s*\[[^\]]*star)")
_RE_GAIN_STR = re.compile(r"gain\s+(\d+)\s+strength")
_RE_GAIN_DEX = re.compile(r"gain\s+(\d+)\s+dexterity")
_RE_GAIN_FOC = re.compile(r"gain\s+(\d+)\s+focus")
_RE_DYN_HITS = re.compile(r"\(hits\s+(\d+)\s+times?\)")
_RE_TIMES = re.compile(r"(\d+)\s+times")
_RE_STR_LOSS = re.compile(r"lose[s]?\s+(\d+)\s+strength")
_RE_STR_LOSS_X = re.compile(r"\bloses?\s+x(?:\s*\+\s*1)?\s+strength\b")
_RE_APPLY_WEAK_X = re.compile(r"\bapply\s+x(?:\s*\+\s*1)?\s+weak\b")
_RE_INC_MAUL = re.compile(r"increase the damage of all maul cards by\s+(\d+)")
_RE_STRANGLE = re.compile(r"whenever you play a card this turn, the enemy loses\s+(\d+)\s+hp")
_RE_DRAW_N = re.compile(r"\bdraw\s+(\d+|a|an)\s+cards?\b")

def get_enemy_thorns(enemy):
    if not enemy:
        return 0
    total_thorns = 0
    for s in (enemy.get("status") or enemy.get("statuses") or enemy.get("powers") or []):
        sid = str(s.get("id") or "").upper()
        sname = str(s.get("name") or "").upper()
        if any(w in sid or w in sname for w in ("THORNS", "SPIKES", "SPIKE", "SPINES", "FLAME_BARRIER")):
            total_thorns += max(0, int(s.get("amount") or 0))
    return total_thorns


def is_osty_attack(card):
    cid = card.get("id", "").upper()
    desc = (card.get("description") or "").lower()
    return (
        ("osty deals" in desc)
        or ("osty" in desc and "he deals" in desc)
        or cid in [
            "SIC_EM", "POKE", "SNAP", "FETCH", "UNLEASH", "HIGH_FIVE", "FLATTEN",
            "RATTLE", "SQUEEZE", "PROTECTOR", "RIGHT_HAND_HAND", "SWEEPING_GAZE", "BONE_SHARDS",
        ]
    )

def _has_any_debuff_card(player):
    if not player:
        return False
    piles = []
    for key in ["hand", "draw_pile", "discard_pile", "deck", "exhaust_pile"]:
        piles.extend(player.get(key, []) or [])
    debuff_kw = ["weak", "vulnerable", "doom", "scourge", "putrefy", "debilitate", "enfeebling", "fear"]
    for c in piles:
        cid = str(c.get("id", "")).upper()
        desc = str(c.get("description", "")).lower()
        if any(w in cid or w in desc for w in debuff_kw):
            return True
    return False



_SIGNED_STATUS_IDS = frozenset({"STRENGTH", "DEXTERITY", "FOCUS"})

# Re-entrant turn-scoped read-only lookup caches (active only inside beam_search / knapsack
# where raw player/enemy status & relic lists are strictly read-only, cleared in finally).
_LOOKUP_CACHE_DEPTH = 0
_SCOPED_RELIC_CACHE: Dict[Tuple[int, int, str], Any] = {}
_SCOPED_PSTATUS_CACHE: Dict[Tuple[int, int, str], int] = {}
_SCOPED_ESTATUS_CACHE: Dict[Tuple[int, int, str], int] = {}


def _enter_lookup_cache() -> None:
    global _LOOKUP_CACHE_DEPTH
    _LOOKUP_CACHE_DEPTH += 1


def _exit_lookup_cache() -> None:
    global _LOOKUP_CACHE_DEPTH
    _LOOKUP_CACHE_DEPTH = max(0, _LOOKUP_CACHE_DEPTH - 1)
    if _LOOKUP_CACHE_DEPTH == 0:
        _SCOPED_RELIC_CACHE.clear()
        _SCOPED_PSTATUS_CACHE.clear()
        _SCOPED_ESTATUS_CACHE.clear()


_STATUS_MATCH_CACHE: Dict[Tuple[str, str, str], bool] = {}
_NORM_CARD_ID_CACHE: Dict[str, str] = {}


def _status_matches_keyword(sid: str, sname: str, kw: str) -> bool:
    if isinstance(sid, str) and isinstance(sname, str) and isinstance(kw, str):
        ck = (sid, sname, kw)
        hit = _STATUS_MATCH_CACHE.get(ck)
        if hit is not None:
            return hit
        sid_n = sid.strip().upper()
        sname_n = sname.strip().upper()
        kw_n = kw.strip().upper()
    else:
        ck = None
        sid_n = sid.strip().upper() if isinstance(sid, str) else str(sid or "").strip().upper()
        sname_n = sname.strip().upper() if isinstance(sname, str) else str(sname or "").strip().upper()
        kw_n = kw.strip().upper() if isinstance(kw, str) else str(kw or "").strip().upper()
    if sid_n == kw_n or sname_n == kw_n:
        res = True
    elif kw_n in _SIGNED_STATUS_IDS:
        if "LOSE_" in sid_n or "TEMPORARY_" in sid_n or "TEMP_" in sid_n:
            res = False
        elif (
            sid_n == f"{kw_n}_POWER"
            or sid_n.endswith("." + kw_n)
            or sid_n.endswith("." + f"{kw_n}_POWER")
            or (sname_n and sname_n == f"{kw_n}_POWER")
        ):
            res = True
        else:
            res = False
    elif sid_n.endswith("." + kw_n) or sid_n.endswith("_" + kw_n):
        res = True
    else:
        res = (kw_n in sid_n) or (kw_n in sname_n)
    if ck is not None and len(_STATUS_MATCH_CACHE) < 8192:
        _STATUS_MATCH_CACHE[ck] = res
    return res


def get_enemy_status_amount(enemy, keyword):
    if not enemy:
        return 0
    s_list = enemy.get("status") or enemy.get("statuses") or enemy.get("powers")
    if not s_list:
        return 0
    kw = keyword.upper() if isinstance(keyword, str) else str(keyword or "").upper()
    if _LOOKUP_CACHE_DEPTH > 0 and isinstance(s_list, list):
        ck = (id(s_list), len(s_list), kw)
        hit = _SCOPED_ESTATUS_CACHE.get(ck)
        if hit is not None:
            return hit
    total = 0
    is_signed = kw in _SIGNED_STATUS_IDS
    for s in s_list:
        if isinstance(s, dict):
            sid = str(s.get("id", "")).upper()
            sname = str(s.get("name", "")).upper()
            if _status_matches_keyword(sid, sname, kw):
                amt = int(s.get("amount") or 0)
                total += amt if is_signed else max(0, amt)
        elif isinstance(s, str):
            if _status_matches_keyword(s.upper(), "", kw):
                total += 1
    if _LOOKUP_CACHE_DEPTH > 0 and isinstance(s_list, list):
        _SCOPED_ESTATUS_CACHE[(id(s_list), len(s_list), kw)] = total
    return total


def enemy_has_status(enemy, keyword):
    return get_enemy_status_amount(enemy, keyword) > 0


def enemy_has_status_present(enemy, keyword) -> bool:
    """Returns True if an enemy has a matching status/power entry even when amount == 0 (e.g. SlowPower at turn start)."""
    if not enemy:
        return False
    s_list = enemy.get("status") or enemy.get("statuses") or enemy.get("powers") or []
    if not s_list:
        return False
    kw = str(keyword or "").upper()
    for s in s_list:
        if isinstance(s, dict):
            sid = str(s.get("id", "")).upper()
            sname = str(s.get("name", "")).upper()
            if _status_matches_keyword(sid, sname, kw):
                return True
        elif isinstance(s, str):
            if _status_matches_keyword(s.upper(), "", kw):
                return True
    return False


def get_enemy_slow_stacks(enemy, player=None) -> int:
    """
    Returns active STS2 SlowPower card-play stacks (each stack grants +10% Attack damage this turn).
    Handles both live STS2_MCP (DisplayAmount = 0, 10, 20, ...) and headless sts2-cli
    (static PowerModel.Amount = 1 while player['cards_played_this_turn'] tracks plays).
    """
    if not enemy or not enemy_has_status_present(enemy, "SLOW"):
        return 0
    s_list = enemy.get("status") or enemy.get("statuses") or enemy.get("powers") or []
    amt = None
    desc = ""
    for s in s_list:
        if isinstance(s, dict):
            sid = str(s.get("id", "")).upper()
            sname = str(s.get("name", "")).upper()
            if _status_matches_keyword(sid, sname, "SLOW"):
                try:
                    amt = int(s.get("amount") or 0)
                except (TypeError, ValueError):
                    amt = 0
                desc = str(s.get("description") or "")
                break
    if desc:
        m_pct = re.search(r"receives?\s+(\d+)%\s+more\s+damage", desc.lower())
        if m_pct:
            desc_stacks = max(0, int(m_pct.group(1)) // 10)
            # Live STS2_MCP (DisplayAmount=0 at turn start) and headless sts2-cli (amount=1)
            # can both emit static template text ("receives 10% more damage") while
            # player['cards_played_this_turn'] tracks exact card plays this turn.
            is_static_slow_tpl = desc_stacks == 1 and (
                int(amt or 0) in (0, 1)
                or "whenever you play a card" in desc.lower()
            )
            if is_static_slow_tpl:
                if isinstance(player, dict) and player.get("cards_played_this_turn") is not None:
                    try:
                        return max(0, int(player["cards_played_this_turn"]))
                    except Exception:
                        pass
                if int(amt or 0) == 0:
                    return 0
                if amt is not None and amt >= 10 and (amt % 10 == 0):
                    return amt // 10
                if amt is not None and amt >= 2:
                    return amt
            return desc_stacks
    if amt is not None and amt >= 10 and (amt % 10 == 0):
        return amt // 10
    if isinstance(player, dict) and player.get("cards_played_this_turn") is not None:
        try:
            return max(0, int(player["cards_played_this_turn"]))
        except Exception:
            pass
    return max(0, int(amt or 0))


def _apply_slippery_cap_to_hits(raw_dmg: int, hits: int, rem_blk: int, cur_slip: int) -> Tuple[int, int, int]:
    """
    Applies STS2 SlipperyPower to a multi-hit damage packet against `rem_blk`.
    In sts2.dll, ModifyHpLostAfterOsty caps each unblocked HP-loss hit to 1 HP and
    AfterDamageReceived decrements Slippery only when UnblockedDamage >= 1.
    Returns (effective_total_dmg_including_block_broken, next_rem_blk, next_slip).
    """
    if raw_dmg <= 0 or cur_slip <= 0:
        next_b = max(0, rem_blk - max(0, raw_dmg))
        return max(0, int(raw_dmg)), next_b, max(0, int(cur_slip))
    h_cnt = max(1, int(hits))
    if rem_blk <= 0:
        if cur_slip >= h_cnt:
            return min(raw_dmg, h_cnt), 0, cur_slip - h_cnt
        per_h = raw_dmg // h_cnt
        rem_h = raw_dmg - per_h * h_cnt
        return cur_slip + per_h * (h_cnt - cur_slip) + rem_h, 0, 0
    per_h = raw_dmg // h_cnt
    rem_h = raw_dmg - per_h * h_cnt
    cur_b = rem_blk
    slip = cur_slip
    tot_eff = 0
    for hi in range(h_cnt):
        hd = per_h + (1 if hi < rem_h else 0)
        if hd <= 0:
            continue
        if cur_b >= hd:
            cur_b -= hd
            tot_eff += hd
        else:
            blk_part = cur_b
            unblk_part = hd - cur_b
            cur_b = 0
            if slip > 0 and unblk_part > 0:
                tot_eff += blk_part + 1
                slip -= 1
            else:
                tot_eff += blk_part + unblk_part
    return tot_eff, cur_b, slip


def _compute_poison_with_slippery(cur_poison: int, cur_accel: int, rem_slip: int) -> Tuple[int, int]:
    """Exact STS2 Poison damage over `1 + cur_accel` ticks when enemy has Slippery stacks."""
    total = 0
    p = max(0, int(cur_poison))
    s = max(0, int(rem_slip))
    for _ in range(1 + max(0, int(cur_accel))):
        if p <= 0:
            break
        if s > 0:
            total += 1
            s -= 1
        else:
            total += p
        p = max(0, p - 1)
    return total, s


def get_player_status_amount(player, keyword):
    if not player:
        return 0
    s_list = player.get("status") or player.get("statuses") or player.get("powers")
    if not s_list:
        return 0
    kw = keyword.upper() if isinstance(keyword, str) else str(keyword or "").upper()
    if _LOOKUP_CACHE_DEPTH > 0 and isinstance(s_list, list):
        ck = (id(s_list), len(s_list), kw)
        hit = _SCOPED_PSTATUS_CACHE.get(ck)
        if hit is not None:
            return hit
    total = 0
    is_signed = kw in _SIGNED_STATUS_IDS
    for s in s_list:
        if isinstance(s, dict):
            sid = str(s.get("id", "")).upper()
            sname = str(s.get("name", "")).upper()
            if _status_matches_keyword(sid, sname, kw):
                amt = int(s.get("amount") or 0)
                total += amt if is_signed else max(0, amt)
        elif isinstance(s, str):
            if _status_matches_keyword(s.upper(), "", kw):
                total += 1
    if _LOOKUP_CACHE_DEPTH > 0 and isinstance(s_list, list):
        _SCOPED_PSTATUS_CACHE[(id(s_list), len(s_list), kw)] = total
    return total

def _compute_player_debuff_eot_damage(player, init_enemies=None, sim_enemies=None, is_dead_pre_fn=None):
    """
    Computes end-of-turn / start-of-turn damage from debuffs on the player.
    Returns `(blockable_eot_dmg, unblockable_hp_loss)`.
    - DISINTEGRATION / BURN / CONSTRICT / MAGIC_BOMB deal blockable EOT damage.
    - POISON causes unblockable HP loss (ignores Block).
    - CONSTRICT / MAGIC_BOMB clear if their source monster was present initially and all instances are now dead.
    """
    if not isinstance(player, dict):
        return 0, 0

    def _enemy_matches(en, needles):
        raw = en.get("raw_ref") if isinstance(en, dict) and isinstance(en.get("raw_ref"), dict) else en
        if not isinstance(raw, dict):
            raw = en if isinstance(en, dict) else {}
        txt = " ".join(
            str(v or "").lower()
            for v in (
                raw.get("id"),
                raw.get("entity_id"),
                raw.get("name"),
                (en or {}).get("id") if isinstance(en, dict) else "",
                (en or {}).get("name") if isinstance(en, dict) else "",
            )
        )
        return any(n in txt for n in needles)

    def _is_alive(en):
        if not isinstance(en, dict):
            return False
        if en.get("is_dead") or int(en.get("hp") or 0) <= 0:
            return False
        if is_dead_pre_fn is not None and is_dead_pre_fn(en):
            return False
        return True

    strangler_cleared = False
    magi_cleared = False
    if init_enemies and sim_enemies is not None:
        if any(_enemy_matches(e, ("strangler",)) for e in init_enemies):
            strangler_cleared = not any(_enemy_matches(e, ("strangler",)) and _is_alive(e) for e in sim_enemies)
        if any(_enemy_matches(e, ("magi_knight", "magi knight")) for e in init_enemies):
            magi_cleared = not any(_enemy_matches(e, ("magi_knight", "magi knight")) and _is_alive(e) for e in sim_enemies)

    blockable = 0
    hp_loss = 0
    for st in (player.get("status") or player.get("statuses") or player.get("powers") or []):
        if not isinstance(st, dict):
            continue
        sid = str(st.get("id") or "").upper()
        amt = max(0, int(st.get("amount") or 0))
        if amt <= 0:
            continue
        if "POISON" in sid:
            hp_loss += amt
        elif "CONSTRICT" in sid:
            if not strangler_cleared:
                blockable += amt
        elif "MAGIC_BOMB" in sid:
            if not magi_cleared:
                blockable += amt
        elif "DISINTEGRATION" in sid or "BURN" in sid:
            blockable += amt
    return blockable, hp_loss


def _compute_hand_and_player_eot_damage(hand, player, alive_enemies=None):
    """
    Returns `(blockable_eot_dmg, unblockable_hp_loss)` from unpurged Status/Curse cards in hand
    plus player EOT debuffs/powers (Disintegration, Constrict, Magic Bomb, Poison).
    """
    hand_blockable = 0
    hand_hp_loss = 0
    for c in (hand or []):
        if not isinstance(c, dict):
            continue
        cid = str(c.get("id") or "").upper().replace("CARD.", "").strip()
        if c.get("type") in ["Status", "Curse"] and (
            not c.get("can_play")
            or cid in ["BURN", "DECAY", "INFECTION", "WITHER", "DISINTEGRATION", "BECKON", "TOXIC", "REGRET", "BAD_LUCK"]
        ):
            cdesc = (c.get("description") or "").lower()
            if cid == "REGRET":
                m_per = re.search(r"lose\s+(\d+)\s+hp\s+for\s+each\s+card", cdesc)
                mult = int(m_per.group(1)) if m_per else 1
                hand_hp_loss += mult * len(hand or [])
            else:
                m_take = re.search(r"take\s+(\d+)\s+damage", cdesc)
                m_lose = re.search(r"lose\s+(\d+)\s+hp", cdesc)
                if m_take:
                    hand_blockable += int(m_take.group(1))
                elif m_lose:
                    hand_hp_loss += int(m_lose.group(1))
                elif cid == "BAD_LUCK":
                    hand_hp_loss += 13
                elif cid == "BECKON":
                    hand_hp_loss += 6
                elif cid == "TOXIC":
                    hand_blockable += 5
                elif cid in ["BURN", "DECAY"]:
                    hand_blockable += 2
                elif cid in ["INFECTION", "WITHER"]:
                    hand_blockable += 3
                elif cid == "DISINTEGRATION":
                    hand_blockable += 6
    debuff_blk, debuff_hp = _compute_player_debuff_eot_damage(
        player,
        init_enemies=alive_enemies,
        sim_enemies=alive_enemies,
    )
    return hand_blockable + debuff_blk, hand_hp_loss + debuff_hp



def get_remaining_card_play_limit(player, hand=None, battle=None):
    """
    Detects active per-turn card-play limits (e.g., `RINGING_POWER`, `NORMALITY`, `VELVET_CHOKER`).
    Returns `(remaining_plays, reasons)` where `remaining_plays` is `None` if unlimited,
    or `int >= 0` indicating how many more cards can be played from hand this turn.
    """
    played_this_turn = None
    for obj, key in (
        (player, "cards_played_this_turn"),
        (battle, "cards_played_this_turn"),
        (player, "cards_played"),
        (battle, "cards_played"),
    ):
        if isinstance(obj, dict) and obj.get(key) is not None:
            try:
                played_this_turn = max(0, int(obj.get(key) or 0))
                break
            except Exception:
                pass

    caps = []
    rel_caps = []
    if isinstance(player, dict):
        for st in (player.get("status") or player.get("statuses") or player.get("powers") or []):
            if not isinstance(st, dict):
                continue
            sid = str(st.get("id") or "").upper()
            sname = str(st.get("name") or "").upper()
            sdesc = str(st.get("description") or "").lower()
            if "ENCORE" in sid or "ENCORE" in sname or (
                ("cannot play more than" in sdesc or "can only play" in sdesc) and "more card" in sdesc
            ):
                m_more = re.search(r"(?:only play|cannot play more than)\s+(\d+)\s+more\s+cards?", sdesc)
                if st.get("amount") is not None:
                    try:
                        rem_more = max(0, int(st.get("amount")))
                    except Exception:
                        rem_more = int(m_more.group(1)) if m_more else 1
                else:
                    rem_more = int(m_more.group(1)) if m_more else 1
                rel_caps.append((rem_more, str(st.get("name") or sid or "Encore")))
            elif "RINGING" in sid or "RINGING" in sname:
                m = re.search(r"(?:only play|cannot play more than)\s+(\d+)\s+cards?", sdesc)
                cap = int(m.group(1)) if m else 1
                caps.append((cap, str(st.get("name") or "Ringing"), played_this_turn or 0))
            elif "SLOTH" in sid or "SLOTH" in sname:
                m = re.search(r"(?:only play|cannot play more than)\s+(\d+)\s+cards?", sdesc)
                if m:
                    cap = int(m.group(1))
                else:
                    try:
                        amt_sl = int(st.get("amount") or 0)
                    except Exception:
                        amt_sl = 0
                    cap = amt_sl if amt_sl > 0 else 3
                caps.append((cap, str(st.get("name") or "Sloth"), played_this_turn or 0))
            elif ("cannot play more than" in sdesc or "can only play" in sdesc) and "card" in sdesc:
                m = re.search(r"(?:only play|cannot play more than)\s+(\d+)\s+cards?", sdesc)
                if m:
                    caps.append((int(m.group(1)), str(st.get("name") or sid or "CardLimit"), played_this_turn or 0))

    hand_cards = hand if hand is not None else ((player or {}).get("hand") or [])
    for c in (hand_cards or []):
        if not isinstance(c, dict):
            continue
        cid = str(c.get("id") or "").upper().replace("CARD.", "").strip()
        cdesc = str(c.get("description") or "").lower()
        if cid == "NORMALITY" or ("cannot play more than" in cdesc and "card" in cdesc):
            m = re.search(r"cannot play more than\s+(\d+)\s+cards?", cdesc)
            cap = int(m.group(1)) if m else 3
            caps.append((cap, str(c.get("name") or "Normality"), played_this_turn or 0))

    choker = get_player_relic(player, "VELVET_CHOKER")
    if choker is not None:
        cdesc = str(choker.get("description") or "").lower()
        m = re.search(r"cannot play more than\s+(\d+)\s+cards?", cdesc)
        cap = int(m.group(1)) if m else 6
        ch_played = played_this_turn
        if ch_played is None and choker.get("counter") is not None:
            try:
                cv = int(choker.get("counter"))
                if 0 <= cv <= cap:
                    ch_played = cv
            except Exception:
                pass
        caps.append((cap, str(choker.get("name") or "Velvet Choker"), ch_played or 0))

    if not caps and not rel_caps:
        return None, []
    rem_vals = [max(0, cap - p_cnt) for cap, _, p_cnt in caps] + [max(0, rem_v) for rem_v, _ in rel_caps]
    rem = min(rem_vals)
    reasons = [f"{label} (max {cap}, remaining {max(0, cap - p_cnt)})" for cap, label, p_cnt in caps]
    reasons.extend(f"{label} (remaining {max(0, rem_v)})" for rem_v, label in rel_caps)
    return rem, reasons

_RELIC_MISS = object()


def get_player_relic(player, relic_keyword):
    if not player:
        return None
    relics = player.get("relics")
    if not relics:
        return None
    kw = relic_keyword.upper()
    if _LOOKUP_CACHE_DEPTH > 0 and isinstance(relics, list):
        ck = (id(relics), len(relics), kw)
        hit = _SCOPED_RELIC_CACHE.get(ck, _RELIC_MISS)
        if hit is not _RELIC_MISS:
            return hit
    found = None
    for r in relics:
        rid = str(r.get("id", "")).upper()
        rname = str(r.get("name", "")).upper().replace(" ", "_").replace("-", "_")
        if kw in rid or kw in rname:
            found = r
            break
    if _LOOKUP_CACHE_DEPTH > 0 and isinstance(relics, list):
        _SCOPED_RELIC_CACHE[(id(relics), len(relics), kw)] = found
    return found


def player_has_relic(player, relic_keyword):
    return get_player_relic(player, relic_keyword) is not None

_NON_ATTACK_INTENT_TYPES = frozenset({
    "statuscard", "status", "heal", "summon", "escape",
    "unknown", "hidden", "carddebuff", "buff", "debuff",
    "defend", "block", "sleep", "stun",
})

def _is_attack_intent(intent: Any) -> bool:
    if not isinstance(intent, dict):
        return False
    itype = str(intent.get("type") or "").strip()
    itype_low = itype.lower()
    if "attack" in itype_low or "blow" in itype_low:
        return True
    if itype_low in _NON_ATTACK_INTENT_TYPES:
        return False
    label = str(intent.get("label") or "").strip()
    return bool(label and any(ch.isdigit() for ch in label))

def enemy_is_attacking(enemy):
    if not isinstance(enemy, dict):
        return False
    for intent in (enemy.get("intents") or []):
        if _is_attack_intent(intent):
            return True
    return False

def is_enemy_dying_or_untargetable(enemy) -> bool:
    """True for bosses/enemies locked at sentinel ~1B HP during DeathBlow/演出 phases."""
    if not isinstance(enemy, dict):
        return False
    if enemy.get("is_dying"):
        return True
    ehp = int(enemy.get("hp") or 0)
    emhp = int(enemy.get("max_hp") or 0)
    if ehp >= 99_999_999 or emhp >= 99_999_999:
        return True
    for it in (enemy.get("intents") or []):
        if str(it.get("type") or "").strip().lower() == "deathblow":
            return True
    return False


def _is_minion_enemy_default(enemy) -> bool:
    if not isinstance(enemy, dict):
        return False
    if enemy.get("is_minion") is False:
        return False
    if enemy.get("is_minion") is True:
        return True
    eid_l = str(enemy.get("entity_id") or enemy.get("id") or "").lower()
    name_l = str(enemy.get("name") or "").lower()
    if any(
        w in eid_l or w in name_l
        for w in (
            "eye_with_teeth",
            "eye with teeth",
            "gas_bomb",
            "gas bomb",
            "minion",
            "illusion",
            "hatchling",
            "tough_egg",
            "tough egg",
            "larva",
        )
    ):
        return True
    for st in (enemy.get("status") or enemy.get("statuses") or enemy.get("powers") or []):
        if isinstance(st, dict):
            sid = str(st.get("id") or st.get("name") or "").upper()
            if any(w in sid for w in ("MINION", "ILLUSION", "SUMMON")):
                return True
    return False


def _is_illusion_reviving_enemy(enemy) -> bool:
    """True for ILLUSION_POWER enemies (e.g., Parafright) that revive at full HP next turn when killed."""
    if not isinstance(enemy, dict):
        return False
    eid_l = str(enemy.get("entity_id") or enemy.get("id") or "").lower()
    name_l = str(enemy.get("name") or "").lower()
    if any(w in eid_l or w in name_l for w in ("illusion", "parafright")):
        return True
    for st in (enemy.get("status") or enemy.get("statuses") or enemy.get("powers") or []):
        if isinstance(st, dict):
            sid = str(st.get("id") or st.get("name") or "").upper()
            if "ILLUSION" in sid:
                return True
    return False


def _is_high_value_minion_override(enemy) -> bool:
    """True for minions that must stay high-priority despite MINION_POWER (e.g. Kin Follower, Gas Bomb)."""
    if not isinstance(enemy, dict):
        return False
    eid_l = str(enemy.get("entity_id") or enemy.get("id") or "").lower()
    name_l = str(enemy.get("name") or "").lower()
    if any(w in eid_l or w in name_l for w in ("kin_follower", "kin follower", "gas_bomb", "gas bomb")):
        return True
    return float(enemy.get("focus_priority_bonus", 0.0) or 0.0) > 0.0


def _is_reviving_or_fleeing_minion(enemy) -> bool:
    """True for MINION_POWER (flees on leader death) or ILLUSION_POWER (revives) enemies."""
    if not isinstance(enemy, dict):
        return False
    if _is_illusion_reviving_enemy(enemy):
        return True
    for st in (enemy.get("status") or enemy.get("statuses") or enemy.get("powers") or []):
        if isinstance(st, dict):
            sid = str(st.get("id") or st.get("name") or "").upper()
            if sid in ("MINION_POWER", "MINION"):
                return True
    return False


def _effective_x_value(current_energy: int, player: Optional[Dict[str, Any]] = None) -> int:
    x_val = max(0, int(current_energy or 0))
    if player and player_has_relic(player, "CHEMICAL_X"):
        x_val += 2
    return x_val

_X_COST_CARD_IDS = frozenset({
    "BRACE", "CASCADE", "DIRGE", "ERADICATE", "HEAVENLY_DRILL", "MALAISE",
    "MULTI_CAST", "REPEAT_SHOT", "SKEWER", "TEMPEST", "VOLLEY", "WHIRLWIND",
})
_X_PLUS_ONE_ON_UPGRADE_IDS = frozenset({"CASCADE", "MALAISE", "MULTI_CAST", "TEMPEST"})
_SUMMON_ONLY_CARD_IDS = frozenset({
    "AFTERLIFE", "BODYGUARD", "CLEANSE", "DIRGE",
    "NECRO_MASTERY", "REANIMATE", "SPUR",
})


def _is_x_cost_card(card: Dict[str, Any]) -> bool:
    if not isinstance(card, dict):
        return False
    if str(card.get("cost", "")).upper() == "X":
        return True
    return _norm_card_id(card.get("id")) in _X_COST_CARD_IDS


def _is_x_star_card(card: Dict[str, Any]) -> bool:
    if not isinstance(card, dict):
        return False
    if str(card.get("star_cost", "")).strip().upper() == "X":
        return True
    return _norm_card_id(card.get("id")) == "STARDUST"


def _card_effective_x_yield(card: Dict[str, Any], current_energy: int, player: Optional[Dict[str, Any]] = None) -> int:
    eff_x = _effective_x_value(current_energy, player)
    if not isinstance(card, dict):
        return eff_x
    desc_low = str(card.get("description") or "").lower()
    cid = _norm_card_id(card.get("id"))
    if "x+1" in desc_low or (bool(card.get("is_upgraded", False)) and cid in _X_PLUS_ONE_ON_UPGRADE_IDS):
        eff_x += 1
    return eff_x


def _is_summon_only_card(card: Dict[str, Any]) -> bool:
    if not isinstance(card, dict):
        return False
    cid = _norm_card_id(card.get("id"))
    desc_low = str(card.get("description") or "").lower()
    if cid == "PULL_AGGRO" or "block" in desc_low:
        return False
    return ("summon " in desc_low) or (cid in _SUMMON_ONLY_CARD_IDS)


_SHIV_GENERATOR_IDS = frozenset({
    "BLADE_DANCE", "CLOAK_AND_DAGGER", "HIDDEN_DAGGERS", "FAN_OF_KNIVES",
    "UP_MY_SLEEVE", "BLADE_OF_INK", "LEADING_STRIKE", "STORM_OF_STEEL", "THE_MOON",
})


def _get_shiv_generator_spec(
    card: Dict[str, Any],
    desc_low: str = "",
    replay_mult: int = 1,
    discard_hand_count: int = 0,
) -> Optional[Tuple[int, bool, bool, int]]:
    """Returns (spawn_count, shiv_upgraded, activates_fan_of_knives, hand_discard_slots) or None."""
    if not isinstance(card, dict):
        return None
    nid = _norm_card_id(card.get("id"))
    if nid not in _SHIV_GENERATOR_IDS:
        return None
    is_upg = bool(card.get("is_upgraded") or card.get("upgrades", 0) > 0 or "+" in str(card.get("name") or ""))
    dlow = desc_low or str(card.get("description") or "").lower()
    m_cnt = re.search(r"(?:add|gain)\s+(\d+)\s+(?:inky\s+)?shivs?", dlow)
    rep = max(1, int(replay_mult or 1))
    if nid == "BLADE_DANCE":
        cnt = int(m_cnt.group(1)) if m_cnt else (4 if is_upg else 3)
        return cnt * rep, False, False, 0
    if nid == "CLOAK_AND_DAGGER":
        cnt = int(m_cnt.group(1)) if m_cnt else (2 if is_upg else 1)
        return cnt * rep, False, False, 0
    if nid == "HIDDEN_DAGGERS":
        cnt = int(m_cnt.group(1)) if m_cnt else 2
        return cnt * rep, is_upg, False, 2
    if nid == "FAN_OF_KNIVES":
        cnt = int(m_cnt.group(1)) if m_cnt else (5 if is_upg else 4)
        return cnt * rep, False, True, 0
    if nid == "UP_MY_SLEEVE":
        cnt = int(m_cnt.group(1)) if m_cnt else (4 if is_upg else 3)
        return cnt * rep, False, False, 0
    if nid == "BLADE_OF_INK":
        cnt = int(m_cnt.group(1)) if m_cnt else (3 if is_upg else 2)
        return cnt * rep, False, False, 0
    if nid == "LEADING_STRIKE":
        cnt = int(m_cnt.group(1)) if m_cnt else 2
        return cnt * rep, False, False, 0
    if nid == "STORM_OF_STEEL":
        cnt = max(0, int(discard_hand_count))
        # Hand is already discarded once by batch_hand_reset, so Replay spawns 0 extra Shivs.
        return cnt, is_upg, False, 0
    if nid == "THE_MOON":
        # sts2.dll IL: MaxCardsInHand (10) - Hand.Count Shivs (upgraded if The Moon+).
        cnt = max(0, 10 - int(discard_hand_count))
        return cnt, is_upg, False, 0
    return None


def _is_exhaust_shiv_card(card: Any) -> bool:
    if not isinstance(card, dict):
        return False
    if _norm_card_id(card.get("id")) == "SHIV":
        return True
    tags = card.get("tags") or ()
    if isinstance(tags, (list, tuple, set)):
        return any(str(t).upper() == "SHIV" for t in tags)
    return False


def _card_is_upgraded_flag(card: Any) -> bool:
    if not isinstance(card, dict):
        return False
    return bool(
        card.get("is_upgraded")
        or int(card.get("upgrades") or 0) > 0
        or int(card.get("current_upgrade_level") or 0) > 0
        or "+" in str(card.get("name") or "")
    )


def _get_exhaust_shiv_upgrades(player: Optional[Dict[str, Any]]) -> Tuple[bool, ...]:
    if not isinstance(player, dict):
        return ()
    return tuple(
        _card_is_upgraded_flag(c)
        for c in (player.get("exhaust_pile") or ())
        if _is_exhaust_shiv_card(c)
    )


def _is_playable_ethereal_card(card: Any) -> bool:
    """STS2 v0.115.0 Eidolon filter: Keywords.Contains(Ethereal) && !Keywords.Contains(Unplayable)."""
    if not isinstance(card, dict):
        return False
    cid = _norm_card_id(card.get("id"))
    if cid == "EIDOLON":
        return False
    ctype = str(card.get("type") or "")
    if is_status_or_curse_id(cid, ctype):
        return False
    kws = card.get("keywords") or ()
    has_eth = False
    has_unplay = False
    for kw in kws:
        ks = str(kw.get("name") or kw.get("id") or "" if isinstance(kw, dict) else kw).lower()
        if "ethereal" in ks:
            has_eth = True
        if "unplayable" in ks:
            has_unplay = True
    desc_l = str(card.get("description") or "").lower()
    if not has_eth and re.search(r"(?:^|[.;\n,])\s*ethereal\s*(?:$|[.;\n,])", desc_l):
        has_eth = True
    if not has_unplay and "unplayable" in desc_l:
        has_unplay = True
    return bool(has_eth and not has_unplay)


def _get_exhaust_playable_ethereals(player: Optional[Dict[str, Any]]) -> Tuple[Dict[str, Any], ...]:
    if not isinstance(player, dict):
        return ()
    return tuple(
        c for c in (player.get("exhaust_pile") or ())
        if _is_playable_ethereal_card(c)
    )


def _detect_init_shiv_played_this_turn(
    player: Optional[Dict[str, Any]],
    hand: Optional[List[Dict[str, Any]]] = None,
    init_phantom_blades: int = 0,
) -> bool:
    if not isinstance(player, dict):
        return False
    if player.get("shivs_played_this_turn") is not None:
        return bool(player.get("shivs_played_this_turn"))
    atk_cnt = int(player.get("attacks_played_this_turn") or 0)
    exh_cnt = int(player.get("exhausted_this_turn") or 0)
    if atk_cnt <= 0 or exh_cnt <= 0:
        return False
    if init_phantom_blades > 0 and hand:
        if (
            _player_atk_debuff_mult(player) == 1.0
            and get_player_status_amount(player, "VIGOR") == 0
            and (
                not player_has_relic(player, "PEN_NIB")
                or int((get_player_relic(player, "PEN_NIB") or {}).get("counter") or 0) != 9
            )
        ):
            init_str = get_player_status_amount(player, "STRENGTH")
            init_acc = get_player_status_amount(player, "ACCURACY")
            for c in hand:
                if not isinstance(c, dict) or _norm_card_id(c.get("id")) != "SHIV":
                    continue
                m_hit = re.search(r"[Dd]eal\s+(\d+)\s+damage", str(c.get("description") or ""))
                if m_hit:
                    base_unbuffed = (6 if _card_is_upgraded_flag(c) else 4) + init_str + init_acc
                    return int(m_hit.group(1)) <= base_unbuffed
    return False


_INSTANT_ENERGY_CARD_IDS = frozenset({
    "BORROWED_TIME", "DOUBLE_ENERGY", "FORGOTTEN_RITUAL", "NEUROSURGE",
    "TURBO", "OFFERING", "BLOODLETTING", "ALIGNMENT",
    "ADRENALINE", "BIG_BANG", "WISP",
})


def _is_unconditional_instant_energy_card(card: Dict[str, Any], desc_low: str) -> bool:
    if not isinstance(card, dict):
        return False
    if str(card.get("type") or "").strip().lower() == "power":
        return False
    if "next turn" in desc_low:
        return False
    if any(
        tok in desc_low
        for tok in ("if ", "whenever ", "when ", "the first time", "each turn", "every ")
    ):
        return False
    nid = _norm_card_id(card.get("id"))
    if nid in _INSTANT_ENERGY_CARD_IDS or "DOUBLE_ENERGY" in nid:
        return True
    return bool(
        "gain" in desc_low
        and (
            ("energy" in desc_low and _RE_GAIN_ENERGY.search(desc_low))
            or ("[" in desc_low and _RE_GAIN_ENERGY_ICONS.search(desc_low))
        )
    )

def _parse_attack_intent_label(label: Any) -> Tuple[int, int, int]:
    """
    Parses an STS2 attack intent label (e.g. '13', '6x5', '21x3 (63)', '7×5 (35)')
    into `(total_dmg, base_hit_dmg, hits)`.
    """
    lbl = str(label or "").strip()
    if not lbl:
        return 0, 0, 1
    m_x = re.match(r"^(\d+)\s*[xX×]\s*(\d+)", lbl)
    if m_x:
        base = int(m_x.group(1))
        mult = max(1, int(m_x.group(2)))
        return base * mult, base, mult
    m_num = re.match(r"^(\d+)\b", lbl)
    if m_num:
        val = int(m_num.group(1))
        return val, val, 1
    return 6, 6, 1


def _is_delicate_frond_protected_potion(
    pot: Dict[str, Any],
    player: Optional[Dict[str, Any]] = None,
    character: str = "",
) -> bool:
    """
    Returns True for S-tier life-saving / high-leverage potions that should NOT be
    casually burned or discarded even when holding Delicate Frond.
    """
    if not isinstance(pot, dict):
        return False
    pid = str(pot.get("potion_id") or pot.get("id") or "").upper().replace("POTION.", "").strip()
    pname = str(pot.get("potion_name") or pot.get("name") or "").lower()
    pdesc = str(pot.get("description") or "").lower()

    if any(k in pid for k in (
        "FAIRY_IN_A_BOTTLE", "AMBERGRIS", "GHOST_IN_A_JAR",
        "LUCKY_TONIC", "SHACKLING_POTION", "BEETLE_JUICE",
        "ENTROPIC_BREW", "GLOWWATER",
    )):
        return True
    if any(k in pname for k in (
        "fairy", "ambergris", "ghost", "lucky tonic",
        "shackling", "beetle juice", "entropic", "glowwater",
    )):
        return True
    if any(k in pdesc for k in (
        "revive", "50% of your max hp", "extra turn",
        "intangible", "1 buffer", "lose 7 strength",
        "30% less damage", "empty potion slots with random potions",
        "exhaust your hand",
    )):
        return True
    if isinstance(player, dict):
        hp = int(player.get("hp") or 0)
        max_hp = max(1, int(player.get("max_hp") or 75))
        missing_hp = max(0, max_hp - hp)
        if ("BLOOD_POTION" in pid or "blood" in pname) and missing_hp < max(10, int(max_hp * 0.16)):
            return True
        if ("REGEN_POTION" in pid or "regen" in pname or re.search(r"\bgain\s+\d+\s+regen\b", pdesc)) and missing_hp < 10:
            return True
    return False


def _detect_draw_pile_tutor_mode(card: Dict[str, Any]) -> Optional[str]:
    if not isinstance(card, dict):
        return None
    cid = _norm_card_id(card.get("id"))
    desc_low = str(card.get("description") or "").lower()
    if cid == "SECRET_TECHNIQUE" or ("put a skill from your draw pile into your hand" in desc_low):
        return "Skill"
    if cid == "SECRET_WEAPON" or ("put an attack from your draw pile into your hand" in desc_low):
        return "Attack"
    if cid == "LOCKED_IN" or ("put a card that can shoot from your draw pile into your hand" in desc_low):
        return "Shoot"
    if cid == "WISH" or ("put a card from your draw pile into your hand" in desc_low):
        return "Any"
    return None


def _evaluate_tutor_candidates(
    tutor_mode: str,
    draw_pile: List[Dict[str, Any]],
    sim: Dict[str, Any],
    player: Dict[str, Any],
    alive_enemies: list,
    orbs=None,
) -> Tuple[int, float, Optional[Dict[str, Any]]]:
    rem_e = int(sim.get("energy", 0))
    rem_s = int(sim.get("stars", 0))
    def_deficit = _sim_current_unblocked_threat(sim, player) if "enemies" in sim else 0
    sim_mels = sim.get("melodies", frozenset()) or frozenset()
    new_mels_cnt = int(sim.get("new_melodies_cnt") or 0)
    motif_amt = int(sim.get("motif_amt") or 0)
    song_path_amt = get_player_status_amount(player, "SONG_PATH")
    violent_chord_amt = get_player_status_amount(player, "VIOLENT_CHORD")
    best_score = -1e9
    best_card = None
    match_cnt = 0
    for dc in draw_pile:
        if not isinstance(dc, dict):
            continue
        dtype = str(dc.get("type") or "").strip().lower()
        if tutor_mode == "Skill" and dtype != "skill":
            continue
        if tutor_mode == "Attack" and dtype != "attack":
            continue
        if tutor_mode == "Shoot" and not _card_shoots_arrow(dc):
            continue
        if tutor_mode == "Any" and (_is_status_or_curse_card(dc) or "unplayable" in str(dc.get("description") or "").lower()):
            continue
        match_cnt += 1
        dc_cid = _norm_card_id(dc.get("id"))
        dc_desc = str(dc.get("description") or "").lower()
        raw_cost = str(dc.get("cost", "1")).upper()
        if raw_cost == "X":
            dc_cost = 1 if rem_e > 0 else (0 if player_has_relic(player, "CHEMICAL_X") else 99)
        else:
            dc_cost = get_card_energy_cost(dc, rem_e)
            if dc_cid == "CODA":
                dc_cost = max(0, dc_cost - 2 * new_mels_cnt)
            elif (dc_cid == "CHO_LIMBS" or "if you have a wah or ki" in dc_desc) and (sim_mels & {"WAH", "KI"}):
                dc_cost = max(0, dc_cost - 2)
        dc_scost = get_card_star_cost(dc)
        if dc_cost > rem_e or dc_scost > rem_s:
            cand_sc = -2.0 if "retain" not in dc_desc else 2.5
        else:
            dc_eval = dict(dc)
            dc_eval["cost"] = str(dc_cost)
            cand_sc = _score_live_pile_card(
                dc_eval, rem_e, rem_s, def_deficit, player, alive_enemies, orbs=orbs
            )
            gained_mels = [m for m in _card_melodies(dc) if m not in sim_mels]
            if gained_mels:
                if motif_amt > 0:
                    cand_sc += 11.0 * motif_amt * len(gained_mels)
                if "CHO" in gained_mels and song_path_amt > 0:
                    sp_blk = song_path_amt
                    cand_sc += min(def_deficit, sp_blk) * 3.0 if def_deficit > 0 else sp_blk * 0.9
                if "WAH" in gained_mels and violent_chord_amt > 0:
                    cand_sc += violent_chord_amt * 2.1 * max(1, len(alive_enemies))
            if dc_cid in ("PREPARED", "ENCORE", "DARK_SHACKLES", "BLUR"):
                cand_sc += 4.5
        if cand_sc > best_score:
            best_score = cand_sc
            best_card = dc
    if match_cnt == 0:
        return 0, 0.0, None
    return match_cnt, round(best_score, 2), best_card

def _wah_blast_has_melody(player=None, melodies=None) -> bool:
    if melodies is not None:
        m_set = {str(m).upper() for m in melodies}
    elif isinstance(player, dict):
        m_set, _ = _get_initial_melody_state(player, player.get("hand"))
    else:
        return False
    return bool(m_set & {"CHO", "KI"})


def _estimate_card_block_applications(card, player=None, arrows_available=None, melody_count=None) -> int:
    if not isinstance(card, dict):
        return 1
    desc_low = str(card.get("description") or "").lower()
    cid = _norm_card_id(card.get("id"))
    if (
        "times" not in desc_low
        and "twice" not in desc_low
        and "thrice" not in desc_low
        and cid not in ("CHO_FIRM", "CHO_LIMBS", "HARMONIC_SHIELD")
        and "arrow" not in desc_low
        and "melody" not in desc_low
    ):
        return 1
    if cid == "HARMONIC_SHIELD" or ("block" in desc_low and "additional time for each melody" in desc_low):
        if melody_count is not None:
            eff_mc = max(0, min(3, int(melody_count)))
        elif isinstance(player, dict):
            _, eff_mc = _get_initial_melody_state(player, player.get("hand"))
            eff_mc = max(0, min(3, int(eff_mc)))
        else:
            eff_mc = 0
        return 1 + eff_mc
    if cid == "CHO_FIRM" or ("if you have an arrow" in desc_low and "additional time" in desc_low):
        if arrows_available is not None:
            has_arrow = (arrows_available > 0)
        else:
            _track_a, _init_a = _get_initial_arrow_state(player, (player or {}).get("hand"))
            has_arrow = (_init_a > 0) if (_track_a and _init_a is not None) else True
        return 2 if has_arrow else 1
    if cid == "CHO_LIMBS" or "block twice" in desc_low or "block) twice" in desc_low:
        return 2
    if "block thrice" in desc_low or "block three times" in desc_low or "block) thrice" in desc_low or "block) three times" in desc_low:
        return 3
    m_bt = re.search(r"block\)?\s+(\d+)\s+times", desc_low)
    if m_bt:
        return max(1, int(m_bt.group(1)))
    return 1

def estimate_card_block(card, current_energy=3, player=None, alive_enemies=None, current_player_block=None, arrows_available=None, melody_count=None, osty_max_hp=None, osty_alive=None, discard_count=None):
    if player and get_player_status_amount(player, "NO_BLOCK") > 0:
        return 0
    if card.get("type") == "Power":
        return 0
    desc = card.get("description", "")
    desc_low = desc.lower()
    cid = card.get("id", "").upper()
    norm_cid_b = _norm_card_id(cid)
    cname = card.get("name", "").lower()
    is_upg = card.get("is_upgraded", False)
    replay_mult = 1 + get_card_replay_count(card)

    if cid in ("RAGE", "SECOND_WIND", "SHADOWMELD", "ESCAPE_PLAN") or "if you draw a skill" in desc_low or "double your block gain" in desc_low or "whenever you play an attack" in desc_low:
        return 0

    if cid == "ENTRENCH" or ("double your block" in desc_low and "block gain" not in desc_low):
        cur_blk = current_player_block if current_player_block is not None else int((player or {}).get("block", 0))
        return cur_blk * ((2 ** replay_mult) - 1)

    if cid == "MIRAGE":
        if alive_enemies is not None:
            total_poison = sum(get_enemy_status_amount(e, "POISON") for e in alive_enemies)
            return total_poison * replay_mult
        return 0

    if norm_cid_b == "SACRIFICE" and os.environ.get("STS2_P0_MECHANICS_V1", "1") != "0":
        # sts2.dll Sacrifice.cs: CalculatedBlockVar(ValueProp.Move) = Osty.MaxHp * 3 if IsOstyAlive else 0.
        _osty_d = (player.get("osty") if isinstance(player, dict) and isinstance(player.get("osty"), dict) else {})
        _eff_o_hp = int((player or {}).get("osty_hp") or _osty_d.get("hp") or 0)
        _eff_o_alive = bool(osty_alive) if osty_alive is not None else bool((player or {}).get("osty_alive") or _osty_d.get("alive") or _eff_o_hp > 0)
        _eff_o_max = int(osty_max_hp) if osty_max_hp is not None else int((player or {}).get("osty_max_hp") or _osty_d.get("max_hp") or _eff_o_hp or 0)
        if not _eff_o_alive or _eff_o_max <= 0:
            return 0
        _dex_s = get_player_status_amount(player, "DEXTERITY") if player else 0
        _frail_s = 0.75 if (player and get_player_status_amount(player, "FRAIL") > 0) else 1.0
        return max(0, int((_eff_o_max * 3 + _dex_s) * _frail_s)) * replay_mult

    if norm_cid_b == "STACK" and os.environ.get("STS2_P0_MECHANICS_V1", "1") != "0":
        # sts2.dll Stack.cs: CalculatedBlockVar(ValueProp.Move) = (3 if upg else 0) + DiscardPile.Count.
        _disc_n = int(discard_count) if discard_count is not None else len((player or {}).get("discard_pile") or ())
        _dex_st = get_player_status_amount(player, "DEXTERITY") if player else 0
        _frail_st = 0.75 if (player and get_player_status_amount(player, "FRAIL") > 0) else 1.0
        return max(0, int(((3 if is_upg else 0) + _disc_n + _dex_st) * _frail_st)) * replay_mult

    blk_apps = _estimate_card_block_applications(card, player=player, arrows_available=arrows_available, melody_count=melody_count)
    m_calc = re.search(r"\([Gg]ain\s+(\d+)\s+[Bb]lock\)", desc)
    val = int(m_calc.group(1)) * blk_apps if m_calc else None
    if val is None:
        match = re.search(r"[Gg]ain\s+(\d+)\s+[Bb]lock", desc)
        if match:
            val = int(match.group(1)) * blk_apps
            if str(card.get("cost", "")).upper() == "X":
                val = val * _effective_x_value(current_energy, player)
    if val is not None:
        if replay_mult > 1:
            stretch_amt = get_player_status_amount(player, "STRETCH") if player else 0
            if stretch_amt > 0 and card.get("type") == "Skill":
                base_val_no_stretch = max(0, val - stretch_amt * blk_apps)
                return val + (replay_mult - 1) * base_val_no_stretch
            return val * replay_mult
        return val

    # Necrobinder Summon X (e.g. Bodyguard, Dirge, Cleanse) raises Osty HP which directly blocks incoming damage!
    m_sum = re.search(r"[Ss]ummon\s+(\d+)", desc)
    if m_sum and "next turn" not in desc_low and card.get("type") == "Skill":
        s_val = int(m_sum.group(1))
        if str(card.get("cost", "")).upper() == "X" or cid == "DIRGE":
            return s_val * _effective_x_value(current_energy, player) * replay_mult
        return s_val * replay_mult

    if "gain block equal to damage dealt" in desc_low or "FISTICUFFS" in cid:
        m_dmg = re.search(r"[Dd]eal\s+(\d+)\s+damage", desc)
        if m_dmg:
            return int(m_dmg.group(1)) * replay_mult
        return (10 if is_upg else 7) * replay_mult

    known_block = {
        "DEFEND": 8 if is_upg else 5,
        "DEFEND_DEFECT": 8 if is_upg else 5,
        "DEFEND_IRONCLAD": 8 if is_upg else 5,
        "DEFEND_SILENT": 8 if is_upg else 5,
        "DEFEND_REGENT": 8 if is_upg else 5,
        "DEFEND_NECROBINDER": 8 if is_upg else 5,
        "DEFEND_FOOL": 8 if is_upg else 5,
        "THE_GAMBIT": 75 if is_upg else 50,
        "DEFY": 9 if is_upg else 6,
        "CHARGE_BATTERY": 10 if is_upg else 7,
        "BOOT_SEQUENCE": 13 if is_upg else 10,
        "LEAP": 12 if is_upg else 9,
        "GLACIER": 10 if is_upg else 7,
        "BUFFER": 15,
        "FLAME_BARRIER": 16 if is_upg else 12,
        "TRUE_GRIT": 10 if is_upg else 7,
        "SHRUG_IT_OFF": 11 if is_upg else 8,
        "TAUNT": 10 if is_upg else 7,
        "COLOSSUS": 6 if is_upg else 4,
        "ARMAMENTS": 5,
        "IRON_WAVE": 7 if is_upg else 5,
        "DODGE_AND_ROLL": 6 if is_upg else 4,
        "LEG_SWEEP": 14 if is_upg else 11,
        "BACKFLIP": 8 if is_upg else 5,
        "DASH": 13 if is_upg else 10,
        "CLOAK_AND_DAGGER": 6,
        "SURVIVOR": 11 if is_upg else 8,
        "DEFLECT": 7 if is_upg else 4,
        "GRAVE_WARDEN": 10 if is_upg else 7,
        "BODYGUARD": 7 if is_upg else 5,
        "ULTIMATE_DEFEND": 15 if is_upg else 11,
        "FINESSE": 4 if is_upg else 2,
    }
    for k, v in known_block.items():
        if k in cid or k.lower() in cname:
            if player:
                v += get_player_status_amount(player, "DEXTERITY")
                if get_player_status_amount(player, "FRAIL") > 0:
                    v = int(v * 0.75)
            return max(0, v) * replay_mult

    if is_block_card(card):
        if "block" in desc_low and re.search(r"gain\s+\d+\s+block", desc_low):
            v = (8 if is_upg else 5)
            if player:
                v += get_player_status_amount(player, "DEXTERITY")
                if get_player_status_amount(player, "FRAIL") > 0:
                    v = int(v * 0.75)
            return max(0, v) * replay_mult
    # Phase 3a (sts2.dll Adroit.cs): Adroit enchantment grants `Amount` Block (ValueProp.Move) on play
    # even on Attacks / non-Block cards when extra card text isn't interpolated into `description`.
    if os.environ.get("STS2_PHASE3_MECH_V1", "1") != "0" and "ADROIT" in _extract_card_enchantment(card):
        _adr_amt = _get_card_enchantment_amount(card, default=0)
        if _adr_amt > 0:
            _dex_a = get_player_status_amount(player, "DEXTERITY") if player else 0
            _frail_a = 0.75 if (player and get_player_status_amount(player, "FRAIL") > 0) else 1.0
            return max(0, int((_adr_amt + _dex_a) * _frail_a)) * replay_mult
    return 0

_ORB_KIND_CACHE: Dict[str, str] = {}


def _orb_kind(orb):
    raw = orb.get("id") or orb.get("name") or ""
    if isinstance(raw, str):
        hit = _ORB_KIND_CACHE.get(raw)
        if hit is not None:
            return hit
        oid = raw.lower()
    else:
        oid = str(raw).lower()
    if "lightning" in oid:
        res = "lightning"
    elif "dark" in oid:
        res = "dark"
    elif "glass" in oid:
        res = "glass"
    elif "frost" in oid:
        res = "frost"
    elif "plasma" in oid:
        res = "plasma"
    else:
        res = ""
    if isinstance(raw, str) and len(_ORB_KIND_CACHE) < 256:
        _ORB_KIND_CACHE[raw] = res
    return res


def evoke_single_orb_damage(orb, enemy, alive_enemies=None, player=None):
    """
    Exact single-orb Evoke damage on `enemy` according to STS2 orb mechanics:
    - Glass Orb: Evoke deals `evoke_val` to ALL enemies (always hits `enemy`).
    - Lightning Orb: Evoke deals `evoke_val` (+ Thunder Power) to a random enemy (deterministic on `enemy` when 1 enemy alive).
    - Dark Orb: Evoke deals `evoke_val` to the enemy with the LOWEST HP (deterministic when `enemy` has the minimum HP among alive enemies).
    """
    if not orb or not enemy:
        return 0
    kind = _orb_kind(orb)
    ev_val = max(0, int(orb.get("evoke_val") or orb.get("evoke_amount") or orb.get("amount") or 0))
    alive = alive_enemies or [enemy]
    if kind == "glass":
        return ev_val
    if kind == "lightning":
        if len(alive) == 1:
            thunder = get_player_status_amount(player, "THUNDER")
            return ev_val + thunder
        return 0
    if kind == "dark":
        min_hp = min((e.get("hp", 9999) for e in alive), default=9999)
        if len(alive) == 1 or enemy.get("hp", 9999) <= min_hp:
            return ev_val
        return 0
    return 0


def compute_orb_eot_damage(enemy, orbs, alive_enemies=None, player=None):
    """
    End-of-Player-Turn passive (and Consuming Shadow evoke) Orb damage on `enemy` BEFORE enemies take their turn:
    - Glass Orb passive: deals `passive_val` to ALL enemies; rightmost orb (`orbs[0]`) triggers twice with `GOLD_PLATED_CABLES` (`p + max(0, p-1)`).
    - Lightning Orb passive: deals `passive_val` to a random enemy (deterministic when `len(alive_enemies) == 1`; `orbs[0]` triggers twice with `GOLD_PLATED_CABLES`).
    - Consuming Shadow Power: evokes leftmost `amount` orbs (`orbs[-amount:]`) at the end of turn!
    """
    if not orbs or not enemy:
        return 0
    alive = alive_enemies or [enemy]
    has_cables = player_has_relic(player, "GOLD_PLATED_CABLES")
    dmg = 0
    for idx, orb in enumerate(orbs):
        kind = _orb_kind(orb)
        pval = max(0, int(orb.get("passive_val") or 0))
        triggers = 2 if (idx == 0 and has_cables) else 1
        if kind == "glass":
            for t in range(triggers):
                dmg += max(0, pval - t)
        elif kind == "lightning" and len(alive) == 1:
            dmg += pval * triggers

    consuming_cnt = get_player_status_amount(player, "CONSUMING_SHADOW")
    if consuming_cnt > 0:
        for orb in orbs[-consuming_cnt:]:
            dmg += evoke_single_orb_damage(orb, enemy, alive_enemies=alive, player=player)
    return dmg


def advance_orb_queue(orbs_tuple, max_slots, card, target_enemy=None, alive_enemies=None, player=None, focus_delta=0, current_energy=3):
    """
    Pure-function STS2 Defect Orb queue simulator.
    Evaluates orb evocations (Shatter, Dualcast, Multi-Cast, Quadcast) and channel overflows.
    Returns (new_orbs_tuple, evoke_dmg_on_target, evoke_aoe_dmg, evoke_block, evoke_energy).
    """
    if not card:
        return orbs_tuple, 0, 0, 0, 0
    cid = card.get("id", "").upper()
    desc = card.get("description", "")
    desc_low = desc.lower()
    is_upg = card.get("is_upgraded", False)
    cur_focus = (get_player_status_amount(player, "FOCUS") if player else 0) + focus_delta
    alive = alive_enemies or ([target_enemy] if target_enemy else [])

    cur_orbs = list(dict(o) for o in (orbs_tuple or ()))
    target_dmg = 0
    aoe_dmg = 0
    evoke_blk = 0
    evoke_e = 0

    def evoke_orb(o, times=1):
        nonlocal target_dmg, aoe_dmg, evoke_blk, evoke_e
        if not o:
            return
        kind = _orb_kind(o)
        raw_ev = int(o.get("evoke_val") or o.get("evoke_amount") or o.get("amount") or 0)
        if kind in ("lightning", "frost") and focus_delta != 0:
            ev_val = max(0, raw_ev + (focus_delta - int(o.get("_focus_baked_delta", 0))))
        else:
            ev_val = max(0, raw_ev)
        for _ in range(times):
            if kind == "glass":
                aoe_dmg += ev_val
                if target_enemy:
                    target_dmg += ev_val
            elif kind == "lightning":
                if len(alive) <= 1:
                    thunder = get_player_status_amount(player, "THUNDER") if player else 0
                    target_dmg += ev_val + thunder
            elif kind == "dark":
                min_hp = min((e.get("hp", 9999) for e in alive), default=9999)
                if len(alive) <= 1 or (target_enemy and target_enemy.get("hp", 9999) <= min_hp):
                    target_dmg += ev_val
            elif kind == "frost":
                evoke_blk += ev_val
            elif kind == "plasma":
                evoke_e += 2

    # 1. Evoke active cards
    if cid == "SHATTER":
        mult = 2 if (is_upg or "twice" in desc_low) else 1
        for o in cur_orbs:
            evoke_orb(o, mult)
        return (), target_dmg, aoe_dmg, evoke_blk, evoke_e

    if cid in ["DUALCAST", "MULTI_CAST", "QUADCAST"]:
        if cur_orbs:
            first_orb = cur_orbs.pop(0)
            if cid == "DUALCAST":
                times = 2
            elif cid == "QUADCAST":
                times = 4
            else:
                times = _effective_x_value(current_energy, player) + (1 if is_upg else 0)
            evoke_orb(first_orb, times)
        return tuple(cur_orbs), target_dmg, aoe_dmg, evoke_blk, evoke_e

    if cid == "TESLA_COIL":
        mult = 2 if (is_upg or "twice" in desc_low) else 1
        for o in cur_orbs:
            if _orb_kind(o) == "lightning":
                raw_p = int(o.get("passive_val") or o.get("passive_amount") or 0)
                p_val_eff = (
                    max(0, raw_p + (focus_delta - int(o.get("_focus_baked_delta", 0))))
                    if focus_delta != 0
                    else max(0, raw_p)
                )
                target_dmg += p_val_eff * mult
        return tuple(cur_orbs), target_dmg, aoe_dmg, evoke_blk, evoke_e

    # 2. Channel cards
    chan_types = []
    if cid == "RAINBOW":
        chan_types = ["lightning", "frost", "dark"]
    elif cid == "TEMPEST":
        cnt = _effective_x_value(current_energy, player) + (1 if is_upg else 0)
        chan_types = ["lightning"] * cnt
    elif cid in ["ZAP", "BALL_LIGHTNING"]:
        chan_types = ["lightning"]
    elif cid in ["GLASSWORK", "REFRACT"]:
        cnt = 2 if (cid == "REFRACT" and is_upg) else (2 if "2 glass" in desc_low else 1)
        chan_types = ["glass"] * cnt
    elif cid in ["GLACIER"]:
        chan_types = ["frost", "frost"]
    elif cid in ["COLD_SNAP", "COOLHEADED"]:
        chan_types = ["frost"]
    elif cid in ["DARKNESS", "SHADOW_SHIELD", "NULL"]:
        chan_types = ["dark"]
    elif cid == "FUSION":
        chan_types = ["plasma"]
    elif cid == "METEOR_STRIKE":
        chan_types = ["plasma", "plasma", "plasma"]
    elif "channel" in desc_low:
        m_chan = re.search(r"channel\s+(\d+)?\s*(lightning|frost|dark|glass|plasma)", desc_low)
        if m_chan:
            cnt = int(m_chan.group(1)) if m_chan.group(1) else 1
            chan_types = [m_chan.group(2)] * cnt

    default_orb_vals = {
        "lightning": (3, 8),
        "frost": (2, 5),
        "dark": (6, 6),
        "glass": (4, 4),
        "plasma": (1, 2),
    }

    m_slots = max_slots if max_slots > 0 else 3
    for ctype_orb in chan_types:
        base_p, base_e = default_orb_vals.get(ctype_orb, (0, 0))
        p_val = max(0, base_p + (cur_focus if ctype_orb != "plasma" else 0))
        e_val = max(0, base_e + (cur_focus if ctype_orb != "plasma" else 0))
        new_orb = {
            "id": ctype_orb.capitalize(),
            "name": ctype_orb.capitalize(),
            "passive_val": p_val,
            "evoke_val": e_val,
            "base_p": base_p,
            "base_e": base_e,
            "_channeled_in_sim": True,
            "_focus_baked_delta": focus_delta if ctype_orb != "plasma" else 0,
        }
        if len(cur_orbs) >= m_slots:
            evoked = cur_orbs.pop(0)
            evoke_orb(evoked, 1)
        cur_orbs.append(new_orb)

    return tuple(cur_orbs), target_dmg, aoe_dmg, evoke_blk, evoke_e


def _is_exhaust_pile_replay_card_ce(card):
    """Returns True ONLY for cards that auto-play themselves from the Exhaust Pile (Howl from Beyond / Bombardment), NOT Eidolon or Knife Trap."""
    if not isinstance(card, dict):
        return False
    cid_e = _norm_card_id(card.get("id"))
    if cid_e in ("HOWL_FROM_BEYOND", "BOMBARDMENT"):
        return True
    if cid_e in ("EIDOLON", "KNIFE_TRAP"):
        return False
    desc_e = str(card.get("description") or "").lower()
    return ("if this is in your exhaust pile, play it" in desc_e)


_KNOWN_COLORLESS_CARD_IDS = frozenset({
    "DINGY_DAGGER", "THRUMMING_HATCHET",
    "FINESSE", "FLASH_OF_STEEL", "MASTER_OF_STRATEGY", "MIND_BLAST",
    "PROWESS", "PRODUCTION", "PANACHE", "PURITY", "MAYHEM", "ANOINTED",
    "JACKPOT", "SHOCKWAVE", "CATASTROPHE", "BEAT_DOWN", "ULTIMATE_STRIKE",
    "ULTIMATE_DEFEND", "PANIC_BUTTON", "DARK_SHACKLES",
    "SECRET_TECHNIQUE", "SECRET_WEAPON", "DRAMATIC_ENTRANCE", "THINKING_AHEAD",
    "HAND_OF_GREED", "APOTHEOSIS", "THE_GAMBIT", "ETERNAL_ARMOR", "STRATAGEM",
})


def _is_colorless_card(card):
    """Returns True if card is a Colorless card (uses STS2_MCP `is_colorless`/`pool` metadata first)."""
    if not isinstance(card, dict):
        return False
    if "is_colorless" in card and card["is_colorless"] is not None:
        return bool(card["is_colorless"])
    pool = str(card.get("pool") or "").strip().lower()
    if pool:
        return pool == "colorless"
    return _norm_card_id(card.get("id")) in _KNOWN_COLORLESS_CARD_IDS


def _safe_kusarigama_init(player, alive_enemy_count):
    kusa = get_player_relic(player, "KUSARIGAMA")
    if not kusa or alive_enemy_count != 1:
        return -1
    raw_cnt = kusa.get("counter")
    if raw_cnt is not None:
        try:
            val = int(raw_cnt)
            if val >= 0:
                return val % 3
        except (TypeError, ValueError):
            pass
    return int(player.get("attacks_played_this_turn") or 0) % 3


def compute_eot_auto_block(player, orbs=None, hand=None, current_block=None, attacks_played=None):
    """
    Computes guaranteed automatic Block gained at the end of the player's turn:
    - Frost Orbs passive (`passive_val`, twice on `orbs[0]` with `GOLD_PLATED_CABLES`, plus `CONSUMING_SHADOW` Frost evoke).
    - Plating Power (`amount`).
    - Cloak Clasp relic (`1` per card in hand).
    - Ripple Basin relic (`4` if no Attacks were played this turn and no Howl from Beyond in exhaust pile).
    - Orichalcum / Fake Orichalcum relic (`6` / `3` if player currently has 0 Block and no other EOT block).
    """
    if not player:
        return 0
    auto_blk = 0
    has_cables = player_has_relic(player, "GOLD_PLATED_CABLES")
    for idx, orb in enumerate(orbs or []):
        if _orb_kind(orb) == "frost":
            pval = max(0, int(orb.get("passive_val") or 0))
            triggers = 2 if (idx == 0 and has_cables) else 1
            auto_blk += pval * triggers
    consuming_cnt = get_player_status_amount(player, "CONSUMING_SHADOW")
    if consuming_cnt > 0 and orbs:
        for orb in orbs[-consuming_cnt:]:
            if _orb_kind(orb) == "frost":
                auto_blk += max(0, int(orb.get("evoke_val") or 0))

    auto_blk += get_player_status_amount(player, "PLATING")
    if player_has_relic(player, "CLOAK_CLASP") and hand is not None:
        auto_blk += len(hand)
    eff_attacks_played = attacks_played
    if eff_attacks_played is None and player.get("attacks_played_this_turn") is not None:
        try:
            eff_attacks_played = int(player.get("attacks_played_this_turn"))
        except (TypeError, ValueError):
            eff_attacks_played = None
    has_howl_in_exhaust = any(_is_exhaust_pile_replay_card_ce(c) for c in (player.get("exhaust_pile") or []))
    if player_has_relic(player, "RIPPLE_BASIN") and eff_attacks_played == 0 and not has_howl_in_exhaust:
        auto_blk += 4

    cur_blk = current_block if current_block is not None else int(player.get("block") or 0)
    if cur_blk == 0 and auto_blk == 0:
        if player_has_relic(player, "ORICHALCUM") and not player_has_relic(player, "FAKE_ORICHALCUM"):
            auto_blk += 6
        elif player_has_relic(player, "FAKE_ORICHALCUM"):
            auto_blk += 3
    return auto_blk


def compute_sim_eot_auto_block(sim, player):
    """
    Computes guaranteed automatic Block gained at the end of the turn for a beam search sim node:
    - Frost Orbs passive (using dynamic sim["orbs"] and sim["focus"])
    - Plating Power
    - Cloak Clasp relic (dynamic count of remaining hand cards in sim)
    - Ripple Basin relic (`4` if no Attacks played this turn)
    - Orichalcum / Fake Orichalcum (only if live block is 0 and no other EOT auto block and orichalcum_active is True)
    """
    if not player or not sim:
        return 0
    auto_blk = 0
    has_cables = player_has_relic(player, "GOLD_PLATED_CABLES")
    f_delta = int(sim.get("focus", 0))
    tot_focus = (get_player_status_amount(player, "FOCUS") if player else 0) + f_delta
    for idx, orb in enumerate(sim.get("orbs") or []):
        if _orb_kind(orb) == "frost":
            if orb.get("_channeled_in_sim"):
                base_p = int(orb.get("base_p", 2))
                pval = max(0, base_p + tot_focus)
            else:
                pval = max(0, int(orb.get("passive_val") or 0) + f_delta)
            triggers = 2 if (idx == 0 and has_cables) else 1
            auto_blk += pval * triggers
    consuming_cnt = get_player_status_amount(player, "CONSUMING_SHADOW")
    if consuming_cnt > 0 and sim.get("orbs"):
        for orb in sim["orbs"][-consuming_cnt:]:
            if _orb_kind(orb) == "frost":
                if orb.get("_channeled_in_sim"):
                    base_e = int(orb.get("base_e", 5))
                    ev_val = max(0, base_e + tot_focus)
                else:
                    ev_val = max(0, int(orb.get("evoke_val") or 0) + f_delta)
                auto_blk += ev_val

    auto_blk += get_player_status_amount(player, "PLATING") + int(sim.get("plating_delta", 0))
    if player_has_relic(player, "CLOAK_CLASP"):
        rem_cnt = len(sim.get("remaining", ())) + int(sim.get("unplayable_all_cnt", 0))
        auto_blk += rem_cnt
    if player_has_relic(player, "RIPPLE_BASIN") and int(sim.get("attacks_played_this_turn") or 0) == 0 and not sim.get("howl_in_exhaust", False):
        auto_blk += 4

    live_blk = int(sim.get("block", 0))
    if live_blk == 0 and auto_blk == 0:
        if player_has_relic(player, "ORICHALCUM") and not player_has_relic(player, "FAKE_ORICHALCUM"):
            auto_blk += 6
        elif player_has_relic(player, "FAKE_ORICHALCUM"):
            auto_blk += 3
    return auto_blk


def compute_passive_eot_damage(enemy, player, orbs=None, alive_enemies=None, round_num=1):
    """
    Total deterministic damage dealt to `enemy` at the end of the player's turn (BEFORE the enemy's turn starts):
    - Defect Orb EOT damage (Glass AOE + single-target Lightning + Consuming Shadow evoke)
    - Hailstorm Power (AOE at end of turn if player has at least 1 Frost Orb)
    - The Bomb Power (AOE at end of turn when countdown amount == 1)
    - Stone Calendar Relic (52 AOE at end of turn 7)
    """
    if not enemy:
        return 0
    dmg = compute_orb_eot_damage(enemy, orbs or [], alive_enemies=alive_enemies, player=player)
    if player:
        has_frost = any(_orb_kind(o) == "frost" for o in (orbs or []))
        if has_frost:
            dmg += get_player_status_amount(player, "HAILSTORM")
        for s in (player.get("status") or player.get("statuses") or player.get("powers") or []):
            sid = str(s.get("id", "")).upper()
            if "THE_BOMB" in sid and int(s.get("amount") or 0) == 1:
                m_b = re.search(r"deal\s+(\d+)\s+damage", str(s.get("description", "")), re.IGNORECASE)
                dmg += int(m_b.group(1)) if m_b else 40
        cal = get_player_relic(player, "STONE_CALENDAR")
        if cal and (round_num == 7 or cal.get("counter") == 7):
            m_c = re.search(r"deal\s+(\d+)\s+damage", str(cal.get("description", "")), re.IGNORECASE)
            dmg += int(m_c.group(1)) if m_c else 52
    return dmg


def compute_sim_passive_eot_damage(sim, enemy, player, alive_enemies=None, round_num=1):
    """
    Computes guaranteed passive EOT damage on `enemy` for a beam search sim node:
    - Defect Orb EOT damage using dynamic sim["orbs"] and sim["focus"]
      (Glass AOE + single-target Lightning if only 1 alive enemy + Consuming Shadow evoke)
    - Hailstorm Power (AOE if dynamic sim["orbs"] contains at least 1 Frost Orb)
    - The Bomb Power (AOE if countdown amount == 1)
    - Stone Calendar Relic (52 AOE at end of turn 7)
    """
    if not enemy or not sim:
        return 0
    orbs = sim.get("orbs") or []
    alive = alive_enemies or [enemy]
    has_cables = player_has_relic(player, "GOLD_PLATED_CABLES")
    f_delta = int(sim.get("focus", 0))
    base_focus = get_player_status_amount(player, "FOCUS") if player else 0
    tot_focus = base_focus + f_delta
    dmg = 0
    for idx, orb in enumerate(orbs):
        kind = _orb_kind(orb)
        if orb.get("_channeled_in_sim"):
            base_p = int(orb.get("base_p", 3 if kind == "lightning" else (4 if kind == "glass" else 0)))
            pval = max(0, base_p + (tot_focus if kind != "plasma" else 0))
        else:
            pval = max(0, int(orb.get("passive_val") or 0) + (f_delta if kind != "plasma" else 0))
        triggers = 2 if (idx == 0 and has_cables) else 1
        if kind == "glass":
            for t in range(triggers):
                dmg += max(0, pval - t)
        elif kind == "lightning" and len(alive) == 1:
            dmg += pval * triggers

    consuming_cnt = get_player_status_amount(player, "CONSUMING_SHADOW") if player else 0
    if consuming_cnt > 0 and orbs:
        for orb in orbs[-consuming_cnt:]:
            kind = _orb_kind(orb)
            if orb.get("_channeled_in_sim"):
                base_e = int(orb.get("base_e", 8 if kind == "lightning" else (4 if kind == "glass" else 6)))
                ev_val = max(0, base_e + (tot_focus if kind != "plasma" else 0))
            else:
                ev_val = max(0, int(orb.get("evoke_val") or 0) + (f_delta if kind != "plasma" else 0))
            if kind == "glass":
                dmg += ev_val
            elif kind == "lightning" and len(alive) <= 1:
                thunder = get_player_status_amount(player, "THUNDER") if player else 0
                dmg += ev_val + thunder
            elif kind == "dark":
                min_hp = min((int(e.get("hp", 9999)) for e in alive if isinstance(e, dict)), default=9999)
                if len(alive) <= 1 or int(enemy.get("hp", 9999)) <= min_hp:
                    dmg += ev_val

    if player:
        has_frost = any(_orb_kind(o) == "frost" for o in orbs)
        if has_frost:
            dmg += get_player_status_amount(player, "HAILSTORM")
        for s in (player.get("status") or player.get("statuses") or player.get("powers") or []):
            sid = str(s.get("id", "")).upper()
            if "THE_BOMB" in sid and int(s.get("amount") or 0) == 1:
                m_b = re.search(r"deal\s+(\d+)\s+damage", str(s.get("description", "")), re.IGNORECASE)
                dmg += int(m_b.group(1)) if m_b else 40
        cal = get_player_relic(player, "STONE_CALENDAR")
        if cal and (round_num == 7 or cal.get("counter") == 7):
            m_c = re.search(r"deal\s+(\d+)\s+damage", str(cal.get("description", "")), re.IGNORECASE)
            dmg += int(m_c.group(1)) if m_c else 52
    return dmg


def _is_sly_card(card: Dict[str, Any]) -> bool:
    if not isinstance(card, dict):
        return False
    cid = _norm_card_id(card.get("id"))
    if cid in ("FLICK_FLACK", "RICOCHET", "UNTOUCHABLE", "REFLEX", "TACTICIAN", "ABRASIVE", "MEMENTO_MORI", "SNEAKY"):
        return True
    desc_low = str(card.get("description") or "").lower()
    if desc_low.strip():
        return bool(re.search(r"(?:^|[.;\n,])\s*sly\s*(?:$|[.;\n,])", desc_low))
    for kw in (card.get("keywords") or []):
        kw_s = str(kw.get("name") or kw.get("id") or "" if isinstance(kw, dict) else kw).lower()
        if "sly" in kw_s:
            return True
    return False


def _parse_bad_status_token(st: str) -> Tuple[str, int]:
    s = str(st or "")
    if ":" in s:
        base, val_s = s.split(":", 1)
        try:
            return base, max(0, int(val_s))
        except (TypeError, ValueError):
            return base, 3
    return s, -1


def _invert_floor_mult(val: int, mult: float) -> int:
    if mult <= 0.0 or val <= 0:
        return max(0, int(val))
    b = int(math.ceil((float(val) - 1e-9) / mult))
    while b > 0 and int(b * mult + 1e-9) > val:
        b -= 1
    return max(0, b)


def compute_poison_turn_damage(poison_amt, accelerant_amt=0, is_intangible=False):
    """
    In STS2, Poison triggers at the START of the enemy's turn (BEFORE the enemy attacks),
    ignoring Block! With Accelerant Power (amount A), Poison triggers (1 + A) times, decreasing by 1 each tick.
    When the target has INTANGIBLE_POWER, each Poison tick is capped to 1 HP loss (Poison still decrements by 1 per tick).
    """
    if poison_amt <= 0:
        return 0
    ticks = 1 + max(0, int(accelerant_amt))
    total = 0
    cur = int(poison_amt)
    for _ in range(ticks):
        if cur <= 0:
            break
        total += 1 if is_intangible else cur
        cur -= 1
    return total


def estimate_card_poison(card, enemy=None, player=None, alive_enemy_count=1, enemy_poison_override=None):
    """
    Returns (poison_added, extra_accelerant_ticks, triggers_immediately) for a card on `enemy`.
    Accounts for Snecko Skull (+1 Poison per application) and Bouncing Flask / Bubble Bubble conditions.
    """
    cid = card.get("id", "").upper()
    desc = card.get("description", "")
    desc_low = desc.lower()
    if "poison" not in desc_low and "accelerant" not in desc_low and cid != "ACCELERANT":
        return 0, 0, False
    is_upg = card.get("is_upgraded", False)
    snecko_bonus = 1 if player_has_relic(player, "SNECKO_SKULL") else 0

    replay_mult = 1 + get_card_replay_count(card)
    if cid == "ACCELERANT":
        m_acc = re.search(r"(\d+)\s+additional", desc_low)
        return 0, (int(m_acc.group(1)) if m_acc else (2 if is_upg else 1)) * replay_mult, False
    if card.get("type") == "Power" or "start of your turn" in desc_low or "whenever" in desc_low:
        return 0, 0, False
    if cid == "BUBBLE_BUBBLE":
        has_p = (enemy_poison_override > 0) if enemy_poison_override is not None else enemy_has_status(enemy, "POISON")
        if not has_p:
            return 0, 0, False
    if cid == "BOUNCING_FLASK" and alive_enemy_count > 1:
        return 0, 0, False

    m_p = re.search(r"[Aa]pply\s+(\d+)\s+[Pp]oison", desc)
    if not m_p:
        return 0, 0, False
    val = (int(m_p.group(1)) + snecko_bonus) * replay_mult
    if cid == "BOUNCING_FLASK":
        m_t = re.search(r"(\d+)\s+times", desc_low)
        hits = int(m_t.group(1)) if m_t else (4 if is_upg else 3)
        val = (int(m_p.group(1)) + snecko_bonus) * hits * replay_mult
    triggers_now = (cid == "OUTBREAK" or "triggers immediately" in desc_low)
    return val, 0, triggers_now


def estimate_card_doom(card, enemy=None, player=None, attack_dmg_dealt=0, enemy_doom_override=None):
    """
    Returns (doom_added, executes_immediately) for a card on `enemy`.
    Note: Doom normally kills at the END of the enemy's turn (AFTER the enemy attacks!),
    except `END_OF_DAYS` which kills enemies with Doom >= HP immediately!
    """
    if card.get("type") == "Power":
        return 0, False
    cid = _norm_card_id(card.get("id"))
    desc = card.get("description", "")
    desc_low = desc.lower()
    replay_mult = 1 + get_card_replay_count(card)
    reaper_mult = get_player_status_amount(player, "REAPER_FORM")
    if "doom" not in desc_low and reaper_mult == 0 and cid != "BLIGHT_STRIKE":
        return 0, False
    doom_added = 0
    if reaper_mult > 0 and card.get("type") == "Attack" and attack_dmg_dealt > 0:
        doom_added += attack_dmg_dealt * reaper_mult
    if cid == "BLIGHT_STRIKE":
        doom_added += max(0, attack_dmg_dealt)
        return doom_added, False
    if cid == "NO_ESCAPE":
        # STS2 v0.115.0: Apply 10(15) Doom, plus an additional 5 Doom for every 10 Doom already on this enemy.
        is_upg = bool(card.get("is_upgraded") or "+" in str(card.get("name") or ""))
        m_d_ne = re.search(r"[Aa]pply\s+(\d+)\s+[Dd]oom", desc)
        base_ne = int(m_d_ne.group(1)) if m_d_ne else (15 if is_upg else 10)
        cur_d = (
            max(0, int(enemy_doom_override))
            if enemy_doom_override is not None
            else (get_enemy_status_amount(enemy, "DOOM") if enemy else 0)
        )
        # If tooltip already baked "(Apply X Doom)" and no live override was given, preserve tooltip for first hit.
        m_calc_ne = re.search(r"\([Aa]pply\s+(\d+)\s+[Dd]oom\)", desc) if enemy_doom_override is None else None
        for _ri in range(replay_mult):
            if _ri == 0 and m_calc_ne:
                step_d = int(m_calc_ne.group(1))
            else:
                step_d = base_ne + 5 * (cur_d // 10)
            doom_added += step_d
            cur_d += step_d
        return doom_added, False
    m_calc_doom = re.search(r"\([Aa]pply\s+(\d+)\s+[Dd]oom\)", desc)
    if m_calc_doom:
        doom_added += int(m_calc_doom.group(1)) * replay_mult
    else:
        m_d = re.search(r"[Aa]pply\s+(\d+)\s+[Dd]oom", desc)
        if m_d and "random enemy" not in desc_low and "yourself" not in desc_low:
            doom_added += int(m_d.group(1)) * replay_mult
    return doom_added, (cid == "END_OF_DAYS" or "kill enemies with at least as much doom" in desc_low)

def estimate_card_orb_damage(card, current_energy=3, enemy=None, orbs=None, orb_empty_slots=0, alive_enemies=None, player=None):
    """
    Calculates additional Orb Evoke / Trigger / Channel-Overflow damage dealt to `enemy` by playing `card`:
    - TESLA_COIL: Triggers all Lightning Orbs against `enemy` (twice if upgraded) — targeted even when multiple enemies are alive!
    - SHATTER: Evokes all Orbs twice!
    - DUALCAST / MULTI_CAST / QUADCAST: Evokes rightmost Orb (`orbs[0]`) 2 / X (X+1) / 4 times!
    - Channel cards (ZAP, BALL_LIGHTNING, COLD_SNAP, COOLHEADED, GLACIER, GLASSWORK, REFRACT, DARKNESS, RAINBOW, TEMPEST):
      if channeling overflows `orb_empty_slots`, evokes frontmost orb(s), plus adds newly channeled Glass/Lightning EOT passive!
    """
    if not enemy:
        return 0
    cid = card.get("id", "").upper()
    desc = card.get("description", "")
    desc_low = desc.lower()
    is_upg = card.get("is_upgraded", False)
    orb_list = list(orbs or [])
    alive = alive_enemies or [enemy]
    extra_dmg = 0

    if cid == "TESLA_COIL":
        mult = 2 if (is_upg or "twice" in desc_low) else 1
        for o in orb_list:
            if _orb_kind(o) == "lightning":
                extra_dmg += max(0, int(o.get("passive_val") or 0)) * mult
        return extra_dmg

    if cid == "SHATTER":
        mult = 2 if "twice" in desc_low else 1
        for o in orb_list:
            extra_dmg += evoke_single_orb_damage(o, enemy, alive_enemies=alive, player=player) * mult
        return extra_dmg

    if cid in ["DUALCAST", "MULTI_CAST", "QUADCAST"] and orb_list:
        if cid == "DUALCAST":
            times = 2
        elif cid == "QUADCAST":
            times = 4
        else:
            times = _effective_x_value(current_energy, player) + (1 if is_upg else 0)
        return evoke_single_orb_damage(orb_list[0], enemy, alive_enemies=alive, player=player) * times

    # Channel overflow + newly channeled Orb EOT passive
    if "channel" in desc_low and (orb_list or (player and (player.get("orb_slots") or 0) > 0)):
        chan_types = []
        if cid == "RAINBOW":
            chan_types = ["lightning", "frost", "dark"]
        elif cid == "TEMPEST":
            cnt = _effective_x_value(current_energy, player) + (1 if is_upg else 0)
            chan_types = ["lightning"] * cnt
        elif cid in ["ZAP", "BALL_LIGHTNING"]:
            chan_types = ["lightning"]
        elif cid in ["GLASSWORK", "REFRACT"]:
            cnt = 2 if (cid == "REFRACT" and is_upg) else (2 if "2 glass" in desc_low else 1)
            chan_types = ["glass"] * cnt
        elif cid in ["GLACIER"]:
            chan_types = ["frost", "frost"]
        elif cid in ["COLD_SNAP", "COOLHEADED"]:
            chan_types = ["frost"]
        elif cid in ["DARKNESS", "SHADOW_SHIELD", "NULL"]:
            chan_types = ["dark"]
        elif cid == "FUSION":
            chan_types = ["plasma"]
        elif cid == "METEOR_STRIKE":
            chan_types = ["plasma", "plasma", "plasma"]

        focus = get_player_status_amount(player, "FOCUS")
        empty = max(0, int(orb_empty_slots or 0))
        evoke_idx = 0
        for ctype_orb in chan_types:
            if empty > 0:
                empty -= 1
            elif evoke_idx < len(orb_list):
                extra_dmg += evoke_single_orb_damage(orb_list[evoke_idx], enemy, alive_enemies=alive, player=player)
                evoke_idx += 1
            if ctype_orb == "glass":
                extra_dmg += max(0, 4 + focus)
            elif ctype_orb == "lightning" and len(alive) == 1:
                extra_dmg += max(0, 3 + focus)

    return extra_dmg


def _is_finisher_card(cid: str, desc_low: str) -> bool:
    """Identifies Finisher-style Attacks whose hit count scales with Attacks already played this turn."""
    if cid == "STOMP" or "costs 1 less" in desc_low or "cost 1 less" in desc_low:
        return False
    return cid == "FINISHER" or ("damage for each attack" in desc_low and "played this turn" in desc_low)


def _estimate_card_hit_count(card, current_energy=3, orbs=None, stars_gained_this_turn=0, attacks_played_this_turn=0, bonus_melodies=0, player=None, current_stars=None, melodies=None):
    if card.get("type") == "Power":
        return 0
    desc_low = (card.get("description") or "").lower()
    cid = card.get("id", "").upper()
    is_upg = card.get("is_upgraded", False)
    m_dyn_hits = re.search(r"\(hits\s+(\d+)\s+times?\)", desc_low)
    if m_dyn_hits:
        base_h = int(m_dyn_hits.group(1))
        if cid == "RADIATE":
            return base_h + stars_gained_this_turn
        if cid == "BARRAGE":
            return len(orbs or [])
        if _is_finisher_card(cid, desc_low):
            return base_h + max(0, int(attacks_played_this_turn or 0))
        if cid in ("RHYTHM_STRIKE", "MELODIC_SHOT") or "additional time for each melody" in desc_low:
            return base_h + max(0, int(bonus_melodies or 0))
        return base_h
    if cid in ("RHYTHM_STRIKE", "MELODIC_SHOT") or "additional time for each melody" in desc_low:
        return 1 + max(0, int(bonus_melodies or 0))
    if _is_finisher_card(cid, desc_low):
        return max(0, int(attacks_played_this_turn or 0))
    if "BLADE_DANCE" in cid:
        return 4 if is_upg else 3
    if "CLOAK_AND_DAGGER" in cid:
        return 2 if is_upg else 1
    if _norm_card_id(cid) == "KNIFE_TRAP":
        return len(_get_exhaust_shiv_upgrades(player))
    if cid in ["HIDDEN_DAGGERS", "SHIV", "TIMES_UP"]:
        return 1
    if cid == "RADIATE":
        return stars_gained_this_turn
    if cid == "BARRAGE":
        return len(orbs or [])
    if cid == "WAH_BLAST" or ("cho" in desc_low and "ki" in desc_low and "melody" in desc_low and "twice" in desc_low):
        return 2 if _wah_blast_has_melody(player=player, melodies=melodies) else 1
    if cid in ("DISMANTLE", "SPITE", "DARKNESS") or "if the enemy is vulnerable, hits" in desc_low or "if you lost hp this turn, hits" in desc_low or "trigger the passive ability of all dark orbs" in desc_low:
        return 1
    if "twice" in desc_low and "evoke" not in desc_low and "lightning" not in desc_low:
        return 2
    if "thrice" in desc_low or "three times" in desc_low:
        return 3
    desc_for_hits_hc = re.sub(r"aim\s+affects\s+this\s+card\s+\d+\s+times?", "", desc_low)
    m_times = re.search(r"(\d+)\s+times", desc_for_hits_hc)
    if m_times and "evoke" not in desc_low:
        return int(m_times.group(1))
    if _is_x_star_card(card) and "x times" in desc_low and "evoke" not in desc_low:
        eff_s = current_stars if current_stars is not None else int((player or {}).get("stars") or 0)
        return max(0, int(eff_s))
    if str(card.get("cost", "")).upper() == "X" and "x times" in desc_low and "evoke" not in desc_low:
        return _effective_x_value(current_energy, player)
    return 1


def _player_atk_debuff_mult(player: Optional[Dict[str, Any]]) -> float:
    if not player:
        return 1.0
    weak_m = 0.75 if get_player_status_amount(player, "WEAK") > 0 else 1.0
    shrink_m = 0.7 if get_player_status_amount(player, "SHRINK") > 0 else 1.0
    return weak_m * shrink_m


def _calc_vuln_mult(is_vuln: bool, cruelty_pct: float = 0.0, has_debilitate: bool = False) -> float:
    if not is_vuln:
        return 1.0
    base = 2.0 if has_debilitate else 1.5
    return base + (float(cruelty_pct or 0.0) / 100.0)


def _calc_weak_mult(has_krane: bool = False, has_debilitate: bool = False) -> float:
    if has_debilitate:
        # DEBILITATE doubles Weak's reduction (25% -> 50%; conservatively leave Paper Krane un-doubled pending IL check).
        return 0.50
    return 0.60 if has_krane else 0.75


def estimate_card_damage(card, current_energy=3, enemy=None, force_vulnerable=False, force_weak=False, orbs=None, orb_empty_slots=0, alive_enemies=None, player=None, vigor_consumed=False, osty_hp_bonus=0, accuracy=None, stars_gained_this_turn=0, include_orb_damage=True, attacks_played_this_turn=0, aim_consumed=False, aim_bonus=0, force_impaled=False, apply_enemy_caps=True, bonus_melodies=0, arrows_available=None, flutter_override=None, current_player_block=None, enemy_doom_override=None, slow_override=None, current_stars=None, melodies=None, quietus_bonus_mult=1, dislike_you_pct=0, honing_bonus_pct=0, serrated_arrows_pct=None, exhaust_shivs=None, shiv_played_this_turn=False, phantom_blades=None):
    # Power cards (e.g. Inferno, Panache, Hailstorm, Thunder, Serpent Form) NEVER deal direct instant damage on play!
    if card.get("type") == "Power":
        return 0
    desc = card.get("description", "")
    desc_low = desc.lower()
    cid = card.get("id", "").upper()
    norm_cid = _norm_card_id(cid)
    # Delayed or reactive Skills NEVER deal immediate direct damage on play (prevents false same-turn lethal hallucinations!)
    if cid in ("THE_BOMB", "GOD_BYRD", "FLAME_BARRIER"):
        return 0
    is_upg = _card_is_upgraded_flag(card)
    replay_mult = 1 + get_card_replay_count(card)
    acc_val = accuracy if accuracy is not None else (get_player_status_amount(player, "ACCURACY") if player else 0)
    pb_val = phantom_blades if phantom_blades is not None else (get_player_status_amount(player, "PHANTOM_BLADES") if player else 0)

    # Dynamic "(Hits X times)" check (e.g., Radiate / Barrage / Finisher / Rhythm Strike before/after conditions met)
    m_dyn_hits = re.search(r"\(hits\s+(\d+)\s+times?\)", desc_low)
    dyn_hits = None
    if m_dyn_hits:
        base_h = int(m_dyn_hits.group(1))
        if cid == "RADIATE":
            dyn_hits = base_h + stars_gained_this_turn
        elif cid == "BARRAGE":
            dyn_hits = len(orbs or [])
        elif _is_finisher_card(cid, desc_low):
            dyn_hits = base_h + max(0, int(attacks_played_this_turn or 0))
        elif cid in ("RHYTHM_STRIKE", "MELODIC_SHOT") or "additional time for each melody" in desc_low:
            dyn_hits = base_h + max(0, int(bonus_melodies or 0))
        else:
            dyn_hits = base_h
        if dyn_hits == 0:
            return 0
    elif cid in ("RHYTHM_STRIKE", "MELODIC_SHOT") or "additional time for each melody" in desc_low:
        dyn_hits = 1 + max(0, int(bonus_melodies or 0))
    elif _is_finisher_card(cid, desc_low):
        dyn_hits = max(0, int(attacks_played_this_turn or 0))
        if dyn_hits == 0:
            return 0
    hits = 1
    player_atk_debuff_mult = _player_atk_debuff_mult(player)
    player_str_val = get_player_status_amount(player, "STRENGTH") if player else 0
    if "BLADE_DANCE" in cid:
        hits = 4 if is_upg else 3
        pb_first = pb_val if not shiv_played_this_turn else 0
        first_hit = max(0, int((4 + player_str_val + acc_val + pb_first) * player_atk_debuff_mult))
        other_hit = max(0, int((4 + player_str_val + acc_val) * player_atk_debuff_mult))
        base_dmg = first_hit + other_hit * (hits - 1)
    elif "CLOAK_AND_DAGGER" in cid:
        hits = 2 if is_upg else 1
        pb_first = pb_val if not shiv_played_this_turn else 0
        first_hit = max(0, int((4 + player_str_val + acc_val + pb_first) * player_atk_debuff_mult))
        other_hit = max(0, int((4 + player_str_val + acc_val) * player_atk_debuff_mult))
        base_dmg = first_hit + other_hit * (hits - 1)
    elif norm_cid == "KNIFE_TRAP":
        exh_shivs = tuple(exhaust_shivs) if exhaust_shivs is not None else _get_exhaust_shiv_upgrades(player)
        hits = len(exh_shivs)
        if hits == 0:
            return 0
        base_dmg = 0
        for sh_i, sh_upg in enumerate(exh_shivs):
            sh_base = 6 if (is_upg or sh_upg) else 4
            pb_add = pb_val if (sh_i == 0 and not shiv_played_this_turn) else 0
            base_dmg += max(0, int((sh_base + player_str_val + acc_val + pb_add) * player_atk_debuff_mult))
    elif cid in ["HIDDEN_DAGGERS", "SHIV"]:
        m_calc = re.search(r"\([Dd]eals?\s+(\d+)\s+damage\)", desc)
        m_hit = re.search(r"[Dd]eal\s+(\d+)\s+damage", desc)
        if m_calc:
            hit_dmg = int(m_calc.group(1))
        elif m_hit:
            hit_dmg = int(m_hit.group(1))
        else:
            hit_dmg = 6 if is_upg else 4
        if accuracy is not None:
            hit_dmg += accuracy
        # Note: in STS2 v0.115.0 (both live STS2_MCP and headless Sts2Headless),
        # Shiv cards in hand already format Accuracy, Strength, and (before 1st Shiv) Phantom Blades
        # into "Deal X damage.", so only add them here when description did not match.
        if "SHIV" in cid and not m_calc and not m_hit:
            if player:
                hit_dmg += player_str_val
            if pb_val > 0 and not shiv_played_this_turn:
                hit_dmg += pb_val
            hit_dmg = max(0, int(hit_dmg * player_atk_debuff_mult))
        base_dmg = hit_dmg
    elif cid == "RADIATE":
        hits = dyn_hits if dyn_hits is not None else stars_gained_this_turn
        hit_dmg = 4 if is_upg else 3
        base_dmg = hit_dmg * hits
    elif cid == "BODY_SLAM" or ("damage equal to your" in desc_low and "block" in desc_low):
        cur_blk = current_player_block if current_player_block is not None else int((player or {}).get("block", 0))
        base_dmg = cur_blk
    elif cid == "TIMES_UP":
        dyn_doom = (
            int(enemy_doom_override)
            if enemy_doom_override is not None
            else int((enemy.get("doom") if isinstance(enemy, dict) else 0) or get_enemy_status_amount(enemy, "DOOM"))
        )
        if dyn_doom > 0:
            base_dmg = dyn_doom
        else:
            m_calc = re.search(r"\([Dd]eals?\s+(\d+)\s+damage\)", desc)
            base_dmg = int(m_calc.group(1)) if m_calc else 0
    elif cid == "BARRAGE":
        m_hit = re.search(r"[Dd]eal\s+(\d+)\s+damage", desc)
        hit_dmg = int(m_hit.group(1)) if m_hit else (6 if is_upg else 4)
        hits = dyn_hits if dyn_hits is not None else len(orbs or [])
        base_dmg = hit_dmg * hits
    else:
        match = re.search(r"[Dd]eals?\s+(\d+)\s+damage", desc)
        m_calc_dmg = re.search(r"\([Dd]eals?\s+(\d+)\s+damage\)", desc)
        if match or m_calc_dmg:
            hit_dmg = int(m_calc_dmg.group(1)) if m_calc_dmg else int(match.group(1))
            if vigor_consumed and card.get("type") == "Attack" and player and not is_osty_attack(card):
                vigor = get_player_status_amount(player, "VIGOR")
                if vigor > 0:
                    hit_dmg = max(1, hit_dmg - int(vigor * player_atk_debuff_mult))
            if _card_shoots_arrow(card):
                eff_arrows = arrows_available
                if eff_arrows is None and isinstance(player, dict) and player.get("arrows") is not None:
                    try:
                        eff_arrows = int(player["arrows"])
                    except Exception:
                        eff_arrows = None
                if eff_arrows is not None and eff_arrows <= 0:
                    return 0
                aim_mult = _card_aim_multiplier(card)
                if aim_consumed and player:
                    init_aim = get_player_status_amount(player, "AIM")
                    if init_aim > 0:
                        hit_dmg = max(0, hit_dmg - int(init_aim * aim_mult * player_atk_debuff_mult))
                if aim_bonus > 0:
                    hit_dmg += int(aim_bonus * aim_mult * player_atk_debuff_mult)
            if cid == "WAH_SYMPHONY" and not m_calc_dmg and (card.get("stats") or {}).get("calculateddamage") is None:
                _m_ws = re.search(r"deals?\s+(\d+)\s+additional\s+damage\s+for\s+all\s+your", desc_low)
                if _m_ws and isinstance(player, dict):
                    _ws_per = int(_m_ws.group(1))
                    _ws_cnt = 0
                    for _pk in ("hand", "draw_pile", "discard_pile", "exhaust_pile"):
                        for _pc in (player.get(_pk) or ()):
                            if isinstance(_pc, dict):
                                _pm = _card_melodies(_pc)
                                if "CHO" in _pm or "KI" in _pm:
                                    _ws_cnt += 1
                    hit_dmg += _ws_per * _ws_cnt
            if cid == "NAIL" and not (force_impaled or enemy_has_status(enemy, "IMPALED")):
                return 0
            if norm_cid == "PACTS_END" and os.environ.get("STS2_P0_MECHANICS_V1", "1") != "0":
                if isinstance(player, dict) and "exhaust_pile" in player:
                    if len(player.get("exhaust_pile") or ()) < 3:
                        return 0
            if cid == "WAH_HAMMER" and force_impaled and not enemy_has_status(enemy, "IMPALED"):
                hit_dmg *= 2
            if dyn_hits is not None:
                hits = dyn_hits
            elif m_dyn_hits:
                hits = int(m_dyn_hits.group(1))
            elif cid == "WAH_BLAST" or ("cho" in desc_low and "ki" in desc_low and "melody" in desc_low and "twice" in desc_low):
                hits = 2 if _wah_blast_has_melody(player=player, melodies=melodies) else 1
            elif cid == "DISMANTLE" or "if the enemy is vulnerable, hits" in desc_low:
                hits = 2 if (force_vulnerable or (enemy and get_enemy_status_amount(enemy, "VULNERABLE") > 0)) else 1
            elif cid == "SPITE" or "if you lost hp this turn, hits" in desc_low:
                hits = 1
            elif cid == "DARKNESS" or "trigger the passive ability of all dark orbs" in desc_low:
                hits = 1
            elif "twice" in desc_low and "evoke" not in desc_low and "lightning" not in desc_low:
                hits = 2
            elif "thrice" in desc_low or "three times" in desc_low:
                hits = 3
            else:
                desc_for_hits = re.sub(r"aim\s+affects\s+this\s+card\s+\d+\s+times?", "", desc_low)
                m_times = re.search(r"(\d+)\s+times", desc_for_hits)
                if m_times and "evoke" not in desc_low:
                    hits = int(m_times.group(1))
                elif _is_x_star_card(card) and "x times" in desc_low and "evoke" not in desc_low:
                    eff_s = current_stars if current_stars is not None else int((player or {}).get("stars") or 0)
                    hits = max(0, int(eff_s))
                    if hits == 0:
                        return 0
                elif str(card.get("cost", "")).upper() == "X" and "x times" in desc_low and "evoke" not in desc_low:
                    hits = _effective_x_value(current_energy, player)
            base_dmg = hit_dmg * hits
        elif card.get("type") == "Attack":
            cost = str(card.get("cost", "1"))
            base_dmg = 4 if cost == "0" else (7 if cost == "1" else (14 if cost == "2" else 20))
        else:
            base_dmg = 0

    if osty_hp_bonus > 0 and (
        cid in ("UNLEASH", "PROTECTOR")
        or "osty's current hp" in desc_low
        or "osty's max hp" in desc_low
    ):
        base_dmg += osty_hp_bonus * hits

    if base_dmg > 0 and (card.get("type") == "Attack" or "BLADE_DANCE" in cid or "CLOAK_AND_DAGGER" in cid or norm_cid == "KNIFE_TRAP"):
        # Note: McpMod.StateBuilder.cs renders hand cards with PileType.Hand (without target), so Vulnerable is NOT yet multiplied in `desc`!
        is_vuln = force_vulnerable or enemy_has_status(enemy, "VULNERABLE")
        tracking_pct = get_player_status_amount(player, "TRACKING") if player else 0
        is_tracked_weak = bool(tracking_pct > 0 and (force_weak or enemy_has_status(enemy, "WEAK")))
        atk_mult = 1.0
        if is_vuln:
            cruelty = get_player_status_amount(player, "CRUELTY")
            has_deb = bool(enemy is not None and enemy_has_status(enemy, "DEBILITATE"))
            atk_mult *= _calc_vuln_mult(True, cruelty, has_deb)
        if is_tracked_weak:
            atk_mult *= (1.0 + tracking_pct / 100.0)
        eff_slow = (
            max(0, int(slow_override))
            if slow_override is not None
            else (get_enemy_slow_stacks(enemy, player=player) if enemy is not None else 0)
        )
        if eff_slow > 0:
            atk_mult *= (1.0 + 0.10 * eff_slow)
        eff_serrated = (
            max(0, int(serrated_arrows_pct))
            if serrated_arrows_pct is not None
            else (get_player_status_amount(player, "SERRATED_ARROWS") if player else 0)
        )
        if eff_serrated > 0 and (force_impaled or enemy_has_status(enemy, "IMPALED")):
            atk_mult *= (1.0 + eff_serrated / 100.0)
        if _card_shoots_arrow(card):
            if honing_bonus_pct > 0:
                atk_mult *= (1.0 + honing_bonus_pct / 100.0)
            if quietus_bonus_mult > 1:
                atk_mult *= float(quietus_bonus_mult)
            if dislike_you_pct > 0:
                atk_mult *= (1.0 + dislike_you_pct / 100.0)
        if atk_mult != 1.0:
            if hits > 1:
                per_h = base_dmg // hits
                rem_h = base_dmg - per_h * hits
                base_dmg = int(per_h * atk_mult) * hits + int(rem_h * atk_mult)
            else:
                base_dmg = int(base_dmg * atk_mult)
        eff_flutter = (
            max(0, int(flutter_override))
            if flutter_override is not None
            else (get_enemy_status_amount(enemy, "FLUTTER") if enemy is not None else 0)
        )
        if eff_flutter > 0:
            if hits <= 1:
                base_dmg = int(base_dmg * 0.5)
            elif eff_flutter >= hits:
                per_h = base_dmg // hits
                rem_h = base_dmg - per_h * hits
                base_dmg = int(per_h * 0.5) * hits + (rem_h // 2)
            else:
                per_h = base_dmg // hits
                rem_h = base_dmg - per_h * hits
                base_dmg = int(per_h * 0.5) * eff_flutter + per_h * (hits - eff_flutter) + rem_h

    # Enemy Intangible / Slippery caps each hit to 1 damage
    is_intangible = bool(apply_enemy_caps and enemy is not None and enemy_has_status(enemy, "INTANGIBLE"))
    slip = get_enemy_status_amount(enemy, "SLIPPERY") if (apply_enemy_caps and enemy is not None and enemy_has_status(enemy, "SLIPPERY")) else 0

    def _apply_hit_caps(d_val: int) -> int:
        if d_val <= 0:
            return 0
        if is_intangible:
            return min(d_val, hits)
        if slip > 0:
            tot_h = max(1, hits)
            if slip >= tot_h:
                return min(d_val, tot_h)
            per_h = d_val // tot_h
            rem_h = d_val - per_h * tot_h
            return slip + per_h * (tot_h - slip) + rem_h
        return d_val

    dmg_cast1 = _apply_hit_caps(base_dmg)

    # Add Orb Evoke / Trigger / Channel-Overflow damage from this card
    if include_orb_damage:
        orb_dmg = estimate_card_orb_damage(
            card,
            current_energy=current_energy,
            enemy=enemy,
            orbs=orbs,
            orb_empty_slots=orb_empty_slots,
            alive_enemies=alive_enemies,
            player=player,
        )
    else:
        orb_dmg = 0

    if replay_mult > 1:
        vigor_delta = 0
        if not vigor_consumed and card.get("type") == "Attack" and player:
            vigor = get_player_status_amount(player, "VIGOR")
            if vigor > 0:
                is_vuln = force_vulnerable or (enemy_has_status(enemy, "VULNERABLE") if enemy else False)
                v_mult = (1.5 + (get_player_status_amount(player, "CRUELTY") / 100.0)) if is_vuln else 1.0
                eff_flutter_v = (
                    max(0, int(flutter_override))
                    if flutter_override is not None
                    else (get_enemy_status_amount(enemy, "FLUTTER") if enemy is not None else 0)
                )
                if eff_flutter_v > 0:
                    v_mult *= 0.5
                vigor_delta = int(vigor * hits * player_atk_debuff_mult * v_mult)

        aim_delta = 0
        if _card_shoots_arrow(card) and player:
            init_aim = get_player_status_amount(player, "AIM")
            if init_aim > 0:
                aim_mult = _card_aim_multiplier(card)
                is_vuln = force_vulnerable or (enemy_has_status(enemy, "VULNERABLE") if enemy else False)
                v_mult = (1.5 + (get_player_status_amount(player, "CRUELTY") / 100.0)) if is_vuln else 1.0
                eff_flut = max(0, int(flutter_override)) if flutter_override is not None else (get_enemy_status_amount(enemy, "FLUTTER") if enemy else 0)
                if eff_flut > 0:
                    v_mult *= 0.5
                aim_delta = int(init_aim * aim_mult * player_atk_debuff_mult * v_mult)

        pb_replay_delta = 0
        if (
            pb_val > 0
            and not shiv_played_this_turn
            and ("BLADE_DANCE" in cid or "CLOAK_AND_DAGGER" in cid or norm_cid in ("KNIFE_TRAP", "SHIV"))
        ):
            is_vuln_pb = force_vulnerable or (enemy_has_status(enemy, "VULNERABLE") if enemy else False)
            v_mult_pb = _calc_vuln_mult(
                is_vuln_pb,
                get_player_status_amount(player, "CRUELTY") if player else 0,
                bool(enemy is not None and enemy_has_status(enemy, "DEBILITATE")),
            )
            eff_flut_pb = (
                max(0, int(flutter_override))
                if flutter_override is not None
                else (get_enemy_status_amount(enemy, "FLUTTER") if enemy is not None else 0)
            )
            if eff_flut_pb > 0:
                v_mult_pb *= 0.5
            pb_replay_delta = int(pb_val * player_atk_debuff_mult * v_mult_pb)

        if _card_shoots_arrow(card):
            eff_arrows = arrows_available
            if eff_arrows is None and isinstance(player, dict) and player.get("arrows") is not None:
                try:
                    eff_arrows = int(player["arrows"])
                except Exception:
                    eff_arrows = None
            if eff_arrows is not None and eff_arrows <= 1:
                dmg_replay = 0
            else:
                dmg_no_bonuses = max(0, base_dmg - vigor_delta - aim_delta - pb_replay_delta)
                dmg_replay = _apply_hit_caps(dmg_no_bonuses)
        else:
            dmg_no_bonuses = max(0, base_dmg - vigor_delta - aim_delta - pb_replay_delta)
            dmg_replay = _apply_hit_caps(dmg_no_bonuses)

        res_dmg = dmg_cast1 + (replay_mult - 1) * dmg_replay + orb_dmg
    else:
        res_dmg = dmg_cast1 + orb_dmg
    res_dmg = max(0, res_dmg)
    if apply_enemy_caps and res_dmg > 0 and enemy is not None:
        htk_cap = get_enemy_status_amount(enemy, "HARD_TO_KILL")
        if htk_cap > 0:
            res_dmg = min(res_dmg, htk_cap * max(1, hits) * replay_mult)
        if enemy_has_status(enemy, "HARDENED_SHELL"):
            hs_cap = get_enemy_status_amount(enemy, "HARDENED_SHELL")
            e_blk = int(enemy.get("block") or 0)
            res_dmg = min(res_dmg, e_blk + max(0, hs_cap))
    return res_dmg

def extract_card_self_take_damage(
    card: Dict[str, Any],
    alive_enemies: Optional[List[Dict[str, Any]]] = None,
) -> int:
    """
    Extracts blockable self-damage taken immediately upon playing `card`
    (e.g. `Galvanized` Powers afflicted by `GALVANIC_POWER` appending `Take 6 damage.`).
    Excludes end-of-turn hand hazards (`Take 6 damage at the end of your turn.`)
    and enemy-targeted clauses (`enemies take 25% more damage`).
    """
    if not isinstance(card, dict):
        return 0
    desc_low = str(card.get("description") or "").lower()
    explicit_take = 0
    if "take " in desc_low and "damage" in desc_low:
        for clause in re.split(r"[.;\n]+", desc_low):
            cl = clause.strip()
            if not cl:
                continue
            if any(
                skip_tok in cl
                for skip_tok in (
                    "at the end of your turn",
                    "if this is in your hand",
                    "end of turn",
                    "enemies take",
                    "enemy takes",
                    "whenever",
                    "when ",
                    "if ",
                    "additional damage",
                    "more damage",
                )
            ):
                continue
            for m in re.finditer(r"\btake\s+(\d+)\s+damage\b", cl):
                explicit_take += int(m.group(1))
    if explicit_take > 0:
        return explicit_take
    ctype = str(card.get("type") or "").strip().lower()
    if ctype == "power" and alive_enemies:
        return sum(
            get_enemy_status_amount(en, "GALVANIC")
            for en in alive_enemies
            if int(en.get("hp") or 0) > 0 and not en.get("is_dead")
        )
    return 0


def compute_per_card_trigger_damage(card, enemy, player, alive_enemy_count=1, include_kusarigama=True, split_aoe=False):
    """
    Calculates bonus damage dealt to `enemy` by relics/powers whenever `card` is played:
    - Enemy `STRANGLE_POWER`: enemy loses `amount` HP (ignores Block) whenever any card is played!
    - Enemy `UNSTABLE`: enemy loses `amount` HP (ignores Block) whenever an Attack is played!
    - Player `GRAVITY_POWER`: deals `amount` AOE damage whenever any card is played!
    - Player `SERPENT_FORM_POWER`: deals `amount` damage to a random enemy (deterministic when 1 enemy alive)!
    - Player `SLEIGHT_OF_FLESH_POWER`: deals `amount` damage whenever a debuff is applied to `enemy`!
    - Relic `LETTER_OPENER`: every 3rd Skill played (`counter == 2`) deals 5 AOE damage!
    - Relic `LOST_WISP`: playing a Power deals 8 AOE damage!
    - Relic `KUSARIGAMA`: every 3rd Attack played (`counter == 2`, 1 enemy alive) deals 6 damage!
    If split_aoe is True, returns (aoe_blockable, target_blockable, direct_hp_loss).
    Otherwise returns (aoe_blockable + target_blockable, direct_hp_loss).
    """
    if not enemy:
        return (0, 0, 0) if split_aoe else (0, 0)
    ctype = card.get("type", "")
    desc_low = (card.get("description") or "").lower()
    aoe_blockable = 0
    target_blockable = 0
    hp_loss = 0

    hp_loss += get_enemy_status_amount(enemy, "STRANGLE")
    if ctype == "Attack":
        hp_loss += get_enemy_status_amount(enemy, "UNSTABLE")

    if player:
        aoe_blockable += get_player_status_amount(player, "GRAVITY")
        if alive_enemy_count == 1:
            target_blockable += get_player_status_amount(player, "SERPENT_FORM")
        sof = get_player_status_amount(player, "SLEIGHT_OF_FLESH")
        if sof > 0 and any(w in desc_low for w in ["weak", "vulnerable", "poison", "doom", "strength"]):
            target_blockable += sof

        if ctype == "Skill":
            lo = get_player_relic(player, "LETTER_OPENER")
            if lo and lo.get("counter") == 2:
                aoe_blockable += 5
        elif ctype == "Power":
            lw = get_player_relic(player, "LOST_WISP")
            if lw:
                m_w = re.search(r"deal\s+(\d+)\s+damage", str(lw.get("description", "")), re.IGNORECASE)
                aoe_blockable += int(m_w.group(1)) if m_w else 8
        elif include_kusarigama and ctype == "Attack" and alive_enemy_count == 1:
            kusa = get_player_relic(player, "KUSARIGAMA")
            if kusa and kusa.get("counter") == 2:
                m_k = re.search(r"deal\s+(\d+)\s+damage", str(kusa.get("description", "")), re.IGNORECASE)
                target_blockable += int(m_k.group(1)) if m_k else 6

    if split_aoe:
        return aoe_blockable, target_blockable, hp_loss
    return (aoe_blockable + target_blockable), hp_loss


def solve_lethal_knapsack(
    hand,
    energy,
    stars,
    enemy,
    orbs=None,
    alive_enemy_count=1,
    alive_enemies=None,
    player=None,
    round_num=1,
    allow_post_attack_doom=False,
    max_cards_to_play=None,
    battle=None,
):
    _enter_lookup_cache()
    try:
        return _solve_lethal_knapsack_impl(
            hand=hand,
            energy=energy,
            stars=stars,
            enemy=enemy,
            orbs=orbs,
            alive_enemy_count=alive_enemy_count,
            alive_enemies=alive_enemies,
            player=player,
            round_num=round_num,
            allow_post_attack_doom=allow_post_attack_doom,
            max_cards_to_play=max_cards_to_play,
            battle=battle,
        )
    finally:
        _exit_lookup_cache()


def _solve_lethal_knapsack_impl(
    hand,
    energy,
    stars,
    enemy,
    orbs=None,
    alive_enemy_count=1,
    alive_enemies=None,
    player=None,
    round_num=1,
    allow_post_attack_doom=False,
    max_cards_to_play=None,
    battle=None,
):
    """
    Energy & Star-constrained Knapsack Lethal Solver.
    Accounts for:
    - Direct Attack & Skill damage + Vulnerable sequencing (`Cruelty`, `Vigor` single-attack consumption)
    - Defect Orb Evoke / Trigger / Channel-Overflow damage + End-of-Turn Orb Passive damage (`Glass` AOE, `Lightning` single-target, `Dark` lowest-HP, `Gold-Plated Cables`, `Consuming Shadow`, `Thunder`)
    - End-of-Turn Passive Powers & Relics (`Hailstorm`, `The Bomb`, `Stone Calendar`) and per-card triggers (`Strangle`, `Unstable`, `Gravity`, `Serpent Form`, `Sleight of Flesh`, `Letter Opener`, `Lost Wisp`, `Kusarigama`)
    - Poison (`PoisonPower` + `Accelerant` multi-tick + `Outbreak` immediate trigger + `Snecko Skull` + `Envenom`/`Concoct`), which triggers at the START of the enemy's turn (BEFORE the enemy attacks) and ignores enemy Block!
    - Doom (`DoomPower`):
      - `End of Days` triggers Doom kill IMMEDIATELY before enemy attacks.
      - Normal `Doom` triggers at the END of the enemy's turn (AFTER the enemy attacks!), so `allow_post_attack_doom` is only enabled when incoming attack damage is already blocked (`unblocked == 0`)!
    - Osty / `Sic 'Em` sequencing: `SIC_EM`/`HIGH_FIVE` are ordered before other Osty attacks, `UNLEASH`/`RATTLE` after, and prior `Sic 'Em` hits raise Osty HP so later `Unleash`/`Rattle` damage estimates scale with it!
    Returns (is_lethal, best_first_card, max_damage, lethal_energy_spent, lethal_atk_hits).
    """
    if not enemy:
        return False, None, 0, 0, 0

    enemy_hp = int(enemy.get("hp") or 0)
    enemy_blk = int(enemy.get("block") or 0)
    if enemy_hp <= 0 or is_enemy_dying_or_untargetable(enemy):
        return False, None, 0, 0, 0

    # Hardened Shell caps total HP loss per turn; Hard To Kill caps damage/HP loss PER HIT!
    has_hardened_shell = enemy_has_status(enemy, "HARDENED_SHELL")
    hardened_shell_cap = get_enemy_status_amount(enemy, "HARDENED_SHELL")
    if has_hardened_shell and enemy_hp > hardened_shell_cap:
        return False, None, 0, 0, 0
    hard_to_kill_cap = get_enemy_status_amount(enemy, "HARD_TO_KILL")

    if max_cards_to_play is None:
        max_cards_to_play, _ = get_remaining_card_play_limit(player, hand=hand, battle=battle)
    if max_cards_to_play is not None and max_cards_to_play <= 0:
        return False, None, 0, 0, 0

    alive = alive_enemies or [enemy]
    orb_empty_slots = int((player or {}).get("orb_empty_slots") or 0)
    init_orbs = tuple(dict(o) for o in (orbs or []))
    max_slots = int((player or {}).get("orb_slots", 3))
    eot_passive_dmg = compute_passive_eot_damage(enemy, player, orbs=orbs, alive_enemies=alive, round_num=round_num)
    base_poison = get_enemy_status_amount(enemy, "POISON")
    base_accel = get_player_status_amount(player, "ACCELERANT")
    tender_amt_knap = get_player_status_amount(player, "TENDER") if player else 0
    cruelty_pct_knap = float(get_player_status_amount(player, "CRUELTY") or 0) if player else 0.0
    player_weak_knap = (get_player_status_amount(player, "WEAK") > 0) if player else False
    base_doom = get_enemy_status_amount(enemy, "DOOM")
    demise_hp_loss = get_enemy_status_amount(enemy, "DEMISE")
    oblivion_per_card = get_enemy_status_amount(enemy, "OBLIVION")
    envenom_per_atk = get_player_status_amount(player, "ENVENOM") + get_player_status_amount(player, "CONCOCT")
    if envenom_per_atk > 0 and player_has_relic(player, "SNECKO_SKULL"):
        envenom_per_atk += 1
    curl_up_blk = get_enemy_status_amount(enemy, "CURL_UP") + get_enemy_status_amount(enemy, "SKITTISH")
    track_arrows, init_arrows = _get_initial_arrow_state(player, hand)
    # Track per-enemy Impaled FIFO hit countdown when available; default conservatively to 3.
    init_impaled = _get_initial_impaled_countdown(enemy)
    init_flutter = get_enemy_status_amount(enemy, "FLUTTER")
    init_melodies, init_melody_count = _get_initial_melody_state(player, hand)
    exact_melodies_known = _has_exact_melody_set(player)
    violent_chord_amt_knap = get_player_status_amount(player, "VIOLENT_CHORD")
    init_vc_ready_knap = (
        violent_chord_amt_knap > 0
        and "WAH" not in init_melodies
        and init_melody_count < 3
        and (exact_melodies_known or init_melody_count == 0)
    )
    target_has_crab_rage = enemy_has_status(enemy, "CRAB_RAGE")
    other_alive_allies = [
        oe for oe in alive
        if oe is not enemy and oe.get("entity_id") != enemy.get("entity_id") and int(oe.get("hp") or 0) > 0
    ]

    enemy_is_intangible = enemy_has_status(enemy, "INTANGIBLE")
    init_slippery_knap = get_enemy_status_amount(enemy, "SLIPPERY")
    has_slow_knap = enemy_has_status_present(enemy, "SLOW")
    init_slow_knap = get_enemy_slow_stacks(enemy, player=player) if has_slow_knap else 0

    def evaluate_state_lethal(blockable_dmg, direct_hp_loss, cur_poison, cur_accel, cur_doom, immediate_doom_kill, cur_orbs=None, extra_blk=0, cur_slippery=0):
        cur_eot_passive = compute_passive_eot_damage(enemy, player, orbs=cur_orbs if cur_orbs is not None else orbs, alive_enemies=alive, round_num=round_num)
        rem_slip_eval = max(0, int(cur_slippery))
        if enemy_is_intangible and cur_eot_passive > 0:
            cur_eot_passive = min(cur_eot_passive, 1)
        elif hard_to_kill_cap > 0 and cur_eot_passive > 0:
            cur_eot_passive = min(cur_eot_passive, hard_to_kill_cap)
        eff_enemy_blk = enemy_blk + max(0, int(extra_blk))
        if (not enemy_is_intangible) and rem_slip_eval > 0 and cur_eot_passive > 0:
            rem_blk_for_eot = max(0, eff_enemy_blk - blockable_dmg)
            unblk_eot_raw = max(0, cur_eot_passive - rem_blk_for_eot)
            if unblk_eot_raw > 0:
                orb_src_cnt = sum(
                    1 for o in (cur_orbs if cur_orbs is not None else (orbs or ()))
                    if _orb_kind(o) in ("lightning", "glass")
                )
                eot_hits = max(1, orb_src_cnt)
                capped_eot_unblk, _, rem_slip_eval = _apply_slippery_cap_to_hits(unblk_eot_raw, eot_hits, 0, rem_slip_eval)
                cur_eot_passive = min(cur_eot_passive, rem_blk_for_eot) + capped_eot_unblk
        total_blockable = blockable_dmg + cur_eot_passive
        unblocked_dmg = max(0, total_blockable - eff_enemy_blk)
        if (not enemy_is_intangible) and rem_slip_eval > 0 and cur_poison > 0:
            poison_hp_loss, rem_slip_eval = _compute_poison_with_slippery(cur_poison, cur_accel, rem_slip_eval)
        else:
            poison_hp_loss = compute_poison_turn_damage(cur_poison, cur_accel, is_intangible=enemy_is_intangible)
        if hard_to_kill_cap > 0 and poison_hp_loss > 0:
            ticks = 1 + max(0, int(cur_accel))
            poison_hp_loss = min(poison_hp_loss, hard_to_kill_cap * ticks)
        total_pre_attack_hp_loss = unblocked_dmg + direct_hp_loss + poison_hp_loss
        if has_hardened_shell:
            total_pre_attack_hp_loss = min(total_pre_attack_hp_loss, max(0, hardened_shell_cap))
        rem_hp_before_attack = enemy_hp - total_pre_attack_hp_loss
        if rem_hp_before_attack <= 0:
            return True, total_pre_attack_hp_loss + min(eff_enemy_blk, total_blockable), enemy_hp - rem_hp_before_attack
        if immediate_doom_kill and (enemy_hp - max(0, blockable_dmg - eff_enemy_blk) - direct_hp_loss) <= cur_doom:
            return True, enemy_hp + eff_enemy_blk, 0
        if allow_post_attack_doom and (rem_hp_before_attack - demise_hp_loss) <= cur_doom:
            return True, enemy_hp + eff_enemy_blk, 0
        return False, total_pre_attack_hp_loss + min(eff_enemy_blk, total_blockable), 0

    def _card_energy_gain_now(c, cur_e):
        cid = c.get("id", "").upper()
        desc_l = (c.get("description") or "").lower()
        if not _is_unconditional_instant_energy_card(c, desc_l):
            return 0
        replay_m = 1 + get_card_replay_count(c)
        m_eg = re.search(r"\bgain\s+(\d+)(?:\s+energy\b|\s*\[[^\]]*energy)", desc_l)
        m_eg_icons = re.search(r"\bgain\s+((?:\[(?:[a-z_]*_)?energy[^\]]*\]\s*(?:(?:,|and)\s*)?)+)", desc_l)
        e_ic = len(re.findall(r"\[(?:[a-z_]*_)?energy[^\]]*\]", m_eg_icons.group(1))) if m_eg_icons else 0
        if cid == "BORROWED_TIME":
            return (int(m_eg.group(1)) if m_eg else (6 if c.get("is_upgraded") else 4)) * replay_m
        if m_eg:
            return int(m_eg.group(1)) * replay_m
        if "DOUBLE_ENERGY" in cid:
            return cur_e * ((2 ** replay_m) - 1)
        if e_ic > 0:
            return e_ic * replay_m
        _c_upg = bool(c.get("is_upgraded")) or "+" in str(c.get("name") or "")
        if cid in ["FORGOTTEN_RITUAL", "NEUROSURGE"]:
            return (4 if _c_upg else 3) * replay_m
        if cid in ["TURBO", "BLOODLETTING", "ALIGNMENT"]:
            return (3 if _c_upg else 2) * replay_m
        if cid == "OFFERING":
            return 2 * replay_m
        if cid == "ADRENALINE":
            return (2 if _c_upg else 1) * replay_m
        if cid in ["BIG_BANG", "WISP"]:
            return 1 * replay_m
        return 0
    def _card_star_gain_now(c):
        return _estimate_card_instant_star_gain(c)

    candidates = []
    has_channel_in_hand = any("channel" in (card.get("description") or "").lower() for card in hand)
    has_star_gen_in_hand = any(_card_star_gain_now(card) > 0 for card in hand if card.get("can_play"))
    has_other_atk_in_hand = any(
        card.get("can_play")
        and card.get("type") == "Attack"
        and not _is_finisher_card(card.get("id", "").upper(), (card.get("description") or "").lower())
        for card in hand
    )
    has_doom_in_hand = any(
        card.get("can_play") and estimate_card_doom(card, enemy=enemy, player=player)[0] > 0
        for card in hand
    )
    has_times_up_in_hand = any(
        card.get("can_play") and _norm_card_id(card.get("id")) == "TIMES_UP"
        for card in hand
    )
    has_melody_payoff_in_hand = any(
        card.get("can_play")
        and (
            _norm_card_id(card.get("id")) in ("MELODIC_SHOT", "RHYTHM_STRIKE", "CODA", "WAH_BLAST")
            or "additional time for each melody" in (card.get("description") or "").lower()
        )
        for card in hand
    )
    player_hp = int((player or {}).get("hp") or 50)
    osty_hp = 0
    has_pets_field = bool(player and ("pets" in player or "osty_hp" in player))
    for p in (player or {}).get("pets", []):
        if "osty" in str(p.get("name") or p.get("id") or "").lower() and p.get("alive"):
            osty_hp = int(p.get("hp", 0) + p.get("block", 0))
            break
    if osty_hp == 0 and player and "osty" in str(player.get("character", "")).lower():
        osty_hp = int(player.get("osty_hp", 0))
    init_osty_alive = (osty_hp > 0) if has_pets_field else True

    for c in hand:
        if not c.get("can_play") or c.get("type") == "Power":
            continue
        cid = c.get("id", "").upper()
        ctype = c.get("type", "")
        desc_low = (c.get("description") or "").lower()
        if "(hits 0 times)" in desc_low:
            if cid == "RADIATE" and has_star_gen_in_hand:
                pass
            elif cid == "BARRAGE" and (orbs or has_channel_in_hand):
                pass
            elif _is_finisher_card(cid, desc_low) and has_other_atk_in_hand:
                pass
            else:
                continue
        if alive_enemy_count > 1 and ("random enemy" in desc_low or c.get("target_type") == "RandomEnemy") and cid not in ["ZAP", "BALL_LIGHTNING", "TEMPEST", "RAINBOW"]:
            continue
        if cid in ["DUALCAST", "MULTI_CAST", "QUADCAST", "SYNCHRONIZE"] and not orbs and not has_channel_in_hand:
            continue
        c_dmg = estimate_card_damage(
            c, current_energy=energy, enemy=enemy, force_vulnerable=True,
            orbs=orbs, orb_empty_slots=orb_empty_slots, alive_enemies=alive, player=player,
            stars_gained_this_turn=(2 if cid == "RADIATE" and has_star_gen_in_hand else 0),
            attacks_played_this_turn=(2 if _is_finisher_card(cid, desc_low) and has_other_atk_in_hand else 0),
            arrows_available=1,
            enemy_doom_override=(max(20, int(get_enemy_status_amount(enemy, "DOOM"))) if cid == "TIMES_UP" and has_doom_in_hand else None),
        )
        c_pois, c_acc, _ = estimate_card_poison(c, enemy=enemy, player=player, alive_enemy_count=alive_enemy_count)
        c_doom, c_imm_doom = estimate_card_doom(c, enemy=enemy, player=player, attack_dmg_dealt=c_dmg)
        trig_blk, trig_hp = compute_per_card_trigger_damage(c, enemy, player, alive_enemy_count=alive_enemy_count)
        is_res_gen = (
            _card_energy_gain_now(c, energy) > 0
            or _card_star_gain_now(c) > 0
            or _card_aim_gain_now(c, energy, player=player) > 0
            or (track_arrows and (_card_dislodges_arrow(c) or cid in ("QUIVER", "QUIETUS", "DISLIKE_YOU")))
            or bool(re.search(r"[Ss]ummon\s+\d+", c.get("description") or ""))
            or (bool(_card_melodies(c)) and (has_melody_payoff_in_hand or violent_chord_amt_knap > 0))
        )
        if (
            c_dmg > 0
            or c_pois > 0
            or c_acc > 0
            or (c_doom > 0 and (allow_post_attack_doom or c_imm_doom or has_times_up_in_hand))
            or c_imm_doom
            or trig_blk > 0
            or trig_hp > 0
            or applies_vulnerable(c)
            or is_res_gen
        ):
            candidates.append(c)

    if has_slow_knap and candidates:
        slow_zero_added = 0
        cand_ids = {id(x) for x in candidates}
        for c in hand:
            if slow_zero_added >= 3:
                break
            if id(c) in cand_ids or not c.get("can_play"):
                continue
            if str(c.get("type") or "").strip().lower() in ("status", "curse"):
                continue
            if get_card_energy_cost(c, energy) == 0 and get_card_star_cost(c) == 0:
                candidates.append(c)
                cand_ids.add(id(c))
                slow_zero_added += 1

    if not candidates:
        return False, None, 0, 0, 0

    already_vuln = enemy_has_status(enemy, "VULNERABLE")
    init_artifact_knap = get_enemy_status_amount(enemy, "ARTIFACT")
    init_dislike_knap = get_enemy_status_amount(enemy, "DISLIKE_YOU")

    pen_nib_r_knap = get_player_relic(player, "PEN_NIB")
    pen_nib_init_knap = int(pen_nib_r_knap.get("counter", 0)) if pen_nib_r_knap else -1
    pen_nib_baked_knap = (pen_nib_init_knap == 9)
    kusa_init_knap = _safe_kusarigama_init(player, alive_enemy_count)

    def simulate_single_card(c, rem_e, cur_vuln, atk_played, cur_poison, cur_accel, cur_doom, osty_hp_bonus=0, cur_orbs=None, stars_gained_this_turn=0, attacks_played_this_turn=0, aim_consumed=False, aim_bonus=0, cur_impaled=0, cur_pen_nib=-1, pen_nib_consumed=False, cur_kusa=-1, bonus_melodies=0, cur_arrows=None, cur_flutter=0, str_delta=0, cur_slow=0, cur_slippery=0, cur_rem_blk=0, rem_s=None, melodies_set=None, quietus_bonus_mult=1, dislike_you_pct=0):
        dmg = estimate_card_damage(
            c, current_energy=rem_e, enemy=enemy, force_vulnerable=cur_vuln,
            orbs=cur_orbs if cur_orbs is not None else orbs, orb_empty_slots=orb_empty_slots, alive_enemies=alive, player=player,
            vigor_consumed=atk_played, osty_hp_bonus=osty_hp_bonus, stars_gained_this_turn=stars_gained_this_turn, include_orb_damage=False,
            attacks_played_this_turn=attacks_played_this_turn,
            aim_consumed=aim_consumed, aim_bonus=aim_bonus, force_impaled=(cur_impaled > 0), apply_enemy_caps=False,
            bonus_melodies=bonus_melodies, arrows_available=cur_arrows, flutter_override=cur_flutter,
            enemy_doom_override=cur_doom, slow_override=cur_slow, current_stars=rem_s,
            melodies=melodies_set, quietus_bonus_mult=quietus_bonus_mult, dislike_you_pct=dislike_you_pct,
        )
        c_hits = max(1, _estimate_card_hit_count(c, current_energy=rem_e, orbs=cur_orbs if cur_orbs is not None else orbs, stars_gained_this_turn=stars_gained_this_turn, attacks_played_this_turn=attacks_played_this_turn, bonus_melodies=bonus_melodies, player=player, current_stars=rem_s, melodies=melodies_set))
        c_replay = 1 + get_card_replay_count(c)
        is_kt_knap = (_norm_card_id(c.get("id")) == "KNIFE_TRAP")
        next_pen = cur_pen_nib
        next_pen_cons = pen_nib_consumed
        pen_nib_active_knap = (c.get("type") == "Attack" and cur_pen_nib == 9)
        if c.get("type") == "Attack" or is_kt_knap:
            if c.get("type") == "Attack":
                if pen_nib_baked_knap and pen_nib_consumed and cur_pen_nib != 9:
                    dmg = dmg // 2
                if cur_pen_nib == 9:
                    if not (pen_nib_baked_knap and not pen_nib_consumed):
                        dmg *= 2
                    next_pen = 0
                    next_pen_cons = True
                elif cur_pen_nib >= 0:
                    next_pen += 1
            if dmg > 0 and str_delta != 0 and not is_osty_attack(c):
                v_mult_k = (1.5 + (cruelty_pct_knap / 100.0)) if cur_vuln else 1.0
                w_mult_k = 0.75 if player_weak_knap else 1.0
                slow_mult_k = (1.0 + 0.10 * max(0, int(cur_slow))) if cur_slow > 0 else 1.0
                if str_delta > 0:
                    str_add_k = int(str_delta * c_hits * w_mult_k * v_mult_k * slow_mult_k) * c_replay
                else:
                    str_add_k = math.floor(str_delta * w_mult_k * v_mult_k * slow_mult_k) * c_hits * c_replay
                if pen_nib_active_knap:
                    str_add_k *= 2
                dmg = max(0, dmg + str_add_k)
        next_slip = max(0, int(cur_slippery))
        rem_b_loc = max(0, int(cur_rem_blk))
        if hard_to_kill_cap > 0 and dmg > 0:
            dmg = min(dmg, hard_to_kill_cap * c_hits * c_replay)
        if enemy_is_intangible and dmg > 0:
            dmg = min(dmg, c_hits * c_replay)
            rem_b_loc = max(0, rem_b_loc - dmg)
        elif next_slip > 0 and dmg > 0:
            dmg, rem_b_loc, next_slip = _apply_slippery_cap_to_hits(dmg, c_hits * c_replay, rem_b_loc, next_slip)
        else:
            rem_b_loc = max(0, rem_b_loc - max(0, dmg))
        trig_blk, trig_hp = compute_per_card_trigger_damage(c, enemy, player, alive_enemy_count=alive_enemy_count, include_kusarigama=False)
        next_kusa = cur_kusa
        if c.get("type") == "Attack" and cur_kusa >= 0:
            for _ in range(c_replay):
                if next_kusa == 2:
                    k_dmg = 6
                    if hard_to_kill_cap > 0:
                        k_dmg = min(k_dmg, hard_to_kill_cap)
                    trig_blk += k_dmg
                    next_kusa = 0
                else:
                    next_kusa += 1
        if hard_to_kill_cap > 0:
            if trig_blk > 0:
                trig_blk = min(trig_blk, hard_to_kill_cap * c_replay)
            if trig_hp > 0:
                trig_hp = min(trig_hp, hard_to_kill_cap * c_replay)
        if enemy_is_intangible:
            if trig_blk > 0:
                trig_blk = min(trig_blk, c_replay)
            if trig_hp > 0:
                trig_hp = min(trig_hp, c_replay)
        elif next_slip > 0:
            if trig_blk > 0:
                trig_blk, rem_b_loc, next_slip = _apply_slippery_cap_to_hits(trig_blk, c_replay, rem_b_loc, next_slip)
            if trig_hp > 0:
                trig_hp, _, next_slip = _apply_slippery_cap_to_hits(trig_hp, c_replay, 0, next_slip)
        p_add, acc_add, p_now = estimate_card_poison(c, enemy=enemy, player=player, alive_enemy_count=alive_enemy_count)
        if c.get("type") == "Attack" and dmg > enemy_blk and envenom_per_atk > 0:
            p_add += envenom_per_atk
        new_poison = cur_poison + p_add
        new_accel = cur_accel + acc_add
        if p_now and new_poison > 0:
            p_imm = min(new_poison, hard_to_kill_cap) if hard_to_kill_cap > 0 else new_poison
            if (not enemy_is_intangible) and next_slip > 0:
                p_imm, _, next_slip = _apply_slippery_cap_to_hits(p_imm, 1, 0, next_slip)
            trig_hp += p_imm
        d_add, imm_doom = estimate_card_doom(c, enemy=enemy, player=player, attack_dmg_dealt=dmg, enemy_doom_override=cur_doom)
        new_doom = cur_doom + d_add + oblivion_per_card
        return dmg + trig_blk, trig_hp, new_poison, new_accel, new_doom, imm_doom, next_pen, next_pen_cons, next_kusa, next_slip, rem_b_loc

    # 1. Single-card minimum-overkill check: if one card alone kills the target, use the lowest-cost, lowest-overkill card!
    single_lethals = []
    for c in candidates:
        desc_l = (c.get("description") or "").lower()
        if "(hits 0 times)" in desc_l:
            continue
        if (is_osty_attack(c) or "if osty is alive" in desc_l) and not init_osty_alive:
            continue
        if track_arrows and _card_shoots_arrow(c) and (init_arrows is not None and init_arrows <= 0):
            continue
        cid_s = c.get("id", "").upper()
        m_self_loss_s = re.search(r"lose\s+(\d+)\s+hp", desc_l)
        self_loss_val_s = (int(m_self_loss_s.group(1)) if m_self_loss_s else (6 if cid_s == "OFFERING" else (3 if cid_s == "BLOODLETTING" else (2 if cid_s == "HEMOKINESIS" else 0)))) * (1 + get_card_replay_count(c))
        if self_loss_val_s >= player_hp:
            continue
        c_cost = get_card_energy_cost(c, energy)
        s_cost = get_card_star_cost(c)
        if c_cost <= energy and s_cost <= stars:
            eff_v_single = already_vuln
            b_dmg, d_hp, n_pois, n_acc, n_doom, imm_d, _, _, _, s_slip, s_rem_b = simulate_single_card(
                c, energy, eff_v_single, False, base_poison, base_accel, base_doom, 0, cur_orbs=init_orbs, stars_gained_this_turn=0,
                cur_pen_nib=pen_nib_init_knap, pen_nib_consumed=False, cur_kusa=kusa_init_knap, cur_arrows=init_arrows,
                cur_flutter=init_flutter, cur_slow=init_slow_knap, cur_slippery=init_slippery_knap, cur_rem_blk=enemy_blk,
            )
            art_single = init_artifact_knap
            if applies_vulnerable(c) and (cid_s != "UPROOT" or init_impaled > 0):
                if art_single > 0:
                    art_single -= 1
            if applies_weak_or_str_down(c):
                if art_single > 0:
                    art_single -= 1
            if n_pois > base_poison:
                if art_single > 0:
                    art_single -= 1
                    n_pois = base_poison
            if (n_doom > base_doom + oblivion_per_card) or imm_d:
                if art_single > 0:
                    art_single -= 1
                    n_doom = base_doom + oblivion_per_card
                    imm_d = False
            vc_aoe_s = violent_chord_amt_knap if (init_vc_ready_knap and "WAH" in _card_melodies(c)) else 0
            if vc_aoe_s > 0:
                vc_eff_s = min(vc_aoe_s, hard_to_kill_cap) if hard_to_kill_cap > 0 else vc_aoe_s
                if (not enemy_is_intangible) and s_slip > 0:
                    vc_eff_s, s_rem_b, s_slip = _apply_slippery_cap_to_hits(vc_eff_s, 1, s_rem_b, s_slip)
                b_dmg += vc_eff_s
            c_replay_s = 1 + get_card_replay_count(c)
            single_next_orbs = init_orbs
            tot_evoke_tgt = 0
            tot_evoke_aoe = 0
            for _ in range(c_replay_s):
                single_next_orbs, ev_tgt, ev_aoe, _, _ = advance_orb_queue(
                    single_next_orbs, max_slots, c, target_enemy=enemy, alive_enemies=alive, player=player, current_energy=energy
                )
                tot_evoke_tgt += ev_tgt
                tot_evoke_aoe += ev_aoe
            if hard_to_kill_cap > 0 and tot_evoke_tgt > 0:
                tot_evoke_tgt = min(tot_evoke_tgt, hard_to_kill_cap)
            if (not enemy_is_intangible) and s_slip > 0 and tot_evoke_tgt > 0:
                tot_evoke_tgt, s_rem_b, s_slip = _apply_slippery_cap_to_hits(tot_evoke_tgt, max(1, c_replay_s), s_rem_b, s_slip)
            b_dmg += tot_evoke_tgt
            extra_blk_s = 0
            is_aoe_s = (c.get("target_type") == "AllEnemies") or ("all enemies" in desc_l)
            if target_has_crab_rage and other_alive_allies and (is_aoe_s or vc_aoe_s > 0 or tot_evoke_aoe > 0):
                aoe_to_allies_s = (b_dmg if is_aoe_s else 0) + vc_aoe_s + tot_evoke_aoe
                if any(aoe_to_allies_s >= int(oe.get("hp") or 0) + int(oe.get("block") or 0) for oe in other_alive_allies):
                    extra_blk_s += 99
            is_kt_s = (_norm_card_id(cid_s) == "KNIFE_TRAP")
            c_hits_s_kt = _estimate_card_hit_count(c, current_energy=energy, orbs=orbs, player=player) if is_kt_s else 0
            if is_kt_s and max_cards_to_play is not None and (1 + c_hits_s_kt * c_replay_s) > max_cards_to_play:
                continue
            if curl_up_blk > 0 and (c.get("type") == "Attack" or is_kt_s) and b_dmg > 0:
                c_hits_s = max(1, _estimate_card_hit_count(c, current_energy=energy, orbs=orbs, player=player))
                hit1_s = b_dmg // max(1, c_hits_s * c_replay_s)
                if max(0, hit1_s - enemy_blk) + d_hp < enemy_hp:
                    extra_blk_s += curl_up_blk
            ok, tot_dmg, overkill = evaluate_state_lethal(b_dmg, d_hp, n_pois, n_acc, n_doom, imm_d, cur_orbs=single_next_orbs, extra_blk=extra_blk_s, cur_slippery=s_slip)
            if ok:
                c_atk_hits = (
                    max(1, _estimate_card_hit_count(c, current_energy=energy, orbs=orbs, player=player) * c_replay_s)
                    if ((c.get("type") == "Attack" or is_kt_s) and b_dmg > 0)
                    else 0
                )
                single_lethals.append((c_cost, s_cost, overkill, tot_dmg, c, c_cost, c_atk_hits))

    if single_lethals:
        has_other_alive = len(alive) > 1

        def _single_lethal_key(x):
            c_cost_x, s_cost_x, overkill_x, _td, c_obj, _, _ = x
            debuff_pen = 0.0
            if has_other_alive and (applies_vulnerable(c_obj) or applies_weak_or_str_down(c_obj)):
                debuff_pen = 0.25
            return (round(c_cost_x + 0.6 * s_cost_x + debuff_pen, 3), c_cost_x, s_cost_x, overkill_x)

        single_lethals.sort(key=_single_lethal_key)
        best = single_lethals[0]
        return True, best[4], best[3], best[5], best[6]

    # 2. Multi-card subset DFS:
    #    - Star/Energy/Vulnerable/Accelerant/Sic 'Em setup first
    #    - Normal Osty attacks before UNLEASH/RATTLE and SNAP
    #    - Osty-sacrificing cards (BONE_SHARDS, SACRIFICE) and hand-exhausting cards (FIEND_FIRE) strictly LAST!
    def osty_rank(c):
        cid = c.get("id", "").upper()
        desc_l = (c.get("description") or "").lower()
        c_cost_init = get_card_energy_cost(c, energy)
        if cid == "FIEND_FIRE":
            return 7
        if cid in ["BONE_SHARDS", "SACRIFICE"] or "osty dies" in desc_l or "he dies" in desc_l:
            return 6
        if _card_post_play_limit(c) is not None:
            return 5.8
        if _is_finisher_card(cid, desc_l) or cid == "END_OF_DAYS" or "kill enemies with at least as much doom" in desc_l or "trigger doom immediately" in desc_l:
            return 5.5
        if cid == "TIMES_UP":
            return 5.4
        if cid == "RADIATE" and "(hits 0 times)" in desc_l:
            return 5
        if cid in ["RHYTHM_STRIKE", "CODA", "MELODIC_SHOT", "WAH_BLAST"]:
            return 5.2
        if cid in ("QUIETUS", "DISLIKE_YOU"):
            return 0.5
        if cid == "SNAP":
            return 4
        if cid in ["UNLEASH", "RATTLE"]:
            return 3
        if _card_aim_gain_now(c, energy, player=player) > 0:
            return 0
        if cid == "QUIVER" and track_arrows:
            return 0
        if cid == "EPIC_RETRIEVAL" and init_impaled == 1:
            return 0
        if cid == "BOW_SMACK" and init_impaled > 0:
            return 0
        if _card_dislodges_arrow(c) and init_impaled == 0:
            return 2.5
        if cid == "BORROWED_TIME" or _card_energy_gain_now(c, energy) > 0:
            return 0.1
        if _card_star_gain_now(c) > 0:
            return 0.1
        if has_slow_knap and c.get("type") != "Attack" and c_cost_init == 0:
            return 0.2
        if _card_melodies(c) and cid not in ["RHYTHM_STRIKE", "CODA", "MELODIC_SHOT"]:
            return 0.5
        if cid in ["SIC_EM", "HIGH_FIVE"] or ("summon " in desc_l and "next turn" not in desc_l):
            return 0
        if tender_amt_knap > 0 and c.get("type") != "Attack" and not applies_vulnerable(c):
            return 3.5
        if c_cost_init >= 2 and not (applies_vulnerable(c) or cid == "ACCELERANT"):
            return 3
        if c_cost_init == 1 and energy <= 1 and cid != "BORROWED_TIME" and _card_energy_gain_now(c, energy) == 0 and _card_star_gain_now(c) == 0:
            return 3
        return 1

    candidates.sort(
        key=lambda c: (
            osty_rank(c),
            not (applies_vulnerable(c) or (tender_amt_knap == 0 and c.get("id", "").upper() == "ACCELERANT") or _card_star_gain_now(c) > 0),
            not (get_card_energy_cost(c, energy) == 0 and c.get("type") == "Attack"),
            "retain" in (c.get("description") or "").lower(),
            -get_card_replay_count(c),
            get_card_energy_cost(c, energy),
            estimate_card_damage(c, current_energy=energy, enemy=enemy, orbs=orbs, orb_empty_slots=orb_empty_slots, alive_enemies=alive, player=player),
        )
    )

    best_dmg = 0
    best_first = None
    best_spent_e = 0
    best_atk_hits = 0
    best_tuple = (999, 999, 999, 9999)  # (spent_e, spent_s, count, overkill)
    n = len(candidates)

    def dfs(
        idx, rem_e, rem_s, cur_vuln, atk_played, sic_em_played, osty_hp_bonus,
        acc_blk_dmg, acc_hp_loss, cur_poison, cur_accel, cur_doom, imm_doom,
        first_card, spent_e, spent_s, cnt, atk_hits, cur_orbs,
        cur_osty_alive, turn_cost_delta, stars_gained_this_turn, self_hp_lost,
        attacks_played=0, bound_played=False, arrows_rem=None, cur_impaled=0,
        aim_used=False, aim_bonus=0, cur_pen_nib=-1, pen_nib_consumed=False, cur_kusa=-1,
        rem_plays_cap=None, melodies_set=frozenset(), new_melodies_cnt=0,
        curl_up_rem=curl_up_blk, extra_blk=0, cur_flutter=init_flutter,
        vc_ready=init_vc_ready_knap, crab_rage_rem=target_has_crab_rage, ally_aoe_dmg=0,
        cur_artifact=0, str_delta=0, cur_slow=init_slow_knap, cur_slippery=init_slippery_knap,
        cur_quietus_mult=1, cur_dislike_you=init_dislike_knap,
    ):
        nonlocal best_dmg, best_first, best_tuple, best_spent_e, best_atk_hits
        if first_card is not None:
            ok, tot_dmg, overkill = evaluate_state_lethal(acc_blk_dmg, acc_hp_loss, cur_poison, cur_accel, cur_doom, imm_doom, cur_orbs=cur_orbs, extra_blk=extra_blk, cur_slippery=cur_slippery)
            if ok:
                cand_tuple = (spent_e, spent_s, cnt, overkill)
                if cand_tuple < best_tuple:
                    best_tuple = cand_tuple
                    best_dmg = tot_dmg
                    best_first = first_card
                    best_spent_e = spent_e
                    best_atk_hits = atk_hits
                return
            if best_tuple[0] == 999 and tot_dmg > best_dmg:
                best_dmg = tot_dmg
                best_first = first_card
        if idx >= n:
            return

        c = candidates[idx]
        cid = c.get("id", "").upper()
        desc_l = (c.get("description") or "").lower()
        c_cost = get_card_energy_cost(c, rem_e)
        if cid == "CODA":
            c_cost = max(0, c_cost - 2 * new_melodies_cnt)
        if str(c.get("cost", "")).upper() != "X":
            c_cost = max(0, c_cost + turn_cost_delta)
        s_cost = rem_s if _is_x_star_card(c) else get_card_star_cost(c)

        can_play_state = True
        if _is_x_cost_card(c) and _card_effective_x_yield(c, rem_e, player) <= 0:
            can_play_state = False
        if _is_x_star_card(c) and rem_s <= 0:
            can_play_state = False
        if (is_osty_attack(c) or "if osty is alive" in desc_l) and not cur_osty_alive:
            can_play_state = False
        if "(hits 0 times)" in desc_l:
            if cid == "RADIATE" and stars_gained_this_turn <= 0:
                can_play_state = False
            elif cid == "BARRAGE" and not cur_orbs:
                can_play_state = False
            elif _is_finisher_card(cid, desc_l) and attacks_played <= 0:
                can_play_state = False
        elif _is_finisher_card(cid, desc_l):
            _m_dh = re.search(r"\(hits\s+(\d+)\s+times?\)", desc_l)
            if (int(_m_dh.group(1)) if _m_dh else 0) + attacks_played <= 0:
                can_play_state = False
        m_self_loss = re.search(r"lose\s+(\d+)\s+hp", desc_l)
        self_loss_val = (int(m_self_loss.group(1)) if m_self_loss else (6 if cid == "OFFERING" else (3 if cid == "BLOODLETTING" else (2 if cid == "HEMOKINESIS" else 0)))) * (1 + get_card_replay_count(c))
        if self_loss_val > 0 and (player_hp - (self_hp_lost + self_loss_val)) <= 0:
            can_play_state = False
        if bound_played and _is_bound_card(c):
            can_play_state = False
        if track_arrows and _card_shoots_arrow(c) and (arrows_rem is not None and arrows_rem <= 0):
            can_play_state = False

        if can_play_state and (rem_plays_cap is None or rem_plays_cap > 0) and c_cost <= rem_e and s_cost <= rem_s:
            cur_rem_blk_k = max(0, (enemy_blk + extra_blk) - acc_blk_dmg)
            b_dmg, d_hp, n_pois, n_acc, n_doom, imm_d, next_pen, next_pen_cons, next_kusa, next_slip_k, rem_b_after_k = simulate_single_card(
                c, rem_e, cur_vuln, atk_played, cur_poison, cur_accel, cur_doom, osty_hp_bonus,
                cur_orbs=cur_orbs, stars_gained_this_turn=stars_gained_this_turn,
                attacks_played_this_turn=attacks_played,
                aim_consumed=aim_used, aim_bonus=aim_bonus, cur_impaled=cur_impaled,
                cur_pen_nib=cur_pen_nib, pen_nib_consumed=pen_nib_consumed, cur_kusa=cur_kusa,
                bonus_melodies=new_melodies_cnt, cur_arrows=arrows_rem, cur_flutter=cur_flutter,
                str_delta=str_delta, cur_slow=cur_slow, cur_slippery=cur_slippery, cur_rem_blk=cur_rem_blk_k,
                rem_s=rem_s, melodies_set=melodies_set,
                quietus_bonus_mult=cur_quietus_mult, dislike_you_pct=cur_dislike_you,
            )
            vc_aoe_k = violent_chord_amt_knap if (vc_ready and "WAH" in _card_melodies(c)) else 0
            if vc_aoe_k > 0:
                vc_eff_k = min(vc_aoe_k, hard_to_kill_cap) if hard_to_kill_cap > 0 else vc_aoe_k
                if (not enemy_is_intangible) and next_slip_k > 0:
                    vc_eff_k, rem_b_after_k, next_slip_k = _apply_slippery_cap_to_hits(vc_eff_k, 1, rem_b_after_k, next_slip_k)
                b_dmg += vc_eff_k
            next_vc_ready = False if vc_aoe_k > 0 else vc_ready
            c_replay_knap = 1 + get_card_replay_count(c)
            next_orbs = cur_orbs
            tot_evoke_tgt = 0
            tot_evoke_aoe = 0
            tot_orb_e = 0
            for _ in range(c_replay_knap):
                next_orbs, ev_tgt, ev_aoe, _, o_e = advance_orb_queue(
                    next_orbs, max_slots, c, target_enemy=enemy, alive_enemies=alive, player=player, current_energy=rem_e
                )
                tot_evoke_tgt += ev_tgt
                tot_evoke_aoe += ev_aoe
                tot_orb_e += o_e
            if hard_to_kill_cap > 0 and tot_evoke_tgt > 0:
                tot_evoke_tgt = min(tot_evoke_tgt, hard_to_kill_cap)
            if (not enemy_is_intangible) and next_slip_k > 0 and tot_evoke_tgt > 0:
                tot_evoke_tgt, rem_b_after_k, next_slip_k = _apply_slippery_cap_to_hits(tot_evoke_tgt, max(1, c_replay_knap), rem_b_after_k, next_slip_k)
            b_dmg += tot_evoke_tgt
            next_artifact = cur_artifact
            vuln_from_card = applies_vulnerable(c) and (cid != "UPROOT" or cur_impaled > 0)
            if vuln_from_card:
                if next_artifact > 0:
                    next_artifact -= 1
                    next_vuln = cur_vuln
                else:
                    next_vuln = True
            else:
                next_vuln = cur_vuln

            if applies_weak_or_str_down(c):
                if next_artifact > 0:
                    next_artifact -= 1

            if n_pois > cur_poison:
                if next_artifact > 0:
                    next_artifact -= 1
                    n_pois = cur_poison

            if (n_doom > cur_doom + oblivion_per_card) or imm_d:
                if next_artifact > 0:
                    next_artifact -= 1
                    n_doom = cur_doom + oblivion_per_card
                    imm_d = False
            next_atk_played = atk_played or (c.get("type") == "Attack" and b_dmg > 0 and not is_osty_attack(c))
            base_next_e = 0 if str(c.get("cost", "")).upper() == "X" else (rem_e - c_cost)
            next_e = base_next_e + _card_energy_gain_now(c, base_next_e) + tot_orb_e
            s_gain = _card_star_gain_now(c)
            next_s = rem_s - s_cost + s_gain
            next_stars_gained = stars_gained_this_turn + s_gain
            next_sic = sic_em_played
            if cid == "SIC_EM":
                # v0.115.0 catalog: "Whenever Osty hits this enemy this turn, Summon 3(4)."
                next_sic = max(int(sic_em_played or 0), 4 if c.get("is_upgraded") else 3)
            next_osty_alive = cur_osty_alive
            if "osty dies" in desc_l or "he dies" in desc_l or cid in ["BONE_SHARDS", "SACRIFICE"]:
                next_osty_alive = False
            bonus_add = 0
            m_sum_l = re.search(r"[Ss]ummon\s+(\d+)", c.get("description") or "")
            if m_sum_l and "next turn" not in desc_l and "whenever" not in desc_l:
                sum_add_l = int(m_sum_l.group(1))
                if str(c.get("cost", "")).upper() == "X" or cid == "DIRGE":
                    sum_add_l *= _effective_x_value(rem_e, player)
                if sum_add_l > 0:
                    bonus_add += sum_add_l * (1 + get_card_replay_count(c))
                    next_osty_alive = True
            if cid == "SIC_EM":
                bonus_add += (4 if c.get("is_upgraded") else 3) * (1 + get_card_replay_count(c))
            elif int(sic_em_played or 0) > 0 and is_osty_attack(c) and b_dmg > 0:
                bonus_add += int(sic_em_played) * (1 + get_card_replay_count(c))
            next_bonus = osty_hp_bonus + bonus_add
            m_cost_add = re.search(r"cards cost an additional (?:(\d+)|(\[(?:[a-z_]*_)?energy[^\]]*\](?:\s*\[(?:[a-z_]*_)?energy[^\]]*\])*)).*this turn", desc_l)
            cost_add_delta = 0
            if m_cost_add:
                cost_add_delta = int(m_cost_add.group(1)) if m_cost_add.group(1) else len(re.findall(r"\[(?:[a-z_]*_)?energy[^\]]*\]", m_cost_add.group(2)))
            elif cid == "BORROWED_TIME":
                cost_add_delta = 1
            next_cost_delta = turn_cost_delta + cost_add_delta
            c_hits_knap = max(0, _estimate_card_hit_count(
                c, current_energy=rem_e,
                orbs=cur_orbs if cur_orbs is not None else orbs,
                stars_gained_this_turn=stars_gained_this_turn,
                attacks_played_this_turn=attacks_played,
                bonus_melodies=new_melodies_cnt,
                player=player,
                melodies=melodies_set,
            ))
            is_kt_dfs = (_norm_card_id(cid) == "KNIFE_TRAP")
            next_atk_hits = atk_hits + (
                max(1, c_hits_knap) * c_replay_knap if ((c.get("type") == "Attack" or is_kt_dfs) and b_dmg > 0) else 0
            )
            next_attacks_played = attacks_played + (
                (1 + get_card_replay_count(c)) if c.get("type") == "Attack"
                else (c_hits_knap * c_replay_knap if is_kt_dfs else 0)
            )
            next_bound_played = bound_played or _is_bound_card(c)
            pre_impaled = cur_impaled
            next_arrows = arrows_rem
            next_impaled = cur_impaled
            next_aim_used = aim_used
            next_aim_bonus = aim_bonus
            dislodged_now = 0
            next_quietus_mult = cur_quietus_mult
            next_dislike_you = cur_dislike_you
            if _card_shoots_arrow(c):
                if b_dmg > 0:
                    next_quietus_mult = 1
                    next_dislike_you = 0
                if next_arrows is not None:
                    next_arrows = max(0, next_arrows - 1)
                next_impaled += 3
                next_aim_used = True
                next_aim_bonus = 0
            elif _card_dislodges_arrow(c) and pre_impaled > 0:
                next_impaled = max(0, pre_impaled - 3)
                dislodged_now = ((pre_impaled + 2) // 3) - ((next_impaled + 2) // 3)
                if next_arrows is not None and dislodged_now > 0:
                    next_arrows += dislodged_now
            elif c.get("type") == "Attack" and c_hits_knap > 0 and pre_impaled > 0:
                total_hits_knap = c_hits_knap * c_replay_knap
                next_impaled = max(0, pre_impaled - total_hits_knap)
                dislodged_now = ((pre_impaled + 2) // 3) - ((next_impaled + 2) // 3)
                if next_arrows is not None and dislodged_now > 0:
                    next_arrows += dislodged_now
            aim_gain_c = _card_aim_gain_now(c, rem_e, player=player)
            if aim_gain_c > 0:
                next_aim_bonus += aim_gain_c
            if cid == "QUIETUS":
                next_quietus_mult = max(next_quietus_mult, 3 if c.get("is_upgraded") else 2)
            elif cid == "DISLIKE_YOU":
                if next_artifact > 0:
                    next_artifact -= 1
                else:
                    next_dislike_you = max(next_dislike_you, 75 if c.get("is_upgraded") else 50)
            if cid == "QUIVER" and next_arrows is not None:
                next_arrows += (2 if c.get("is_upgraded") else 1) * c_replay_knap
            if cid == "BOW_SMACK" and pre_impaled > 0:
                next_e += c_replay_knap
            if cid == "EPIC_RETRIEVAL" and dislodged_now > 0:
                next_e += _epic_retrieval_energy_gain(c) * dislodged_now
            _plays_used_k = 1 + (c_hits_knap * c_replay_knap if is_kt_dfs else 0)
            if is_kt_dfs and rem_plays_cap is not None and _plays_used_k > rem_plays_cap:
                next_plays_cap = None
                b_dmg = 0
                next_atk_hits = atk_hits
                next_attacks_played = attacks_played
            else:
                next_plays_cap = (rem_plays_cap - _plays_used_k) if rem_plays_cap is not None else None
            _card_cap = _card_post_play_limit(c)
            if _card_cap is not None:
                next_plays_cap = _card_cap if next_plays_cap is None else min(next_plays_cap, _card_cap)
            _c_mels = _card_melodies(c)
            _gained_mels = _c_mels - melodies_set
            next_melodies_set = melodies_set | _c_mels
            max_new_mel_cap = max(0, 3 - init_melody_count) if (exact_melodies_known or init_melody_count == 0 or init_melody_count >= 3) else 0
            next_new_melodies_cnt = min(max_new_mel_cap, new_melodies_cnt + len(_gained_mels))
            next_curl_up_rem = curl_up_rem
            next_extra_blk = extra_blk
            next_crab_rage_rem = crab_rage_rem
            is_aoe_k = (c.get("target_type") == "AllEnemies") or ("all enemies" in desc_l)
            next_ally_aoe_dmg = ally_aoe_dmg + (b_dmg if is_aoe_k else 0) + vc_aoe_k + tot_evoke_aoe
            if next_crab_rage_rem and other_alive_allies and (is_aoe_k or vc_aoe_k > 0 or tot_evoke_aoe > 0):
                if any(next_ally_aoe_dmg >= int(oe.get("hp") or 0) + int(oe.get("block") or 0) for oe in other_alive_allies):
                    next_extra_blk += 99
                    next_crab_rage_rem = False
            next_flutter = cur_flutter
            if cur_flutter > 0 and c.get("type") == "Attack" and b_dmg > 0:
                pre_unblk_k = max(0, acc_blk_dmg - (enemy_blk + extra_blk))
                post_unblk_k = max(0, (acc_blk_dmg + b_dmg) - (enemy_blk + extra_blk))
                delta_unblk_k = post_unblk_k - pre_unblk_k
                if delta_unblk_k > 0:
                    tot_h_f = max(1, (c_hits_knap or 1) * c_replay_knap)
                    per_h_f = max(1, b_dmg // tot_h_f)
                    hp_hits_k = min(tot_h_f, max(1, (delta_unblk_k + per_h_f - 1) // per_h_f))
                    next_flutter = max(0, cur_flutter - hp_hits_k)
            if curl_up_rem > 0 and c.get("type") == "Attack" and b_dmg > 0:
                tot_h_k = max(1, (c_hits_knap or 1) * c_replay_knap)
                hit1_k = b_dmg // tot_h_k
                pre_hp_loss_hit1 = max(0, (acc_blk_dmg + hit1_k) - (enemy_blk + extra_blk)) + (acc_hp_loss + d_hp)
                if pre_hp_loss_hit1 < enemy_hp:
                    next_extra_blk += curl_up_rem
                    next_curl_up_rem = 0
            next_idx = n if cid == "FIEND_FIRE" else (idx + 1)
            # In STS2, TENDER_POWER reduces Strength & Dexterity by 1 per card played (amount is cumulative count this turn).
            next_str_delta = str_delta - (c_replay_knap if tender_amt_knap > 0 else 0)
            next_slow_k = cur_slow + (c_replay_knap if has_slow_knap else 0)
            dfs(
                next_idx, next_e, next_s, next_vuln, next_atk_played, next_sic, next_bonus,
                acc_blk_dmg + b_dmg, acc_hp_loss + d_hp, n_pois, n_acc, n_doom, imm_d,
                first_card or c, spent_e + c_cost, spent_s + s_cost, cnt + 1, next_atk_hits, next_orbs,
                next_osty_alive, next_cost_delta, next_stars_gained, self_hp_lost + self_loss_val,
                next_attacks_played, next_bound_played, next_arrows, next_impaled,
                next_aim_used, next_aim_bonus, next_pen, next_pen_cons, next_kusa,
                next_plays_cap, next_melodies_set, next_new_melodies_cnt,
                next_curl_up_rem, next_extra_blk, next_flutter,
                next_vc_ready, next_crab_rage_rem, next_ally_aoe_dmg,
                next_artifact, next_str_delta, next_slow_k, next_slip_k,
                next_quietus_mult, next_dislike_you,
            )

        dfs(
            idx + 1, rem_e, rem_s, cur_vuln, atk_played, sic_em_played, osty_hp_bonus,
            acc_blk_dmg, acc_hp_loss, cur_poison, cur_accel, cur_doom, imm_doom,
            first_card, spent_e, spent_s, cnt, atk_hits, cur_orbs,
            cur_osty_alive, turn_cost_delta, stars_gained_this_turn, self_hp_lost,
            attacks_played, bound_played, arrows_rem, cur_impaled, aim_used, aim_bonus,
            cur_pen_nib, pen_nib_consumed, cur_kusa,
            rem_plays_cap, melodies_set, new_melodies_cnt,
            curl_up_rem, extra_blk, cur_flutter,
            vc_ready, crab_rage_rem, ally_aoe_dmg,
            cur_artifact, str_delta, cur_slow, cur_slippery,
            cur_quietus_mult, cur_dislike_you,
        )

    dfs(0, energy, stars, already_vuln, False, False, 0, 0, 0, base_poison, base_accel, base_doom, False, None, 0, 0, 0, 0, init_orbs, init_osty_alive, 0, 0, 0, 0, False, init_arrows, init_impaled, False, 0, pen_nib_init_knap, False, kusa_init_knap, max_cards_to_play, init_melodies, 0, curl_up_blk, 0, init_flutter, init_vc_ready_knap, target_has_crab_rage, 0, init_artifact_knap, 0, init_slow_knap, init_slippery_knap, 1, init_dislike_knap)
    return (best_tuple[0] < 999 and best_first is not None), best_first, best_dmg, best_spent_e, best_atk_hits
_LIVE_MODAL_CARD_IDS = frozenset({
    "PHOTON_CUT", "GLIMMER", "THINKING_AHEAD",
    "HEADBUTT", "HOLOGRAM", "WAH_KI", "COSMIC_INDIFFERENCE", "FOREGONE_CONCLUSION",
    "SNAP", "BEGONE", "ARMAMENTS", "TRUE_GRIT", "BURNING_PACT", "CLEANSE",
    "BRAND", "PURITY", "SURVIVOR", "PREPARED", "ACROBATICS", "DAGGER_THROW",
    "HIDDEN_DAGGERS", "NIGHTMARE", "DECISIONS_DECISIONS", "TRANSFIGURE",
    "DUAL_WIELD", "ABUNDANCE", "DISCOVERY", "SPLASH", "WISH", "NEOWS_FURY",
    "DREDGE", "GRAVEBLAST", "SEEKER_STRIKE",
})


def _wait_for_live_turn_end(before_state, timeout=1.2, poll_interval=0.06, api_get_fn=None):
    """Wait after live `end_turn` -> ok until round advances, play phase closes, or screen changes (Bug H)."""
    if not isinstance(before_state, dict):
        time.sleep(0.8)
        return
    if api_get_fn is None:
        from ..state import api_get as api_get_fn
    b_prev = before_state.get("battle") if isinstance(before_state.get("battle"), dict) else before_state
    prev_round = b_prev.get("round", before_state.get("round"))
    prev_stype = before_state.get("state_type", b_prev.get("state_type"))
    started = time.monotonic()
    time.sleep(0.12)
    while time.monotonic() - started < float(timeout):
        try:
            cur = api_get_fn()
        except Exception:
            cur = None
        if isinstance(cur, dict):
            b_cur = cur.get("battle") if isinstance(cur.get("battle"), dict) else cur
            cur_stype = cur.get("state_type", b_cur.get("state_type"))
            cur_round = b_cur.get("round", cur.get("round"))
            cur_play = b_cur.get("is_play_phase", cur.get("is_play_phase"))
            if cur_stype != prev_stype or cur_round != prev_round or cur_play is False:
                return
        rem = float(timeout) - (time.monotonic() - started)
        if rem > 0:
            time.sleep(min(float(poll_interval), rem))


def _wait_for_live_state_after_action(before_state, action_kind, card_or_pot=None, timeout=0.95, poll_interval=0.06, api_get_fn=None, target_id=None):
    if not isinstance(before_state, dict):
        time.sleep(0.4)
        return
    if api_get_fn is None:
        from ..state import api_get as api_get_fn

    def _hand_id_counts(hand_fp):
        counts = {}
        for cid, _idx, _cp in hand_fp:
            key = str(cid or "").upper()
            if key:
                counts[key] = counts.get(key, 0) + 1
        return counts

    def _enemy_status_fp(enemy):
        raw_st = enemy.get("status")
        if raw_st is None:
            raw_st = enemy.get("powers")
        if raw_st is None:
            raw_st = enemy.get("statuses") or ()
        items = []
        for s in raw_st:
            if not isinstance(s, dict):
                continue
            sid = str(s.get("id") or s.get("raw_id") or s.get("name") or "").upper()
            try:
                amt = int(s.get("amount") or 0)
            except (TypeError, ValueError):
                amt = 0
            if sid:
                items.append((sid, amt))
        return tuple(sorted(items))

    def _fingerprint(snapshot):
        snapshot = snapshot if isinstance(snapshot, dict) else {}
        battle = snapshot.get("battle") if isinstance(snapshot.get("battle"), dict) else snapshot
        player = snapshot.get("player") if isinstance(snapshot.get("player"), dict) else battle.get("player", {})
        hand = player.get("hand", battle.get("hand", [])) or []
        draw_pile = player.get("draw_pile", battle.get("draw_pile", [])) or []
        discard_pile = player.get("discard_pile", battle.get("discard_pile", [])) or []
        potions = player.get("potions", snapshot.get("potions", [])) or []
        enemies = battle.get("enemies", snapshot.get("enemies", [])) or []
        hand_fp = tuple((c.get("id"), c.get("index"), c.get("can_play")) for c in hand if isinstance(c, dict))
        potion_fp = tuple((p.get("id"), p.get("slot")) for p in potions if isinstance(p, dict))
        enemy_fp = tuple((e.get("entity_id"), e.get("hp"), e.get("block"), _enemy_status_fp(e)) for e in enemies if isinstance(e, dict))
        return {
            "state_type": snapshot.get("state_type", battle.get("state_type")),
            "round": battle.get("round", snapshot.get("round")),
            "is_play_phase": battle.get("is_play_phase", snapshot.get("is_play_phase")),
            "energy": player.get("energy", battle.get("energy", snapshot.get("energy"))),
            "block": player.get("block", battle.get("block", snapshot.get("block"))),
            "hp": player.get("hp", battle.get("hp", snapshot.get("hp"))),
            "hand": hand_fp,
            "draw_pile_count": player.get("draw_pile_count", battle.get("draw_pile_count", len(draw_pile))),
            "draw_pile_len": len(draw_pile),
            "discard_pile_count": player.get("discard_pile_count", battle.get("discard_pile_count", len(discard_pile))),
            "discard_pile_len": len(discard_pile),
            "potions": potion_fp,
            "hand_select": bool(snapshot.get("hand_select") or battle.get("hand_select") or player.get("hand_select")),
            "card_select": bool(snapshot.get("card_select") or battle.get("card_select") or player.get("card_select")),
            "enemies": enemy_fp,
        }

    prev = _fingerprint(before_state)
    prev_hand_counts = _hand_id_counts(prev["hand"])
    prev_enemies_by_id = {e[0]: e for e in prev["enemies"] if e[0] is not None}
    desc_low = str((card_or_pot or {}).get("description") or "").lower()
    cid_up = str((card_or_pot or {}).get("id") or "").upper()
    card_type = str((card_or_pot or {}).get("type") or "")
    play_cost = (card_or_pot or {}).get("cost")
    if isinstance(play_cost, (int, float)) and not isinstance(play_cost, bool):
        num_play_cost = max(0, int(play_cost))
    elif isinstance(play_cost, str) and play_cost.isdigit():
        num_play_cost = max(0, int(play_cost))
    else:
        num_play_cost = 0
    expects_energy_spend = (
        action_kind == "play_card"
        and prev["energy"] is not None
        and num_play_cost >= 1
    )
    expects_energy_gain = False
    is_x_cost_play = isinstance(play_cost, str) and play_cost.strip().upper() == "X"
    if (
        action_kind == "play_card"
        and prev["energy"] is not None
        and not is_x_cost_play
        and _is_unconditional_instant_energy_card(card_or_pot or {}, desc_low)
    ):
        _c_upg_w = bool((card_or_pot or {}).get("is_upgraded")) or "+" in str((card_or_pot or {}).get("name") or "")
        _m_eg_w = re.search(r"\bgain\s+(\d+)(?:\s+energy\b|\s*\[[^\]]*energy)", desc_low)
        _m_egi_w = re.search(r"\bgain\s+((?:\[(?:[a-z_]*_)?energy[^\]]*\]\s*(?:(?:,|and)\s*)?)+)", desc_low)
        _e_ic_w = len(re.findall(r"\[(?:[a-z_]*_)?energy[^\]]*\]", _m_egi_w.group(1))) if _m_egi_w else 0
        if _m_eg_w:
            _est_e_gain = int(_m_eg_w.group(1))
        elif _e_ic_w > 0:
            _est_e_gain = _e_ic_w
        elif "DOUBLE_ENERGY" in cid_up:
            _est_e_gain = max(0, int(prev["energy"]) - num_play_cost)
        elif cid_up in ("FORGOTTEN_RITUAL", "NEUROSURGE"):
            _est_e_gain = 4 if _c_upg_w else 3
        elif cid_up in ("LUMINESCE", "BLOODLETTING"):
            _est_e_gain = 3 if _c_upg_w else 2
        elif cid_up in ("TURBO", "ALIGNMENT", "OFFERING"):
            _est_e_gain = 2
        elif cid_up in ("ADRENALINE", "BIG_BANG", "WISP"):
            _est_e_gain = 2 if (cid_up == "ADRENALINE" and _c_upg_w) else 1
        elif cid_up == "BORROWED_TIME":
            _est_e_gain = 6 if _c_upg_w else 4
        else:
            _est_e_gain = 0
        expects_energy_gain = _est_e_gain > num_play_cost
    is_aoe = action_kind == "play_card" and (
        (card_or_pot or {}).get("target_type") == "AllEnemies" or "all enemies" in desc_low
    )
    _norm_cid_w = _norm_card_id(cid_up)
    expects_modal = (
        any(
            k in desc_low
            for k in (
                "discard", "choose", "select",
                "put a card", "on top of your draw", "from your hand",
                "from your discard", "from your draw", "retain a card",
                "exhaust a card", "transform a card", "upgrade a card",
            )
        )
        or (_norm_cid_w in _LIVE_MODAL_CARD_IDS)
    )
    m_hand_add = None
    if (
        action_kind == "play_card"
        and not expects_modal
        and "start of your turn" not in desc_low
        and "each turn" not in desc_low
        and "next turn" not in desc_low
    ):
        m_hand_add = re.search(r"\badd\s+(a|an|\d+)\s+([^.]{0,36}?)\s+into\s+your\s+hand\b", desc_low)
    expects_hand_add = m_hand_add is not None
    expected_add_count = 0
    expected_add_shiv = False
    if m_hand_add is not None:
        raw_qty = m_hand_add.group(1)
        expected_add_count = int(raw_qty) if raw_qty.isdigit() else 1
        expected_add_shiv = "shiv" in m_hand_add.group(2)
        hand_room = max(0, 10 - max(0, len(prev["hand"]) - 1))
        expected_add_needed = min(expected_add_count, hand_room)
    else:
        expected_add_needed = 0
    expects_draw = (not expects_modal) and (not expects_hand_add) and ("draw" in desc_low or "add " in desc_low)
    _m_draw_n = re.search(r"\bdraw\s+(\d+)\s+cards?\b", desc_low) if expects_draw else None
    _expects_multi_draw = bool(expects_draw and ((_m_draw_n and int(_m_draw_n.group(1)) >= 2) or _norm_cid_w in ("SOUL", "BACKFLIP", "SKIM", "SCRAWL", "ACROBATICS", "ADRENALINE")))
    _last_hand_fp = None
    _hand_stable_polls = 0
    target_key = target_id if (target_id is not None and target_id != "" and target_id in prev_enemies_by_id) else None
    expects_attack_hit = (
        action_kind == "play_card"
        and not is_aoe
        and card_type == "Attack"
        and target_key is not None
    )
    target_has_thorns = False
    if expects_attack_hit:
        target_has_thorns = any(
            ("THORN" in sid or "SPIKE" in sid) and amt > 0
            for sid, amt in prev_enemies_by_id[target_key][3]
        )
    wait_timeout = max(float(timeout), 1.05) if (is_aoe or expects_hand_add or expects_energy_gain or expects_modal) else float(timeout)
    started = time.monotonic()
    time.sleep(0.10)
    while time.monotonic() - started < wait_timeout:
        try:
            current = _fingerprint(api_get_fn())
        except Exception:
            current = None
        if current is not None:
            elapsed = time.monotonic() - started
            modal_opened = current["hand_select"] or current["card_select"]
            stype_changed = current["state_type"] != prev["state_type"]
            cur_draw_cnt = (current["draw_pile_count"], current["draw_pile_len"])
            cur_discard_cnt = (current["discard_pile_count"], current["discard_pile_len"])
            prev_draw_cnt = (prev["draw_pile_count"], prev["draw_pile_len"])
            prev_discard_cnt = (prev["discard_pile_count"], prev["discard_pile_len"])
            cur_hand_counts = _hand_id_counts(current["hand"])
            if current["hand"] == _last_hand_fp:
                _hand_stable_polls += 1
            else:
                _last_hand_fp = current["hand"]
                _hand_stable_polls = 1
            modal_ready = modal_opened or stype_changed or elapsed >= 0.85
            _draw_changed = (
                cur_draw_cnt != prev_draw_cnt
                or cur_discard_cnt != prev_discard_cnt
                or len(current["hand"]) != len(prev["hand"])
            )
            draw_ready = (
                modal_opened
                or stype_changed
                or (_draw_changed and ((not _expects_multi_draw) or _hand_stable_polls >= 2 or elapsed >= 0.45))
            )
            if expects_hand_add:
                if expected_add_needed <= 0 or len(current["hand"]) >= 10:
                    hand_add_ready = True
                elif expected_add_shiv:
                    added_cnt = cur_hand_counts.get("SHIV", 0) - prev_hand_counts.get("SHIV", 0)
                    hand_add_ready = (
                        added_cnt >= expected_add_needed
                        or modal_opened
                        or stype_changed
                        or elapsed >= 0.85
                    )
                else:
                    added_cnt = sum(
                        max(0, cur_cnt - prev_hand_counts.get(k, 0))
                        for k, cur_cnt in cur_hand_counts.items()
                    )
                    hand_add_ready = (
                        added_cnt >= expected_add_needed
                        or modal_opened
                        or stype_changed
                        or elapsed >= 0.85
                    )
            else:
                hand_add_ready = True
            if action_kind == "play_card":
                expects_block = (
                    "CHO_FIRM" in cid_up
                    or bool(re.search(r"\bgain\b.*\bblock\b|\bdouble your block\b", desc_low))
                )
                block_ready = (
                    current["block"] != prev["block"]
                    or modal_opened
                    or stype_changed
                    or current["hp"] != prev["hp"]
                    or elapsed >= 0.85
                )
                enemy_ready = current["enemies"] != prev["enemies"] or stype_changed
                energy_ready = (
                    current["energy"] != prev["energy"]
                    or modal_opened
                    or stype_changed
                    or elapsed >= 0.85
                )
                energy_gain_ready = (
                    prev["energy"] is None
                    or current["energy"] is None
                    or current["energy"] > prev["energy"]
                    or modal_opened
                    or stype_changed
                    or elapsed >= 0.85
                )
                if expects_attack_hit:
                    cur_enemies_by_id = {e[0]: e for e in current["enemies"] if e[0] is not None}
                    target_ready = (
                        cur_enemies_by_id.get(target_key) != prev_enemies_by_id[target_key]
                        or modal_opened
                        or stype_changed
                        or elapsed >= 0.85
                    )
                    thorns_ready = (
                        not target_has_thorns
                        or current["block"] != prev["block"]
                        or current["hp"] != prev["hp"]
                        or modal_opened
                        or stype_changed
                        or elapsed >= 0.85
                    )
                    attack_ready = target_ready and thorns_ready
                else:
                    attack_ready = True
                if is_aoe:
                    if (
                        (enemy_ready or (elapsed >= 0.65 and current != prev))
                        and (not expects_block or block_ready)
                        and (not expects_modal or modal_ready)
                        and (not expects_draw or draw_ready)
                        and (not expects_hand_add or hand_add_ready)
                        and (not expects_energy_spend or energy_ready)
                        and (not expects_energy_gain or energy_gain_ready)
                    ):
                        return
                elif (
                    (not expects_block or block_ready)
                    and (not expects_modal or modal_ready)
                    and (not expects_draw or draw_ready)
                    and (not expects_hand_add or hand_add_ready)
                    and (not expects_attack_hit or attack_ready)
                    and (not expects_energy_spend or energy_ready)
                    and (not expects_energy_gain or energy_gain_ready)
                    and (expects_block or expects_modal or expects_draw or expects_hand_add or expects_attack_hit or expects_energy_gain or current != prev)
                ):
                    return
            elif action_kind == "use_potion":
                potions_changed = current["potions"] != prev["potions"]
                if (potions_changed or stype_changed or modal_opened) and (
                    (not expects_modal or modal_ready)
                    and (not expects_draw or draw_ready)
                ):
                    return
        remaining = wait_timeout - (time.monotonic() - started)
        if remaining > 0:
            time.sleep(min(float(poll_interval), remaining))


_POTION_FREE_SELECT_IDS = frozenset({
    "ATTACK_POTION",
    "SKILL_POTION",
    "POWER_POTION",
    "COLORLESS_POTION",
    "LIQUID_MEMORIES",
    "TOUCH_OF_INSANITY",
})


def _record_combat_trigger(trigger_id, state=None):
    tid = _norm_card_id(trigger_id)
    run_history["last_combat_trigger_id"] = tid
    src = state if isinstance(state, dict) else (run_history.get("last_combat_state") or {})
    battle = src.get("battle") if isinstance(src, dict) else {}
    run_history["last_combat_trigger_round"] = int((battle or {}).get("round") or 0)


def _play_card_safely_core(card, target_id=None, api_post_fn=None):
    api_post = api_post_fn or _default_api_post
    _should_sleep = api_post is _default_api_post
    payload = {"action": "play_card", "card_index": card["index"]}
    if card.get("target_type") == "AnyEnemy":
        if target_id is not None and target_id != "":
            payload["target"] = target_id
    before_state = None
    if _should_sleep:
        try:
            from ..state import api_get
            before_state = api_get()
        except Exception:
            pass
    res = api_post(payload)
    if res.get("status") == "ok":
        _record_combat_trigger(card.get("id") or card.get("name"), before_state)
        has_tgt = target_id is not None and target_id != "" and card.get("target_type") == "AnyEnemy"
        log(f"Played {card.get('type')}: {card['name']}{f' on {target_id}' if has_tgt else ''} -> ok")
        if _should_sleep:
            _wait_for_live_state_after_action(before_state, "play_card", card, target_id=target_id if has_tgt else None)
        return True
    err_str = str(res.get("error") or "")
    err_low = err_str.lower()
    if "not found among alive enemies" in err_low or "not in combat" in err_low:
        log(f"Skipped stale {card.get('name')}: {err_str} (re-syncing state)")
    else:
        log(f"Failed to play {card.get('name')}: {err_str}")
    # Return True after brief sleep so handle_combat re-fetches a fresh state snapshot instead of falling through to end_turn on a stale hand!
    if _should_sleep:
        time.sleep(0.35)
    return True


def play_card_safely(card, target_id=None, api_post_fn=None):
    return _play_card_safely_core(card, target_id=target_id, api_post_fn=api_post_fn)


def is_draw_or_energy_card(card):
    cid = card.get("id", "").upper()
    desc = card.get("description", "").lower()
    if any(w in cid for w in [
        "ADRENALINE", "OFFERING", "BATTLE_TRANCE", "BLOODLETTING",
        "BURNING_PACT", "POMMEL_STRIKE", "SHRUG_IT_OFF", "DRUM_OF_BATTLE",
        "FORGOTTEN_RITUAL", "TURBO", "SKIM", "OVERCLOCK", "DOUBLE_ENERGY",
        "COOLHEADED", "COMPILE_DRIVER", "REBOOT", "ACROBATICS", "BACKFLIP",
        "PREPARED", "CALCULATED_GAMBLE", "ESCAPE_PLAN", "EXPERTISE",
        "MASTER_OF_STRATEGY", "SCRAWL", "FINESSE", "FLASH_OF_STEEL",
        "BIG_BANG", "GLOW", "ALIGNMENT", "GLIMMER", "ROYAL_GAMBLE",
        "PROPHESIZE", "SPOILS_OF_BATTLE", "NEUROSURGE", "PARSE", "FETCH",
        "BORROWED_TIME", "WISP", "APOTHEOSIS"
    ]):
        return True
    if "draw " in desc:
        return True
    if "next turn" not in desc and (
        any(w in desc for w in ["gain 1 energy", "gain 2 energy", "gain 3 energy", "gain [energy"])
        or re.search(r"\bgain\s+(?:\d+\s*)?\[(?:[a-z_]*_)?energy[^\]]*\]", desc)
    ):
        return True
    return False

def is_scaling_or_engine_skill(card, alive_enemies=None, orbs=None, hand=None, energy=0, player=None):
    cid = card.get("id", "").upper()
    desc = card.get("description", "").lower()
    ctype = card.get("type", "")
    if ctype != "Skill":
        return False
    if _is_x_cost_card(card) and _card_effective_x_yield(card, energy, player) <= 0:
        return False
    if cid in ["ACCELERANT", "BUBBLE_BUBBLE", "MIRAGE"]:
        return any(enemy_has_status(e, "POISON") for e in (alive_enemies or []))
    if cid in ["DUALCAST", "MULTI_CAST", "QUADCAST", "SYNCHRONIZE"]:
        return bool(orbs and len(orbs) > 0)
    if cid in ("CONQUEROR", "SUMMON_FORTH"):
        # Use actual Sovereign Blade cost in hand (v0.115.0: base=2, upgraded=1) instead of hardcoded >= 3E.
        sb_costs = [
            get_card_energy_cost(c2, energy)
            for c2 in (hand or [])
            if isinstance(c2, dict) and _norm_card_id(c2.get("id")) == "SOVEREIGN_BLADE"
        ]
        min_sb_cost = min(sb_costs) if sb_costs else 2
        if cid == "CONQUEROR":
            has_sb = bool(sb_costs)
            has_sf = bool(hand) and any(
                _norm_card_id(c2.get("id")) == "SUMMON_FORTH"
                for c2 in hand if isinstance(c2, dict)
            )
            if not has_sb and not has_sf:
                return False
            req_e = (1 + min_sb_cost) if has_sb else (2 + min_sb_cost)
            return energy >= req_e
        return energy >= (1 + min_sb_cost)
    if cid == "ARMAMENTS" and hand is not None:
        has_unupg_other = any(
            (c2.get("id") != card.get("id") or c2.get("index") != card.get("index"))
            and not bool(c2.get("is_upgraded"))
            and not str(c2.get("name") or "").endswith("+")
            and str(c2.get("type") or "").strip().lower() not in ("status", "curse")
            for c2 in hand
            if isinstance(c2, dict)
        )
        if not has_unupg_other:
            return False
    if cid == "QUIETUS" and hand is not None:
        has_other_shot = any(
            (c2.get("id") != card.get("id") or c2.get("index") != card.get("index"))
            and _card_shoots_arrow(c2)
            for c2 in hand if isinstance(c2, dict)
        )
        _ta_q, _ia_q = _get_initial_arrow_state(player, hand)
        return has_other_shot and ((not _ta_q) or (_ia_q is None) or _ia_q > 0)
    if cid == "DREDGE" and player is not None and "discard_pile" in player and not player.get("discard_pile"):
        return False
    if any(w in cid for w in [
        "QUIVER",
        "CATASTROPHE", "TREMBLE",
        "FORGOTTEN_RITUAL", "RAGE", "ABUNDANCE", "BURST",
        "BLADE_DANCE", "CLOAK_AND_DAGGER", "HIDDEN_DAGGERS", "DEADLY_POISON",
        "BOUNCING_FLASK", "HAZE", "OUTBREAK", "EXPOSE", "MALAISE",
        "ZAP", "GLACIER", "GLASSWORK", "DARKNESS", "WHITE_NOISE", "TEMPEST", "CHILL", "CHAOS",
        "SIGNAL_BOOST", "FLAME_BARRIER", "ARMAMENTS",
        "TRUE_GRIT", "DIRGE", "INVOKE",
        "DREDGE", "PUTREFY", "ENFEEBLING_TOUCH",
        "CAPTURE_SPIRIT", "SEANCE", "TRANSFIGURE", "SCOURGE", "DEATHBRINGER", "END_OF_DAYS",
        "GLOW",
        "MANIFEST_AUTHORITY", "QUASAR", "TERRAFORMING", "REFINE_BLADE",
        "APOTHEOSIS", "THE_BOMB", "GOD_BYRD"
    ]):
        return True
    if _is_pure_temp_mitigation_exhaust_skill(card, player):
        return False
    if any(w in desc for w in ["poison", "vulnerable", "weak", "strength", "dexterity", "channel", "evoke", "summon", "shiv", "soul", "doom", "upgrade all"]):
        return True
    return False


_HARVEST_CARD_IDS = frozenset({"FEED", "HAND_OF_GREED", "THE_HUNT"})
_MALIGNANT_STATUS_IDS = frozenset(
    {
        "BECKON", "TOXIC", "BURN", "DECAY", "INFECTION", "WITHER", "REGRET",
        "DEBT", "POOR_SLEEP", "DISINTEGRATION", "GUILTY", "MIND_ROT", "BAD_LUCK",
    }
)
_EOT_HAZARD_EXACT_IDS = frozenset(
    {"BURN", "DECAY", "INFECTION", "WITHER", "TOXIC", "BECKON", "REGRET", "DISINTEGRATION", "BAD_LUCK", "DEBT", "POOR_SLEEP", "GUILTY", "MIND_ROT"}
)


def _is_bygone_effigy(enemy: Dict[str, Any]) -> bool:
    if not isinstance(enemy, dict):
        return False
    eid_l = str(enemy.get("entity_id") or enemy.get("id") or "").lower()
    ename_l = str(enemy.get("name") or "").lower()
    return ("bygone_effigy" in eid_l) or ("bygone effigy" in ename_l)


def _is_armaments_upgrade_all(card: Dict[str, Any]) -> bool:
    if not isinstance(card, dict):
        return False
    cid = _norm_card_id(card.get("id"))
    desc_low = str(card.get("description") or "").lower()
    if cid == "ARMAMENTS" and (bool(card.get("is_upgraded")) or str(card.get("name") or "").endswith("+") or "upgrade all" in desc_low):
        return True
    return "upgrade all cards in your hand" in desc_low


def _armaments_upgrade_preview(card: Dict[str, Any]) -> Tuple[int, int, bool, int]:
    """Returns approximate (block_bonus, dmg_bonus_per_hit, removes_random_exhaust, extra_draw) when upgraded by Armaments+."""
    if not isinstance(card, dict) or bool(card.get("is_upgraded")) or str(card.get("name") or "").endswith("+"):
        return (0, 0, False, 0)
    cid = _norm_card_id(card.get("id"))
    if cid.startswith("DEFEND_") or cid == "DEFEND":
        return (3, 0, False, 0)
    if cid == "SHRUG_IT_OFF":
        return (3, 0, False, 0)
    if cid == "TRUE_GRIT":
        return (2, 0, True, 0)
    if cid == "TAUNT":
        return (1, 0, False, 0)
    if cid == "BLOOD_WALL":
        return (4, 0, False, 0)
    if cid.startswith("STRIKE_") or cid == "STRIKE":
        return (0, 3, False, 0)
    if cid == "POMMEL_STRIKE":
        return (0, 1, False, 1)
    if cid == "THUNDERCLAP":
        return (0, 3, False, 0)
    if cid == "BASH":
        return (0, 2, False, 0)
    if cid == "FIGHT_ME":
        return (0, 1, False, 0)
    return (0, 0, False, 0)


def _hits_needed_to_kill_single_enemy(
    per_hit_raw: int,
    ehp: int,
    eblk: int,
    curl_blk: int = 0,
    htk_cap: int = 0,
    has_hs: bool = False,
    hs_rem: int = 0,
    is_intan: bool = False,
    slip_rem: int = 0,
    flutter_rem: int = 0,
    max_hits: int = 1,
) -> Optional[int]:
    """Returns exact hits required to kill one enemy (accounting for Block/Curl Up/HTK/Hardened Shell/Intangible/Slippery/Flutter), or None if impossible within `max_hits`."""
    if ehp <= 0:
        return 0
    if per_hit_raw <= 0 or (has_hs and ehp > hs_rem):
        return None
    rem_hp, rem_blk, rem_curl = int(ehp), int(eblk), int(curl_blk)
    rem_hs, rem_slip, rem_flut = int(hs_rem), int(slip_rem), int(flutter_rem)
    k_needed = 0
    while rem_hp > 0 and k_needed < max_hits:
        k_needed += 1
        # Intangible caps before Block; Slippery (ModifyHpLostAfterOsty) caps unblocked HP loss to 1 and decrements only when HP loss >= 1.
        if is_intan:
            hd = 1
        elif rem_flut > 0:
            hd = int(per_hit_raw * 0.5)
        else:
            hd = per_hit_raw
        if hd <= rem_blk:
            rem_blk -= hd
            continue
        hp_loss = hd - rem_blk
        rem_blk = 0
        if rem_slip > 0:
            hp_loss = min(hp_loss, 1)
            rem_slip -= 1
        if htk_cap > 0:
            hp_loss = min(hp_loss, htk_cap)
        if has_hs:
            hp_loss = min(hp_loss, rem_hs)
            rem_hs -= hp_loss
        if hp_loss > 0 and rem_flut > 0:
            rem_flut -= 1
        rem_hp -= hp_loss
        if rem_hp > 0 and rem_curl > 0:
            rem_blk += rem_curl
            rem_curl = 0
    return k_needed if rem_hp <= 0 else None


def _check_random_multihit_guaranteed_lethal(
    hand: List[Dict[str, Any]],
    energy: int,
    stars: int,
    alive_enemies: List[Dict[str, Any]],
    player: Optional[Dict[str, Any]],
    orbs=None,
    round_num: int = 1,
    max_cards_to_play: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """
    Exact Pigeonhole-Principle lethal check for a single playable RandomEnemy multi-hit Attack
    (e.g. Sword Boomerang+ with 4 hits vs 1 HP + 6 HP enemies -> guaranteed 100% lethal).
    """
    if not alive_enemies or (max_cards_to_play is not None and max_cards_to_play <= 0):
        return None
    if any(
        monster_engine.does_enemy_split_on_death(e)
        or monster_engine.does_enemy_respawn_on_death(e)
        or get_enemy_status_amount(e, "SANDPIT") == 1
        for e in alive_enemies
    ):
        return None
    for c in hand:
        if not c.get("can_play"):
            continue
        desc_low = str(c.get("description") or "").lower()
        if c.get("target_type") != "RandomEnemy" and "random enemy" not in desc_low:
            continue
        if str(c.get("type") or "") != "Attack":
            continue
        c_cost = get_card_energy_cost(c, energy)
        s_cost = get_card_star_cost(c)
        if c_cost > energy or s_cost > stars:
            continue
        if "exhaust" in desc_low and "random" in desc_low:
            continue
        desc_for_hits = re.sub(r"aim\s+affects\s+this\s+card\s+\d+\s+times?", "", desc_low)
        m_times = _RE_TIMES.search(desc_for_hits) if "times" in desc_for_hits else None
        if not m_times:
            continue
        hits = int(m_times.group(1))
        if hits < len(alive_enemies):
            continue
        total_req_hits = 0
        possible = True
        for e in alive_enemies:
            ehp = int(e.get("hp") or 0)
            eblk = int(e.get("block") or 0)
            if ehp <= 0 or is_enemy_dying_or_untargetable(e):
                continue
            tot_dmg_e = estimate_card_damage(
                c,
                current_energy=energy,
                enemy=e,
                orbs=orbs,
                alive_enemies=alive_enemies,
                player=player,
                include_orb_damage=False,
                apply_enemy_caps=False,
            )
            per_hit_raw = max(0, tot_dmg_e // max(1, hits))
            if per_hit_raw <= 0:
                possible = False
                break
            curl_blk = get_enemy_status_amount(e, "CURL_UP") + get_enemy_status_amount(e, "SKITTISH")
            htk_cap = get_enemy_status_amount(e, "HARD_TO_KILL")
            has_hs = enemy_has_status(e, "HARDENED_SHELL")
            hs_rem = get_enemy_status_amount(e, "HARDENED_SHELL") if has_hs else 0
            if has_hs and ehp > hs_rem:
                possible = False
                break
            is_intan = enemy_has_status(e, "INTANGIBLE")
            slip_rem = get_enemy_status_amount(e, "SLIPPERY") if enemy_has_status(e, "SLIPPERY") else 0
            flut_rem = get_enemy_status_amount(e, "FLUTTER")
            k_needed = _hits_needed_to_kill_single_enemy(
                per_hit_raw=per_hit_raw,
                ehp=ehp,
                eblk=eblk,
                curl_blk=curl_blk,
                htk_cap=htk_cap,
                has_hs=has_hs,
                hs_rem=hs_rem,
                is_intan=is_intan,
                slip_rem=slip_rem,
                flutter_rem=flut_rem,
                max_hits=hits,
            )
            if k_needed is None:
                possible = False
                break
            total_req_hits += k_needed
        if possible and total_req_hits <= hits:
            return {
                "action": "play_card",
                "card_id": c.get("id"),
                "name": c.get("name"),
                "upgraded": bool(c.get("is_upgraded") or str(c.get("name") or "").endswith("+")),
                "enchantment": _extract_card_enchantment(c) or None,
                "current_cost": c_cost,
                "target_id": None,
                "label": str(c.get("name") or c.get("id") or "Card"),
            }
    return None


def _clamp_float(val: Any, lo: float, hi: float, default: float = 0.0) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if math.isnan(num) or math.isinf(num):
        return default
    return max(lo, min(hi, num))


def _norm_card_id(cid: Any) -> str:
    if isinstance(cid, str):
        hit = _NORM_CARD_ID_CACHE.get(cid)
        if hit is not None:
            return hit
        res = cid.upper().replace("CARD.", "").strip()
        if len(_NORM_CARD_ID_CACHE) < 2048:
            _NORM_CARD_ID_CACHE[cid] = res
        return res
    return str(cid or "").upper().replace("CARD.", "").strip()


def _is_status_or_curse_card(card: Dict[str, Any]) -> bool:
    ctype = str(card.get("type") or "").strip().lower()
    if ctype in ("status", "curse", "quest"):
        return True
    cid = _norm_card_id(card.get("id"))
    return is_status_or_curse_id(cid, ctype)


def _is_malignant_status_or_curse(card: Dict[str, Any]) -> bool:
    ctype = str(card.get("type") or "").strip().lower()
    cid = _norm_card_id(card.get("id"))
    desc = str(card.get("description") or "").lower()
    if cid in _MALIGNANT_STATUS_IDS:
        return True
    if ctype in ("status", "curse"):
        return any(w in desc for w in ("take ", "lose ", "damage at the end of your turn", "end of your turn"))
    return False


def _card_has_keyword(card: Dict[str, Any], kw_lower: str) -> bool:
    if not isinstance(card, dict):
        return False
    desc_low = str(card.get("description") or "").lower()
    if kw_lower == "ethereal":
        # HoverTips leak "Ethereal" onto cards that merely mention/grant it (e.g. CALL_OF_THE_VOID, SCULPTING_STRIKE).
        if desc_low.strip():
            return bool(re.search(r"(?:^|[.;\n,])\s*ethereal\s*(?:$|[.;\n,])", desc_low))
    for k in (card.get("keywords") or ()):
        kn = (str(k.get("name") or k.get("id") or "") if isinstance(k, dict) else str(k)).lower()
        if kw_lower in kn:
            return True
    if kw_lower == "retain":
        return bool(re.search(r"(?:^|[.\n]\s*)retain\b", desc_low))
    if kw_lower == "ethereal":
        return bool(re.search(r"(?:^|[.;\n,])\s*ethereal\s*(?:$|[.;\n,])", desc_low))
    return kw_lower in desc_low


def _is_basic_starter_card(card: Dict[str, Any]) -> bool:
    if not isinstance(card, dict):
        return False
    cid = _norm_card_id(card.get("id"))
    return cid in ("STRIKE", "DEFEND") or cid.startswith("STRIKE_") or cid.startswith("DEFEND_")


def _card_grants_retain_hand(norm_cid: str, desc_low: str, melodies: Any = ()) -> bool:
    if norm_cid in ("EXPERTISE", "CONVERGENCE", "EQUILIBRIUM", "SALVO"):
        return True
    if norm_cid == "KI_REST":
        return ("WAH" in melodies) or ("CHO" in melodies)
    return "retain your hand this turn" in desc_low


def _card_has_goopy_enchant(card: Dict[str, Any]) -> bool:
    enc = card.get("enchantment")
    if isinstance(enc, dict):
        eid = str(enc.get("id") or enc.get("name") or "").upper()
        if "GOOPY" in eid:
            return True
    elif isinstance(enc, str) and "GOOPY" in enc.upper():
        return True
    return "goopy" in str(card.get("name") or "").lower()



def _get_card_enchantment_amount(card: Dict[str, Any], default: int = 1) -> int:
    """Extract numeric enchantment amount (e.g. Swift 1, Sown 1, Adroit 4, Momentum 5)."""
    if not isinstance(card, dict):
        return int(default)
    for k in ("enchantment_amount", "enchant_amount"):
        if card.get(k) is not None:
            try:
                v = int(card[k])
                if v > 0:
                    return v
            except (TypeError, ValueError):
                pass
    enc = card.get("enchantment")
    if isinstance(enc, dict) and enc.get("amount") is not None:
        try:
            v = int(enc["amount"])
            if v > 0:
                return v
        except (TypeError, ValueError):
            pass
    if isinstance(enc, str):
        m = re.search(r"(\d+)\s*$", enc.strip())
        if m and int(m.group(1)) > 0:
            return int(m.group(1))
    return int(default)


def _resolve_void_form_base_costs(card: Dict[str, Any], sim_energy: int) -> Tuple[int, int]:
    """Restore canonical Energy & Star costs after VoidFormPower's free plays expire mid-turn (Bug G)."""
    bc = card.get("base_cost")
    bs = card.get("base_star_cost")
    is_upg = bool(card.get("is_upgraded") or "+" in str(card.get("name") or ""))
    if bc is None or bs is None:
        try:
            wc = get_wiki_card(card.get("id") or "", card.get("name") or "")
        except Exception:
            wc = None
        if isinstance(wc, dict):
            sub = (wc.get("upgraded") if is_upg and isinstance(wc.get("upgraded"), dict) else wc.get("base")) or wc
            if bc is None:
                bc = sub.get("cost") if sub.get("cost") is not None else wc.get("cost")
            if bs is None:
                bs = sub.get("star_cost") if sub.get("star_cost") is not None else wc.get("star_cost")
    if str(bc or "").strip().upper() == "X":
        e_cost = max(0, int(sim_energy))
    else:
        try:
            e_cost = max(0, int(bc)) if bc is not None else max(0, get_card_energy_cost(card, sim_energy))
        except (TypeError, ValueError):
            e_cost = max(0, get_card_energy_cost(card, sim_energy))
    try:
        s_cost = max(0, int(bs)) if bs is not None else max(0, get_card_star_cost(card))
    except (TypeError, ValueError):
        s_cost = max(0, get_card_star_cost(card))
    return e_cost, s_cost


def _extract_card_enchantment(card: Dict[str, Any]) -> str:
    if not isinstance(card, dict):
        return ""
    enc = card.get("enchantment")
    if isinstance(enc, dict):
        raw = enc.get("id") or enc.get("name") or ""
    elif enc:
        raw = enc
    else:
        raw = ""
    return str(raw or "").upper().replace("ENCHANTMENT.", "").strip()


_ARROW_SHOT_CARD_IDS = {
    "FOOLISH_SHOT", "HEAVY_SHOT", "HOBBLING_SHOT", "QUICK_SHOT",
    "RAIN_SHOT", "REPEAT_SHOT", "TWIN_SHOT", "SKY_SHOT", "TRICK_SHOT",
    "MELODIC_SHOT", "BLOSSOM_SHOT", "DIVINE_SHOT", "THE_SHOT",
}


def _card_aim_multiplier(card: Dict[str, Any]) -> int:
    """Returns how many times Aim applies to `card` (v0.115.0 HEAVY_SHOT=3, HEAVY_SHOT+=4)."""
    if not isinstance(card, dict):
        return 1
    desc_low = str(card.get("description") or "").lower()
    m_aim = re.search(r"aim\s+affects\s+this\s+card\s+(\d+)\s+times?", desc_low)
    if m_aim:
        return max(1, int(m_aim.group(1)))
    if _norm_card_id(card.get("id")) == "HEAVY_SHOT":
        return 4 if bool(card.get("is_upgraded", False)) else 3
    return 1


def _estimate_card_instant_star_gain(card: Dict[str, Any]) -> int:
    """Estimates immediate Star gain from playing `card` this turn (excluding next-turn Star effects)."""
    if not isinstance(card, dict):
        return 0
    cid = str(card.get("id") or "").upper()
    norm_cid = _norm_card_id(cid)
    desc_l = str(card.get("description") or "").lower()
    pre_next = desc_l.split("next turn", 1)[0]
    replay_m = 1 + get_card_replay_count(card)
    if "if " not in pre_next:
        m_sg = re.search(r"\bgain\s+(\d+)(?:\s+star|\s*\[[^\]]*star)", pre_next)
        if m_sg:
            return int(m_sg.group(1)) * replay_m
        m_icons = re.search(r"\bgain\s+((?:\[[^\]]*star[^\]]*\]\s*)+)", pre_next)
        if m_icons:
            cnt = len(re.findall(r"\[[^\]]*star[^\]]*\]", m_icons.group(1)))
            if cnt > 0:
                return cnt * replay_m
    is_upg = bool(card.get("is_upgraded", False))
    if norm_cid == "ROYAL_GAMBLE":
        return 9 * replay_m
    if norm_cid == "VENERATE":
        return (3 if is_upg else 2) * replay_m
    if norm_cid == "SHINING_STRIKE":
        return 2 * replay_m
    if norm_cid == "GLOW":
        return (2 if is_upg else 1) * replay_m
    if norm_cid == "SOLAR_STRIKE":
        return (2 if is_upg else 1) * replay_m
    if norm_cid in ("GATHER_LIGHT", "BIG_BANG", "HIDDEN_CACHE"):
        return 1 * replay_m
    return 0


def _is_bound_card(card: Dict[str, Any]) -> bool:
    if not isinstance(card, dict):
        return False
    if card.get("bound") is True:
        return True
    aff = str(card.get("affliction") or "").upper().replace("AFFLICTION.", "").strip()
    if aff == "BOUND":
        return True
    if _extract_card_enchantment(card) == "BOUND":
        return True
    for kw in (card.get("keywords") or []):
        kw_name = str(kw.get("name") or kw.get("id") or "" if isinstance(kw, dict) else kw).strip().lower()
        if kw_name == "bound":
            return True
    return False


def _card_shoots_arrow(card: Dict[str, Any]) -> bool:
    if not isinstance(card, dict):
        return False
    cid = str(card.get("id") or "").upper().replace("CARD.", "").strip()
    if cid in _ARROW_SHOT_CARD_IDS:
        return True
    desc_low = str(card.get("description") or "").lower()
    if "whenever you shoot an arrow" in desc_low:
        return False
    return "shoot an arrow" in desc_low


def _get_initial_impaled_countdown(enemy: Dict[str, Any]) -> int:
    """Return tracked FIFO Impaled hits-remaining (matches ((pre+2)//3)-((new+2)//3)), defaulting to 3."""
    if get_enemy_status_amount(enemy, "IMPALED") <= 0:
        return 0
    hits_map = run_history.get("_impaled_arrow_hits")
    if isinstance(hits_map, dict):
        eid = str(enemy.get("entity_id") or enemy.get("id") or "")
        q = hits_map.get(eid)
        if isinstance(q, list) and q and int(q[0]) > 0:
            return int(q[0]) + 3 * (len(q) - 1)
    return 3


def _record_impaled_card_play(
    card: Dict[str, Any],
    target_id: Any,
    alive_enemies: List[Dict[str, Any]],
    *,
    player: Optional[Dict[str, Any]] = None,
    energy: int = 0,
    orbs: Optional[List[Dict[str, Any]]] = None,
) -> None:
    if not isinstance(card, dict) or not alive_enemies:
        return
    is_shoot = _card_shoots_arrow(card)
    is_dislodge = _card_dislodges_arrow(card)
    is_atk = str(card.get("type") or "") == "Attack"
    if not (is_shoot or is_dislodge or is_atk):
        return
    tgt_type = str(card.get("target_type") or "")
    desc_low = str(card.get("description") or "").lower()
    if tgt_type == "RandomEnemy" or "random enemy" in desc_low:
        return
    is_aoe = (tgt_type == "AllEnemies") or ("all enemies" in desc_low)
    if is_aoe:
        targets = list(alive_enemies)
    elif target_id is not None:
        targets = [e for e in alive_enemies if e.get("entity_id") == target_id or e.get("id") == target_id]
    elif len(alive_enemies) == 1:
        targets = list(alive_enemies)
    else:
        return
    if not targets:
        return
    hits_map = run_history.setdefault("_impaled_arrow_hits", {})
    if not isinstance(hits_map, dict):
        hits_map = {}
        run_history["_impaled_arrow_hits"] = hits_map
    replay_mult = 1 + get_card_replay_count(card)
    c_hits = (
        max(1, int(_estimate_card_hit_count(card, current_energy=energy, orbs=orbs, player=player) or 1)) * replay_mult
        if is_atk
        else 0
    )
    for en in targets:
        eid = str(en.get("entity_id") or en.get("id") or "")
        if not eid:
            continue
        has_imp = get_enemy_status_amount(en, "IMPALED") > 0
        raw_q = hits_map.get(eid)
        q = list(raw_q) if (has_imp and isinstance(raw_q, list) and raw_q) else ([3] if has_imp else [])
        if is_dislodge:
            if q:
                q.pop(0)
        elif is_shoot:
            if is_atk and c_hits > 0 and q:
                for _ in range(c_hits):
                    if not q:
                        break
                    q[0] -= 1
                    if q[0] <= 0:
                        q.pop(0)
            for _ in range(replay_mult):
                q.append(3)
        elif is_atk and c_hits > 0 and q:
            for _ in range(c_hits):
                if not q:
                    break
                q[0] -= 1
                if q[0] <= 0:
                    q.pop(0)
        if q:
            hits_map[eid] = q
        else:
            hits_map.pop(eid, None)


def _card_dislodges_arrow(card: Dict[str, Any]) -> bool:
    if not isinstance(card, dict):
        return False
    cid = str(card.get("id") or "").upper().replace("CARD.", "").strip()
    if cid in {"WREST", "UPROOT", "RECALL"}:
        return True
    if cid in {"EPIC_RETRIEVAL", "YAH"} or card.get("type") == "Power":
        return False
    desc_low = str(card.get("description") or "").lower()
    if "if this dislodge" in desc_low or "time you dislodge" in desc_low:
        return False
    return "dislodge" in desc_low


def _epic_retrieval_energy_gain(card: Dict[str, Any]) -> int:
    if not isinstance(card, dict):
        return 0
    desc_low = str(card.get("description") or "").lower()
    m_num = re.search(r"gain\s+(\d+)\s*(?:energy|\[[^\]]*energy)", desc_low)
    if m_num:
        return max(0, int(m_num.group(1)))
    m_icons = re.search(r"gain\s+((?:\[(?:[a-z_]*_)?energy[^\]]*\]\s*)+)", desc_low)
    if m_icons:
        cnt = len(re.findall(r"\[(?:[a-z_]*_)?energy[^\]]*\]", m_icons.group(1)))
        if cnt > 0:
            return cnt
    return 4 if card.get("is_upgraded") else 3

def _card_aim_gain_now(card: Dict[str, Any], cur_energy: int = 0, player: Optional[Dict[str, Any]] = None) -> int:
    if not isinstance(card, dict):
        return 0
    desc_low = str(card.get("description") or "").lower()
    if "next turn" in desc_low or "start of your turn" in desc_low:
        return 0
    cid = str(card.get("id") or "").upper().replace("CARD.", "").strip()
    if "aim" not in desc_low and cid not in ("NOCK", "CHO_READY"):
        return 0
    is_upg = bool(card.get("is_upgraded", False))
    replay_m = 1 + get_card_replay_count(card)
    m_aim = re.search(r"\bgain\s+(\d+)\s+aim\b", desc_low)
    if m_aim:
        val = int(m_aim.group(1))
        if str(card.get("cost", "")).upper() == "X" or cid == "BRACE":
            val *= _effective_x_value(cur_energy, player)
        return val * replay_m
    if cid == "NOCK":
        return (7 if is_upg else 5) * replay_m
    if cid == "CHO_READY":
        return (4 if is_upg else 3) * replay_m
    return 0


def _get_initial_arrow_state(player: Optional[Dict[str, Any]], hand: Optional[List[Dict[str, Any]]]) -> Tuple[bool, Optional[int]]:
    if isinstance(player, dict) and player.get("arrows") is not None:
        try:
            return True, max(0, int(player["arrows"]))
        except Exception:
            pass
    if isinstance(player, dict):
        char_low = str(player.get("character") or "").lower()
        hand_list = list(hand or [])
        if "fool" in char_low and any(_card_shoots_arrow(c) or _norm_card_id(c.get("id")) == "CHO_FIRM" for c in hand_list):
            cur_e = int(player.get("energy") or 0)
            if any(
                _card_shoots_arrow(c)
                and c.get("can_play") is False
                and get_card_energy_cost(c, cur_e) <= cur_e
                for c in hand_list
            ):
                return True, 0
            return True, 1 + get_player_status_amount(player, "QUIVER")
    return False, None


def _card_post_play_limit(card: Dict[str, Any]) -> Optional[int]:
    if not isinstance(card, dict):
        return None
    cid = _norm_card_id(card.get("id"))
    desc_low = str(card.get("description") or "").lower()
    if "more card" not in desc_low and cid != "ENCORE":
        return None
    m = re.search(r"(?:can\s+only\s+play|cannot\s+play\s+more\s+than)\s+(\d+)\s+more\s+cards?\s+this\s+turn", desc_low)
    if m:
        return max(0, int(m.group(1)))
    if cid == "ENCORE":
        return 1
    return None


def _card_melodies(card: Dict[str, Any]) -> frozenset:
    if not isinstance(card, dict):
        return frozenset()
    cid = _norm_card_id(card.get("id"))
    tokens = set(cid.split("_"))
    found = {t for t in ("WAH", "CHO", "KI") if t in tokens}
    for tg in (card.get("tags") or ()):
        tg_u = str(tg).upper().strip()
        if tg_u in ("WAH", "CHO", "KI"):
            found.add(tg_u)
    return frozenset(found)


def _has_exact_melody_set(player: Optional[Dict[str, Any]]) -> bool:
    return isinstance(player, dict) and isinstance(player.get("melodies_played_this_turn"), (list, tuple, set))


def _get_initial_melody_state(player: Optional[Dict[str, Any]], hand: Optional[List[Dict[str, Any]]]) -> Tuple[frozenset, int]:
    mels = set()
    inferred = 0
    if isinstance(player, dict):
        for m_tok in (player.get("melodies_played_this_turn") or []):
            m_u = str(m_tok or "").upper().strip()
            if m_u in ("WAH", "CHO", "KI"):
                mels.add(m_u)
        try:
            if player.get("melodies_this_turn") is not None:
                inferred = max(inferred, min(3, max(0, int(player["melodies_this_turn"]))))
        except Exception:
            pass
        for st in (player.get("status") or player.get("statuses") or player.get("powers") or []):
            if not isinstance(st, dict):
                continue
            sid = str(st.get("id") or "").upper()
            sname = str(st.get("name") or "").upper()
            if "MELODY" in sid or "MELODY" in sname:
                for m in ("WAH", "CHO", "KI"):
                    if m in sid or m in sname:
                        mels.add(m)
    for c in (hand or []):
        if not isinstance(c, dict):
            continue
        cid = _norm_card_id(c.get("id"))
        desc_low = str(c.get("description") or "").lower()
        if cid in ("RHYTHM_STRIKE", "MELODIC_SHOT"):
            m_h = re.search(r"\(hits\s+(\d+)\s+times?\)", desc_low)
            if m_h:
                inferred = max(inferred, max(0, int(m_h.group(1)) - 1))
        elif cid == "STEADY_CADENCE":
            m_d = re.search(r"\(draw\s+(\d+)\s+cards?\)", desc_low)
            if m_d:
                inferred = max(inferred, max(0, int(m_d.group(1))))
        elif cid == "CODA":
            try:
                cost_v = int(str(c.get("cost") or 6))
                if cost_v < 6:
                    inferred = max(inferred, (6 - cost_v) // 2)
            except Exception:
                pass
    return frozenset(mels), min(3, max(len(mels), inferred))


def _get_vambrace_active(player: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(player, dict):
        return False
    r = get_player_relic(player, "VAMBRACE")
    if not r:
        return False
    if "active" in r:
        return bool(r["active"])
    return False


def _estimate_hand_playable_block_cap(
    cards: List[Dict[str, Any]],
    energy: int,
    player: Optional[Dict[str, Any]] = None,
    alive_enemies: Optional[List[Dict[str, Any]]] = None,
) -> int:
    """Sums playable Block across `cards`, halving secondary baked-in Vambrace descriptions."""
    blk_vals: List[int] = []
    for c in (cards or []):
        if not isinstance(c, dict) or not is_block_card(c):
            continue
        if get_card_energy_cost(c, energy) > energy:
            continue
        if "can_play" in c and not c.get("can_play"):
            continue
        v = max(0, int(estimate_card_block(c, current_energy=energy, player=player, alive_enemies=alive_enemies) or 0))
        if v > 0:
            blk_vals.append(v)
    if not blk_vals:
        return 0
    if _get_vambrace_active(player) and len(blk_vals) > 1:
        top = max(blk_vals)
        top_idx = blk_vals.index(top)
        return top + sum(v // 2 for idx, v in enumerate(blk_vals) if idx != top_idx)
    return sum(blk_vals)


def _estimate_stretch_gain(card: Dict[str, Any], dmg_dealt: Optional[int] = None) -> int:
    if not isinstance(card, dict):
        return 0
    desc_low = str(card.get("description") or "").lower()
    cid = _norm_card_id(card.get("id"))
    if "stretch" not in desc_low:
        return 0
    if cid == "BLOSSOM_SHOT" or ("gain stretch equal to" in desc_low and "damage dealt" in desc_low):
        return max(0, int(dmg_dealt)) if dmg_dealt is not None else 0
    if re.search(r"start of your (?:next )?turn,?\s*gain\s+\d+\s+stretch", desc_low):
        return 0
    m_st = re.search(r"gain\s+(\d+)\s+stretch", desc_low)
    if m_st:
        return int(m_st.group(1))
    is_upg = bool(card.get("is_upgraded", False))
    if cid == "BOUNCE":
        return 11 if is_upg else 8
    if cid == "CHO_KI":
        # v0.115.0 CHO_KI says "Regain any spent Stretch." (no fixed flat Stretch grant)
        if "regain any spent stretch" in desc_low:
            return 0
        return 11 if is_upg else 8
    return 0


def _get_initial_facing(player: Optional[Dict[str, Any]]) -> Optional[str]:
    if not isinstance(player, dict):
        return None
    raw_f = str(player.get("facing") or "").strip().lower()
    if raw_f in ("left", "right"):
        return raw_f
    for st in (player.get("status") or player.get("statuses") or player.get("powers") or []):
        if not isinstance(st, dict):
            continue
        sid = str(st.get("id") or "").upper()
        if "SURROUNDED" in sid:
            st_f = str(st.get("facing") or "").strip().lower()
            if st_f in ("left", "right"):
                return st_f
    return None


def _compute_sim_enemy_threat(
    en: Dict[str, Any],
    sim: Dict[str, Any],
    player: Optional[Dict[str, Any]],
    weak_mult: float,
) -> int:
    eff_en_threat = int(en.get("threat", 0)) + int(round(en.get("extra_threat", 0.0)))
    if eff_en_threat <= 0 or en.get("stunned", False):
        return 0
    hits = max(1, int(en.get("hits", 1)))
    raw_per_hit = max(0, eff_en_threat // hits)
    facing = sim.get("facing")
    back_side = en.get("back_side")
    init_is_back = bool(en.get("init_is_back", False))
    cur_is_back = bool(
        facing in ("left", "right")
        and back_side in ("left", "right")
        and facing != back_side
    )
    str_up = int(en.get("str_up", 0))
    str_down = int(sim.get("str_down", {}).get(en.get("id"), 0))
    tainted_delta = int(sim.get("tainted_delta", 0))
    init_weak = bool(en.get("init_weak", 0) > 0)
    newly_weak = bool(en.get("weak", 0) > 0 and not init_weak)
    if (
        cur_is_back == init_is_back
        and str_up == 0
        and str_down == 0
        and tainted_delta == 0
        and not newly_weak
    ):
        per_hit = raw_per_hit
    else:
        player_vuln = bool(player and get_player_status_amount(player, "VULNERABLE") > 0)
        vuln_mult = 1.5 if player_vuln else 1.0
        init_mult = (1.5 if init_is_back else 1.0) * (weak_mult if init_weak else 1.0) * vuln_mult
        base_raw = _invert_floor_mult(raw_per_hit, init_mult) if init_mult != 1.0 else raw_per_hit
        atk_after_str = max(0.0, float(base_raw + str_up - str_down))
        atk_after_vuln = atk_after_str * vuln_mult
        atk_with_tainted = atk_after_vuln + float(tainted_delta)
        final_mult = (weak_mult if (init_weak or newly_weak) else 1.0) * (1.5 if cur_is_back else 1.0)
        per_hit = max(0, int(math.floor(atk_with_tainted * final_mult + 1e-9)))
    cur_threat = per_hit * hits
    if sim.get("colossus") and en.get("vuln", 0) > 0:
        cur_threat = int(cur_threat * 0.5)
    return max(0, cur_threat)


def _is_pure_temp_mitigation_exhaust_skill(
    card: Dict[str, Any],
    player: Dict[str, Any],
    sim: Optional[Dict[str, Any]] = None,
) -> bool:
    if not isinstance(card, dict):
        return False
    if str(card.get("type") or "").strip().lower() != "skill":
        return False
    if _card_has_goopy_enchant(card):
        return False

    desc_low = str(card.get("description") or "").lower()
    if "exhaust" not in desc_low and not any("exhaust" in str(k).lower() for k in (card.get("keywords") or [])):
        return False
    kw_names = [
        str(k.get("name", "") if isinstance(k, dict) else k).strip().lower()
        for k in (card.get("keywords") or [])
    ]
    if "ethereal" in kw_names or "ethereal" in desc_low:
        return False

    has_kw_exhaust = any(k == "exhaust" or re.search(r"\bexhaust\b", k) for k in kw_names)
    has_desc_self_exhaust = bool(
        re.search(r"(?:^|[.\n]\s*)exhaust\b", desc_low)
        and not re.search(
            r"(?:^|[.\n]\s*)exhaust\s+(?:a|an|\d+|up\s+to|your|all|any|cards?\b)",
            desc_low,
        )
    )
    if not (has_kw_exhaust or has_desc_self_exhaust):
        return False

    if any(w in desc_low for w in ("damage", "poison", "doom", "vulnerable")):
        return False
    if re.search(r"\bdraw\b", desc_low):
        return False
    if (
        re.search(r"\b(?:energy|stars?)\b", desc_low)
        or "energy_icon" in desc_low
        or "star_icon" in desc_low
    ):
        return False
    if re.search(r"\b(?:summon|channel|forge)\b", desc_low):
        return False
    if any(
        w in desc_low
        for w in (
            "add ",
            "create",
            "into your hand",
            "into your draw",
            "into your discard",
            "fetch",
            "upgrade",
            "transform",
            "exhaust a",
            "exhaust 1",
            "exhaust up to",
            "exhaust your hand",
            "next turn",
            "permanently",
            "procure",
            "potion",
            "heal",
            "extra turn",
            "play all",
            "set their hp",
            "fill your hand",
            "random cards from your hand",
        )
    ):
        return False

    if "strength" in desc_low:
        is_temp_enemy_str_loss = bool(
            re.search(r"lose[s]?\s+(?:\d+|x)\s+strength", desc_low)
            and "this turn" in desc_low
        )
        if not is_temp_enemy_str_loss:
            return False
    if any(
        w in desc_low
        for w in (
            "dexterity",
            "focus",
            "plating",
            "thorns",
            "artifact",
            "ritual",
            "barricade",
            "heal",
            "max hp",
        )
    ):
        return False
    if "weak" in desc_low and "this turn" not in desc_low:
        return False

    if "block" in desc_low or is_block_card(card):
        has_retention = (
            get_player_status_amount(player, "BARRICADE") > 0
            or get_player_status_amount(player, "BLUR") > 0
            or player_has_relic(player, "STURDY_CLAMP")
        )
        if not has_retention and isinstance(sim, dict):
            played_ids = {
                _norm_card_id(p[0])
                for p in (sim.get("played_ids_tuple") or ())
                if p and p[0]
            }
            if "BLUR" in played_ids or "BARRICADE" in played_ids:
                has_retention = True
        if has_retention:
            return False

    return True

def _sanitize_jit_card_scalars(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    cons_raw = raw.get("consumes_rem_hand", False)
    if isinstance(cons_raw, str):
        cons_mode: Any = cons_raw.strip().lower()
        if cons_mode in ("false", "0", "none", ""):
            cons_mode = False
    else:
        cons_mode = bool(cons_raw)
    return {
        "dmg_delta": _clamp_float(raw.get("dmg_delta", 0.0), -100.0, 200.0),
        "blk_delta": _clamp_float(raw.get("blk_delta", 0.0), -50.0, 200.0),
        "energy_delta": _clamp_float(raw.get("energy_delta", 0.0), -5.0, 10.0),
        "star_delta": _clamp_float(raw.get("star_delta", 0.0), -10.0, 20.0),
        "self_hp_loss": _clamp_float(raw.get("self_hp_loss", 0.0), 0.0, 50.0),
        "utility_delta": _clamp_float(raw.get("utility_delta", 0.0), -35.0, 40.0),
        "post_card_cost_delta": _clamp_float(raw.get("post_card_cost_delta", 0.0), -3.0, 3.0),
        "post_card_dmg_proc": _clamp_float(raw.get("post_card_dmg_proc", 0.0), -20.0, 50.0),
        "post_attack_blk_proc": _clamp_float(raw.get("post_attack_blk_proc", 0.0), -20.0, 50.0),
        "post_lock_draw": bool(raw.get("post_lock_draw", False)),
        "blk_per_rem_non_atk": _clamp_float(raw.get("blk_per_rem_non_atk", 0.0), -20.0, 50.0),
        "dmg_per_rem_card": _clamp_float(raw.get("dmg_per_rem_card", 0.0), -20.0, 50.0),
        "consumes_rem_hand": cons_mode,
    }


def _sanitize_jit_enemy_scalars(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    ak_raw = raw.get("avoid_kill_until_clear", False)
    if isinstance(ak_raw, bool):
        avoid_kill = 180.0 if ak_raw else 0.0
    elif ak_raw:
        avoid_kill = _clamp_float(ak_raw, 0.0, 300.0, 180.0)
        if avoid_kill <= 1.0:
            avoid_kill = 180.0
    else:
        avoid_kill = 0.0
    return {
        "target_priority_delta": _clamp_float(raw.get("target_priority_delta", 0.0), -300.0, 400.0),
        "per_skill_enrage_dmg": _clamp_float(raw.get("per_skill_enrage_dmg", 0.0), 0.0, 20.0),
        "per_unblocked_hit_penalty": _clamp_float(raw.get("per_unblocked_hit_penalty", 0.0), 0.0, 100.0),
        "avoid_kill_until_clear": avoid_kill,
    }


def _sim_current_unblocked_threat(sim: Dict[str, Any], player: Dict[str, Any]) -> int:
    total_inc = 0
    accel_amt = get_player_status_amount(player, "ACCELERANT")
    cur_accel = accel_amt + int(sim.get("bonus_accel", 0))
    has_krane = player_has_relic(player, "PAPER_KRANE")
    weak_mult = 0.60 if has_krane else 0.75
    for en in sim.get("enemies", ()):
        is_intan = int(en.get("intangible") or 0) > 0
        unblk_eot = max(0, int(en.get("eot_dmg", 0)) - int(en.get("block", 0)))
        if is_intan and unblk_eot > 0:
            unblk_eot = min(unblk_eot, 1)
        p_dmg = compute_poison_turn_damage(int(en.get("poison", 0)), cur_accel, is_intangible=is_intan)
        if int(en.get("hp", 0)) - unblk_eot - p_dmg <= 0:
            continue
        _en_wm = _calc_weak_mult(has_krane, int(en.get("debilitate") or 0) > 0)
        total_inc += _compute_sim_enemy_threat(en, sim, player, _en_wm)
    osty_pool = int(sim.get("osty_hp", 0)) if sim.get("osty_alive") else 0
    inc_after_osty = max(0, total_inc - osty_pool)
    eot_auto_blk = compute_sim_eot_auto_block(sim, player)
    return max(0, inc_after_osty - (int(sim.get("block", 0)) + eot_auto_blk)) + int(sim.get("self_dmg_unblk", 0))


def _score_live_pile_card(
    card: Dict[str, Any],
    rem_e: int,
    rem_s: int,
    def_deficit: int,
    player: Dict[str, Any],
    alive_enemies: list,
    orbs=None,
) -> float:
    """Computes instantaneous playable utility of one card residing in draw/discard pile."""
    if _is_status_or_curse_card(card):
        return -10.0 if _is_malignant_status_or_curse(card) else -6.5

    desc_low = str(card.get("description") or "").lower()
    if "unplayable" in desc_low:
        return -6.5

    raw_cost = str(card.get("cost", "1")).upper()
    if raw_cost == "X":
        c_cost = 1 if rem_e > 0 else (0 if player_has_relic(player, "CHEMICAL_X") else 99)
    else:
        c_cost = get_card_energy_cost(card, rem_e)
    s_cost = get_card_star_cost(card)
    if c_cost > rem_e or s_cost > rem_s:
        return -3.0

    blk = estimate_card_block(card, current_energy=rem_e, player=player, alive_enemies=alive_enemies)
    dmg = 0
    for e in (alive_enemies or [None]):
        dmg = max(
            dmg,
            estimate_card_damage(
                card,
                current_energy=rem_e,
                enemy=e,
                player=player,
                alive_enemies=alive_enemies,
                orbs=orbs,
            ),
        )
    useful_blk = (
        min(blk, def_deficit) * 3.5 + max(0, blk - def_deficit) * 0.8
        if def_deficit > 0
        else blk * 0.9
    )
    score = dmg * 2.1 + useful_blk
    ctype = str(card.get("type") or "")
    cid = _norm_card_id(card.get("id"))
    if ctype == "Power":
        score += 10.0
    if c_cost == 0 and any(w in desc_low for w in ("gain", "draw", "energy", "star")):
        score += 8.0
    elif "draw" in desc_low:
        score += 4.0
    if _card_has_goopy_enchant(card):
        score += 6.0
    if cid in _HARVEST_CARD_IDS:
        score += 8.0
    if c_cost == 0:
        score += 1.5
    return max(0.5, score) if score > 0 else 0.5


def _card_eot_hazard_damage(card: Dict[str, Any], hand_size_after: int = 5) -> Tuple[int, int]:
    """Returns (blockable_eot_dmg, unblockable_hp_loss) for a single Status/Curse card in hand."""
    if not isinstance(card, dict):
        return 0, 0
    cid = _norm_card_id(card.get("id"))
    ctype = str(card.get("type") or "").strip().lower()
    if ctype not in ("status", "curse") and cid not in _EOT_HAZARD_EXACT_IDS:
        return 0, 0
    cdesc = str(card.get("description") or "").lower()
    if cid == "REGRET":
        m_per = re.search(r"lose\s+(\d+)\s+hp\s+for\s+each\s+card", cdesc)
        mult = int(m_per.group(1)) if m_per else 1
        return 0, mult * max(1, hand_size_after)
    m_take = re.search(r"take\s+(\d+)\s+damage", cdesc)
    m_lose = re.search(r"lose\s+(\d+)\s+hp", cdesc)
    if m_take:
        return int(m_take.group(1)), 0
    if m_lose:
        return 0, int(m_lose.group(1))
    if cid == "BAD_LUCK":
        return 0, 13
    if cid == "BECKON":
        return 0, 6
    if cid == "TOXIC":
        return 5, 0
    if cid in ("BURN", "DECAY"):
        return 2, 0
    if cid in ("INFECTION", "WITHER"):
        return 3, 0
    if cid == "DISINTEGRATION":
        return 6, 0
    return 0, 0


def _compute_draw_hazard_risk(
    draw_count: int,
    draw_pile: list,
    discard_pile: list,
    hand_size_after: int = 5,
) -> Tuple[float, int, int]:
    """
    Returns (expected_total_hazard_dmg, worst_case_blockable_dmg, worst_case_hp_loss)
    from drawing `draw_count` cards out of `draw_pile` (and `discard_pile` on reshuffle).
    """
    n = max(0, int(draw_count or 0))
    if n == 0 or (not draw_pile and not discard_pile):
        return 0.0, 0, 0

    def _haz_list(pile):
        out = []
        for c in pile:
            b, h = _card_eot_hazard_damage(c, hand_size_after=hand_size_after)
            if b > 0 or h > 0:
                out.append((b, h))
        return out

    dp_haz = _haz_list(draw_pile)
    exp_dmg = 0.0
    worst_blk = 0
    worst_hp = 0
    if n <= len(draw_pile):
        if dp_haz:
            tot_dp = sum(b + h for b, h in dp_haz)
            exp_dmg = (tot_dp / len(draw_pile)) * n
            dp_sorted = sorted(dp_haz, key=lambda x: x[0] + x[1], reverse=True)[:n]
            worst_blk = sum(b for b, _ in dp_sorted)
            worst_hp = sum(h for _, h in dp_sorted)
    else:
        if dp_haz:
            exp_dmg += sum(b + h for b, h in dp_haz)
            worst_blk += sum(b for b, _ in dp_haz)
            worst_hp += sum(h for _, h in dp_haz)
        rem = min(n - len(draw_pile), len(discard_pile))
        if rem > 0 and discard_pile:
            dc_haz = _haz_list(discard_pile)
            if dc_haz:
                tot_dc = sum(b + h for b, h in dc_haz)
                exp_dmg += (tot_dc / len(discard_pile)) * rem
                dc_sorted = sorted(dc_haz, key=lambda x: x[0] + x[1], reverse=True)[:rem]
                worst_blk += sum(b for b, _ in dc_sorted)
                worst_hp += sum(h for _, h in dc_sorted)
    return exp_dmg, worst_blk, worst_hp


def evaluate_draw_action_expected_value(
    draw_count: int,
    sim: Dict[str, Any],
    player: Dict[str, Any],
    alive_enemies: list,
    extra_block_from_card: int = 0,
    retain_hand_drawn: bool = False,
) -> float:
    """
    Live Hypergeometric & Reshuffle-Boundary Draw EV:
    - Case A (N <= |draw_pile|): exact hypergeometric mean utility over draw_pile.
    - Case B (N > |draw_pile|, K = |draw_pile|): deterministic top K utility plus
      discard_pile mean for remaining (N - K) minus Status/Curse reshuffle penalty.
    - Incorporates EOT hand-hazard draw risk (e.g. Wither+2 concentration at low HP).
    - When `retain_hand_drawn=True` (e.g. Expertise), unplayable cards drawn at low/0
      remaining energy carry over into Turn t+1 at full max_energy (discounted by 0.55).
    """
    n = max(0, int(draw_count or 0))
    if n == 0:
        return 0.0

    rem_e = int(sim.get("energy", 0))
    rem_s = int(sim.get("stars", 0))
    if "draw_pile" not in player and "discard_pile" not in player:
        base_ev = float(n) * (9.5 if rem_e >= 2 else (6.0 if rem_e >= 1 else 0.0))
        if retain_hand_drawn:
            max_e_fb = max(rem_e, int(player.get("max_energy") or 3))
            base_ev = max(base_ev, float(n) * (9.5 if max_e_fb >= 2 else 6.0) * 0.55)
        return round(base_ev, 3)

    draw_pile = list(player.get("draw_pile") or [])
    discard_pile = list(player.get("discard_pile") or [])
    if not draw_pile and not discard_pile:
        return 0.0

    orbs = sim.get("orbs")
    if "enemies" in sim:
        def_deficit = _sim_current_unblocked_threat(sim, player)
    else:
        total_t = sum(int(e.get("threat") or 0) for e in (alive_enemies or []))
        def_deficit = max(0, total_t - int(sim.get("block", player.get("block") or 0)))

    def _pile_draw_ev(e_avail: int, s_avail: int, def_def: int) -> float:
        d_scores = [
            _score_live_pile_card(c, e_avail, s_avail, def_def, player, alive_enemies, orbs=orbs)
            for c in draw_pile
        ]
        if n <= len(draw_pile):
            return (sum(d_scores) / len(draw_pile)) * n
        det_ev = sum(d_scores)
        rem_need = n - len(draw_pile)
        if not discard_pile or rem_need <= 0:
            return det_ev
        drawn_from_reshuffle = min(rem_need, len(discard_pile))
        dc_scores = [
            _score_live_pile_card(c, e_avail, s_avail, def_def, player, alive_enemies, orbs=orbs)
            for c in discard_pile
        ]
        dc_mean = sum(dc_scores) / len(discard_pile)
        bad_cnt = sum(1 for c in discard_pile if _is_status_or_curse_card(c))
        bad_ratio = bad_cnt / len(discard_pile)
        contam_penalty = drawn_from_reshuffle * bad_ratio * 12.0
        return det_ev + drawn_from_reshuffle * dc_mean - contam_penalty

    total_ev = _pile_draw_ev(rem_e, rem_s, def_deficit)
    if retain_hand_drawn:
        next_e = max(rem_e, int(player.get("max_energy") or 3))
        if next_e > rem_e:
            retained_ev = _pile_draw_ev(next_e, rem_s, 0) * 0.55
            if retained_ev > total_ev:
                total_ev = retained_ev

    # EOT hand-hazard risk (Wither / Wither+2, Burn, Decay, Beckon, Bad Luck, etc.)
    hp = int(player.get("hp") or 50)
    cur_hand_cnt = int(sim.get("hand_count", len(player.get("hand") or ())))
    exp_haz, worst_blk_haz, worst_hp_haz = _compute_draw_hazard_risk(
        n, draw_pile, discard_pile, hand_size_after=cur_hand_cnt + n
    )
    if exp_haz > 0:
        # Check whether player's spare Block buffer absorbs worst-case blockable hazards
        extra_blk_c = max(0, int(extra_block_from_card or 0))
        if "enemies" in sim:
            weak_m_ev = 0.60 if player_has_relic(player, "PAPER_KRANE") else 0.75
            cur_accel_ev = get_player_status_amount(player, "ACCELERANT") + int(sim.get("bonus_accel", 0))
            any_killed_ev = any(e.get("hp", 0) <= 0 and e.get("init_hp", 0) > 0 for e in sim["enemies"])
            live_threat_ev = 0
            for e in sim["enemies"]:
                if e.get("hp", 0) <= 0:
                    continue
                is_intan_ev = int(e.get("intangible") or 0) > 0
                unblk_eot_ev = max(0, int(e.get("eot_dmg", 0)) - int(e.get("block", 0)))
                if is_intan_ev and unblk_eot_ev > 0:
                    unblk_eot_ev = min(unblk_eot_ev, 1)
                p_dmg_ev = compute_poison_turn_damage(int(e.get("poison", 0)), cur_accel_ev, is_intangible=is_intan_ev)
                if int(e.get("hp", 0)) - unblk_eot_ev - p_dmg_ev <= 0:
                    continue
                if any_killed_ev and int(e.get("ravenous") or 0) > 0:
                    continue
                live_threat_ev += _compute_sim_enemy_threat(e, sim, player, weak_m_ev)
            osty_ev = int(sim.get("osty_hp", 0)) if sim.get("osty_alive") else 0
            eff_blk_ev = int(sim.get("block", 0)) + extra_blk_c + compute_sim_eot_auto_block(sim, player) + osty_ev
            spare_blk = max(0, eff_blk_ev - live_threat_ev)
        else:
            total_t = sum(int(e.get("threat") or 0) for e in (alive_enemies or []))
            spare_blk = max(0, int(sim.get("block", player.get("block") or 0)) + extra_blk_c - total_t)
        unblk_worst_haz = max(0, worst_blk_haz - spare_blk) + worst_hp_haz
        low_hp_mult = 4.0 if hp <= 15 else (2.2 if hp <= 30 else 1.1)
        total_ev -= exp_haz * low_hp_mult
        if def_deficit == 0 and unblk_worst_haz >= hp:
            total_ev -= 250.0
        elif def_deficit == 0 and hp <= 18 and unblk_worst_haz >= max(1, hp - 3):
            total_ev -= 90.0

    return round(total_ev, 3)


def _lookup_card_jit_scalars(
    card: Dict[str, Any],
    sieve_info: Dict[str, Any],
    session_cache: Optional[SessionCache],
    state_bucket: str,
) -> Dict[str, Any]:
    direct = card.get("jit_scalars")
    if isinstance(direct, dict):
        return _sanitize_jit_card_scalars(direct)
    if session_cache is None or sieve_info.get("is_pure_atomic"):
        return {}
    cid = _norm_card_id(card.get("id"))
    residual_key = "; ".join(sieve_info.get("residual_clauses") or ())
    raw_desc = str(card.get("description") or "")
    hit = session_cache.get_combat_scalar(cid, residual_key, state_bucket=state_bucket)
    if hit is None and raw_desc and raw_desc != residual_key:
        hit = session_cache.get_combat_scalar(cid, raw_desc, state_bucket=state_bucket)
    return _sanitize_jit_card_scalars(hit)


def check_combat_jit_requirements(
    state: Dict[str, Any],
    session_cache: Optional[SessionCache] = None,
) -> Optional[Dict[str, Any]]:
    """
    Scans playable hand cards (via M1 semantic_sieve) and alive enemy statuses.
    If unmodeled residual mechanics miss `session_cache`, builds and returns a
    structured YIELD_FOR_AGENT / COMBAT_JIT_PRICING payload.
    """
    battle = state.get("battle", {}) or {}
    player = state.get("player", {}) or {}
    hand = player.get("hand") or []
    alive_enemies = [
        e for e in (battle.get("enemies") or []) if int(e.get("hp") or 0) > 0 and not e.get("is_dead")
    ]
    if not alive_enemies:
        return None

    seed = str(state.get("seed") or run_history.get("seed") or "")
    if session_cache is not None and state.get("seed"):
        session_cache.sync_seed(seed)
    bucket = compute_combat_state_bucket(player, alive_enemies)

    unknown_cards = []
    seen_card_sigs = set()
    for c in hand:
        if not c.get("can_play"):
            continue
        if _is_status_or_curse_card(c):
            continue
        sieve = sieve_card_text(c, in_combat=True)
        if sieve.get("is_pure_atomic") or sieve.get("creates_random_card"):
            continue
        cid = _norm_card_id(c.get("id"))
        residual_key = "; ".join(sieve.get("residual_clauses") or ())
        raw_desc = str(c.get("description") or "")
        cached = None
        if session_cache is not None:
            cached = session_cache.get_combat_scalar(cid, residual_key, state_bucket=bucket)
            if cached is None and raw_desc and raw_desc != residual_key:
                cached = session_cache.get_combat_scalar(cid, raw_desc, state_bucket=bucket)
        if cached is None:
            dedup = (cid, residual_key)
            if dedup in seen_card_sigs:
                continue
            seen_card_sigs.add(dedup)
            unknown_cards.append(
                {
                    "card_id": cid,
                    "name": c.get("name", cid),
                    "type": c.get("type", ""),
                    "cost": c.get("cost"),
                    "description": raw_desc,
                    "residual_clauses": sieve.get("residual_clauses") or [],
                    "residual_key": residual_key,
                    "atomic": sieve.get("atomic") or {},
                    "context_sensitive": bool(sieve.get("context_sensitive")),
                }
            )

    missing_enemy_statuses = []
    for st in monster_engine.find_unknown_enemy_statuses(alive_enemies):
        cached_st = None
        if session_cache is not None:
            ckey = st["cache_key"]
            cached_st = session_cache.get_combat_scalar(
                ckey, st["description"] or st["name"], state_bucket=bucket
            )
            if cached_st is None:
                cached_st = session_cache.get_combat_scalar(ckey, st["status_id"], state_bucket=bucket)
        if cached_st is None:
            missing_enemy_statuses.append(st)

    if not unknown_cards and not missing_enemy_statuses:
        return None

    return {
        "status": "YIELD_FOR_AGENT",
        "yield_type": "COMBAT_JIT_PRICING",
        "state_bucket": bucket,
        "unknown_cards": unknown_cards,
        "unknown_enemy_statuses": missing_enemy_statuses,
        "combat_context": {
            "round": int(battle.get("round", 1)),
            "player": {
                "hp": player.get("hp"),
                "max_hp": player.get("max_hp"),
                "block": player.get("block", 0),
                "energy": player.get("energy", 0),
                "stars": player.get("stars", 0),
                "status": player.get("status") or player.get("statuses") or player.get("powers") or [],
                "relics": [r.get("id") or r.get("name") for r in (player.get("relics") or [])],
                "orbs": player.get("orbs") or [],
            },
            "hand": [
                {
                    "id": _norm_card_id(x.get("id")),
                    "name": x.get("name"),
                    "type": x.get("type"),
                    "cost": x.get("cost"),
                    "can_play": bool(x.get("can_play")),
                    "description": x.get("description"),
                }
                for x in hand
            ],
            "draw_pile": [x.get("name") or x.get("id") for x in (player.get("draw_pile") or [])],
            "discard_pile": [x.get("name") or x.get("id") for x in (player.get("discard_pile") or [])],
            "exhaust_pile": [x.get("name") or x.get("id") for x in (player.get("exhaust_pile") or [])],
            "enemies": [
                {
                    "entity_id": e.get("entity_id") or e.get("id"),
                    "name": e.get("name"),
                    "hp": e.get("hp"),
                    "max_hp": e.get("max_hp"),
                    "block": e.get("block", 0),
                    "intents": e.get("intents") or [],
                    "status": e.get("status") or e.get("statuses") or e.get("powers") or [],
                }
                for e in alive_enemies
            ],
        },
        "pricing_anchors": {
            "dmg_value": 2.4,
            "kill_bonus": 175.0,
            "safe_chip_hp_penalty": 3.2,
            "excess_hp_penalty": 13.5,
            "danger_hp_penalty": 26.0,
            "utility_delta_range": [-35.0, 40.0],
            "card_fields": [
                "dmg_delta", "blk_delta", "energy_delta", "star_delta", "self_hp_loss", "utility_delta",
                "post_card_cost_delta", "post_card_dmg_proc", "post_attack_blk_proc", "post_lock_draw",
                "blk_per_rem_non_atk", "dmg_per_rem_card", "consumes_rem_hand",
            ],
            "enemy_status_fields": [
                "target_priority_delta", "per_skill_enrage_dmg", "per_unblocked_hit_penalty", "avoid_kill_until_clear",
            ],
        },
    }


def _check_harvest_lock_context(hand: list, player: Dict[str, Any], alive_enemies: list, is_minion_fn=None) -> Dict[str, Any]:
    """Determines if meta-scaling Harvest Lock stalling (Feed / Hand of Greed / Goopy) applies."""
    stall_turns = int(
        player.get("harvest_stall_turns")
        if "harvest_stall_turns" in player
        else run_history.get("harvest_stall_turns", 0) or 0
    )
    if stall_turns >= 3:
        return {"active": False, "timed_out": True, "stall_turns": stall_turns}

    real_enemies = [
        e for e in (alive_enemies or [])
        if not (is_minion_fn(e) if is_minion_fn else False) and int(e.get("hp") or 0) > 0
    ]
    if not (1 <= len(real_enemies) <= 2):
        return {"active": False}

    total_ehp = sum(int(e.get("hp") or 0) + int(e.get("block") or 0) for e in real_enemies)
    if total_ehp > 40:
        return {"active": False}

    draw_pile = list(player.get("draw_pile") or [])
    discard_pile = list(player.get("discard_pile") or [])
    harvest_in_hand = any(_norm_card_id(c.get("id")) in _HARVEST_CARD_IDS for c in (hand or []))
    harvest_in_draw = any(_norm_card_id(c.get("id")) in _HARVEST_CARD_IDS for c in draw_pile) and len(draw_pile) <= 15
    harvest_in_discard = any(_norm_card_id(c.get("id")) in _HARVEST_CARD_IDS for c in discard_pile) and (len(draw_pile) + len(discard_pile) <= 15)
    goopy_in_hand = any(_card_has_goopy_enchant(c) for c in (hand or []))

    if not (harvest_in_hand or harvest_in_draw or harvest_in_discard or goopy_in_hand):
        return {"active": False}

    # Prevent suicidal stalling vs runaway Ritual/Strength bosses when harvest card isn't ready within ~3 turns
    return {
        "active": True,
        "has_harvest_card": bool(harvest_in_hand or harvest_in_draw or harvest_in_discard),
        "harvest_in_hand": harvest_in_hand,
        "goopy_in_hand": goopy_in_hand,
        "stall_turns": stall_turns,
    }


def should_trigger_potion_stop_loss(
    state: Dict[str, Any],
    predicted_unblocked: Optional[int] = None,
    best_attack_dmg: int = 0,
) -> Dict[str, Any]:
    """
    Tactic 5: Potion Stop-Loss for Campfire Smith Trigger.
    Returns {should_yield, reasons, predicted_unblocked, rest_hp_threshold}.
    """
    player = state.get("player", {}) or {}
    battle = state.get("battle", {}) or {}
    potions = [
        p for p in (player.get("potions") or [])
        if p and p.get("can_use_in_combat", True)
        and "EMPTY" not in str(p.get("id") or "").upper()
        and "POTION_SLOT" not in str(p.get("id") or "").upper()
    ]
    hp = int(player.get("hp") or 0)
    max_hp = max(1, int(player.get("max_hp") or 75))
    char_ctx = str(player.get("character") or run_history.get("character") or "")
    act = int(state.get("act") or (state.get("map") or {}).get("act") or run_history.get("act") or 0)
    if act <= 0:
        floor_num = int(state.get("floor") or run_history.get("floor") or 0)
        act = 3 if floor_num >= 34 else (2 if floor_num >= 18 else 1)
    is_next_boss = bool(state.get("next_node_is_boss") or run_history.get("next_node_is_boss"))
    if is_next_boss:
        rest_ratio = float(get_macro_param("boss_rest_hp_threshold", 0.72, character=char_ctx))
    elif act >= 2:
        rest_ratio = float(get_macro_param("act2_rest_hp_threshold", 0.58, character=char_ctx))
    else:
        rest_ratio = float(get_macro_param("rest_hp_threshold", 0.48, character=char_ctx))
    rest_hp_threshold = max_hp * rest_ratio
    if not potions:
        return {
            "should_yield": False,
            "reasons": [],
            "predicted_unblocked": int(predicted_unblocked or 0),
            "rest_hp_threshold": rest_hp_threshold,
        }

    alive_enemies = [
        e for e in (battle.get("enemies") or []) if int(e.get("hp") or 0) > 0 and not e.get("is_dead")
    ]
    round_num = int(battle.get("round", 1))
    room_type = str(
        state.get("state_type") or state.get("room_type") or battle.get("room_type") or run_history.get("current_room_type") or "monster"
    ).lower()

    if predicted_unblocked is None:
        raw_inc = 0
        for e in alive_enemies:
            et = e.get("threat")
            if et is not None:
                raw_inc += int(et)
            else:
                for intent in (e.get("intents") or []):
                    if not _is_attack_intent(intent):
                        continue
                    lbl = str(intent.get("label") or "").strip()
                    t_dmg, _, _ = _parse_attack_intent_label(lbl)
                    raw_inc += t_dmg
        pred_unblk = max(0, raw_inc - int(player.get("block") or 0))
    else:
        pred_unblk = max(0, int(predicted_unblocked))

    reasons = []
    if room_type in ("elite", "boss") and round_num == 1:
        reasons.append(f"{room_type}_turn_1")

    if pred_unblk >= 8:
        reasons.append(f"unblocked_{pred_unblk}>=8")
    elif pred_unblk > 0 and hp >= rest_hp_threshold and (hp - pred_unblk) < rest_hp_threshold:
        reasons.append("smith_to_rest_degradation")

    max_slots = int(player.get("max_potion_slots") or 3)
    if len(potions) >= max_slots and pred_unblk >= 4:
        reasons.append(f"full_belt_unblocked_{pred_unblk}>=4")

    if best_attack_dmg > 0 or alive_enemies:
        for e in alive_enemies:
            ehp = int(e.get("hp") or 0) + int(e.get("block") or 0)
            ethreat = int(e.get("threat") or 0)
            if ethreat == 0:
                for intent in (e.get("intents") or []):
                    if not _is_attack_intent(intent):
                        continue
                    lbl = str(intent.get("label") or "").strip()
                    t_dmg, _, _ = _parse_attack_intent_label(lbl)
                    ethreat += t_dmg
            is_high_risk = (
                ethreat >= 12
                or room_type in ("elite", "boss")
                or monster_engine.does_enemy_split_on_death(e)
                or monster_engine.does_enemy_respawn_on_death(e)
                or monster_engine.is_thieving_hopper(e)
            )
            gap = ehp - int(best_attack_dmg)
            if is_high_risk and 0 < gap <= 20:
                reasons.append(f"near_lethal_{e.get('name', 'enemy')}_gap_{gap}")
                break

    return {
        "should_yield": bool(reasons),
        "reasons": reasons,
        "predicted_unblocked": pred_unblk,
        "rest_hp_threshold": rest_hp_threshold,
    }


def _init_turn_action_state(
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
    orbs: Any = None,
    orb_empty_slots: int = 0,
    round_num: int = 1,
    is_dps_race: bool = False,
    has_enrage: bool = False,
    acceptable_chip: int = 2,
    begone_skip: bool = False,
    has_fogmog_alive: bool = False,
    session_cache: Any = None,
    state_bucket: Any = None,
    max_cards_to_play: Optional[int] = None,
    _out_details: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Initializes turn-level forward beam search context, enemy baseline snapshots,
    threat matrices, JIT scalars, harvest contexts, and target candidate indices.
    Returns structured context dictionary, or None if no playable cards / alive enemies.
    """
    beam_width = int(get_macro_param("beam_search_width", 24))
    max_depth = int(get_macro_param("beam_search_max_depth", 6))
    has_enrage_active = has_enrage or any(enemy_has_status(e, "ENRAGE") for e in (alive_enemies or []))

    if max_cards_to_play is None:
        max_cards_to_play, _ = get_remaining_card_play_limit(player, hand=hand)
    playable_cards = [c for c in hand if c.get("can_play")]
    # Also include cards marked unplayable purely due to current energy/star deficit when hand contains an instant energy/star/free-hand generator
    has_instant_resource_gen = any(
        _is_unconditional_instant_energy_card(c, str(c.get("description") or "").lower())
        or _estimate_card_instant_star_gain(c) > 0
        or "all cards in your hand are free to play this turn" in str(c.get("description") or "").lower()
        or _norm_card_id(c.get("id")) == "BULLET_TIME"
        for c in playable_cards
    )
    if has_instant_resource_gen:
        playable_ids = {id(c) for c in playable_cards}
        for c in hand:
            if id(c) in playable_ids or c.get("can_play"):
                continue
            ctype_c = str(c.get("type") or "").strip().lower()
            desc_c = str(c.get("description") or "").lower()
            raw_cost_c = str(c.get("cost", "1")).strip().upper()
            if ctype_c in ("status", "curse") or "unplayable" in desc_c or raw_cost_c in ("-1", "-2"):
                continue
            c_cost_c = get_card_energy_cost(c, energy)
            s_cost_c = get_card_star_cost(c)
            if (raw_cost_c != "X" and c_cost_c > energy) or s_cost_c > stars:
                playable_cards.append(c)
                playable_ids.add(id(c))
    else:
        playable_ids = {id(c) for c in playable_cards}
    # Include unplayable/unaffordable Sly cards as discard-only candidates when hand has a discard-hand card,
    # so Beam Search values discarding Untouchable (2E), Reflex (3E), Tactician (3E) for free!
    sly_discard_only_indices = set()
    has_discard_hand_in_playable = any(
        _norm_card_id(c.get("id")) in (
            "SURVIVOR", "DAGGER_THROW", "PREPARED", "ACROBATICS", "CALCULATED_GAMBLE",
        )
        or (
            "discard" in str(c.get("description") or "").lower()
            and "discard pile" not in str(c.get("description") or "").lower()
            and "end of your turn" not in str(c.get("description") or "").lower()
        )
        for c in playable_cards
    )
    if has_discard_hand_in_playable:
        for c in hand:
            if id(c) in playable_ids or c.get("can_play"):
                continue
            ctype_c = str(c.get("type") or "").strip().lower()
            if ctype_c in ("status", "curse"):
                continue
            if _is_sly_card(c):
                sly_discard_only_indices.add(len(playable_cards))
                playable_cards.append(c)
                playable_ids.add(id(c))
    sly_discard_only_froz = frozenset(sly_discard_only_indices)
    free_chain_cnt = sum(
        1 for ci, c in enumerate(playable_cards)
        if ci not in sly_discard_only_froz
        and (
            get_card_energy_cost(c, energy) == 0
            or any(k in (c.get("id") or "").upper() for k in ("TURBO", "BLOODLETTING", "OFFERING", "ADRENALINE", "DOUBLE_ENERGY", "BORROWED_TIME"))
        )
    )
    if free_chain_cnt > 0 and len(playable_cards) > max_depth:
        max_depth = min(9, max_depth + min(3, free_chain_cnt), len(playable_cards))
    if max_cards_to_play is not None:
        max_depth = min(max_depth, max(0, int(max_cards_to_play)))
    if not playable_cards or not alive_enemies:
        if isinstance(_out_details, dict):
            _out_details.clear()
            _out_details.update({
                "best_plan_steps": [],
                "best_score": 0.0,
                "best_unblocked": 0,
                "init_unblk": 0,
                "has_guaranteed_lethal": False,
                "lethal_plan_steps": [],
                "harvest_ctx": {},
            })
        return None

    _has_finisher = any(
        _is_finisher_card(c.get("id", "").upper(), (c.get("description") or "").lower())
        for c in playable_cards
    )

    hp = max(1, int(player.get("hp") or 1))
    max_hp = max(1, int(player.get("max_hp") or 75))
    hp_pct = hp / max_hp
    accel_amt = get_player_status_amount(player, "ACCELERANT")
    has_gambit_player = get_player_status_amount(player, "GAMBIT") > 0
    if has_gambit_player:
        acceptable_chip = 0

    resolved_bucket = state_bucket or compute_combat_state_bucket(player, alive_enemies)
    card_sieves = {}
    card_jit_map = {}
    for _ci, _card in enumerate(playable_cards):
        _sv = sieve_card_text(_card, in_combat=True)
        card_sieves[_ci] = _sv
        card_jit_map[_ci] = _lookup_card_jit_scalars(_card, _sv, session_cache, resolved_bucket)

    harvest_ctx = _check_harvest_lock_context(hand, player, alive_enemies, is_minion_fn=is_minion_fn)
    draw_pile_cards = list(player.get("draw_pile") or [])
    max_draw_star_need = 0
    for dc in draw_pile_cards:
        dc_sc = get_card_star_cost(dc)
        if _is_x_star_card(dc) or "BIG_BANG" in _norm_card_id(dc.get("id")):
            dc_sc = max(dc_sc, 3)
        if dc_sc > max_draw_star_need:
            max_draw_star_need = dc_sc
    max_draw_star_need = min(3, max_draw_star_need)
    has_high_star_in_draw = (max_draw_star_need >= 2)
    unplayable_hand = [c for c in hand if id(c) not in playable_ids]
    init_unplayable_all = len(unplayable_hand)
    init_unplayable_non_atk = sum(1 for c in unplayable_hand if c.get("type") != "Attack")
    draw_pile_def_density = (
        sum(1 for dc in draw_pile_cards if is_block_card(dc)) / len(draw_pile_cards)
        if draw_pile_cards
        else 0.0
    )
    if draw_pile_cards and alive_enemies:
        avg_dp_dmg = sum(
            estimate_card_damage(
                dc, current_energy=max(1, int(energy or 3)), enemy=alive_enemies[0], player=player, alive_enemies=alive_enemies, orbs=orbs, arrows_available=1
            )
            for dc in draw_pile_cards
        ) / len(draw_pile_cards)
        expected_next_turn_draw_dmg = avg_dp_dmg * min(5, len(draw_pile_cards))
    else:
        expected_next_turn_draw_dmg = 0.0

    fog_enemy = next((e for e in alive_enemies if monster_engine.is_living_fog(e)), None)
    can_kill_fog = False
    if fog_enemy:
        can_kill_fog, _, _, _, _ = solve_lethal_knapsack(
            hand, energy, stars, fog_enemy, orbs=orbs,
            alive_enemy_count=len(alive_enemies), alive_enemies=alive_enemies, player=player,
            max_cards_to_play=max_cards_to_play,
        )
    monster_engine.adjust_fog_and_gas_bombs(alive_enemies, can_kill_fog_this_turn=can_kill_fog)
    for e in alive_enemies:
        eid = e.get("entity_id") or e.get("id")
        if e.get("threat") is not None:
            enemy_threats[eid] = max(enemy_threats.get(eid, 0), int(e.get("threat", 0)))
    has_debuff_in_deck = _has_any_debuff_card(player)
    cruelty_pct = get_player_status_amount(player, "CRUELTY")
    init_raw_block = int(player.get("block") or 0)
    init_facing = _get_initial_facing(player)
    init_stretch = get_player_status_amount(player, "STRETCH")
    init_vambrace = _get_vambrace_active(player)
    has_orichalcum = player_has_relic(player, "ORICHALCUM") or player_has_relic(player, "FAKE_ORICHALCUM")
    init_orichalcum_active = (init_raw_block == 0 and has_orichalcum)
    init_enemies = []
    for e in alive_enemies:
        eid = e.get("entity_id") or e.get("id")
        ehp = int(e.get("hp") or 0)
        eblk = int(e.get("block") or 0)
        eot_dmg = compute_passive_eot_damage(e, player, orbs=orbs, alive_enemies=alive_enemies, round_num=round_num)
        raw_threat = int(enemy_threats.get(eid, 0))
        hits = 1
        base_hit_dmg = raw_threat
        for intent in e.get("intents", []):
            if not _is_attack_intent(intent):
                continue
            label = str(intent.get("label", "")).strip()
            if "x" in label.lower() or "×" in label:
                _, b_val, m_val = _parse_attack_intent_label(label)
                if m_val > 1:
                    base_hit_dmg = b_val
                    hits = m_val
        init_en_prio = float(enemy_priority_fn(e))
        back_side = (
            "left" if enemy_has_status(e, "BACK_ATTACK_LEFT")
            else ("right" if enemy_has_status(e, "BACK_ATTACK_RIGHT") else None)
        )
        init_is_back = bool(
            init_facing in ("left", "right")
            and back_side in ("left", "right")
            and init_facing != back_side
        )
        en_skill_enrage = 0.0
        en_unblk_hit_pen = 0.0
        en_avoid_kill_pen = float(monster_engine.get_enemy_avoid_kill_penalty(e, alive_enemies))
        if session_cache is not None:
            for st_u in monster_engine.find_unknown_enemy_statuses([e]):
                raw_es = session_cache.get_combat_scalar(
                    st_u["cache_key"], st_u["description"] or st_u["name"], state_bucket=resolved_bucket
                )
                if raw_es is None:
                    raw_es = session_cache.get_combat_scalar(
                        st_u["cache_key"], st_u["status_id"], state_bucket=resolved_bucket
                    )
                es_clean = _sanitize_jit_enemy_scalars(raw_es)
                if es_clean:
                    init_en_prio += es_clean["target_priority_delta"]
                    en_skill_enrage += es_clean["per_skill_enrage_dmg"]
                    en_unblk_hit_pen += es_clean["per_unblocked_hit_penalty"]
                    en_avoid_kill_pen = max(en_avoid_kill_pen, es_clean["avoid_kill_until_clear"])
        forecast = monster_engine.summarize_enemy_next_turn_forecast(e)
        init_enemies.append({
            "id": eid,
            "name": e.get("name", "Enemy"),
            "raw_ref": e,
            "hp": ehp,
            "init_hp": ehp,
            "block": eblk,
            "init_block": eblk,
            "eot_dmg": eot_dmg,
            "vuln": get_enemy_status_amount(e, "VULNERABLE"),
            "weak": get_enemy_status_amount(e, "WEAK"),
            "init_weak": get_enemy_status_amount(e, "WEAK"),
            "debilitate": get_enemy_status_amount(e, "DEBILITATE"),
            "artifact": get_enemy_status_amount(e, "ARTIFACT"),
            "poison": get_enemy_status_amount(e, "POISON"),
            "doom": get_enemy_status_amount(e, "DOOM"),
            "demise": get_enemy_status_amount(e, "DEMISE"),
            "thorns": get_enemy_thorns(e),
            "curl_up": get_enemy_status_amount(e, "CURL_UP") + get_enemy_status_amount(e, "SKITTISH"),
            "personal_hive": get_enemy_status_amount(e, "PERSONAL_HIVE"),
            "vital_spark": get_enemy_status_amount(e, "VITAL_SPARK"),
            "sandpit": get_enemy_status_amount(e, "SANDPIT"),
            "paper_cuts": get_enemy_status_amount(e, "PAPER_CUTS"),
            "withering_presence": get_enemy_status_amount(e, "WITHERING_PRESENCE"),
            "threat": raw_threat,
            "extra_threat": 0.0,
            "hits": hits,
            "base_hit": base_hit_dmg,
            "next_exp_dmg": float(forecast["expected_damage"]) if forecast else 0.0,
            "next_max_dmg": int(forecast["max_damage"]) if forecast else 0,
            "next_atk_prob": float(forecast["attack_prob"]) if forecast else -1.0,
            "prio": init_en_prio,
            "is_minion": bool(is_minion_fn(e)),
            "is_eye": ("eye_with_teeth" in str(eid or "").lower()) and has_fogmog_alive,
            "is_dying": is_enemy_dying_or_untargetable(e),
            "slumber": get_enemy_status_amount(e, "SLUMBER"),
            "asleep": (
                0
                if (monster_engine.is_slumbering_beetle(e) or _is_bygone_effigy(e))
                else (
                    monster_engine.get_enemy_asleep_amount(e)
                    or (
                        2
                        if any("sleep" in str(it.get("type", "")).lower() for it in (e.get("intents") or []))
                        else 0
                    )
                )
            ),
            # Track per-enemy Impaled FIFO hit countdown when available; default conservatively to 3.
            "impaled": _get_initial_impaled_countdown(e),
            "dislike_you": get_enemy_status_amount(e, "DISLIKE_YOU"),
            "sic_em": get_enemy_status_amount(e, "SIC_EM"),
            "hp_hits_taken": 0,
            "strangle": 0,
            "skill_enrage_dmg": en_skill_enrage,
            "unblocked_hit_pen": en_unblk_hit_pen,
            "avoid_kill_pen": en_avoid_kill_pen,
            "hard_to_kill_cap": get_enemy_status_amount(e, "HARD_TO_KILL"),
            "has_hardened_shell": enemy_has_status(e, "HARDENED_SHELL"),
            "hardened_shell_rem": get_enemy_status_amount(e, "HARDENED_SHELL"),
            "flutter": get_enemy_status_amount(e, "FLUTTER"),
            "shriek_threshold": get_enemy_status_amount(e, "SHRIEK"),
            "plow_threshold": get_enemy_status_amount(e, "PLOW"),
            "init_strength": get_enemy_status_amount(e, "STRENGTH"),
            "plow_triggered": False,
            "ravenous": get_enemy_status_amount(e, "RAVENOUS"),
            "intangible": get_enemy_status_amount(e, "INTANGIBLE"),
            "slippery": get_enemy_status_amount(e, "SLIPPERY"),
            "has_slow": enemy_has_status_present(e, "SLOW"),
            "slow": get_enemy_slow_stacks(e, player=player),
            "stunned": enemy_has_status(e, "STUN"),
            "burrowed": enemy_has_status(e, "BURROWED"),
            "crab_rage": enemy_has_status(e, "CRAB_RAGE"),
            "enrage": get_enemy_status_amount(e, "ENRAGE"),
            "str_up": 0,
            "back_side": back_side,
            "init_is_back": init_is_back,
        })

    playable_blk_cap = _estimate_hand_playable_block_cap(playable_cards, energy, player=player, alive_enemies=alive_enemies)
    _init_hand_blk_eot, _ = _compute_hand_and_player_eot_damage(hand, player, alive_enemies=alive_enemies)
    init_raw_threat_sum = sum(en["threat"] for en in init_enemies) + max(int(hand_status_dmg or 0), _init_hand_blk_eot)
    can_zero_dmg_stall = (effective_block + playable_blk_cap >= init_raw_threat_sum)

    # Candidate target indices: top 2 priority enemies + highest attacker + lowest EHP killable enemy
    sorted_by_prio = sorted(range(len(init_enemies)), key=lambda i: init_enemies[i]["prio"], reverse=True)
    cand_target_indices = []
    for idx in sorted_by_prio[:2]:
        if init_enemies[idx]["prio"] > -400 or len(init_enemies) == 1:
            cand_target_indices.append(idx)
    if not cand_target_indices:
        cand_target_indices = [0]
    max_atk_idx = max(range(len(init_enemies)), key=lambda i: init_enemies[i]["threat"])
    if max_atk_idx not in cand_target_indices and init_enemies[max_atk_idx]["threat"] > 0:
        cand_target_indices.append(max_atk_idx)
    min_hp_idx = min(range(len(init_enemies)), key=lambda i: init_enemies[i]["hp"] + init_enemies[i]["block"])
    if min_hp_idx not in cand_target_indices and not init_enemies[min_hp_idx]["is_eye"]:
        cand_target_indices.append(min_hp_idx)
    for _b_idx, _b_en in enumerate(init_enemies):
        if _b_en.get("back_side") is not None and _b_idx not in cand_target_indices:
            cand_target_indices.append(_b_idx)
        if _b_en.get("burrowed") and _b_idx not in cand_target_indices:
            cand_target_indices.append(_b_idx)
        if (not _b_en["is_minion"]) and _b_en["prio"] > -400 and _b_idx not in cand_target_indices:
            cand_target_indices.append(_b_idx)


    return {
        "beam_width": beam_width,
        "max_depth": max_depth,
        "has_enrage_active": has_enrage_active,
        "playable_cards": playable_cards,
        "sly_discard_only_indices": sly_discard_only_froz,
        "init_enemies": init_enemies,
        "cand_target_indices": cand_target_indices,
        "can_zero_dmg_stall": can_zero_dmg_stall,
        "hp": hp,
        "max_hp": max_hp,
        "hp_pct": hp_pct,
        "accel_amt": accel_amt,
        "acceptable_chip": acceptable_chip,
        "card_sieves": card_sieves,
        "card_jit_map": card_jit_map,
        "harvest_ctx": harvest_ctx,
        "draw_pile_cards": draw_pile_cards,
        "has_high_star_in_draw": has_high_star_in_draw,
        "max_draw_star_need": max_draw_star_need,
        "draw_pile_def_density": draw_pile_def_density,
        "expected_next_turn_draw_dmg": expected_next_turn_draw_dmg,
        "init_raw_block": init_raw_block,
        "init_facing": init_facing,
        "init_stretch": init_stretch,
        "init_vambrace": init_vambrace,
        "init_orichalcum_active": init_orichalcum_active,
        "init_raw_threat_sum": init_raw_threat_sum,
        "cruelty_pct": cruelty_pct,
        "has_debuff_in_deck": has_debuff_in_deck,
        "player": player,
        "hand": hand,
        "energy": energy,
        "stars": stars,
        "orbs": orbs,
        "round_num": round_num,
        "is_dps_race": is_dps_race,
        "begone_skip": begone_skip,
        "has_fogmog_alive": has_fogmog_alive,
        "session_cache": session_cache,
        "resolved_bucket": resolved_bucket,
        "init_unplayable_all": init_unplayable_all,
        "init_unplayable_non_atk": init_unplayable_non_atk,
        "_has_finisher": _has_finisher,
        "max_cards_to_play": max_cards_to_play,
        "has_krane": player_has_relic(player, "PAPER_KRANE"),
        "relic_hooks_on": os.environ.get("STS2_RELIC_HOOKS_V1", "1") != "0",
        "p0_mechanics_on": os.environ.get("STS2_P0_MECHANICS_V1", "1") != "0",
        "has_hand_drill": player_has_relic(player, "HAND_DRILL"),
        "has_screaming_flagon": player_has_relic(player, "SCREAMING_FLAGON"),
        "has_eidolon_in_hand": any(_norm_card_id(c.get("id")) == "EIDOLON" for c in hand),
        "has_stack_in_hand": any(_norm_card_id(c.get("id")) == "STACK" for c in hand),
        "has_ethereal_scaler_in_hand": any(_norm_card_id(c.get("id")) in ("PULL_FROM_BELOW", "BANSHEES_CRY", "EIDOLON") for c in hand),
        "has_soul_storm_in_hand": any(_norm_card_id(c.get("id")) == "SOUL_STORM" for c in hand),
        "init_hand_skills_cnt": sum(1 for hc in hand if isinstance(hc, dict) and str(hc.get("type") or "") == "Skill"),
        "unplayable_hand_skills_cnt": sum(1 for hc in hand if isinstance(hc, dict) and (not hc.get("can_play")) and str(hc.get("type") or "") == "Skill"),
        "init_exhaust_pile_cnt": len(player.get("exhaust_pile") or ()) if isinstance(player, dict) else 0,
        "init_exhausted_this_turn": max(0, int(player.get("exhausted_this_turn") or 0)) if isinstance(player, dict) else 0,
        "has_parrying_shield": player_has_relic(player, "PARRYING_SHIELD"),
        "has_gremlin_horn": player_has_relic(player, "GREMLIN_HORN"),
        "has_permafrost": player_has_relic(player, "PERMAFROST"),
        "has_tuning_fork": player_has_relic(player, "TUNING_FORK"),
        "has_iron_club": player_has_relic(player, "IRON_CLUB"),
        "has_galactic_dust": player_has_relic(player, "GALACTIC_DUST"),
        "has_daughter_of_the_wind": player_has_relic(player, "DAUGHTER_OF_THE_WIND"),
        "has_helical_dart": player_has_relic(player, "HELICAL_DART"),
        "has_lost_wisp": player_has_relic(player, "LOST_WISP"),
        "has_game_piece": player_has_relic(player, "GAME_PIECE"),
        "has_mummified_hand": player_has_relic(player, "MUMMIFIED_HAND"),
        "has_tingsha": player_has_relic(player, "TINGSHA"),
        "has_tough_bandages": player_has_relic(player, "TOUGH_BANDAGES"),
        "has_split_or_respawn": any(
            monster_engine.does_enemy_split_on_death(en.get("raw_ref") or {})
            or monster_engine.does_enemy_respawn_on_death(en.get("raw_ref") or {})
            for en in ([x for x in init_enemies if not x["is_minion"]] or init_enemies)
        ),
        "has_vital_spark_or_tainted": (
            any(en.get("vital_spark", 0) > 0 for en in init_enemies)
            or get_player_status_amount(player, "TAINTED") > 0
        ),
        "has_sandpit_enemy": any(en.get("sandpit", 0) > 0 for en in init_enemies),
        "has_withering_presence": any(en.get("withering_presence", 0) > 0 for en in init_enemies),
        "enrage_scaling_opt_in": os.environ.get("STS2_BEAM_ENRAGE_SCALING", "0") == "1",
        "withering_presence_opt_in": os.environ.get("STS2_BEAM_WITHERING_PRESENCE", "0") == "1",
        "vital_spark_penalty_opt_in": os.environ.get("STS2_BEAM_VITAL_SPARK_PENALTY", "0") == "1",
        "has_shiv_gen_in_hand": any(_get_shiv_generator_spec(c) is not None for c in hand),
        "has_knife_trap_in_hand": any(_norm_card_id(c.get("id")) == "KNIFE_TRAP" for c in hand),
        "has_phantom_blades_or_shiv": (
            (get_player_status_amount(player, "PHANTOM_BLADES") > 0)
            or any(
                _norm_card_id(c.get("id")) in ("PHANTOM_BLADES", "SHIV", "KNIFE_TRAP")
                or _get_shiv_generator_spec(c) is not None
                for c in hand
            )
        ),
        "has_precise_cut_in_hand": any(
            _norm_card_id(c.get("id")) == "PRECISE_CUT"
            or "less damage for each other card in your hand" in (c.get("description") or "").lower()
            for c in hand
        ),
    }


init_turn_action_state = _init_turn_action_state

def _evaluate_turn_sim_state(sim: Dict[str, Any], ctx: Dict[str, Any]) -> Tuple[float, int]:
    """
    Evaluates and scores a simulated turn state node during beam search.
    Computes incoming damage, unblocked damage, lethal rewards, minion penalties,
    status/debuff damage, and tactical heuristics (Gambit, Harvest lock, cross-turn resources).
    Returns (total_score, unblocked).
    """
    player = ctx["player"]
    hp = ctx["hp"]
    hp_pct = ctx["hp_pct"]
    accel_amt = ctx["accel_amt"]
    acceptable_chip = ctx["acceptable_chip"]
    can_zero_dmg_stall = ctx["can_zero_dmg_stall"]
    harvest_ctx = ctx["harvest_ctx"]
    has_high_star_in_draw = ctx["has_high_star_in_draw"]
    max_draw_star_need = int(ctx.get("max_draw_star_need") or (2 if has_high_star_in_draw else 0))
    osty_hp = ctx["osty_hp"]
    draw_pile_cards = ctx["draw_pile_cards"]
    expected_next_turn_draw_dmg = ctx["expected_next_turn_draw_dmg"]
    draw_pile_def_density = ctx["draw_pile_def_density"]
    hand = ctx["hand"]
    track_arrows_bs = ctx.get("track_arrows_bs", False)
    playable_cards = ctx["playable_cards"]
    init_enemies = ctx["init_enemies"]
    is_enemy_dead_pre_attack = ctx["is_enemy_dead_pre_attack_fn"]
    is_enemy_doomed_post_attack = ctx["is_enemy_doomed_post_attack_fn"]
    _sim_pre_attack_hp_loss = ctx["sim_pre_attack_hp_loss_fn"]
    has_krane = ctx.get("has_krane", False)
    weak_mult = 0.60 if has_krane else 0.75
    has_split_or_respawn = ctx.get("has_split_or_respawn", False)

    cur_accel = accel_amt + sim["bonus_accel"]
    total_inc = 0
    enemy_hit_events: List[int] = []
    enemy_atk_events: List[Tuple[Dict[str, Any], int]] = []
    paper_cuts_risk = 0
    kills_pre = 0
    kills_post_doom = 0
    minion_kills = 0
    dmg_score = 0.0
    vuln_setup_bonus = 0.0
    non_minion_kills_count = 0
    non_minion_kill_score = 0.0

    any_enemy_killed_this_turn = any(
        en["hp"] <= 0 and en["init_hp"] > 0
        for en in sim["enemies"]
    )
    for en in sim["enemies"]:
        dead_pre = is_enemy_dead_pre_attack(en, cur_accel, sim_node=sim)
        doomed_post = is_enemy_doomed_post_attack(en, cur_accel, sim_node=sim)
        avoid_pen = en.get("avoid_kill_pen", 0.0)
        other_non_minion_alive = False
        if avoid_pen > 0:
            other_non_minion_alive = any(
                not oe["is_minion"] and oe["id"] != en["id"] and not is_enemy_dead_pre_attack(oe, cur_accel, sim_node=sim)
                for oe in sim["enemies"]
            )
        if en.get("unblocked_hit_pen", 0.0) > 0 and en.get("hp_hits_taken", 0) > 0:
            dmg_score -= en["unblocked_hit_pen"] * en["hp_hits_taken"]
        if (dead_pre or doomed_post) and avoid_pen > 0 and other_non_minion_alive:
            dmg_score -= avoid_pen

        if dead_pre:
            if en["is_minion"]:
                if not en["is_eye"] and not (avoid_pen > 0 and other_non_minion_alive):
                    minion_kills += 1
            else:
                kills_pre += 1
                non_minion_kills_count += 1
                _next_kill_bonus = min(24.0, float(en.get("next_exp_dmg") or 0.0) * 0.8)
                _hp_removed_kill_bonus = min(60.0, max(0.0, float(en.get("init_hp") or 0)) * 1.5)
                _ksc = 175.0 + max(0.0, en["prio"]) * 0.65 + _next_kill_bonus + _hp_removed_kill_bonus
                dmg_score += _ksc
                non_minion_kill_score += _ksc
        else:
            # Ravenous (Corpse Slug): when another enemy dies during the player's turn, it eats it, becomes Stunned (0 dmg), and gains Strength.
            ravenous_amt = int(en.get("ravenous") or 0)
            ravenous_stunned = (any_enemy_killed_this_turn and ravenous_amt > 0)
            _en_wm_ev = _calc_weak_mult(has_krane, int(en.get("debilitate") or 0) > 0)
            en_atk_inc = 0 if ravenous_stunned else _compute_sim_enemy_threat(en, sim, player, _en_wm_ev)
            if ravenous_stunned and not doomed_post:
                dmg_score -= float(ravenous_amt) * 1.5
            total_inc += en_atk_inc
            if en_atk_inc > 0:
                _eh = max(1, int(en.get("hits") or 1))
                _q, _r = divmod(int(en_atk_inc), _eh)
                for _hi in range(_eh):
                    _h_val = _q + (1 if _hi < _r else 0)
                    enemy_hit_events.append(_h_val)
                    enemy_atk_events.append((en, _h_val))
            if en_atk_inc > 0 and en.get("paper_cuts", 0) > 0:
                paper_cuts_risk += int(en["paper_cuts"])
            if not en["is_minion"] and not doomed_post and en.get("enrage", 0) > 0 and en.get("str_up", 0) > 0:
                if ctx.get("enrage_scaling_opt_in"):
                    _en_hits_est = max(2.0, float(en.get("hits") or 1))
                    _turns_rem_est = min(4.0, max(1.0, float(en.get("hp") or 0) / 45.0))
                    dmg_score -= float(en["str_up"]) * (5.0 + 3.0 * _en_hits_est * _turns_rem_est)
                else:
                    dmg_score -= float(en["str_up"]) * 5.0
            if (
                ctx.get("vital_spark_penalty_opt_in")
                and not en["is_minion"]
                and not doomed_post
                and en.get("vital_spark", 0) > 0
                and int(sim.get("tainted_delta", 0)) > 0
            ):
                dmg_score -= float(sim["tainted_delta"]) * 3.5
            if doomed_post:
                if not en["is_minion"]:
                    kills_post_doom += 1
                    non_minion_kills_count += 1
                    _next_kill_bonus_d = min(18.0, float(en.get("next_exp_dmg") or 0.0) * 0.6)
                    _ksc_d = 115.0 + max(0.0, en["prio"]) * 0.45 + _next_kill_bonus_d
                    dmg_score += _ksc_d
                    non_minion_kill_score += _ksc_d
            elif en.get("is_dying"):
                pass
            else:
                pre_loss = _sim_pre_attack_hp_loss(en, cur_accel, sim_node=sim)
                eff_hp_lost = max(0, en["init_hp"] - max(0, en["hp"] - pre_loss))
                blk_broken = max(0, en["init_block"] - en["block"])
                if en.get("plow_triggered"):
                    # Triggering Ceremonial Beast's Plow threshold stuns it AND wipes all accumulated Strength!
                    dmg_score += 55.0 + max(0, int(en.get("init_strength") or 0)) * 14.0
                if not en["is_minion"]:
                    next_dmg_bonus = min(24.0, max(0.0, float(en.get("next_exp_dmg") or 0.0)) * 1.5)
                    prio_mult = 1.0 + max(0.0, min(220.0, en["prio"] + next_dmg_bonus)) / 250.0
                    dmg_score += eff_hp_lost * 2.4 * prio_mult + blk_broken * 1.1 * prio_mult
                    _init_v_en = get_enemy_status_amount(en["raw_ref"], "VULNERABLE")
                    _new_v_en = int(en["vuln"] or 0)
                    if _new_v_en > _init_v_en:
                        _gain_v_now = 10.0 if (_init_v_en == 0 and _new_v_en > 0) else 0.0
                        _init_fut_v = min(4, max(0, _init_v_en - 1))
                        _new_fut_v = min(4, max(0, _new_v_en - 1))
                        _v_hp_scale = min(1.8, max(0.25, int(en["hp"]) / 50.0))
                        vuln_setup_bonus += _gain_v_now + max(0, _new_fut_v - _init_fut_v) * 14.0 * _v_hp_scale
                    # Credit future-turn Poison ticks (t+2..t+4) on living non-minion enemies; t+1 is in pre_loss.
                    if en["hp"] > pre_loss and not enemy_has_status(en["raw_ref"], "INTANGIBLE"):
                        _init_p_en = get_enemy_status_amount(en["raw_ref"], "POISON")
                        _new_p_en = int(en.get("poison") or 0)
                        if _new_p_en > _init_p_en:
                            _rem_after_t1 = max(0, en["hp"] - pre_loss)
                            _p_fut_new = sum(max(0, _new_p_en - _pt) for _pt in (1, 2, 3))
                            _p_fut_old = sum(max(0, _init_p_en - _pt) for _pt in (1, 2, 3))
                            _p_fut_eff = min(_rem_after_t1, max(0, _p_fut_new - _p_fut_old))
                            vuln_setup_bonus += _p_fut_eff * 1.45 * prio_mult
                elif not en["is_eye"]:
                    _eid_l = str(en.get("id") or "").lower()
                    _ename_l = str(en.get("name") or "").lower()
                    _is_kin_follower = ("kin_follower" in _eid_l or "kin follower" in _ename_l)
                    _leader_high_hp = any(
                        (not oe["is_minion"]) and int(oe.get("hp") or 0) > 85
                        for oe in sim["enemies"]
                    )
                    if _is_kin_follower and _leader_high_hp and avoid_pen <= 0:
                        # Kin Followers scale +3 Strength every cycle and are NOT resummoned by Kin Priest (199 HP).
                        # Prioritize focusing them down with direct attacks (while still letting non-lethal Poison target Priest).
                        direct_hp_lost = max(0, en["init_hp"] - max(0, en["hp"]))
                        dot_hp_lost = max(0, eff_hp_lost - direct_hp_lost)
                        dmg_score += direct_hp_lost * 3.1 + dot_hp_lost * 0.9 + blk_broken * 1.1
                        _init_v_kf = get_enemy_status_amount(en["raw_ref"], "VULNERABLE")
                        _new_v_kf = int(en["vuln"] or 0)
                        if _new_v_kf > _init_v_kf:
                            _gain_vk_now = 12.0 if (_init_v_kf == 0 and _new_v_kf > 0) else 0.0
                            _init_fut_vk = min(4, max(0, _init_v_kf - 1))
                            _new_fut_vk = min(4, max(0, _new_v_kf - 1))
                            _vk_hp_scale = min(1.8, max(0.25, int(en["hp"]) / 30.0))
                            vuln_setup_bonus += _gain_vk_now + max(0, _new_fut_vk - _init_fut_vk) * 14.0 * _vk_hp_scale
                    else:
                        _raw_en_m = en.get("raw_ref") or {}
                        _other_leader_alive_m = any(
                            not oe["is_minion"] and oe["id"] != en["id"] and not is_enemy_dead_pre_attack(oe, cur_accel, sim_node=sim)
                            for oe in sim["enemies"]
                        )
                        if _is_illusion_reviving_enemy(_raw_en_m) and _other_leader_alive_m:
                            minion_dmg_w = 0.20
                        elif avoid_pen > 0 and other_non_minion_alive:
                            minion_dmg_w = 0.25
                        else:
                            minion_dmg_w = 0.9
                        dmg_score += eff_hp_lost * minion_dmg_w
    # End-of-turn status cards damage / HP loss
    non_minions = [en for en in sim["enemies"] if not en["is_minion"]]
    target_group = non_minions if non_minions else [en for en in sim["enemies"] if not en["is_eye"]]
    combat_killed_by_player_now = (not has_split_or_respawn) and bool(target_group) and all(
        en["hp"] <= 0
        for en in target_group
    )
    if combat_killed_by_player_now:
        # When all non-minion leaders die during the player's turn, MINION_POWER allies abandon combat before acting.
        total_inc = 0
        paper_cuts_risk = 0

    all_enemies_dead = (not has_split_or_respawn) and bool(target_group) and all(
        is_enemy_dead_pre_attack(en, cur_accel, sim_node=sim) or (is_enemy_doomed_post_attack(en, cur_accel, sim_node=sim) and total_inc <= (sim["block"] + compute_sim_eot_auto_block(sim, player)))
        for en in target_group
    )
    if (
        ctx.get("withering_presence_opt_in")
        and not all_enemies_dead
        and float(sim.get("wither_penalty") or 0.0) > 0.0
        and any(
            int(en.get("withering_presence") or 0) > 0
            and not is_enemy_dead_pre_attack(en, cur_accel, sim_node=sim)
            for en in sim["enemies"]
        )
    ):
        dmg_score -= float(sim["wither_penalty"])

    # Split timing adjustment (Gremlin Merc)
    for en in sim["enemies"]:
        if monster_engine.does_enemy_split_on_death(en.get("raw_ref") or {}):
            if en["hp"] <= 0 and en["init_hp"] > 0:
                has_unplayed_zero_atk = any(
                    (playable_cards[c_idx2].get("cost", 1) == 0 or get_card_energy_cost(playable_cards[c_idx2], sim["energy"]) == 0)
                    and playable_cards[c_idx2].get("type") == "Attack"
                    for c_idx2 in sim["remaining"]
                )
                dmg_score += monster_engine.get_split_kill_reward(
                    sim["energy"], hp_pct, has_unplayed_zero_cost=has_unplayed_zero_atk
                )

    # Slumbering Beetle penalty
    for en in sim["enemies"]:
        if monster_engine.is_slumbering_beetle(en.get("raw_ref") or {}) and en.get("slumber", 0) > 0:
            init_slumber = en.get("slumber", 0)
            hp_hits_taken = en.get("hp_hits_taken", 0)
            beetle_damaged_hp = (en["hp"] < en["init_hp"])
            # 回合末自然减 1 层，每次受未格挡 HP 伤害额外减 1 层；仅当 init_slumber >= 2 且因为挨打导致本回合末层数提前 <= 0 时，才算“被玩家提前打醒”！
            slumber_woke_up_early = (init_slumber >= 2 and hp_hits_taken > 0 and (init_slumber - hp_hits_taken - 1) <= 0)
            other_enemies_alive = any(
                not e.get("is_dead") and e["hp"] > 0 and not (monster_engine.is_slumbering_beetle(e.get("raw_ref") or {}) and e.get("slumber", 0) > 0)
                for e in sim["enemies"]
            )
            beetle_penalty = monster_engine.evaluate_slumbering_beetle_penalty(
                beetle_damaged_hp=beetle_damaged_hp,
                slumber_woke_up=slumber_woke_up_early,
                other_enemies_alive=other_enemies_alive,
                beetle_hp=en["hp"],
                beetle_max_hp=en["init_hp"],
            )
            dmg_score += beetle_penalty
        elif en.get("asleep", 0) > 0:
            init_asleep = en.get("asleep", 0)
            asleep_damaged_hp = (en["hp"] < en["init_hp"])
            other_enemies_alive = any(
                not e.get("is_dead") and e["hp"] > 0 and e["id"] != en["id"] and not monster_engine.is_enemy_asleep_state(e.get("raw_ref") or {})
                for e in sim["enemies"]
            )
            asleep_max_hp = max(en["init_hp"], int((en.get("raw_ref") or {}).get("max_hp") or en["init_hp"]))
            dmg_score += monster_engine.evaluate_asleep_wake_penalty(
                damaged_hp=asleep_damaged_hp,
                init_asleep=init_asleep,
                other_enemies_alive=other_enemies_alive,
                enemy_hp=en["hp"],
                enemy_max_hp=asleep_max_hp,
            )
    eot_status_dmg = 0
    eot_hp_loss = 0
    if not combat_killed_by_player_now:
        for st in sim.get("bad_statuses", ()):
            st_base, st_val = _parse_bad_status_token(st)
            if st_base == "BECKON":
                eot_hp_loss += 6
            elif st_base == "BAD_LUCK":
                eot_hp_loss += 13
            elif st_base == "REGRET":
                eot_hp_loss += len(sim["remaining"]) + len(sim.get("bad_statuses", ()))
            elif st_base == "TOXIC":
                eot_status_dmg += 5
            elif st_base == "DISINTEGRATION":
                eot_status_dmg += 6
            elif st_base in ["BURN", "DECAY"]:
                eot_status_dmg += st_val if st_val >= 0 else 2
            elif st_base in ["INFECTION", "WITHER"]:
                eot_status_dmg += st_val if st_val >= 0 else 3
        debuff_eot_dmg, debuff_hp_loss = _compute_player_debuff_eot_damage(
            player,
            init_enemies=init_enemies,
            sim_enemies=sim["enemies"],
            # Player EOT debuffs (Constrict / Magic Bomb) trigger BEFORE enemy Poison ticks!
            # Only clear them if the source enemy is actually dead during the player's turn.
            is_dead_pre_fn=lambda hen: int(hen.get("hp") or 0) <= 0,
        )
        eot_status_dmg += debuff_eot_dmg
        eot_hp_loss += debuff_hp_loss

    enemy_inc = total_inc
    _p0_eval_on = bool(ctx.get("p0_mechanics_on", True))
    _player_intangible_now = _p0_eval_on and (
        (get_player_status_amount(player, "INTANGIBLE") + int(sim.get("intangible_delta", 0))) > 0
    )
    if _player_intangible_now and not combat_killed_by_player_now:
        enemy_hit_events = [min(1, _hd) for _hd in enemy_hit_events]
        enemy_inc = sum(enemy_hit_events)
        if eot_status_dmg > 0:
            eot_status_dmg = 1
        if eot_hp_loss > 0:
            eot_hp_loss = 1
    total_inc = enemy_inc + eot_status_dmg

    # Incoming damage is absorbed first by Osty (meat shield), then by player block
    osty_pool = sim["osty_hp"] if sim.get("osty_alive") else 0
    inc_after_osty = max(0, total_inc - osty_pool)
    eot_auto_blk = compute_sim_eot_auto_block(sim, player)
    total_blk = sim["block"] + eot_auto_blk
    sim["_post_hit_osty_hp"] = max(0, osty_pool - total_inc)
    sim["_post_hit_block"] = max(0, total_blk - inc_after_osty)
    enemy_unblk_raw = max(0, max(0, enemy_inc - osty_pool) - total_blk)
    combat_unblk = max(0, inc_after_osty - total_blk) + int(sim.get("self_dmg_unblk", 0))
    init_buf_total = get_player_status_amount(player, "BUFFER") + int(sim.get("buffer_delta", 0))
    rem_buf = max(0, int(init_buf_total))
    eff_eot_hp_loss = eot_hp_loss
    _rh_eval_on = bool(ctx.get("relic_hooks_on", True))
    if rem_buf > 0 and not all_enemies_dead:
        _rem_blk_b = total_blk
        _rem_osty_b = osty_pool
        _buf_combat = 0
        if eot_status_dmg > 0:
            _abs_eot = min(_rem_blk_b, eot_status_dmg)
            _rem_blk_b -= _abs_eot
            _u_eot = eot_status_dmg - _abs_eot
            if _u_eot > 0:
                if rem_buf > 0:
                    rem_buf -= 1
                else:
                    _buf_combat += _u_eot
        if eff_eot_hp_loss > 0 and rem_buf > 0:
            rem_buf -= 1
            eff_eot_hp_loss = 0
        for _hd in enemy_hit_events:
            if _hd <= 0:
                continue
            _rem_h = _hd
            if _rem_osty_b > 0:
                _abs_o = min(_rem_osty_b, _rem_h)
                _rem_osty_b -= _abs_o
                _rem_h -= _abs_o
            if _rem_h > 0 and _rem_blk_b > 0:
                _abs_b = min(_rem_blk_b, _rem_h)
                _rem_blk_b -= _abs_b
                _rem_h -= _abs_b
            if _rem_h > 0:
                if rem_buf > 0:
                    rem_buf -= 1
                else:
                    _buf_combat += _rem_h
        combat_unblk = _buf_combat + int(sim.get("self_dmg_unblk", 0))
        unblk = combat_unblk + sim["self_hp_loss"] + eff_eot_hp_loss
    else:
        unblk = combat_unblk + sim["self_hp_loss"] + eot_hp_loss

    # Parrying Shield (EOT Block >= 10 -> 6 Unpowered dmg to random enemy)
    if _rh_eval_on and not all_enemies_dead:
        if ctx.get("has_parrying_shield") and total_blk >= 10:
            dmg_score += 14.0
    # Screaming Flagon (sts2.dll IL: BeforeSideTurnEnd empty hand -> 20 unpowered AoE to ALL enemies)
    if _p0_eval_on and not all_enemies_dead and ctx.get("has_screaming_flagon"):
        if len(sim["remaining"]) == 0 and int(sim.get("unplayable_all_cnt", 0)) == 0:
            for _sfe in sim["enemies"]:
                if _sfe["hp"] > 0 and not is_enemy_dead_pre_attack(_sfe, cur_accel, sim_node=sim):
                    _sf_d = 1 if int(_sfe.get("intangible") or 0) > 0 else 20
                    _sf_hp = min(_sfe["hp"], max(0, _sf_d - int(_sfe.get("block") or 0)))
                    _sf_htk = int(_sfe.get("hard_to_kill_cap") or 0)
                    if _sf_htk > 0:
                        _sf_hp = min(_sf_hp, _sf_htk)
                    if _sf_hp > 0:
                        dmg_score += _sf_hp * (2.4 if not _sfe["is_minion"] else 0.9)
                        if (not _sfe["is_minion"]) and _sf_hp >= _sfe["hp"]:
                            dmg_score += 140.0

    # ReflectPower (STS2 v0.115.0 IL): reflects blocked powered-attack damage back to each attacker (Unpowered, blockable).
    if int(sim.get("reflect_turns") or 0) > 0 and not combat_killed_by_player_now and enemy_atk_events and total_blk > 0:
        _r_osty = osty_pool
        _r_blk = total_blk
        _ref_by_en: Dict[int, Tuple[Dict[str, Any], int, int]] = {}
        for _a_en, _hd in enemy_atk_events:
            if _hd <= 0:
                continue
            _abs_o = min(_r_osty, _hd)
            _r_osty -= _abs_o
            _rem_h = _hd - _abs_o
            _abs_b = min(_r_blk, _rem_h)
            _r_blk -= _abs_b
            if _abs_b > 0:
                _ek = id(_a_en)
                _prev = _ref_by_en.get(_ek)
                _ref_by_en[_ek] = (_a_en, (_prev[1] if _prev else 0) + _abs_b, (_prev[2] if _prev else 0) + 1)
        for _a_en, _ref_tot, _ref_hits in _ref_by_en.values():
            _pre_loss = _sim_pre_attack_hp_loss(_a_en, cur_accel, sim_node=sim)
            _rem_hp = max(0, int(_a_en["hp"]) - _pre_loss)
            if _rem_hp <= 0:
                continue
            _eff_ref = max(0, _ref_tot - int(_a_en.get("block") or 0))
            if int(_a_en.get("intangible") or 0) > 0 and _eff_ref > 0:
                _eff_ref = min(_eff_ref, _ref_hits)
            _htk_c = int(_a_en.get("hard_to_kill_cap") or 0)
            if _htk_c > 0 and _eff_ref > 0:
                _eff_ref = min(_eff_ref, _htk_c * _ref_hits)
            if _a_en.get("has_hardened_shell"):
                _eff_ref = min(_eff_ref, max(0, int(_a_en.get("hardened_shell_rem") or 0)))
            _hp_loss = min(_eff_ref, _rem_hp)
            if _hp_loss > 0:
                dmg_score += _hp_loss * 2.2
                if (not _a_en["is_minion"]) and _hp_loss >= _rem_hp:
                    dmg_score += 90.0

    # The Gambit lethal guard: if player has GAMBIT status or sim played THE_GAMBIT, any combat unblocked damage is fatal!
    has_gambit = (
        get_player_status_amount(player, "GAMBIT") > 0
        or sim.get("gambit_played", False)
    )
    if has_gambit and combat_unblk > 0:
        return -100000.0 - combat_unblk * 500.0, unblk

    # Hard anti-suicide guard (HP lethal or Sandpit=1 instant-eat death)
    sandpit_fatal = any(
        en.get("sandpit", 0) > 0
        and (en["sandpit"] + int(sim.get("sandpit_delta", 0))) <= 1
        and not is_enemy_dead_pre_attack(en, cur_accel, sim_node=sim)
        for en in sim["enemies"]
    )
    if sandpit_fatal:
        struggle_tiebreak = min(150.0, max(0.0, (dmg_score + sim["utility_bonus"]) * 0.05)) - len(sim["trace"]) * 0.01
        return -150000.0 - max(unblk, hp) * 200.0 + struggle_tiebreak, max(unblk, hp)

    eff_hp_for_lethal = hp + (int(sim.get("heal_gained", 0)) if _p0_eval_on else 0)
    if unblk >= eff_hp_for_lethal:
        # If immediate self HP loss / unblocked self damage caused an otherwise survivable turn to become fatal, penalize heavily
        immediate_self_loss = sim["self_hp_loss"] + int(sim.get("self_dmg_unblk", 0))
        if immediate_self_loss > 0 and (unblk - immediate_self_loss) < eff_hp_for_lethal:
            return -150000.0 - unblk * 200.0, unblk
        struggle_tiebreak = min(150.0, max(0.0, (dmg_score + sim["utility_bonus"]) * 0.05)) - len(sim["trace"]) * 0.01
        return -100000.0 - unblk * 200.0 + struggle_tiebreak, unblk

    # Tactic 4: Harvest Lock Stalling (Feed / Hand of Greed)
    harvest_adj = 0.0
    if harvest_ctx.get("active") and harvest_ctx.get("has_harvest_card"):
        harvest_kills = int(sim.get("harvest_kills", 0))
        non_harvest_kills = max(0, non_minion_kills_count - harvest_kills)
        if harvest_kills > 0:
            harvest_adj += 350.0 * harvest_kills
        if non_harvest_kills > 0 and (unblk == 0 or can_zero_dmg_stall):
            stolen_kill_bonus = non_minion_kill_score * (non_harvest_kills / max(1, non_minion_kills_count))
            harvest_adj -= (200.0 * non_harvest_kills + stolen_kill_bonus)
        elif unblk == 0 and not all_enemies_dead and non_minion_kills_count == 0:
            harvest_adj += 120.0

    # Tactic 3: Cross-Turn Resource Preservation & 1st-Order Lookahead
    preservation_bonus = 0.0
    if not all_enemies_dead:
        if int(sim.get("buffer_delta", 0)) > 0 and rem_buf > get_player_status_amount(player, "BUFFER"):
            _gained_unused_buf = min(3, rem_buf - get_player_status_amount(player, "BUFFER"))
            preservation_bonus += _gained_unused_buf * 32.0
        if has_high_star_in_draw and sim["stars"] > 0:
            # Cap star preservation to the draw pile's actual star demand (<=3) and bounded weight (8.5/star)
            # so Regent saves stars over tiny 4-dmg chip plays for Big Bang while still spending on real payoffs.
            preservation_bonus += min(int(sim["stars"]), max(2, max_draw_star_need)) * 8.5
        if sim.get("osty_alive") and sim.get("osty_hp", 0) > 0:
            # Credit Osty HP that actually survives incoming damage so leftover Defends protect Osty (and prefer Defend+ over Defend).
            post_hit_osty_hp = max(0, int(sim["osty_hp"]) - max(0, total_inc - (sim["block"] + eot_auto_blk)))
            preservation_bonus += post_hit_osty_hp * 1.2
        if sim.get("osty_sacrificed"):
            osty_lost = max(0, int(osty_hp or 0) - (int(sim.get("osty_hp", 0)) if sim.get("osty_alive") else 0))
            if osty_lost > 0:
                preservation_bonus -= osty_lost * 2.6
            # Sacrifice has Retain and permanently kills Osty for the turn; reserve it for lethal/heavy hits,
            # not routine ~10-dmg chip over core scaling Powers.
            if _p0_eval_on and any(_norm_card_id(p[0]) == "SACRIFICE" for p in (sim.get("played_ids_tuple") or ()) if p and p[0]):
                preservation_bonus -= max(95.0, float(osty_lost) * 6.0)
        focus_tot = get_player_status_amount(player, "FOCUS") + sim["focus"]
        for _o in sim.get("orbs", ()):
            _ok = _orb_kind(_o)
            if _ok == "frost":
                preservation_bonus += max(1.0, (2 + focus_tot) * 1.5)
            elif _ok == "dark":
                _ev_amt = int(_o.get("evoke_val") or _o.get("evoke_amount") or _o.get("amount") or 6)
                if _ev_amt >= 12:
                    preservation_bonus += _ev_amt * 0.65
        if draw_pile_cards:
            rem_non_minion_ehp = sum(
                max(0, en["hp"] + en["block"] - en["poison"] - en["doom"])
                for en in sim["enemies"]
                if not en["is_minion"] and not is_enemy_dead_pre_attack(en, cur_accel, sim_node=sim)
            )
            if rem_non_minion_ehp > 0 and rem_non_minion_ehp <= expected_next_turn_draw_dmg and combat_unblk <= acceptable_chip:
                preservation_bonus += 6.0
            if draw_pile_def_density < 0.25 and combat_unblk > 0:
                preservation_bonus -= combat_unblk * 1.5
        if sim.get("next_turn_energy", 0) > 0:
            preservation_bonus += float(sim["next_turn_energy"]) * 8.5
        if player_has_relic(player, "ICE_CREAM") and sim["energy"] > 0:
            _ic_e = int(sim["energy"])
            preservation_bonus += (
                min(_ic_e, 4) * 8.5
                + min(max(0, _ic_e - 4), 2) * 5.5
                + max(0, _ic_e - 6) * 3.0
            )
        if sim.get("aim_bonus", 0) > 0 and (
            "fool" in str(player.get("character") or "").lower()
            or any(_card_shoots_arrow(c) for c in hand)
        ):
            preservation_bonus += float(sim["aim_bonus"]) * 0.85
        if sim.get("dazed_added", 0) > 0:
            preservation_bonus -= float(sim["dazed_added"]) * 14.0
        if sim.get("stretch", 0) > 0:
            preservation_bonus += float(sim["stretch"]) * 0.9
        if sim.get("bounce_returned", 0) > 0:
            preservation_bonus += float(sim["bounce_returned"]) * 3.5
        if track_arrows_bs and sim.get("arrows") is not None and sim["arrows"] > 0:
            preservation_bonus += float(sim["arrows"]) * 3.0
        if _p0_eval_on:
            # Cross-turn Forge credit ONLY for The Smith (30/40 Forge) when Sovereign Blade was NOT played this turn
            _played_ids_p0 = {_norm_card_id(p[0]) for p in (sim.get("played_ids_tuple") or ()) if p and p[0]}
            if "THE_SMITH" in _played_ids_p0 and "SOVEREIGN_BLADE" not in _played_ids_p0 and int(sim.get("forge_bonus", 0)) > 0:
                _rem_nm_fg = sum(
                    max(0, int(en["hp"]))
                    for en in sim["enemies"]
                    if (not en["is_minion"]) and not is_enemy_dead_pre_attack(en, cur_accel, sim_node=sim)
                )
                if _rem_nm_fg >= 35:
                    preservation_bonus += min(46.0, float(sim["forge_bonus"]) * 1.35)
            # Slumbering Essence: small tie-breaker for leaving cost>=1 enchanted card unplayed to reduce its cost by 1
            for _se_i in sim.get("remaining", ()):
                if _se_i < len(playable_cards):
                    _se_c = playable_cards[_se_i]
                    if "SLUMBERING_ESSENCE" in _extract_card_enchantment(_se_c) and get_card_energy_cost(_se_c, 3) >= 1:
                        preservation_bonus += 2.5

        # Next-turn intent forecast preservation adjustments
        surviving_fc = [
            en for en in sim["enemies"]
            if not en.get("is_dying")
            and not is_enemy_dead_pre_attack(en, cur_accel, sim_node=sim)
            and not is_enemy_doomed_post_attack(en, cur_accel, sim_node=sim)
        ]
        surviving_next_exp = sum(float(en.get("next_exp_dmg") or 0.0) for en in surviving_fc)
        if surviving_fc and any(en.get("next_atk_prob", -1.0) >= 0.0 for en in surviving_fc):
            if surviving_next_exp >= 14.0:
                has_frost_or_osty = (sim.get("osty_alive") and sim.get("osty_hp", 0) > 0) or any(
                    _orb_kind(_o) == "frost" for _o in sim.get("orbs", ())
                )
                if has_frost_or_osty:
                    preservation_bonus += min(12.0, surviving_next_exp * 0.25)
            elif all(en.get("next_atk_prob", -1.0) == 0.0 for en in surviving_fc):
                preservation_bonus += 4.0
        for _se in surviving_fc:
            if (not _se.get("is_minion")) and int(_se.get("weak") or 0) >= 2 and int(_se.get("init_weak") or 0) == 0:
                if float(_se.get("next_exp_dmg") or 0.0) > 0:
                    preservation_bonus += min(12.0, float(_se["next_exp_dmg"]) * 0.35)
                elif _se.get("init_hp", 0) >= 80 or int((_se.get("raw_ref") or {}).get("max_hp") or 0) >= 100:
                    preservation_bonus += 6.0
        for _se in sim["enemies"]:
            if int(_se.get("weak") or 0) > int(_se.get("init_weak") or 0) and int(_se.get("threat") or 0) > 0 and not is_enemy_dead_pre_attack(_se, cur_accel, sim_node=sim):
                preservation_bonus += min(10.0, float(_se["threat"]) * 0.35)

        # Retain your Hand this turn (Expertise / Convergence / Equilibrium / Salvo / Ki Rest)
        if sim.get("retain_hand"):
            _ret_vals: List[float] = []
            _ret_cand_cards: List[Dict[str, Any]] = [
                playable_cards[_ri] for _ri in sim.get("remaining", ()) if _ri < len(playable_cards)
            ]
            if int(sim.get("unplayable_all_cnt", 0)) > 0:
                _allow_unplay_non_atk = int(sim.get("unplayable_non_atk_cnt", 0)) > 0
                for _hc in hand:
                    if _hc.get("can_play"):
                        continue
                    if (not _allow_unplay_non_atk) and str(_hc.get("type") or "") != "Attack":
                        continue
                    _ret_cand_cards.append(_hc)
            has_active_sandpit_ret = any(int(en.get("sandpit") or 0) > 0 for en in surviving_fc)
            for _rc in _ret_cand_cards:
                _rcid_pre = _norm_card_id(_rc.get("id"))
                if _rcid_pre == "FRANTIC_ESCAPE" and has_active_sandpit_ret:
                    _ret_vals.append(25.0)
                    continue
                if _is_status_or_curse_card(_rc) or _card_has_keyword(_rc, "ethereal") or _card_has_keyword(_rc, "retain"):
                    continue
                _rct = str(_rc.get("type") or "")
                _rcid = _norm_card_id(_rc.get("id"))
                _rcost = get_card_energy_cost(_rc, int(player.get("max_energy") or 3))
                if _rct == "Power":
                    _ret_vals.append(9.0 if _rcost >= 1 else 2.0)
                elif not _is_basic_starter_card(_rc):
                    _rdesc = str(_rc.get("description") or "").lower()
                    if _rcost == 0:
                        _ret_vals.append(3.0 if (is_block_card(_rc) and surviving_next_exp >= 10.0) else 1.5)
                    elif _rcost >= 2 or is_block_card(_rc) or "draw" in _rdesc or get_card_star_cost(_rc) >= 2:
                        _ret_vals.append(6.5)
                    else:
                        _ret_vals.append(4.5)
                elif _rcid.startswith("DEFEND"):
                    _ret_vals.append(2.5 if surviving_next_exp >= 10.0 else 1.2)
                else:
                    _ret_vals.append(1.0)
            _wlp_cov = max(0, int(get_player_status_amount(player, "WELL_LAID_PLANS")))
            _ret_vals.sort(reverse=True)
            # In STS2 v0.115.0, Well-Laid Plans retains the entire Hand (no discard at EOT),
            # so extra Retain-Hand effects (Expertise/Convergence/Equilibrium) add 0 marginal value.
            _ret_marginal = [] if _wlp_cov > 0 else _ret_vals[:4]
            _ret_bonus = min(24.0, sum(_ret_marginal))
            # Penalize trapping non-Ethereal EOT hand hazards (Burn/Wither/Regret/Decay/Beckon/etc.) into next turn
            _ret_haz_cnt = len(sim.get("bad_statuses") or ())
            if _ret_haz_cnt > 0:
                _ret_bonus -= 7.0 * _ret_haz_cnt
            preservation_bonus += _ret_bonus
        # Under Well-Laid Plans / Runic Pyramid, ending turn with >5 non-Ethereal cards burns next-turn draws (10-card cap).
        if (
            int(get_player_status_amount(player, "WELL_LAID_PLANS")) > 0
            or player_has_relic(player, "RUNIC_PYRAMID")
        ):
            _eot_rem_cnt = sum(
                1 for _ri in (sim.get("remaining") or ())
                if _ri < len(playable_cards) and not _card_has_keyword(playable_cards[_ri], "ethereal")
            )
            _unplay_eth_cnt = sum(
                1 for _hc in hand if (not _hc.get("can_play")) and _card_has_keyword(_hc, "ethereal")
            )
            _eot_unplay_cnt = max(0, int(sim.get("unplayable_all_cnt", 0)) - _unplay_eth_cnt)
            _eot_hand_sz = min(10, _eot_rem_cnt + _eot_unplay_cnt)
            if _eot_hand_sz > 5:
                preservation_bonus -= 3.5 * min(5, _eot_hand_sz - 5)
    else:
        surviving_next_exp = 0.0
    # Non-linear HP loss penalty (card self-HP loss is intentional resource conversion and weighted softer when safe)
    danger_mult = 26.0 if (hp - unblk <= 18 or hp_pct <= 0.38) else (18.0 if hp_pct <= 0.60 else 13.5)
    eot_loss_pen = eot_hp_loss * danger_mult
    if combat_unblk <= acceptable_chip:
        hp_penalty = combat_unblk * 3.2 + sim["self_hp_loss"] * (8.5 if hp_pct <= 0.45 else 4.0) + eot_loss_pen
    else:
        excess = combat_unblk - acceptable_chip
        hp_penalty = acceptable_chip * 3.2 + excess * danger_mult + sim["self_hp_loss"] * (14.0 if hp_pct <= 0.45 else 6.5) + eot_loss_pen
    if not all_enemies_dead and paper_cuts_risk > 0 and enemy_unblk_raw > 0:
        hp_penalty += paper_cuts_risk * 45.0
    if not all_enemies_dead and unblk > 0 and surviving_next_exp > 0 and (hp - unblk) <= surviving_next_exp:
        hp_penalty += (min(float(hp), surviving_next_exp + 1.0) - float(hp - unblk)) * 22.0
    effective_minion_kills = 0 if all_enemies_dead else minion_kills
    minion_kill_bonus = 0.0
    kin_follower_kill_bonus = 0.0
    if not all_enemies_dead and any(not e["is_minion"] and e["hp"] > 0 for e in sim["enemies"]):
        # Avoid inflating minion kill rewards when a non-minion leader is still alive and minions flee/revive.
        # - ILLUSION_POWER minions revive at full HP next turn -> 0 extra kill bonus (turn damage saved is in hp_penalty).
        # - Fleeing MINION_POWER allies (e.g. Hatchling) -> threat-scaled bonus instead of flat +65.
        # - Exception: Kin Followers (non-resummoned, +3 Str scaling minions of 199-HP Kin Priest) and Gas Bomb stay high-value!
        _leader_high_hp_k = any((not e["is_minion"]) and int(e.get("hp") or 0) > 85 for e in sim["enemies"])
        effective_minion_kills = 0
        for en in sim["enemies"]:
            if not (
                en["is_minion"]
                and not en["is_eye"]
                and en.get("avoid_kill_pen", 0.0) <= 0
                and is_enemy_dead_pre_attack(en, cur_accel, sim_node=sim)
            ):
                continue
            _raw_en_k = en.get("raw_ref") or {}
            _is_kf = (
                "kin_follower" in str(en.get("id") or "").lower()
                or "kin follower" in str(en.get("name") or "").lower()
            )
            if _is_kf and _leader_high_hp_k:
                effective_minion_kills += 1
                minion_kill_bonus += 65.0
                kin_follower_kill_bonus += 100.0
            elif _is_illusion_reviving_enemy(_raw_en_k):
                continue
            elif _is_high_value_minion_override(_raw_en_k) or not _is_reviving_or_fleeing_minion(_raw_en_k):
                effective_minion_kills += 1
                minion_kill_bonus += 65.0
            else:
                _en_thr_k = max(0, int(en.get("threat") or 0))
                if _en_thr_k > 0:
                    effective_minion_kills += 1
                    minion_kill_bonus += min(45.0, float(_en_thr_k) * 3.0)
    else:
        minion_kill_bonus = effective_minion_kills * 65.0

    # IMBALANCED_POWER (e.g. Bowlbug Rock): fully blocking its attack with Block stuns it next turn.
    imbalanced_stun_bonus = 0.0
    if not all_enemies_dead and not combat_killed_by_player_now and enemy_atk_events and total_blk >= total_inc:
        _imb_seen = set()
        for _a_en, _a_dmg in enemy_atk_events:
            if _a_dmg <= 0 or id(_a_en) in _imb_seen:
                continue
            _imb_seen.add(id(_a_en))
            if get_enemy_status_amount(_a_en.get("raw_ref") or {}, "IMBALANCED") > 0:
                _imb_thr = sum(hd for ae, hd in enemy_atk_events if id(ae) == id(_a_en))
                # Full-turn stun prevents an entire incoming attack next turn (comparable to Plow stun valuation).
                imbalanced_stun_bonus += min(45.0, max(28.0, float(_imb_thr) * 2.5))

    total_score = (
        dmg_score
        + minion_kill_bonus
        + kin_follower_kill_bonus
        + imbalanced_stun_bonus
        + vuln_setup_bonus
        + harvest_adj
        + preservation_bonus
        + sim["utility_bonus"]
        - hp_penalty
        + sim["energy"] * 0.15  # Tie-breaker: prefer spending less energy for identical outcome
        - len(sim["trace"]) * 0.05  # Tie-breaker: avoid pointless 0-effect card spam
    )
    return total_score, unblk



evaluate_turn_sim_state = _evaluate_turn_sim_state

def _decide_combat_potions(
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
    can_attack: bool,
    is_lethal_primary: bool,
    yield_for_agent: bool,
    allow_proactive_potions: bool,
    session_cache: Any,
    api_post_fn: Any,
    enemy_priority_fn: Any,
    is_minion_fn: Any,
    enemy_threats: Dict[Any, int],
    enemy_will_die_before_attack_fn: Any,
    potions: Optional[List[Dict[str, Any]]] = None,
    state_bucket: Optional[str] = None,
    orbs: Any = None,
    orb_empty_slots: int = 0,
    acceptable_chip: int = 2,
    _should_sleep: bool = True,
    enemy_already_doomed_post_attack_fn: Any = None,
    beam_details: Optional[Dict[str, Any]] = None,
) -> Optional[Any]:
    """
    Decides and executes combat potion actions:
    - Injected / cached potion decisions (from user / agent / session cache)
    - Tactic 5 stop-loss yield checks for external agent intervention
    - Potion-assisted lethal solver and proactive combat potions
    Returns True if a potion was used, a yield dict if stop-loss triggered,
    or None if combat should continue to card play.
    """
    hp = max(1, int(player.get("hp") or 1))
    max_hp = max(1, int(player.get("max_hp") or 75))
    hp_pct = hp / max_hp
    block = int(player.get("block") or 0)
    stype = str(state.get("screen_type") or state.get("state_type") or "").lower()
    if potions is None:
        potions = player.get("potions", [])
    if state_bucket is None:
        state_bucket = compute_combat_state_bucket(player, alive_enemies)

    # === POTIONS (Includes Tactic 5 Stop-Loss Yield + Potion-Assisted Lethal Solver + Proactive Combat Potions) ===
    already_lethal_all = (can_attack and is_lethal_primary and all(is_minion_fn(e) or enemy_will_die_before_attack_fn(e) or e.get("entity_id") == target_id for e in alive_enemies))
    _pot_bucket_key = f"{round_num}::{state_bucket}"
    _pot_decision = state.get("injected_potion_decision") or state.get("potion_decision")
    _pot_from_cache = False
    if _pot_decision is None and session_cache is not None:
        for _pk in (_pot_bucket_key, str(round_num), "active"):
            _cand = session_cache.get_combat_decision("potion", _pk)
            if _cand is not None:
                _pot_decision = _cand
                _pot_from_cache = _pk
                break

    _potion_held_this_bucket = False
    if _pot_decision is not None:
        if isinstance(_pot_decision, str):
            _pd_norm = _pot_decision.strip().lower()
            _pd_dict = {"decision": _pd_norm}
        elif isinstance(_pot_decision, dict):
            _pd_dict = _pot_decision
            _pd_norm = str(_pd_dict.get("decision") or _pd_dict.get("action") or "").strip().lower()
        else:
            _pd_dict = {}
            _pd_norm = ""

        if _pd_norm in ("use", "use_potion") and _pd_dict.get("slot") is not None:
            _use_payload = {"action": "use_potion", "slot": _pd_dict["slot"]}
            _use_target = _pd_dict.get("target") if _pd_dict.get("target") is not None else _pd_dict.get("target_id")
            _chosen_pot = next((p for p in potions if p and p.get("slot") == _pd_dict["slot"]), None)
            _pot_ttype = str((_chosen_pot or {}).get("target_type") or "").strip().lower()
            if isinstance(_use_target, str) and _use_target.strip().lower() in ("anyplayer", "self", "player", "none", "") and _pot_ttype != "anyenemy":
                _use_target = None
            if _use_target is None and _chosen_pot and _chosen_pot.get("target_type") == "AnyEnemy":
                _use_target = target_id
            if _use_target is not None and _pot_ttype not in ("anyplayer", "self", "allplayers"):
                _use_payload["target"] = _use_target
            if session_cache is not None and _pot_from_cache:
                session_cache.consume_combat_decision("potion", _pot_from_cache)
            res = api_post_fn(_use_payload)
            _cp_id = _norm_card_id((_chosen_pot or {}).get("id") or (_chosen_pot or {}).get("name"))
            _cp_desc = str((_chosen_pot or {}).get("description") or "").lower()
            if isinstance(res, dict) and res.get("status") == "ok":
                _record_combat_trigger(_cp_id, state)
                if (
                    _cp_id in _POTION_FREE_SELECT_IDS
                    or "LIQUID_MEMORIES" in _cp_id
                    or "free to play" in _cp_desc
                    or "costs 0" in _cp_desc
                    or "cost 0" in _cp_desc
                ):
                    run_history["pending_combat_free_select"] = True
            _csnap = run_history.get("combat_entry_snapshot")
            if isinstance(_csnap, dict):
                _csnap["used_potion"] = True
                _used_pot_obj = next((p for p in potions if p and p.get("slot") == _pd_dict["slot"]), None)
                _used_pname = str((_used_pot_obj or {}).get("name") or (_used_pot_obj or {}).get("id") or "").strip()
                _hpots = list(_csnap.get("held_potions") or [])
                if _used_pname and _used_pname in _hpots:
                    _hpots.remove(_used_pname)
                _csnap["held_potions"] = _hpots
            log(f"*** Injected Potion Decision -> used slot {_pd_dict['slot']} ({res.get('status')}) ***")
            if _should_sleep:
                time.sleep(0.5)
            return True
        if _pd_norm in ("hold", "hold_potions", "skip", "none", "decline"):
            _potion_held_this_bucket = True
            _csnap = run_history.get("combat_entry_snapshot")
            if isinstance(_csnap, dict):
                _csnap["explicit_hold"] = True
            _held_rounds = run_history.setdefault("_potion_held_rounds", [])
            if str(round_num) not in _held_rounds:
                _held_rounds.append(str(round_num))
            if session_cache is not None:
                if _pot_from_cache == "active":
                    session_cache.consume_combat_decision("potion", "active", save=False)
                session_cache.set_combat_decision("potion", _pot_bucket_key, "hold", save=False)
                session_cache.set_combat_decision("potion", str(round_num), "hold", save=True)
        elif _pd_dict.get("held") or _pd_dict.get("hold"):
            _potion_held_this_bucket = True

    if not _potion_held_this_bucket:
        _held_mem = run_history.get("_potion_held_buckets") or set()
        _held_rounds = run_history.get("_potion_held_rounds") or []
        if _pot_bucket_key in _held_mem or str(round_num) in _held_rounds:
            _potion_held_this_bucket = True

    _bs_unblk_pot: Optional[int] = None
    if potions and not already_lethal_all and yield_for_agent and not _potion_held_this_bucket:
        _, _, _, _, _bs_unblk_pot = beam_search_best_turn_action(
            hand=hand,
            energy=energy,
            stars=stars,
            player=player,
            alive_enemies=alive_enemies,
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
            session_cache=session_cache,
            state_bucket=state_bucket,
            _disable_crn=True,
        )
        _best_burst = max(
            (
                estimate_card_damage(
                    c, current_energy=energy, enemy=attack_target, player=player, alive_enemies=alive_enemies, orbs=orbs
                )
                for c in hand
                if c.get("can_play")
            ),
            default=0,
        )
        stop_loss = should_trigger_potion_stop_loss(
            state, predicted_unblocked=_bs_unblk_pot, best_attack_dmg=int(_best_burst)
        )
        if stop_loss.get("should_yield"):
            return {
                "status": "YIELD_FOR_AGENT",
                "yield_type": "POTION_STOP_LOSS",
                "reasons": stop_loss["reasons"],
                "predicted_unblocked": stop_loss["predicted_unblocked"],
                "potions": [p for p in potions if p and p.get("can_use_in_combat", True)],
                "state_bucket": state_bucket,
                "round": round_num,
            }
    if potions and not already_lethal_all and not _potion_held_this_bucket:
        character = player.get("character", run_history.get("character", ""))
        max_potions = player.get("max_potion_slots", 3)
        potions_full = len(potions) >= max_potions
        has_delicate_frond = player_has_relic(player, "DELICATE_FROND")
        floor_num = int(state.get("floor") or (state.get("run") or {}).get("floor") or run_history.get("floor", 1) or 1)
        act_num = int(state.get("act") or (state.get("run") or {}).get("act") or run_history.get("act") or 0)
        is_final_boss_combat = (act_num >= 3 or floor_num >= 45) and stype == "boss"
        is_high_stakes = stype in ("elite", "boss")

        def _max_playable_hand_block(cards, avail_energy, avail_stars, max_plays=None):
            if max_plays is not None and max_plays <= 0:
                return 0
            e_cap = max(0, int(avail_energy or 0))
            s_cap = max(0, int(avail_stars or 0))
            free_blk = 0
            items = []
            for c in (cards or []):
                if not isinstance(c, dict) or not c.get("can_play") or not is_block_card(c):
                    continue
                c_e = max(0, int(get_card_energy_cost(c, e_cap)))
                c_s = max(0, int(get_card_star_cost(c)))
                if c_e > e_cap or c_s > s_cap:
                    continue
                blk = max(0, int(estimate_card_block(c, current_energy=e_cap, player=player) or 0))
                if blk <= 0:
                    continue
                if max_plays is None and c_e == 0 and c_s == 0:
                    free_blk += blk
                else:
                    items.append((c_e, c_s, blk))
            if not items:
                return free_blk
            if max_plays is not None:
                p_cap = min(int(max_plays), len(items))
                if e_cap <= 20 and s_cap <= 10 and p_cap <= 10:
                    dp3 = [[[0] * (s_cap + 1) for _ in range(e_cap + 1)] for _ in range(p_cap + 1)]
                    for c_e, c_s, blk in items:
                        for p in range(p_cap, 0, -1):
                            cur_p = dp3[p]
                            prev_p = dp3[p - 1]
                            for e in range(e_cap, c_e - 1, -1):
                                row_e = cur_p[e]
                                prev_e = prev_p[e - c_e]
                                for s in range(s_cap, c_s - 1, -1):
                                    cand = prev_e[s - c_s] + blk
                                    if cand > row_e[s]:
                                        row_e[s] = cand
                    return max(dp3[p][e_cap][s_cap] for p in range(p_cap + 1))
                rem_e, rem_s, rem_p, greedy_blk = e_cap, s_cap, p_cap, 0
                for c_e, c_s, blk in sorted(items, key=lambda x: x[2], reverse=True):
                    if rem_p <= 0:
                        break
                    if c_e <= rem_e and c_s <= rem_s:
                        rem_e -= c_e
                        rem_s -= c_s
                        rem_p -= 1
                        greedy_blk += blk
                return greedy_blk
            if e_cap <= 20 and s_cap <= 10:
                dp = [[0] * (s_cap + 1) for _ in range(e_cap + 1)]
                for c_e, c_s, blk in items:
                    for e in range(e_cap, c_e - 1, -1):
                        row_e = dp[e]
                        prev_e = dp[e - c_e]
                        for s in range(s_cap, c_s - 1, -1):
                            cand = prev_e[s - c_s] + blk
                            if cand > row_e[s]:
                                row_e[s] = cand
                return free_blk + dp[e_cap][s_cap]
            rem_e, rem_s, greedy_blk = e_cap, s_cap, free_blk
            for c_e, c_s, blk in sorted(items, key=lambda x: x[2] / max(1, x[0] + x[1]), reverse=True):
                if c_e <= rem_e and c_s <= rem_s:
                    rem_e -= c_e
                    rem_s -= c_s
                    greedy_blk += blk
            return greedy_blk

        total_enemy_hp = sum(e.get("hp", 0) + e.get("block", 0) for e in alive_enemies)
        is_elite_boss_opener = is_high_stakes and round_num <= 2
        has_block_in_hand = any(c.get("can_play") and is_block_card(c) for c in hand)
        rem_card_plays_pot, _ = get_remaining_card_play_limit(player, hand=hand, battle=state.get("battle"))
        playable_hand_block = _max_playable_hand_block(hand, energy, stars, max_plays=rem_card_plays_pot)
        effective_unblocked_after_hand = max(0, unblocked - playable_hand_block)
        # Account for playable Weak (e.g. Neutralize), Dexterity powers (e.g. Footwork), block/draw combos
        # by tightening with pure-Beam best defensive unblocked damage (only when playable cards exist and potions exist).
        if (
            _bs_unblk_pot is None
            and unblocked > 0
            and effective_unblocked_after_hand > 0
            and any(isinstance(c, dict) and c.get("can_play") for c in (hand or []))
            and all(e.get("entity_id") is not None for e in (alive_enemies or []))
        ):
            try:
                _bs_c_pot, _, _, _, _bs_u_pot = beam_search_best_turn_action(
                    hand=hand,
                    energy=energy,
                    stars=stars,
                    player=player,
                    alive_enemies=alive_enemies,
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
                    acceptable_chip=0,
                    has_fogmog_alive=has_fogmog_alive,
                    session_cache=session_cache,
                    state_bucket=state_bucket,
                    max_cards_to_play=rem_card_plays_pot,
                    combat_state=state,
                    _disable_crn=True,
                )
                if _bs_c_pot is not None:
                    _bs_unblk_pot = _bs_u_pot
            except Exception:
                _bs_unblk_pot = None
        if _bs_unblk_pot is not None:
            effective_unblocked_after_hand = min(effective_unblocked_after_hand, max(0, int(_bs_unblk_pot)))
        is_strict_lethal_incoming = effective_unblocked_after_hand >= hp
        if isinstance(beam_details, dict):
            beam_details["strict_lethal_incoming"] = bool(is_strict_lethal_incoming)
        is_near_lethal_incoming = effective_unblocked_after_hand >= max(1, hp - 4)
        # Tight emergency gate: prevent hp<=45% in routine weak/normal hallways from bypassing
        # allow_proactive_potions=False and S-tier potion locks.
        is_emergency = (
            is_near_lethal_incoming
            or (hp_pct <= 0.30 and effective_unblocked_after_hand >= 10)
            or (is_high_stakes and hp_pct <= 0.40 and effective_unblocked_after_hand >= 12)
        )
        # Per-turn cap: never dump multiple potions in one turn unless facing strict lethal right now.
        _pot_round_map = run_history.setdefault("_potions_used_by_round", {})
        if not isinstance(_pot_round_map, dict):
            _pot_round_map = {}
            run_history["_potions_used_by_round"] = _pot_round_map
        _used_this_round = int(_pot_round_map.get(int(round_num), 0) or 0)
        _turn_cap_hit = (_used_this_round >= 1) and (not is_strict_lethal_incoming)
        playable_attacks = [c for c in hand if c.get("can_play") and c.get("type") == "Attack" and get_card_energy_cost(c, energy) <= energy]
        playable_attack_count = len(playable_attacks)
        discard_count = len(player.get("discard_pile", [])) or player.get("discard_pile_count", 0)

        # 0. POTION-ASSISTED LETHAL CHECK: If hand alone is not lethal on `attack_target`, check if throwing an offensive potion + hand achieves lethal!
        def _sync_potion_use_to_snapshot(slot_num: int, p_obj: Optional[Dict[str, Any]] = None):
            _pot_round_map[int(round_num)] = int(_pot_round_map.get(int(round_num), 0) or 0) + 1
            _csnap = run_history.get("combat_entry_snapshot")
            if isinstance(_csnap, dict):
                _csnap["used_potion"] = True
                _obj = p_obj or next((p for p in potions if p and p.get("slot") == slot_num), None)
                _name = str((_obj or {}).get("name") or (_obj or {}).get("id") or "").strip()
                _hpots = list(_csnap.get("held_potions") or [])
                if _name and _name in _hpots:
                    _hpots.remove(_name)
                _csnap["held_potions"] = _hpots

        if (not _turn_cap_hit) and os.environ.get("STS2_POTION_DBEAM_V1", "1") != "0":
            import sys as _sys
            from sts2_auto.core import potion_engine as _pe
            _dbeam_pick = _pe.choose_combat_potion_dbeam(
                state=state,
                player=player,
                alive_enemies=alive_enemies,
                attack_target=attack_target,
                target_id=target_id,
                hand=hand,
                energy=energy,
                stars=stars,
                unblocked=unblocked,
                effective_block=effective_block,
                hand_status_dmg=hand_status_dmg,
                round_num=round_num,
                is_dps_race=is_dps_race,
                has_enrage_enemy=has_enrage_enemy,
                has_fogmog_alive=has_fogmog_alive,
                allow_proactive_potions=allow_proactive_potions,
                enemy_priority_fn=enemy_priority_fn,
                is_minion_fn=is_minion_fn,
                enemy_threats=enemy_threats,
                enemy_will_die_before_attack_fn=enemy_will_die_before_attack_fn,
                potions=potions,
                orbs=orbs,
                orb_empty_slots=orb_empty_slots,
                rem_card_plays_pot=rem_card_plays_pot,
                playable_hand_block=playable_hand_block,
                effective_unblocked_after_hand=effective_unblocked_after_hand,
                is_strict_lethal_incoming=is_strict_lethal_incoming,
                is_near_lethal_incoming=is_near_lethal_incoming,
                is_emergency=is_emergency,
                enemy_already_doomed_post_attack_fn=enemy_already_doomed_post_attack_fn,
                ce=_sys.modules[__name__],
            )
            if _dbeam_pick is not None:
                _dpot, _dtid, _dreason = _dbeam_pick
                payload = {"action": "use_potion", "slot": _dpot["slot"]}
                if _dpot.get("target_type") == "AnyEnemy" and _dtid is not None:
                    payload["target"] = _dtid
                res = api_post_fn(payload)
                if isinstance(res, dict) and res.get("status") == "ok":
                    _sync_potion_use_to_snapshot(_dpot["slot"], _dpot)
                    _dp_id = _norm_card_id(_dpot.get("id") or _dpot.get("name"))
                    _dp_desc = str(_dpot.get("description") or "").lower()
                    _record_combat_trigger(_dp_id, state)
                    if (
                        _dp_id in _POTION_FREE_SELECT_IDS
                        or "LIQUID_MEMORIES" in _dp_id
                        or "free to play" in _dp_desc
                        or "costs 0" in _dp_desc
                        or "cost 0" in _dp_desc
                    ):
                        run_history["pending_combat_free_select"] = True
                    log(f"Combat Potion used [ΔBeam]: {_dpot.get('name')} ({_dreason}) -> ok")
                    if _should_sleep:
                        _wait_for_live_state_after_action(state, "use_potion", _dpot)
                    return True
            return None

        if (not _turn_cap_hit) and can_attack and not is_lethal_primary and not enemy_will_die_before_attack_fn(attack_target):
            for pot in potions:
                if not pot.get("can_use_in_combat"):
                    continue
                pid = str(pot.get("id") or "").upper()
                pdesc = str(pot.get("description") or "")
                pdesc_low = pdesc.lower()
                pot_q = evaluate_potion_quality(pot, character)
                is_frond_protected = _is_delicate_frond_protected_potion(pot, player=player, character=character)
                frond_expendable = bool(has_delicate_frond and not is_frond_protected and not is_final_boss_combat)
                pal_allowed = is_near_lethal_incoming or (
                    allow_proactive_potions
                    and (
                        frond_expendable
                        or (
                            is_high_stakes
                            and (
                                effective_unblocked_after_hand >= 6
                                or (len(alive_enemies) == 1 and (pot_q <= 62 or potions_full))
                            )
                        )
                        or (
                            (not is_high_stakes)
                            and (
                                (effective_unblocked_after_hand >= 9 and pot_q <= 62)
                                or (potions_full and effective_unblocked_after_hand >= 6 and pot_q <= 58)
                                or (hp_pct <= 0.45 and effective_unblocked_after_hand >= 6 and pot_q <= 65)
                            )
                        )
                    )
                )
                if not pal_allowed:
                    continue
                sim_enemy = dict(attack_target)
                sim_enemy["status"] = [dict(s) for s in (attack_target.get("status") or attack_target.get("statuses") or attack_target.get("powers") or [])]
                modified = False
                if "FOUL_POTION" in pid and ((not is_strict_lethal_incoming) or hp <= 12 or (hp - 12) <= 0):
                    continue
                m_pdmg = re.search(r"[Dd]eal\s+(\d+)\s+damage", pdesc)
                if m_pdmg:
                    pdmg = int(m_pdmg.group(1))
                    if get_enemy_status_amount(sim_enemy, "INTANGIBLE") > 0 and pdmg > 1:
                        pdmg = 1
                    eblk = int(sim_enemy.get("block") or 0)
                    if pdmg <= eblk:
                        sim_enemy["block"] = eblk - pdmg
                    else:
                        sim_enemy["block"] = 0
                        hp_loss_p = pdmg - eblk
                        if "times" not in pdesc_low and get_enemy_status_amount(sim_enemy, "SLIPPERY") > 0 and hp_loss_p > 1:
                            hp_loss_p = 1
                        sim_enemy["hp"] = max(0, int(sim_enemy.get("hp") or 0) - hp_loss_p)
                    modified = True
                _sim_art_rem = get_enemy_status_amount(sim_enemy, "ARTIFACT")
                def _try_apply_pot_debuff(st_id: str, st_name: str, amt: int) -> None:
                    nonlocal _sim_art_rem, modified
                    if amt <= 0:
                        return
                    if _sim_art_rem > 0:
                        _sim_art_rem -= 1
                        for _st_e in sim_enemy["status"]:
                            if isinstance(_st_e, dict) and "ARTIFACT" in str(_st_e.get("id") or _st_e.get("name") or "").upper() and int(_st_e.get("amount") or 0) > 0:
                                _st_e["amount"] = int(_st_e["amount"]) - 1
                                break
                        return
                    sim_enemy["status"].append({"id": st_id, "name": st_name, "amount": amt})
                    modified = True
                m_ppois = re.search(r"[Aa]pply\s+(\d+)\s+[Pp]oison", pdesc)
                if m_ppois:
                    p_add = int(m_ppois.group(1)) + (1 if player_has_relic(player, "SNECKO_SKULL") else 0)
                    _try_apply_pot_debuff("POISON_POWER", "Poison", p_add)
                if "vulnerable" in pdesc_low:
                    m_pvuln = re.search(r"\bapply\s+(\d+)\s+(?:weak\s+and\s+)?vulnerable\b", pdesc_low)
                    v_amt = int(m_pvuln.group(1)) if m_pvuln else 2
                    if "weak" in pdesc_low:
                        _try_apply_pot_debuff("WEAK_POWER", "Weak", v_amt)
                    _try_apply_pot_debuff("VULNERABLE_POWER", "Vulnerable", v_amt)
                m_pdoom = re.search(r"[Aa]pply\s+(\d+)\s+[Dd]oom", pdesc)
                if m_pdoom and unblocked == 0:
                    _try_apply_pot_debuff("DOOM_POWER", "Doom", int(m_pdoom.group(1)))
                if modified:
                    pot_kills_alone = (int(sim_enemy.get("hp") or 0) <= 0) or enemy_will_die_before_attack_fn(sim_enemy)
                    pot_lethal, _, _, _, _ = solve_lethal_knapsack(
                        hand, energy, stars, sim_enemy, orbs=orbs, alive_enemy_count=len(alive_enemies),
                        alive_enemies=alive_enemies, player=player, round_num=round_num, allow_post_attack_doom=(unblocked == 0),
                        max_cards_to_play=rem_card_plays_pot, battle=state.get("battle"),
                    )
                    if pot_kills_alone or pot_lethal:
                        payload = {"action": "use_potion", "slot": pot["slot"]}
                        if pot.get("target_type") == "AnyEnemy":
                            payload["target"] = target_id
                        res = api_post_fn(payload)
                        if res.get("status") == "ok":
                            _sync_potion_use_to_snapshot(pot["slot"], pot)
                            log(f"*** POTION-ASSISTED LETHAL: Used {pot.get('name')} on {attack_target.get('name')} -> ok ***")
                            if _should_sleep:
                                _wait_for_live_state_after_action(state, "use_potion", pot)
                            return True

        def potion_order(p):
            pd = (p.get("description") or "").lower()
            if any(k in pd for k in ["dexterity", "strength", "focus", "weak", "vulnerable", "energy", "draw"]):
                return (0, evaluate_potion_quality(p, character))
            return (1, evaluate_potion_quality(p, character))
        for pot in sorted(potions, key=potion_order):
            if _turn_cap_hit:
                break
            if not pot.get("can_use_in_combat"):
                continue
            if (not allow_proactive_potions) and (not is_emergency):
                continue
            pname = (pot.get("name") or pot.get("id") or "").lower()
            pdesc = (pot.get("description") or "").lower()
            pid_up = str(pot.get("id") or "").upper()
            is_pure_weak_potion = ("WEAK_POTION" in pid_up or "weak" in pdesc) and not any(k in pdesc for k in ("damage", "poison", "block", "energy", "draw", "vulnerable", "strength", "dexterity", "focus"))
            if is_pure_weak_potion and unblocked == 0 and not is_emergency:
                continue
            is_gamblers_brew = "GAMBLERS_BREW" in pid_up or ("discard" in pdesc and "draw that many" in pdesc)
            if is_gamblers_brew and not is_emergency and (unblocked == 0 or (energy <= 1 and len(hand) <= 3)):
                continue
            pot_q = evaluate_potion_quality(pot, character)
            is_frond_protected = _is_delicate_frond_protected_potion(pot, player=player, character=character)
            frond_expendable = bool(has_delicate_frond and not is_frond_protected)
            if "fairy" in pname or "revive" in pdesc:
                continue
            if "FOUL_POTION" in str(pot.get("id") or "").upper() or "foul" in pname:
                # Never throw Foul Potion proactively in combat: it deals 12 self-damage and is worth +100G / Fake Merchant relics.
                # Only the strict-lethal PAL path above may use it as a last-resort lethal save.
                continue
            if ("AMBERGRIS" in str(pot.get("id") or "").upper() or "ambergris" in pname or ("50% of your max hp" in pdesc and "extra turn" in pdesc)):
                if not is_emergency and stype != "boss":
                    continue
            if ("ghost" in pname or "intangible" in pdesc or "GHOST_IN_A_JAR" in str(pot.get("id") or "").upper()):
                if not is_emergency and effective_unblocked_after_hand < 18:
                    continue
            if ("discard pile" in pdesc or "liquid memories" in pname) and (discard_count == 0 or round_num <= 1):
                continue
            if "orb slot" in pdesc and "defect" not in character.lower() and not orbs:
                continue
            if ("block" in pname or "block" in pdesc) and unblocked == 0 and "dexterity" not in pdesc:
                continue
            is_regen_potion = (
                "REGEN_POTION" in str(pot.get("id") or "").upper()
                or "regen" in pname
                or ("regen" in pdesc and "potion" in pname)
                or re.search(r"\bgain\s+\d+\s+regen\b", pdesc) is not None
            )
            if is_regen_potion:
                missing_hp = max(0, max_hp - hp)
                regen_lethal_save = (effective_unblocked_after_hand >= hp and effective_unblocked_after_hand < hp + 5)
                expected_long_fight = (
                    stype == "boss"
                    or (stype == "elite" and total_enemy_hp >= 55)
                    or (total_enemy_hp >= 45 and round_num <= 2)
                    or (has_delicate_frond and total_enemy_hp >= 22 and round_num <= 3)
                )
                min_missing_regen = 10 if has_delicate_frond else 12
                if not regen_lethal_save and (missing_hp < min_missing_regen or not expected_long_fight):
                    continue
            elif ("heal" in pdesc or "blood" in pname):
                missing_hp = max(0, max_hp - hp)
                if has_delicate_frond and ("blood" in pname or "BLOOD_POTION" in str(pot.get("id") or "").upper()):
                    if missing_hp < max(10, int(max_hp * 0.16)):
                        continue
                elif hp_pct > 0.65:
                    continue
            is_mult_block_potion = ("fortifier" in pname or "triple" in pdesc or "double your block" in pdesc or "triple your block" in pdesc)
            if is_mult_block_potion:
                # 三倍/翻倍格挡药水：必须已有格挡且仍有未格挡伤害才使用，绝不在 block == 0 时空交！
                if block < 6 or unblocked <= 2:
                    continue
            if ("block" in pname or "block" in pdesc) and not is_mult_block_potion and "dexterity" not in pdesc:
                # 伤害极低或手牌格挡已足够全防时，不要白交 Ship in a Bottle / Block Potion！
                min_blk_unblk = 2 if frond_expendable else 3
                if unblocked <= min_blk_unblk or (playable_hand_block >= unblocked and energy >= 2 and not is_emergency):
                    continue

            is_dex_potion = "dexterity" in pdesc or "speed" in pname
            # 敏捷/速度药水：必须手牌有格挡牌且扣除手牌已有格挡后仍面临实质伤害才喝，避免 3 伤刮痧白喝 Speed Potion！
            min_dex_unblk = 2 if frond_expendable else 3
            if is_dex_potion and (
                unblocked <= min_dex_unblk
                or not has_block_in_hand
                or (effective_unblocked_after_hand <= min_dex_unblk and not is_emergency and stype not in ("elite", "boss"))
            ):
                continue

            is_temp_str_potion = (
                "flex" in pname
                or ("strength" in pdesc and ("lose" in pdesc or "end of your turn" in pdesc or "this turn" in pdesc))
            )
            if is_temp_str_potion:
                if playable_attack_count == 0 or (energy <= 1 and playable_attack_count <= 1 and not is_emergency):
                    continue
                if unblocked == 0 and energy <= 1 and not is_emergency:
                    continue

            is_pure_vuln_potion = (
                ("VULNERABLE_POTION" in str(pot.get("id") or "").upper() or "vulnerable" in pdesc)
                and not any(k in pdesc for k in ("weak", "poison", "block", "damage", "energy", "draw"))
            )
            if is_pure_vuln_potion:
                if playable_attack_count == 0:
                    continue
                if (
                    attack_target is not None
                    and len(alive_enemies) == 1
                    and (
                        enemy_will_die_before_attack_fn(attack_target)
                        or (enemy_already_doomed_post_attack_fn is not None and enemy_already_doomed_post_attack_fn(attack_target))
                    )
                ):
                    continue

            is_card_gen_potion = (
                any(k in pname for k in ("power potion", "attack potion", "skill potion", "colorless potion"))
                or (("choose 1 of" in pdesc or "add a random" in pdesc) and "card" in pdesc)
            )
            if is_card_gen_potion and not is_emergency:
                if unblocked == 0 and energy <= 1 and not potions_full and not frond_expendable:
                    continue
                if (
                    stype not in ("elite", "boss")
                    and not potions_full
                    and not frond_expendable
                    and not (is_dps_race and effective_unblocked_after_hand >= 8)
                    and effective_unblocked_after_hand < 12
                ):
                    continue

            is_glowwater = (
                "GLOWWATER" in str(pot.get("id") or "").upper()
                or "glowwater" in pname
                or ("exhaust your hand" in pdesc and "draw" in pdesc)
            )
            if is_glowwater:
                if get_player_status_amount(player, "NO_DRAW") > 0:
                    continue
                glowwater_needed = (
                    is_emergency
                    or (effective_unblocked_after_hand >= 18 and hp_pct <= 0.65)
                    or (effective_unblocked_after_hand >= max(12, hp // 3))
                ) and (playable_hand_block < unblocked) and (len(hand) >= 2 or unblocked >= hp - 4)
                if not glowwater_needed:
                    continue

            # Pure Draw Potions (e.g. Swift Potion): never burn on a full hand (>= 7 cards) or a zero-pressure opener!
            is_pure_draw_potion = (
                ("draw " in pdesc or "draw cards" in pdesc)
                and not is_glowwater
                and "energy" not in pdesc
                and "block" not in pdesc
                and "damage" not in pdesc
            )
            if is_pure_draw_potion:
                if get_player_status_amount(player, "NO_DRAW") > 0:
                    continue
                if len(hand) >= 7:
                    continue
                if not is_emergency and unblocked == 0 and (len(hand) >= 5 or energy <= 1):
                    continue

            # Hand Free-Cost Potions (e.g. Touch of Insanity): only fire when hand actually contains a 2+ cost card
            # (or an unaffordable emergency survival card), never to make a starter 1-cost Strike/Defend free on Turn 1!
            is_hand_free_potion = (
                "TOUCH_OF_INSANITY" in str(pot.get("id") or "").upper()
                or ("free to play" in pdesc and "hand" in pdesc and "discard pile" not in pdesc)
            )
            if is_hand_free_potion:
                has_high_cost_in_hand = any(
                    isinstance(c, dict)
                    and not is_status_or_curse_id(c.get("id", ""), c.get("type", ""))
                    and (
                        str(c.get("cost", "")).upper() == "X"
                        or (isinstance(c.get("cost"), (int, float)) and int(c.get("cost")) >= 2)
                    )
                    for c in hand
                )
                if not has_high_cost_in_hand and not is_emergency:
                    continue

            # Snecko Oil (cost-randomizing Draw 7, q=20): high-variance RNG potion; never dump via
            # proactive_low_tier in routine hallway fights or with NO_DRAW / near-full hand.
            is_snecko_oil = "SNECKO_OIL" in pid_up or "snecko oil" in pname
            if is_snecko_oil:
                if get_player_status_amount(player, "NO_DRAW") > 0:
                    continue
                if len(hand) >= 7 and not is_strict_lethal_incoming:
                    continue
                if not is_emergency:
                    if is_high_stakes:
                        if not ((round_num <= 2 and energy >= 2 and len(hand) <= 5) or (effective_unblocked_after_hand >= 12 and len(hand) <= 5)):
                            continue
                    elif not (potions_full and effective_unblocked_after_hand >= 14 and len(hand) <= 4):
                        continue

            # Stable Serum ("Retain your Hand for 2 turns", q=64): zero immediate block this turn,
            # so never burn on strict lethal incoming, when hand lacks retainable cards, or as a
            # routine hallway panic spend at 0 energy.
            is_stable_serum = (
                "STABLE_SERUM" in pid_up
                or "stable serum" in pname
                or "retain your hand" in pdesc
            )
            if is_stable_serum:
                if is_strict_lethal_incoming:
                    continue
                retainable_cards = sum(
                    1
                    for c in hand
                    if isinstance(c, dict)
                    and not is_status_or_curse_id(c.get("id", ""), c.get("type", ""))
                    and "retain" not in str(c.get("description") or "").lower()
                )
                if retainable_cards < 2:
                    continue
                if is_high_stakes:
                    if not ((round_num <= 2 and energy <= 1) or (potions_full and retainable_cards >= 3)):
                        continue
                else:
                    if not (potions_full and retainable_cards >= 3):
                        continue

            # Single-hit damage potions: never throw into active SLIPPERY (capped to 1 HP damage)!
            is_single_hit_dmg_pot = (
                pot.get("target_type") == "AnyEnemy"
                and "deal " in pdesc
                and "damage" in pdesc
                and "times" not in pdesc
                and "poison" not in pdesc
            )
            if is_single_hit_dmg_pot and attack_target is not None:
                if get_enemy_status_amount(attack_target, "SLIPPERY") > 0 and int(attack_target.get("hp") or 0) > 1:
                    continue

            # Temporary 1-turn Strength potions (e.g. Flex Potion): wasted if every live non-minion has active SLIPPERY!
            is_temp_str_pot = (
                "FLEX_POTION" in str(pot.get("id") or "").upper()
                or ("lose" in pdesc and "strength" in pdesc and "end of your turn" in pdesc)
            )
            if is_temp_str_pot:
                _nm_alive = [e for e in alive_enemies if not is_minion_enemy(e)] or alive_enemies
                if _nm_alive and all(get_enemy_status_amount(e, "SLIPPERY") > 0 and int(e.get("hp") or 0) > 1 for e in _nm_alive):
                    continue

            # High-tier / S-tier potions (q >= 75, e.g. Entropic Brew, Blessing of the Forge, Lucky Tonic):
            # STRICTLY locked to emergencies or elite/boss openers! Never blown in routine hallway fights.
            if pot_q >= 75 and not is_emergency and not (stype in ("elite", "boss") and is_elite_boss_opener):
                continue

            # Low-tier potions (q <= 55): preserve baseline tempo in hard hallways while still
            # keeping the 4 verified bugs fixed (PAL gate, per-turn cap, tight is_emergency, Blessing/Power q>=76).
            proactive_low_tier = (pot_q <= 55) and (not is_snecko_oil) and (
                effective_unblocked_after_hand >= 5
                or (
                    round_num <= 2
                    and total_enemy_hp >= 36
                    and energy >= 2
                    and (is_high_stakes or potions_full or effective_unblocked_after_hand >= 4)
                )
            )
            if ("draw " in pdesc or "draw cards" in pdesc) and get_player_status_amount(player, "NO_DRAW") > 0:
                continue
            # Mid-tier potions (q <= 74): keep baseline thresholds (now protected from Blessing/Power mis-scoring,
            # multi-potion turn dumps, and weak-hallway emergency unlocks).
            proactive_mid_tier = (not is_snecko_oil) and (not (is_stable_serum and effective_unblocked_after_hand <= 0)) and (
                (pot_q <= 68 and (effective_unblocked_after_hand >= 9 or (len(alive_enemies) >= 2 and total_enemy_hp >= 52 and round_num <= 2 and energy >= 2)))
                or (
                    pot_q <= 74
                    and (
                        is_high_stakes
                        or effective_unblocked_after_hand >= 14
                        or (
                            potions_full
                            and (
                                (pot_q <= 64 and effective_unblocked_after_hand >= 4)
                                or effective_unblocked_after_hand >= 8
                                or (is_dps_race and total_enemy_hp >= 52 and round_num <= 2)
                            )
                        )
                    )
                )
            )
            # Delicate Frond expendable tier (non-protected potions): consume proactively for real HP/tempo gain so empty slot refills next fight!
            proactive_frond_expendable = frond_expendable and not is_final_boss_combat and (
                effective_unblocked_after_hand >= 2
                or (round_num <= 3 and total_enemy_hp >= 24 and energy >= 1)
                or is_regen_potion
                or ("blood" in pname or "BLOOD_POTION" in str(pot.get("id") or "").upper())
            )
            # Boss preparation potion lock:
            # In normal hallway combat within 5 floors of the Act boss, lock quality >= 68 scaling/burst potions
            # (Disabled for expendable potions when Delicate Frond is active, since slots refill every combat!)
            is_near_boss = (monster_engine.compute_act_relative_floor(floor_num, act=run_history.get("act")) >= 11) or run_history.get("next_node_is_boss", False)
            if is_near_boss and not is_high_stakes and not frond_expendable:
                if hp_pct > 0.45 and unblocked < (hp - 15):
                    if pot_q >= 68 and any(k in pdesc for k in ["strength", "dexterity", "focus", "energy", "draw", "power", "burst"]):
                        continue

            should_use = (
                is_emergency
                or (
                    is_elite_boss_opener
                    and not is_glowwater
                    and not is_frond_protected
                    and not (is_snecko_oil and effective_unblocked_after_hand <= 0)
                    and not (is_stable_serum and effective_unblocked_after_hand <= 0)
                )
                or proactive_low_tier
                or proactive_mid_tier
                or (proactive_frond_expendable and not (is_stable_serum and effective_unblocked_after_hand <= 0) and not (is_snecko_oil and effective_unblocked_after_hand <= 0))
                or (is_mult_block_potion and block >= 6 and effective_unblocked_after_hand >= 12)
                or (is_dex_potion and has_block_in_hand and (
                    (is_high_stakes and effective_unblocked_after_hand >= 4)
                    or (frond_expendable and effective_unblocked_after_hand >= 4)
                    or effective_unblocked_after_hand >= 12
                ))
                or is_glowwater
            )
            if not should_use:
                continue
            payload = {"action": "use_potion", "slot": pot["slot"]}
            if pot.get("target_type") == "AnyEnemy":
                payload["target"] = target_id
            res = api_post_fn(payload)
            if res.get("status") == "ok":
                _sync_potion_use_to_snapshot(pot["slot"], pot)
                _p_id = _norm_card_id(pot.get("id") or pot.get("name"))
                _record_combat_trigger(_p_id, state)
                if (
                    _p_id in _POTION_FREE_SELECT_IDS
                    or "LIQUID_MEMORIES" in _p_id
                    or "free to play" in pdesc
                    or "costs 0" in pdesc
                    or "cost 0" in pdesc
                ):
                    run_history["pending_combat_free_select"] = True
                log(f"Combat Potion used: {pot.get('name')} (q={pot_q}) -> ok")
                if _should_sleep:
                    _wait_for_live_state_after_action(state, "use_potion", pot)
                return True
    return None


_decide_proactive_potions = _decide_combat_potions
decide_proactive_potions = _decide_combat_potions
decide_combat_potions = _decide_combat_potions

def _simulate_shiv_plays_in_beam(
    shiv_upgrades_seq: List[bool],
    new_fan_of_knives: bool,
    next_plays_cap: Optional[int],
    st: Dict[str, Any],
    *,
    emit_steps: bool = True,
    applies_weak: int = 0,
    allow_retarget: bool = True,
) -> Tuple[List[Dict[str, Any]], int, bool]:
    """
    Simulates playing a sequence of Shivs inside beam search:
    - Hand-generated Shivs (`emit_steps=True`, `allow_retarget=True`): manual targets,
      re-targets on enemy death, emits SHIV play_card steps.
    - Knife Trap Exhaust-pile AutoPlay Shivs (`emit_steps=False`, `allow_retarget=False`):
      replays onto cardPlay.Target (or ALL enemies under Fan of Knives); if the fixed
      target dies while other enemies survive, remaining AutoPlay Shivs still trigger
      card/attack/exhaust hooks without retargeting damage (matching sts2.dll KnifeTrap +
      AttackCommand.ExecuteInternal).
    Returns (generated_steps, shivs_played, pruned_by_thorns).
    """
    seq_len = len(shiv_upgrades_seq)
    shivs_to_play = seq_len if next_plays_cap is None else min(seq_len, max(0, next_plays_cap))

    player = st["player"]
    enemies = st["enemies"]
    cand_target_indices = st["cand_target_indices"]
    is_enemy_dead_pre_attack = st["is_enemy_dead_pre_attack"]
    cur_accel = st["cur_accel"]
    sim_node = st["sim"]
    has_split_or_respawn = st["has_split_or_respawn"]
    init_str = get_player_status_amount(player, "STRENGTH") if player else 0
    p_weak_m = _player_atk_debuff_mult(player)
    track_pct = get_player_status_amount(player, "TRACKING") if player else 0
    cruelty_pct = st["cruelty_pct"]
    init_acc = st["init_accuracy"]
    init_pb = int(st.get("init_phantom_blades", 0))
    pb_delta = int(st.get("phantom_blades_delta", 0))
    generated_steps: List[Dict[str, Any]] = []
    shivs_played = 0

    for shiv_upg in shiv_upgrades_seq[:shivs_to_play]:
        cur_t = st["t_en"]
        if new_fan_of_knives:
            hit_list = [hen for hen in enemies if hen.get("hp", 0) > 0]
            if not hit_list:
                break
            sh_t = None
        elif allow_retarget:
            if cur_t is not None and cur_t.get("hp", 0) > 0:
                sh_t = cur_t
            elif has_split_or_respawn:
                break
            else:
                sh_t = None
                for ci in cand_target_indices:
                    cand = enemies[ci]
                    if cand.get("hp", 0) > 0 and not cand.get("is_eye") and not is_enemy_dead_pre_attack(cand, cur_accel, sim_node=sim_node):
                        sh_t = cand
                        break
                if sh_t is None:
                    for cand in enemies:
                        if cand.get("hp", 0) > 0 and not cand.get("is_eye") and not is_enemy_dead_pre_attack(cand, cur_accel, sim_node=sim_node):
                            sh_t = cand
                            break
                if sh_t is None:
                    break
                st["t_en"] = sh_t
            hit_list = [sh_t]
        else:
            if not any(hen.get("hp", 0) > 0 for hen in enemies):
                break
            if cur_t is not None and cur_t.get("hp", 0) > 0:
                sh_t = cur_t
                hit_list = [sh_t]
            else:
                sh_t = None
                hit_list = []

        vigor_bonus = get_player_status_amount(player, "VIGOR") if (player and not st["vigor_used"]) else 0
        st["vigor_used"] = True
        pen_double = (st["pen_nib"] == 9)
        if st["pen_nib"] == 9:
            st["pen_nib"] = 0
            st["pen_nib_consumed"] = True
        elif st["pen_nib"] >= 0:
            st["pen_nib"] += 1
        if st["rage"] > 0:
            st["blk"] += st["rage"]
            st["orichalcum"] = False

        pb_bonus = (init_pb + pb_delta) if not st.get("shiv_played_this_turn", False) else 0
        st["shiv_played_this_turn"] = True
        leth_amt = int(st.get("lethality_amt", 0))
        if leth_amt > 0:
            st["lethality_amt"] = 0

        base_shiv_card_dmg = 6 if shiv_upg else 4
        base_hit = max(0, base_shiv_card_dmg + init_str + st["str"] + init_acc + st["accuracy_delta"] + vigor_bonus + pb_bonus)
        for hen in hit_list:
            vuln_m = _calc_vuln_mult(hen["vuln"] > 0, cruelty_pct, int(hen.get("debilitate") or 0) > 0)
            track_m = (1.0 + track_pct / 100.0) if (track_pct > 0 and hen["weak"] > 0) else 1.0
            slow_m = (1.0 + 0.10 * int(hen.get("slow") or 0)) if hen.get("has_slow") else 1.0
            d_shiv = int(base_hit * p_weak_m * vuln_m * track_m * slow_m)
            if pen_double:
                d_shiv *= 2
            if leth_amt > 0:
                d_shiv = int(d_shiv * (1.0 + leth_amt / 100.0))
            st["_apply_sim_damage_to_enemy"](hen, d_shiv, hits=1, blockable=True, is_powered_attack=True)
            if applies_weak > 0 and hen.get("hp", 0) > 0:
                if hen.get("artifact", 0) > 0:
                    hen["artifact"] -= 1
                else:
                    hen["weak"] = int(hen.get("weak") or 0) + applies_weak
            if hen.get("thorns", 0) > 0:
                th_dmg = int(hen["thorns"])
                st["thorns"] += th_dmg
                blk_abs = min(st["blk"], th_dmg)
                st["blk"] -= blk_abs
                unblk_th = th_dmg - blk_abs
                if unblk_th > 0:
                    if st["hp"] - (st["self_hp"] + st["self_dmg_unblk"] + unblk_th) <= 0:
                        return generated_steps, shivs_played, True
                    st["self_dmg_unblk"] += unblk_th
            if hen.get("personal_hive", 0) > 0:
                st["dazed_added"] += int(hen["personal_hive"])
            h_pre_imp = hen.get("impaled", 0)
            if h_pre_imp > 0:
                h_new_imp = max(0, h_pre_imp - 1)
                h_disl = ((h_pre_imp + 2) // 3) - ((h_new_imp + 2) // 3)
                hen["impaled"] = h_new_imp
                if h_disl > 0:
                    if st["arrows"] is not None:
                        st["arrows"] += h_disl
                    if st["yah_pending"] > 0:
                        st["rem_e"] += st["yah_pending"]
                        st["yah_pending"] = 0

        st["attacks_played"] += 1
        st["exhausted"] = int(st.get("exhausted", 0)) + 1
        _sh_fnp = int(st.get("fnp_total", 0))
        if _sh_fnp > 0:
            st["blk"] += _sh_fnp * int(st.get("sm_inc", 1))
            st["orichalcum"] = False
        _sh_de = int(st.get("de_total", 0))
        if _sh_de > 0:
            st["util"] += min(8.0, 4.5 * _sh_de)
        if st.get("tender_active", False):
            st["str"] -= 1
            st["dex"] -= 1
        if st.get("afterimage", 0) > 0:
            st["blk"] += int(st["afterimage"]) * int(st.get("sm_inc", 1))
            st["orichalcum"] = False
        if st.get("relic_hooks_on", False):
            if st.get("has_daughter_of_the_wind", False):
                st["blk"] += 1
                st["orichalcum"] = False
            if st.get("has_helical_dart", False):
                st["dex"] += 1
        if (st.get("atk3_relic_init", 0) + (st["attacks_played"] - int(st.get("init_attacks_played", 0)))) % 3 == 0:
            if player_has_relic(player, "SHURIKEN"):
                st["str"] += 1
                st["util"] += 9.0
            if player_has_relic(player, "KUNAI"):
                st["dex"] += 1
                st["util"] += 9.0
            if player_has_relic(player, "ORNAMENTAL_FAN"):
                st["blk"] += 4 * int(st.get("sm_inc", 1))
                st["orichalcum"] = False
        for hen_wp in enemies:
            if hen_wp.get("hp", 0) > 0 and hen_wp.get("withering_presence", 0) > 0:
                hen_wp["withering_presence"] -= 1
                if hen_wp["withering_presence"] <= 0:
                    hen_wp["withering_presence"] = 6
                    st["withers_spawned"] = int(st.get("withers_spawned", 0)) + 1
        for hen_sl in enemies:
            if hen_sl.get("hp", 0) > 0 and hen_sl.get("has_slow"):
                hen_sl["slow"] = int(hen_sl.get("slow") or 0) + 1
        if st["kusa_cnt"] >= 0:
            if st["kusa_cnt"] == 2:
                tgt_kusa = sh_t or (hit_list[0] if hit_list else next((e for e in enemies if e.get("hp", 0) > 0), None))
                if tgt_kusa is not None:
                    st["_apply_sim_damage_to_enemy"](tgt_kusa, 6, hits=1, blockable=True)
                st["kusa_cnt"] = 0
            else:
                st["kusa_cnt"] += 1
        if st["nunchaku_init"] >= 0 and (st["nunchaku_init"] + (st["attacks_played"] - int(st.get("init_attacks_played", 0)))) % 10 == 0:
            st["rem_e"] += 1

        st["resolve_deaths_fn"]()
        for hen in enemies:
            if hen and hen.get("hp", 0) <= 0 and hen.get("impaled", 0) > 0:
                rem_arr = (hen["impaled"] + 2) // 3
                hen["impaled"] = 0
                if st["arrows"] is not None:
                    st["arrows"] += rem_arr

        if emit_steps:
            sh_name = "Shiv+" if shiv_upg else "Shiv"
            generated_steps.append({
                "action": "play_card",
                "card_id": "SHIV",
                "name": sh_name,
                "upgraded": bool(shiv_upg),
                "enchantment": None,
                "current_cost": 0,
                "target_id": None if new_fan_of_knives else sh_t["id"],
                "label": sh_name if new_fan_of_knives else f"{sh_name}->{sh_t['name']}",
            })
        shivs_played += 1

    return generated_steps, shivs_played, False


def _simulate_shiv_generation_in_beam(
    shiv_spec: Tuple[int, bool, bool, int],
    new_fan_of_knives: bool,
    post_play_hand_count: int,
    next_plays_cap: Optional[int],
    st: Dict[str, Any],
    applies_weak: int = 0,
) -> Tuple[List[Dict[str, Any]], int, int, bool]:
    """
    Simulates spawned Shivs inside beam search: enforces 10-card hand cap,
    re-targets or halts on death, ticks relics/powers, and emits SHIV play_card steps.
    Returns (generated_steps, actual_shivs_added, shivs_played, pruned_by_thorns).
    """
    spawn_count, shiv_upg, _, disc_space = shiv_spec
    space_hand = max(0, post_play_hand_count - min(post_play_hand_count, disc_space))
    actual_shivs_added = min(spawn_count, max(0, 10 - space_hand))
    overflow_cnt = max(0, spawn_count - actual_shivs_added)
    if overflow_cnt > 0:
        st["util"] -= overflow_cnt * 18.0
    generated_steps, shivs_played, pruned_by_thorns = _simulate_shiv_plays_in_beam(
        shiv_upgrades_seq=[bool(shiv_upg)] * actual_shivs_added,
        new_fan_of_knives=new_fan_of_knives,
        next_plays_cap=next_plays_cap,
        st=st,
        emit_steps=True,
        applies_weak=applies_weak,
        allow_retarget=True,
    )
    return generated_steps, actual_shivs_added, shivs_played, pruned_by_thorns


def _expand_sim_beam_candidates(
    sim: Dict[str, Any],
    playable_cards: List[Dict[str, Any]],
    ctx: Dict[str, Any],
    helpers: Dict[str, Any],
) -> List[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []

    beam_width = ctx.get("beam_width", 3)
    max_depth = ctx.get("max_depth", 4)
    has_enrage_active = ctx.get("has_enrage_active", False)
    init_enemies = ctx.get("init_enemies", [])
    cand_target_indices = ctx.get("cand_target_indices", [])
    can_zero_dmg_stall = ctx.get("can_zero_dmg_stall", False)
    hp = ctx.get("hp", 80)
    max_hp = ctx.get("max_hp", 80)
    hp_pct = ctx.get("hp_pct", 1.0)
    accel_amt = ctx.get("accel_amt", 0)
    acceptable_chip = ctx.get("acceptable_chip", 2)
    card_sieves = ctx.get("card_sieves", {})
    card_jit_map = ctx.get("card_jit_map", {})
    harvest_ctx = ctx.get("harvest_ctx", {})
    draw_pile_cards = ctx.get("draw_pile_cards", [])
    has_high_star_in_draw = ctx.get("has_high_star_in_draw", False)
    draw_pile_def_density = ctx.get("draw_pile_def_density", 0.0)
    expected_next_turn_draw_dmg = ctx.get("expected_next_turn_draw_dmg", 0)
    init_raw_block = ctx.get("init_raw_block", 0)
    init_facing = ctx.get("init_facing", "front")
    init_stretch = ctx.get("init_stretch", 0)
    init_vambrace = ctx.get("init_vambrace", False)
    init_orichalcum_active = ctx.get("init_orichalcum_active", False)
    init_raw_threat_sum = ctx.get("init_raw_threat_sum", 0)
    cruelty_pct = ctx.get("cruelty_pct", 0.0)
    has_debuff_in_deck = ctx.get("has_debuff_in_deck", False)
    resolved_bucket = ctx.get("resolved_bucket", "")
    init_unplayable_all = ctx.get("init_unplayable_all", 0)
    init_unplayable_non_atk = ctx.get("init_unplayable_non_atk", 0)
    _has_finisher = ctx.get("_has_finisher", False)
    max_cards_to_play = ctx.get("max_cards_to_play")
    hand = ctx.get("hand", [])
    player = ctx.get("player", {})
    alive_enemies = ctx.get("alive_enemies", [])
    orbs = ctx.get("orbs", [])
    init_melodies_bs = ctx.get("init_melodies_bs", frozenset())
    exact_melodies_bs = ctx.get("exact_melodies_bs", False)
    init_melody_count_bs = ctx.get("init_melody_count_bs", 0)
    track_arrows_bs = ctx.get("track_arrows_bs", False)
    begone_skip = ctx.get("begone_skip", False)
    init_unblk = ctx.get("init_unblk", 0)
    init_accuracy = ctx.get("init_accuracy", 0)
    init_phantom_blades = int(ctx.get("init_phantom_blades", 0))
    init_shiv_played_this_turn = bool(ctx.get("init_shiv_played_this_turn", False))
    nunchaku_init = ctx.get("nunchaku_init", 0)
    pen_nib_baked_in = ctx.get("pen_nib_baked_in", False)
    gigantification_baked_in = ctx.get("gigantification_baked_in", False)
    has_bound_in_hand = ctx.get("has_bound_in_hand", False)
    violent_chord_amt_bs = ctx.get("violent_chord_amt_bs", 0)
    tender_amt_bs = get_player_status_amount(player, "TENDER") if player else 0
    init_parry_amt = get_player_status_amount(player, "PARRY") if player else 0
    init_shadowmeld_mult = 2 ** min(4, get_player_status_amount(player, "SHADOWMELD")) if player else 1
    has_split_or_respawn = ctx.get("has_split_or_respawn", False)
    atk3_relic_init = int(ctx.get("atk3_relic_init", 0))
    init_attacks_played_bs = int(ctx.get("init_attacks_played", 0))
    wither_spawn_dmg = int(ctx.get("wither_spawn_dmg", 3))
    has_krane_bs = ctx.get("has_krane", False)
    weak_mult_bs = 0.60 if has_krane_bs else 0.75
    relic_hooks_on = bool(ctx.get("relic_hooks_on", True))
    p0_on = bool(ctx.get("p0_mechanics_on", True))
    phase3_on = bool(ctx.get("phase3_mech_on", True))
    has_smoggy_bs = bool(ctx.get("has_smoggy", False))
    init_vf_free_rem_bs = int(ctx.get("init_vf_free_rem", 0))
    is_final_boss_bs = bool(ctx.get("is_final_boss", False))
    has_eidolon_in_hand_bs = p0_on and bool(ctx.get("has_eidolon_in_hand", False))
    init_hand_skills_cnt = int(ctx.get("init_hand_skills_cnt", 0))
    unplayable_hand_skills_cnt = int(ctx.get("unplayable_hand_skills_cnt", 0))
    init_exhaust_pile_cnt = int(ctx.get("init_exhaust_pile_cnt", 0))
    init_exhausted_this_turn = int(ctx.get("init_exhausted_this_turn", 0))
    has_gremlin_horn_bs = relic_hooks_on and bool(ctx.get("has_gremlin_horn", False))
    has_permafrost_bs = relic_hooks_on and bool(ctx.get("has_permafrost", False))
    has_daughter_of_the_wind_bs = relic_hooks_on and bool(ctx.get("has_daughter_of_the_wind", False))
    has_helical_dart_bs = relic_hooks_on and bool(ctx.get("has_helical_dart", False))
    has_lost_wisp_bs = relic_hooks_on and bool(ctx.get("has_lost_wisp", False))
    has_game_piece_bs = relic_hooks_on and bool(ctx.get("has_game_piece", False))
    has_mummified_hand_bs = relic_hooks_on and bool(ctx.get("has_mummified_hand", False))
    has_tingsha_bs = relic_hooks_on and bool(ctx.get("has_tingsha", False))
    has_tough_bandages_bs = relic_hooks_on and bool(ctx.get("has_tough_bandages", False))

    _apply_sim_damage_to_enemy = helpers["_apply_sim_damage_to_enemy"]
    _evaluate_tutor_candidates = helpers["_evaluate_tutor_candidates"]
    is_enemy_dead_pre_attack = helpers["is_enemy_dead_pre_attack"]
    is_enemy_doomed_post_attack = helpers["is_enemy_doomed_post_attack"]
    card_fast_meta = ctx.get("card_fast_meta")
    sly_discard_only_indices = ctx.get("sly_discard_only_indices") or frozenset()
    seen_sigs_in_node = set()
    for r_pos, c_idx in enumerate(sim["remaining"]):
        if c_idx in sly_discard_only_indices:
            continue
        if card_fast_meta and c_idx < len(card_fast_meta):
            cm = card_fast_meta[c_idx]
            c_sig = cm.get("sig")
            if c_sig in seen_sigs_in_node:
                continue
            seen_sigs_in_node.add(c_sig)
            card = cm["card"]
            cid = cm["id"]
            ctype = cm["type"]
            is_upg = cm["is_upg"]
            desc = cm["desc"]
            desc_low = cm["desc_low"]
            norm_cid_pre = cm["norm_id"]
        else:
            card = playable_cards[c_idx]
            cid = card.get("id", "").upper()
            ctype = card.get("type", "")
            is_upg = bool(card.get("is_upgraded", False))
            desc = (card.get("description") or "")
            desc_low = desc.lower()
            norm_cid_pre = _norm_card_id(cid)
            c_ench = str(card.get("enchantments") or card.get("enchantment") or "")
            c_tgt = str(card.get("target") or card.get("target_type") or "")
            c_star_cost = get_card_star_cost(card)
            c_replay = get_card_replay_count(card)
            c_cost_turn = card.get("cost_for_turn")
            kw_list = card.get("keywords")
            c_kw = tuple(sorted(str(k) for k in kw_list)) if isinstance(kw_list, (list, tuple)) else ()
            c_sig = (
                norm_cid_pre,
                card.get("cost"),
                c_star_cost,
                is_upg,
                c_ench,
                _get_card_enchantment_amount(card, default=0),
                str(card.get("enchantment_status") or ""),
                str(card.get("affliction") or ""),
                c_tgt,
                c_replay,
                c_cost_turn,
                c_kw,
                bool(_is_bound_card(card)),
                desc,
            )
            if c_sig in seen_sigs_in_node:
                continue
            seen_sigs_in_node.add(c_sig)

        # Bug B (sts2.dll SmoggyPower.cs): Playing a Skill afflicts all Skills with Smog (BlockedByHook).
        _c_aff_up = str(card.get("affliction") or "").upper().replace("AFFLICTION.", "").strip()
        if _c_aff_up == "SMOG":
            continue
        if has_smoggy_bs and ctype == "Skill" and sim.get("smoggy_skill_locked", False):
            continue

        # Bug G (sts2.dll VoidFormPower.cs): First `Amount` plays per turn are 0 Energy & 0 Stars;
        # once `vf_free_rem` reaches 0 mid-turn, restore canonical base costs instead of treating all cards as 0-cost!
        _vf_rem_now = int(sim.get("vf_free_rem") or 0)
        if _vf_rem_now > 0:
            c_cost = 0
            s_cost = 0
        else:
            if init_vf_free_rem_bs > 0 and get_card_energy_cost(card, sim["energy"]) == 0 and get_card_star_cost(card) == 0:
                c_cost, s_cost = _resolve_void_form_base_costs(card, sim["energy"])
            else:
                c_cost = get_card_energy_cost(card, sim["energy"])
                s_cost = sim["stars"] if _is_x_star_card(card) else get_card_star_cost(card)
            if norm_cid_pre == "CODA":
                c_cost = max(0, c_cost - 2 * int(sim.get("new_melodies_cnt") or 0))
            elif (norm_cid_pre == "CHO_LIMBS" or "if you have a wah or ki" in desc_low) and (sim.get("melodies", frozenset()) & {"WAH", "KI"}) and not (init_melodies_bs & {"WAH", "KI"}):
                c_cost = max(0, c_cost - 2)
            elif norm_cid_pre == "PINPOINT" or ("costs 1 less" in desc_low and "for each skill played this turn" in desc_low):
                c_cost = max(0, c_cost - int(sim.get("skills_played_this_turn") or 0))
            elif norm_cid_pre == "FLATTEN" and int(sim.get("osty_attacks_this_turn") or 0) > 0:
                c_cost = 0
            elif p0_on and norm_cid_pre == "BANSHEES_CRY" and int(sim.get("ethereals_played_delta") or 0) > 0:
                c_cost = max(0, c_cost - 2 * int(sim.get("ethereals_played_delta") or 0))
            if str(card.get("cost", "")).upper() != "X":
                _atk_disc_c = int(sim.get("atk_cost_delta") or 0) if ctype == "Attack" else 0
                c_cost = 0 if sim["free_hand"] else max(0, c_cost + sim["turn_cost_delta"] + _atk_disc_c)
        if c_cost > sim["energy"] or s_cost > sim["stars"]:
            continue
        if _is_x_cost_card(card) and _card_effective_x_yield(card, sim["energy"], player) <= 0:
            continue
        if _is_x_star_card(card) and sim["stars"] <= 0:
            continue

        # Respect card-specific safety filters
        if "(hits 0 times)" in desc_low:
            if cid == "RADIATE":
                if sim["stars_gained_this_turn"] <= 0:
                    continue
            elif cid == "BARRAGE":
                if not sim["orbs"]:
                    continue
            elif _is_finisher_card(cid, desc_low):
                if sim["attacks_played_this_turn"] <= 0:
                    continue
            else:
                continue
        elif _is_finisher_card(cid, desc_low):
            _m_dh = _RE_DYN_HITS.search(desc_low) if "(hits" in desc_low else None
            if (int(_m_dh.group(1)) if _m_dh else 0) + sim["attacks_played_this_turn"] <= 0:
                continue
        if is_osty_attack(card) or "if osty is alive" in desc_low:
            if not sim["osty_alive"]:
                continue
        if sim.get("bound_played", False) and _is_bound_card(card):
            continue
        if track_arrows_bs and _card_shoots_arrow(card) and (sim.get("arrows") is not None and sim["arrows"] <= 0):
            continue
        if cid == "BEGONE" and begone_skip:
            continue
        if "SECOND_WIND" in cid:
            other_non_atks = sum(
                1 for idx2 in sim["remaining"]
                if idx2 != c_idx and playable_cards[idx2].get("type") != "Attack"
            )
            unplayable_non_atk = sim.get("unplayable_non_atk_cnt", init_unplayable_non_atk)
            if other_non_atks + unplayable_non_atk == 0:
                continue
        if cid == "SLEIGHT_OF_FLESH" and not has_debuff_in_deck:
            continue
        if cid in ["DUALCAST", "MULTI_CAST", "QUADCAST", "SYNCHRONIZE"] and not sim["orbs"]:
            continue
        if cid in ["ACCELERANT", "BUBBLE_BUBBLE", "MIRAGE"] and not any(en["poison"] > 0 for en in sim["enemies"]):
            if cid == "ACCELERANT":
                _has_future_poison = (
                    get_player_status_amount(player, "NOXIOUS_FUMES") > 0
                    or any(
                        "poison" in str(fc.get("id") or "").lower()
                        or "poison" in str(fc.get("description") or "").lower()
                        for _pile in (hand, player.get("draw_pile") or (), player.get("discard_pile") or (), player.get("deck") or ())
                        for fc in _pile
                        if isinstance(fc, dict)
                    )
                )
                if not _has_future_poison:
                    continue
            elif cid == "BUBBLE_BUBBLE":
                _bb_enables_synergy = (
                    int(sim.get("afterimage", 0)) > 0
                    or player_has_relic(player, "LETTER_OPENER")
                    or any(
                        _norm_card_id(playable_cards[idx2].get("id")) == "PINPOINT"
                        or "for each skill played this turn" in (playable_cards[idx2].get("description") or "").lower()
                        for idx2 in sim["remaining"]
                        if idx2 != c_idx
                    )
                )
                if not _bb_enables_synergy:
                    continue
            else:
                continue
        if "HAVOC" in cid and c_cost > 0:
            continue
        if norm_cid_pre == "HAVOC" and c_cost == 0:
            if "draw_pile" in player and not player.get("draw_pile") and not player.get("discard_pile"):
                continue
        tutor_mode_bs = _detect_draw_pile_tutor_mode(card)
        if tutor_mode_bs is not None and "draw_pile" in player:
            if len(sim["remaining"]) + init_unplayable_all >= 10:
                continue
            _dp_cards_bs = list(player.get("draw_pile") or [])
            _sim_after_tutor_cost = dict(sim, energy=max(0, sim["energy"] - c_cost), stars=max(0, sim["stars"] - s_cost))
            _tut_cnt, _tut_best, _ = _evaluate_tutor_candidates(
                tutor_mode_bs, _dp_cards_bs, _sim_after_tutor_cost, player, alive_enemies, orbs=orbs
            )
            if _tut_cnt == 0:
                continue
        else:
            _tut_cnt, _tut_best = 0, 0.0
        if ctype in ["Status", "Curse"] and norm_cid_pre not in ["BECKON", "TOXIC"]:
            if "take " in desc_low or "lose " in desc_low:
                continue

        # Determine target indices to branch on (Self non-AoE Shiv generators also branch over attack targets!)
        is_targeted = card.get("target_type") == "AnyEnemy"
        shiv_spec_pre = _get_shiv_generator_spec(card, desc_low=desc_low)
        is_shiv_targeted = bool(shiv_spec_pre is not None and not (sim.get("fan_of_knives", False) or shiv_spec_pre[2]))
        has_eot_hazard_bs = bool(sim.get("bad_statuses"))
        cur_accel_pre = accel_amt + sim["bonus_accel"]
        has_live_minion_threat = any(
            oe.get("is_minion")
            and oe.get("hp", 0) > 0
            and not is_enemy_dead_pre_attack(oe, cur_accel_pre, sim_node=sim)
            and _compute_sim_enemy_threat(oe, sim, player, weak_mult_bs) > 0
            for oe in sim["enemies"]
        )
        if is_targeted or is_shiv_targeted:
            _is_harvest_bs_pre = (norm_cid_pre in _HARVEST_CARD_IDS)
            def _can_target_en_bs(en_obj):
                if en_obj.get("hp", 0) <= 0:
                    return False
                if not is_enemy_dead_pre_attack(en_obj, cur_accel_pre, sim_node=sim):
                    return True
                if _is_harvest_bs_pre and not en_obj.get("is_minion"):
                    return True
                return (not en_obj.get("is_minion")) and has_live_minion_threat and (ctype == "Attack" or norm_cid_pre == "KNIFE_TRAP")

            t_indices = [
                i for i in cand_target_indices
                if _can_target_en_bs(sim["enemies"][i])
            ]
            if not t_indices:
                t_indices = [
                    i for i, en in enumerate(sim["enemies"])
                    if not en["is_eye"] and _can_target_en_bs(en)
                ]
            if not t_indices and (has_eot_hazard_bs or (is_shiv_targeted and is_block_card(card))):
                t_indices = [0]
            if has_live_minion_threat and (ctype == "Attack" or norm_cid_pre == "KNIFE_TRAP"):
                for _mi, _men in enumerate(sim["enemies"]):
                    if _men.get("hp", 0) > 0 and (not _men.get("is_minion")) and _mi not in t_indices:
                        t_indices.append(_mi)
        else:
            alive_cand = [
                i for i in cand_target_indices
                if sim["enemies"][i].get("hp", 0) > 0 and not is_enemy_dead_pre_attack(sim["enemies"][i], cur_accel_pre, sim_node=sim)
            ]
            if not alive_cand:
                alive_cand = [
                    i for i, en in enumerate(sim["enemies"])
                    if en.get("hp", 0) > 0 and not is_enemy_dead_pre_attack(en, cur_accel_pre, sim_node=sim)
                ]
            if not alive_cand:
                if (
                    not has_split_or_respawn
                    and not has_eot_hazard_bs
                    and (ctype == "Attack" or (shiv_spec_pre is not None and not is_block_card(card)))
                ):
                    t_indices = []
                else:
                    alive_cand = [0]
                    t_indices = [alive_cand[0]]
            else:
                t_indices = [alive_cand[0]]

        for t_idx in t_indices:
            target_en = sim["enemies"][t_idx]
            cur_accel = accel_amt + sim["bonus_accel"]
            allow_leader_direct_kill = (
                (not target_en.get("is_minion"))
                and target_en.get("hp", 0) > 0
                and (
                    (has_live_minion_threat and (ctype == "Attack" or norm_cid_pre == "KNIFE_TRAP"))
                    or (norm_cid_pre in _HARVEST_CARD_IDS)
                )
            )
            if is_targeted and is_enemy_dead_pre_attack(target_en, cur_accel, sim_node=sim) and not (has_eot_hazard_bs and is_block_card(card)) and not allow_leader_direct_kill:
                continue
            if is_targeted and target_en["is_eye"] and (c_cost > 0 or s_cost > 0):
                continue

            # Clone state
            sieve_info = card_sieves[c_idx]
            jit = card_jit_map[c_idx]
            norm_cid = _norm_card_id(cid)
            new_enemies = [dict(en) for en in sim["enemies"]]
            t_en = new_enemies[t_idx]
            pre_card_alive_ids = {hen["id"] for hen in new_enemies if hen["hp"] > 0}
            pre_card_alive_non_minions = {
                hen["id"]
                for hen in new_enemies
                if not hen["is_minion"] and hen["hp"] > 0
            }
            new_facing = sim.get("facing")
            if is_targeted and new_facing in ("left", "right") and t_en.get("back_side") in ("left", "right"):
                new_facing = t_en["back_side"]
            crab_rage_triggered_ids = set()
            gremlin_horn_kills = 0

            def _resolve_enemy_deaths_post_dmg():
                nonlocal new_facing, gremlin_horn_kills
                newly_dead = [
                    hen["id"] for hen in new_enemies
                    if hen["id"] in pre_card_alive_ids
                    and hen["id"] not in crab_rage_triggered_ids
                    and hen["hp"] <= 0
                ]
                if newly_dead:
                    crab_rage_triggered_ids.update(newly_dead)
                    if has_gremlin_horn_bs:
                        gremlin_horn_kills += len(newly_dead)
                    for oe in new_enemies:
                        if oe["hp"] > 0 and oe.get("crab_rage"):
                            oe["block"] += 99
                            oe["str_up"] = int(oe.get("str_up", 0)) + 6
                            oe["crab_rage"] = False
                    if new_facing in ("left", "right"):
                        rem_sides = {
                            oe.get("back_side") for oe in new_enemies
                            if oe["hp"] > 0 and oe.get("back_side") in ("left", "right")
                        }
                        if len(rem_sides) == 1:
                            new_facing = next(iter(rem_sides))
            for hen in new_enemies:
                if hen.get("strangle", 0) > 0:
                    _apply_sim_damage_to_enemy(hen, hen["strangle"], hits=1, blockable=False)
            replay_mult = 1 + get_card_replay_count(card)
            new_burst_charges = int(sim.get("burst_charges") or 0)
            _burst_doubled_card = False
            if ctype == "Skill" and norm_cid != "BURST" and new_burst_charges > 0:
                replay_mult *= 2
                new_burst_charges -= 1
                _burst_doubled_card = True
            if norm_cid == "BURST":
                new_burst_charges += (2 if is_upg else 1) * replay_mult
            # KiVersePower (STS2 v0.115.0 IL): additive +1 play on next 1(2) Wah or Cho card(s), persists across turns.
            new_ki_verse_charges = int(sim.get("ki_verse_charges") or 0)
            _pre_kv_mult = replay_mult
            _kv_mels = _card_melodies(card)
            if ("WAH" in _kv_mels or "CHO" in _kv_mels) and norm_cid != "KI_VERSE" and new_ki_verse_charges > 0:
                replay_mult += 1
                new_ki_verse_charges -= 1
            if norm_cid == "KI_VERSE":
                new_ki_verse_charges += (2 if is_upg else 1) * replay_mult
            # DuplicationPower (STS2 v0.115.0 IL, Duplicator potion): additive +1 play on next card played this turn.
            new_duplication_charges = int(sim.get("duplication_charges") or 0)
            if new_duplication_charges > 0:
                replay_mult += 1
                new_duplication_charges -= 1
            # OneTwoPunchPower (STS2 v0.115.0 IL): additive +1 play on next 1(2) Attack(s) played this turn.
            new_otp_charges = int(sim.get("one_two_punch_charges") or 0)
            if p0_on and ctype == "Attack" and new_otp_charges > 0:
                replay_mult += 1
                new_otp_charges -= 1
            if p0_on and norm_cid == "ONE_TWO_PUNCH":
                new_otp_charges += (2 if is_upg else 1) * replay_mult
            new_intangible_delta = int(sim.get("intangible_delta") or 0)
            new_heal_gained = int(sim.get("heal_gained") or 0)
            new_discard_delta = int(sim.get("discard_delta") or 0)
            new_souls_exh_delta = int(sim.get("souls_exhausted_delta") or 0)
            new_ethereals_played_delta = int(sim.get("ethereals_played_delta") or 0)
            new_exhaust_ethereals = tuple(sim.get("exhaust_ethereals") or ())
            new_meta_gain = float(sim.get("meta_gain") or 0.0)
            new_show_off_active = bool(sim.get("show_off_active", False))
            new_brightest_used = int(sim.get("brightest_used") or 0)
            rem_e = 0 if str(card.get("cost", "")).upper() == "X" else (sim["energy"] - c_cost)
            # OrbitPower (STS2 v0.115.0 IL): gain +Amount Energy every 4 Energy spent AFTER Orbit is active.
            new_orbit_amt = int(sim.get("orbit_amt") or 0)
            new_orbit_energy_spent = int(sim.get("orbit_energy_spent") or 0)
            _e_spent_orbit = max(0, int(sim["energy"]) - rem_e)
            if new_orbit_amt > 0 and _e_spent_orbit > 0:
                _o_trigs = ((new_orbit_energy_spent + _e_spent_orbit) // 4) - (new_orbit_energy_spent // 4)
                if _o_trigs > 0:
                    rem_e += new_orbit_amt * _o_trigs
                new_orbit_energy_spent += _e_spent_orbit
            if norm_cid == "ORBIT":
                new_orbit_amt += 1 * replay_mult
            # SubroutinePower (STS2 v0.115.0): whenever you play a Power, gain +Amount Energy.
            new_subroutine_amt = int(sim.get("subroutine_amt") or 0)
            if ctype == "Power" and new_subroutine_amt > 0:
                rem_e += new_subroutine_amt
            if norm_cid == "SUBROUTINE":
                new_subroutine_amt += 1 * replay_mult
            new_reflect_turns = int(sim.get("reflect_turns") or 0)
            if norm_cid == "REFLECT":
                new_reflect_turns += 1 * replay_mult
            rem_s = sim["stars"] - s_cost
            new_blk = sim["block"]
            new_orichalcum = sim["orichalcum_active"]
            new_permafrost_ready = bool(sim.get("permafrost_ready", False))
            new_tuning_fork_cnt = int(sim.get("tuning_fork_cnt", -1))
            new_iron_club_cnt = int(sim.get("iron_club_cnt", -1))
            new_galactic_dust_cnt = int(sim.get("galactic_dust_cnt", -1))
            new_cards_played_bs = int(sim.get("cards_played_this_turn", 0)) + replay_mult
            new_unmovable = sim["unmovable_ready"]
            new_colossus = sim["colossus"] or (cid == "COLOSSUS")
            new_str = sim["str"]
            new_dex = sim["dex"]
            new_focus = sim["focus"]
            new_rage = sim["rage"]
            new_vigor_used = sim["vigor_used"]
            new_osty = sim["osty_bonus"]
            new_sic = sim["sic_em"]
            new_accel = sim["bonus_accel"]
            new_self_hp = sim["self_hp_loss"]
            new_self_dmg_unblk = int(sim.get("self_dmg_unblk", 0))
            new_thorns = sim["thorns_taken"]
            new_dazed_added = int(sim.get("dazed_added", 0))
            new_str_down = dict(sim["str_down"])
            _has_skill_enrage_enemy = any(
                (hen.get("enrage", 0) > 0 or float(hen.get("skill_enrage_dmg", 0.0) or 0.0) > 0.0)
                for hen in sim["enemies"]
                if hen.get("hp", 0) > 0
            )
            _needs_block_for_thorns = (
                sim.get("thorns_taken", 0) > 0
                and ("block" in desc_low or is_block_card(card))
            )
            _is_temp_mit_exh = _is_pure_temp_mitigation_exhaust_skill(card, player, sim)
            _cur_enemy_atk_threat = 0
            if _is_temp_mit_exh:
                _cur_enemy_atk_threat = sum(
                    _compute_sim_enemy_threat(hen, sim, player, weak_mult_bs)
                    for hen in sim["enemies"]
                    if hen.get("hp", 0) > 0 and not is_enemy_dead_pre_attack(hen, cur_accel, sim_node=sim)
                )
            _block_temp_mit_exhaust = (
                _is_temp_mit_exh
                and _cur_enemy_atk_threat <= 0
                and not _needs_block_for_thorns
            )
            if _block_temp_mit_exhaust:
                util = sim["utility_bonus"] + min(0.0, float(jit.get("utility_delta", 0.0))) - 50.0
            else:
                util = sim["utility_bonus"] + float(jit.get("utility_delta", 0.0))
                if _is_temp_mit_exh:
                    util -= 5.0 * replay_mult
            new_shadowmeld_mult = int(sim.get("shadowmeld_mult", init_shadowmeld_mult))
            _sm_inc = max(1, new_shadowmeld_mult // max(1, init_shadowmeld_mult))
            if int(sim.get("afterimage", 0)) > 0:
                new_blk += int(sim["afterimage"]) * replay_mult * _sm_inc
                new_orichalcum = False
            if norm_cid == "SHADOWMELD":
                # STS2 v0.115.0: Double your Block gain this turn (does not double existing Block).
                new_shadowmeld_mult = min(16, new_shadowmeld_mult * (2 ** replay_mult))
                _sm_inc = max(1, new_shadowmeld_mult // max(1, init_shadowmeld_mult))
            new_afterimage = int(sim.get("afterimage", 0))
            if norm_cid == "AFTERIMAGE" or (
                ctype == "Power"
                and norm_cid != "DANSE_MACABRE"
                and "whenever you play a card" in desc_low
                and "that costs" not in desc_low
                and "block" in desc_low
            ):
                m_ai = re.search(r"gain\s+(\d+)\s+block", desc_low)
                ai_val = int(m_ai.group(1)) if m_ai else 1
                new_afterimage += ai_val * replay_mult
            new_jit_proc_ticks = sim.get("jit_proc_ticks", 0)

            # Tactic 1: Information-First RNG card generation priority
            is_rng_gen = bool(sieve_info.get("creates_random_card"))
            if is_rng_gen and (
                ("from your discard" in desc_low and "shoot" in desc_low)
                or (norm_cid == "ARROW_STAB" and (not desc_low or "discard" in desc_low))
            ) and sim.get("arrows") is not None and int(sim.get("arrows") or 0) <= 0:
                is_rng_gen = False
            if is_rng_gen:
                base_rng_u = 16.0 * replay_mult
                if not sim.get("non_rng_ordinary_played", False):
                    util += base_rng_u + 18.0
                    new_rng_first_bonus = True
                else:
                    util += base_rng_u
                    new_rng_first_bonus = sim.get("rng_first_bonus", False)
                new_non_rng_ordinary_played = sim.get("non_rng_ordinary_played", False)
            else:
                new_rng_first_bonus = sim.get("rng_first_bonus", False)
                is_pure_free_accel = (
                    c_cost == 0
                    and any(w in desc_low for w in ("gain", "energy", "star"))
                    and not ("damage" in desc_low or "block" in desc_low)
                )
                new_non_rng_ordinary_played = sim.get("non_rng_ordinary_played", False) or (not is_pure_free_accel)

            # Tactic 4: Goopy block enchantment bonus (harvest stall window + always-on permanent scaling)
            if _card_has_goopy_enchant(card):
                if harvest_ctx.get("active"):
                    util += 25.0
                elif p0_on and not is_final_boss_bs:
                    util += 6.0
                if p0_on and not is_final_boss_bs:
                    new_meta_gain += 0.8

            # Unknown enemy Skill enrage status scalar, native ENRAGE, and VITAL_SPARK (Tainted)
            new_tainted_delta = int(sim.get("tainted_delta", 0))
            if ctype == "Skill":
                vital_amt_bs = 0
                for hen in new_enemies:
                    if hen.get("hp", 0) > 0:
                        if hen.get("enrage", 0) > 0:
                            hen["str_up"] = int(hen.get("str_up", 0)) + int(hen["enrage"]) * replay_mult
                        if hen.get("skill_enrage_dmg", 0.0) > 0:
                            hen["extra_threat"] = hen.get("extra_threat", 0.0) + hen["skill_enrage_dmg"] * replay_mult
                        vital_amt_bs += int(hen.get("vital_spark", 0) or 0)
                if vital_amt_bs > 0:
                    new_tainted_delta += vital_amt_bs * replay_mult
                elif "tainted" in desc_low:
                    m_tnt = re.search(r"gain\s+(\d+)\s+tainted", desc_low)
                    if m_tnt:
                        new_tainted_delta += int(m_tnt.group(1)) * replay_mult

            new_sandpit_delta = int(sim.get("sandpit_delta", 0))
            new_wither_penalty = float(sim.get("wither_penalty", 0.0))
            if ctx.get("withering_presence_opt_in") and ctx.get("has_withering_presence"):
                for hen in new_enemies:
                    _wp_cur = int(hen.get("withering_presence") or 0)
                    if hen.get("hp", 0) > 0 and _wp_cur > 0:
                        for _ in range(max(1, replay_mult)):
                            _wp_cur -= 1
                            if _wp_cur <= 0:
                                new_wither_penalty += 24.0
                                _wp_cur = 6
                            else:
                                new_wither_penalty += 3.5
                        hen["withering_presence"] = _wp_cur
            if norm_cid == "FRANTIC_ESCAPE" or "increase sandpit by" in desc_low:
                m_sp = re.search(r"increase\s+sandpit\s+by\s+(\d+)", desc_low)
                sp_gain = (int(m_sp.group(1)) if m_sp else 1) * replay_mult
                new_sandpit_delta += sp_gain
                live_sp = [
                    (en["sandpit"] + int(sim.get("sandpit_delta", 0)), int(en.get("hp") or 0) + int(en.get("block") or 0))
                    for en in new_enemies
                    if en.get("sandpit", 0) > 0 and not is_enemy_dead_pre_attack(en, cur_accel, sim_node=sim)
                ]
                if live_sp:
                    min_sp_rem, sp_ehp = min(live_sp, key=lambda x: x[0])
                    # Only one Frantic Escape exists in the deck (~3-4 turns to redraw): play proactively
                    # whenever The Insatiable cannot be killed before Sandpit expires.
                    if min_sp_rem <= 2 and sp_ehp > 40:
                        util += 180.0 * sp_gain
                    elif min_sp_rem == 2 and sp_ehp > 0:
                        util += 65.0 * sp_gain
                    elif min_sp_rem == 3 and sp_ehp > 95:
                        util += 75.0 * sp_gain
                    elif min_sp_rem == 4 and c_cost <= 1 and sp_ehp > 170:
                        util += 28.0 * sp_gain

            if cid == "UNMOVABLE":
                new_unmovable = True

            # Self HP loss on card play (explicit + JIT scalar)
            m_self = _RE_LOSE_HP.search(desc_low) if ("lose" in desc_low and "hp" in desc_low) else None
            is_eot_hand_hazard = (
                norm_cid in ("BECKON", "BAD_LUCK", "REGRET", "TOXIC")
                or "at the end of your turn" in desc_low
                or "if this is in your hand" in desc_low
            )
            if (m_self and ctype != "Power" and not is_eot_hand_hazard) or norm_cid in ["BLOODLETTING", "OFFERING", "HEMOKINESIS"]:
                loss_val = (int(m_self.group(1)) if m_self else (6 if norm_cid == "OFFERING" else (3 if norm_cid == "BLOODLETTING" else 2))) * replay_mult
                rem_hp_after_self = hp - (new_self_hp + new_self_dmg_unblk + loss_val)
                if rem_hp_after_self <= 0:
                    continue
                new_self_hp += loss_val
            jit_hp_loss = max(0, int(round(float(jit.get("self_hp_loss", 0.0))))) * replay_mult
            if jit_hp_loss > 0:
                rem_hp_after_self = hp - (new_self_hp + new_self_dmg_unblk + jit_hp_loss)
                if rem_hp_after_self <= 0:
                    continue
                new_self_hp += jit_hp_loss

            # Status card purging on play, discard, exhaust, or transform
            new_bad_statuses = list(sim["bad_statuses"])
            for _bs_i, _bs_tok in enumerate(new_bad_statuses):
                if _parse_bad_status_token(_bs_tok)[0] == norm_cid:
                    new_bad_statuses.pop(_bs_i)
                    break

            is_discard_hand_card = False
            disc_slots = 0
            purge_cnt = 0
            if "transform" in desc_low or cid == "BEGONE":
                purge_cnt = 1
            elif "discard your hand" in desc_low or cid == "CALCULATED_GAMBLE":
                is_discard_hand_card = True
                disc_slots = len(sim["remaining"]) + len(new_bad_statuses)
            elif cid in ["SURVIVOR", "DAGGER_THROW", "PREPARED", "ACROBATICS"]:
                is_discard_hand_card = True
                disc_slots = (2 if (cid == "PREPARED" and is_upg) else 1) * replay_mult
            elif ("exhaust" in desc_low and "hand" in desc_low and _RE_EXHAUST_HAND.search(desc_low)) or cid in ["SECOND_WIND", "FIEND_FIRE"]:
                purge_cnt = len(new_bad_statuses)
            elif "exhaust" in desc_low and ctype == "Skill":
                if cid in ["BURNING_PACT", "TRUE_GRIT", "PURITY"]:
                    m_exh = _RE_EXHAUST_N.search(desc_low)
                    purge_cnt = int(m_exh.group(1)) if m_exh else (3 if cid == "PURITY" else 1)
            else:
                clean_desc = _RE_DISC_CLEAN.sub("", desc_low) if "discard" in desc_low else desc_low
                m_disc_hand = _RE_DISC_HAND.search(clean_desc) if "discard" in clean_desc else None
                if m_disc_hand:
                    cnt_val = m_disc_hand.group(1) or m_disc_hand.group(2)
                    is_discard_hand_card = True
                    disc_slots = (int(cnt_val) if cnt_val else 1) * replay_mult

            def _purge_bad_statuses_list(bs_list, cnt):
                priority_purge = ["BAD_LUCK", "BECKON", "REGRET", "DISINTEGRATION", "TOXIC", "BURN", "DECAY", "INFECTION", "WITHER"]
                rem_c = cnt
                for p_id in priority_purge:
                    while rem_c > 0:
                        hit_i = next((_i for _i, _t in enumerate(bs_list) if _parse_bad_status_token(_t)[0] == p_id), -1)
                        if hit_i < 0:
                            break
                        bs_list.pop(hit_i)
                        rem_c -= 1
                while rem_c > 0 and bs_list:
                    bs_list.pop(0)
                    rem_c -= 1
                return rem_c

            if purge_cnt > 0 and new_bad_statuses:
                _purge_bad_statuses_list(new_bad_statuses, purge_cnt)

            new_bad_statuses_tuple = tuple(new_bad_statuses)

            # Osty sacrifice, summon, or heal (e.g. Spur: Summon 3. Osty heals 5 HP.)
            pre_osty_alive_bs = bool(sim["osty_alive"])
            pre_osty_max_hp_bs = int(sim.get("osty_max_hp", sim["osty_hp"]))
            new_osty_hp = sim["osty_hp"]
            new_osty_max_hp = pre_osty_max_hp_bs
            new_osty_alive = pre_osty_alive_bs
            new_osty_sacrificed = bool(sim.get("osty_sacrificed", False))
            if "osty dies" in desc_low or "he dies" in desc_low or cid in ["BONE_SHARDS", "SACRIFICE"]:
                new_osty_alive = False
                new_osty_hp = 0
                new_osty_max_hp = 0
                new_osty_sacrificed = True

            m_sum = _RE_SUMMON_N.search(desc) if "summon" in desc_low else None
            sum_val = 0
            if m_sum and "next turn" not in desc_low and "whenever" not in desc_low:
                sum_val = int(m_sum.group(1))
            elif not m_sum and cid == "BODYGUARD":
                sum_val = 7 if is_upg else 5
            if sum_val > 0 and (str(card.get("cost", "")).upper() == "X" or cid == "DIRGE"):
                sum_val *= _effective_x_value(sim["energy"], player)
            if sum_val > 0:
                new_osty_alive = True
                new_osty_hp += sum_val * replay_mult
                new_osty_max_hp += sum_val * replay_mult
                new_osty += sum_val * replay_mult
            if new_osty_alive and "osty" in desc_low and "heal" in desc_low:
                m_oheal = re.search(r"osty\s+heals?\s+(\d+)\s+hp", desc_low)
                if m_oheal:
                    heal_amt = int(m_oheal.group(1)) * replay_mult
                    missing_osty = max(0, new_osty_max_hp - new_osty_hp)
                    healed_osty = min(heal_amt, missing_osty)
                    if healed_osty > 0:
                        new_osty_hp += healed_osty
                        new_osty += healed_osty

            # Turn rule mutations (Borrowed Time / Bullet Time)
            new_turn_cost_delta = sim["turn_cost_delta"]
            m_cost_add = _RE_COST_ADD.search(desc_low) if "cost" in desc_low else None
            if m_cost_add or cid == "BORROWED_TIME":
                if m_cost_add:
                    cost_add_val = int(m_cost_add.group(1)) if m_cost_add.group(1) else len(_RE_ENERGY_ICONS.findall(m_cost_add.group(2)))
                else:
                    cost_add_val = 1
                new_turn_cost_delta += cost_add_val
                util -= 0.8
            new_no_draw = sim["no_draw"]
            new_free_hand = sim["free_hand"]
            new_atk_cost_delta = int(sim.get("atk_cost_delta") or 0)
            if norm_cid == "EXPECT_A_FIGHT" or "attacks in your hand cost 1 less" in desc_low:
                new_atk_cost_delta -= 1 * replay_mult
            if "cannot draw additional cards" in desc_low or cid == "BATTLE_TRANCE":
                new_no_draw = True
                unplayed_draws = sum(1 for idx2 in sim["remaining"] if idx2 != c_idx and "draw" in (playable_cards[idx2].get("description") or "").lower())
                util -= unplayed_draws * 12.0
            if "all cards in your hand are free to play this turn" in desc_low or cid == "BULLET_TIME":
                new_free_hand = True

            cur_danse_amt = int(sim.get("danse_macabre") or 0)
            if cur_danse_amt > 0 and c_cost >= 2:
                new_blk += cur_danse_amt * replay_mult
                new_orichalcum = False
            new_danse = cur_danse_amt
            if cid == "DANSE_MACABRE":
                m_dm = _RE_GAIN_BLOCK.search(desc_low) if ("gain" in desc_low and "block" in desc_low) else None
                new_danse += (int(m_dm.group(1)) if m_dm else (6 if is_upg else 4)) * replay_mult
            # Avoid exhausting Retain Dredge when the discard pile is still empty.
            if norm_cid == "DREDGE" and "discard_pile" in player and not (player.get("discard_pile") or []):
                _sim_has_discard_gain = any(
                    str(playable_cards[i_p].get("type") or "") != "Power"
                    and not any(
                        "exhaust" in (str(k.get("name") or k.get("id") or "") if isinstance(k, dict) else str(k)).lower()
                        for k in (playable_cards[i_p].get("keywords") or [])
                    )
                    and not re.search(r"(?:^|[.\n]\s*)exhaust\b", str(playable_cards[i_p].get("description") or "").lower())
                    for i_p in range(len(playable_cards))
                    if i_p not in sim["remaining"]
                )
                if not _sim_has_discard_gain:
                    util -= 50.0

            new_gambit_played = sim.get("gambit_played", False)
            if cid == "THE_GAMBIT":
                new_gambit_played = True
                has_active_retention = (
                    get_player_status_amount(player, "BARRICADE") > 0
                    or get_player_status_amount(player, "BLUR") > 0
                    or player_has_relic(player, "STURDY_CLAMP")
                )
                has_retention_in_hand = any(
                    (c2.get("id") or "").upper() in ["BLUR", "PROLONG", "BARRICADE", "ENTRENCH", "BODY_SLAM"]
                    for c2 in hand
                )
                has_mayhem_risk = (
                    get_player_status_amount(player, "MAYHEM") > 0
                    or any(_norm_card_id(c2.get("id")) == "MAYHEM" for c2 in hand)
                )
                is_dire_emergency = (init_unblk >= hp)
                if not has_active_retention and not has_retention_in_hand and not is_dire_emergency:
                    util -= 900.0
                elif has_mayhem_risk and not is_dire_emergency:
                    util -= 400.0

            new_accuracy_delta = sim.get("accuracy_delta", 0)
            if cid == "ACCURACY" or norm_cid == "ACCURACY":
                new_accuracy_delta += (6 if is_upg else 4) * replay_mult
            new_phantom_blades_delta = int(sim.get("phantom_blades_delta", 0))
            if norm_cid == "PHANTOM_BLADES":
                new_phantom_blades_delta += (11 if is_upg else 8) * replay_mult
            new_exhaust_shivs = tuple(sim.get("exhaust_shivs") or ())
            new_shiv_played_this_turn = bool(sim.get("shiv_played_this_turn", False))
            eff_acc = (init_accuracy + new_accuracy_delta) if ("BLADE_DANCE" in cid or "CLOAK_AND_DAGGER" in cid or norm_cid == "KNIFE_TRAP") else new_accuracy_delta

            # Energy & Star gain (current turn + next-turn energy tracking)
            new_next_turn_energy = int(sim.get("next_turn_energy") or 0)
            m_egen = _RE_GAIN_ENERGY.search(desc_low) if ("gain" in desc_low and "energy" in desc_low) else None
            m_egen_icons = _RE_GAIN_ENERGY_ICONS.search(desc_low) if ("gain" in desc_low and "[" in desc_low) else None
            e_icons = len(_RE_ENERGY_ICONS.findall(m_egen_icons.group(1))) if m_egen_icons else 0
            new_yah_pending = int(sim.get("yah_pending") or 0)
            if norm_cid == "YAH":
                new_yah_pending += 1 * replay_mult
            if _is_unconditional_instant_energy_card(card, desc_low):
                _pre_gain_rem_e = rem_e
                _gain_e_amt = 0
                if cid == "BORROWED_TIME":
                    _gain_e_amt = (int(m_egen.group(1)) if m_egen else (6 if is_upg else 4)) * replay_mult
                elif m_egen:
                    _gain_e_amt = int(m_egen.group(1)) * replay_mult
                elif "DOUBLE_ENERGY" in cid:
                    if rem_e <= 0:
                        util -= 2.0
                    rem_e *= (2 ** replay_mult)
                elif e_icons > 0:
                    _gain_e_amt = e_icons * replay_mult
                elif cid in ["FORGOTTEN_RITUAL", "NEUROSURGE"]:
                    _gain_e_amt = (4 if is_upg else 3) * replay_mult
                elif cid in ["TURBO", "BLOODLETTING", "ALIGNMENT"]:
                    _gain_e_amt = (3 if is_upg else 2) * replay_mult
                elif cid == "OFFERING":
                    _gain_e_amt = 2 * replay_mult
                elif cid == "ADRENALINE":
                    _gain_e_amt = (2 if is_upg else 1) * replay_mult
                elif cid in ["BIG_BANG", "WISP"]:
                    _gain_e_amt = 1 * replay_mult
                rem_e += _gain_e_amt
                # Avoid wasting self-HP-loss energy cards (e.g. Bloodletting+) when remaining energy already covers hand & no draw left
                if norm_cid in ("BLOODLETTING", "OFFERING") and _gain_e_amt > 0:
                    _rem_others_e = [
                        (0 if new_free_hand else max(0, get_card_energy_cost(playable_cards[idx2], _pre_gain_rem_e) + new_turn_cost_delta + (new_atk_cost_delta if playable_cards[idx2].get("type") == "Attack" else 0)))
                        for idx2 in sim["remaining"]
                        if idx2 != c_idx and idx2 not in sly_discard_only_indices
                    ]
                    _rem_has_draw_e = (not new_no_draw) and any(
                        "draw" in str(playable_cards[idx2].get("description") or "").lower()
                        for idx2 in sim["remaining"]
                        if idx2 != c_idx and idx2 not in sly_discard_only_indices
                    )
                    if not _rem_has_draw_e and _pre_gain_rem_e >= sum(_rem_others_e):
                        util -= 12.0
            elif "next turn" in desc_low:
                if cid == "KI_REST":
                    new_next_turn_energy += (5 if is_upg else 4) * replay_mult
                elif m_egen and ("if " not in desc_low or _RE_NEXT_TURN_E.search(desc_low)):
                    new_next_turn_energy += int(m_egen.group(1)) * replay_mult
                elif e_icons > 0 and ("if " not in desc_low or _RE_NEXT_TURN_E_ICONS.search(desc_low)):
                    new_next_turn_energy += e_icons * replay_mult
                elif cid == "CHARGE_BATTERY":
                    new_next_turn_energy += 1 * replay_mult
            if cid == "TURBO" or ("void" in desc_low and "discard pile" in desc_low):
                util -= 2.5 * replay_mult
            new_stars_gained = sim["stars_gained_this_turn"]
            card_stars_gained = _estimate_card_instant_star_gain(card)
            if card_stars_gained > 0:
                new_stars_gained += card_stars_gained
                rem_s += card_stars_gained

            jit_e_delta = int(round(float(jit.get("energy_delta", 0.0)))) * replay_mult
            if jit_e_delta != 0:
                rem_e = max(0, rem_e + jit_e_delta)
            jit_s_delta = int(round(float(jit.get("star_delta", 0.0)))) * replay_mult
            if jit_s_delta != 0:
                rem_s = max(0, rem_s + jit_s_delta)
                if jit_s_delta > 0:
                    new_stars_gained += jit_s_delta

            new_plating_delta = int(sim.get("plating_delta", 0))
            new_buffer_delta = int(sim.get("buffer_delta", 0))
            new_black_hole = int(sim.get("black_hole_amt", 0))
            new_child_of_stars = int(sim.get("child_of_stars_amt", 0))
            total_card_stars_gained = new_stars_gained - sim["stars_gained_this_turn"]
            if s_cost > 0:
                if new_child_of_stars > 0:
                    new_blk += new_child_of_stars * s_cost
                    new_orichalcum = False
                if relic_hooks_on and new_galactic_dust_cnt >= 0:
                    new_galactic_dust_cnt += s_cost
                    if new_galactic_dust_cnt >= 10:
                        _gd_trigs = new_galactic_dust_cnt // 10
                        new_blk += 10 * _gd_trigs
                        new_orichalcum = False
                        new_galactic_dust_cnt %= 10
                if new_black_hole > 0:
                    for hen in new_enemies:
                        if hen.get("hp", 0) > 0:
                            _apply_sim_damage_to_enemy(hen, new_black_hole, hits=1, blockable=True)
                    _resolve_enemy_deaths_post_dmg()
            if total_card_stars_gained > 0 and new_black_hole > 0:
                for _ in range(replay_mult):
                    for hen in new_enemies:
                        if hen.get("hp", 0) > 0:
                            _apply_sim_damage_to_enemy(hen, new_black_hole, hits=1, blockable=True)
                    _resolve_enemy_deaths_post_dmg()

            new_attacks_played = sim["attacks_played_this_turn"]
            new_skills_played = int(sim.get("skills_played_this_turn", 0)) + (1 if ctype == "Skill" else 0)
            if relic_hooks_on:
                if ctype == "Skill" and new_tuning_fork_cnt >= 0:
                    new_tuning_fork_cnt += replay_mult
                    if new_tuning_fork_cnt >= 10:
                        _tf_trigs = new_tuning_fork_cnt // 10
                        new_blk += 7 * _tf_trigs
                        new_orichalcum = False
                        new_tuning_fork_cnt %= 10
                if ctype == "Power":
                    if has_permafrost_bs and new_permafrost_ready:
                        new_blk += 7
                        new_orichalcum = False
                        new_permafrost_ready = False
                    if has_lost_wisp_bs:
                        for _ in range(replay_mult):
                            for hen in new_enemies:
                                if hen.get("hp", 0) > 0:
                                    _apply_sim_damage_to_enemy(hen, 8, hits=1, blockable=True)
                        _resolve_enemy_deaths_post_dmg()
                    if has_game_piece_bs and not sim["no_draw"]:
                        util += (6.5 + 1.5 * min(rem_e, 2)) * replay_mult
                    if has_mummified_hand_bs:
                        _mh_costs = []
                        for _mi2 in sim["remaining"]:
                            if _mi2 == c_idx or _mi2 in sly_discard_only_indices:
                                continue
                            _mc = playable_cards[_mi2]
                            _mec = get_card_energy_cost(_mc, rem_e)
                            _msc = get_card_star_cost(_mc)
                            if _mec > 0 or _msc > 0:
                                _mh_costs.append(max(_mec, _msc))
                        if _mh_costs:
                            util += min(11.0, (sum(_mh_costs) / len(_mh_costs)) * 6.0) * replay_mult
            new_osty_attacks = int(sim.get("osty_attacks_this_turn", 0))
            new_exhausted = sim["exhausted_this_turn"]
            new_fnp_delta = int(sim.get("fnp_delta") or 0)
            new_de_delta = int(sim.get("de_delta") or 0)
            if norm_cid == "FEEL_NO_PAIN":
                new_fnp_delta += (4 if is_upg else 3) * replay_mult
            elif norm_cid == "DARK_EMBRACE":
                new_de_delta += 1 * replay_mult
            new_howl_in_exhaust = bool(sim.get("howl_in_exhaust", False))
            # Track cards that exhaust themselves (strict standalone Exhaust keyword) or exhaust other cards during play.
            _kw_exh_self = bool(re.search(r"(?:^|[.;\n,])\s*exhaust\s*(?:$|[.;\n,])", desc_low)) if desc_low.strip() else any(
                "exhaust" in (str(k.get("name") or k.get("id") or "") if isinstance(k, dict) else str(k)).lower()
                for k in (card.get("keywords") or [])
            )
            if _kw_exh_self:
                new_exhausted += replay_mult
                if _is_exhaust_pile_replay_card_ce(card):
                    new_howl_in_exhaust = True
                if p0_on:
                    if norm_cid == "SOUL":
                        new_souls_exh_delta += replay_mult
                    if has_eidolon_in_hand_bs and _is_playable_ethereal_card(card):
                        new_exhaust_ethereals = new_exhaust_ethereals + (card,)
            elif norm_cid in ("BURNING_PACT", "TRUE_GRIT", "HAVOC", "PURITY"):
                new_exhausted += replay_mult
            elif p0_on and ctype != "Power":
                new_discard_delta += 1
            if p0_on and _card_has_keyword(card, "ethereal"):
                new_ethereals_played_delta += replay_mult
            # Enchantment: Corrupted (+50% dmg baked in; sts2.dll OnPlay deals 2 unblockable HP loss)
            _card_enc_id = _extract_card_enchantment(card)
            if p0_on and "CORRUPTED" in _card_enc_id:
                new_self_hp += 2 * replay_mult
                if hp + new_heal_gained - (new_self_hp + new_self_dmg_unblk) <= 0:
                    continue
            # Phase 3a Enchantments (sts2.dll Sown.cs & Momentum.cs):
            if phase3_on and _card_enc_id:
                if "SOWN" in _card_enc_id and str(card.get("enchantment_status") or "").lower() != "disabled":
                    _sown_amt = _get_card_enchantment_amount(card, default=1)
                    if _sown_amt > 0:
                        rem_e += _sown_amt
                        util += 5.0 * _sown_amt
                if "MOMENTUM" in _card_enc_id and ctype == "Attack":
                    _mom_amt = _get_card_enchantment_amount(card, default=0)
                    _rem_en_hp_m = sum(int(e.get("hp") or 0) for e in new_enemies if not e.get("is_minion") and int(e.get("hp") or 0) > 0)
                    if _mom_amt > 0 and _rem_en_hp_m > 25:
                        util += min(15.0, 2.2 * _mom_amt) * replay_mult
            # P0 utility / meta-value cards (One-Two Punch, Apparition, Not Yet, Alchemize, The Hanged Man, The World)
            if p0_on:
                if norm_cid == "ONE_TWO_PUNCH":
                    _rem_atks_otp = sum(
                        1 for idx2 in sim["remaining"]
                        if idx2 != c_idx and str(playable_cards[idx2].get("type") or "") == "Attack"
                    )
                    if _rem_atks_otp > 0:
                        util += (8.0 if c_cost == 0 else 3.0) * replay_mult
                    else:
                        util -= 14.0
                elif norm_cid == "APPARITION" or "gain 1 intangible" in desc_low:
                    if init_raw_threat_sum <= 1 and init_unblk <= 1:
                        util -= 50.0 * replay_mult
                    else:
                        new_intangible_delta += 1 * replay_mult
                        # Non-Ethereal Apparition+ (or Bellows-upgraded Apparition+) stays in the deck if unplayed:
                        # reserve its 1-use Exhaust Intangible for big hits (>= ~14 unblocked dmg) or lethal saves!
                        if not _card_has_keyword(card, "ethereal"):
                            util -= 140.0 * replay_mult
                elif norm_cid == "NOT_YET":
                    _ny_max_hp = int((player or {}).get("max_hp") or max(hp, 75))
                    _ny_amt = (13 if is_upg else 10) * replay_mult
                    _ny_eff = min(max(0, _ny_max_hp - (hp + new_heal_gained)), _ny_amt)
                    new_heal_gained += _ny_eff
                    util += _ny_eff * 4.5
                    if _ny_eff > 0:
                        new_meta_gain += 1.0
                elif norm_cid == "ALCHEMIZE":
                    if (not player_has_relic(player, "SOZU")) and len((player or {}).get("potions") or ()) < int((player or {}).get("max_potion_slots") or 3):
                        util += 32.0 * replay_mult
                        new_meta_gain += 1.2 * replay_mult
                elif norm_cid == "GENETIC_ALGORITHM":
                    if not is_final_boss_bs:
                        util += (10.0 if is_upg else 8.0) * replay_mult
                        new_meta_gain += (1.2 if is_upg else 1.0) * replay_mult
                elif norm_cid == "THE_SCYTHE":
                    if not is_final_boss_bs:
                        util += (15.0 if is_upg else 12.0) * replay_mult
                        new_meta_gain += (1.2 if is_upg else 1.0) * replay_mult
                elif norm_cid == "ROYALTIES":
                    if not is_final_boss_bs:
                        util += (8.0 if is_upg else 6.0) * replay_mult
                        new_meta_gain += (1.2 if is_upg else 1.0) * replay_mult
                elif norm_cid == "FORBIDDEN_GRIMOIRE":
                    if not is_final_boss_bs:
                        util += (10.0 if is_upg else 8.0) * replay_mult
                        new_meta_gain += 1.5 * replay_mult
                elif norm_cid == "SHOW_OFF":
                    new_show_off_active = True
                elif norm_cid == "BRIGHTEST_FLAME":
                    if max_hp <= 2 * replay_mult:
                        continue
                    _bf_new_mhp = max(1, max_hp - 2 * replay_mult)
                    _bf_cur_hp = hp + new_heal_gained - new_self_hp
                    if _bf_cur_hp > _bf_new_mhp:
                        new_self_hp += (_bf_cur_hp - _bf_new_mhp)
                    if hp + new_heal_gained - (new_self_hp + new_self_dmg_unblk) <= 0:
                        continue
                    util -= (12.0 if not is_final_boss_bs else 2.0) * replay_mult
                    new_brightest_used += replay_mult
                    new_meta_gain -= 1.0 * replay_mult
                elif norm_cid == "THE_HANGED_MAN":
                    _hm_loss = (3 if is_upg else 6) * replay_mult
                    new_self_hp += _hm_loss
                    if hp + new_heal_gained - (new_self_hp + new_self_dmg_unblk) <= 0:
                        continue
                    util += 115.0 * replay_mult
                elif norm_cid == "THE_WORLD":
                    _tw_pull = min(
                        (7 if is_upg else 5) * replay_mult,
                        max(0, 10 - max(0, int(sim.get("hand_count", len(hand))) - 1)),
                        len((player or {}).get("discard_pile") or ()),
                    )
                    if _tw_pull > 0:
                        util += _tw_pull * (5.5 if rem_e >= 1 else 2.2)
                elif norm_cid == "THE_FOOL":
                    _tf_rem = [idx2 for idx2 in sim["remaining"] if idx2 != c_idx]
                    _tf_n = min((3 if is_upg else 2) * replay_mult, len(_tf_rem))
                    if _tf_n > 0 and rem_e == 0:
                        util += _tf_n * 14.0

            # Capture pre-card Strength so self-buffing Attacks (e.g. Fight Me!) do NOT apply their own Str gain to their own damage
            pre_card_str = new_str

            # Player scaling buffs (Strength / Dexterity / Focus / Rage / Plating / Regent Powers)
            m_str = _RE_GAIN_STR.search(desc_low) if ("gain" in desc_low and "strength" in desc_low) else None
            _self_sl_m = re.search(r"(?<!enemies\s)(?<!enemy\s)\blose\s+(\d+)\s+strength\b", desc_low)
            _self_lose_str = bool(_self_sl_m or re.search(r"(?<!enemies\s)(?<!enemy\s)\blose\s+x\s+strength\b", desc_low))
            _is_temp_str_desc = (
                "end of your turn" in desc_low
                or bool(re.search(r"\bgain\s+\d+\s+strength\s+this\s+turn\b", desc_low))
            )
            if m_str and (not _self_lose_str or _is_temp_str_desc):
                new_str += int(m_str.group(1)) * replay_mult
                util += int(m_str.group(1)) * (2.0 if _is_temp_str_desc else 9.0) * replay_mult
            elif _self_sl_m and not m_str:
                _sl_amt = int(_self_sl_m.group(1)) * replay_mult
                new_str -= _sl_amt
                util -= _sl_amt * 9.0
            # Enemy Strength grants (e.g. Fight Me!: "The enemy gains 1 Strength.")
            if "strength" in desc_low and ("enemy gains" in desc_low or "enemies gain" in desc_low):
                m_en_str = re.search(r"\b(?:the\s+)?enemy\s+gains?\s+(\d+)\s+strength\b", desc_low)
                if m_en_str and t_en and t_en.get("hp", 0) > 0:
                    t_en["str_up"] = int(t_en.get("str_up", 0)) + int(m_en_str.group(1)) * replay_mult
                m_all_en_str = re.search(r"\b(?:all\s+)?enemies\s+gain\s+(\d+)\s+strength\b", desc_low)
                if m_all_en_str:
                    _a_str = int(m_all_en_str.group(1)) * replay_mult
                    for hen in new_enemies:
                        if hen.get("hp", 0) > 0:
                            hen["str_up"] = int(hen.get("str_up", 0)) + _a_str
            # 0E Havoc+ EV bonus (plays top of draw pile and exhausts it; stronger with Dark Embrace / Evil Eye in hand)
            if norm_cid == "HAVOC" and c_cost == 0:
                if hp > 6:
                    _havoc_ev = 4.5 + (5.0 if get_player_status_amount(player, "DARK_EMBRACE") > 0 else 0.0)
                    if sim["exhausted_this_turn"] == 0 and any(
                        idx2 != c_idx and _norm_card_id(playable_cards[idx2].get("id")) == "EVIL_EYE"
                        for idx2 in sim["remaining"]
                    ):
                        _havoc_ev += 6.0
                    _dp_h = list(player.get("draw_pile") or [])
                    if _dp_h:
                        _haz_cnt_h = sum(1 for dc in _dp_h if _is_malignant_status_or_curse(dc))
                        _havoc_ev += max(-2.0, 2.5 * (1.0 - _haz_cnt_h / len(_dp_h)))
                    util += _havoc_ev * replay_mult
            # Armaments+ hand-upgrade preview & ordering priority
            new_armaments_upg = bool(sim.get("armaments_upg", False))
            _arm_blk_bonus, _arm_dmg_bonus, _arm_rm_rand_exh, _arm_extra_draw = (0, 0, False, 0)
            if new_armaments_upg:
                _arm_blk_bonus, _arm_dmg_bonus, _arm_rm_rand_exh, _arm_extra_draw = _armaments_upgrade_preview(card)
            if _is_armaments_upgrade_all(card) and not new_armaments_upg:
                _unupg_rem = sum(
                    1 for idx2 in sim["remaining"]
                    if idx2 != c_idx
                    and not bool(playable_cards[idx2].get("is_upgraded"))
                    and not str(playable_cards[idx2].get("name") or "").endswith("+")
                    and str(playable_cards[idx2].get("type") or "").strip().lower() not in ("status", "curse")
                )
                if _unupg_rem > 0:
                    util += 6.0 * _unupg_rem
                    new_armaments_upg = True
            # Abundance / Abundance+: 0-cost Exhaust generating a free upgraded Power for this turn.
            if norm_cid == "ABUNDANCE" or ("upgraded power" in desc_low and "this turn" in desc_low and "free" in desc_low):
                if int(sim.get("hand_count", len(hand))) < 10:
                    util += 38.0 * replay_mult
                    if len(sim["trace"]) == 0:
                        util += 8.0
            # Burst / Burst+: credit synergy when playable Skills remain in hand (and avoid wasting when none remain).
            if norm_cid == "BURST":
                _rem_skills_b = sum(
                    1 for idx2 in sim["remaining"]
                    if idx2 != c_idx
                    and str(playable_cards[idx2].get("type") or "") == "Skill"
                    and _norm_card_id(playable_cards[idx2].get("id")) != "BURST"
                )
                if _rem_skills_b > 0:
                    util += (10.0 if c_cost == 0 else 4.0) * replay_mult
                else:
                    util -= 14.0
            m_dex = _RE_GAIN_DEX.search(desc_low) if ("gain" in desc_low and "dexterity" in desc_low) else None
            _dex_gain_amt = 0
            _is_temp_d = ("end of your turn" in desc_low) or ("this turn" in desc_low) or (norm_cid == "ANTICIPATE")
            if m_dex and ("lose" not in desc_low or "end of your turn" in desc_low or "this turn" in desc_low or cid == "SPEED_POTION"):
                _dex_gain_amt = int(m_dex.group(1))
            elif norm_cid == "ANTICIPATE":
                _dex_gain_amt = 5 if is_upg else 3
            elif norm_cid == "FOOTWORK":
                _dex_gain_amt = 3 if is_upg else 2
            elif norm_cid == "ABRASIVE":
                _dex_gain_amt = 2 if is_upg else 1
            if _dex_gain_amt > 0:
                new_dex += _dex_gain_amt * replay_mult
                util += _dex_gain_amt * (2.5 if _is_temp_d else 9.0) * replay_mult
                # Ordering tie-breaker: play Dexterity buffs before remaining Block cards (including Toric Toughness!)
                _rem_blk_after_dex = sum(
                    1 for idx2 in sim["remaining"]
                    if idx2 != c_idx and is_block_card(playable_cards[idx2])
                )
                if _rem_blk_after_dex > 0:
                    util += min(12.0, 2.5 * _rem_blk_after_dex)
            m_foc = _RE_GAIN_FOC.search(desc_low) if ("gain" in desc_low and "focus" in desc_low) else None
            if m_foc:
                _foc_base = int(m_foc.group(1))
                if norm_cid == "SYNCHRONIZE" or "for each unique orb" in desc_low:
                    _uniq_orbs = len({_orb_kind(o) for o in sim.get("orbs", ())})
                    _foc_base *= _uniq_orbs
                _is_temp_foc = "focus this turn" in desc_low or norm_cid in ("HOTFIX", "SYNCHRONIZE")
                new_focus += _foc_base * replay_mult
                util += _foc_base * (3.0 if _is_temp_foc else 10.0) * replay_mult
            m_lose_foc = re.search(r"\blose\s+(\d+)\s+focus\b", desc_low) if ("lose" in desc_low and "focus" in desc_low) else None
            if m_lose_foc:
                _lf_amt = int(m_lose_foc.group(1)) * replay_mult
                new_focus -= _lf_amt
                util -= _lf_amt * (2.5 if "this turn" in desc_low else 10.0)
            if cid == "RAGE":
                new_rage += (5 if card.get("is_upgraded") else 3) * replay_mult
            m_plat = re.search(r"(?<!enemies\s)\bgain\s+(\d+)\s+plating\b", desc_low) if ("plating" in desc_low and "gain" in desc_low) else None
            plat_gain = 0
            if m_plat and "next turn" not in desc_low:
                plat_gain = int(m_plat.group(1)) * replay_mult
            elif norm_cid == "ETERNAL_ARMOR":
                plat_gain = (12 if is_upg else 9) * replay_mult
            if plat_gain > 0:
                new_plating_delta += plat_gain
                new_orichalcum = False
                _rem_hp_pl = sum(
                    max(0, int(hen.get("hp") or 0))
                    for hen in new_enemies
                    if not hen.get("is_minion")
                )
                if norm_cid == "ETERNAL_ARMOR" and _rem_hp_pl >= 40:
                    util += min(plat_gain * 4.8, _rem_hp_pl * (0.42 if is_upg else 0.35))
                else:
                    util += plat_gain * 2.5
            if norm_cid == "BUFFER" or "prevent the next" in desc_low and "lose hp" in desc_low:
                m_buf = re.search(r"prevent\s+the\s+next\s+(\d+)\s+times?\s+you\s+would\s+lose\s+hp", desc_low)
                buf_gain = int(m_buf.group(1)) if m_buf else (2 if (norm_cid == "BUFFER" and is_upg) else 1)
                new_buffer_delta += buf_gain * replay_mult
            if norm_cid == "BLACK_HOLE" or (ctype == "Power" and "whenever you spend or gain" in desc_low and "star" in desc_low and "deal" in desc_low):
                m_bh = re.search(r"deal\s+(\d+)\s+damage", desc_low)
                bh_val = int(m_bh.group(1)) if m_bh else (4 if is_upg else 3)
                new_black_hole += bh_val * replay_mult
            if norm_cid == "CHILD_OF_THE_STARS" or (ctype == "Power" and "whenever you spend" in desc_low and "star" in desc_low and "block" in desc_low):
                m_cs = re.search(r"gain\s+(\d+)\s+block", desc_low)
                cs_val = int(m_cs.group(1)) if m_cs else (3 if is_upg else 2)
                new_child_of_stars += cs_val * replay_mult
            new_parry_amt = int(sim.get("parry_amt", 0))
            new_forge_bonus = int(sim.get("forge_bonus", 0))
            new_conqueror_targets = sim.get("conqueror_targets", frozenset())
            if (ctype != "Power" or norm_cid == "SEEKING_EDGE") and "forge" in desc_low and "start of your turn" not in desc_low and "whenever " not in desc_low:
                _m_fg = re.search(r"\bforge\s+(\d+)\b", desc_low)
                if _m_fg:
                    new_forge_bonus += int(_m_fg.group(1)) * replay_mult
            if norm_cid == "CONQUEROR" and t_en and t_en.get("id") is not None:
                # sts2.dll ConquerorPower is PowerType.Debuff -> blocked by enemy Artifact!
                if p0_on and int(t_en.get("artifact") or 0) > 0:
                    t_en["artifact"] = max(0, int(t_en["artifact"]) - 1)
                else:
                    new_conqueror_targets = new_conqueror_targets | {t_en["id"]}
            if norm_cid == "PARRY":
                m_par = re.search(r"\bgains?\s+(\d+)\s+block\b", desc_low)
                new_parry_amt += (int(m_par.group(1)) if m_par else (14 if is_upg else 10)) * replay_mult
                if any(
                    idx2 != c_idx and _norm_card_id(playable_cards[idx2].get("id")) in ("SOVEREIGN_BLADE", "BULWARK")
                    for idx2 in sim["remaining"]
                ):
                    util += 4.0 * replay_mult
            # Long-fight replay engine: Bombardment auto-plays every turn from Exhaust pile
            if norm_cid == "BOMBARDMENT":
                _rem_nm_hp_bm = sum(
                    max(0, int(hen.get("hp") or 0))
                    for hen in new_enemies
                    if not hen.get("is_minion")
                )
                if _rem_nm_hp_bm >= 40:
                    util += min(110.0, _rem_nm_hp_bm * 0.45) * replay_mult
            # Long-fight persistent Power engines (zero immediate dmg/blk in 1-turn Beam Search otherwise)
            if norm_cid in (
                "SUBROUTINE", "ORBIT", "TYRANNY", "SPECTRUM_SHIFT", "DEMESNE",
                "FRIENDSHIP", "PYRE", "DEMON_FORM", "MACHINE_LEARNING",
                "WELL_LAID_PLANS", "DANSE_MACABRE", "ACCURACY", "FEEL_NO_PAIN",
                "APOTHEOSIS", "LOOP", "SPINNER", "AFTERIMAGE", "PALE_BLUE_DOT",
                "LETHALITY", "ARSENAL", "NOXIOUS_FUMES",
            ):
                _rem_nm_hp_pow = sum(
                    max(0, int(hen.get("hp") or 0))
                    for hen in new_enemies
                    if not hen.get("is_minion")
                )
                if norm_cid == "DEMESNE" and _rem_nm_hp_pow >= 40:
                    util += min(68.0, _rem_nm_hp_pow * 0.38) * replay_mult
                elif norm_cid == "FRIENDSHIP" and _rem_nm_hp_pow >= 40:
                    # 1E for +1E/turn (line above already applies Str-loss penalty for -2/-1 Str)
                    util += min(64.0, _rem_nm_hp_pow * 0.36) * replay_mult
                elif norm_cid == "PYRE" and _rem_nm_hp_pow >= 40:
                    util += min(52.0, _rem_nm_hp_pow * 0.30) * replay_mult
                elif norm_cid == "DEMON_FORM" and _rem_nm_hp_pow >= 40:
                    # Additional future-turn Strength scaling on top of 1-turn m_str credit
                    _df_cap = 74.0 if is_upg else 58.0
                    _df_slope = 0.30 if is_upg else 0.24
                    util += min(_df_cap, _rem_nm_hp_pow * _df_slope) * replay_mult
                elif norm_cid == "MACHINE_LEARNING" and _rem_nm_hp_pow >= 40:
                    util += min(42.0, _rem_nm_hp_pow * 0.25) * replay_mult
                elif (
                    norm_cid == "WELL_LAID_PLANS"
                    and _rem_nm_hp_pow >= 40
                    and not (player_has_relic(player, "RUNIC_PYRAMID") or get_player_status_amount(player, "WELL_LAID_PLANS") > 0)
                ):
                    util += min(42.0, _rem_nm_hp_pow * 0.22) * replay_mult
                elif norm_cid == "APOTHEOSIS" and _rem_nm_hp_pow >= 35:
                    _apo_pool = [
                        playable_cards[idx2]
                        for idx2 in sim["remaining"]
                        if idx2 != c_idx
                    ] + [
                        dc for dc in ((player.get("draw_pile") or []) + (player.get("discard_pile") or []))
                        if isinstance(dc, dict)
                    ]
                    _unupg_all = sum(
                        1 for dc in _apo_pool
                        if not bool(dc.get("is_upgraded"))
                        and not str(dc.get("name") or "").endswith("+")
                        and str(dc.get("type") or "").strip().lower() not in ("status", "curse")
                        and _norm_card_id(dc.get("id")) != "APOTHEOSIS"
                    )
                    if _unupg_all > 0:
                        if _rem_nm_hp_pow >= 60:
                            util += min(150.0, _unupg_all * 8.0) * replay_mult
                        else:
                            util += min(80.0, _unupg_all * 5.0) * replay_mult
                elif norm_cid == "DANSE_MACABRE" and _rem_nm_hp_pow >= 40:
                    _dm_pool = [
                        playable_cards[idx2]
                        for idx2 in sim["remaining"]
                        if idx2 != c_idx
                    ] + [
                        dc for dc in ((player.get("draw_pile") or []) + (player.get("discard_pile") or []))
                        if isinstance(dc, dict)
                    ]
                    _big_cnt = sum(
                        1 for dc in _dm_pool
                        if get_card_energy_cost(dc, int(player.get("max_energy") or 3)) >= 2
                        and _norm_card_id(dc.get("id")) != "DANSE_MACABRE"
                    )
                    if _big_cnt > 0:
                        util += min(44.0, _big_cnt * (6.0 if is_upg else 4.0) * 1.6) * replay_mult
                elif norm_cid == "ACCURACY" and _rem_nm_hp_pow >= 35:
                    _acc_piles = [
                        dc for dc in ((player.get("draw_pile") or []) + (player.get("discard_pile") or []))
                        if isinstance(dc, dict)
                    ]
                    _shiv_src = 0
                    for dc in _acc_piles:
                        _dcid = _norm_card_id(dc.get("id"))
                        if _dcid == "INFINITE_BLADES":
                            _shiv_src += 2
                        elif _dcid in ("BLADE_DANCE", "CLOAK_AND_DAGGER", "STORM_OF_STEEL", "HIDDEN_DAGGERS", "LEADING_STRIKE", "FAN_OF_KNIVES", "UP_MY_SLEEVE", "BLADE_OF_INK", "KNIFE_TRAP") or "shiv" in str(dc.get("description") or "").lower():
                            _shiv_src += 1
                    if _shiv_src > 0:
                        util += min(48.0, _shiv_src * (12.0 if is_upg else 8.0)) * replay_mult
                elif norm_cid == "PHANTOM_BLADES" and _rem_nm_hp_pow >= 35:
                    _pb_piles = [
                        playable_cards[idx2] for idx2 in sim["remaining"] if idx2 != c_idx
                    ] + [
                        dc for dc in ((player.get("draw_pile") or []) + (player.get("discard_pile") or []))
                        if isinstance(dc, dict)
                    ]
                    _pb_src = 0
                    for dc in _pb_piles:
                        _dcid = _norm_card_id(dc.get("id"))
                        if _dcid == "INFINITE_BLADES":
                            _pb_src += 2
                        elif _dcid in ("BLADE_DANCE", "CLOAK_AND_DAGGER", "STORM_OF_STEEL", "HIDDEN_DAGGERS", "LEADING_STRIKE", "FAN_OF_KNIVES", "UP_MY_SLEEVE", "BLADE_OF_INK", "KNIFE_TRAP", "SHIV") or "shiv" in str(dc.get("description") or "").lower():
                            _pb_src += 1
                    if _pb_src > 0:
                        util += min(44.0, _pb_src * (11.0 if is_upg else 8.0)) * replay_mult
                elif norm_cid == "FEEL_NO_PAIN" and _rem_nm_hp_pow >= 40:
                    _fnp_pool = [
                        playable_cards[idx2]
                        for idx2 in sim["remaining"]
                        if idx2 != c_idx
                    ] + [
                        dc for dc in ((player.get("draw_pile") or []) + (player.get("discard_pile") or []))
                        if isinstance(dc, dict)
                    ]
                    _exh_src = sum(
                        1 for dc in _fnp_pool
                        if _norm_card_id(dc.get("id")) != "FEEL_NO_PAIN"
                        and (
                            _card_has_keyword(dc, "exhaust")
                            or "exhaust" in str(dc.get("description") or "").lower()
                        )
                    )
                    if _exh_src > 0:
                        util += min(38.0, _exh_src * (4.5 if is_upg else 3.2)) * replay_mult
                elif norm_cid == "SUBROUTINE" and _rem_nm_hp_pow >= 40:
                    _rem_p_hand = sum(
                        1 for idx2 in sim["remaining"]
                        if idx2 != c_idx and str(playable_cards[idx2].get("type") or "") == "Power"
                    )
                    _other_p_pile = sum(
                        1 for dc in ((player.get("draw_pile") or []) + (player.get("discard_pile") or []))
                        if isinstance(dc, dict) and str(dc.get("type") or "") == "Power"
                    )
                    util += (min(26.0, 6.0 * (_rem_p_hand + _other_p_pile)) + (8.0 if _rem_p_hand > 0 else 0.0)) * replay_mult
                elif norm_cid == "ORBIT" and _rem_nm_hp_pow >= 40 and int(sim.get("orbit_amt") or 0) == 0:
                    util += min(22.0, _rem_nm_hp_pow * 0.14) * replay_mult
                elif norm_cid == "TYRANNY" and _rem_nm_hp_pow >= 40:
                    util += min(18.0, _rem_nm_hp_pow * 0.11) * replay_mult
                elif (
                    norm_cid == "SPECTRUM_SHIFT"
                    and _rem_nm_hp_pow >= 50
                    and not (player_has_relic(player, "RUNIC_PYRAMID") or get_player_status_amount(player, "WELL_LAID_PLANS") > 0)
                ):
                    util += min(26.0, _rem_nm_hp_pow * 0.16) * replay_mult
                elif norm_cid == "LOOP" and _rem_nm_hp_pow >= 40:
                    _has_orb_src = bool(sim.get("orbs")) or any(
                        "channel" in str(dc.get("description") or "").lower()
                        for dc in ([playable_cards[i2] for i2 in sim["remaining"] if i2 != c_idx] + list(player.get("draw_pile") or []) + list(player.get("discard_pile") or []))
                        if isinstance(dc, dict)
                    )
                    if _has_orb_src:
                        util += min(48.0 if is_upg else 32.0, _rem_nm_hp_pow * (0.28 if is_upg else 0.20)) * replay_mult
                elif norm_cid == "SPINNER" and _rem_nm_hp_pow >= 40:
                    util += min(38.0, _rem_nm_hp_pow * 0.22) * replay_mult
                elif norm_cid == "AFTERIMAGE" and _rem_nm_hp_pow >= 40:
                    util += min(44.0, _rem_nm_hp_pow * 0.24) * replay_mult
                elif norm_cid == "PALE_BLUE_DOT" and _rem_nm_hp_pow >= 40:
                    util += min(42.0 if is_upg else 28.0, _rem_nm_hp_pow * (0.24 if is_upg else 0.16)) * replay_mult
                elif norm_cid == "LETHALITY" and _rem_nm_hp_pow >= 40:
                    util += min(46.0 if is_upg else 34.0, _rem_nm_hp_pow * (0.28 if is_upg else 0.22)) * replay_mult
                elif norm_cid == "ARSENAL" and _rem_nm_hp_pow >= 40:
                    _ars_pool = [
                        playable_cards[idx2] for idx2 in sim["remaining"] if idx2 != c_idx
                    ] + [
                        dc for dc in ((player.get("draw_pile") or []) + (player.get("discard_pile") or []))
                        if isinstance(dc, dict)
                    ]
                    _ars_src = sum(
                        1 for dc in _ars_pool
                        if _norm_card_id(dc.get("id")) != "ARSENAL"
                        and (
                            _norm_card_id(dc.get("id")) in (
                                "MANIFEST_AUTHORITY", "BUNDLE_OF_JOY", "SPECTRUM_SHIFT", "CALAMITY",
                                "HEIRLOOM_HAMMER", "JACKPOT", "JACK_OF_ALL_TRADES", "COLLISION_COURSE",
                                "BLADE_DANCE", "CLOAK_AND_DAGGER", "HIDDEN_DAGGERS", "STORM_OF_STEEL",
                                "LEADING_STRIKE", "INFINITE_BLADES", "FURNACE",
                            )
                            or "forge" in str(dc.get("description") or "").lower()
                            or "shiv" in str(dc.get("description") or "").lower()
                            or "into your hand" in str(dc.get("description") or "").lower()
                        )
                    )
                    if _ars_src > 0:
                        util += min(58.0, _ars_src * 9.0) * replay_mult
                elif norm_cid == "NOXIOUS_FUMES" and _rem_nm_hp_pow >= 40:
                    _nf_cnt = max(1, sum(1 for hen in new_enemies if not hen.get("is_minion") and int(hen.get("hp") or 0) > 0))
                    util += min(58.0 if is_upg else 42.0, _nf_cnt * (3.0 if is_upg else 2.0) * 14.0) * replay_mult
            # Hidden Cache (STS2 v0.115.0): +1 Star now, +3(4) Stars next turn.
            if norm_cid == "HIDDEN_CACHE":
                _rem_nm_hp_hc = sum(
                    max(0, int(hen.get("hp") or 0))
                    for hen in new_enemies
                    if not hen.get("is_minion")
                )
                if _rem_nm_hp_hc >= 35:
                    _hc_pool = [
                        playable_cards[i2] for i2 in sim["remaining"] if i2 != c_idx
                    ] + [
                        dc for dc in ((player.get("draw_pile") or []) + (player.get("discard_pile") or []))
                        if isinstance(dc, dict)
                    ]
                    def _safe_int_sc(v: Any) -> int:
                        try:
                            return max(0, int(v or 0))
                        except (TypeError, ValueError):
                            return 0
                    _hc_sc = sum(_safe_int_sc(dc.get("star_cost")) for dc in _hc_pool)
                    util += ((22.0 if is_upg else 16.0) + min(24.0, _hc_sc * 3.0)) * replay_mult
            # Beat Down: plays up to 3 random Attacks from discard pile
            if norm_cid == "BEAT_DOWN" or ("play 3 random attacks" in desc_low and "discard pile" in desc_low):
                _disc_atks = [
                    dc for dc in (player.get("discard_pile") or [])
                    if isinstance(dc, dict) and str(dc.get("type") or "") == "Attack"
                ]
                if _disc_atks:
                    _disc_dmgs = [
                        estimate_card_damage(
                            dc,
                            current_energy=sim["energy"],
                            enemy=t_en["raw_ref"] if t_en else None,
                            force_vulnerable=(t_en["vuln"] > 0) if t_en else False,
                            alive_enemies=alive_enemies,
                            player=player,
                            include_orb_damage=False,
                            apply_enemy_caps=False,
                        )
                        for dc in _disc_atks
                    ]
                    _avg_bd = sum(_disc_dmgs) / len(_disc_dmgs)
                    _bd_hits = min(3, len(_disc_dmgs))
                    _bd_conf = 1.0 if len(_disc_dmgs) <= 3 else 0.85
                    util += min(180.0, _avg_bd * _bd_hits * _bd_conf * 1.9) * replay_mult
            # Runic Pyramid / Well-Laid Plans + Crash Landing: Debris permanently clogs hand unless purgeable or lethal
            if (norm_cid == "CRASH_LANDING" or "fill your hand with debris" in desc_low) and (
                player_has_relic(player, "RUNIC_PYRAMID") or get_player_status_amount(player, "WELL_LAID_PLANS") > 0
            ):
                _debris_add = max(0, 10 - max(0, int(sim.get("hand_count", len(hand))) - 1))
                _has_purge_rem = any(
                    idx2 != c_idx and _norm_card_id(playable_cards[idx2].get("id")) in ("PURITY", "SECOND_WIND", "FIEND_FIRE")
                    for idx2 in sim["remaining"]
                )
                if _debris_add > 0 and not _has_purge_rem:
                    util -= _debris_add * 14.0
            # Heirloom Hammer: order before high-value Colorless cards in hand and credit copy value
            if norm_cid == "HEIRLOOM_HAMMER" or ("choose a colorless card in your hand" in desc_low and "copy" in desc_low):
                _best_copy_val = 0.0
                for idx2 in sim["remaining"]:
                    if idx2 == c_idx:
                        continue
                    _c2 = playable_cards[idx2]
                    if not _is_colorless_card(_c2):
                        continue
                    _c2_cost = get_card_energy_cost(_c2, rem_e)
                    _c2_type = str(_c2.get("type") or "")
                    _affordable_mult = 1.0 if _c2_cost <= rem_e else 0.35
                    if _c2_type == "Attack":
                        _c2_dmg = estimate_card_damage(
                            _c2,
                            current_energy=rem_e,
                            enemy=t_en["raw_ref"] if t_en else None,
                            force_vulnerable=(t_en["vuln"] > 0) if t_en else False,
                            alive_enemies=alive_enemies,
                            player=player,
                            include_orb_damage=False,
                            apply_enemy_caps=False,
                        )
                        _c2_val = min(160.0, _c2_dmg * 2.2) * _affordable_mult
                    elif _c2_type == "Skill" and is_block_card(_c2):
                        _c2_blk = estimate_card_block(_c2, current_energy=rem_e, player=player, alive_enemies=alive_enemies)
                        _c2_val = min(80.0, _c2_blk * 2.5) * _affordable_mult
                    else:
                        _c2_val = 12.0 * _affordable_mult
                    if _c2_val > _best_copy_val:
                        _best_copy_val = _c2_val
                if _best_copy_val > 0:
                    util += _best_copy_val * replay_mult

            # Defect Orb queue progression
            new_orbs = sim["orbs"]
            _dc_pre_orb = new_orbs[0] if (norm_cid == "DUALCAST" and new_orbs) else None
            _dark_squeezed_val = 0
            if (
                ("channel" in desc_low or cid == "ZAP")
                and len(new_orbs) >= sim["orb_slots"]
                and new_orbs
                and _orb_kind(new_orbs[0]) == "dark"
            ):
                _dark_squeezed_val = int(new_orbs[0].get("evoke_val") or new_orbs[0].get("evoke_amount") or new_orbs[0].get("amount") or 0)
            _prev_min_alive_ehp = min((hen["hp"] + hen["block"] for hen in new_enemies if hen.get("hp", 0) > 0), default=9999)
            _prev_alive_cnt = sum(1 for hen in new_enemies if hen.get("hp", 0) > 0)

            sim_alive_refs = [hen["raw_ref"] for hen in new_enemies if hen.get("hp", 0) > 0]
            if not sim_alive_refs:
                sim_alive_refs = [t_en["raw_ref"]]
            target_ref = t_en["raw_ref"] if t_en.get("hp", 0) > 0 else sim_alive_refs[0]
            for _ in range(replay_mult):
                new_orbs, orb_tgt_dmg, orb_aoe_dmg, orb_blk, orb_e = advance_orb_queue(
                    new_orbs, sim["orb_slots"], card, target_enemy=target_ref,
                    alive_enemies=sim_alive_refs, player=player, focus_delta=new_focus, current_energy=sim["energy"]
                )
                new_blk += orb_blk
                if orb_blk > 0:
                    new_orichalcum = False
                rem_e += orb_e
                if orb_tgt_dmg > 0:
                    _apply_sim_damage_to_enemy(t_en, orb_tgt_dmg, hits=1, blockable=True)
                if orb_aoe_dmg > 0:
                    for hen in new_enemies:
                        if hen["id"] != t_en["id"]:
                            _apply_sim_damage_to_enemy(hen, orb_aoe_dmg, hits=1, blockable=True)

            if _dark_squeezed_val >= 12:
                _post_alive_cnt = sum(1 for hen in new_enemies if hen.get("hp", 0) > 0)
                if _post_alive_cnt >= _prev_alive_cnt and _dark_squeezed_val < _prev_min_alive_ehp:
                    util -= _dark_squeezed_val * 4.5
            if _dc_pre_orb is not None:
                _rem_nm_dc = sum(max(0, int(hen.get("hp") or 0)) for hen in new_enemies if not hen.get("is_minion"))
                if _rem_nm_dc >= 35:
                    _dc_kind = _orb_kind(_dc_pre_orb)
                    _dc_pass = max(0, int(_dc_pre_orb.get("passive_val") or _dc_pre_orb.get("passive_amount") or 0))
                    if _dc_pass > 0:
                        util -= _dc_pass * (4.0 if _dc_kind == "frost" else 2.2)

            # Block gain (includes dynamic Dexterity, Unmovable doubling, and Orichalcum cancellation!)
            new_stretch = int(sim.get("stretch", 0))
            new_vambrace_active = bool(sim.get("vambrace_active", False))
            deferred_post_dmg_blk = 0
            is_fisticuffs_blk = (norm_cid == "FISTICUFFS" or ("gain block equal to" in desc_low and "damage" in desc_low))
            _cur_mel_cnt_bs = init_melody_count_bs + int(sim.get("new_melodies_cnt") or 0)
            if is_block_card(card) and not _is_summon_only_card(card):
                blk_gain = estimate_card_block(
                    card,
                    current_energy=sim["energy"],
                    player=player,
                    alive_enemies=alive_enemies,
                    current_player_block=new_blk,
                    arrows_available=sim.get("arrows"),
                    melody_count=_cur_mel_cnt_bs,
                    osty_max_hp=pre_osty_max_hp_bs,
                    osty_alive=pre_osty_alive_bs,
                    discard_count=(len((player or {}).get("discard_pile") or ()) + int(sim.get("discard_delta") or 0)),
                )
                if _burst_doubled_card and blk_gain > 0:
                    blk_gain *= 2
                if replay_mult > _pre_kv_mult and blk_gain > 0:
                    blk_gain = (blk_gain * replay_mult) // max(1, _pre_kv_mult)
                # Evil Eye(+): double Block if a card was exhausted earlier this turn in sim (avoid double-counting when live telemetry already baked it in)
                if (norm_cid == "EVIL_EYE" or "if you have exhausted a card this turn" in desc_low) and sim["exhausted_this_turn"] > 0 and int(player.get("exhausted_this_turn") or 0) == 0:
                    blk_gain *= 2
                blk_apps_bs = _estimate_card_block_applications(card, player=player, arrows_available=sim.get("arrows"), melody_count=_cur_mel_cnt_bs)
                if blk_gain > 0:
                    if is_fisticuffs_blk:
                        # Fisticuffs grants Block AFTER attack hits and Thorns triggers.
                        deferred_post_dmg_blk = blk_gain
                    else:
                        vambrace_baked_in = bool(init_vambrace)
                        was_vambrace_active = bool(new_vambrace_active)
                        if norm_cid not in ("ENTRENCH", "MIRAGE"):
                            frail_mult = 0.75 if get_player_status_amount(player, "FRAIL") > 0 else 1.0
                            if _arm_blk_bonus > 0:
                                blk_gain += int(_arm_blk_bonus * frail_mult) * replay_mult
                            stretch_delta = new_stretch - init_stretch
                            if vambrace_baked_in:
                                if was_vambrace_active:
                                    if replay_mult > 1:
                                        blk_single = blk_gain // replay_mult
                                        blk_gain = blk_single + (replay_mult - 1) * (blk_single // 2)
                                    if stretch_delta != 0:
                                        blk_gain = max(0, blk_gain + int(stretch_delta * frail_mult) * blk_apps_bs * (replay_mult + 1))
                                    if norm_cid != "CHO_KI" and "stretch is not consumed" not in desc_low and "regain any spent stretch" not in desc_low:
                                        new_stretch = 0
                                    if new_dex != 0:
                                        dex_blk_add = (math.floor(new_dex * 0.75) if new_dex < 0 else int(new_dex * 0.75)) if get_player_status_amount(player, "FRAIL") > 0 else new_dex
                                        blk_gain = max(0, blk_gain + dex_blk_add * blk_apps_bs * (replay_mult + 1))
                                    if new_unmovable:
                                        blk_single = blk_gain // replay_mult
                                        blk_gain += blk_single
                                        new_unmovable = False
                                    new_vambrace_active = False
                                else:
                                    blk_gain = blk_gain // 2
                                    if stretch_delta != 0:
                                        blk_gain = max(0, blk_gain + int(stretch_delta * frail_mult) * blk_apps_bs * replay_mult)
                                    if norm_cid != "CHO_KI" and "stretch is not consumed" not in desc_low and "regain any spent stretch" not in desc_low:
                                        new_stretch = 0
                                    if new_dex != 0:
                                        dex_blk_add = (math.floor(new_dex * 0.75) if new_dex < 0 else int(new_dex * 0.75)) if get_player_status_amount(player, "FRAIL") > 0 else new_dex
                                        blk_gain = max(0, blk_gain + dex_blk_add * blk_apps_bs * replay_mult)
                                    if new_unmovable:
                                        blk_single = blk_gain // replay_mult
                                        blk_gain += blk_single
                                        new_unmovable = False
                            else:
                                blk_gain = max(0, blk_gain + int(stretch_delta * frail_mult) * blk_apps_bs * replay_mult)
                                if norm_cid != "CHO_KI" and "stretch is not consumed" not in desc_low and "regain any spent stretch" not in desc_low:
                                    new_stretch = 0
                                if new_dex != 0:
                                    dex_blk_add = (math.floor(new_dex * 0.75) if new_dex < 0 else int(new_dex * 0.75)) if get_player_status_amount(player, "FRAIL") > 0 else new_dex
                                    blk_gain = max(0, blk_gain + dex_blk_add * blk_apps_bs * replay_mult)
                                if new_unmovable:
                                    blk_single = blk_gain // replay_mult
                                    blk_gain += blk_single
                                    new_unmovable = False
                                if new_vambrace_active:
                                    blk_single = blk_gain // replay_mult
                                    blk_gain += blk_single
                                    new_vambrace_active = False
                        else:
                            if new_dex != 0:
                                dex_blk_add = (math.floor(new_dex * 0.75) if new_dex < 0 else int(new_dex * 0.75)) if get_player_status_amount(player, "FRAIL") > 0 else new_dex
                                blk_gain = max(0, blk_gain + dex_blk_add * blk_apps_bs * replay_mult)
                            if new_unmovable:
                                blk_single = blk_gain // replay_mult
                                blk_gain += blk_single
                                new_unmovable = False
                            if new_vambrace_active:
                                blk_single = blk_gain // replay_mult
                                blk_gain += blk_single
                                new_vambrace_active = False
                        new_orichalcum = False
                        new_blk += blk_gain * _sm_inc
            # Toric Toughness(+): temporary Dexterity permanently snapshots into the start-of-turn Block buff for the next 2 turns!
            if norm_cid == "TORIC_TOUGHNESS" or ("gain" in desc_low and "block" in desc_low and "start of the next" in desc_low and "turn" in desc_low):
                _m_tt_t = re.search(r"next\s+(\d+)\s+turns?", desc_low)
                _tt_turns = int(_m_tt_t.group(1)) if _m_tt_t else 2
                _m_tt_b = re.search(r"gain\s+(\d+)\s+block", desc_low)
                _tt_base = int(_m_tt_b.group(1)) if _m_tt_b else (7 if is_upg else 5)
                _tt_tot_dex = get_player_status_amount(player, "DEXTERITY") + new_dex
                _tt_snap_blk = max(0, _tt_base + _tt_tot_dex)
                if get_player_status_amount(player, "FRAIL") > 0:
                    _tt_snap_blk = int(_tt_snap_blk * 0.75)
                util += _tt_snap_blk * _tt_turns * replay_mult * 2.6
            # Prolong(+): sts2.dll IL applies BlockNextTurnPower(player.Block) — value scales with current Block!
            if p0_on and norm_cid == "PROLONG" and new_blk > 0 and any(en["hp"] > 0 for en in new_enemies):
                util += min(40.0, float(new_blk) * 2.2) * replay_mult
            if norm_cid == "SOVEREIGN_BLADE" and new_parry_amt > init_parry_amt:
                _parry_delta = new_parry_amt - init_parry_amt
                _frail_m_p = 0.75 if get_player_status_amount(player, "FRAIL") > 0 else 1.0
                _dex_add_p = (get_player_status_amount(player, "DEXTERITY") + new_dex) if init_parry_amt == 0 else new_dex
                _parry_blk_p = max(0, int((_parry_delta + _dex_add_p) * _frail_m_p))
                if new_unmovable:
                    _parry_blk_p *= 2
                    new_unmovable = False
                if new_vambrace_active:
                    _parry_blk_p *= 2
                    new_vambrace_active = False
                new_blk += _parry_blk_p * replay_mult * _sm_inc
                new_orichalcum = False
            # Note: sts2.dll IL has no SpentStretch counter — CHO_KI only preserves its own current Stretch (handled above).
            stretch_gain_bs = _estimate_stretch_gain(card) * replay_mult
            if stretch_gain_bs > 0:
                new_stretch += stretch_gain_bs

            jit_blk_delta = int(round(float(jit.get("blk_delta", 0.0)))) * replay_mult
            if jit_blk_delta != 0:
                if jit_blk_delta > 0:
                    new_orichalcum = False
                new_blk = max(0, new_blk + jit_blk_delta)

            if ctype == "Attack" and sim.get("post_attack_blk_proc", 0.0) > 0:
                proc_b = int(round(float(sim["post_attack_blk_proc"]))) * replay_mult
                if proc_b > 0:
                    new_orichalcum = False
                new_blk += proc_b
                new_jit_proc_ticks += 1

            # Pre-calculate card_hits early for multi-hit and X-cost scaling
            card_hits = 1
            rattle_extra_hits = 0
            rattle_base_hits = 1
            m_dyn_hits = _RE_DYN_HITS.search(desc_low) if "(hits" in desc_low else None
            if "BLADE_DANCE" in cid:
                card_hits = 4 if is_upg else 3
            elif "CLOAK_AND_DAGGER" in cid:
                card_hits = 2 if is_upg else 1
            elif cid == "HIDDEN_DAGGERS" or cid == "SHIV":
                card_hits = 1
            elif norm_cid == "KNIFE_TRAP":
                card_hits = max(1, len(new_exhaust_shivs))
            elif cid == "RADIATE":
                card_hits = max(1, (int(m_dyn_hits.group(1)) if m_dyn_hits else 0) + new_stars_gained)
            elif cid == "BARRAGE":
                card_hits = max(1, len(sim["orbs"]))
            elif _is_finisher_card(cid, desc_low):
                card_hits = max(1, (int(m_dyn_hits.group(1)) if m_dyn_hits else 0) + sim["attacks_played_this_turn"])
            elif _norm_card_id(cid) == "RATTLE" or "additional time for each other time he has attacked" in desc_low:
                rattle_base_hits = max(1, int(m_dyn_hits.group(1)) if m_dyn_hits else 1)
                rattle_extra_hits = int(sim.get("osty_attacks_this_turn") or 0)
                card_hits = rattle_base_hits + rattle_extra_hits
            elif _norm_card_id(cid) in ("RHYTHM_STRIKE", "MELODIC_SHOT") or "additional time for each melody" in desc_low:
                card_hits = (int(m_dyn_hits.group(1)) if m_dyn_hits else 1) + int(sim.get("new_melodies_cnt") or 0)
            elif m_dyn_hits:
                card_hits = int(m_dyn_hits.group(1))
            elif norm_cid == "WAH_BLAST" or ("cho" in desc_low and "ki" in desc_low and "melody" in desc_low and "twice" in desc_low):
                card_hits = 2 if _wah_blast_has_melody(player=player, melodies=sim.get("melodies")) else 1
            elif norm_cid == "DISMANTLE" or "if the enemy is vulnerable, hits" in desc_low:
                card_hits = 2 if (t_en and t_en.get("vuln", 0) > 0) else 1
            elif norm_cid == "SPITE" or "if you lost hp this turn, hits" in desc_low:
                card_hits = 1
            elif norm_cid == "DARKNESS" or "trigger the passive ability of all dark orbs" in desc_low:
                card_hits = 1
            elif "twice" in desc_low and "evoke" not in desc_low and "lightning" not in desc_low:
                card_hits = 2
            elif "thrice" in desc_low or "three times" in desc_low:
                card_hits = 3
            elif _is_x_star_card(card) and "x times" in desc_low and "evoke" not in desc_low:
                card_hits = max(1, int(sim["stars"]))
            elif str(card.get("cost", "")).upper() == "X" and "x times" in desc_low and "evoke" not in desc_low:
                card_hits = _effective_x_value(sim["energy"], player)
            else:
                desc_for_hits = re.sub(r"aim\s+affects\s+this\s+card\s+\d+\s+times?", "", desc_low)
                m_times = _RE_TIMES.search(desc_for_hits) if "times" in desc_for_hits else None
                if m_times and "evoke" not in desc_low:
                    card_hits = int(m_times.group(1))

            # Attack & Skill Damage (includes dynamic Strength, Vulnerable, Osty bonus, and Rage block!)
            pre_vigor_used = bool(new_vigor_used)
            shiv_spec = _get_shiv_generator_spec(
                card,
                desc_low=desc_low,
                replay_mult=replay_mult,
                discard_hand_count=max(0, int(sim.get("hand_count", len(hand))) - 1),
            )
            new_fan_of_knives = bool(sim.get("fan_of_knives", False)) or bool(shiv_spec and shiv_spec[2])
            pre_quietus_mult = int(sim.get("quietus_bonus_mult") or 1)
            new_quietus_mult = pre_quietus_mult
            pre_honing_pct = int(sim.get("honing_bonus_pct") or 0)
            new_honing_pct = pre_honing_pct
            pre_serrated_pct = (get_player_status_amount(player, "SERRATED_ARROWS") if player else 0) + int(sim.get("serrated_bonus_pct") or 0)
            new_serrated_bonus_pct = int(sim.get("serrated_bonus_pct") or 0)
            pre_explosive_arrows = int(sim.get("explosive_arrows_amt") or 0)
            new_explosive_arrows = pre_explosive_arrows
            _is_arrow_shot_card = _card_shoots_arrow(card)
            dmg_dealt = 0 if ((shiv_spec is not None and ctype != "Attack") or norm_cid == "KNIFE_TRAP") else estimate_card_damage(
                card,
                current_energy=sim["energy"],
                enemy=t_en["raw_ref"],
                force_vulnerable=(t_en["vuln"] > 0),
                force_weak=(t_en["weak"] > 0),
                orbs=sim["orbs"],
                orb_empty_slots=max(0, sim["orb_slots"] - len(sim["orbs"])),
                alive_enemies=alive_enemies,
                player=player,
                vigor_consumed=pre_vigor_used,
                osty_hp_bonus=new_osty,
                accuracy=eff_acc,
                stars_gained_this_turn=new_stars_gained,
                include_orb_damage=False,
                attacks_played_this_turn=sim["attacks_played_this_turn"],
                aim_consumed=bool(sim.get("aim_used", False)),
                aim_bonus=int(sim.get("aim_bonus", 0)),
                force_impaled=(t_en.get("impaled", 0) > 0),
                apply_enemy_caps=False,
                bonus_melodies=int(sim.get("new_melodies_cnt") or 0),
                arrows_available=sim.get("arrows"),
                flutter_override=t_en.get("flutter", 0),
                current_player_block=new_blk,
                enemy_doom_override=t_en.get("doom", 0),
                slow_override=t_en.get("slow", 0),
                current_stars=sim["stars"],
                melodies=sim.get("melodies"),
                quietus_bonus_mult=pre_quietus_mult,
                dislike_you_pct=int(t_en.get("dislike_you") or 0),
                honing_bonus_pct=pre_honing_pct,
                serrated_arrows_pct=pre_serrated_pct,
                shiv_played_this_turn=new_shiv_played_this_turn,
            )
            if replay_mult > _pre_kv_mult and dmg_dealt > 0:
                dmg_dealt = (dmg_dealt * replay_mult) // max(1, _pre_kv_mult)
                card_hits = (card_hits * replay_mult) // max(1, _pre_kv_mult)
            if _is_arrow_shot_card and dmg_dealt > 0:
                new_quietus_mult = 1
                _is_aoe_pre = (card.get("target_type") == "AllEnemies") or ("all enemies" in desc_low)
                if (not _is_aoe_pre) and t_en and t_en.get("dislike_you", 0) > 0:
                    t_en["dislike_you"] = 0
            if norm_cid == "QUIETUS":
                new_quietus_mult = max(new_quietus_mult, 3 if is_upg else 2)
            elif norm_cid == "HONING":
                new_honing_pct += 100 * replay_mult
            elif norm_cid == "SERRATED_ARROWS":
                new_serrated_bonus_pct += (75 if is_upg else 50) * replay_mult
            elif norm_cid == "EXPLOSIVE_ARROWS":
                # v0.115.0 catalog: "Whenever you Impale an enemy, deal 8(11) damage to ALL enemies."
                new_explosive_arrows += (11 if is_upg else 8) * replay_mult
            if rattle_extra_hits > 0 and dmg_dealt > 0:
                dmg_dealt = int(round(dmg_dealt * (card_hits / float(rattle_base_hits))))
            t_slow_m = (1.0 + 0.10 * int(t_en.get("slow") or 0)) if (t_en and t_en.get("has_slow")) else 1.0
            if cid == "FIEND_FIRE":
                dmg_dealt = 0
            elif norm_cid == "PRECISE_CUT" or "less damage for each other card in your hand" in desc_low:
                # Dynamically adjust Precise Cut damage as remaining hand shrinks during simulated play order!
                _init_other = max(0, len(hand) - 1)
                _sim_other = max(0, int(sim.get("hand_count", len(hand))) - 1)
                _hand_delta = _init_other - _sim_other
                if _hand_delta != 0:
                    _m_pc = re.search(r"deals?\s+(\d+)\s+less\s+damage\s+for\s+each\s+other\s+card", desc_low)
                    _pc_step = int(_m_pc.group(1)) if _m_pc else 2
                    _pc_v = _calc_vuln_mult(t_en["vuln"] > 0, cruelty_pct, int(t_en.get("debilitate") or 0) > 0)
                    _pc_w = _player_atk_debuff_mult(player)
                    dmg_dealt = max(0, dmg_dealt + int(_hand_delta * _pc_step * _pc_w * _pc_v * t_slow_m))
            elif cid == "MAUL":
                v_mult = _calc_vuln_mult(t_en["vuln"] > 0, cruelty_pct, int(t_en.get("debilitate") or 0) > 0)
                dmg_dealt += int(sim.get("maul_bonus", 0) * 2 * replay_mult * _player_atk_debuff_mult(player) * v_mult * t_slow_m)
            elif p0_on and norm_cid == "PACTS_END":
                # sts2.dll PactsEnd.cs: 18(24) AoE ONLY if ExhaustPile.Count >= 3; otherwise deals 0!
                _cur_exh_pe = init_exhaust_pile_cnt + max(0, sim["exhausted_this_turn"] - init_exhausted_this_turn)
                if (not card.get("can_play")) and _cur_exh_pe < 3:
                    dmg_dealt = 0
                elif dmg_dealt == 0:
                    _pe_v = _calc_vuln_mult(t_en["vuln"] > 0, cruelty_pct, int(t_en.get("debilitate") or 0) > 0)
                    _pe_w = _player_atk_debuff_mult(player)
                    _pe_s = get_player_status_amount(player, "STRENGTH") if player else 0
                    dmg_dealt = max(0, int(((24 if is_upg else 18) + _pe_s) * _pe_w * _pe_v * t_slow_m)) * replay_mult
            elif p0_on and norm_cid == "ASHEN_STRIKE":
                _exh_d_as = max(0, sim["exhausted_this_turn"] - init_exhausted_this_turn)
                if _exh_d_as > 0 and dmg_dealt > 0:
                    _as_v = _calc_vuln_mult(t_en["vuln"] > 0, cruelty_pct, int(t_en.get("debilitate") or 0) > 0)
                    _as_w = _player_atk_debuff_mult(player)
                    dmg_dealt += int(_exh_d_as * (4 if is_upg else 3) * replay_mult * _as_w * _as_v * t_slow_m)
            elif p0_on and norm_cid == "SOUL_STORM":
                _ss_d = int(sim.get("souls_exhausted_delta") or 0)
                if _ss_d > 0 and dmg_dealt > 0:
                    _ss_v = _calc_vuln_mult(t_en["vuln"] > 0, cruelty_pct, int(t_en.get("debilitate") or 0) > 0)
                    _ss_w = _player_atk_debuff_mult(player)
                    dmg_dealt += int(_ss_d * (6 if is_upg else 4) * replay_mult * _ss_w * _ss_v * t_slow_m)
            elif p0_on and norm_cid == "FLECHETTES":
                # sts2.dll Flechettes.cs: hits = count of Skills currently in Hand (drops when Skills are played first!)
                _cur_sk_fl = sum(
                    1 for idx2 in sim["remaining"]
                    if idx2 != c_idx and str(playable_cards[idx2].get("type") or "") == "Skill"
                ) + unplayable_hand_skills_cnt
                if _cur_sk_fl <= 0:
                    card_hits = 0
                    dmg_dealt = 0
                elif _cur_sk_fl != init_hand_skills_cnt:
                    _fl_per = (dmg_dealt // max(1, card_hits)) if (card_hits > 0 and dmg_dealt > 0) else max(
                        0,
                        int(((7 if is_upg else 5) + (get_player_status_amount(player, "STRENGTH") if player else 0)) * _player_atk_debuff_mult(player) * _calc_vuln_mult(t_en["vuln"] > 0, cruelty_pct, int(t_en.get("debilitate") or 0) > 0) * t_slow_m),
                    )
                    card_hits = _cur_sk_fl
                    dmg_dealt = _fl_per * _cur_sk_fl * replay_mult
            elif p0_on and norm_cid == "PULL_FROM_BELOW":
                _eth_d_pb = int(sim.get("ethereals_played_delta") or 0)
                if _eth_d_pb > 0:
                    _pb_per = (dmg_dealt // max(1, card_hits)) if (card_hits > 0 and dmg_dealt > 0) else max(
                        0,
                        int(((7 if is_upg else 5) + (get_player_status_amount(player, "STRENGTH") if player else 0)) * _player_atk_debuff_mult(player) * _calc_vuln_mult(t_en["vuln"] > 0, cruelty_pct, int(t_en.get("debilitate") or 0) > 0) * t_slow_m),
                    )
                    card_hits += _eth_d_pb
                    dmg_dealt += _pb_per * _eth_d_pb * replay_mult
            elif p0_on and norm_cid == "JUDGEMENT" and t_en:
                # sts2.dll Judgement.cs: if Target.CurrentHp <= 30(40), SetCurrentHp(target, 0) bypassing Block/Slippery/Intangible!
                _j_thr = 40 if is_upg else 30
                if int(t_en.get("hp") or 0) > 0 and int(t_en["hp"]) <= _j_thr:
                    t_en["hp"] = 0
                else:
                    util -= 12.0
            if _arm_dmg_bonus > 0 and dmg_dealt > 0:
                _av_m = _calc_vuln_mult(t_en["vuln"] > 0, cruelty_pct, int(t_en.get("debilitate") or 0) > 0)
                _aw_m = _player_atk_debuff_mult(player)
                dmg_dealt += int(_arm_dmg_bonus * card_hits * _aw_m * _av_m * t_slow_m) * replay_mult
            if norm_cid == "SOVEREIGN_BLADE" and dmg_dealt > 0:
                _sb_fg_delta = new_forge_bonus - int(sim.get("forge_bonus", 0))
                if new_forge_bonus > 0:
                    _sb_v_m = _calc_vuln_mult(t_en["vuln"] > 0, cruelty_pct, int(t_en.get("debilitate") or 0) > 0)
                    _sb_w_m = _player_atk_debuff_mult(player)
                    dmg_dealt += int(new_forge_bonus * card_hits * _sb_w_m * _sb_v_m * t_slow_m) * replay_mult
                if t_en and t_en.get("id") in new_conqueror_targets:
                    dmg_dealt *= 2
                # Retain scaling: hold Sovereign Blade on non-lethal turns when Forge sources remain in deck/hand
                _rem_nm_sb = sum(max(0, int(hen.get("hp") or 0)) for hen in new_enemies if not hen.get("is_minion"))
                if _rem_nm_sb >= 40 and dmg_dealt < int(t_en.get("hp") or 0) + int(t_en.get("block") or 0):
                    _sb_pool = [playable_cards[i2] for i2 in sim["remaining"] if i2 != c_idx] + list(player.get("draw_pile") or []) + list(player.get("discard_pile") or [])
                    if any(isinstance(dc, dict) and "forge" in str(dc.get("description") or "").lower() for dc in _sb_pool):
                        util -= 18.0

            if norm_cid == "SHIV":
                _pre_sh_played = new_shiv_played_this_turn
                new_shiv_played_this_turn = True
                new_exhaust_shivs = new_exhaust_shivs + (bool(is_upg),)
                if t_en:
                    _pb_v_m = _calc_vuln_mult(t_en["vuln"] > 0, cruelty_pct, int(t_en.get("debilitate") or 0) > 0)
                    _pb_tr_pct = get_player_status_amount(player, "TRACKING") if player else 0
                    _pb_tr_m = (1.0 + _pb_tr_pct / 100.0) if (_pb_tr_pct > 0 and t_en["weak"] > 0) else 1.0
                    _pb_w_m = _player_atk_debuff_mult(player)
                    _pb_fl_m = 0.5 if int(t_en.get("flutter") or 0) > 0 else 1.0
                    _sh_desc_has_num = bool(re.search(r"[Dd]eals?\s+\d+\s+damage", desc))
                    if not _pre_sh_played:
                        if new_phantom_blades_delta > 0:
                            dmg_dealt += int(new_phantom_blades_delta * _pb_w_m * _pb_v_m * _pb_tr_m * t_slow_m * _pb_fl_m)
                    elif _sh_desc_has_num and init_phantom_blades > 0 and not init_shiv_played_this_turn:
                        dmg_dealt = max(
                            0,
                            dmg_dealt - int(init_phantom_blades * _pb_w_m * _pb_v_m * _pb_tr_m * t_slow_m * _pb_fl_m) * replay_mult,
                        )

            _is_osty_atk_bs = is_osty_attack(card)
            new_pen_nib = sim.get("pen_nib_cnt", -1)
            new_pen_nib_consumed = bool(sim.get("pen_nib_consumed", False))
            pre_pen_nib_cnt = new_pen_nib
            pre_pen_nib_consumed = new_pen_nib_consumed
            pen_nib_active_on_this_card = (ctype == "Attack" and pre_pen_nib_cnt == 9)
            new_gig_charges = int(sim.get("gigantification_charges") or 0)
            new_gig_consumed = bool(sim.get("gigantification_consumed", False))
            pre_gig_charges = new_gig_charges
            pre_gig_consumed = new_gig_consumed
            gig_active_on_this_card = (ctype == "Attack" and not _is_osty_atk_bs and pre_gig_charges > 0)
            new_kusa_cnt = sim.get("kusa_cnt", -1)
            new_lethality_amt = int(sim.get("lethality_amt") or 0)
            if ctype == "Attack":
                if pen_nib_baked_in and new_pen_nib_consumed and new_pen_nib != 9:
                    dmg_dealt = dmg_dealt // 2
                if new_pen_nib == 9:
                    if not (pen_nib_baked_in and not new_pen_nib_consumed):
                        dmg_dealt *= 2
                    new_pen_nib = 0
                    new_pen_nib_consumed = True
                elif new_pen_nib >= 0:
                    new_pen_nib += 1
                if not _is_osty_atk_bs:
                    if gigantification_baked_in and new_gig_consumed and new_gig_charges == 0:
                        dmg_dealt = dmg_dealt // 3
                    if new_gig_charges > 0:
                        if not (gigantification_baked_in and not new_gig_consumed):
                            dmg_dealt *= 3
                        new_gig_charges -= 1
                        new_gig_consumed = True

                if dmg_dealt > 0:
                    if not _is_osty_atk_bs:
                        new_vigor_used = True
                    if new_rage > 0:
                        new_blk += new_rage
                        new_orichalcum = False
                    if pre_card_str != 0 and not _is_osty_atk_bs:
                        v_mult = _calc_vuln_mult(t_en["vuln"] > 0, cruelty_pct, int(t_en.get("debilitate") or 0) > 0)
                        w_mult = _player_atk_debuff_mult(player)
                        if pre_card_str > 0:
                            str_add = int(pre_card_str * card_hits * w_mult * v_mult * t_slow_m) * replay_mult
                        else:
                            str_add = math.floor(pre_card_str * w_mult * v_mult * t_slow_m) * card_hits * replay_mult
                        if pen_nib_active_on_this_card:
                            str_add *= 2
                        if gig_active_on_this_card:
                            str_add *= 3
                        dmg_dealt = max(0, dmg_dealt + str_add)
                    if new_lethality_amt > 0:
                        dmg_dealt = int(dmg_dealt * (1.0 + new_lethality_amt / 100.0))
                        new_lethality_amt = 0

                # Attack-count relics (Shuriken, Kunai, Ornamental Fan, Kusarigama, Nunchaku, Daughter of the Wind, Helical Dart)
                for _ in range(replay_mult):
                    new_attacks_played += 1
                    if has_daughter_of_the_wind_bs:
                        new_blk += 1
                        new_orichalcum = False
                    if has_helical_dart_bs and norm_cid == "SHIV":
                        new_dex += 1
                    if (atk3_relic_init + (new_attacks_played - init_attacks_played_bs)) % 3 == 0:
                        if player_has_relic(player, "SHURIKEN"):
                            new_str += 1
                            util += 9.0
                        if player_has_relic(player, "KUNAI"):
                            new_dex += 1
                            util += 9.0
                        if player_has_relic(player, "ORNAMENTAL_FAN"):
                            new_blk += 4
                            new_orichalcum = False
                    if new_kusa_cnt >= 0:
                        if new_kusa_cnt == 2:
                            if t_en:
                                _apply_sim_damage_to_enemy(t_en, 6, hits=1, blockable=True)
                            new_kusa_cnt = 0
                        else:
                            new_kusa_cnt += 1
                    if nunchaku_init >= 0 and (nunchaku_init + (new_attacks_played - init_attacks_played_bs)) % 10 == 0:
                        rem_e += 1

            jit_dmg_delta = int(round(float(jit.get("dmg_delta", 0.0)))) * replay_mult
            if jit_dmg_delta != 0:
                dmg_dealt = max(0, dmg_dealt + jit_dmg_delta)

            is_aoe = (card.get("target_type") == "AllEnemies") or ("all enemies" in desc_low) or (norm_cid == "SHIV" and new_fan_of_knives)
            is_random_multi_bs = (
                (card.get("target_type") == "RandomEnemy" or "random enemy" in desc_low)
                and card_hits >= 2
                and sum(1 for oe in new_enemies if oe.get("hp", 0) > 0 and not oe.get("is_dying")) > 1
            )
            _rm_guaranteed_kill = False
            _alive_rm: List[Dict[str, Any]] = []
            _rm_thorns_pruned = False
            if is_random_multi_bs:
                _alive_rm = [oe for oe in new_enemies if oe.get("hp", 0) > 0 and not oe.get("is_dying")]
                _total_hits_rm = max(1, card_hits * replay_mult)
                _rm_per_hit_map: List[Tuple[Dict[str, Any], int]] = []
                for _oe in _alive_rm:
                    _tot_oe = estimate_card_damage(
                        card,
                        current_energy=sim["energy"],
                        enemy=_oe["raw_ref"],
                        force_vulnerable=(_oe["vuln"] > 0),
                        force_weak=(_oe["weak"] > 0),
                        orbs=sim["orbs"],
                        orb_empty_slots=max(0, sim["orb_slots"] - len(sim["orbs"])),
                        alive_enemies=alive_enemies,
                        player=player,
                        vigor_consumed=pre_vigor_used,
                        osty_hp_bonus=new_osty,
                        accuracy=eff_acc,
                        stars_gained_this_turn=new_stars_gained,
                        include_orb_damage=False,
                        attacks_played_this_turn=sim["attacks_played_this_turn"],
                        aim_consumed=bool(sim.get("aim_used", False)),
                        aim_bonus=int(sim.get("aim_bonus", 0)),
                        force_impaled=(_oe.get("impaled", 0) > 0),
                        apply_enemy_caps=False,
                        bonus_melodies=int(sim.get("new_melodies_cnt") or 0),
                        arrows_available=sim.get("arrows"),
                        flutter_override=0,
                        current_player_block=new_blk,
                        enemy_doom_override=_oe.get("doom", 0),
                        slow_override=_oe.get("slow", 0),
                        current_stars=sim["stars"],
                        melodies=sim.get("melodies"),
                        quietus_bonus_mult=pre_quietus_mult,
                        dislike_you_pct=int(_oe.get("dislike_you") or 0),
                        honing_bonus_pct=pre_honing_pct,
                        serrated_arrows_pct=pre_serrated_pct,
                    )
                    _oe_slow_m = (1.0 + 0.10 * int(_oe.get("slow") or 0)) if _oe.get("has_slow") else 1.0
                    if _arm_dmg_bonus > 0 and _tot_oe > 0:
                        _av_oe = _calc_vuln_mult(_oe["vuln"] > 0, cruelty_pct, int(_oe.get("debilitate") or 0) > 0)
                        _tot_oe += int(_arm_dmg_bonus * card_hits * _player_atk_debuff_mult(player) * _av_oe * _oe_slow_m) * replay_mult
                    if ctype == "Attack":
                        if pen_nib_baked_in and pre_pen_nib_consumed and pre_pen_nib_cnt != 9:
                            _tot_oe = _tot_oe // 2
                        if pre_pen_nib_cnt == 9 and not (pen_nib_baked_in and not pre_pen_nib_consumed):
                            _tot_oe *= 2
                        if pre_card_str != 0 and not _is_osty_atk_bs:
                            _ov = _calc_vuln_mult(_oe["vuln"] > 0, cruelty_pct, int(_oe.get("debilitate") or 0) > 0)
                            _ow = _player_atk_debuff_mult(player)
                            _os = int(pre_card_str * card_hits * _ow * _ov * _oe_slow_m) * replay_mult if pre_card_str > 0 else math.floor(pre_card_str * _ow * _ov * _oe_slow_m) * card_hits * replay_mult
                            if pen_nib_active_on_this_card:
                                _os *= 2
                            _tot_oe = max(0, _tot_oe + _os)
                    if jit_dmg_delta != 0:
                        _tot_oe = max(0, _tot_oe + jit_dmg_delta)
                    _rm_per_hit_map.append((_oe, max(0, _tot_oe // _total_hits_rm)))

                if len(_alive_rm) <= _total_hits_rm:
                    _req_rm = 0
                    _possible_rm = True
                    for _oe, _ph_oe in _rm_per_hit_map:
                        _k_oe = _hits_needed_to_kill_single_enemy(
                            per_hit_raw=_ph_oe,
                            ehp=int(_oe["hp"]),
                            eblk=int(_oe.get("block", 0)),
                            curl_blk=int(_oe.get("curl_up", 0)),
                            htk_cap=int(_oe.get("hard_to_kill_cap") or 0),
                            has_hs=bool(_oe.get("has_hardened_shell")),
                            hs_rem=int(_oe.get("hardened_shell_rem", 0)),
                            is_intan=int(_oe.get("intangible") or 0) > 0,
                            slip_rem=int(_oe.get("slippery") or 0),
                            flutter_rem=int(_oe.get("flutter") or 0),
                            max_hits=_total_hits_rm,
                        )
                        if _k_oe is None:
                            _possible_rm = False
                            break
                        _req_rm += _k_oe
                    _rm_guaranteed_kill = _possible_rm and (_req_rm <= _total_hits_rm)

                if _rm_guaranteed_kill:
                    # Pigeonhole guarantees EVERY alive enemy dies; zero all of them and apply conservative Thorns.
                    for _oe in _alive_rm:
                        _oe["block"] = 0
                        _oe["hp"] = 0
                        _oe["curl_up"] = 0
                    if ctype == "Attack":
                        _max_th_rm = max((int(_oe.get("thorns", 0)) for _oe in _alive_rm), default=0)
                        if _max_th_rm > 0:
                            _rm_th = _max_th_rm * _total_hits_rm
                            new_thorns += _rm_th
                            _rm_abs = min(new_blk, _rm_th)
                            new_blk -= _rm_abs
                            _rm_unblk = _rm_th - _rm_abs
                            if _rm_unblk > 0:
                                if hp - (new_self_hp + new_self_dmg_unblk + _rm_unblk) <= 0:
                                    _rm_thorns_pruned = True
                                else:
                                    new_self_dmg_unblk += _rm_unblk
                    dmg_dealt = 0
                else:
                    # Conservative spread: cannot guarantee any single kill/threat reduction,
                    # but still credit expected non-lethal HP damage so multi-hit RandomEnemy cards are valued!
                    _exp_per_hit_sum = 0.0
                    for _oe, _ph_oe in _rm_per_hit_map:
                        _eh_oe = 1 if (int(_oe.get("intangible") or 0) > 0 or int(_oe.get("slippery") or 0) > 0) else _ph_oe
                        if int(_oe.get("flutter") or 0) > 0 and int(_oe.get("intangible") or 0) <= 0:
                            _eh_oe = int(_eh_oe * 0.5)
                        _cap_oe = int(_oe.get("hard_to_kill_cap") or 0)
                        if _cap_oe > 0:
                            _eh_oe = min(_eh_oe, _cap_oe)
                        _exp_hits_oe = float(_total_hits_rm) / float(len(_alive_rm))
                        _exp_raw_oe = _eh_oe * _exp_hits_oe
                        _exp_hp_oe = min(float(_oe["hp"]), max(0.0, _exp_raw_oe - float(_oe.get("block", 0))))
                        if _oe.get("is_minion") and not _oe.get("is_eye"):
                            _exp_hp_oe *= 0.45
                        elif _oe.get("is_eye"):
                            _exp_hp_oe = 0.0
                        _exp_per_hit_sum += _exp_hp_oe
                    if _exp_per_hit_sum > 0:
                        util += _exp_per_hit_sum * 1.65
                    if ctype == "Attack":
                        _avg_th_rm = int(round(sum(int(_oe.get("thorns", 0)) for _oe in _alive_rm) * _total_hits_rm / float(len(_alive_rm))))
                        if _avg_th_rm > 0:
                            new_thorns += _avg_th_rm
                            _rm_abs = min(new_blk, _avg_th_rm)
                            new_blk -= _rm_abs
                            _rm_unblk = _avg_th_rm - _rm_abs
                            if _rm_unblk > 0:
                                if hp - (new_self_hp + new_self_dmg_unblk + _rm_unblk) <= 0:
                                    _rm_thorns_pruned = True
                                else:
                                    new_self_dmg_unblk += _rm_unblk
                    dmg_dealt = 0
            if _rm_thorns_pruned:
                continue
            hit_targets = new_enemies if is_aoe else [t_en]
            _pre_t_hp_rain = t_en["hp"] if (norm_cid == "RAIN_SHOT" and t_en) else 0
            _pre_t_hp_timber = t_en["hp"] if (norm_cid == "TIMBER" and t_en) else 0
            _pre_t_hp_fist = t_en["hp"] if (deferred_post_dmg_blk > 0 and t_en) else 0
            is_blossom_stretch = (norm_cid == "BLOSSOM_SHOT") or ("gain stretch equal to" in desc_low and "damage dealt" in desc_low)
            _pre_t_hp_blossom = t_en["hp"] if (is_blossom_stretch and t_en) else 0
            pre_target_intangible = bool(t_en and (t_en.get("intangible", 0) > 0 or enemy_has_status(t_en["raw_ref"], "INTANGIBLE")))
            is_powered_atk_bs = (ctype == "Attack") or ("BLADE_DANCE" in cid) or ("CLOAK_AND_DAGGER" in cid) or (norm_cid == "KNIFE_TRAP")

            _thorns_pruned = False
            if dmg_dealt > 0:
                for hen in hit_targets:
                    if is_enemy_dead_pre_attack(hen, cur_accel, sim_node=sim) and not (hen is t_en and allow_leader_direct_kill):
                        continue
                    eff_d = dmg_dealt
                    if is_aoe and len(hit_targets) > 1 and (
                        int(hen.get("flutter", 0)) != int(t_en.get("flutter", 0))
                        or int(hen.get("slow", 0)) != int(t_en.get("slow", 0))
                        or (hen["vuln"] > 0) != (t_en["vuln"] > 0)
                        or (hen.get("intangible", 0) > 0) != (t_en.get("intangible", 0) > 0)
                        or (cid == "TIMES_UP" and int(hen.get("doom", 0)) != int(t_en.get("doom", 0)))
                        or (cid == "WAH_HAMMER" and (hen.get("impaled", 0) > 0) != (t_en.get("impaled", 0) > 0))
                    ):
                        eff_d = estimate_card_damage(
                            card,
                            current_energy=sim["energy"],
                            enemy=hen["raw_ref"],
                            force_vulnerable=(hen["vuln"] > 0),
                            force_weak=(hen["weak"] > 0),
                            orbs=sim["orbs"],
                            orb_empty_slots=max(0, sim["orb_slots"] - len(sim["orbs"])),
                            alive_enemies=alive_enemies,
                            player=player,
                            vigor_consumed=pre_vigor_used,
                            osty_hp_bonus=new_osty,
                            accuracy=eff_acc,
                            stars_gained_this_turn=new_stars_gained,
                            include_orb_damage=False,
                            attacks_played_this_turn=sim["attacks_played_this_turn"],
                            aim_consumed=bool(sim.get("aim_used", False)),
                            aim_bonus=int(sim.get("aim_bonus", 0)),
                            force_impaled=(hen.get("impaled", 0) > 0),
                            apply_enemy_caps=False,
                            bonus_melodies=int(sim.get("new_melodies_cnt") or 0),
                            arrows_available=sim.get("arrows"),
                            flutter_override=hen.get("flutter", 0),
                            current_player_block=new_blk,
                            enemy_doom_override=hen.get("doom", 0),
                            slow_override=hen.get("slow", 0),
                            current_stars=sim["stars"],
                            melodies=sim.get("melodies"),
                            quietus_bonus_mult=pre_quietus_mult,
                            dislike_you_pct=int(hen.get("dislike_you") or 0),
                            honing_bonus_pct=pre_honing_pct,
                            serrated_arrows_pct=pre_serrated_pct,
                        )
                        if replay_mult > _pre_kv_mult and eff_d > 0:
                            eff_d = (eff_d * replay_mult) // max(1, _pre_kv_mult)
                        if _is_arrow_shot_card and is_aoe and eff_d > 0 and hen.get("dislike_you", 0) > 0:
                            hen["dislike_you"] = 0
                        if norm_cid == "SOVEREIGN_BLADE" and eff_d > 0:
                            if new_forge_bonus > 0:
                                _hs_v = _calc_vuln_mult(hen["vuln"] > 0, cruelty_pct, int(hen.get("debilitate") or 0) > 0)
                                _hs_w = _player_atk_debuff_mult(player)
                                _hs_s = (1.0 + 0.10 * int(hen.get("slow") or 0)) if hen.get("has_slow") else 1.0
                                eff_d += int(new_forge_bonus * card_hits * _hs_w * _hs_v * _hs_s) * replay_mult
                            if hen.get("id") in new_conqueror_targets:
                                eff_d *= 2
                        hen_slow_m = (1.0 + 0.10 * int(hen.get("slow") or 0)) if hen.get("has_slow") else 1.0
                        if cid == "MAUL":
                            hen_v_mult = _calc_vuln_mult(hen["vuln"] > 0, cruelty_pct, int(hen.get("debilitate") or 0) > 0)
                            hen_w_mult = _player_atk_debuff_mult(player)
                            eff_d += int(sim.get("maul_bonus", 0) * 2 * replay_mult * hen_w_mult * hen_v_mult * hen_slow_m)
                        if ctype == "Attack":
                            if pen_nib_baked_in and pre_pen_nib_consumed and pre_pen_nib_cnt != 9:
                                eff_d = eff_d // 2
                            if pre_pen_nib_cnt == 9 and not (pen_nib_baked_in and not pre_pen_nib_consumed):
                                eff_d *= 2
                            if not _is_osty_atk_bs:
                                if gigantification_baked_in and pre_gig_consumed and pre_gig_charges == 0:
                                    eff_d = eff_d // 3
                                if pre_gig_charges > 0 and not (gigantification_baked_in and not pre_gig_consumed):
                                    eff_d *= 3
                        if pre_card_str != 0 and ctype == "Attack" and not _is_osty_atk_bs:
                            hen_v_mult = _calc_vuln_mult(hen["vuln"] > 0, cruelty_pct, int(hen.get("debilitate") or 0) > 0)
                            hen_w_mult = _player_atk_debuff_mult(player)
                            if pre_card_str > 0:
                                hen_str_add = int(pre_card_str * card_hits * hen_w_mult * hen_v_mult * hen_slow_m) * replay_mult
                            else:
                                hen_str_add = math.floor(pre_card_str * hen_w_mult * hen_v_mult * hen_slow_m) * card_hits * replay_mult
                            if pen_nib_active_on_this_card:
                                hen_str_add *= 2
                            eff_d = max(0, eff_d + hen_str_add)
                        if jit_dmg_delta != 0:
                            eff_d = max(0, eff_d + jit_dmg_delta)
                    total_hits_atk = max(1, card_hits * replay_mult)
                    pre_hen_stun = bool(hen.get("stunned", False))
                    if ctype == "Attack" and hen["curl_up"] > 0:
                        if total_hits_atk == 1:
                            _apply_sim_damage_to_enemy(hen, eff_d, hits=1, blockable=True, is_powered_attack=is_powered_atk_bs)
                            if hen["hp"] > 0:
                                hen["block"] += hen["curl_up"]
                            hen["curl_up"] = 0
                        else:
                            hit1_d = eff_d // total_hits_atk
                            rem_d = eff_d - hit1_d
                            _apply_sim_damage_to_enemy(hen, hit1_d, hits=1, blockable=True, is_powered_attack=is_powered_atk_bs)
                            if hen["hp"] > 0:
                                hen["block"] += hen["curl_up"]
                            hen["curl_up"] = 0
                            if hen["hp"] > 0 and rem_d > 0:
                                _apply_sim_damage_to_enemy(hen, rem_d, hits=total_hits_atk - 1, blockable=True, is_powered_attack=is_powered_atk_bs)
                    else:
                        _apply_sim_damage_to_enemy(hen, eff_d, hits=total_hits_atk, blockable=True, is_powered_attack=is_powered_atk_bs)
                    if not pre_hen_stun and hen.get("stunned", False) and hen["hp"] > 0:
                        util += 6.0
                    if ctype == "Attack" and hen["thorns"] > 0:
                        card_thorns = hen["thorns"] * total_hits_atk
                        new_thorns += card_thorns
                        blk_absorbed = min(new_blk, card_thorns)
                        new_blk -= blk_absorbed
                        unblk_thorns = card_thorns - blk_absorbed
                        if unblk_thorns > 0:
                            if hp - (new_self_hp + new_self_dmg_unblk + unblk_thorns) <= 0:
                                _thorns_pruned = True
                                break
                            new_self_dmg_unblk += unblk_thorns
                    if ctype == "Attack" and hen.get("personal_hive", 0) > 0:
                        new_dazed_added += int(hen["personal_hive"]) * total_hits_atk
                if _thorns_pruned:
                    continue
                if (norm_cid == "ECHOING_SLASH" or "repeat this effect for each enemy killed" in desc_low) and is_aoe:
                    pending_echo = sum(
                        1 for hen in hit_targets
                        if hen["id"] in pre_card_alive_ids and hen["hp"] <= 0
                    )
                    echo_seen_dead = {
                        hen["id"] for hen in new_enemies
                        if hen["id"] in pre_card_alive_ids and hen["hp"] <= 0
                    }
                    echo_guard = 0
                    while pending_echo > 0 and echo_guard < 12:
                        pending_echo -= 1
                        echo_guard += 1
                        alive_wave = [
                            hen for hen in new_enemies
                            if hen["hp"] > 0 and not is_enemy_dead_pre_attack(hen, cur_accel, sim_node=sim)
                        ]
                        if not alive_wave:
                            break
                        pre_wave_alive = {hen["id"] for hen in alive_wave}
                        for hen in alive_wave:
                            eff_rep = estimate_card_damage(
                                card,
                                current_energy=sim["energy"],
                                enemy=hen["raw_ref"],
                                force_vulnerable=(hen["vuln"] > 0),
                                force_weak=(hen["weak"] > 0),
                                orbs=sim["orbs"],
                                orb_empty_slots=max(0, sim["orb_slots"] - len(sim["orbs"])),
                                alive_enemies=alive_enemies,
                                player=player,
                                vigor_consumed=True,
                                osty_hp_bonus=new_osty,
                                accuracy=eff_acc,
                                stars_gained_this_turn=new_stars_gained,
                                include_orb_damage=False,
                                attacks_played_this_turn=sim["attacks_played_this_turn"],
                                aim_consumed=bool(sim.get("aim_used", False)),
                                aim_bonus=int(sim.get("aim_bonus", 0)),
                                force_impaled=(hen.get("impaled", 0) > 0),
                                apply_enemy_caps=False,
                                bonus_melodies=int(sim.get("new_melodies_cnt") or 0),
                                arrows_available=sim.get("arrows"),
                                flutter_override=hen.get("flutter", 0),
                                current_player_block=new_blk,
                                enemy_doom_override=hen.get("doom", 0),
                                slow_override=hen.get("slow", 0),
                                current_stars=sim["stars"],
                                melodies=sim.get("melodies"),
                                quietus_bonus_mult=pre_quietus_mult,
                                dislike_you_pct=int(hen.get("dislike_you") or 0),
                                honing_bonus_pct=pre_honing_pct,
                                serrated_arrows_pct=pre_serrated_pct,
                            )
                            if ctype == "Attack" and pen_nib_active_on_this_card:
                                eff_rep *= 2
                            if pre_card_str != 0 and ctype == "Attack":
                                _hv = _calc_vuln_mult(hen["vuln"] > 0, cruelty_pct, int(hen.get("debilitate") or 0) > 0)
                                _hw = _player_atk_debuff_mult(player)
                                _hsl = (1.0 + 0.10 * int(hen.get("slow") or 0)) if hen.get("has_slow") else 1.0
                                _hs = int(pre_card_str * card_hits * _hw * _hv * _hsl) * replay_mult if pre_card_str > 0 else math.floor(pre_card_str * _hw * _hv * _hsl) * card_hits * replay_mult
                                if pen_nib_active_on_this_card:
                                    _hs *= 2
                                eff_rep = max(0, eff_rep + _hs)
                            if jit_dmg_delta != 0:
                                eff_rep = max(0, eff_rep + jit_dmg_delta)
                            _apply_sim_damage_to_enemy(hen, eff_rep, hits=1, blockable=True, is_powered_attack=is_powered_atk_bs)
                            if ctype == "Attack" and hen["thorns"] > 0:
                                card_thorns = hen["thorns"]
                                new_thorns += card_thorns
                                blk_absorbed = min(new_blk, card_thorns)
                                new_blk -= blk_absorbed
                                unblk_thorns = card_thorns - blk_absorbed
                                if unblk_thorns > 0:
                                    if hp - (new_self_hp + new_self_dmg_unblk + unblk_thorns) <= 0:
                                        _thorns_pruned = True
                                        break
                                    new_self_dmg_unblk += unblk_thorns
                        if _thorns_pruned:
                            break
                        new_wave_kills = [
                            hen["id"] for hen in new_enemies
                            if hen["id"] in pre_wave_alive and hen["id"] not in echo_seen_dead and hen["hp"] <= 0
                        ]
                        echo_seen_dead.update(new_wave_kills)
                        pending_echo += len(new_wave_kills)
                    if _thorns_pruned:
                        continue
                if deferred_post_dmg_blk > 0 and t_en:
                    fist_hp_dmg = max(0, _pre_t_hp_fist - t_en["hp"])
                    eff_fist_blk = min(deferred_post_dmg_blk, fist_hp_dmg) if "unblocked" in desc_low else (deferred_post_dmg_blk if dmg_dealt > 0 else 0)
                    if eff_fist_blk > 0:
                        new_blk += eff_fist_blk
                        new_orichalcum = False
                if norm_cid == "RAIN_SHOT" and t_en:
                    rain_splash = max(0, _pre_t_hp_rain - t_en["hp"])
                    if rain_splash > 0:
                        for hen in new_enemies:
                            if hen["id"] != t_en["id"] and not is_enemy_dead_pre_attack(hen, cur_accel, sim_node=sim):
                                _apply_sim_damage_to_enemy(hen, rain_splash, hits=1, blockable=True, count_hit=False)
                if norm_cid == "TIMBER" and t_en and t_en["hp"] <= 0 and _pre_t_hp_timber > 0:
                    _m_tmb = re.search(r"kills?\s+an\s+enemy,\s*deal\s+(\d+)\s+damage\s+to\s+all\s+enemies", desc_low)
                    timber_splash = int(_m_tmb.group(1)) if _m_tmb else (35 if is_upg else 30)
                    for hen in new_enemies:
                        if hen["id"] != t_en["id"] and not is_enemy_dead_pre_attack(hen, cur_accel, sim_node=sim):
                            _apply_sim_damage_to_enemy(hen, timber_splash, hits=1, blockable=True, count_hit=False)
                if is_blossom_stretch and t_en:
                    blossom_hp_dmg = max(0, _pre_t_hp_blossom - t_en["hp"])
                    if blossom_hp_dmg > 0:
                        new_stretch += _estimate_stretch_gain(card, dmg_dealt=blossom_hp_dmg)
            _resolve_enemy_deaths_post_dmg()
            # Per-card triggers (Gravity, Strangle, Letter Opener, etc.)
            cur_alive_count = sum(1 for e in new_enemies if e.get("hp", 0) > 0 and not e.get("is_dead"))
            trig_aoe, trig_tgt, trig_hp = compute_per_card_trigger_damage(
                card, t_en["raw_ref"], player, alive_enemy_count=cur_alive_count, include_kusarigama=False, split_aoe=True
            )
            if trig_aoe > 0:
                for hen in new_enemies:
                    if hen.get("hp", 0) > 0:
                        _apply_sim_damage_to_enemy(hen, trig_aoe, hits=1, blockable=True)
            if trig_tgt > 0 and t_en and t_en.get("hp", 0) > 0:
                _apply_sim_damage_to_enemy(t_en, trig_tgt, hits=1, blockable=True)
            if trig_hp > 0 and t_en and t_en.get("hp", 0) > 0:
                _apply_sim_damage_to_enemy(t_en, trig_hp, hits=1, blockable=False)

            # Active JIT post-card damage proc from earlier cards this turn (e.g. Choking)
            if sim.get("post_card_dmg_proc", 0.0) > 0:
                proc_d = int(round(float(sim["post_card_dmg_proc"])))
                if proc_d > 0:
                    new_jit_proc_ticks += 1
                    for hen in new_enemies:
                        if hen["hp"] <= 0:
                            continue
                        _apply_sim_damage_to_enemy(hen, proc_d, hits=1, blockable=True)
            # DEBILITATE: Vulnerable and Weak are twice as effective against the target for 2/3 turns
            if norm_cid == "DEBILITATE" and t_en and t_en.get("hp", 0) > 0:
                _deb_add = (3 if is_upg else 2) * replay_mult
                if t_en.get("artifact", 0) > 0:
                    t_en["artifact"] -= 1
                else:
                    t_en["debilitate"] = int(t_en.get("debilitate") or 0) + _deb_add
                    util += 10.0 * replay_mult
            # Vulnerable / Molten Fist / Dominate / Weak / Strength-Down / Poison / Doom applications
            # Respect card description order against Artifact (e.g. PUTREFY / FALLING_STAR apply Weak BEFORE Vulnerable).
            vuln_applied_cnt_bs = 0
            _pos_vuln = desc_low.find("vulnerable")
            _pos_weak = desc_low.find("weak")
            _weak_before_vuln = (0 <= _pos_weak < _pos_vuln) or (norm_cid in ("PUTREFY", "FALLING_STAR"))

            def _apply_vuln_bs() -> None:
                nonlocal vuln_applied_cnt_bs
                if applies_vulnerable(card) and (cid not in ("UPROOT", "NAIL") or (t_en and t_en.get("impaled", 0) > 0)):
                    m_vuln_amt = re.search(r"\bapply\s+(\d+)\s+vulnerable\b", desc_low)
                    _v_add = int(m_vuln_amt.group(1)) if m_vuln_amt else (4 if (norm_cid == "TREMBLE" and is_upg) else (2 if (norm_cid == "DOMINATE" and is_upg) else (1 if norm_cid in ("TAUNT", "THUNDERCLAP", "DOMINATE") else 2)))
                    for hen in hit_targets:
                        if hen.get("artifact", 0) > 0:
                            hen["artifact"] -= 1
                        else:
                            hen["vuln"] += _v_add * replay_mult
                            vuln_applied_cnt_bs += replay_mult

            def _apply_weak_str_bs() -> None:
                if applies_weak_or_str_down(card) and (cid != "NAIL" or (t_en and t_en.get("impaled", 0) > 0)):
                    is_x_cost_debuff = str(card.get("cost", "")).upper() == "X"
                    x_debuff_val = _card_effective_x_yield(card, sim["energy"], player) if is_x_cost_debuff else 0
                    m_str_loss = (
                        re.search(r"(?:all\s+enemies|enemies|enemy)\s+loses?\s+(\d+)\s+strength", desc_low)
                        if ("lose" in desc_low and "strength" in desc_low)
                        else None
                    )
                    is_lose_x_str = bool(_RE_STR_LOSS_X.search(desc_low)) if ("lose" in desc_low and "strength" in desc_low) else False
                    is_apply_x_weak = bool(_RE_APPLY_WEAK_X.search(desc_low)) if ("apply" in desc_low and "weak" in desc_low) else False
                    for hen in hit_targets:
                        if hen.get("artifact", 0) > 0:
                            hen["artifact"] -= 1
                        else:
                            if m_str_loss:
                                new_str_down[hen["id"]] = new_str_down.get(hen["id"], 0) + int(m_str_loss.group(1)) * replay_mult
                            elif is_x_cost_debuff and is_lose_x_str:
                                new_str_down[hen["id"]] = new_str_down.get(hen["id"], 0) + x_debuff_val * replay_mult
                            if is_x_cost_debuff and is_apply_x_weak:
                                hen["weak"] += x_debuff_val * replay_mult
                            elif not m_str_loss and not is_lose_x_str:
                                _m_wk = re.search(r"\bapply\s+(\d+)\s+weak\b", desc_low)
                                _wk_amt = int(_m_wk.group(1)) if _m_wk else (2 if ("leg_sweep" in norm_cid.lower() or "neutralize" not in norm_cid.lower()) else 1)
                                hen["weak"] += _wk_amt * replay_mult

            if _weak_before_vuln:
                _apply_weak_str_bs()
                _apply_vuln_bs()
            else:
                _apply_vuln_bs()
            # Molten Fist(+): double enemy's Vulnerable (blocked by Artifact)
            if (norm_cid == "MOLTEN_FIST" or "double the enemy's vulnerable" in desc_low) and t_en:
                if t_en.get("artifact", 0) > 0:
                    t_en["artifact"] -= 1
                elif t_en.get("vuln", 0) > 0:
                    t_en["vuln"] = int(t_en["vuln"]) * (2 ** replay_mult)
                    vuln_applied_cnt_bs += replay_mult
            # Dominate(+): gain 1 Strength per Vulnerable stack on target (0 Str & heavy penalty if wasted into Artifact!)
            if (norm_cid == "DOMINATE" or "strength for each vulnerable" in desc_low) and t_en:
                _dom_vuln = int(t_en.get("vuln") or 0)
                if _dom_vuln > 0:
                    _dom_str = _dom_vuln * replay_mult
                    new_str += _dom_str
                    util += _dom_str * 9.0
                else:
                    util -= 25.0
            if not _weak_before_vuln:
                _apply_weak_str_bs()
            # Enchantment: Inky (sts2.dll IL: applies 1 Weak to target or all enemies if AllEnemies)
            if p0_on and "INKY" in _extract_card_enchantment(card):
                for hen in hit_targets:
                    if hen.get("artifact", 0) > 0:
                        hen["artifact"] -= 1
                    else:
                        hen["weak"] += 1 * replay_mult

            if norm_cid == "DISLIKE_YOU" and t_en and t_en.get("hp", 0) > 0:
                if t_en.get("artifact", 0) > 0:
                    t_en["artifact"] -= 1
                else:
                    t_en["dislike_you"] = max(int(t_en.get("dislike_you") or 0), 75 if is_upg else 50)
            p_add, acc_add, p_now = estimate_card_poison(
                card, enemy=t_en["raw_ref"], player=player, alive_enemy_count=cur_alive_count, enemy_poison_override=t_en["poison"]
            )
            if p_add > 0:
                _other_leader_alive_p = any(
                    (not oe.get("is_minion")) and oe.get("hp", 0) > 0
                    for oe in new_enemies
                )
                # `estimate_card_poison` already multiplies by card Replay; only apply Burst doubling here.
                _p_burst_mult = 2 if _burst_doubled_card else 1
                for hen in hit_targets:
                    _applied_any_p = False
                    for _ in range(_p_burst_mult):
                        if hen.get("artifact", 0) > 0:
                            hen["artifact"] -= 1
                        else:
                            hen["poison"] += p_add
                            _applied_any_p = True
                            if p_now:
                                _apply_sim_damage_to_enemy(hen, hen["poison"], hits=1, blockable=False, count_hit=False)
                    if _applied_any_p and (not is_aoe) and _other_leader_alive_p and _is_reviving_or_fleeing_minion(hen.get("raw_ref") or {}):
                        util -= 18.0 * replay_mult
            if acc_add > 0:
                new_accel += acc_add

            d_add, imm_doom = estimate_card_doom(
                card, enemy=t_en["raw_ref"], player=player, attack_dmg_dealt=dmg_dealt,
                enemy_doom_override=t_en.get("doom", 0),
            )
            if d_add > 0:
                for hen in hit_targets:
                    if hen.get("artifact", 0) > 0:
                        hen["artifact"] -= 1
                    else:
                        hen["doom"] += d_add
                        if imm_doom and hen["hp"] <= hen["doom"]:
                            hen["hp"] = 0

            new_maul_bonus = sim.get("maul_bonus", 0)
            if cid == "MAUL":
                m_inc_match = _RE_INC_MAUL.search(desc_low) if "maul" in desc_low else None
                m_inc = int(m_inc_match.group(1)) if m_inc_match else (3 if is_upg else 2)
                new_maul_bonus += m_inc * replay_mult

            m_strangle = _RE_STRANGLE.search(desc_low) if ("whenever" in desc_low and "loses" in desc_low) else None
            if m_strangle and t_en:
                t_en["strangle"] = t_en.get("strangle", 0) + int(m_strangle.group(1)) * replay_mult

            # Osty sequencing updates
            if is_osty_attack(card) and sim.get("osty_alive", False) and (dmg_dealt > 0 or is_aoe):
                new_osty_attacks += replay_mult
            if cid == "SIC_EM":
                # v0.115.0 catalog: "Osty deals 5(6) damage. Whenever Osty hits this enemy this turn, Summon 3(4)."
                sic_amt = 4 if is_upg else 3
                if t_en:
                    t_en["sic_em"] = int(t_en.get("sic_em") or 0) + sic_amt * replay_mult
                if dmg_dealt > 0:
                    _s_add = sic_amt * replay_mult
                    new_osty_alive = True
                    new_osty_hp += _s_add
                    new_osty_max_hp += _s_add
                    new_osty += _s_add
            elif is_osty_attack(card) and dmg_dealt > 0:
                sic_gain = 0
                for _sen in hit_targets:
                    if _sen and int(_sen.get("sic_em") or 0) > 0:
                        sic_gain += int(_sen["sic_em"]) * replay_mult
                if sic_gain > 0:
                    new_osty_alive = True
                    new_osty_hp += sic_gain
                    new_osty_max_hp += sic_gain
                    new_osty += sic_gain

            # Fool Arrow / Impaled / Aim / Bound tracking
            pre_target_impaled = t_en.get("impaled", 0) if t_en else 0
            new_arrows_bs = sim.get("arrows")
            pre_arrows_bs = new_arrows_bs
            new_aim_used_bs = bool(sim.get("aim_used", False))
            new_aim_bonus_bs = int(sim.get("aim_bonus", 0))
            any_dislodged_bs = False
            if _card_shoots_arrow(card):
                if new_arrows_bs is not None:
                    new_arrows_bs = max(0, new_arrows_bs - replay_mult)
                if t_en:
                    t_en["impaled"] = t_en.get("impaled", 0) + 3 * replay_mult
                    if pre_target_intangible and t_en["hp"] > 0:
                        util -= 8.0
                # sts2.dll IL verified: ExplosiveArrowsPower.AfterArrowImpaled fires unconditionally
                # even when target was already Impaled (ValueProp.Unpowered AoE, blockable).
                if pre_explosive_arrows > 0:
                    _exp_aoe_dmg = pre_explosive_arrows * replay_mult
                    for _een in new_enemies:
                        if not is_enemy_dead_pre_attack(_een, cur_accel, sim_node=sim):
                            _apply_sim_damage_to_enemy(_een, _exp_aoe_dmg, hits=1, blockable=True, count_hit=False)
                new_aim_used_bs = True
                new_aim_bonus_bs = 0
                if p0_on and new_show_off_active:
                    _so_killed = any(
                        pe.get("hp", 0) > 0
                        and ne.get("hp", 0) <= 0
                        and not enemy_has_status(ne.get("raw_ref") or {}, "ILLUSION")
                        for pe, ne in zip(sim["enemies"], new_enemies)
                    )
                    if not is_final_boss_bs:
                        if _so_killed:
                            util += 26.0
                            new_meta_gain += 1.2
                        else:
                            util -= 10.0
                    new_show_off_active = False
            elif _card_dislodges_arrow(card) and t_en:
                if pre_target_impaled > 0:
                    t_en["impaled"] = max(0, pre_target_impaled - 3)
                    dislodged_bs = ((pre_target_impaled + 2) // 3) - ((t_en["impaled"] + 2) // 3)
                    if dislodged_bs > 0:
                        any_dislodged_bs = True
                        if new_arrows_bs is not None:
                            new_arrows_bs += dislodged_bs
                    util += 8.0
                elif norm_cid == "WREST" or any(_card_shoots_arrow(playable_cards[idx2]) for idx2 in sim["remaining"] if idx2 != c_idx):
                    util -= 8.0
            elif ctype == "Attack" and card_hits > 0:
                total_hits_bs = max(1, card_hits * replay_mult)
                target_dislodged_bs = 0
                for hen in hit_targets:
                    if not hen:
                        continue
                    h_pre_imp = hen.get("impaled", 0)
                    if h_pre_imp <= 0:
                        continue
                    h_new_imp = max(0, h_pre_imp - total_hits_bs)
                    h_dislodged = ((h_pre_imp + 2) // 3) - ((h_new_imp + 2) // 3)
                    hen["impaled"] = h_new_imp
                    if h_dislodged > 0:
                        any_dislodged_bs = True
                    if hen is t_en:
                        target_dislodged_bs = h_dislodged
                    if new_arrows_bs is not None and h_dislodged > 0:
                        new_arrows_bs += h_dislodged
                if cid == "EPIC_RETRIEVAL" and target_dislodged_bs > 0:
                    rem_e += _epic_retrieval_energy_gain(card) * target_dislodged_bs
            for hen in new_enemies:
                if hen and hen.get("hp", 0) <= 0 and hen.get("impaled", 0) > 0:
                    rem_arrows_bs = (hen["impaled"] + 2) // 3
                    hen["impaled"] = 0
                    if new_arrows_bs is not None:
                        new_arrows_bs += rem_arrows_bs
            if any_dislodged_bs and new_yah_pending > 0:
                rem_e += new_yah_pending
                new_yah_pending = 0
            if cid == "QUIVER" and new_arrows_bs is not None:
                new_arrows_bs += (2 if is_upg else 1) * replay_mult
            if cid == "BOW_SMACK" and t_en and pre_target_impaled > 0:
                rem_e += 1 * replay_mult
            if cid == "KI_HOP" and t_en and pre_target_impaled > 0:
                util += 10.0
            aim_gain_bs = _card_aim_gain_now(card, sim["energy"], player=player)
            if aim_gain_bs > 0:
                new_aim_bonus_bs += aim_gain_bs
            _card_mels_bs = _card_melodies(card)
            _gained_mels_bs = _card_mels_bs - sim.get("melodies", frozenset())
            new_melodies_bs = sim.get("melodies", frozenset()) | _card_mels_bs
            max_new_mel_bs = max(0, 3 - init_melody_count_bs)
            new_melodies_cnt_bs = min(max_new_mel_bs, int(sim.get("new_melodies_cnt") or 0) + len(_gained_mels_bs))
            new_uncertain_mel_bs = bool(sim.get("used_uncertain_melody_bonus", False))
            if (
                not exact_melodies_bs
                and 0 < init_melody_count_bs < 3
                and int(sim.get("new_melodies_cnt") or 0) > 0
                and norm_cid in ("RHYTHM_STRIKE", "MELODIC_SHOT")
            ):
                new_uncertain_mel_bs = True
            new_violent_chord_ready = bool(sim.get("violent_chord_ready", False))
            if new_violent_chord_ready and "WAH" in _card_mels_bs:
                for hen in new_enemies:
                    if hen["hp"] > 0 and not is_enemy_dead_pre_attack(hen, cur_accel, sim_node=sim):
                        _apply_sim_damage_to_enemy(hen, violent_chord_amt_bs, hits=1, blockable=True)
                new_violent_chord_ready = False
                if not exact_melodies_bs and init_melody_count_bs > 0:
                    new_uncertain_mel_bs = True
            _resolve_enemy_deaths_post_dmg()
            _returns_to_hand_bs = (
                ("return this card to your hand" in desc_low and "next turn" not in desc_low)
                or (norm_cid == "TRICK_SHOT" and (not desc_low or "return" in desc_low))
            ) and norm_cid != "BOUNCE"
            new_shoot_played_to_discard = bool(sim.get("shoot_played_to_discard", False)) or (
                _card_shoots_arrow(card) and (not _returns_to_hand_bs) and "exhaust" not in desc_low
            )
            if ("from your discard" in desc_low and "shoot" in desc_low) or (
                norm_cid == "ARROW_STAB" and (not desc_low or "discard" in desc_low)
            ):
                disc_cards_bs = list(player.get("discard_pile") or [])
                has_shoot_in_discard_bs = (
                    any(_card_shoots_arrow(dc) for dc in disc_cards_bs)
                    or bool(sim.get("shoot_played_to_discard", False))
                )
                hand_count_after_play = len(hand) - len(sim["trace"]) - 1
                if has_shoot_in_discard_bs and hand_count_after_play < 10:
                    if pre_arrows_bs is None or pre_arrows_bs > 0:
                        has_zero_cost_shoot = any(
                            _card_shoots_arrow(dc) and get_card_energy_cost(dc, rem_e) == 0
                            for dc in disc_cards_bs
                        )
                        util += 14.0 if (rem_e >= 1 or has_zero_cost_shoot) else 10.0
                    else:
                        has_arrow_source_rem = any(
                            idx2 != c_idx and (
                                _card_dislodges_arrow(playable_cards[idx2])
                                or _norm_card_id(playable_cards[idx2].get("id")) == "QUIVER"
                                or (playable_cards[idx2].get("type") == "Attack" and any(hen.get("impaled", 0) > 0 for hen in new_enemies))
                            )
                            for idx2 in sim["remaining"]
                        )
                        if has_arrow_source_rem:
                            util -= 6.0
            new_bounce_returned = int(sim.get("bounce_returned", 0)) + (
                replay_mult if (norm_cid == "BOUNCE" or "next turn, return this card to your hand" in desc_low) else 0
            )
            new_motif_amt = int(sim.get("motif_amt") or 0) + (replay_mult if norm_cid == "MOTIF" else 0)
            new_tune_amt = int(sim.get("tune_amt") or 0) + (replay_mult if norm_cid == "TUNE" else 0)
            if "KI" in _gained_mels_bs and new_tune_amt > 0:
                util += 7.0 * new_tune_amt
            cur_plays_cap_bs = sim.get("rem_plays_cap")
            next_plays_cap_bs = (cur_plays_cap_bs - 1) if cur_plays_cap_bs is not None else None
            _card_cap_bs = _card_post_play_limit(card)
            if _card_cap_bs is not None:
                next_plays_cap_bs = _card_cap_bs if next_plays_cap_bs is None else min(next_plays_cap_bs, _card_cap_bs)
            # Ordering tie-breakers:
            # 1. Play non-Retained copies before Retained copies so Retained cards stay in hand at EOT!
            kw_names_sim = [str(k.get("name", "")).lower() for k in (card.get("keywords") or []) if isinstance(k, dict)]
            if "retain" in desc_low or "retain" in kw_names_sim:
                util -= 1.2
            # 2. Play SNAP after other playable cards planned for this turn so Retain goes onto an unplayed card!
            if cid == "SNAP" and rem_e >= 1 and len(sim["remaining"]) > 1:
                util -= 2.5
            # 2b. Avoid forcing Retain onto an unplayable Status/Curse when it is the only remaining card in hand!
            if norm_cid == "SNAP" and len(sim["remaining"]) <= 1:
                _has_unplayable_hazard_only = any(
                    str(c2.get("type") or "").strip().lower() in ("status", "curse")
                    for c2 in hand
                )
                if _has_unplayable_hazard_only:
                    util -= 60.0
            # 2c. Avoid burning X-cost (especially Retain) Attacks into Intangible enemies unless lethal!
            if (
                ctype == "Attack"
                and _is_x_cost_card(card)
                and pre_target_intangible
                and t_en
                and t_en.get("hp", 0) > 0
            ):
                _x_intan_pen = 35.0 + 10.0 * max(0, int(sim["energy"]))
                if "retain" in desc_low or "retain" in kw_names_sim:
                    _x_intan_pen += 20.0
                util -= _x_intan_pen
            # 3. Play random-exhaust / random-discard cards (e.g. unupgraded True Grit) strictly AFTER other affordable cards!
            if (not _arm_rm_rand_exh) and ("random" in desc_low and ("exhaust" in desc_low or "discard" in desc_low)):
                _rem_safe_playable = sum(
                    1 for idx2 in sim["remaining"]
                    if idx2 != c_idx
                    and get_card_energy_cost(playable_cards[idx2], rem_e) <= rem_e
                    and get_card_star_cost(playable_cards[idx2]) <= rem_s
                    and str(playable_cards[idx2].get("type") or "").strip().lower() not in ("status", "curse")
                    and not ("random" in str(playable_cards[idx2].get("description") or "").lower() and ("exhaust" in str(playable_cards[idx2].get("description") or "").lower() or "discard" in str(playable_cards[idx2].get("description") or "").lower()))
                )
                if _rem_safe_playable > 0:
                    util -= min(12.0, 2.5 * _rem_safe_playable)

            # Utility value for Powers, Engine skills, and Draw cards (Rollout-on-Observation)
            is_turn_ended = False
            if "end your turn" in desc_low or cid == "VOID_FORM":
                is_turn_ended = True
                rem_e = 0
                rem_s = 0
            if ctype == "Power":
                if not (p0_on and is_final_boss_bs and norm_cid in ("ROYALTIES", "FORBIDDEN_GRIMOIRE")):
                    util += max(18.0, evaluate_card(card) * 0.32)
            elif is_scaling_or_engine_skill(card, alive_enemies=alive_enemies, orbs=orbs, hand=hand, energy=sim["energy"], player=player):
                util += 11.0 * replay_mult
            # Accurate delayed / reactive Skill utility in Beam Search (keeps estimate_card_damage == 0
            # so solve_lethal_knapsack & block-skip guards never hallucinate same-turn lethal!)
            if norm_cid in ("THE_BOMB", "GOD_BYRD", "FLAME_BARRIER"):
                _surv_dr = [
                    en for en in new_enemies
                    if en.get("hp", 0) > 0
                    and not en.get("is_dying")
                    and not is_enemy_dead_pre_attack(en, cur_accel, sim_node=sim)
                    and not is_enemy_doomed_post_attack(en, cur_accel, sim_node=sim)
                ]
                if norm_cid == "THE_BOMB" and _surv_dr:
                    _bomb_dmg = 50 if is_upg else 40
                    _tot_rem_hp = sum(
                        max(0, int(en["hp"]) - int(en.get("poison") or 0) - int(en.get("doom") or 0))
                        for en in _surv_dr
                    )
                    if _tot_rem_hp >= 28:
                        _bomb_rate = 1.45 if _tot_rem_hp >= 40 else 0.80
                        _eff_bomb = sum(
                            min(_bomb_dmg, max(0, int(en["hp"]) - int(en.get("poison") or 0) - int(en.get("doom") or 0)))
                            * (0.25 if int(en.get("slippery") or 0) > 0 else 1.0)
                            for en in _surv_dr
                        )
                        util += min(160.0, _eff_bomb * _bomb_rate) * replay_mult
                elif norm_cid == "GOD_BYRD" and _surv_dr:
                    _gb_dmg = 40 if is_upg else 30
                    _eff_gb = sum(
                        min(_gb_dmg, max(0, int(en["hp"]) + int(en.get("block") or 0) - int(en.get("poison") or 0) - int(en.get("doom") or 0)))
                        * (0.4 if int(en.get("slippery") or 0) > 0 else 1.0)
                        for en in _surv_dr
                    )
                    util += min(160.0, _eff_gb * 1.80) * replay_mult
                elif norm_cid == "FLAME_BARRIER" and _surv_dr:
                    _fb_thorns = (6 if is_upg else 4) * replay_mult
                    _eff_fb = sum(
                        min(int(en["hp"]) + int(en.get("block") or 0), _fb_thorns * max(1, int(en.get("hits") or 1)))
                        for en in _surv_dr
                        if int(en.get("threat") or 0) > 0
                    )
                    if _eff_fb > 0:
                        util += min(60.0, _eff_fb * 1.6)

            new_has_drawn = sim.get("has_drawn", False)
            has_pile_telemetry = ("draw_pile" in player) or ("discard_pile" in player)
            sieve_draw_cnt = int((sieve_info.get("atomic") or {}).get("draw") or 0)
            is_passive_draw_bs = (
                ctype == "Power"
                or any(p in desc_low for p in ["whenever you draw", "when you draw", "whenever you gain", "at the start of your turn", "at the end of your turn"])
            )
            _is_swift_enc = "SWIFT" in _extract_card_enchantment(card)
            if is_passive_draw_bs and not _is_swift_enc:
                sieve_draw_cnt = 0
            if _is_swift_enc:
                if phase3_on:
                    if str(card.get("enchantment_status") or "").lower() != "disabled":
                        sieve_draw_cnt = max(sieve_draw_cnt, _get_card_enchantment_amount(card, default=1))
                else:
                    sieve_draw_cnt = max(sieve_draw_cnt, 2)
                if len(sim["trace"]) == 0:
                    util += 6.0
            if norm_cid == "STEADY_CADENCE" or "draw 1 card for each melody" in desc_low:
                sieve_draw_cnt = min(3, init_melody_count_bs + new_melodies_cnt_bs)
            elif p0_on and norm_cid == "SCRAWL":
                # sts2.dll Scrawl.cs: Draw MaxCardsInHand(10) - Hand.Count cards.
                sieve_draw_cnt = max(0, 10 - max(0, int(sim.get("hand_count", len(hand))) - 1))
            elif (
                norm_cid in ("WREST", "KI_HOP")
                or "if the enemy is impaled" in desc_low
            ) and pre_target_impaled <= 0:
                sieve_draw_cnt = 0
            elif sieve_draw_cnt == 0 and "draw" in desc_low and not is_passive_draw_bs:
                m_dr = re.search(r"\bdraw\s+(\d+|a|an)\s+cards?\b", desc_low)
                if m_dr:
                    _d_tok = m_dr.group(1)
                    sieve_draw_cnt = 1 if _d_tok in ("a", "an") else int(_d_tok)
            if _arm_extra_draw > 0:
                sieve_draw_cnt += _arm_extra_draw
            # Passive draw triggers from active Powers in beam search (Vicious on Vulnerable, Dark Embrace on Exhaust)
            _vicious_amt_bs = get_player_status_amount(player, "VICIOUS")
            if _vicious_amt_bs > 0 and vuln_applied_cnt_bs > 0:
                sieve_draw_cnt += _vicious_amt_bs * vuln_applied_cnt_bs
            _de_amt_bs = get_player_status_amount(player, "DARK_EMBRACE") + new_de_delta
            _exh_delta_bs = max(0, new_exhausted - sim["exhausted_this_turn"])
            if _de_amt_bs > 0 and _exh_delta_bs > 0:
                sieve_draw_cnt += _de_amt_bs * _exh_delta_bs
            # Single-card / self exhaust triggers Feel No Pain (batch exhaust sites below handle remaining hand counts)
            _fnp_total_bs = get_player_status_amount(player, "FEEL_NO_PAIN") + new_fnp_delta
            _jit_handles_rem_pre = bool(jit.get("blk_per_rem_non_atk") or jit.get("dmg_per_rem_card") or jit.get("consumes_rem_hand"))
            if _fnp_total_bs > 0 and _exh_delta_bs > 0 and norm_cid not in ("SECOND_WIND", "FIEND_FIRE") and not _jit_handles_rem_pre:
                _single_fnp_blk = _exh_delta_bs * _fnp_total_bs * _sm_inc
                new_blk += _single_fnp_blk
                if _single_fnp_blk > 0:
                    new_orichalcum = False
            card_own_draw_cnt = sieve_draw_cnt
            motif_draw_cnt = (
                len(_gained_mels_bs) * int(sim.get("motif_amt") or 0)
                if (_gained_mels_bs and int(sim.get("motif_amt") or 0) > 0)
                else 0
            )
            can_draw_now_bs = (not is_turn_ended) and (not sim["no_draw"]) and (next_plays_cap_bs is None or next_plays_cap_bs > 0)
            self_take_dmg = extract_card_self_take_damage(card, alive_enemies=alive_enemies) * replay_mult
            _galvanic_pruned = False
            if self_take_dmg > 0:
                blocked_self_dmg = min(new_blk, self_take_dmg)
                new_blk -= blocked_self_dmg
                unblocked_self_dmg = self_take_dmg - blocked_self_dmg
                if unblocked_self_dmg > 0:
                    if hp - (new_self_hp + new_self_dmg_unblk + unblocked_self_dmg) <= 0:
                        _galvanic_pruned = True
                    else:
                        new_self_dmg_unblk += unblocked_self_dmg
            if _galvanic_pruned:
                continue
            sim_for_ev = None
            if can_draw_now_bs and has_pile_telemetry and (card_own_draw_cnt > 0 or motif_draw_cnt > 0):
                sim_for_ev = dict(sim)
                sim_for_ev["energy"] = rem_e
                sim_for_ev["stars"] = rem_s
                sim_for_ev["block"] = new_blk
                sim_for_ev["enemies"] = new_enemies
                sim_for_ev["thorns_taken"] = new_thorns
                sim_for_ev["str_down"] = new_str_down
                sim_for_ev["bonus_accel"] = new_accel
                sim_for_ev["osty_hp"] = new_osty_hp
                sim_for_ev["osty_alive"] = new_osty_alive
            card_grants_retain_hand_bs = _card_grants_retain_hand(norm_cid, desc_low, new_melodies_bs)
            new_retain_hand = bool(sim.get("retain_hand", False)) or card_grants_retain_hand_bs
            if can_draw_now_bs and card_own_draw_cnt > 0:
                dr_cnt = card_own_draw_cnt * replay_mult
                disc_pen = 4.0 if "discard" in desc_low else 0.0
                is_steady_cadence_draw = (norm_cid == "STEADY_CADENCE" or "draw 1 card for each melody" in desc_low)
                if not new_has_drawn:
                    if has_pile_telemetry:
                        draw_ev = evaluate_draw_action_expected_value(
                            dr_cnt,
                            sim_for_ev,
                            player,
                            alive_enemies,
                            retain_hand_drawn=card_grants_retain_hand_bs,
                        )
                        # Non-hazard pure block+draw card (e.g. Backflip) at 0 rem_e still cycles the deck safely
                        if draw_ev < 0 and rem_e == 0 and is_block_card(card) and ("discard" not in desc_low) and not player_has_relic(player, "ICE_CREAM"):
                            _dp_c = list(player.get("draw_pile") or [])
                            _dc_c = list(player.get("discard_pile") or [])
                            _exp_h, _wb_h, _wh_h = _compute_draw_hazard_risk(dr_cnt, _dp_c, _dc_c, hand_size_after=int(sim.get("hand_count", len(hand))) + dr_cnt)
                            if _exp_h == 0 and not any(_is_status_or_curse_card(c_p) for c_p in _dp_c):
                                draw_ev = 1.5
                        first_move_bonus = (
                            (3.5 if (rem_e >= 1 or c_cost == 0 or card_grants_retain_hand_bs) else 1.5)
                            if (
                                draw_ev > 0
                                and len(sim["trace"]) == 0
                                and (init_unblk <= acceptable_chip or init_unblk == 0 or c_cost == 0 or rem_e >= 1)
                            )
                            else 0.0
                        )
                        util += draw_ev - disc_pen + first_move_bonus
                        new_has_drawn = True
                    else:
                        if rem_e >= 1 or (c_cost == 0 and len(sim["trace"]) == 0) or card_grants_retain_hand_bs:
                            first_move_bonus = (
                                3.5
                                if len(sim["trace"]) == 0
                                and (init_unblk <= acceptable_chip or init_unblk == 0 or c_cost == 0 or rem_e >= 1)
                                else 0.0
                            )
                            _no_pile_ev = (
                                dr_cnt * (9.5 if rem_e >= 2 else (6.0 if rem_e >= 1 else 4.5))
                                if card_grants_retain_hand_bs
                                else dr_cnt * (9.5 if rem_e >= 2 else 6.0)
                            )
                            util += _no_pile_ev - disc_pen + first_move_bonus
                            new_has_drawn = True
                        elif is_steady_cadence_draw:
                            util += dr_cnt * 2.5 - disc_pen
                            new_has_drawn = True
                        else:
                            util -= 4.0

                elif rem_e >= 1 or c_cost == 0 or card_grants_retain_hand_bs:
                    # Diminishing marginal draw EV for chaining 2nd+ draw cards (e.g. Offering -> Pommel Strike, Adrenaline -> Acrobatics)
                    if has_pile_telemetry:
                        _m_draw_ev = evaluate_draw_action_expected_value(
                            dr_cnt,
                            sim_for_ev,
                            player,
                            alive_enemies,
                            retain_hand_drawn=card_grants_retain_hand_bs,
                        )
                        if _m_draw_ev > 0:
                            util += min(5.0, 0.50 * _m_draw_ev) - (0.5 * disc_pen)
                    elif rem_e >= 1 or card_grants_retain_hand_bs:
                        util += min(5.0, dr_cnt * (2.5 if rem_e >= 2 else 1.5)) - (0.5 * disc_pen)

                # Positive-yield thin-deck cycle / infinite-engine recognition (strictly gated against zero-progress spin loops)
                if has_pile_telemetry and next_plays_cap_bs is None and new_thorns == sim["thorns_taken"]:
                    _dp_lp = list(player.get("draw_pile") or [])
                    _dc_lp = list(player.get("discard_pile") or [])
                    _cycle_len_lp = len(_dp_lp) + len(_dc_lp)
                    _played_cnt_lp = int(player.get("cards_played_this_turn") or 0) + len(sim["trace"])
                    if 0 < _cycle_len_lp <= 8 and rem_e >= sim["energy"] and _played_cnt_lp < 35:
                        _lp_haz, _, _ = _compute_draw_hazard_risk(
                            dr_cnt, _dp_lp, _dc_lp, hand_size_after=int(sim.get("hand_count", len(hand))) + dr_cnt
                        )
                        if _lp_haz == 0:
                            _lp_dmg = any(
                                (ne.get("hp", 0) < oe.get("hp", 0))
                                or (ne.get("block", 0) < oe.get("block", 0))
                                or (ne.get("poison", 0) > oe.get("poison", 0))
                                or (ne.get("doom", 0) > oe.get("doom", 0))
                                for oe, ne in zip(sim["enemies"], new_enemies)
                            )
                            _lp_blk = (new_blk > sim["block"]) and (
                                init_unblk > 0
                                or new_afterimage > 0
                                or get_player_status_amount(player, "BARRICADE") > 0
                                or get_player_status_amount(player, "JUGGERNAUT") > 0
                            )
                            _lp_scale = (
                                new_str > sim["str"]
                                or new_dex > sim["dex"]
                                or new_focus > sim["focus"]
                                or new_plating_delta > sim.get("plating_delta", 0)
                            )
                            if _lp_dmg or _lp_blk or _lp_scale:
                                util += 60.0

            # Deck-thinning cycle bonus for targeted/hand exhaust cards (Burning Pact / True Grit / Purity) in multi-turn fights
            if norm_cid in ("BURNING_PACT", "TRUE_GRIT", "PURITY"):
                _surv_hp_thin = sum(
                    max(0, int(en.get("hp") or 0))
                    for en in new_enemies
                    if en.get("hp", 0) > 0 and not en.get("is_minion")
                )
                if _surv_hp_thin >= 50:
                    _sc_unplay = sum(
                        1 for _hc in hand if (not _hc.get("can_play")) and _is_status_or_curse_card(_hc)
                    )
                    _sc_play = sum(
                        1 for idx2 in sim["remaining"]
                        if idx2 != c_idx and _is_status_or_curse_card(playable_cards[idx2])
                    )
                    _junk_sc = min(int(sim.get("unplayable_all_cnt", init_unplayable_all)), _sc_unplay) + _sc_play
                    _basic_rem = sum(
                        1 for idx2 in sim["remaining"]
                        if idx2 != c_idx and _is_basic_starter_card(playable_cards[idx2])
                    )
                    _slots_thin = min(2, purge_cnt if purge_cnt > 0 else 1)
                    if _junk_sc > 0:
                        util += min(10.0, 5.5 * min(_slots_thin, _junk_sc))
                    elif _basic_rem > 0:
                        util += min(8.0, 3.0 * min(_slots_thin, _basic_rem))
            if can_draw_now_bs and motif_draw_cnt > 0:
                if has_pile_telemetry:
                    motif_ev = evaluate_draw_action_expected_value(motif_draw_cnt, sim_for_ev, player, alive_enemies)
                    if (player.get("draw_pile") or player.get("discard_pile")):
                        motif_ev = max(motif_ev, 2.0 * motif_draw_cnt)
                    util += motif_ev
                else:
                    util += motif_draw_cnt * (6.0 if rem_e >= 1 else 2.5)
            if tutor_mode_bs is not None:
                if "draw_pile" in player and _tut_cnt > 0:
                    _has_exh_kw = ("exhaust" in desc_low) or any(
                        "exhaust" in (str(k.get("name") or k.get("id") or "") if isinstance(k, dict) else str(k)).lower()
                        for k in (card.get("keywords") or [])
                    )
                    _exh_tax = 2.0 if _has_exh_kw else 0.0
                    if _tut_best <= 0 and rem_e == 0:
                        util -= 8.0
                    else:
                        util += max(2.0, _tut_best) - _exh_tax
                else:
                    util += 10.0
            new_pw_plays = int(sim.get("pw_plays") or 0)
            _keep_in_hand_pw = (
                norm_cid == "PARTICLE_WALL"
                and s_cost > 0
                and new_pw_plays < 6
                and "exhaust" not in desc_low
                and not _card_has_keyword(card, "exhaust")
            )
            if _keep_in_hand_pw:
                new_rem = sim["remaining"]
                new_pw_plays += 1
            else:
                new_rem = sim["remaining"][:r_pos] + sim["remaining"][r_pos + 1 :]

            # CHO_CHORUS (STS2 v0.115.0 IL): snapshots Hand Wah/Ki cards left-to-right and AutoPlays them free (target=null).
            cho_chorus_dropped_cnt = 0
            if norm_cid == "CHO_CHORUS" and new_rem:
                _cc_targets = sorted(
                    [
                        idx2 for idx2 in new_rem
                        if ("WAH" in _card_melodies(playable_cards[idx2]) or "KI" in _card_melodies(playable_cards[idx2]))
                    ],
                    key=lambda idx2: int(playable_cards[idx2].get("index", idx2)),
                )
                if _cc_targets:
                    _cc_set = set(_cc_targets)
                    new_rem = tuple(idx2 for idx2 in new_rem if idx2 not in _cc_set)
                    cho_chorus_dropped_cnt = len(_cc_targets)
                    for _ac_idx in _cc_targets:
                        _ac = playable_cards[_ac_idx]
                        _ac_id = _norm_card_id(_ac.get("id"))
                        _ac_desc = str(_ac.get("description") or "").lower()
                        _ac_upg = bool(_ac.get("upgraded")) or str(_ac.get("name") or "").endswith("+")
                        _ac_mels = _card_melodies(_ac)
                        _ac_reps = 1 + get_card_replay_count(_ac)
                        if ("WAH" in _ac_mels or "CHO" in _ac_mels) and _ac_id != "KI_VERSE" and new_ki_verse_charges > 0:
                            _ac_reps += 1
                            new_ki_verse_charges -= 1
                        if _ac_id == "KI_VERSE":
                            new_ki_verse_charges += (2 if _ac_upg else 1) * _ac_reps
                        _ac_cur_mel_cnt = init_melody_count_bs + int(new_melodies_cnt_bs)
                        if is_block_card(_ac) and not _is_summon_only_card(_ac):
                            _ac_blk = estimate_card_block(
                                _ac, current_energy=sim["energy"], player=player,
                                alive_enemies=alive_enemies, current_player_block=new_blk,
                                arrows_available=new_arrows_bs, melody_count=_ac_cur_mel_cnt,
                            ) * _ac_reps
                            if _ac_blk > 0:
                                _ac_frail = 0.75 if get_player_status_amount(player, "FRAIL") > 0 else 1.0
                                _ac_apps = _estimate_card_block_applications(_ac, player=player, arrows_available=new_arrows_bs, melody_count=_ac_cur_mel_cnt)
                                _ac_s_delta = new_stretch - init_stretch
                                if _ac_s_delta != 0:
                                    _ac_blk = max(0, _ac_blk + int(_ac_s_delta * _ac_frail) * _ac_apps * _ac_reps)
                                if _ac_id != "CHO_KI" and "stretch is not consumed" not in _ac_desc and "regain any spent stretch" not in _ac_desc:
                                    new_stretch = 0
                                new_blk += _ac_blk * _sm_inc
                                new_orichalcum = False
                        _ac_s_gain = _estimate_stretch_gain(_ac) * _ac_reps
                        if _ac_s_gain > 0:
                            new_stretch += _ac_s_gain
                        _ac_aim = _card_aim_gain_now(_ac, sim["energy"], player=player) * _ac_reps
                        if _ac_aim > 0:
                            new_aim_bonus_bs += _ac_aim
                        _ac_tgt = str(_ac.get("target") or "").lower()
                        _ac_aoe = (_ac_tgt in ("allenemies", "all_enemies") or "all enemies" in _ac_desc)
                        if _ac.get("type") == "Attack" or _ac_aoe:
                            _living_cc = [he for he in new_enemies if he["hp"] > 0]
                            if _living_cc:
                                if _ac_aoe:
                                    for _he in _living_cc:
                                        _ac_d = estimate_card_damage(
                                            _ac, current_energy=sim["energy"], enemy=_he.get("raw_ref"),
                                            player=player, alive_enemies=alive_enemies, arrows_available=new_arrows_bs,
                                            aim_bonus=new_aim_bonus_bs, melodies=new_melodies_bs,
                                        )
                                        if _ac_d > 0:
                                            _apply_sim_damage_to_enemy(_he, _ac_d * _ac_reps, hits=_ac_reps, blockable=True, is_powered_attack=True)
                                else:
                                    _nm_cc = [he for he in _living_cc if not he["is_minion"]] or _living_cc
                                    _cons_en = max(_nm_cc, key=lambda he: int(he.get("hp") or 0))
                                    _ac_d = estimate_card_damage(
                                        _ac, current_energy=sim["energy"], enemy=_cons_en.get("raw_ref"),
                                        player=player, alive_enemies=alive_enemies, arrows_available=new_arrows_bs,
                                        aim_bonus=new_aim_bonus_bs, melodies=new_melodies_bs,
                                    )
                                    if _ac_d > 0:
                                        _apply_sim_damage_to_enemy(_cons_en, _ac_d * _ac_reps, hits=_ac_reps, blockable=True, is_powered_attack=True)
                        _ac_gained = _ac_mels - new_melodies_bs
                        if _ac_gained:
                            new_melodies_bs = new_melodies_bs | _ac_mels
                            new_melodies_cnt_bs = min(max_new_mel_bs, new_melodies_cnt_bs + len(_ac_gained))
                        if "draw " in _ac_desc and "cannot draw" not in _ac_desc:
                            new_has_drawn = True
                        if "next turn, gain" in _ac_desc and "energy" in _ac_desc:
                            _m_nte = re.search(r"gain\s+(\d+)\s+energy", _ac_desc)
                            new_next_turn_energy += (int(_m_nte.group(1)) if _m_nte else 1) * _ac_reps
                    _resolve_enemy_deaths_post_dmg()

            # Thrash: deterministically removes the sole other Attack in hand so advisor never plans playing it afterward
            _thrash_is_det = False
            if norm_cid == "THRASH" or "exhaust a random attack in your hand" in desc_low:
                _other_atks_rem = [idx2 for idx2 in new_rem if playable_cards[idx2].get("type") == "Attack"]
                if len(_other_atks_rem) == 0:
                    _thrash_is_det = True
                elif len(_other_atks_rem) == 1:
                    _exh_atk_idx = _other_atks_rem[0]
                    _exh_atk_card = playable_cards[_exh_atk_idx]
                    new_rem = tuple(idx2 for idx2 in new_rem if idx2 != _exh_atk_idx)
                    new_exhausted += 1
                    if _is_exhaust_pile_replay_card_ce(_exh_atk_card):
                        new_howl_in_exhaust = True
                        util += 24.0
                    _thrash_is_det = True

            # Withering Presence power: every 6 cards played adds Wither into Hand
            wither_tok = "WITHER" if wither_spawn_dmg == 3 else f"WITHER:{wither_spawn_dmg}"
            for hen_wp in new_enemies:
                if hen_wp.get("hp", 0) > 0 and hen_wp.get("withering_presence", 0) > 0:
                    for _ in range(replay_mult):
                        hen_wp["withering_presence"] -= 1
                        if hen_wp["withering_presence"] <= 0:
                            hen_wp["withering_presence"] = 6
                            new_bad_statuses.append(wither_tok)

            # SlowPower (Bygone Effigy): AfterCardPlayed increments SlowAmount (+10% Attack damage per card this turn).
            # Defer FIEND_FIRE increment until after its deferred hand-exhaust hits resolve below.
            if cid != "FIEND_FIRE":
                for hen_sl in new_enemies:
                    if hen_sl.get("hp", 0) > 0 and hen_sl.get("has_slow"):
                        hen_sl["slow"] = int(hen_sl.get("slow") or 0) + replay_mult

            # Discard hand card synergy (Sly free auto-play + EOT status purge matching handle_hand_select)
            sly_thorns_pruned = False
            sly_discarded_cnt = 0
            if is_discard_hand_card and disc_slots > 0:
                rem_disc_slots = disc_slots
                if hp <= 12 and new_bad_statuses:
                    rem_disc_slots = _purge_bad_statuses_list(new_bad_statuses, rem_disc_slots)
                sly_cands = [
                    (_rp, _i2) for _rp, _i2 in enumerate(new_rem)
                    if _is_sly_card(playable_cards[_i2])
                ]
                sly_drop_indices = set()
                for _rp, _s_idx in sly_cands:
                    if rem_disc_slots <= 0:
                        break
                    sly_card = playable_cards[_s_idx]
                    sly_cid = _norm_card_id(sly_card.get("id"))
                    sly_desc_l = str(sly_card.get("description") or "").lower()
                    sly_upg = bool(sly_card.get("is_upgraded") or "+" in str(sly_card.get("name") or ""))
                    sly_drop_indices.add(_s_idx)
                    rem_disc_slots -= 1
                    sly_discarded_cnt += 1
                    if sly_cid == "TACTICIAN":
                        rem_e += 2 if sly_upg else 1
                    elif sly_cid == "REFLEX":
                        util += 8.0
                    else:
                        if new_afterimage > 0:
                            new_blk += new_afterimage * _sm_inc
                            new_orichalcum = False
                        if is_block_card(sly_card):
                            sb_gain = estimate_card_block(sly_card, current_energy=rem_e, player=player, alive_enemies=alive_enemies, current_player_block=new_blk)
                            sb_apps = _estimate_card_block_applications(sly_card, player=player)
                            if sb_gain > 0 and new_dex != 0:
                                _fm = 0.75 if get_player_status_amount(player, "FRAIL") > 0 else 1.0
                                sb_gain = max(0, sb_gain + (math.floor(new_dex * _fm) if new_dex < 0 else int(new_dex * _fm)) * sb_apps)
                            if sb_gain > 0:
                                new_blk += sb_gain * _sm_inc
                                new_orichalcum = False
                        if sly_card.get("type") == "Attack" or "damage" in sly_desc_l:
                            sly_is_aoe = (sly_card.get("target_type") == "AllEnemies") or ("all enemies" in sly_desc_l)
                            sly_targets = [hen for hen in new_enemies if hen.get("hp", 0) > 0] if sly_is_aoe else (
                                [t_en] if (t_en and t_en.get("hp", 0) > 0) else [hen for hen in new_enemies if hen.get("hp", 0) > 0][:1]
                            )
                            sly_hits = max(1, _estimate_card_hit_count(sly_card, current_energy=rem_e, orbs=new_orbs, player=player))
                            sly_pen_dbl = (new_pen_nib == 9 and sly_card.get("type") == "Attack")
                            if sly_card.get("type") == "Attack":
                                if new_pen_nib == 9:
                                    new_pen_nib = 0
                                    new_pen_nib_consumed = True
                                elif new_pen_nib >= 0:
                                    new_pen_nib += 1
                            for _sh in sly_targets:
                                sd = estimate_card_damage(
                                    sly_card,
                                    current_energy=rem_e,
                                    enemy=_sh["raw_ref"],
                                    force_vulnerable=(_sh["vuln"] > 0),
                                    force_weak=(_sh["weak"] > 0),
                                    orbs=new_orbs,
                                    alive_enemies=alive_enemies,
                                    player=player,
                                    vigor_consumed=new_vigor_used,
                                    accuracy=init_accuracy + new_accuracy_delta,
                                    include_orb_damage=False,
                                    attacks_played_this_turn=new_attacks_played,
                                    apply_enemy_caps=False,
                                    flutter_override=_sh.get("flutter", 0),
                                    current_player_block=new_blk,
                                    slow_override=_sh.get("slow", 0),
                                )
                                if sly_card.get("type") == "Attack":
                                    if pen_nib_baked_in and new_pen_nib_consumed and not sly_pen_dbl:
                                        sd = sd // 2
                                    if sly_pen_dbl and not (pen_nib_baked_in and not pre_pen_nib_consumed):
                                        sd *= 2
                                    if sd > 0 and new_str != 0:
                                        _sv = _calc_vuln_mult(_sh["vuln"] > 0, cruelty_pct, int(_sh.get("debilitate") or 0) > 0)
                                        _sw = _player_atk_debuff_mult(player)
                                        _ssl = (1.0 + 0.10 * int(_sh.get("slow") or 0)) if _sh.get("has_slow") else 1.0
                                        _ss = int(new_str * sly_hits * _sw * _sv * _ssl) if new_str > 0 else math.floor(new_str * _sw * _sv * _ssl) * sly_hits
                                        if sly_pen_dbl:
                                            _ss *= 2
                                        sd = max(0, sd + _ss)
                                if sd > 0:
                                    _apply_sim_damage_to_enemy(_sh, sd, hits=sly_hits, blockable=True, is_powered_attack=(sly_card.get("type") == "Attack"))
                                    if sly_card.get("type") == "Attack" and _sh.get("thorns", 0) > 0:
                                        _sth = int(_sh["thorns"]) * sly_hits
                                        new_thorns += _sth
                                        _sabs = min(new_blk, _sth)
                                        new_blk -= _sabs
                                        _sunblk = _sth - _sabs
                                        if _sunblk > 0:
                                            if hp - (new_self_hp + new_self_dmg_unblk + _sunblk) <= 0:
                                                sly_thorns_pruned = True
                                                break
                                            new_self_dmg_unblk += _sunblk
                            if sly_thorns_pruned:
                                break
                            if sly_card.get("type") == "Attack":
                                new_vigor_used = True
                                new_attacks_played += 1
                                if has_daughter_of_the_wind_bs:
                                    new_blk += 1
                                    new_orichalcum = False
                                if has_helical_dart_bs and sly_cid == "SHIV":
                                    new_dex += 1
                                if (atk3_relic_init + (new_attacks_played - init_attacks_played_bs)) % 3 == 0:
                                    if player_has_relic(player, "SHURIKEN"):
                                        new_str += 1
                                        util += 9.0
                                    if player_has_relic(player, "KUNAI"):
                                        new_dex += 1
                                        util += 9.0
                                    if player_has_relic(player, "ORNAMENTAL_FAN"):
                                        new_blk += 4
                                        new_orichalcum = False
                                if nunchaku_init >= 0 and (nunchaku_init + (new_attacks_played - init_attacks_played_bs)) % 10 == 0:
                                    rem_e += 1
                            _resolve_enemy_deaths_post_dmg()
                        for hen_sl_sly in new_enemies:
                            if hen_sl_sly.get("hp", 0) > 0 and hen_sl_sly.get("has_slow"):
                                hen_sl_sly["slow"] = int(hen_sl_sly.get("slow") or 0) + 1
                if sly_thorns_pruned:
                    continue
                if sly_drop_indices:
                    new_rem = tuple(_i2 for _i2 in new_rem if _i2 not in sly_drop_indices)
                    if "discard" in desc_low and can_draw_now_bs and card_own_draw_cnt > 0:
                        util += 4.0  # Refund disc_pen when discarding Sly card for free value
                if rem_disc_slots > 0 and new_bad_statuses:
                    rem_disc_slots = _purge_bad_statuses_list(new_bad_statuses, rem_disc_slots)
                # For non-draw discard cards (e.g. Survivor, Concentrate), any remaining discard slots
                # must come from unplayable fodder or the remaining hand cards (preventing Survivor
                # from being ordered ahead of Defend/Block cards needed this turn!).
                _is_batch_disc = (
                    norm_cid in ("CALCULATED_GAMBLE", "REBOOT")
                    or "discard your hand" in desc_low
                    or "shuffle all" in desc_low
                )
                if rem_disc_slots > 0 and card_own_draw_cnt == 0 and not _is_batch_disc:
                    _unpl_fodder = max(0, int(sim.get("unplayable_all_cnt", init_unplayable_all)) - len(new_bad_statuses))
                    if _unpl_fodder > 0:
                        rem_disc_slots = max(0, rem_disc_slots - _unpl_fodder)
                    if rem_disc_slots > 0 and new_rem:
                        _drop_deck_bs = (
                            player.get("deck")
                            or (list(hand) + list(player.get("draw_pile") or []) + list(player.get("discard_pile") or []))
                        ) if isinstance(player, dict) else None
                        _drop_char_bs = str(player.get("character") or "") if isinstance(player, dict) else ""

                        def _drop_rank_bs(_p):
                            _dc = playable_cards[new_rem[_p]]
                            _dcid = _norm_card_id(_dc.get("id"))
                            _base_tier = 0 if _dcid.startswith(("STRIKE_", "DEFEND_")) else 1
                            _val = evaluate_card(_dc, deck=_drop_deck_bs, character=_drop_char_bs, include_duplicate_penalty=False)
                            if _dcid == "KNIFE_TRAP":
                                _kt_exh = len(new_exhaust_shivs) + (int(shiv_spec[0]) if shiv_spec is not None else 0)
                                if _kt_exh > 0:
                                    _val = max(_val, 70.0 if _card_is_upgraded_flag(_dc) else 56.0) + 40.0 + 25.0 * min(_kt_exh, 8)
                            return (_base_tier, _val)

                        _drop_order = sorted(range(len(new_rem)), key=_drop_rank_bs)
                        _drop_pos = set(_drop_order[:rem_disc_slots])
                        new_rem = tuple(idx2 for _p, idx2 in enumerate(new_rem) if _p not in _drop_pos)
                if relic_hooks_on and (has_tough_bandages_bs or has_tingsha_bs):
                    _tot_disc_rel = min(disc_slots, len(sim["remaining"]) - 1 + len(sim.get("bad_statuses", ())) + int(sim.get("unplayable_all_cnt", init_unplayable_all)))
                    if _tot_disc_rel > 0:
                        if has_tough_bandages_bs:
                            new_blk += 3 * _tot_disc_rel
                            new_orichalcum = False
                        if has_tingsha_bs:
                            _alive_tsh = [hen for hen in new_enemies if hen.get("hp", 0) > 0]
                            if len(_alive_tsh) == 1:
                                _apply_sim_damage_to_enemy(_alive_tsh[0], 3 * _tot_disc_rel, hits=1, blockable=True)
                                _resolve_enemy_deaths_post_dmg()
                            elif _alive_tsh:
                                util += 6.3 * _tot_disc_rel
            new_bad_statuses_tuple = tuple(new_bad_statuses)

            # JIT Sequence hooks applied for subsequent cards in this turn
            new_turn_cost_delta += int(round(float(jit.get("post_card_cost_delta", 0.0))))
            new_post_card_dmg_proc = float(sim.get("post_card_dmg_proc", 0.0)) + float(jit.get("post_card_dmg_proc", 0.0)) * replay_mult
            new_post_attack_blk_proc = float(sim.get("post_attack_blk_proc", 0.0)) + float(jit.get("post_attack_blk_proc", 0.0)) * replay_mult
            if jit.get("post_lock_draw") and not new_no_draw:
                new_no_draw = True
                unplayed_draws = sum(
                    1 for idx2 in new_rem
                    if "draw" in (playable_cards[idx2].get("description") or "").lower()
                )
                util -= unplayed_draws * 12.0

            # JIT Remaining-hand piece-rate slopes (blk_per_rem_non_atk / dmg_per_rem_card / consumes_rem_hand)
            new_unplayable_all = sim.get("unplayable_all_cnt", init_unplayable_all)
            new_unplayable_non_atk = sim.get("unplayable_non_atk_cnt", init_unplayable_non_atk)
            jit_blk_slope = float(jit.get("blk_per_rem_non_atk", 0.0))
            jit_dmg_slope = float(jit.get("dmg_per_rem_card", 0.0))
            cons_mode = jit.get("consumes_rem_hand", False)
            jit_handled_rem = bool(jit_blk_slope or jit_dmg_slope or cons_mode)
            if jit_handled_rem:
                fnp_amt = get_player_status_amount(player, "FEEL_NO_PAIN") + new_fnp_delta
                has_ashes = player_has_relic(player, "CHARONS_ASHES")
                if isinstance(cons_mode, str) and "non" in cons_mode:
                    cons_indices = [idx2 for idx2 in new_rem if playable_cards[idx2].get("type") != "Attack"]
                    new_rem = tuple(idx2 for idx2 in new_rem if playable_cards[idx2].get("type") == "Attack")
                    rem_non_atk_cnt = len(cons_indices) + new_unplayable_non_atk
                    rem_all_cnt = rem_non_atk_cnt
                    new_unplayable_all = max(0, new_unplayable_all - new_unplayable_non_atk)
                    new_unplayable_non_atk = 0
                    new_bad_statuses_tuple = ()
                elif cons_mode:
                    cons_indices = list(new_rem)
                    new_rem = ()
                    rem_non_atk_cnt = sum(
                        1 for idx2 in cons_indices if playable_cards[idx2].get("type") != "Attack"
                    ) + new_unplayable_non_atk
                    rem_all_cnt = len(cons_indices) + new_unplayable_all
                    new_unplayable_all = 0
                    new_unplayable_non_atk = 0
                    new_bad_statuses_tuple = ()
                else:
                    rem_non_atk_cnt = sum(
                        1 for idx2 in new_rem if playable_cards[idx2].get("type") != "Attack"
                    ) + new_unplayable_non_atk
                    rem_all_cnt = len(new_rem) + new_unplayable_all

                slope_blk = int(round(rem_non_atk_cnt * jit_blk_slope * replay_mult))
                if slope_blk > 0:
                    new_orichalcum = False
                    new_blk += slope_blk

                slope_dmg = int(round(rem_all_cnt * jit_dmg_slope * replay_mult))
                if slope_dmg > 0 and t_en:
                    eff_d = slope_dmg
                    if t_en["curl_up"] > 0:
                        eff_d = max(0, eff_d - t_en["curl_up"])
                        t_en["curl_up"] = 0
                    _apply_sim_damage_to_enemy(t_en, eff_d, hits=1, blockable=True)

                if cons_mode and rem_all_cnt > 0:
                    new_exhausted += rem_all_cnt
                    if fnp_amt > 0:
                        new_blk += rem_all_cnt * fnp_amt
                        new_orichalcum = False
                    if has_ashes:
                        for hen in new_enemies:
                            for _ in range(rem_all_cnt):
                                _apply_sim_damage_to_enemy(hen, 3, hits=1, blockable=False)

            # Hand batch exhaust handling (Second Wind, Fiend Fire) when not overridden by JIT
            if (not jit_handled_rem) and (re.search(r"exhaust (?:all .* in )?your hand", desc_low) or cid in ["SECOND_WIND", "FIEND_FIRE"]):
                fnp_amt = get_player_status_amount(player, "FEEL_NO_PAIN") + new_fnp_delta
                has_ashes = player_has_relic(player, "CHARONS_ASHES")
                if cid == "SECOND_WIND":
                    exh_indices = [idx2 for idx2 in new_rem if playable_cards[idx2].get("type") != "Attack"]
                    for _sw_i in exh_indices:
                        if _is_exhaust_pile_replay_card_ce(playable_cards[_sw_i]):
                            new_howl_in_exhaust = True
                    _sw_bad_purged = len(new_bad_statuses_tuple)
                    if _sw_bad_purged > 0:
                        util += 6.0 * _sw_bad_purged
                    new_rem = tuple(idx2 for idx2 in new_rem if playable_cards[idx2].get("type") == "Attack")
                    exh_cnt = len(exh_indices) + new_unplayable_non_atk
                    new_unplayable_all = max(0, new_unplayable_all - new_unplayable_non_atk)
                    new_unplayable_non_atk = 0
                    new_bad_statuses_tuple = ()
                    new_exhausted += exh_cnt
                    if cid == "SECOND_WIND":
                        blk_gain = exh_cnt * (7 if is_upg else 5) * replay_mult
                        new_blk += blk_gain
                        if blk_gain > 0:
                            new_orichalcum = False
                    if fnp_amt > 0:
                        blk_fnp = exh_cnt * fnp_amt
                        new_blk += blk_fnp
                        if blk_fnp > 0:
                            new_orichalcum = False
                    if has_ashes and exh_cnt > 0:
                        for hen in new_enemies:
                            for _ in range(exh_cnt):
                                _apply_sim_damage_to_enemy(hen, 3, hits=1, blockable=False)
                elif cid == "FIEND_FIRE":
                    exh_cnt = len(new_rem) + new_unplayable_all
                    new_rem = ()
                    new_unplayable_all = 0
                    new_unplayable_non_atk = 0
                    new_bad_statuses_tuple = ()
                    new_exhausted += exh_cnt
                    total_ff_hits = exh_cnt
                    m_hit = re.search(r"deal\s+(\d+)\s+damage", desc_low)
                    init_vigor = get_player_status_amount(player, "VIGOR") if player else 0
                    vigor_bonus = (init_vigor if (player and not new_vigor_used) else 0)
                    ff_weak_mult = _player_atk_debuff_mult(player)
                    if m_hit:
                        # Live McpMod / sts2-cli descriptions already bake initial Strength and Vigor.
                        # Only adjust for mid-turn Strength deltas and Vigor consumed by an earlier Attack.
                        base_m = int(m_hit.group(1))
                        if new_vigor_used and init_vigor > 0:
                            base_m = max(1, base_m - int(init_vigor * ff_weak_mult))
                        base_hit = max(0, base_m + pre_card_str)
                    else:
                        init_str = get_player_status_amount(player, "STRENGTH") if player else 0
                        base_hit = max(0, (10 if is_upg else 7) + init_str + pre_card_str + vigor_bonus)
                    new_vigor_used = True
                    ff_vuln_mult = _calc_vuln_mult(t_en["vuln"] > 0, cruelty_pct, int(t_en.get("debilitate") or 0) > 0)
                    ff_slow_mult = (1.0 + 0.10 * int(t_en.get("slow") or 0)) if (t_en and t_en.get("has_slow")) else 1.0
                    hit_ff = int(base_hit * ff_weak_mult * ff_vuln_mult * ff_slow_mult)
                    if pen_nib_baked_in and pre_pen_nib_consumed and pre_pen_nib_cnt != 9:
                        hit_ff = hit_ff // 2
                    if pre_pen_nib_cnt == 9 and not (pen_nib_baked_in and not pre_pen_nib_consumed):
                        hit_ff *= 2
                    ff_dmg = hit_ff * total_ff_hits if total_ff_hits > 0 else 0
                    if fnp_amt > 0:
                        blk_fnp = exh_cnt * fnp_amt
                        new_blk += blk_fnp
                        if blk_fnp > 0:
                            new_orichalcum = False
                    if has_ashes and exh_cnt > 0:
                        for hen in new_enemies:
                            for _ in range(exh_cnt):
                                _apply_sim_damage_to_enemy(hen, 3, hits=1, blockable=False)
                    if ff_dmg > 0:
                        eff_d = ff_dmg
                        if t_en["curl_up"] > 0:
                            if total_ff_hits == 1:
                                _apply_sim_damage_to_enemy(t_en, eff_d, hits=1, blockable=True)
                                if t_en["hp"] > 0:
                                    t_en["block"] += t_en["curl_up"]
                                t_en["curl_up"] = 0
                            else:
                                hit1_ff = eff_d // total_ff_hits
                                rem_ff = eff_d - hit1_ff
                                _apply_sim_damage_to_enemy(t_en, hit1_ff, hits=1, blockable=True)
                                if t_en["hp"] > 0:
                                    t_en["block"] += t_en["curl_up"]
                                t_en["curl_up"] = 0
                                if t_en["hp"] > 0 and rem_ff > 0:
                                    _apply_sim_damage_to_enemy(t_en, rem_ff, hits=total_ff_hits - 1, blockable=True)
                        else:
                            _apply_sim_damage_to_enemy(t_en, eff_d, hits=total_ff_hits, blockable=True)
                    if total_ff_hits > 0 and t_en:
                        if t_en.get("thorns", 0) > 0:
                            total_thorns = int(t_en["thorns"]) * total_ff_hits
                            new_thorns += total_thorns
                            unblk_thorns = max(0, total_thorns - new_blk)
                            new_blk = max(0, new_blk - total_thorns)
                            if unblk_thorns > 0:
                                rem_hp_after_thorns = hp - (new_self_hp + new_self_dmg_unblk + unblk_thorns)
                                if rem_hp_after_thorns <= 0:
                                    continue
                                new_self_dmg_unblk += unblk_thorns
                        if t_en.get("personal_hive", 0) > 0:
                            new_dazed_added += int(t_en["personal_hive"]) * total_ff_hits
                    _resolve_enemy_deaths_post_dmg()
                    for hen_sl_ff in new_enemies:
                        if hen_sl_ff.get("hp", 0) > 0 and hen_sl_ff.get("has_slow"):
                            hen_sl_ff["slow"] = int(hen_sl_ff.get("slow") or 0) + replay_mult

            batch_hand_reset = (
                "discard your hand" in desc_low
                or "shuffle all" in desc_low
                or norm_cid in ("CALCULATED_GAMBLE", "REBOOT")
            )
            if batch_hand_reset:
                new_rem = ()
                new_unplayable_all = 0
                new_unplayable_non_atk = 0
                new_bad_statuses_tuple = ()

            if tender_amt_bs > 0:
                # In STS2, TENDER_POWER reduces Strength & Dexterity by 1 per card played (amount is cumulative count this turn).
                new_str -= replay_mult
                new_dex -= replay_mult

            generated_shiv_steps: List[Dict[str, Any]] = []
            post_play_hand_bs = max(0, int(sim.get("hand_count", len(hand))) - 1)
            if batch_hand_reset or norm_cid == "FIEND_FIRE":
                post_play_hand_bs = 0
            elif norm_cid == "SECOND_WIND" or (jit_handled_rem and cons_mode):
                post_play_hand_bs = len(new_rem) + new_unplayable_all
            new_hand_count = max(0, post_play_hand_bs - cho_chorus_dropped_cnt + (1 if _keep_in_hand_pw else 0))

            if (shiv_spec is not None or norm_cid == "KNIFE_TRAP") and not is_turn_ended:
                shiv_sim_st = {
                    "player": player,
                    "enemies": new_enemies,
                    "t_en": t_en,
                    "cand_target_indices": cand_target_indices,
                    "is_enemy_dead_pre_attack": is_enemy_dead_pre_attack,
                    "cur_accel": cur_accel,
                    "sim": sim,
                    "has_split_or_respawn": has_split_or_respawn,
                    "cruelty_pct": cruelty_pct,
                    "init_accuracy": init_accuracy,
                    "accuracy_delta": new_accuracy_delta,
                    "init_phantom_blades": init_phantom_blades,
                    "phantom_blades_delta": new_phantom_blades_delta,
                    "shiv_played_this_turn": new_shiv_played_this_turn,
                    "lethality_amt": new_lethality_amt,
                    "str": new_str,
                    "dex": new_dex,
                    "blk": new_blk,
                    "orichalcum": new_orichalcum,
                    "rage": new_rage,
                    "vigor_used": new_vigor_used,
                    "pen_nib": new_pen_nib,
                    "pen_nib_consumed": new_pen_nib_consumed,
                    "kusa_cnt": new_kusa_cnt,
                    "attacks_played": new_attacks_played,
                    "init_attacks_played": init_attacks_played_bs,
                    "nunchaku_init": nunchaku_init,
                    "rem_e": rem_e,
                    "thorns": new_thorns,
                    "self_hp": new_self_hp,
                    "self_dmg_unblk": new_self_dmg_unblk,
                    "hp": hp,
                    "dazed_added": new_dazed_added,
                    "afterimage": new_afterimage,
                    "fnp_total": get_player_status_amount(player, "FEEL_NO_PAIN") + new_fnp_delta,
                    "de_total": get_player_status_amount(player, "DARK_EMBRACE") + new_de_delta,
                    "exhausted": new_exhausted,
                    "sm_inc": _sm_inc,
                    "atk3_relic_init": atk3_relic_init,
                    "relic_hooks_on": relic_hooks_on,
                    "has_daughter_of_the_wind": has_daughter_of_the_wind_bs,
                    "has_helical_dart": has_helical_dart_bs,
                    "tender_active": tender_amt_bs > 0,
                    "withers_spawned": 0,
                    "arrows": new_arrows_bs,
                    "aim_used": new_aim_used_bs,
                    "aim_bonus": new_aim_bonus_bs,
                    "yah_pending": new_yah_pending,
                    "util": util,
                    "resolve_deaths_fn": _resolve_enemy_deaths_post_dmg,
                    "_apply_sim_damage_to_enemy": _apply_sim_damage_to_enemy,
                }
                if shiv_spec is not None:
                    generated_shiv_steps, act_shiv_add, act_shiv_play, shiv_th_pruned = _simulate_shiv_generation_in_beam(
                        shiv_spec=shiv_spec,
                        new_fan_of_knives=new_fan_of_knives,
                        post_play_hand_count=post_play_hand_bs,
                        next_plays_cap=next_plays_cap_bs,
                        st=shiv_sim_st,
                        applies_weak=(1 if norm_cid == "BLADE_OF_INK" else 0),
                    )
                    if shiv_th_pruned:
                        continue
                    new_str = shiv_sim_st["str"]
                    new_dex = shiv_sim_st["dex"]
                    new_blk = shiv_sim_st["blk"]
                    new_orichalcum = shiv_sim_st["orichalcum"]
                    new_vigor_used = shiv_sim_st["vigor_used"]
                    new_pen_nib = shiv_sim_st["pen_nib"]
                    new_pen_nib_consumed = shiv_sim_st["pen_nib_consumed"]
                    new_kusa_cnt = shiv_sim_st["kusa_cnt"]
                    new_attacks_played = shiv_sim_st["attacks_played"]
                    new_exhausted = int(shiv_sim_st.get("exhausted", new_exhausted))
                    new_lethality_amt = int(shiv_sim_st.get("lethality_amt", new_lethality_amt))
                    new_shiv_played_this_turn = bool(shiv_sim_st.get("shiv_played_this_turn", new_shiv_played_this_turn))
                    rem_e = shiv_sim_st["rem_e"]
                    new_thorns = shiv_sim_st["thorns"]
                    new_self_dmg_unblk = shiv_sim_st["self_dmg_unblk"]
                    new_dazed_added = shiv_sim_st["dazed_added"]
                    new_arrows_bs = shiv_sim_st["arrows"]
                    new_yah_pending = shiv_sim_st["yah_pending"]
                    util = shiv_sim_st["util"]
                    if shiv_sim_st.get("withers_spawned", 0) > 0:
                        _bs_tmp = list(new_bad_statuses_tuple)
                        _bs_tmp.extend([wither_tok] * int(shiv_sim_st["withers_spawned"]))
                        new_bad_statuses_tuple = tuple(_bs_tmp)
                    if next_plays_cap_bs is not None:
                        next_plays_cap_bs = max(0, next_plays_cap_bs - act_shiv_play)
                    if act_shiv_play > 0:
                        new_exhaust_shivs = new_exhaust_shivs + (bool(shiv_spec[1]),) * act_shiv_play
                        new_cards_played_bs += act_shiv_play
                    space_after_disc = max(0, post_play_hand_bs - min(post_play_hand_bs, shiv_spec[3]))
                    new_hand_count = max(0, space_after_disc + act_shiv_add - act_shiv_play)
                elif norm_cid == "KNIFE_TRAP":
                    eff_exh_shivs = tuple(True for _ in new_exhaust_shivs) if is_upg else tuple(new_exhaust_shivs)
                    replay_seq = list(eff_exh_shivs) * replay_mult
                    if not replay_seq:
                        util -= 25.0
                    else:
                        _, act_kt_play, kt_th_pruned = _simulate_shiv_plays_in_beam(
                            shiv_upgrades_seq=replay_seq,
                            new_fan_of_knives=new_fan_of_knives,
                            next_plays_cap=next_plays_cap_bs,
                            st=shiv_sim_st,
                            emit_steps=False,
                            applies_weak=0,
                            allow_retarget=False,
                        )
                        if kt_th_pruned:
                            continue
                        new_str = shiv_sim_st["str"]
                        new_dex = shiv_sim_st["dex"]
                        new_blk = shiv_sim_st["blk"]
                        new_orichalcum = shiv_sim_st["orichalcum"]
                        new_vigor_used = shiv_sim_st["vigor_used"]
                        new_pen_nib = shiv_sim_st["pen_nib"]
                        new_pen_nib_consumed = shiv_sim_st["pen_nib_consumed"]
                        new_kusa_cnt = shiv_sim_st["kusa_cnt"]
                        new_attacks_played = shiv_sim_st["attacks_played"]
                        new_exhausted = int(shiv_sim_st.get("exhausted", new_exhausted))
                        new_lethality_amt = int(shiv_sim_st.get("lethality_amt", new_lethality_amt))
                        new_shiv_played_this_turn = bool(shiv_sim_st.get("shiv_played_this_turn", new_shiv_played_this_turn))
                        rem_e = shiv_sim_st["rem_e"]
                        new_thorns = shiv_sim_st["thorns"]
                        new_self_dmg_unblk = shiv_sim_st["self_dmg_unblk"]
                        new_dazed_added = shiv_sim_st["dazed_added"]
                        new_arrows_bs = shiv_sim_st["arrows"]
                        new_yah_pending = shiv_sim_st["yah_pending"]
                        util = shiv_sim_st["util"]
                        if shiv_sim_st.get("withers_spawned", 0) > 0:
                            _bs_tmp = list(new_bad_statuses_tuple)
                            _bs_tmp.extend([wither_tok] * int(shiv_sim_st["withers_spawned"]))
                            new_bad_statuses_tuple = tuple(_bs_tmp)
                        if next_plays_cap_bs is not None:
                            next_plays_cap_bs = max(0, next_plays_cap_bs - act_kt_play)
                        if act_kt_play > 0:
                            new_cards_played_bs += act_kt_play
                        new_exhaust_shivs = eff_exh_shivs

            # Unified post-card relic triggers: Iron Club & Gremlin Horn
            if relic_hooks_on:
                _cards_delta_ic = max(0, new_cards_played_bs - int(sim.get("cards_played_this_turn", 0)))
                if new_iron_club_cnt >= 0 and _cards_delta_ic > 0:
                    new_iron_club_cnt += _cards_delta_ic
                    if new_iron_club_cnt >= 4:
                        _ic_trigs = new_iron_club_cnt // 4
                        if not new_no_draw:
                            util += 6.5 * _ic_trigs
                        new_iron_club_cnt %= 4
                if gremlin_horn_kills > 0:
                    rem_e += gremlin_horn_kills
                    if not new_no_draw:
                        util += 6.0 * gremlin_horn_kills

            # P0 post-card mechanics: Eidolon ExhaustPile Ethereal replay, The Devil
            if p0_on:
                if norm_cid == "THE_DEVIL":
                    _td_exh = len(new_rem) + new_unplayable_all
                    _td_dp = len((player or {}).get("draw_pile") or ())
                    if _td_exh > 0 and _td_dp > 0:
                        new_rem = ()
                        new_unplayable_all = 0
                        new_unplayable_non_atk = 0
                        new_bad_statuses_tuple = ()
                        new_exhausted += _td_exh
                        new_hand_count = 0
                        util += min(_td_exh, _td_dp) * 14.0
                    else:
                        util -= 12.0
                if norm_cid == "EIDOLON":
                    # sts2.dll Eidolon.cs: AutoPlay ALL Ethereal && !Unplayable cards in ExhaustPile.
                    if not new_exhaust_ethereals:
                        util -= 25.0
                    else:
                        for _ in range(replay_mult):
                            for _ec in new_exhaust_ethereals:
                                _ec_id = _norm_card_id(_ec.get("id"))
                                _ec_dl = str(_ec.get("description") or "").lower()
                                _alive_ec = [e for e in new_enemies if e["hp"] > 0]
                                if not _alive_ec:
                                    break
                                if _ec_id == "APPARITION" or "gain 1 intangible" in _ec_dl:
                                    new_intangible_delta += 1
                                if is_block_card(_ec):
                                    _eb = estimate_card_block(_ec, current_energy=0, player=player, alive_enemies=alive_enemies)
                                    if _eb > 0:
                                        new_blk += _eb * _sm_inc
                                        new_orichalcum = False
                                _ec_aoe = (_ec.get("target_type") == "AllEnemies") or ("all enemies" in _ec_dl)
                                _ec_d = estimate_card_damage(_ec, current_energy=0, enemy=_alive_ec[0]["raw_ref"], player=player, apply_enemy_caps=False)
                                if _ec_d > 0:
                                    if _ec_aoe:
                                        for _e_t in _alive_ec:
                                            _apply_sim_damage_to_enemy(_e_t, _ec_d, hits=1, blockable=True)
                                    elif len(_alive_ec) == 1:
                                        _apply_sim_damage_to_enemy(_alive_ec[0], _ec_d, hits=1, blockable=True)
                                    else:
                                        util += _ec_d * 1.9
                                if _ec_id == "ENFEEBLING_TOUCH":
                                    _et_amt = 11 if _card_is_upgraded_flag(_ec) else 8
                                    if len(_alive_ec) == 1 and _alive_ec[0].get("artifact", 0) <= 0:
                                        new_str_down[_alive_ec[0]["id"]] = new_str_down.get(_alive_ec[0]["id"], 0) + _et_amt
                                    else:
                                        util += 14.0
                                elif _ec_id == "FEAR":
                                    if len(_alive_ec) == 1 and _alive_ec[0].get("artifact", 0) <= 0:
                                        _alive_ec[0]["vuln"] += (3 if _card_is_upgraded_flag(_ec) else 2)
                                    else:
                                        util += 10.0
                                elif _ec_id == "DEFY":
                                    if len(_alive_ec) == 1 and _alive_ec[0].get("artifact", 0) <= 0:
                                        _alive_ec[0]["weak"] += (2 if _card_is_upgraded_flag(_ec) else 1)
                                    else:
                                        util += 8.0
                                elif _ec_id == "DEMESNE":
                                    util += 38.0
                                elif _ec_id == "LETHALITY":
                                    util += 20.0
                                elif _ec_id in ("SPIRIT_OF_ASH", "PAGESTORM"):
                                    util += 18.0
                                elif _ec_id == "PARSE":
                                    if not new_no_draw:
                                        util += 14.0
                                elif _ec_d <= 0 and not is_block_card(_ec):
                                    util += 10.0
                        _resolve_enemy_deaths_post_dmg()

            _pre_cur_accel = accel_amt + sim["bonus_accel"]
            _pre_non_minions = [en for en in sim["enemies"] if not en["is_minion"]]
            _pre_target_group = _pre_non_minions if _pre_non_minions else [en for en in sim["enemies"] if not en["is_eye"]]
            _pre_all_dead = bool(_pre_target_group) and all(
                is_enemy_dead_pre_attack(en, _pre_cur_accel, sim_node=sim) or is_enemy_doomed_post_attack(en, _pre_cur_accel, sim_node=sim)
                for en in _pre_target_group
            )
            _post_cur_accel = accel_amt + new_accel
            _post_non_minions = [en for en in new_enemies if not en["is_minion"]]
            _post_target_group = _post_non_minions if _post_non_minions else [en for en in new_enemies if not en["is_eye"]]
            _post_sim_view = {
                "enemies": new_enemies,
                "orbs": new_orbs,
                "focus": new_focus,
                "orb_slots": sim["orb_slots"],
            }
            _post_all_dead = (not has_split_or_respawn) and bool(_post_target_group) and all(
                is_enemy_dead_pre_attack(en, _post_cur_accel, sim_node=_post_sim_view) or is_enemy_doomed_post_attack(en, _post_cur_accel, sim_node=_post_sim_view)
                for en in _post_target_group
            )
            _new_used_random_hand_loss = bool(sim.get("used_random_hand_loss", False)) or (
                bool("random" in desc_low and ("discard" in desc_low or "exhaust" in desc_low))
                and not _arm_rm_rand_exh
                and not _thrash_is_det
                and not _pre_all_dead
                and not _post_all_dead
            )
            new_harvest_kills = sim.get("harvest_kills", 0)
            if norm_cid in _HARVEST_CARD_IDS:
                _card_hk_now = 0
                for hen in hit_targets:
                    if hen["id"] in pre_card_alive_non_minions and hen["hp"] <= 0:
                        _card_hk_now += 1
                new_harvest_kills += _card_hk_now
                # Penalize wasting Exhaust harvest card (The Hunt) on a non-lethal target so beam search holds it for Fatal.
                if norm_cid == "THE_HUNT" and _card_hk_now == 0:
                    util -= 28.0
                elif _card_hk_now > 0:
                    util += 40.0 * _card_hk_now

            action_label = f"{card.get('name', cid)}" + (f"->{t_en['name']}" if is_targeted else "")
            plan_step_entry = {
                "action": "play_card",
                "card_id": norm_cid,
                "name": card.get("name", cid),
                "upgraded": bool(is_upg),
                "enchantment": _extract_card_enchantment(card) or None,
                "current_cost": int(c_cost),
                "target_id": t_en["id"] if is_targeted else None,
                "label": action_label,
            }
            if has_bound_in_hand:
                plan_step_entry["bound"] = bool(_is_bound_card(card))
            child_sim = {
                "energy": rem_e,
                "stars": rem_s,
                "block": new_blk,
                "orichalcum_active": bool(new_orichalcum and (new_blk == 0)),
                "unmovable_ready": new_unmovable,
                "shadowmeld_mult": new_shadowmeld_mult,
                "colossus": new_colossus,
                "str": new_str,
                "dex": new_dex,
                "focus": new_focus,
                "rage": new_rage,
                "afterimage": new_afterimage,
                "plating_delta": new_plating_delta,
                "buffer_delta": new_buffer_delta,
                "black_hole_amt": new_black_hole,
                "child_of_stars_amt": new_child_of_stars,
                "parry_amt": new_parry_amt,
                "forge_bonus": new_forge_bonus,
                "conqueror_targets": new_conqueror_targets,
                "vigor_used": new_vigor_used,
                "osty_bonus": new_osty,
                "sic_em": new_sic,
                "bonus_accel": new_accel,
                "maul_bonus": new_maul_bonus,
                "self_hp_loss": new_self_hp,
                "self_dmg_unblk": new_self_dmg_unblk,
                "thorns_taken": new_thorns,
                "str_down": new_str_down,
                "tainted_delta": new_tainted_delta,
                "sandpit_delta": new_sandpit_delta,
                "wither_penalty": new_wither_penalty,
                "fan_of_knives": new_fan_of_knives,
                "hand_count": new_hand_count,
                "remaining": new_rem,
                "played_ids_tuple": tuple(sorted(sim["played_ids_tuple"] + ((cid, bool(is_upg), _extract_card_enchantment(card) or "", t_en["id"] if (is_targeted or is_shiv_targeted) else ""),))),
                "enemies": new_enemies,
                "first_card": sim["first_card"] or card,
                "first_target": sim["first_target"] if sim["first_card"] else (t_en["id"] if is_targeted else target_en["id"]),
                "trace": sim["trace"] + [action_label] + [gs["label"] for gs in generated_shiv_steps],
                "plan_steps": sim.get("plan_steps", []) + [plan_step_entry] + generated_shiv_steps,
                "played_goopy": bool(sim.get("played_goopy", False)) or _card_has_goopy_enchant(card),
                "utility_bonus": util,
                "is_turn_ended": is_turn_ended,
                "has_drawn": new_has_drawn,
                "retain_hand": new_retain_hand,
                "osty_hp": new_osty_hp,
                "osty_max_hp": new_osty_max_hp,
                "osty_alive": new_osty_alive,
                "osty_sacrificed": new_osty_sacrificed,
                "bad_statuses": new_bad_statuses_tuple,
                "orbs": new_orbs,
                "orb_slots": sim["orb_slots"],
                "turn_cost_delta": new_turn_cost_delta,
                "atk_cost_delta": new_atk_cost_delta,
                "free_hand": new_free_hand,
                "no_draw": new_no_draw,
                "stars_gained_this_turn": new_stars_gained,
                "exhausted_this_turn": new_exhausted,
                "fnp_delta": new_fnp_delta,
                "de_delta": new_de_delta,
                "howl_in_exhaust": new_howl_in_exhaust,
                "attacks_played_this_turn": new_attacks_played,
                "skills_played_this_turn": new_skills_played,
                "osty_attacks_this_turn": new_osty_attacks,
                "hp_lost_this_turn": sim["hp_lost_this_turn"] + (new_self_hp - sim["self_hp_loss"]) + (new_self_dmg_unblk - int(sim.get("self_dmg_unblk", 0))),
                "gambit_played": new_gambit_played,
                "accuracy_delta": new_accuracy_delta,
                "phantom_blades_delta": new_phantom_blades_delta,
                "exhaust_shivs": new_exhaust_shivs,
                "shiv_played_this_turn": new_shiv_played_this_turn,
                "danse_macabre": new_danse,
                "lethality_amt": new_lethality_amt,
                "pen_nib_cnt": new_pen_nib,
                "pen_nib_consumed": new_pen_nib_consumed,
                "kusa_cnt": new_kusa_cnt,
                "nunchaku_init": sim.get("nunchaku_init", -1),
                "post_card_dmg_proc": new_post_card_dmg_proc,
                "post_attack_blk_proc": new_post_attack_blk_proc,
                "jit_proc_ticks": new_jit_proc_ticks,
                "non_rng_ordinary_played": new_non_rng_ordinary_played,
                "rng_first_bonus": new_rng_first_bonus,
                "harvest_kills": new_harvest_kills,
                "unplayable_all_cnt": new_unplayable_all,
                "unplayable_non_atk_cnt": new_unplayable_non_atk,
                "used_random_hand_loss": _new_used_random_hand_loss,
                "bound_played": bool(sim.get("bound_played", False)) or _is_bound_card(card),
                "arrows": new_arrows_bs,
                "aim_used": new_aim_used_bs,
                "aim_bonus": new_aim_bonus_bs,
                "next_turn_energy": new_next_turn_energy,
                "rem_plays_cap": next_plays_cap_bs,
                "melodies": new_melodies_bs,
                "new_melodies_cnt": new_melodies_cnt_bs,
                "used_uncertain_melody_bonus": new_uncertain_mel_bs,
                "motif_amt": new_motif_amt,
                "tune_amt": new_tune_amt,
                "dazed_added": new_dazed_added,
                "yah_pending": new_yah_pending,
                "stretch": new_stretch,
                "ki_verse_charges": new_ki_verse_charges,
                "orbit_amt": new_orbit_amt,
                "orbit_energy_spent": new_orbit_energy_spent,
                "subroutine_amt": new_subroutine_amt,
                "reflect_turns": new_reflect_turns,
                "pw_plays": new_pw_plays,
                "quietus_bonus_mult": new_quietus_mult,
                "honing_bonus_pct": new_honing_pct,
                "serrated_bonus_pct": new_serrated_bonus_pct,
                "explosive_arrows_amt": new_explosive_arrows,
                "vambrace_active": new_vambrace_active,
                "facing": new_facing,
                "violent_chord_ready": new_violent_chord_ready,
                "armaments_upg": new_armaments_upg,
                "shoot_played_to_discard": new_shoot_played_to_discard,
                "bounce_returned": new_bounce_returned,
                "burst_charges": new_burst_charges,
                "duplication_charges": new_duplication_charges,
                "one_two_punch_charges": new_otp_charges,
                "intangible_delta": new_intangible_delta,
                "heal_gained": new_heal_gained,
                "discard_delta": new_discard_delta,
                "souls_exhausted_delta": new_souls_exh_delta,
                "ethereals_played_delta": new_ethereals_played_delta,
                "exhaust_ethereals": new_exhaust_ethereals,
                "meta_gain": new_meta_gain,
                "show_off_active": new_show_off_active,
                "brightest_used": new_brightest_used,
                "gigantification_charges": new_gig_charges,
                "gigantification_consumed": new_gig_consumed,
                "cards_played_this_turn": new_cards_played_bs,
                "smoggy_skill_locked": bool(sim.get("smoggy_skill_locked", False) or (has_smoggy_bs and ctype == "Skill")),
                "vf_free_rem": max(0, _vf_rem_now - 1),
                "permafrost_ready": new_permafrost_ready,
                "tuning_fork_cnt": new_tuning_fork_cnt,
                "iron_club_cnt": new_iron_club_cnt,
                "galactic_dust_cnt": new_galactic_dust_cnt,
            }
            candidates.append(child_sim)

    return candidates


def beam_search_best_turn_action(
    hand,
    energy,
    stars,
    player,
    alive_enemies,
    enemy_threats,
    enemy_priority_fn,
    is_minion_fn,
    effective_block,
    hand_status_dmg,
    orbs=None,
    orb_empty_slots=0,
    round_num=1,
    is_dps_race=False,
    has_enrage=False,
    acceptable_chip=2,
    begone_skip=False,
    has_fogmog_alive=False,
    session_cache=None,
    state_bucket=None,
    _out_details: Optional[Dict[str, Any]] = None,
    max_cards_to_play: Optional[int] = None,
    combat_state: Optional[Dict[str, Any]] = None,
    _disable_crn: bool = False,
):
    _enter_lookup_cache()
    try:
        return _beam_search_best_turn_action_impl(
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
            has_enrage=has_enrage,
            acceptable_chip=acceptable_chip,
            begone_skip=begone_skip,
            has_fogmog_alive=has_fogmog_alive,
            session_cache=session_cache,
            state_bucket=state_bucket,
            _out_details=_out_details,
            max_cards_to_play=max_cards_to_play,
            combat_state=combat_state,
            _disable_crn=_disable_crn,
        )
    finally:
        _exit_lookup_cache()


def _beam_search_best_turn_action_impl(
    hand,
    energy,
    stars,
    player,
    alive_enemies,
    enemy_threats,
    enemy_priority_fn,
    is_minion_fn,
    effective_block,
    hand_status_dmg,
    orbs=None,
    orb_empty_slots=0,
    round_num=1,
    is_dps_race=False,
    has_enrage=False,
    acceptable_chip=2,
    begone_skip=False,
    has_fogmog_alive=False,
    session_cache=None,
    state_bucket=None,
    _out_details: Optional[Dict[str, Any]] = None,
    max_cards_to_play: Optional[int] = None,
    combat_state: Optional[Dict[str, Any]] = None,
    _disable_crn: bool = False,
):
    """
    Turn-level Forward Beam Search + Transposition Table (State Deduplication).
    Jointly optimizes multi-card play sequences across:
    - Strength / Dexterity / Focus / Rage buffs before Attacks / Blocks
    - Vulnerable setup before Attacks (1.5x / 1.75x damage amplification)
    - Weak / Strength-down debuffs on attacking enemies (25% / flat per-hit incoming damage reduction)
    - Pre-attack enemy kills (immediately zeroing out killed enemies' incoming attack damage!)
    - Star generation (Venerate / Glow / Solar Strike / Gather Light) unlocking Star-cost cards in the same turn
    - Osty sequencing (Sic 'Em / High Five boosting subsequent Osty attacks)
    - Skill-punish / Enrage penalty (+attack per Skill played) & Thorns self-damage tracking
    - Live Hypergeometric Draw EV, JIT residual scalar injection, and 5 Advanced Combat Tactics
    Returns (best_first_card, best_first_target_id, best_score, best_trace, best_unblocked) or (None, None, None, [], 0).
    """
    if not get_macro_param("beam_search_enabled", True):
        if isinstance(_out_details, dict):
            _out_details.clear()
            _out_details.update({
                "best_plan_steps": [],
                "best_score": 0.0,
                "best_unblocked": 0,
                "init_unblk": 0,
                "has_guaranteed_lethal": False,
                "lethal_plan_steps": [],
                "harvest_ctx": {},
            })
        return None, None, None, [], 0

    ctx = _init_turn_action_state(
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
        has_enrage=has_enrage,
        acceptable_chip=acceptable_chip,
        begone_skip=begone_skip,
        has_fogmog_alive=has_fogmog_alive,
        session_cache=session_cache,
        state_bucket=state_bucket,
        max_cards_to_play=max_cards_to_play,
        _out_details=_out_details,
    )
    if ctx is None:
        return None, None, None, [], 0

    beam_width = ctx["beam_width"]
    max_depth = ctx["max_depth"]
    has_enrage_active = ctx["has_enrage_active"]
    playable_cards = ctx["playable_cards"]
    init_enemies = ctx["init_enemies"]
    cand_target_indices = ctx["cand_target_indices"]
    can_zero_dmg_stall = ctx["can_zero_dmg_stall"]
    hp = ctx["hp"]
    max_hp = ctx["max_hp"]
    hp_pct = ctx["hp_pct"]
    accel_amt = ctx["accel_amt"]
    acceptable_chip = ctx["acceptable_chip"]
    card_sieves = ctx["card_sieves"]
    card_jit_map = ctx["card_jit_map"]
    harvest_ctx = ctx["harvest_ctx"]
    draw_pile_cards = ctx["draw_pile_cards"]
    has_high_star_in_draw = ctx["has_high_star_in_draw"]
    max_draw_star_need = int(ctx.get("max_draw_star_need") or (2 if has_high_star_in_draw else 0))
    draw_pile_def_density = ctx["draw_pile_def_density"]
    expected_next_turn_draw_dmg = ctx["expected_next_turn_draw_dmg"]
    init_raw_block = ctx["init_raw_block"]
    init_facing = ctx["init_facing"]
    init_stretch = ctx["init_stretch"]
    init_vambrace = ctx["init_vambrace"]
    init_orichalcum_active = ctx["init_orichalcum_active"]
    init_raw_threat_sum = ctx["init_raw_threat_sum"]
    has_vital_spark_or_tainted = ctx.get("has_vital_spark_or_tainted", False)
    has_sandpit_enemy = ctx.get("has_sandpit_enemy", False)
    has_withering_presence = ctx.get("has_withering_presence", False)
    withering_presence_opt_in = ctx.get("withering_presence_opt_in", False)
    has_shiv_gen_in_hand = ctx.get("has_shiv_gen_in_hand", False)
    cruelty_pct = ctx["cruelty_pct"]
    has_debuff_in_deck = ctx["has_debuff_in_deck"]
    resolved_bucket = ctx["resolved_bucket"]
    init_unplayable_all = ctx["init_unplayable_all"]
    init_unplayable_non_atk = ctx["init_unplayable_non_atk"]
    _has_finisher = ctx["_has_finisher"]
    max_cards_to_play = ctx["max_cards_to_play"]

    has_hand_drill_bs = bool(ctx.get("p0_mechanics_on", True) and ctx.get("has_hand_drill", False))

    def _apply_sim_damage_to_enemy(hen, raw_dmg, hits=1, blockable=True, count_hit=True, is_powered_attack=False):
        if not hen or raw_dmg <= 0:
            return
        htk_cap = int(hen.get("hard_to_kill_cap") or 0)
        eff = int(raw_dmg)
        intan = int(hen.get("intangible") or 0)
        slip = int(hen.get("slippery") or 0)
        orig_b = int(hen.get("block") or 0) if blockable else 0
        def _maybe_hand_drill():
            if has_hand_drill_bs and blockable and orig_b > 0 and int(hen.get("block") or 0) == 0:
                if hen.get("artifact", 0) > 0:
                    hen["artifact"] -= 1
                else:
                    hen["vuln"] += 2
        if intan > 0:
            eff = min(eff, max(1, int(hits)))
            if blockable:
                if orig_b > 0 and eff >= orig_b and hen.get("burrowed"):
                    hen["burrowed"] = False
                    hen["threat"] = 0
                    hen["extra_threat"] = 0.0
                    hen["hits"] = 1
                    hen["stunned"] = True
                if eff <= orig_b:
                    hen["block"] = orig_b - eff
                    _maybe_hand_drill()
                    return
                hp_loss = eff - orig_b
                hen["block"] = 0
                _maybe_hand_drill()
            else:
                hp_loss = eff
        elif slip > 0:
            eff_slip, next_b, next_slip = _apply_slippery_cap_to_hits(eff, max(1, int(hits)), orig_b, slip)
            hen["slippery"] = next_slip
            if blockable:
                if orig_b > 0 and next_b == 0 and hen.get("burrowed"):
                    hen["burrowed"] = False
                    hen["threat"] = 0
                    hen["extra_threat"] = 0.0
                    hen["hits"] = 1
                    hen["stunned"] = True
                hen["block"] = next_b
                _maybe_hand_drill()
                blk_broken_s = orig_b - next_b
                hp_loss = max(0, eff_slip - blk_broken_s)
                if hp_loss <= 0:
                    return
            else:
                hp_loss = eff_slip
            eff = eff_slip
        else:
            if blockable:
                if orig_b > 0 and eff >= orig_b and hen.get("burrowed"):
                    hen["burrowed"] = False
                    hen["threat"] = 0
                    hen["extra_threat"] = 0.0
                    hen["hits"] = 1
                    hen["stunned"] = True
                if eff <= orig_b:
                    hen["block"] = orig_b - eff
                    _maybe_hand_drill()
                    return
                hp_loss = eff - orig_b
                hen["block"] = 0
                _maybe_hand_drill()
            else:
                hp_loss = eff
        if htk_cap > 0:
            hp_loss = min(hp_loss, htk_cap * max(1, int(hits)))
        if hen.get("has_hardened_shell"):
            allowed = max(0, int(hen.get("hardened_shell_rem") or 0))
            hp_loss = min(hp_loss, allowed)
            hen["hardened_shell_rem"] = allowed - hp_loss
        if hp_loss <= 0:
            return
        hen["hp"] = max(0, int(hen.get("hp") or 0) - hp_loss)
        hp_hits_delta = 1
        if count_hit:
            if not blockable or hits <= 1:
                hp_hits_delta = 1
            else:
                per_hit = max(1.0, float(eff) / max(1, hits))
                absorbed_hits = min(hits - 1, int((eff - hp_loss) // per_hit)) if blockable else 0
                hp_hits_delta = max(1, hits - absorbed_hits)
            hen["hp_hits_taken"] = hen.get("hp_hits_taken", 0) + hp_hits_delta
        if is_powered_attack and int(hen.get("flutter", 0)) > 0:
            new_fl = max(0, int(hen["flutter"]) - hp_hits_delta)
            hen["flutter"] = new_fl
            if new_fl == 0:
                hen["threat"] = 0
                hen["extra_threat"] = 0.0
                hen["hits"] = 1
                hen["stunned"] = True
        shriek_thr = int(hen.get("shriek_threshold") or 0)
        if shriek_thr > 0 and hen["hp"] > 0 and hen["hp"] <= shriek_thr:
            hen["shriek_threshold"] = 0
            hen["threat"] = 0
            hen["extra_threat"] = 0.0
            hen["hits"] = 1
            hen["stunned"] = True
        plow_thr = int(hen.get("plow_threshold") or 0)
        if plow_thr > 0 and hen["hp"] > 0 and hen["hp"] <= plow_thr:
            hen["plow_threshold"] = 0
            hen["threat"] = 0
            hen["extra_threat"] = 0.0
            hen["hits"] = 1
            hen["stunned"] = True
            hen["plow_triggered"] = True

    has_passive_eot_sources = bool(
        orbs
        or (player and (
            get_player_status_amount(player, "HAILSTORM") > 0
            or get_player_status_amount(player, "THE_BOMB") > 0
            or get_player_status_amount(player, "CONSUMING_SHADOW") > 0
            or player_has_relic(player, "STONE_CALENDAR")
        ))
    )

    # Pre-extract turn-invariant passive EOT scalars once per beam search (100% equivalent to compute_sim_passive_eot_damage)
    _eot_has_cables = player_has_relic(player, "GOLD_PLATED_CABLES")
    _eot_base_focus = get_player_status_amount(player, "FOCUS") if player else 0
    _eot_consuming_cnt = get_player_status_amount(player, "CONSUMING_SHADOW") if player else 0
    _eot_thunder = get_player_status_amount(player, "THUNDER") if (player and _eot_consuming_cnt > 0) else 0
    _eot_hailstorm = get_player_status_amount(player, "HAILSTORM") if player else 0
    _eot_static_aoe = 0
    if player:
        for _ps in (player.get("status") or player.get("statuses") or player.get("powers") or ()):
            _psid = str(_ps.get("id", "")).upper()
            if "THE_BOMB" in _psid and int(_ps.get("amount") or 0) == 1:
                _mb = re.search(r"deal\s+(\d+)\s+damage", str(_ps.get("description", "")), re.IGNORECASE)
                _eot_static_aoe += int(_mb.group(1)) if _mb else 40
        _cal = get_player_relic(player, "STONE_CALENDAR")
        if _cal and (round_num == 7 or _cal.get("counter") == 7):
            _mc = re.search(r"deal\s+(\d+)\s+damage", str(_cal.get("description", "")), re.IGNORECASE)
            _eot_static_aoe += int(_mc.group(1)) if _mc else 52

    def _sim_pre_attack_hp_loss(en, cur_accel, sim_node=None):
        if sim_node is not None and (has_passive_eot_sources or sim_node.get("orbs")):
            _cache = sim_node.get("_eot_cache")
            if _cache is None:
                _cache = {}
                sim_node["_eot_cache"] = _cache
            _ck = (id(en), en["hp"], en["block"], en["poison"], cur_accel)
            _hit = _cache.get(_ck)
            if _hit is not None:
                return _hit
            s_orbs = sim_node.get("orbs") or ()
            eot_d = _eot_static_aoe
            if s_orbs:
                sim_en_list = sim_node.get("enemies") or ()
                alive_cnt = 0
                min_raw_hp = 9999
                for _se in sim_en_list:
                    if _se.get("hp", 0) > 0:
                        _rr = _se.get("raw_ref")
                        if _rr:
                            alive_cnt += 1
                            if _eot_consuming_cnt > 0:
                                _rhp = int(_rr.get("hp", 9999))
                                if _rhp < min_raw_hp:
                                    min_raw_hp = _rhp
                if alive_cnt == 0:
                    alive_cnt = len(alive_enemies) if alive_enemies else 1
                    if _eot_consuming_cnt > 0 and alive_enemies:
                        min_raw_hp = min((int(e.get("hp", 9999)) for e in alive_enemies if isinstance(e, dict)), default=9999)
                f_delta = int(sim_node.get("focus", 0))
                tot_focus = _eot_base_focus + f_delta
                has_frost = False
                for _idx, _orb in enumerate(s_orbs):
                    _kind = _orb_kind(_orb)
                    if _kind == "frost":
                        has_frost = True
                        continue
                    if _kind == "glass":
                        if _orb.get("_channeled_in_sim"):
                            _pval = max(0, int(_orb.get("base_p", 4)) + tot_focus)
                        else:
                            _pval = max(0, int(_orb.get("passive_val") or 0) + f_delta)
                        _tr = 2 if (_idx == 0 and _eot_has_cables) else 1
                        for _t in range(_tr):
                            eot_d += max(0, _pval - _t)
                    elif _kind == "lightning" and alive_cnt == 1:
                        if _orb.get("_channeled_in_sim"):
                            _pval = max(0, int(_orb.get("base_p", 3)) + tot_focus)
                        else:
                            _pval = max(0, int(_orb.get("passive_val") or 0) + f_delta)
                        eot_d += _pval * (2 if (_idx == 0 and _eot_has_cables) else 1)
                if _eot_consuming_cnt > 0:
                    _raw_en = en.get("raw_ref") or en
                    _en_raw_hp = int(_raw_en.get("hp", 9999))
                    for _orb in s_orbs[-_eot_consuming_cnt:]:
                        _kind = _orb_kind(_orb)
                        if _kind == "glass":
                            _ev = max(0, (int(_orb.get("base_e", 4)) + tot_focus) if _orb.get("_channeled_in_sim") else (int(_orb.get("evoke_val") or 0) + f_delta))
                            eot_d += _ev
                        elif _kind == "lightning" and alive_cnt <= 1:
                            _ev = max(0, (int(_orb.get("base_e", 8)) + tot_focus) if _orb.get("_channeled_in_sim") else (int(_orb.get("evoke_val") or 0) + f_delta))
                            eot_d += _ev + _eot_thunder
                        elif _kind == "dark" and (alive_cnt <= 1 or _en_raw_hp <= min_raw_hp):
                            _ev = max(0, (int(_orb.get("base_e", 6)) + tot_focus) if _orb.get("_channeled_in_sim") else (int(_orb.get("evoke_val") or 0) + f_delta))
                            eot_d += _ev
                if has_frost and _eot_hailstorm > 0:
                    eot_d += _eot_hailstorm
        elif sim_node is not None:
            _cache = None
            _ck = None
            eot_d = 0
        else:
            _cache = None
            _ck = None
            eot_d = int(en.get("eot_dmg", 0))
        is_intan = int(en.get("intangible") or 0) > 0
        rem_slip_eot = max(0, int(en.get("slippery") or 0))
        htk_cap = int(en.get("hard_to_kill_cap") or 0)
        unblk_eot = max(0, eot_d - en["block"])
        if is_intan and unblk_eot > 0:
            unblk_eot = min(unblk_eot, 1)
        elif htk_cap > 0 and unblk_eot > 0:
            unblk_eot = min(unblk_eot, htk_cap)
        if (not is_intan) and rem_slip_eot > 0 and unblk_eot > 0:
            orb_list = (sim_node.get("orbs") if sim_node is not None else orbs) or ()
            orb_src_cnt = sum(1 for o in orb_list if _orb_kind(o) in ("lightning", "glass"))
            unblk_eot, _, rem_slip_eot = _apply_slippery_cap_to_hits(unblk_eot, max(1, orb_src_cnt), 0, rem_slip_eot)
        if (not is_intan) and rem_slip_eot > 0 and en["poison"] > 0:
            p_dmg, rem_slip_eot = _compute_poison_with_slippery(en["poison"], cur_accel, rem_slip_eot)
        else:
            p_dmg = compute_poison_turn_damage(en["poison"], cur_accel, is_intangible=is_intan)
        if htk_cap > 0 and p_dmg > 0:
            ticks = 1 + max(0, int(cur_accel))
            p_dmg = min(p_dmg, htk_cap * ticks)
        tot = unblk_eot + p_dmg
        if en.get("has_hardened_shell"):
            tot = min(tot, max(0, int(en.get("hardened_shell_rem") or 0)))
        if _cache is not None:
            _cache[_ck] = tot
        return tot

    def is_enemy_dead_pre_attack(en, cur_accel, sim_node=None):
        return (en["hp"] - _sim_pre_attack_hp_loss(en, cur_accel, sim_node=sim_node)) <= 0

    def is_enemy_doomed_post_attack(en, cur_accel, sim_node=None):
        rem = en["hp"] - _sim_pre_attack_hp_loss(en, cur_accel, sim_node=sim_node)
        if rem <= 0:
            return False
        return (rem - en["demise"]) <= en["doom"] and (en["doom"] > 0 or en["demise"] > 0)
    osty_hp = 0
    osty_max_hp = 0
    for p in player.get("pets", []):
        if "osty" in str(p.get("name") or p.get("id") or "").lower() and p.get("alive"):
            osty_hp = int(p.get("hp", 0) + p.get("block", 0))
            osty_max_hp = max(osty_hp, int(p.get("max_hp", osty_hp) or osty_hp))
            break
    if osty_hp == 0 and (
        any(k in str(player.get("character", "")).lower() for k in ("osty", "necro"))
        or int(player.get("osty_hp") or 0) > 0
    ):
        osty_hp = int(player.get("osty_hp", 0))
        osty_max_hp = max(osty_hp, int(player.get("osty_max_hp", osty_hp) or osty_hp))
    osty_alive = (osty_hp > 0)

    search_ctx = {
        "player": player,
        "hp": hp,
        "max_hp": max_hp,
        "hp_pct": hp_pct,
        "accel_amt": accel_amt,
        "acceptable_chip": acceptable_chip,
        "can_zero_dmg_stall": can_zero_dmg_stall,
        "harvest_ctx": harvest_ctx,
        "has_high_star_in_draw": has_high_star_in_draw,
        "max_draw_star_need": ctx.get("max_draw_star_need", 2 if has_high_star_in_draw else 0),
        "osty_hp": osty_hp,
        "draw_pile_cards": draw_pile_cards,
        "expected_next_turn_draw_dmg": expected_next_turn_draw_dmg,
        "draw_pile_def_density": draw_pile_def_density,
        "hand": hand,
        "track_arrows_bs": ("fool" in str(player.get("character", "")).lower() or any(_card_shoots_arrow(c) for c in hand)),
        "playable_cards": playable_cards,
        "sly_discard_only_indices": ctx.get("sly_discard_only_indices", frozenset()),
        "init_enemies": init_enemies,
        "is_enemy_dead_pre_attack_fn": is_enemy_dead_pre_attack,
        "is_enemy_doomed_post_attack_fn": is_enemy_doomed_post_attack,
        "sim_pre_attack_hp_loss_fn": _sim_pre_attack_hp_loss,
        "has_split_or_respawn": ctx.get("has_split_or_respawn", False),
        "has_krane": ctx.get("has_krane", False),
        "relic_hooks_on": ctx.get("relic_hooks_on", True),
        "p0_mechanics_on": ctx.get("p0_mechanics_on", True),
        "has_screaming_flagon": ctx.get("has_screaming_flagon", False),
        "has_parrying_shield": ctx.get("has_parrying_shield", False),
        "has_withering_presence": has_withering_presence,
        "enrage_scaling_opt_in": ctx.get("enrage_scaling_opt_in", False),
        "withering_presence_opt_in": withering_presence_opt_in,
        "vital_spark_penalty_opt_in": ctx.get("vital_spark_penalty_opt_in", False),
    }
    def evaluate_sim_node(sim):
        return _evaluate_turn_sim_state(sim, search_ctx)

    def state_signature(sim):
        en_sig = tuple(
            (
                en["hp"],
                en["block"],
                min(4, int(en["vuln"])),
                1 if en["weak"] > 0 else 0,
                en["poison"],
                en["doom"],
                min(en.get("hp_hits_taken", 0), en.get("slumber", 0)) if en.get("slumber", 0) > 0 else (1 if (en.get("asleep", 0) > 0 and en["hp"] < en["init_hp"]) else 0),
                en.get("strangle", 0),
                round(en.get("extra_threat", 0.0), 1),
                en.get("impaled", 0),
                en.get("dislike_you", 0),
                en.get("sic_em", 0),
                en.get("hardened_shell_rem", 0) if en.get("has_hardened_shell") else 0,
                en.get("flutter", 0),
                en.get("shriek_threshold", 0),
                en.get("plow_threshold", 0),
                bool(en.get("plow_triggered", False)),
                bool(en.get("stunned", False)),
                bool(en.get("burrowed", False)),
                bool(en.get("crab_rage", False)),
                en.get("str_up", 0),
                en.get("curl_up", 0),
                en.get("artifact", 0),
                en.get("slippery", 0),
                en.get("slow", 0) if en.get("has_slow") else 0,
                en.get("withering_presence", 0) if has_withering_presence else 0,
            )
            for en in sim["enemies"]
        )
        orb_sig = tuple(
            (_orb_kind(o), int(o.get("evoke_val") or o.get("evoke_amount") or o.get("amount") or 0))
            if _orb_kind(o) == "dark"
            else _orb_kind(o)
            for o in sim.get("orbs", ())
        )
        return (
            sim["energy"],
            sim["stars"],
            min(sim["block"], 120),
            sim["orichalcum_active"],
            sim["unmovable_ready"],
            int(sim.get("shadowmeld_mult", 1)),
            sim["colossus"],
            sim.get("str", 0),
            sim.get("dex", 0),
            sim.get("focus", 0),
            sim.get("rage", 0),
            int(sim.get("afterimage", 0)),
            int(sim.get("plating_delta", 0)),
            int(sim.get("buffer_delta", 0)),
            int(sim.get("black_hole_amt", 0)),
            int(sim.get("child_of_stars_amt", 0)),
            int(sim.get("parry_amt", 0)),
            int(sim.get("forge_bonus", 0)),
            sim.get("conqueror_targets", frozenset()),
            sim["osty_bonus"],
            int(sim.get("osty_hp", 0)),
            sim.get("is_turn_ended", False),
            sim.get("osty_alive", True),
            sim.get("turn_cost_delta", 0),
            sim.get("atk_cost_delta", 0),
            sim.get("exhausted_this_turn", 0) > 0,
            int(sim.get("fnp_delta") or 0),
            int(sim.get("de_delta") or 0),
            bool(sim.get("howl_in_exhaust", False)),
            sim.get("bad_statuses", ()),
            sim.get("danse_macabre", 0) > 0,
            sim.get("lethality_amt", 0) > 0,
            sim.get("pen_nib_cnt", -1),
            bool(sim.get("pen_nib_consumed", False)),
            sim.get("kusa_cnt", -1),
            sim.get("attacks_played_this_turn", 0) if _has_finisher else ((sim.get("atk3_relic_init", 0) + sim.get("attacks_played_this_turn", 0)) % 3),
            int(sim.get("skills_played_this_turn", 0)) if any(
                _norm_card_id(playable_cards[i].get("id")) == "PINPOINT"
                or "for each skill played this turn" in (playable_cards[i].get("description") or "").lower()
                for i in sim.get("remaining", ())
            ) else 0,
            int(sim.get("osty_attacks_this_turn", 0)) if any(
                _norm_card_id(playable_cards[i].get("id")) in ("FLATTEN", "RATTLE")
                or "additional time for each other time he has attacked" in (playable_cards[i].get("description") or "").lower()
                for i in sim.get("remaining", ())
            ) else 0,
            ((sim.get("nunchaku_init", -1) + sim.get("attacks_played_this_turn", 0)) % 10) if sim.get("nunchaku_init", -1) >= 0 else -1,
            sim.get("maul_bonus", 0),
            round(sim.get("post_card_dmg_proc", 0.0), 2),
            round(sim.get("post_attack_blk_proc", 0.0), 2),
            int(sim.get("jit_proc_ticks", 0)),
            bool(sim.get("rng_first_bonus", False)),
            bool(sim.get("no_draw", False)),
            len(sim.get("plan_steps") or ()) if max_cards_to_play is not None else 0,
            bool(sim.get("bound_played", False)),
            sim.get("arrows") if track_arrows_bs else None,
            bool(sim.get("aim_used", False)) if track_arrows_bs else False,
            int(sim.get("next_turn_energy", 0)),
            int(sim.get("aim_bonus", 0)) if track_arrows_bs else 0,
            sim.get("rem_plays_cap"),
            sim.get("melodies", frozenset()),
            int(sim.get("motif_amt", 0)),
            int(sim.get("dazed_added", 0)),
            int(sim.get("tune_amt", 0)),
            int(sim.get("yah_pending", 0)),
            int(sim.get("stretch", 0)),
            int(sim.get("ki_verse_charges", 0)),
            int(sim.get("orbit_amt", 0)),
            int(sim.get("orbit_energy_spent", 0)) % 4 if int(sim.get("orbit_amt", 0)) > 0 else 0,
            int(sim.get("reflect_turns", 0)),
            int(sim.get("quietus_bonus_mult", 1)),
            int(sim.get("honing_bonus_pct", 0)),
            int(sim.get("serrated_bonus_pct", 0)),
            int(sim.get("explosive_arrows_amt", 0)),
            bool(sim.get("vambrace_active", False)),
            sim.get("facing"),
            bool(sim.get("violent_chord_ready", False)),
            bool(sim.get("shoot_played_to_discard", False)),
            int(sim.get("bounce_returned", 0)),
            int(sim.get("self_dmg_unblk", 0)),
            int(sim.get("tainted_delta", 0)) if has_vital_spark_or_tainted else 0,
            int(sim.get("sandpit_delta", 0)) if has_sandpit_enemy else 0,
            round(float(sim.get("wither_penalty") or 0.0), 1) if (withering_presence_opt_in and has_withering_presence) else 0.0,
            bool(sim.get("fan_of_knives", False)),
            (len(sim.get("exhaust_shivs") or ()), sum(1 for _u in (sim.get("exhaust_shivs") or ()) if _u)) if ctx.get("has_knife_trap_in_hand", False) else (0, 0),
            (int(sim.get("phantom_blades_delta", 0)), bool(sim.get("shiv_played_this_turn", False))) if ctx.get("has_phantom_blades_or_shiv", False) else (0, False),
            int(sim.get("burst_charges", 0)),
            int(sim.get("duplication_charges", 0)),
            int(sim.get("one_two_punch_charges", 0)),
            int(sim.get("intangible_delta", 0)) if init_raw_threat_sum > 1 else 0,
            int(sim.get("heal_gained", 0)),
            int(sim.get("discard_delta", 0)) if ctx.get("has_stack_in_hand", False) else 0,
            int(sim.get("souls_exhausted_delta", 0)) if ctx.get("has_soul_storm_in_hand", False) else 0,
            int(sim.get("ethereals_played_delta", 0)) if ctx.get("has_ethereal_scaler_in_hand", False) else 0,
            len(sim.get("exhaust_ethereals") or ()) if ctx.get("has_eidolon_in_hand", False) else 0,
            int(sim.get("gigantification_charges", 0)),
            bool(sim.get("gigantification_consumed", False)),
            bool(sim.get("armaments_upg", False)),
            bool(sim.get("retain_hand", False)),
            bool(sim.get("smoggy_skill_locked", False)),
            int(sim.get("vf_free_rem", 0)),
            int(sim.get("hand_count", 0)) if (has_shiv_gen_in_hand or ctx.get("has_precise_cut_in_hand", False)) else 0,
            orb_sig,
            sim["played_ids_tuple"],
            en_sig,
        )

    _init_bad_list = []
    _wither_max_dmg = 3
    for _wc_pile in (hand, player.get("draw_pile") or (), player.get("discard_pile") or ()):
        for _wc in _wc_pile:
            if not isinstance(_wc, dict):
                continue
            if _norm_card_id(_wc.get("id")) == "WITHER":
                _wm = re.search(r"take\s+(\d+)\s+damage", str(_wc.get("description") or "").lower())
                if _wm:
                    _wither_max_dmg = max(_wither_max_dmg, int(_wm.group(1)))
    for c in hand:
        _bs_cid = _norm_card_id(c.get("id"))
        if _bs_cid in ["BECKON", "BAD_LUCK", "TOXIC", "BURN", "DECAY", "REGRET", "INFECTION", "WITHER", "DISINTEGRATION"]:
            if _bs_cid == "WITHER":
                _wm = re.search(r"take\s+(\d+)\s+damage", str(c.get("description") or "").lower())
                _wv = int(_wm.group(1)) if _wm else 3
                _init_bad_list.append("WITHER" if _wv == 3 else f"WITHER:{_wv}")
            else:
                _init_bad_list.append(_bs_cid)
    init_bad_statuses = tuple(_init_bad_list)

    init_attacks_played_bs = max(0, int(player.get("attacks_played_this_turn") or 0)) if player else 0
    atk3_relic_init = 0
    has_atk3_relic = False
    found_atk3_counter = False
    for _r3_id in ("ORNAMENTAL_FAN", "SHURIKEN", "KUNAI"):
        _r3_obj = get_player_relic(player, _r3_id)
        if _r3_obj:
            has_atk3_relic = True
            if _r3_obj.get("counter") is not None:
                try:
                    _r3_val = int(_r3_obj.get("counter"))
                    if _r3_val >= 0:
                        atk3_relic_init = max(atk3_relic_init, _r3_val)
                        found_atk3_counter = True
                except (TypeError, ValueError):
                    pass
    if has_atk3_relic and not found_atk3_counter:
        atk3_relic_init = init_attacks_played_bs % 3

    pen_nib_r = get_player_relic(player, "PEN_NIB")
    pen_nib_init = int(pen_nib_r.get("counter", 0)) if pen_nib_r else -1
    pen_nib_baked_in = (pen_nib_init == 9)
    gigantification_init = get_player_status_amount(player, "GIGANTIFICATION") if player else 0
    gigantification_baked_in = bool(gigantification_init > 0 and not (player and player.get("_sim_gigantification_unbaked")))
    nunchaku_r = get_player_relic(player, "NUNCHAKU")
    nunchaku_init = int(nunchaku_r.get("counter", 0)) if nunchaku_r else -1
    kusa_init = _safe_kusarigama_init(player, len(alive_enemies))
    _rh_init_on = bool(ctx.get("relic_hooks_on", True))
    init_cards_played_bs = max(0, int(player.get("cards_played_this_turn") or 0)) if player else 0
    _tf_r = get_player_relic(player, "TUNING_FORK") if _rh_init_on else None
    tuning_fork_init = int(_tf_r.get("counter") or 0) if _tf_r else -1
    _ic_r = get_player_relic(player, "IRON_CLUB") if _rh_init_on else None
    iron_club_init = int(_ic_r.get("counter") or 0) if _ic_r else -1
    _gd_r = get_player_relic(player, "GALACTIC_DUST") if _rh_init_on else None
    galactic_dust_init = int(_gd_r.get("counter") or 0) if _gd_r else -1
    permafrost_init_ready = bool(_rh_init_on and ctx.get("has_permafrost") and round_num == 1 and init_cards_played_bs == 0)
    init_parry_amt = get_player_status_amount(player, "PARRY") if player else 0
    init_shadowmeld_mult = 2 ** min(4, get_player_status_amount(player, "SHADOWMELD")) if player else 1
    track_arrows_bs, init_arrows_bs = _get_initial_arrow_state(player, hand)
    init_melodies_bs, init_melody_count_bs = _get_initial_melody_state(player, hand)
    exact_melodies_bs = _has_exact_melody_set(player)
    violent_chord_amt_bs = get_player_status_amount(player, "VIOLENT_CHORD")
    init_violent_chord_ready_bs = (
        violent_chord_amt_bs > 0
        and "WAH" not in init_melodies_bs
        and init_melody_count_bs < 3
    )
    init_accuracy = get_player_status_amount(player, "ACCURACY") if player else 0
    init_phantom_blades = get_player_status_amount(player, "PHANTOM_BLADES") if player else 0
    init_exhaust_shivs = _get_exhaust_shiv_upgrades(player)
    init_shiv_played_this_turn = _detect_init_shiv_played_this_turn(
        player, hand=hand, init_phantom_blades=init_phantom_blades
    )

    _p0_init_on = bool(ctx.get("p0_mechanics_on", True))
    _phase3_init_on = os.environ.get("STS2_PHASE3_MECH_V1", "1") != "0"
    _has_smoggy_init = bool(player and get_player_status_amount(player, "SMOGGY") > 0)
    _init_smoggy_locked = bool(
        _has_smoggy_init
        and any(
            c.get("type") == "Skill"
            and (
                str(c.get("affliction") or "").upper().replace("AFFLICTION.", "").strip() == "SMOG"
                or c.get("can_play") is False
            )
            for c in hand
        )
    )
    _vf_amt_init = get_player_status_amount(player, "VOID_FORM") if player else 0
    _init_vf_free_rem = max(0, _vf_amt_init - init_cards_played_bs) if _vf_amt_init > 0 else 0
    _init_exh_eths = _get_exhaust_playable_ethereals(player) if (_p0_init_on and ctx.get("has_eidolon_in_hand")) else ()

    init_sim = {
        "energy": int(energy),
        "stars": int(stars),
        "block": init_raw_block,
        "orichalcum_active": init_orichalcum_active,
        "unmovable_ready": get_player_status_amount(player, "UNMOVABLE") > 0,
        "shadowmeld_mult": 2 ** min(4, get_player_status_amount(player, "SHADOWMELD")),
        "colossus": get_player_status_amount(player, "COLOSSUS") > 0,
        "str": int(player.get("_sim_str_delta") or 0) if player else 0,
        "dex": int(player.get("_sim_dex_delta") or 0) if player else 0,
        "focus": int(player.get("_sim_focus_delta") or 0) if player else 0,
        "rage": get_player_status_amount(player, "RAGE"),
        "afterimage": get_player_status_amount(player, "AFTERIMAGE"),
        "atk3_relic_init": atk3_relic_init,
        "plating_delta": 0,
        "buffer_delta": 0,
        "black_hole_amt": get_player_status_amount(player, "BLACK_HOLE"),
        "child_of_stars_amt": get_player_status_amount(player, "CHILD_OF_THE_STARS"),
        "parry_amt": init_parry_amt,
        "forge_bonus": 0,
        "conqueror_targets": frozenset(
            en["id"] for en in init_enemies if get_enemy_status_amount(en.get("raw_ref") or {}, "CONQUEROR") > 0
        ),
        "vigor_used": False,
        "osty_bonus": 0,
        "osty_attacks_this_turn": 0,
        "sic_em": False,
        "bonus_accel": 0,
        "self_hp_loss": 0,
        "self_dmg_unblk": 0,
        "thorns_taken": 0,
        "str_down": {},
        "tainted_delta": 0,
        "sandpit_delta": 0,
        "wither_penalty": 0.0,
        "fan_of_knives": get_player_status_amount(player, "FAN_OF_KNIVES") > 0,
        "burst_charges": get_player_status_amount(player, "BURST"),
        "duplication_charges": get_player_status_amount(player, "DUPLICATION") if player else 0,
        "one_two_punch_charges": get_player_status_amount(player, "ONE_TWO_PUNCH") if (_p0_init_on and player) else 0,
        "intangible_delta": 0,
        "heal_gained": 0,
        "discard_delta": 0,
        "souls_exhausted_delta": 0,
        "ethereals_played_delta": 0,
        "exhaust_ethereals": _init_exh_eths,
        "meta_gain": 0.0,
        "show_off_active": bool(_p0_init_on and get_player_status_amount(player, "SHOW_OFF") > 0),
        "brightest_used": 0,
        "gigantification_charges": gigantification_init,
        "gigantification_consumed": False,
        "hand_count": len(hand),
        "remaining": tuple(range(len(playable_cards))),
        "played_ids_tuple": (),
        "enemies": init_enemies,
        "first_card": None,
        "first_target": None,
        "trace": [],
        "plan_steps": [],
        "utility_bonus": 0.0,
        "is_turn_ended": False,
        "has_drawn": False,
        "retain_hand": False,
        "osty_hp": osty_hp,
        "osty_max_hp": osty_max_hp,
        "osty_alive": osty_alive,
        "osty_sacrificed": False,
        "bad_statuses": init_bad_statuses,
        "orbs": tuple(dict(o) for o in (orbs or [])),
        "orb_slots": int(player.get("orb_slots", 3)),
        "turn_cost_delta": 0,
        "atk_cost_delta": 0,
        "free_hand": False,
        "no_draw": bool(get_player_status_amount(player, "NO_DRAW") > 0),
        "stars_gained_this_turn": 0,
        "exhausted_this_turn": max(0, int(player.get("exhausted_this_turn") or 0)) if player else 0,
        "fnp_delta": 0,
        "de_delta": 0,
        "howl_in_exhaust": any(_is_exhaust_pile_replay_card_ce(c) for c in (player.get("exhaust_pile") or [])) if player else False,
        "attacks_played_this_turn": max(0, int(player.get("attacks_played_this_turn") or 0)) if player else 0,
        "skills_played_this_turn": 0,
        "hp_lost_this_turn": 0,
        "accuracy_delta": 0,
        "phantom_blades_delta": 0,
        "exhaust_shivs": init_exhaust_shivs,
        "shiv_played_this_turn": init_shiv_played_this_turn,
        "danse_macabre": get_player_status_amount(player, "DANSE_MACABRE"),
        "lethality_amt": (
            get_player_status_amount(player, "LETHALITY")
            if int(player.get("attacks_played_this_turn") or 0) == 0
            else 0
        ) if player else 0,
        "pen_nib_cnt": pen_nib_init,
        "pen_nib_consumed": False,
        "kusa_cnt": kusa_init,
        "nunchaku_init": nunchaku_init,
        "maul_bonus": 0,
        "post_card_dmg_proc": 0.0,
        "post_attack_blk_proc": 0.0,
        "jit_proc_ticks": 0,
        "non_rng_ordinary_played": False,
        "rng_first_bonus": False,
        "harvest_kills": 0,
        "unplayable_all_cnt": init_unplayable_all,
        "unplayable_non_atk_cnt": init_unplayable_non_atk,
        "used_random_hand_loss": False,
        "bound_played": False,
        "arrows": init_arrows_bs if track_arrows_bs else None,
        "aim_used": False,
        "next_turn_energy": 0,
        "aim_bonus": int(player.get("_sim_aim_delta") or 0) if player else 0,
        "rem_plays_cap": max_cards_to_play,
        "melodies": init_melodies_bs,
        "new_melodies_cnt": 0,
        "used_uncertain_melody_bonus": False,
        "motif_amt": get_player_status_amount(player, "MOTIF"),
        "tune_amt": get_player_status_amount(player, "TUNE"),
        "dazed_added": 0,
        "yah_pending": 0,
        "stretch": init_stretch,
        "ki_verse_charges": get_player_status_amount(player, "KI_VERSE") if player else 0,
        "orbit_amt": get_player_status_amount(player, "ORBIT") if player else 0,
        "orbit_energy_spent": 0,
        "subroutine_amt": get_player_status_amount(player, "SUBROUTINE") if player else 0,
        "reflect_turns": get_player_status_amount(player, "REFLECT") if player else 0,
        "pw_plays": 0,
        "quietus_bonus_mult": 1,
        "honing_bonus_pct": 0,
        "serrated_bonus_pct": 0,
        "explosive_arrows_amt": get_player_status_amount(player, "EXPLOSIVE_ARROWS") if player else 0,
        "vambrace_active": init_vambrace,
        "facing": init_facing,
        "violent_chord_ready": init_violent_chord_ready_bs,
        "shoot_played_to_discard": False,
        "bounce_returned": 0,
        "armaments_upg": False,
        "cards_played_this_turn": init_cards_played_bs,
        "smoggy_skill_locked": _init_smoggy_locked,
        "vf_free_rem": _init_vf_free_rem,
        "permafrost_ready": permafrost_init_ready,
        "tuning_fork_cnt": tuning_fork_init,
        "iron_club_cnt": iron_club_init,
        "galactic_dust_cnt": galactic_dust_init,
    }

    init_score, init_unblk = evaluate_sim_node(init_sim)
    best_overall = init_sim
    best_overall_score = init_score
    best_overall_unblk = init_unblk

    def _is_guaranteed_lethal_sim(sim_node, unblk_val):
        if unblk_val != 0 or int(sim_node.get("self_hp_loss", 0)) != 0:
            return False
        if sim_node.get("used_random_hand_loss"):
            return False
        if sim_node.get("used_uncertain_melody_bonus"):
            return False
        cur_accel = accel_amt + int(sim_node.get("bonus_accel", 0))
        if any(
            en.get("sandpit", 0) > 0
            and (en["sandpit"] + int(sim_node.get("sandpit_delta", 0))) <= 1
            and not is_enemy_dead_pre_attack(en, cur_accel, sim_node=sim_node)
            for en in sim_node["enemies"]
        ):
            return False
        non_minions = [en for en in sim_node["enemies"] if not en["is_minion"]]
        target_group = non_minions if non_minions else [en for en in sim_node["enemies"] if not en["is_eye"]]
        if not target_group:
            return False
        if any(
            monster_engine.does_enemy_split_on_death(en.get("raw_ref") or {})
            or monster_engine.does_enemy_respawn_on_death(en.get("raw_ref") or {})
            for en in target_group
        ):
            return False
        all_dead = all(
            is_enemy_dead_pre_attack(en, cur_accel, sim_node=sim_node) or is_enemy_doomed_post_attack(en, cur_accel, sim_node=sim_node)
            for en in target_group
        )
        if not all_dead:
            return False
        if harvest_ctx.get("active") and can_zero_dmg_stall:
            if harvest_ctx.get("has_harvest_card") and int(sim_node.get("harvest_kills", 0)) == 0:
                return False
            if harvest_ctx.get("goopy_in_hand") and not sim_node.get("played_goopy", False):
                return False
        return True

    best_lethal_node = init_sim if _is_guaranteed_lethal_sim(init_sim, init_unblk) else None
    best_lethal_score = init_score if best_lethal_node is not None else -1e18

    _cs_act_meta = int((combat_state or {}).get("act") or ((combat_state or {}).get("run") or {}).get("act") or 0)
    _cs_room_meta = str((combat_state or {}).get("room_type") or (combat_state or {}).get("screen_type") or ((combat_state or {}).get("battle") or {}).get("room_type") or "").strip().lower()
    _is_final_boss_meta = (_cs_act_meta >= 3 and _cs_room_meta == "boss")
    _open_pot_slot_meta = (not player_has_relic(player, "SOZU")) and (len((player or {}).get("potions") or ()) < int((player or {}).get("max_potion_slots") or 3))
    has_meta_heal_in_hand = ((hp < max_hp) and any(
        ("heal " in (c.get("description") or "").lower() and "hp" in (c.get("description") or "").lower())
        for c in playable_cards
    )) or (
        _p0_init_on
        and any(
            (
                _norm_card_id(c.get("id")) == "ALCHEMIZE" and _open_pot_slot_meta
            ) or (
                not _is_final_boss_meta
                and (
                    _norm_card_id(c.get("id")) in ("GENETIC_ALGORITHM", "ROYALTIES", "FORBIDDEN_GRIMOIRE")
                    or _card_has_goopy_enchant(c)
                )
            )
            for c in playable_cards
        )
    )
    if best_lethal_node is init_sim and not has_meta_heal_in_hand:
        if isinstance(_out_details, dict):
            _out_details.clear()
            _out_details.update({
                "best_plan_steps": [],
                "best_score": round(init_score, 1),
                "best_unblocked": 0,
                "init_unblk": int(init_unblk),
                "has_guaranteed_lethal": True,
                "lethal_plan_steps": [],
                "harvest_ctx": dict(harvest_ctx),
            })
        return None, None, round(init_score, 1), [], 0

    sim_helpers = {
        "_apply_sim_damage_to_enemy": _apply_sim_damage_to_enemy,
        "_evaluate_tutor_candidates": _evaluate_tutor_candidates,
        "is_enemy_dead_pre_attack": is_enemy_dead_pre_attack,
        "is_enemy_doomed_post_attack": is_enemy_doomed_post_attack,
    }
    sim_ctx = dict(ctx)
    sim_ctx.update({
        "hand": hand,
        "player": player,
        "alive_enemies": alive_enemies,
        "orbs": orbs,
        "init_melodies_bs": init_melodies_bs,
        "exact_melodies_bs": exact_melodies_bs,
        "init_melody_count_bs": init_melody_count_bs,
        "track_arrows_bs": track_arrows_bs,
        "init_accuracy": init_accuracy,
        "init_phantom_blades": init_phantom_blades,
        "init_shiv_played_this_turn": init_shiv_played_this_turn,
        "nunchaku_init": nunchaku_init,
        "atk3_relic_init": atk3_relic_init,
        "init_attacks_played": init_attacks_played_bs,
        "wither_spawn_dmg": _wither_max_dmg,
        "pen_nib_baked_in": pen_nib_baked_in,
        "gigantification_baked_in": gigantification_baked_in,
        "has_bound_in_hand": any(_is_bound_card(c) for c in hand),
        "violent_chord_amt_bs": violent_chord_amt_bs,
        "begone_skip": begone_skip,
        "init_unblk": init_unblk,
        "is_final_boss": _is_final_boss_meta,
        "phase3_mech_on": _phase3_init_on,
        "has_smoggy": _has_smoggy_init,
        "init_vf_free_rem": _init_vf_free_rem,
    })

    card_fast_meta = []
    for c in playable_cards:
        c_desc = str(c.get("description") or "")
        c_desc_low = c_desc.lower()
        c_id = str(c.get("id") or "").upper()
        c_norm_id = _norm_card_id(c_id)
        c_type = str(c.get("type") or "")
        c_is_upg = bool(c.get("is_upgraded") or c.get("upgrades", 0) > 0 or "+" in str(c.get("name") or ""))
        c_cost_raw = str(c.get("cost", "1")).strip().upper()
        c_is_x = (c_cost_raw == "X")
        c_base_cost = 0 if c_cost_raw == "0" else (int(c_cost_raw) if c_cost_raw.isdigit() else 1)
        c_is_coda = (c_norm_id == "CODA")
        c_has_draw = "draw" in c_desc_low
        c_ench = str(c.get("enchantments") or c.get("enchantment") or "")
        c_tgt = str(c.get("target") or c.get("target_type") or "")
        c_star_cost = get_card_star_cost(c)
        c_replay = get_card_replay_count(c)
        c_cost_turn = c.get("cost_for_turn")
        kw_list = c.get("keywords")
        c_kw = tuple(sorted(str(k) for k in kw_list)) if isinstance(kw_list, (list, tuple)) else ()
        c_sig = (
            c_norm_id,
            c_base_cost,
            c_star_cost,
            c_is_upg,
            c_ench,
            _get_card_enchantment_amount(c, default=0),
            str(c.get("enchantment_status") or ""),
            str(c.get("affliction") or ""),
            c_tgt,
            c_replay,
            c_cost_turn,
            c_kw,
            bool(_is_bound_card(c)),
            c_desc,
        )
        card_fast_meta.append({
            "card": c,
            "id": c_id,
            "norm_id": c_norm_id,
            "type": c_type,
            "is_upg": c_is_upg,
            "desc": c_desc,
            "desc_low": c_desc_low,
            "is_x": c_is_x,
            "base_cost": c_base_cost,
            "is_coda": c_is_coda,
            "has_draw": c_has_draw,
            "sig": c_sig,
        })
    sim_ctx["card_fast_meta"] = card_fast_meta

    beam = [init_sim]
    init_sim["_score"] = init_score
    init_sim["_unblk"] = init_unblk
    visited_best = {state_signature(init_sim): init_score}

    # Optional Refine 1B Leaf-Node Value Model V_theta(s): zero overhead when disabled/absent
    _capture_top_k = int(_out_details.get("_capture_top_k") or 0) if isinstance(_out_details, dict) else 0
    _crn_model = None
    if combat_state is not None:
        try:
            from . import crn_reranker as _crn_mod
            _crn_model = _crn_mod.load_active_crn_reranker()
        except Exception as _crn_ld_exc:
            log(f"[CRN Reranker] Failed to load reranker: {type(_crn_ld_exc).__name__}: {_crn_ld_exc}")
            _crn_model = None
    _capture_top_k_eff = max(_capture_top_k, int(getattr(_crn_model, "top_k", 3) or 3)) if _crn_model is not None else _capture_top_k
    _first_action_best: Optional[Dict[Any, Dict[str, Any]]] = {} if _capture_top_k_eff > 0 else None
    _cv_model = None
    _cv_leaf_pool: Optional[Dict[Any, Dict[str, Any]]] = None
    if combat_state is not None:
        try:
            from . import combat_value as _cv_mod
            if _cv_mod.is_combat_value_enabled():
                _cv_char = str((player or {}).get("character") or run_history.get("character") or "").upper().strip()
                _cv_bid = str((combat_state.get("run") or {}).get("build_id") or run_history.get("game_version") or "v0.115.0").strip()
                if _cv_char:
                    _cv_model = _cv_mod.load_combat_value_model(_cv_char, build_id=_cv_bid)
                    if _cv_model is not None:
                        _cv_leaf_pool = {state_signature(init_sim): init_sim}
        except Exception:
            _cv_model = None
            _cv_leaf_pool = None

    for _depth in range(max_depth):
        next_candidates = []
        for sim in beam:
            if sim.get("is_turn_ended", False) or not sim["remaining"] or sim.get("_is_lethal", False):
                continue
            if sim.get("rem_plays_cap") is not None and sim["rem_plays_cap"] <= 0:
                continue

            child_sims = _expand_sim_beam_candidates(
                sim=sim,
                playable_cards=playable_cards,
                ctx=sim_ctx,
                helpers=sim_helpers,
            )
            for child_sim in child_sims:
                    sc, unblk_val = evaluate_sim_node(child_sim)
                    sig = state_signature(child_sim)
                    if sig in visited_best and visited_best[sig] >= sc:
                        continue
                    visited_best[sig] = sc
                    child_sim["_score"] = sc
                    child_sim["_unblk"] = unblk_val
                    next_plays_cap_bs = child_sim["rem_plays_cap"]
                    new_rem = child_sim["remaining"]
                    rem_e = child_sim["energy"]
                    new_melodies_cnt_bs = child_sim["new_melodies_cnt"]
                    new_free_hand = child_sim["free_hand"]
                    new_turn_cost_delta = child_sim["turn_cost_delta"]
                    new_atk_cost_delta = int(child_sim.get("atk_cost_delta") or 0)
                    new_no_draw = child_sim["no_draw"]
                    rem_needed_e = 0
                    rem_has_draw = False
                    if next_plays_cap_bs is not None and next_plays_cap_bs <= 0:
                        rem_needed_e = 0
                    else:
                        rem_card_costs = []
                        sly_do_bs = ctx.get("sly_discard_only_indices") or frozenset()
                        for idx2 in new_rem:
                            if idx2 in sly_do_bs:
                                continue
                            if card_fast_meta and idx2 < len(card_fast_meta):
                                m2 = card_fast_meta[idx2]
                                if m2["is_x"]:
                                    c2_cost = min(3, max(1, rem_e))
                                else:
                                    c2_cost = m2["base_cost"]
                                    if m2["is_coda"]:
                                        c2_cost = max(0, c2_cost - 2 * new_melodies_cnt_bs)
                                    _atk_disc_m = new_atk_cost_delta if m2["type"] == "Attack" else 0
                                    c2_cost = 0 if new_free_hand else max(0, c2_cost + new_turn_cost_delta + _atk_disc_m)
                                rem_card_costs.append(c2_cost)
                                if m2["has_draw"] and not new_no_draw:
                                    rem_has_draw = True
                            else:
                                c2 = playable_cards[idx2]
                                c2_cost = get_card_energy_cost(c2, rem_e)
                                if _norm_card_id(c2.get("id")) == "CODA":
                                    c2_cost = max(0, c2_cost - 2 * new_melodies_cnt_bs)
                                if str(c2.get("cost", "")).upper() != "X":
                                    _atk_disc_l = int(new_atk_cost_delta or 0) if c2.get("type") == "Attack" else 0
                                    c2_cost = 0 if new_free_hand else max(0, c2_cost + new_turn_cost_delta + _atk_disc_l)
                                else:
                                    c2_cost = min(3, max(1, rem_e))
                                rem_card_costs.append(c2_cost)
                                if "draw" in (c2.get("description") or "").lower() and not new_no_draw:
                                    rem_has_draw = True
                        if next_plays_cap_bs is not None:
                            rem_card_costs.sort(reverse=True)
                            rem_needed_e = sum(rem_card_costs[:next_plays_cap_bs])
                        else:
                            rem_needed_e = sum(rem_card_costs)
                    e_pot = min(rem_e, rem_needed_e) * 8.0 + (min(rem_e, 2) * 4.5 if rem_has_draw else 0.0)
                    child_sim["_beam_rank"] = sc + e_pot
                    next_candidates.append(child_sim)
                    if _cv_leaf_pool is not None and sc > -50000.0:
                        _prev_leaf = _cv_leaf_pool.get(sig)
                        if _prev_leaf is None or sc > float(_prev_leaf.get("_score", -1e18)):
                            _cv_leaf_pool[sig] = child_sim
                    if _first_action_best is not None and sc > -50000.0:
                        _fc_cap = child_sim.get("first_card")
                        if _fc_cap is not None:
                            _fa_key = (int(_fc_cap.get("index", -1)), child_sim.get("first_target"))
                            _prev_fa = _first_action_best.get(_fa_key)
                            if _prev_fa is None or sc > float(_prev_fa.get("_score", -1e18)):
                                _first_action_best[_fa_key] = child_sim

                    if sc > best_overall_score + 0.2:
                        best_overall = child_sim
                        best_overall_score = sc
                        best_overall_unblk = unblk_val
                    if _is_guaranteed_lethal_sim(child_sim, unblk_val):
                        child_sim["_is_lethal"] = True
                        if best_lethal_node is None:
                            best_lethal_node = child_sim
                            best_lethal_score = sc
                        else:
                            _cur_hk = int(child_sim.get("harvest_kills", 0))
                            _best_hk = int(best_lethal_node.get("harvest_kills", 0))
                            _cur_mg = round(float(child_sim.get("meta_gain", 0.0)), 3) if _p0_init_on else 0.0
                            _best_mg = round(float(best_lethal_node.get("meta_gain", 0.0)), 3) if _p0_init_on else 0.0
                            if (_cur_hk, _cur_mg, -len(child_sim["trace"]), sc) > (
                                _best_hk, _best_mg, -len(best_lethal_node["trace"]), best_lethal_score
                            ):
                                best_lethal_node = child_sim
                                best_lethal_score = sc

        if not next_candidates:
            break
        next_candidates.sort(key=lambda x: x["_beam_rank"], reverse=True)
        beam = next_candidates[:beam_width]

    # Refine 1B: Bellman leaf-node value re-ranking over top non-lethal surviving frontier
    _cv_diag: Optional[Dict[str, Any]] = None
    if (
        _cv_model is not None
        and _cv_leaf_pool
        and best_lethal_node is None
        and best_overall_score > -50000.0
    ):
        _hp_lim = max(1, int((player or {}).get("hp") or 50))
        _cand_list = [
            nd for nd in _cv_leaf_pool.values()
            if float(nd.get("_score", -1e18)) >= (best_overall_score - 180.0)
            and int(nd.get("_unblk") or 0) < _hp_lim
            and not nd.get("_is_lethal", False)
        ]
        if best_overall not in _cand_list and int(best_overall_unblk) < _hp_lim:
            _cand_list.append(best_overall)
        _cand_list.sort(key=lambda nd: float(nd.get("_score", -1e18)), reverse=True)
        _rerank_pool = _cand_list[:16]
        if len(_rerank_pool) >= 2:
            try:
                _cv_best, _cv_best_sc, _cv_diag = _cv_model.rerank_beam_leaves(
                    _rerank_pool,
                    state=combat_state,
                    player=player,
                    round_num=round_num,
                    accel_amt=accel_amt,
                    pre_attack_hp_loss_fn=_sim_pre_attack_hp_loss,
                )
                best_overall = _cv_best
                best_overall_score = _cv_best_sc
                best_overall_unblk = int(_cv_best.get("_unblk") or 0)
            except Exception:
                _cv_diag = None

    _ranked_fa: List[Dict[str, Any]] = []
    _top_cands_all: List[Dict[str, Any]] = []
    _crn_diag: Optional[Dict[str, Any]] = None
    if _first_action_best is not None:
        _ranked_fa = sorted(
            _first_action_best.values(),
            key=lambda nd: (bool(nd.get("_is_lethal", False)), float(nd.get("_score", -1e18))),
            reverse=True,
        )
        _top_slice = list(_ranked_fa[:_capture_top_k_eff])
        import os as _fa_os
        if _fa_os.environ.get("STS2_CRN_FA_ROLLOUT", "0") == "1" and best_lethal_node is None:
            for _ri in range(1, len(_top_slice)):
                _cur_nd = _top_slice[_ri]
                if _cur_nd.get("_is_lethal", False) or _cur_nd.get("is_turn_ended", False):
                    continue
                _cur_sc = float(_cur_nd.get("_score", -1e18))
                _cur_ub = int(_cur_nd.get("_unblk") or 0)
                for _ in range(6):
                    if not _cur_nd.get("remaining") or _cur_nd.get("is_turn_ended", False) or _cur_nd.get("_is_lethal", False):
                        break
                    if _cur_nd.get("rem_plays_cap") is not None and _cur_nd["rem_plays_cap"] <= 0:
                        break
                    _ch_list = _expand_sim_beam_candidates(
                        sim=_cur_nd, playable_cards=playable_cards, ctx=sim_ctx, helpers=sim_helpers
                    )
                    if not _ch_list:
                        break
                    _best_ch = None
                    _best_ch_sc = _cur_sc + 0.05
                    _best_ch_ub = _cur_ub
                    for _ch in _ch_list:
                        _csc, _cub = evaluate_sim_node(_ch)
                        if _csc > _best_ch_sc:
                            _best_ch_sc = _csc
                            _best_ch_ub = _cub
                            _best_ch = _ch
                    if _best_ch is None:
                        break
                    _best_ch["_score"] = _best_ch_sc
                    _best_ch["_unblk"] = _best_ch_ub
                    _cur_nd = _best_ch
                    _cur_sc = _best_ch_sc
                    _cur_ub = _best_ch_ub
                _top_slice[_ri] = _cur_nd
                _ranked_fa[_ri] = _cur_nd
        for _nd in _top_slice:
            _fc = _nd.get("first_card") or {}
            _top_cands_all.append({
                "card_index": int(_fc.get("index", -1)),
                "card_id": _norm_card_id(_fc.get("id")),
                "card_name": str(_fc.get("name") or ""),
                "upgraded": bool(_fc.get("upgraded") or _fc.get("is_upgraded") or "+" in str(_fc.get("name") or "")),
                "cost": _fc.get("cost"),
                "card_type": str(_fc.get("type") or ""),
                "target_type": str(_fc.get("target_type") or ""),
                "target": _nd.get("first_target"),
                "beam_score": round(float(_nd.get("_score", 0.0)), 2),
                "est_unblk": int(_nd.get("_unblk") or 0),
                "is_lethal": bool(_nd.get("_is_lethal", False)),
                "plan_steps": list(_nd.get("plan_steps") or []),
                "trace": list(_nd.get("trace") or []),
            })
        _crn_supports_et = bool(getattr(_crn_model, "supports_end_turn", False))
        _rr_nodes = list(_ranked_fa)
        _rr_cands = list(_top_cands_all)
        _rr_hp_before = int((player or {}).get("hp") or 50)
        if (
            not _disable_crn
            and _crn_model is not None
            and best_lethal_node is None
            and best_overall.get("first_card") is not None
            and best_overall_score > -50000.0
            and _crn_supports_et
            and init_score > -50000.0
            and int(init_unblk) < max(1, _rr_hp_before)
            and int(_ranked_fa[0].get("harvest_kills", 0)) == 0
            and len(_rr_cands) >= 1
        ):
            _et_node = dict(init_sim)
            _et_node["first_card"] = None
            _et_node["first_target"] = None
            _et_node["is_turn_ended"] = True
            _et_node["plan_steps"] = [{"action": "end_turn"}]
            _et_node["trace"] = ["End Turn"]
            _et_node["_score"] = float(init_score)
            _et_node["_unblk"] = int(init_unblk)
            _rr_nodes.append(_et_node)
            _rr_cands.append({
                "card_index": -1,
                "card_id": "__END_TURN__",
                "card_name": "End Turn",
                "upgraded": False,
                "cost": "0",
                "card_type": "EndTurn",
                "target_type": "None",
                "target": None,
                "beam_score": round(float(init_score), 2),
                "est_unblk": int(init_unblk),
                "is_lethal": False,
                "is_end_turn": True,
                "plan_steps": [{"action": "end_turn"}],
                "trace": ["End Turn"],
            })
        if (
            not _disable_crn
            and _crn_model is not None
            and best_lethal_node is None
            and best_overall.get("first_card") is not None
            and best_overall_score > -50000.0
            and len(_rr_cands) >= 2
        ):
            try:
                import os as _rr_os
                _rr_room = str((combat_state.get("battle") or {}).get("room_type") or combat_state.get("state_type") or "").lower()
                _rr_elite_only = _rr_os.environ.get("STS2_CRN_RERANKER_ELITE_BOSS_ONLY", "0") == "1"
                if (not _rr_elite_only) or (_rr_room in ("elite", "boss")):
                    _rr_rem_hp = sum(
                        max(0.0, float(hen.get("hp") or 0.0))
                        for hen in (alive_enemies or [])
                        if not is_minion_enemy(hen)
                    )
                    _rr_snap = None
                    if getattr(_crn_model, "needs_turn_snapshot", False) or getattr(_crn_model, "trees", None):
                        try:
                            from . import combat_value as _cv_snap_mod
                            _rr_snap = _cv_snap_mod.extract_turn_snapshot_from_adapted_state(combat_state)
                        except Exception:
                            _rr_snap = None
                    _rr_idx, _rr_pred = _crn_model.pick_best_index(
                        _rr_cands,
                        hand=hand,
                        hp_before=_rr_hp_before,
                        max_hp=int((player or {}).get("max_hp") or 80),
                        rem_non_minion_hp=_rr_rem_hp,
                        room_type=_rr_room,
                        act=int((combat_state.get("run") or {}).get("act") or 1),
                        round_num=round_num,
                        character=str((player or {}).get("character_id") or (player or {}).get("character") or ""),
                        energy=float((player or {}).get("energy") or 0.0),
                        stars=float((player or {}).get("stars") or 0.0),
                        turn_snapshot=_rr_snap,
                        obs_state=(combat_state if getattr(_crn_model, "needs_obs_state", False) else None),
                    )
                    _rr_flipped = 0 < _rr_idx < len(_rr_nodes)
                    _rr_vetoed_by = None
                    # Deterministic SLOW ordering guard: never let CRN reorder an Attack ahead of a Skill/Power
                    # when both plans play the exact same card multiset with equal/worse unblocked damage.
                    if _rr_flipped and any(enemy_has_status_present(hen, "SLOW") for hen in (alive_enemies or [])):
                        _c0_nd = _rr_nodes[0]
                        _ck_nd = _rr_nodes[_rr_idx]
                        if (
                            str((_c0_nd.get("first_card") or {}).get("type") or "") != "Attack"
                            and str((_ck_nd.get("first_card") or {}).get("type") or "") == "Attack"
                            and int(_ck_nd.get("_unblk") or 0) >= int(_c0_nd.get("_unblk") or 0)
                        ):
                            _c0_sig = sorted(_norm_card_id(st.get("card_id")) for st in (_c0_nd.get("plan_steps") or []) if st.get("action") == "play_card")
                            _ck_sig = sorted(_norm_card_id(st.get("card_id")) for st in (_ck_nd.get("plan_steps") or []) if st.get("action") == "play_card")
                            if _c0_sig and _c0_sig == _ck_sig:
                                _rr_flipped = False
                                _rr_idx = 0
                                _rr_vetoed_by = "slow"
                    # Deterministic Harvest Exhaust hold & stall guard (FEED / THE_HUNT / HAND_OF_GREED meta-reward invisible to CRN)
                    if _rr_flipped:
                        _c0_nd = _rr_nodes[0]
                        _ck_nd = _rr_nodes[_rr_idx]
                        if int(_ck_nd.get("harvest_kills", 0)) == 0:
                            _EXH_HARVEST = ("FEED", "THE_HUNT")
                            _c0_h = any(_norm_card_id(st.get("card_id")) in _EXH_HARVEST for st in (_c0_nd.get("plan_steps") or []) if st.get("action") == "play_card")
                            _ck_h = any(_norm_card_id(st.get("card_id")) in _EXH_HARVEST for st in (_ck_nd.get("plan_steps") or []) if st.get("action") == "play_card")
                            if _ck_h and not _c0_h:
                                _rr_flipped = False
                                _rr_idx = 0
                                _rr_vetoed_by = "harvest"
                            elif harvest_ctx.get("active") and can_zero_dmg_stall:
                                _c0_nmk = sum(1 for _en in (_c0_nd.get("enemies") or []) if not _en.get("is_minion") and int(_en.get("hp") or 0) <= 0)
                                _ck_nmk = sum(1 for _en in (_ck_nd.get("enemies") or []) if not _en.get("is_minion") and int(_en.get("hp") or 0) <= 0)
                                if _ck_nmk > _c0_nmk:
                                    _rr_flipped = False
                                    _rr_idx = 0
                                    _rr_vetoed_by = "harvest_stall"
                    # Deterministic Meta-Scaling / Max-HP Guard (hallway monsters only; Elite/Boss stays R30 survival-first)
                    if _rr_flipped and _p0_init_on and _cs_room_meta not in ("elite", "boss"):
                        _c0_nd = _rr_nodes[0]
                        _ck_nd = _rr_nodes[_rr_idx]
                        if int(_c0_nd.get("_unblk") or 0) == 0:
                            if int(_ck_nd.get("brightest_used") or 0) > int(_c0_nd.get("brightest_used") or 0):
                                _rr_flipped = False
                                _rr_idx = 0
                                _rr_vetoed_by = "brightest_flame"
                            elif float(_c0_nd.get("meta_gain") or 0.0) > float(_ck_nd.get("meta_gain") or 0.0) + 1e-6:
                                _c0_nmk_m = sum(1 for _en in (_c0_nd.get("enemies") or []) if not _en.get("is_minion") and int(_en.get("hp") or 0) <= 0)
                                _ck_nmk_m = sum(1 for _en in (_ck_nd.get("enemies") or []) if not _en.get("is_minion") and int(_en.get("hp") or 0) <= 0)
                                if _ck_nmk_m <= _c0_nmk_m:
                                    _rr_flipped = False
                                    _rr_idx = 0
                                    _rr_vetoed_by = "meta_gain"
                    # Deterministic Artifact strip ordering guard (same multiset, keep non-Weak/Vuln strip ahead of Weak/Vuln)
                    if _rr_flipped:
                        _art_ids = {
                            str(hen.get("entity_id") or hen.get("id") or "")
                            for hen in (alive_enemies or [])
                            if get_enemy_status_amount(hen, "ARTIFACT") > 0
                        }
                        if _art_ids:
                            _c0_nd = _rr_nodes[0]
                            _ck_nd = _rr_nodes[_rr_idx]
                            if int(_ck_nd.get("_unblk") or 0) >= int(_c0_nd.get("_unblk") or 0):
                                _c0_sig = sorted(_norm_card_id(st.get("card_id")) for st in (_c0_nd.get("plan_steps") or []) if st.get("action") == "play_card")
                                _ck_sig = sorted(_norm_card_id(st.get("card_id")) for st in (_ck_nd.get("plan_steps") or []) if st.get("action") == "play_card")
                                if _c0_sig and _c0_sig == _ck_sig:
                                    _fc0 = _c0_nd.get("first_card") or {}
                                    _fck = _ck_nd.get("first_card") or {}
                                    _tgt0 = str(_c0_nd.get("first_target") or "")
                                    _tgtk = str(_ck_nd.get("first_target") or "")
                                    _hit_art0 = (_tgt0 in _art_ids) or (str(_fc0.get("target_type") or "") == "AllEnemies")
                                    _hit_artk = (_tgtk in _art_ids) or (str(_fck.get("target_type") or "") == "AllEnemies")
                                    if _hit_art0 and _hit_artk:
                                        _wv_re = r"\bapply\s+\d+\s+(?:weak(?:\s+and\s+vulnerable)?|vulnerable(?:\s+and\s+weak)?|poison|doom)\b"
                                        _d0 = str(_fc0.get("description") or "").lower()
                                        _dk = str(_fck.get("description") or "").lower()
                                        _debuff0 = re.search(r"\bapply\s+\d+\s+", _d0)
                                        if _debuff0 and re.search(_wv_re, _dk) and not re.search(_wv_re, _d0):
                                            _rr_flipped = False
                                            _rr_idx = 0
                                            _rr_vetoed_by = "artifact"
                    # Deterministic CONQUEROR -> SOVEREIGN_BLADE guard (scans full plan_steps, not just step #1)
                    if _rr_flipped:
                        _conq_ids = {
                            str(hen.get("entity_id") or hen.get("id") or "")
                            for hen in (alive_enemies or [])
                            if get_enemy_status_amount(hen, "CONQUEROR") > 0
                        }
                        if _conq_ids:
                            _c0_nd = _rr_nodes[0]
                            _ck_nd = _rr_nodes[_rr_idx]
                            def _plan_hits_conq_with_sb(nd: Dict[str, Any]) -> bool:
                                for _st in (nd.get("plan_steps") or ()):
                                    if _st.get("action") == "play_card" and _norm_card_id(_st.get("card_id")) == "SOVEREIGN_BLADE":
                                        if str(_st.get("target_id") or _st.get("target") or "") in _conq_ids:
                                            return True
                                _fc_loc = nd.get("first_card") or {}
                                return (
                                    _norm_card_id(_fc_loc.get("id")) == "SOVEREIGN_BLADE"
                                    and str(nd.get("first_target") or "") in _conq_ids
                                )
                            _c0_sb_on_conq = _plan_hits_conq_with_sb(_c0_nd)
                            _ck_sb_on_conq = _plan_hits_conq_with_sb(_ck_nd)
                            if _c0_sb_on_conq and (not _ck_sb_on_conq) and int(_ck_nd.get("_unblk") or 0) >= int(_c0_nd.get("_unblk") or 0):
                                _rr_flipped = False
                                _rr_idx = 0
                                _rr_vetoed_by = "conqueror"
                    # Bug A + Bug E: Deterministic R30 Low-HP Survival, BURROWED Stun, and Hallway OOD Guardrails
                    if _rr_flipped and _rr_os.environ.get("STS2_R30_SAFETY_GUARD_V1", "0") == "1":
                        _c0_nd = _rr_nodes[0]
                        _ck_nd = _rr_nodes[_rr_idx]
                        _u0 = int(_c0_nd.get("_unblk") or 0)
                        _uk = int(_ck_nd.get("_unblk") or 0)
                        _du = _uk - _u0
                        _hp_g = max(1, int(_rr_hp_before or 1))
                        _c0_kills_g = sum(1 for _en in (_c0_nd.get("enemies") or ()) if not _en.get("is_minion") and int(_en.get("hp") or 0) <= 0)
                        _ck_kills_g = sum(1 for _en in (_ck_nd.get("enemies") or ()) if not _en.get("is_minion") and int(_en.get("hp") or 0) <= 0)
                        _ck_is_et_g = (_ck_nd.get("first_card") is None)
                        _is_eb_room_g = (_rr_room in ("elite", "boss")) or (_cs_room_meta in ("elite", "boss"))
                        # Guard 1 (All rooms): Critical low-HP survival veto — never trade a safe survival line
                        # (>=10 HP and >=45% remaining HP) for a near-death line (<=8 HP or eating >=65% HP)
                        # unless the override kills strictly more non-minion enemies!
                        if (
                            not _ck_is_et_g
                            and _du >= 6
                            and _ck_kills_g <= _c0_kills_g
                            and ((_hp_g - _uk) <= 8 or _uk >= int(_hp_g * 0.65))
                            and (_hp_g - _u0) >= max(10, int(_hp_g * 0.45))
                        ):
                            _rr_flipped = False
                            _rr_idx = 0
                            _rr_vetoed_by = "low_hp_survival"
                        # Guard 2 (BURROWED): Never throw away a 0-unblocked armor-break stun line for >=4 unblocked dmg!
                        elif (
                            not _ck_is_et_g
                            and _u0 == 0
                            and _uk >= 4
                            and _ck_kills_g <= _c0_kills_g
                            and any(enemy_has_status(hen, "BURROWED") for hen in (alive_enemies or ()))
                        ):
                            _rr_flipped = False
                            _rr_idx = 0
                            _rr_vetoed_by = "burrowed_stun"
                        # Guard 3 (Hallway Monsters — OOD for Elite/Boss-trained R30, never vetoes EndTurn gate):
                        # Veto strictly Pareto-dominated overrides (worse unblk AND no gain in dmg/kills/powers/debuffs/draw/scaling)
                        # and moderate-confidence free-HP throws (u0 == 0 -> uk >= 6 with pred < 1.5).
                        elif (not _is_eb_room_g) and (not _ck_is_et_g) and _du > 0 and _ck_kills_g <= _c0_kills_g:
                            def _nd_tot_dmg(nd):
                                return sum(
                                    max(0, (int(en.get("init_hp") or 0) + int(en.get("init_block") or 0)) - (max(0, int(en.get("hp") or 0)) + max(0, int(en.get("block") or 0))))
                                    for en in (nd.get("enemies") or ())
                                    if not en.get("is_minion")
                                )
                            def _nd_debuffs(nd):
                                return sum(
                                    int(en.get("poison") or 0) + int(en.get("doom") or 0) + int(en.get("vuln") or 0) + int(en.get("weak") or 0)
                                    for en in (nd.get("enemies") or ())
                                    if not en.get("is_minion")
                                )
                            def _nd_has_extra_value(ck, c0):
                                if ck.get("has_drawn") and not c0.get("has_drawn"):
                                    return True
                                if int(ck.get("pw_plays") or 0) > int(c0.get("pw_plays") or 0):
                                    return True
                                for _fk in ("str", "dex", "focus", "osty_bonus", "osty_hp", "forge_bonus", "stars", "next_turn_energy", "plating_delta", "buffer_delta"):
                                    if int(ck.get(_fk) or 0) > int(c0.get(_fk) or 0):
                                        return True
                                if len(ck.get("orbs") or ()) > len(c0.get("orbs") or ()):
                                    return True
                                return _nd_debuffs(ck) > _nd_debuffs(c0)
                            if _nd_tot_dmg(_ck_nd) <= _nd_tot_dmg(_c0_nd) and not _nd_has_extra_value(_ck_nd, _c0_nd):
                                _rr_flipped = False
                                _rr_idx = 0
                                _rr_vetoed_by = "hallway_dominated"
                            elif _u0 == 0 and _uk >= 6 and float(_rr_pred) < 1.5 and not _nd_has_extra_value(_ck_nd, _c0_nd):
                                _rr_flipped = False
                                _rr_idx = 0
                                _rr_vetoed_by = "hallway_free_hp"
                    _rr_overrode_cv = bool(_rr_flipped and isinstance(_cv_diag, dict))
                    _rr_chose_et = bool(_rr_flipped and _rr_nodes[_rr_idx].get("first_card") is None)
                    _crn_diag = {
                        "applied": True,
                        "flipped": bool(_rr_flipped),
                        "chosen_idx": int(_rr_idx),
                        "pred": round(float(_rr_pred), 4),
                        "overrode_cv": _rr_overrode_cv,
                        "chose_end_turn": _rr_chose_et,
                    }
                    if _rr_vetoed_by:
                        _crn_diag["vetoed_by"] = _rr_vetoed_by
                    if _rr_flipped:
                        _crn_diag["beam0_unblk"] = int(_rr_nodes[0].get("_unblk") or 0)
                        _crn_diag["chosen_unblk"] = int(_rr_nodes[_rr_idx].get("_unblk") or 0)
                        _crn_diag["beam0_card_ids"] = [
                            str(st.get("card_id") or "")
                            for st in (_rr_nodes[0].get("plan_steps") or [])
                            if st.get("action") == "play_card"
                        ]
                        _crn_diag["chosen_card_ids"] = (
                            ["END_TURN"]
                            if _rr_chose_et
                            else [
                                str(st.get("card_id") or "")
                                for st in (_rr_nodes[_rr_idx].get("plan_steps") or [])
                                if st.get("action") == "play_card"
                            ]
                        )
                    if _rr_flipped:
                        if _rr_overrode_cv:
                            _cv_diag = dict(_cv_diag)
                            _cv_diag["overridden_by_crn"] = True
                        _rr_nd = _rr_nodes[_rr_idx]
                        best_overall = _rr_nd
                        best_overall_score = float(_rr_nd.get("_score", best_overall_score))
                        best_overall_unblk = int(_rr_nd.get("_unblk") or 0)
            except Exception as _rr_exc:
                log(f"[CRN Reranker] Rerank error (falling back to Beam #0): {type(_rr_exc).__name__}: {_rr_exc}")
                _crn_diag = None

    if (
        _p0_init_on
        and best_lethal_node is not None
        and best_lethal_node is not init_sim
        and best_overall.get("_is_lethal")
        and int(best_overall_unblk or 0) == 0
        and round(float(best_lethal_node.get("meta_gain", 0.0)), 3) > round(float(best_overall.get("meta_gain", 0.0)), 3)
    ):
        best_overall = best_lethal_node
        best_overall_score = float(best_lethal_score)
        best_overall_unblk = 0

    if isinstance(_out_details, dict):
        _out_details.clear()
        _best_accel_out = accel_amt + int(best_overall.get("bonus_accel", 0))
        _best_nm_kills = sum(
            1 for en in (best_overall.get("enemies") or ())
            if not en.get("is_minion") and is_enemy_dead_pre_attack(en, _best_accel_out, sim_node=best_overall)
        )
        _best_tot_dmg = sum(
            max(0, (int(en.get("init_hp") or 0) + int(en.get("init_block") or 0)) - (max(0, int(en.get("hp") or 0)) + max(0, int(en.get("block") or 0))))
            for en in (best_overall.get("enemies") or ())
            if not en.get("is_minion")
        )
        _out_details.update({
            "best_plan_steps": list(best_overall.get("plan_steps") or []),
            "best_score": round(best_overall_score, 1) if best_overall.get("first_card") is not None else round(init_score, 1),
            "best_unblocked": int(best_overall_unblk),
            "init_unblk": int(init_unblk),
            "best_non_minion_kills": int(_best_nm_kills),
            "best_total_dmg": int(_best_tot_dmg),
            "has_guaranteed_lethal": bool(best_lethal_node is not None),
            "lethal_plan_steps": list(best_lethal_node.get("plan_steps") or []) if best_lethal_node is not None else [],
            "harvest_ctx": dict(harvest_ctx),
            "combat_value_diag": _cv_diag,
            "crn_reranker_diag": _crn_diag,
        })
        if _capture_top_k > 0:
            _out_details["top_candidates"] = _top_cands_all[:_capture_top_k]

    if best_overall["first_card"] is not None:
        return (
            best_overall["first_card"],
            best_overall["first_target"],
            round(best_overall_score, 1),
            best_overall["trace"],
            best_overall_unblk,
        )
    return None, None, None, [], int(init_unblk)


def is_enemy_asleep(e: Dict[str, Any]) -> bool:
    return enemy_has_status(e, "SLUMBER") or enemy_has_status(e, "ASLEEP") or enemy_has_status(e, "SLEEP")


def is_minion_enemy(e: Dict[str, Any]) -> bool:
    return _is_minion_enemy_default(e)


def _should_skip_begone(hand: List[Dict[str, Any]]) -> bool:
    for _c in hand:
        if _c.get("can_play") and _norm_card_id(_c.get("id")) == "BEGONE":
            # Include unplayable Status/Curse cards and unaffordable low-value cards as valid BEGONE transform targets!
            _others = [x for x in hand if x.get("index") != _c.get("index")]
            _has_low_target = False
            for _x in _others:
                _xid = _norm_card_id(_x.get("id"))
                if _xid == "SOVEREIGN_BLADE":
                    continue
                _xname = str(_x.get("name", "")).replace("+", "").strip()
                _is_basic = _xid.startswith("STRIKE_") or _xname == "Strike" or _xid.startswith("DEFEND_") or _xname == "Defend" or _x.get("type") in ["Status", "Curse"]
                _xscore = evaluate_card(_x)
                if _is_basic or _xscore < 60:
                    _has_low_target = True
                    break
            if not _has_low_target:
                return True
            break
    return False


def _handle_combat_stage1_accelerators(
    hand: List[Dict[str, Any]],
    player: Dict[str, Any],
    battle: Dict[str, Any],
    rem_card_plays: Optional[int],
    energy: int,
    stars: int,
    effective_block: int,
    orbs: List[Dict[str, Any]],
    orb_empty_slots: int,
    has_enrage_enemy: bool,
    alive_enemies: List[Dict[str, Any]],
    attack_target: Dict[str, Any],
    target_id: Optional[str],
    target_thorns: int,
    hp: int,
    has_awake_enemy: bool,
    harvest_guard: Dict[str, Any],
    can_stall_zero: bool,
    play_card_safely_fn: Any,
    api_post_fn: Any,
    log_fn: Any,
    should_sleep: bool = True,
    enemy_will_die_before_attack_fn: Any = None,
) -> bool:

    # 1A-4. Mandatory Play-First Curse (Enthralled: "must be played before other cards")
    for card in hand:
        if card.get("can_play") and "ENTHRALLED" in card.get("id", "").upper():
            if play_card_safely_fn(card, target_id):
                return True

    # 1A-1. Pure 0-Cost Buffs, Energy & Free Accelerators (zero cost, zero self-harm, zero draw ban, zero side effects)
    rem_card_plays, _ = get_remaining_card_play_limit(player, hand=hand, battle=battle)
    if rem_card_plays is not None and rem_card_plays <= 0:
        res = api_post_fn({"action": "end_turn"})
        log_fn(f"Card-play limit reached (0 plays remaining). Ending turn -> {res.get('status')}")
        if should_sleep:
            time.sleep(0.8)
        return True
    _has_playable_rng_card = any(
        c.get("can_play") and sieve_card_text(c, in_combat=True).get("creates_random_card")
        for c in hand
    )
    for card in ([] if (rem_card_plays is not None and rem_card_plays <= 1) else hand):
        if not card.get("can_play"):
            continue
        cost = get_card_energy_cost(card, energy)
        if cost == 0 and str(card.get("cost")) == "0":
            cid = card.get("id", "").upper()
            desc = card.get("description", "").lower()
            if "(hits 0 times)" in desc:
                continue
            _card_sv = sieve_card_text(card, in_combat=True)
            if not _card_sv.get("is_pure_atomic") and not _card_sv.get("creates_random_card"):
                continue
            if _has_playable_rng_card and not _card_sv.get("creates_random_card"):
                continue
            # Side effect cards (draw ban, card cost change, osty death, sacrifice, self harm, discard, exhaust)
            # must be sequenced by Beam Search, NOT fired in Stage 1!
            if any(w in desc for w in ["cannot draw", "additional", "osty dies", "he dies", "lose hp", "lose [hp", "max hp", "damage to yourself", "discard", "exhaust", "double your energy", "into your discard", "into your draw"]) or re.search(r"(?<!enemy\s)(?<!enemies\s)\blose\s+\d+\s+(?:max\s+)?hp\b", desc):
                continue
            if _norm_card_id(cid) in ("BATTLE_TRANCE", "BORROWED_TIME", "BONE_SHARDS", "SACRIFICE", "PREPARED", "BEGONE", "BLOODLETTING", "OFFERING", "TURBO", "DOUBLE_ENERGY", "OVERCLOCK", "BRIGHTEST_FLAME"):
                continue
            if is_osty_attack(card) and any(
                x.get("index") != card.get("index") and x.get("can_play") and x.get("id", "").upper() == "SIC_EM"
                for x in hand
            ):
                continue
            if has_enrage_enemy and card.get("type") == "Skill" and cid not in ["ADRENALINE", "TURBO", "OVERCLOCK", "SCRAWL", "HOTFIX"]:
                continue
            if cid in ["DUALCAST", "SYNCHRONIZE"] and not orbs:
                continue
            if (
                ("channel" in desc or cid == "ZAP")
                and orb_empty_slots <= 0
                and orbs
                and _orb_kind(orbs[0]) == "dark"
                and int(orbs[0].get("evoke_val") or orbs[0].get("evoke_amount") or orbs[0].get("amount") or 0) >= 12
            ):
                continue
            if ("draw_pile" in player or "discard_pile" in player) and ("draw" in desc or is_draw_or_energy_card(card)):
                _s1_draw_cnt = int((_card_sv.get("atomic") or {}).get("draw") or 0)
                if _s1_draw_cnt == 0 and "draw" in desc and not any(
                    p in desc for p in ["whenever you draw", "when you draw", "cannot draw"]
                ):
                    _m_s1 = re.search(r"\bdraw\s+(\d+|a|an)\s+cards?\b", desc)
                    if _m_s1:
                        _tok_s1 = _m_s1.group(1)
                        _s1_draw_cnt = 1 if _tok_s1 in ("a", "an") else int(_tok_s1)
                if _s1_draw_cnt > 0:
                    _s1_sim_ctx = {
                        "energy": max(0, int(energy) - cost),
                        "stars": stars,
                        "block": effective_block,
                        "orbs": orbs,
                    }
                    if evaluate_draw_action_expected_value(
                        _s1_draw_cnt,
                        _s1_sim_ctx,
                        player,
                        alive_enemies,
                        retain_hand_drawn=_card_grants_retain_hand(_norm_card_id(cid), desc),
                    ) <= 0.0:
                        continue
            if (
                any(w in desc for w in ["strength", "focus", "forge", "draw", "energy", "star", "channel", "upgrade all"])
                or is_draw_or_energy_card(card)
                or any(w in cid for w in ["HOTFIX", "REFINE_BLADE", "ADRENALINE", "CONVERGENCE", "ZAP", "TURBO", "OVERCLOCK", "SCRAWL", "MASTER_OF_STRATEGY"])
            ):
                if card.get("type") == "Attack":
                    if enemy_will_die_before_attack_fn is not None and enemy_will_die_before_attack_fn(attack_target):
                        continue
                    if target_thorns > 0 and (player.get("block", 0) < target_thorns and hp <= target_thorns):
                        continue
                    if ((monster_engine.is_slumbering_beetle(attack_target) and monster_engine.get_beetle_slumber(attack_target) > 0) or is_enemy_asleep(attack_target)) and has_awake_enemy:
                        continue
                    if harvest_guard.get("active") and harvest_guard.get("has_harvest_card") and can_stall_zero:
                        continue
                if play_card_safely_fn(card, target_id):
                    return True

    return False


_PARTIAL_KNAPSACK_ACCEL_IDS = frozenset({
    "APOTHEOSIS", "ARMAMENTS", "SEEK", "OMNISCIENCE", "ADRENALINE",
    "OFFERING", "MASTER_OF_STRATEGY", "SCRAWL", "CALCULATED_GAMBLE",
})
_PARTIAL_KNAPSACK_HAND_LOSS_IDS = frozenset({
    "HIDDEN_DAGGERS", "SURVIVOR", "STORM_OF_STEEL", "FIEND_FIRE",
    "SECOND_WIND", "BURNING_PACT", "TRUE_GRIT", "CONCENTRATE",
})


def _should_defer_partial_knapsack_to_beam(
    *,
    target_enemy: Dict[str, Any],
    lethal_card: Optional[Dict[str, Any]],
    hand: List[Dict[str, Any]],
    energy: int,
    effective_block: int,
    hand_status_dmg: int,
    alive_enemies: List[Dict[str, Any]],
    enemy_threats: Dict[str, int],
    is_minion_fn: Any,
    enemy_will_die_before_attack_fn: Any = None,
    mode_override: Optional[int] = None,
) -> bool:
    """Decide whether a single-target Knapsack Lethal should defer to Beam Search + CRN.

    Never defers when killing `target_enemy` ends combat outright (no surviving non-minion
    enemies and target neither splits nor respawns). When other enemies survive:
      mode 0: legacy (never defer)
      mode 1: surgical (defer on playable hand/deck accelerators like Apotheosis, discard-cost
              lethal cards like Hidden Daggers, or surviving unblocked damage with playable Block/AoE)
      mode 2: full multi-enemy deferral (always defer unless killing target ends combat)
    """
    if not target_enemy:
        return False
    raw_mode = mode_override if mode_override is not None else os.environ.get("STS2_DEFER_PARTIAL_KNAPSACK", "1")
    try:
        mode = int(raw_mode)
    except (TypeError, ValueError):
        mode = 0

    splits_or_respawns = (
        monster_engine.does_enemy_split_on_death(target_enemy)
        or monster_engine.does_enemy_respawn_on_death(target_enemy)
    )
    if splits_or_respawns and os.environ.get("STS2_PREEMPT_RESPAWN_GUARD", "1") != "0":
        return True
    if mode <= 0:
        return False

    def _will_die(e: Dict[str, Any]) -> bool:
        return bool(enemy_will_die_before_attack_fn(e)) if enemy_will_die_before_attack_fn else False

    tid = target_enemy.get("entity_id")
    other_live = [
        oe for oe in (alive_enemies or ())
        if oe.get("entity_id") != tid and not _will_die(oe) and not is_enemy_dying_or_untargetable(oe)
    ]
    if is_minion_fn(target_enemy):
        combat_ends_on_kill = (len(other_live) == 0)
    else:
        other_live_leaders = [oe for oe in other_live if not is_minion_fn(oe)]
        combat_ends_on_kill = (len(other_live_leaders) == 0) and (not splits_or_respawns)
    if combat_ends_on_kill:
        return False

    if mode >= 2:
        return True

    lc_id = _norm_card_id(lethal_card.get("id")) if isinstance(lethal_card, dict) else ""
    lc_desc = str((lethal_card or {}).get("description") or "").lower()
    if lc_id in _PARTIAL_KNAPSACK_HAND_LOSS_IDS or "discard " in lc_desc:
        return True
    for c in (hand or ()):
        if not isinstance(c, dict) or not c.get("can_play"):
            continue
        cid_c = _norm_card_id(c.get("id"))
        if cid_c in _PARTIAL_KNAPSACK_ACCEL_IDS and get_card_energy_cost(c, energy) <= energy:
            return True
    other_dmg = sum(int(enemy_threats.get(oe.get("entity_id"), 0) or 0) for oe in other_live)
    other_unblk = max(0, other_dmg + int(hand_status_dmg or 0) - int(effective_block or 0))
    if other_unblk > 0:
        for c in (hand or ()):
            if not isinstance(c, dict) or not c.get("can_play"):
                continue
            if get_card_energy_cost(c, energy) > energy:
                continue
            desc_c = str(c.get("description") or "").lower()
            if is_block_card(c) or c.get("target_type") == "AllEnemies" or "all enemies" in desc_c:
                return True
    return False


def _handle_combat_stage2_knapsack(
    can_attack: bool,
    is_lethal_primary: bool,
    unblocked: int,
    attack_target: Dict[str, Any],
    lethal_card_primary: Optional[Dict[str, Any]],
    lethal_dmg_primary: int,
    hand: List[Dict[str, Any]],
    energy: int,
    stars: int,
    orbs: List[Dict[str, Any]],
    alive_enemies: List[Dict[str, Any]],
    player: Dict[str, Any],
    round_num: int,
    skip_non_harvest_preempt: bool,
    target_id: Optional[str],
    play_card_safely_fn: Any,
    alive_non_thorns: List[Dict[str, Any]],
    has_awake_enemy: bool,
    has_fogmog_alive: bool,
    enemy_threats: Dict[str, int],
    harvest_guard: Dict[str, Any],
    can_stall_zero: bool,
    log_fn: Any,
    enemy_will_die_before_attack_fn: Any = None,
    enemy_already_doomed_post_attack_fn: Any = None,
    max_cards_to_play: Optional[int] = None,
    battle: Optional[Dict[str, Any]] = None,
    effective_block: int = 0,
    hand_status_dmg: int = 0,
) -> Tuple[bool, bool, bool, Optional[Dict[str, Any]], int]:
    harvest_suppressed_kill = False

    def _will_die(e):
        return enemy_will_die_before_attack_fn(e) if enemy_will_die_before_attack_fn else False

    def _is_doomed(e):
        return enemy_already_doomed_post_attack_fn(e) if enemy_already_doomed_post_attack_fn else False

    # Note: If `unblocked == 0` (we have no unblocked incoming attack this turn!), we can ALSO accept a Post-Attack Doom Kill (`allow_post_attack_doom=True`)!
    has_live_non_minion_leader = any(
        not is_minion_enemy(oe) and not _will_die(oe) and not is_enemy_dying_or_untargetable(oe)
        for oe in alive_enemies
    )
    _primary_is_skippable_minion = (
        has_live_non_minion_leader
        and _is_reviving_or_fleeing_minion(attack_target)
        and not _is_high_value_minion_override(attack_target)
    )
    if (
        can_attack
        and not is_lethal_primary
        and not _primary_is_skippable_minion
        and unblocked == 0
        and not _will_die(attack_target)
        and not _is_doomed(attack_target)
    ):
        is_lethal_primary, lethal_card_primary, lethal_dmg_primary, lethal_spent_e, lethal_atk_hits = solve_lethal_knapsack(
            hand, energy, stars, attack_target, orbs=orbs, alive_enemy_count=len(alive_enemies),
            alive_enemies=alive_enemies, player=player, round_num=round_num, allow_post_attack_doom=True,
            max_cards_to_play=max_cards_to_play, battle=battle,
        )
        if is_lethal_primary and skip_non_harvest_preempt:
            harvest_suppressed_kill = True

    if can_attack and is_lethal_primary and lethal_card_primary and not skip_non_harvest_preempt:
        if not _should_defer_partial_knapsack_to_beam(
            target_enemy=attack_target,
            lethal_card=lethal_card_primary,
            hand=hand,
            energy=energy,
            effective_block=effective_block,
            hand_status_dmg=hand_status_dmg,
            alive_enemies=alive_enemies,
            enemy_threats=enemy_threats,
            is_minion_fn=is_minion_enemy,
            enemy_will_die_before_attack_fn=enemy_will_die_before_attack_fn,
        ):
            target_ehp = attack_target.get("hp", 0) + attack_target.get("block", 0)
            log_fn(f"*** KNAPSACK LETHAL on {attack_target.get('name')} (EHP {target_ehp} <= Constrained Dmg {lethal_dmg_primary}, Energy {energy}) ***")
            if play_card_safely_fn(lethal_card_primary, target_id):
                return True, harvest_suppressed_kill, is_lethal_primary, lethal_card_primary, lethal_dmg_primary

    for other_e in alive_non_thorns:
        other_id = other_e.get("entity_id")
        other_eid_low = (other_id or "").lower()
        if other_id == target_id or _will_die(other_e) or _is_doomed(other_e):
            continue
        if ((monster_engine.is_slumbering_beetle(other_e) and monster_engine.get_beetle_slumber(other_e) > 0) or is_enemy_asleep(other_e)) and has_awake_enemy:
            continue
        if (
            has_live_non_minion_leader
            and _is_reviving_or_fleeing_minion(other_e)
            and not _is_high_value_minion_override(other_e)
        ):
            continue
        # Eye with Teeth (Fogmog 幻象): 绝不花 1 点能量或 1 颗星去单点它！
        # 仅当 0 费 0 星 低伤单卡 (lethal_dmg_sec <= 8) 能顺手点破时才允许打！
        is_base_eye = "eye_with_teeth" in other_eid_low and has_fogmog_alive
        if not is_base_eye and enemy_threats.get(other_id, 0) <= 0:
            continue
        is_lethal_sec, lethal_card_sec, lethal_dmg_sec, _, _ = solve_lethal_knapsack(
            hand, energy, stars, other_e, orbs=orbs, alive_enemy_count=len(alive_enemies),
            alive_enemies=alive_enemies, player=player, round_num=round_num, allow_post_attack_doom=(unblocked == 0),
            max_cards_to_play=max_cards_to_play, battle=battle,
        )
        if is_lethal_sec and lethal_card_sec:
            if (
                harvest_guard.get("active")
                and harvest_guard.get("has_harvest_card")
                and can_stall_zero
                and not is_minion_enemy(other_e)
                and _norm_card_id(lethal_card_sec.get("id")) not in _HARVEST_CARD_IDS
            ):
                harvest_suppressed_kill = True
                continue
            if is_base_eye:
                # 仅 0 费 0 星 低伤单卡 (dmg <= 8) 顺手点破才允许，否则跳过，集火 Fogmog 本体！
                if not (get_card_energy_cost(lethal_card_sec, energy) == 0 and get_card_star_cost(lethal_card_sec) == 0 and lethal_dmg_sec <= 8):
                    continue
            if _should_defer_partial_knapsack_to_beam(
                target_enemy=other_e,
                lethal_card=lethal_card_sec,
                hand=hand,
                energy=energy,
                effective_block=effective_block,
                hand_status_dmg=hand_status_dmg,
                alive_enemies=alive_enemies,
                enemy_threats=enemy_threats,
                is_minion_fn=is_minion_enemy,
                enemy_will_die_before_attack_fn=enemy_will_die_before_attack_fn,
            ):
                continue
            other_ehp = other_e.get("hp", 0) + other_e.get("block", 0)
            log_fn(f"*** KNAPSACK LETHAL on secondary {other_e.get('name')} (EHP {other_ehp} <= Constrained Dmg {lethal_dmg_sec}) ***")
            if play_card_safely_fn(lethal_card_sec, other_id):
                return True, harvest_suppressed_kill, is_lethal_primary, lethal_card_primary, lethal_dmg_primary
    return False, harvest_suppressed_kill, is_lethal_primary, lethal_card_primary, lethal_dmg_primary


def _handle_combat_stage3_fallback(
    alive_enemies: List[Dict[str, Any]],
    incoming_damage: int,
    hand: List[Dict[str, Any]],
    has_enrage_enemy: bool,
    can_attack: bool,
    enemy_threats: Dict[str, int],
    target_id: Optional[str],
    play_card_safely_fn: Any,
    energy: int,
    unblocked: int,
    hp: int,
    is_dps_race: bool,
    player: Dict[str, Any],
    target_thorns: int,
    attack_target: Dict[str, Any],
    has_awake_enemy: bool,
    harvest_guard: Dict[str, Any],
    can_stall_zero: bool,
    orbs: List[Dict[str, Any]],
    enemy_will_die_before_attack_fn: Any = None,
) -> bool:

    attacking_enemies = [e for e in alive_enemies if enemy_is_attacking(e)]

    # 3A. Damage-mitigating Debuffs (Weak / Strength down) when enemy is attacking
    if incoming_damage > 0:
        for card in hand:
            if not card.get("can_play"):
                continue
            cid = card.get("id", "").upper()
            if has_enrage_enemy and card.get("type") == "Skill" and cid not in ["LEG_SWEEP", "PIERCING_WAIL", "MALAISE", "TAUNT"]:
                continue
            if applies_weak_or_str_down(card):
                if card.get("type") == "Attack" and not can_attack:
                    continue
                non_weak_attackers = [e for e in attacking_enemies if not enemy_has_status(e, "WEAK")]
                debuff_target_obj = max(non_weak_attackers or attacking_enemies or alive_enemies, key=lambda e: enemy_threats.get(e.get("entity_id"), 0))
                if cid == "NAIL" and not enemy_has_status(debuff_target_obj, "IMPALED"):
                    continue
                debuff_target = debuff_target_obj.get("entity_id")
                if play_card_safely_fn(card, debuff_target or target_id):
                    return True

    # 3B. Powers & Scaling Setup
    # 3B. Powers & Scaling Setup (play whenever long-term benefit outweighs immediate unblocked damage)
    for card in hand:
        if card.get("can_play") and card.get("type") == "Power":
            cost = get_card_energy_cost(card, energy)
            rem_block_cap = max(0, energy - cost) * 5
            defensive_power = any(w in card.get("id", "").upper() for w in ["BUFFER", "WRAITH_FORM", "FOOTWORK", "AFTERIMAGE", "FEEL_NO_PAIN", "DEFRAGMENT", "STONE_ARMOR", "ABRASIVE", "SHROUD", "CRIMSON_MANTLE", "ETERNAL_ARMOR", "PARRY", "PILLAR_OF_CREATION", "CHILD_OF_THE_STARS", "DANSE_MACABRE"])
            if (
                unblocked == 0
                or incoming_damage == 0
                or (unblocked < hp - 8 and (unblocked - rem_block_cap) <= max(10, int(hp * 0.35)))
                or (defensive_power and (hp >= 20 or unblocked <= 10))
            ):
                if play_card_safely_fn(card, target_id):
                    return True
    # 3C. Vulnerable Setup & High-Impact Core Class Skills
    if hp <= 18 or unblocked >= hp:
        acceptable_chip = 0
    elif is_dps_race and hp >= 38:
        acceptable_chip = int(get_macro_param("acceptable_chip_dps_race", 4))
    else:
        acceptable_chip = int(get_macro_param("acceptable_chip_normal", 2))
    if get_player_status_amount(player, "GAMBIT") > 0:
        acceptable_chip = 0

    can_spare_for_setup = (unblocked <= acceptable_chip) or (hp >= 35 and unblocked <= 8 and is_dps_race)

    # 3C-0. Playable Self-Harm Statuses in Hand (Beckon: lose 6 HP ignoring Block!)
    # Toxic / Frantic Escape: NEVER play before defense! Toxic's end-of-turn 5 dmg is already counted in unblocked damage.
    for card in hand:
        if not card.get("can_play"):
            continue
        cid = card.get("id", "").upper()
        if cid == "BECKON":
            if play_card_safely_fn(card, target_id):
                return True

    if can_attack and not enemy_has_status(attack_target, "VULNERABLE"):
        for card in hand:
            if not card.get("can_play"):
                continue
            if has_enrage_enemy and card.get("type") == "Skill":
                continue
            if applies_vulnerable(card):
                # Do not waste pure Block+Vuln skills (Taunt) when Incoming Dmg == 0 and no follow-up attack energy remains!
                if is_block_card(card) and unblocked == 0 and energy - get_card_energy_cost(card, energy) < 1:
                    continue
                cost = get_card_energy_cost(card, energy)
                if can_spare_for_setup or (energy - cost >= 1 and unblocked <= 11 and hp >= 30):
                    if play_card_safely_fn(card, target_id):
                        return True


    # Blade Dance / 造牌溢出保护：手牌 >= 8 且持有造牌技能时，必须先打掉已有 0 费攻击牌腾出手牌空间，再开造牌，避免手牌满 10 张溢出！
    if len(hand) >= 8 and not (enemy_will_die_before_attack_fn is not None and enemy_will_die_before_attack_fn(attack_target)) and any(c.get("can_play") and c.get("id", "").upper() in ["BLADE_DANCE", "CLOAK_AND_DAGGER", "HIDDEN_DAGGERS", "WHITE_NOISE", "INFERNAL_BLADE"] for c in hand):
        for card in hand:
            if not card.get("can_play"):
                continue
            cid = card.get("id", "").upper()
            if card.get("type") == "Attack" and get_card_energy_cost(card, energy) == 0 and cid in ["SHIV", "BACKSTAB", "NEUTRALIZE"]:
                if target_thorns > 0 and (player.get("block", 0) < target_thorns and hp <= target_thorns):
                    continue
                if ((monster_engine.is_slumbering_beetle(attack_target) and monster_engine.get_beetle_slumber(attack_target) > 0) or is_enemy_asleep(attack_target)) and has_awake_enemy:
                    continue
                if harvest_guard.get("active") and harvest_guard.get("has_harvest_card") and can_stall_zero:
                    continue
                if play_card_safely_fn(card, target_id):
                    return True
    # BEGONE! 安全检查：仅当手牌中有低价值可变形牌（基础 Strike/Defend、状态/诅咒牌、或 evaluate_card < 60）时才打出
    _begone_skip = _should_skip_begone(hand)


    if not has_enrage_enemy:
        engine_skills = [
            c for c in hand
            if c.get("can_play")
            and is_scaling_or_engine_skill(c, alive_enemies=alive_enemies, orbs=orbs, hand=hand, energy=energy)
            and not is_block_card(c)
        ]
        engine_skills.sort(key=lambda c: evaluate_card(c), reverse=True)
        for card in engine_skills:
            cid = card.get("id", "").upper()
            # Sleight of Flesh 没有任何减益牌时就是 2 费空过废牌；本回合高额不可避免伤害时也不应花 2 费开它
            if cid == "SLEIGHT_OF_FLESH" and (not _has_any_debuff_card(player) or unblocked >= 5):
                continue
            if cid == "BEGONE" and _begone_skip:
                continue
            cost = get_card_energy_cost(card, energy)
            if can_spare_for_setup or cost == 0 or (energy - cost >= 1 and unblocked <= 9 and hp >= 28):
                if play_card_safely_fn(card, target_id):
                    return True

    return False


def _handle_combat_stage4_fallback(
    unblocked: int,
    acceptable_chip: int,
    hand: List[Dict[str, Any]],
    energy: int,
    player: Dict[str, Any],
    alive_enemies: List[Dict[str, Any]],
    is_dps_race: bool,
    hp: int,
    target_id: Optional[str],
    play_card_safely_fn: Any,
    can_attack: bool,
    attack_target: Dict[str, Any],
    has_enrage_enemy: bool,
    orbs: List[Dict[str, Any]],
    orb_empty_slots: int,
    effective_block: int,
    incoming_damage: int,
    api_post_fn: Any,
    log_fn: Any,
    should_sleep: bool = True,
    enemy_will_die_before_attack_fn: Any = None,
    enemy_already_doomed_post_attack_fn: Any = None,
) -> None:
    _begone_skip = _should_skip_begone(hand)

    def _will_die(e):
        return enemy_will_die_before_attack_fn(e) if enemy_will_die_before_attack_fn else False

    def _is_doomed(e):
        return enemy_already_doomed_post_attack_fn(e) if enemy_already_doomed_post_attack_fn else False

    # 4A. Defense when unblocked damage exceeds acceptable chip threshold
    if unblocked > acceptable_chip:
        block_cards = [c for c in hand if c.get("can_play") and is_block_card(c)]

        def block_card_priority(c):
            cost = get_card_energy_cost(c, energy)
            blk = estimate_card_block(c, current_energy=energy, player=player, alive_enemies=alive_enemies)
            cid = c.get("id", "").upper()
            desc_b = (c.get("description") or "").lower()
            if "THE_GAMBIT" in cid:
                has_active_ret = (
                    get_player_status_amount(player, "BARRICADE") > 0
                    or get_player_status_amount(player, "BLUR") > 0
                    or player_has_relic(player, "STURDY_CLAMP")
                )
                has_ret_hand = any(
                    (c2.get("id") or "").upper() in ["BLUR", "PROLONG", "BARRICADE", "ENTRENCH", "BODY_SLAM"]
                    for c2 in hand
                )
                if not has_active_ret and not has_ret_hand and unblocked < hp:
                    return (False, -2, 0, 0, -100)
            # Play Second Wind LAST among block cards so it doesn't exhaust good block/skill cards still in hand!
            if "SECOND_WIND" in cid:
                return (False, -1, 0, blk / max(1, cost), 0)
            not_retained = 0 if "retain" in desc_b else 1
            is_hybrid = 1 if (c.get("type") == "Attack" or is_draw_or_energy_card(c) or any(k in cid for k in ["GLACIER", "GLASSWORK", "FLAME_BARRIER", "LEG_SWEEP", "CLOAK_AND_DAGGER", "CHARGE_BATTERY", "ARMAMENTS", "DEFY", "TAUNT", "BULWARK", "BODYGUARD"])) else 0
            return (cost == 0, is_hybrid, not_retained, blk / max(1, cost), evaluate_card(c))
        block_cards.sort(key=block_card_priority, reverse=True)
        has_strong_attack = can_attack and any(
            c.get("can_play") and c.get("type") == "Attack" and estimate_card_damage(
                c, energy, attack_target, orbs=orbs, orb_empty_slots=orb_empty_slots, alive_enemies=alive_enemies, player=player
            ) >= 8
            for c in hand
        )
        for card in block_cards:
            cid = card.get("id", "").upper()
            if "THE_GAMBIT" in cid:
                has_active_ret = (
                    get_player_status_amount(player, "BARRICADE") > 0
                    or get_player_status_amount(player, "BLUR") > 0
                    or player_has_relic(player, "STURDY_CLAMP")
                )
                has_ret_hand = any(
                    (c2.get("id") or "").upper() in ["BLUR", "PROLONG", "BARRICADE", "ENTRENCH", "BODY_SLAM"]
                    for c2 in hand
                )
                if not has_active_ret and not has_ret_hand and unblocked < hp:
                    continue
            # Never play Second Wind if there are 0 other non-Attack cards in hand (it would grant 0 Block and waste 1 Energy)!
            if "SECOND_WIND" in cid:
                other_non_atks = sum(1 for c in hand if c.get("index") != card.get("index") and c.get("type") != "Attack")
                if other_non_atks == 0:
                    continue
            cost = get_card_energy_cost(card, energy)
            blk = estimate_card_block(card, current_energy=energy, player=player)
            if blk <= 0:
                continue
            if has_enrage_enemy and unblocked <= 5 and card.get("type") == "Skill":
                continue
            if cost >= 1 and unblocked <= 2 and hp > 18:
                continue
            # Anti-Frail-turtling: in a DPS race when Frail reduces a 1-cost basic Defend to <= 3 Block and it won't prevent death, prioritize attacking!
            if is_dps_race and cost >= 1 and blk <= 3 and card.get("type") == "Skill" and has_strong_attack and unblocked < (hp - 6):
                continue
            if play_card_safely_fn(card, target_id):
                return
    # 4B. High-Value Attacks & Remaining Engine Skills (Offensive Tempo)
    # Skip attacking if `attack_target` is already guaranteed to die to Doom/Poison/Orbs!
    if can_attack and not _will_die(attack_target) and not _is_doomed(attack_target) and not is_enemy_dying_or_untargetable(attack_target):
        offensive_pool = []
        _track_arr_h, _init_arr_h = _get_initial_arrow_state(player, hand)
        for card in hand:
            if not card.get("can_play"):
                continue
            if _track_arr_h and _init_arr_h is not None and _init_arr_h <= 0 and _card_shoots_arrow(card):
                continue
            cid = card.get("id", "").upper()
            ctype = card.get("type", "")
            desc_low = (card.get("description") or "").lower()
            if "(hits 0 times)" in desc_low:
                continue
            if cid in ["ACCELERANT", "BUBBLE_BUBBLE", "MIRAGE"] and not any(enemy_has_status(e, "POISON") for e in alive_enemies):
                continue
            if cid in ["DUALCAST", "MULTI_CAST", "QUADCAST", "SYNCHRONIZE"] and not orbs:
                continue
            if ctype == "Attack" or (not has_enrage_enemy and is_scaling_or_engine_skill(card, alive_enemies=alive_enemies, orbs=orbs, hand=hand, energy=energy)):
                offensive_pool.append(card)
        def offense_priority(c):
            cost = max(0.5, get_card_energy_cost(c, energy))
            dmg = estimate_card_damage(
                c, current_energy=energy, enemy=attack_target, orbs=orbs,
                orb_empty_slots=orb_empty_slots, alive_enemies=alive_enemies, player=player
            )
            p_add, acc_add, _ = estimate_card_poison(c, enemy=attack_target, player=player, alive_enemy_count=len(alive_enemies))
            d_add, _ = estimate_card_doom(c, enemy=attack_target, player=player, attack_dmg_dealt=dmg)
            if c.get("target_type") == "AllEnemies" and len(alive_enemies) > 1:
                dmg *= len(alive_enemies)
            engine_bonus = 12 if (c.get("type") == "Skill" and is_scaling_or_engine_skill(c, alive_enemies=alive_enemies, orbs=orbs, hand=hand, energy=energy)) else 0
            vuln_bonus = 8 if (applies_vulnerable(c) and not enemy_has_status(attack_target, "VULNERABLE")) else 0
            draw_bonus = 5 if is_draw_or_energy_card(c) else 0
            # Osty / Sic 'Em 出牌顺序：SIC_EM/HIGH_FIVE 优先挂易伤/召唤，UNLEASH/RATTLE 在 Osty 血量叠满后再打最高爆发
            cid = c.get("id", "").upper()
            other_osty_playable = any(
                x.get("index") != c.get("index") and x.get("can_play") and is_osty_attack(x)
                for x in hand
            )
            osty_bonus = 0
            if cid in ["SIC_EM", "HIGH_FIVE"] and (other_osty_playable or energy >= 1):
                osty_bonus = 25
            elif cid in ["UNLEASH", "RATTLE"] and (other_osty_playable or energy >= 1):
                osty_bonus = -20
            finisher_pen = 0
            if _is_finisher_card(cid, (c.get("description") or "").lower()):
                other_atk_playable = any(
                    x.get("index") != c.get("index")
                    and x.get("type") == "Attack"
                    and not _is_finisher_card(x.get("id", "").upper(), (x.get("description") or "").lower())
                    and get_card_energy_cost(x, energy) <= energy
                    for x in offensive_pool
                )
                if other_atk_playable:
                    finisher_pen = -25
            return (dmg + p_add * 1.5 + acc_add * 6 + d_add * 0.8 + engine_bonus + vuln_bonus + draw_bonus + osty_bonus + finisher_pen) / cost

        # Blade Dance / 造牌溢出保护：手牌 >= 8 且持有造牌技能时，先打掉手里已有的 0 费攻击牌再造牌，避免手牌满 10 张溢出导致 card_index 错位！
        if len(hand) >= 8 and any(c.get("can_play") and c.get("id", "").upper() in ["BLADE_DANCE", "CLOAK_AND_DAGGER", "HIDDEN_DAGGERS", "WHITE_NOISE", "INFERNAL_BLADE"] for c in hand):
            for card in hand:
                if not card.get("can_play"):
                    continue
                cid = card.get("id", "").upper()
                if card.get("type") == "Attack" and get_card_energy_cost(card, energy) == 0 and cid in ["SHIV", "BACKSTAB", "NEUTRALIZE"]:
                    if play_card_safely_fn(card, target_id):
                        return
        offensive_pool.sort(key=offense_priority, reverse=True)
        for card in offensive_pool:
            cid = card.get("id", "").upper()
            if cid == "SLEIGHT_OF_FLESH" and (not _has_any_debuff_card(player) or unblocked >= 5):
                continue
            if cid == "BEGONE" and _begone_skip:
                continue
            if play_card_safely_fn(card, target_id):
                return

    # 4C. Cleanup Utility / Exhaustable Statuses / Residual Block if Energy Remains
    for card in hand:
        if not card.get("can_play"):
            continue
        ctype = card.get("type", "")
        cid = card.get("id", "").upper()
        if cid == "BEGONE" and _begone_skip:
            continue
        desc = card.get("description", "").lower()
        if ctype in ["Status", "Curse"]:
            is_self_harm = cid == "TOXIC" or "take " in desc or "lose " in desc
            if is_self_harm:
                surplus_block = effective_block - incoming_damage
                if not ((unblocked == 0 and surplus_block >= 5) or hp >= 45):
                    continue
            if play_card_safely_fn(card, target_id):
                return
            continue
        if ctype != "Skill" or has_enrage_enemy:
            continue
        # Never play self-harm skills (Bloodletting, Offering, Brand) or turn-ending skills in 4C cleanup!
        if any(w in desc for w in ["lose hp", "lose [hp", "lose 1 hp", "lose 2 hp", "lose 3 hp", "lose 6 hp", "damage to yourself", "end your turn"]) or cid in ["BLOODLETTING", "OFFERING", "BRAND"]:
            continue
        if cid in ["ACCELERANT", "BUBBLE_BUBBLE", "MIRAGE"] and not any(enemy_has_status(e, "POISON") for e in alive_enemies):
            continue
        if "HAVOC" in cid and get_card_energy_cost(card, energy) > 0:
            continue
        if "SECOND_WIND" in cid:
            other_non_atks = sum(1 for c in hand if c.get("index") != card.get("index") and c.get("type") != "Attack")
            if other_non_atks == 0:
                continue
        if "(hits 0 times)" in desc:
            continue
        if cid in ["DUALCAST", "MULTI_CAST", "QUADCAST", "SYNCHRONIZE"] and not orbs:
            continue
        if cid in ["ANTICIPATE", "RAGE", "DOUBLE_ENERGY"] and unblocked == 0:
            continue
        if incoming_damage == 0 and _is_pure_temp_mitigation_exhaust_skill(card, player):
            continue
        if is_block_card(card) and unblocked == 0:
            if not any(w in desc for w in ["draw", "energy", "star", "channel", "summon", "upgrade", "next turn", "retain", "forge"]) and cid not in ["BLUR", "CHARGE_BATTERY", "GLACIER", "GLASSWORK", "COOLHEADED", "BACKFLIP", "SHRUG_IT_OFF", "ARMAMENTS", "DEFY", "BULWARK", "BODYGUARD"]:
                continue
        if play_card_safely_fn(card, target_id):
            return
    res = api_post_fn({"action": "end_turn"})
    log_fn(f"Ending turn -> {res.get('status')}")
    if should_sleep:
        _wait_for_live_turn_end(run_history.get("last_combat_state"))





def handle_combat(state, api_post_fn=None, session_cache=None, yield_for_agent=False, allow_proactive_potions=True, beam_details=None):
    api_post = api_post_fn or _default_api_post
    _should_sleep = api_post is _default_api_post

    def play_card_safely(card, target_id=None):
        ok_play = _play_card_safely_core(card, target_id=target_id, api_post_fn=api_post)
        if ok_play:
            _p_play = state.get("player") or {}
            _record_impaled_card_play(
                card,
                target_id,
                alive_enemies,
                player=_p_play,
                energy=int(_p_play.get("energy") or 0),
                orbs=_p_play.get("orbs") or [],
            )
        return ok_play

    battle = state.get("battle", {})
    if not battle.get("is_play_phase", False):
        if _should_sleep:
            time.sleep(0.3)
        return

    enemies = battle.get("enemies", [])
    alive_enemies = [e for e in enemies if e.get("hp", 0) > 0 and not e.get("is_dead")]
    if not alive_enemies:
        has_pending_revive = bool(battle.get("has_pending_revive") or battle.get("reviving_enemies"))
        if not battle.get("in_card_play", False):
            empty_polls = int(run_history.get("_empty_enemies_play_polls", 0) or 0) + 1
            run_history["_empty_enemies_play_polls"] = empty_polls
            if has_pending_revive or empty_polls >= 4:
                run_history["_empty_enemies_play_polls"] = 0
                res = api_post({"action": "end_turn"})
                log(f"Pending enemy revive / empty play phase -> end_turn ({res.get('status') if isinstance(res, dict) else 'ok'})")
                if _should_sleep:
                    time.sleep(0.8)
                return
        if _should_sleep:
            time.sleep(0.3)
        return
    run_history["_empty_enemies_play_polls"] = 0
    if yield_for_agent:
        jit_yield = check_combat_jit_requirements(state, session_cache=session_cache)
        if jit_yield is not None:
            return jit_yield

    run_history["last_enemy"] = " & ".join([e.get("name", "Monster") for e in alive_enemies])
    stype = state.get("state_type", "monster")
    round_num = battle.get("round", 1)

    _enc_tokens = frozenset(
        f"{e.get('entity_id', e.get('name', ''))}:{int(e.get('max_hp') or 0)}"
        for e in enemies
    )
    _enc_sig = "|".join(sorted(_enc_tokens))
    _cur_floor = int(state.get("floor") or (state.get("run") or {}).get("floor") or 0)
    _enc_base_counts: Dict[str, int] = {}
    for e in enemies:
        _raw_eid = str(e.get("entity_id") or e.get("name") or "")
        _base_eid = re.sub(r"_\d+$", "", _raw_eid)
        _bk = f"{_base_eid}:{int(e.get('max_hp') or 0)}"
        _enc_base_counts[_bk] = _enc_base_counts.get(_bk, 0) + 1
    _prev_round = int(run_history.get("_harvest_prev_round", 0) or 0)
    _prev_floor = int(run_history.get("_harvest_prev_floor", 0) or 0)
    _prev_sig = run_history.get("_harvest_encounter_sig")
    _prev_base_counts = run_history.get("_harvest_encounter_base_counts")
    _has_base_overlap = (
        any(int(_prev_base_counts.get(k, 0) or 0) > 0 for k in _enc_base_counts)
        if (isinstance(_prev_base_counts, dict) and _prev_base_counts)
        else (bool(frozenset(str(_prev_sig).split("|")) & _enc_tokens) if _prev_sig else True)
    )
    _same_multiset_subset = (
        isinstance(_prev_base_counts, dict)
        and all(_enc_base_counts.get(k, 0) <= int(_prev_base_counts.get(k, 0) or 0) for k in _enc_base_counts)
    )
    _floor_changed_r1 = (_cur_floor > 0 and _prev_floor > 0 and _cur_floor != _prev_floor)
    # Treat as a new combat ONLY when round resets, floor changes on R1, or enemies share zero base overlap
    # (mid-turn kills may renumber `INKLET_2` -> `INKLET_1` and must NOT wipe per-round potion caps!).
    _is_new_combat = (
        (round_num < _prev_round)
        or (round_num <= 1 and _prev_round > 1)
        or (bool(_prev_sig) and bool(_enc_base_counts) and not _has_base_overlap)
        or (
            round_num <= 1
            and bool(_prev_sig)
            and (
                _floor_changed_r1
                or (not (_cur_floor > 0 and _prev_floor > 0) and _prev_sig != _enc_sig and not _same_multiset_subset)
            )
        )
    )
    if _is_new_combat:
        run_history["harvest_stall_turns"] = 0
        run_history["_harvest_last_stall_round"] = 0
        run_history.pop("_potion_held_buckets", None)
        run_history.pop("_potion_held_rounds", None)
        run_history.pop("_potions_used_by_round", None)
        run_history.pop("_impaled_arrow_hits", None)
        run_history.pop("_impaled_prev_live_eids", None)
        if session_cache is not None and hasattr(session_cache, "clear_combat_potion_decisions"):
            session_cache.clear_combat_potion_decisions(keep_active=True)
    elif _prev_round and round_num != _prev_round:
        run_history.pop("_potion_held_rounds", None)
        _prm = run_history.get("_potions_used_by_round")
        if isinstance(_prm, dict):
            _prm.pop(int(_prev_round), None)
        if session_cache is not None and hasattr(session_cache, "consume_combat_decision"):
            session_cache.consume_combat_decision("potion", str(_prev_round))
    _cur_live_eids = {str(e.get("entity_id") or e.get("id") or "") for e in alive_enemies}
    _prev_live_eids = run_history.get("_impaled_prev_live_eids")
    _imp_map = run_history.get("_impaled_arrow_hits")
    if isinstance(_imp_map, dict) and _imp_map:
        # Clear all tracked queues if an enemy disappeared in a multi-enemy fight (guard against index renumbering).
        if isinstance(_prev_live_eids, set) and (_prev_live_eids - _cur_live_eids) and len(_cur_live_eids) > 1:
            _imp_map.clear()
        else:
            for _en_pr in alive_enemies:
                _eid_pr = str(_en_pr.get("entity_id") or _en_pr.get("id") or "")
                if get_enemy_status_amount(_en_pr, "IMPALED") <= 0:
                    _imp_map.pop(_eid_pr, None)
            for _eid_k in list(_imp_map.keys()):
                if _eid_k not in _cur_live_eids:
                    _imp_map.pop(_eid_k, None)
    run_history["_impaled_prev_live_eids"] = _cur_live_eids
    run_history["_harvest_prev_round"] = round_num
    run_history["_harvest_prev_floor"] = _cur_floor
    run_history["_harvest_encounter_sig"] = _enc_sig
    run_history["_harvest_encounter_base_counts"] = _enc_base_counts

    enemy_threats = {}
    has_enrage_enemy = any(enemy_has_status(e, "ENRAGE") for e in alive_enemies)
    is_dps_race = (stype in ["elite", "boss"]) or has_enrage_enemy

    for e in alive_enemies:
        name = e.get("name", "").lower()
        eid = e.get("entity_id", "").lower()

        if any(w in name or w in eid for w in [
            "byrdonis", "seapunk", "rat", "haunted", "slime", "merc",
            "fog", "chosen", "effigy", "gardener", "eel", "colony",
            "jaxfruit", "strangler", "shrinker", "raider", "slug", "inklet", "kin_"
        ]):
            is_dps_race = True

        dmg = 0
        for intent in e.get("intents", []):
            itype = str(intent.get("type", ""))
            label = str(intent.get("label", "")).strip()
            if _is_attack_intent(intent):
                t_dmg, _, _ = _parse_attack_intent_label(label)
                dmg += t_dmg
            elif itype in ["Buff", "Debuff"]:
                if any(w in name or w in eid for w in ["byrdonis", "seapunk"]):
                    is_dps_race = True
        enemy_threats[e.get("entity_id")] = dmg

    player = state.get("player", {})
    hand = player.get("hand", [])
    energy = player.get("energy", 0)
    stars = player.get("stars", 0) or 0
    orbs = player.get("orbs", [])
    orb_empty_slots = int(player.get("orb_empty_slots") or 0)
    hp = player.get("hp", 0)
    max_hp = max(1, player.get("max_hp", 75))
    hp_pct = hp / max_hp
    accel_amt = get_player_status_amount(player, "ACCELERANT")
    has_gambit_player = get_player_status_amount(player, "GAMBIT") > 0
    if has_gambit_player:
        acceptable_chip = 0

    _rem_card_plays, _ = get_remaining_card_play_limit(player, hand=hand, battle=battle)
    fog_enemy = next((e for e in alive_enemies if monster_engine.is_living_fog(e)), None)
    can_kill_fog = False
    if fog_enemy:
        can_kill_fog, _, _, _, _ = solve_lethal_knapsack(
            hand, energy, stars, fog_enemy, orbs=orbs,
            alive_enemy_count=len(alive_enemies), alive_enemies=alive_enemies, player=player,
            max_cards_to_play=_rem_card_plays, battle=battle,
        )
    monster_engine.adjust_fog_and_gas_bombs(alive_enemies, can_kill_fog_this_turn=can_kill_fog)
    for e in alive_enemies:
        eid = e.get("entity_id") or e.get("id")
        if e.get("threat") is not None:
            enemy_threats[eid] = max(enemy_threats.get(eid, 0), int(e.get("threat", 0)))

    def enemy_remaining_hp_before_attack(e):
        e_hp = int(e.get("hp") or 0)
        e_blk = int(e.get("block") or 0)
        is_intan = enemy_has_status(e, "INTANGIBLE")
        rem_slip = max(0, get_enemy_status_amount(e, "SLIPPERY"))
        htk_cap = get_enemy_status_amount(e, "HARD_TO_KILL")
        eot_dmg = compute_passive_eot_damage(e, player, orbs=orbs, alive_enemies=alive_enemies, round_num=round_num)
        unblk_eot = max(0, eot_dmg - e_blk)
        if is_intan and unblk_eot > 0:
            unblk_eot = min(unblk_eot, 1)
        elif htk_cap > 0 and unblk_eot > 0:
            unblk_eot = min(unblk_eot, htk_cap)
        if (not is_intan) and rem_slip > 0 and unblk_eot > 0:
            orb_src_cnt = sum(1 for o in (orbs or ()) if _orb_kind(o) in ("lightning", "glass"))
            unblk_eot, _, rem_slip = _apply_slippery_cap_to_hits(unblk_eot, max(1, orb_src_cnt), 0, rem_slip)
        p_amt = get_enemy_status_amount(e, "POISON")
        if (not is_intan) and rem_slip > 0 and p_amt > 0:
            p_dmg, rem_slip = _compute_poison_with_slippery(p_amt, accel_amt, rem_slip)
        else:
            p_dmg = compute_poison_turn_damage(p_amt, accel_amt, is_intangible=is_intan)
        if htk_cap > 0 and p_dmg > 0:
            p_dmg = min(p_dmg, htk_cap * (1 + max(0, int(accel_amt))))
        return e_hp - unblk_eot - p_dmg

    def enemy_will_die_before_attack(e):
        """True if `e` will die from End-of-Player-Turn Orbs/Powers/Relics or Start-of-Enemy-Turn Poison BEFORE it can attack!"""
        return enemy_remaining_hp_before_attack(e) <= 0

    def enemy_already_doomed_post_attack(e):
        """
        True if `e` will survive to execute its attack this turn, AND then die at the END of its turn to `DOOM` or `DEMISE`!
        Crucial rule: Doom triggers at the END of the enemy's turn, so we MUST STILL DEFEND its attack this turn!
        """
        rem_hp = enemy_remaining_hp_before_attack(e)
        if rem_hp <= 0:
            return False
        doom_amt = get_enemy_status_amount(e, "DOOM")
        demise_amt = get_enemy_status_amount(e, "DEMISE")
        return (rem_hp - demise_amt) <= doom_amt and (doom_amt > 0 or demise_amt > 0)

    # Enemies that will die BEFORE attacking (from EOT Orbs/Bomb/Hailstorm/StoneCalendar or Start-of-Turn Poison) deal 0 attack damage!
    # By contrast, enemies dying to DOOM (`enemy_already_doomed_post_attack`) STILL attack before Doom kills them, so their threat is kept!
    for e in alive_enemies:
        eid = e.get("entity_id") or e.get("id")
        if enemy_will_die_before_attack(e):
            enemy_threats[eid] = 0

    # Include end-of-turn blockable damage from unplayable status/curse cards in hand (Infection=3, Burn=2, Wither=3, Decay=2)
    # Toxic ("take 5 damage at end of turn") is also counted so its self-harm is reflected in unblocked damage!
    hand_status_dmg, eot_unblockable_hp_loss = _compute_hand_and_player_eot_damage(hand, player, alive_enemies=alive_enemies)

    incoming_damage = sum(enemy_threats.values()) + hand_status_dmg
    block = player.get("block", 0)
    pet_hp = sum(p.get("hp", 0) + p.get("block", 0) for p in player.get("pets", []) if p.get("alive"))
    _adv_eff_atks = int(player.get("attacks_played_this_turn") or 0) if isinstance(player, dict) else 0
    eot_auto_block = compute_eot_auto_block(player, orbs=orbs, hand=hand, attacks_played=_adv_eff_atks)
    effective_block = block + pet_hp + eot_auto_block
    unblocked = max(0, incoming_damage - effective_block) + eot_unblockable_hp_loss
    run_history["last_combat_state"] = {
        "player": player,
        "battle": battle,
        "energy": energy,
        "stars": stars,
        "hand": hand,
        "orbs": orbs,
        "unblocked": unblocked,
    }

    log(
        f"Combat: Round {round_num}, HP: {hp}/{max_hp}, Block: {block}"
        f"{f'+Osty:{pet_hp}' if pet_hp else ''}{f'+AutoBlk:{eot_auto_block}' if eot_auto_block else ''}, "
        f"Energy: {energy}, Stars: {stars}, Incoming Dmg: {incoming_damage} (Unblocked: {unblocked}, DPS Race: {is_dps_race})"
    )

    # If all non-minion targets (or all alive enemies) are already guaranteed to die BEFORE attacking (via EOT Orbs/Powers or Start-of-Turn Poison) and unblocked == 0, end turn!
    _hc_non_minions = [e for e in alive_enemies if not _is_minion_enemy_default(e)]
    _hc_passive_group = _hc_non_minions if _hc_non_minions else alive_enemies
    if (
        all(enemy_will_die_before_attack(e) for e in _hc_passive_group)
        and unblocked == 0
        and not any(
            monster_engine.does_enemy_split_on_death(e) or monster_engine.does_enemy_respawn_on_death(e)
            for e in _hc_passive_group
        )
    ):
        log("*** All enemies will die to Passive Orbs / Powers / Poison before attacking! Ending turn ***")
        res = api_post({"action": "end_turn"})
        if _should_sleep:
            _wait_for_live_turn_end(state)
        return

    alive_non_thorns = [e for e in alive_enemies if get_enemy_thorns(e) == 0]
    alive_thorns = [e for e in alive_enemies if get_enemy_thorns(e) > 0]

    has_fogmog_alive = any("fogmog" in e.get("entity_id", "").lower() or "fogmog" in e.get("name", "").lower() for e in alive_enemies)

    def is_enemy_asleep(e):
        return enemy_has_status(e, "SLUMBER") or enemy_has_status(e, "ASLEEP") or enemy_has_status(e, "SLEEP")

    has_awake_enemy = any(not is_enemy_asleep(e) for e in alive_enemies)

    def is_minion_enemy(e):
        return _is_minion_enemy_default(e)

    has_live_non_minion_leader = any(
        not is_minion_enemy(oe)
        and not enemy_will_die_before_attack(oe)
        and not is_enemy_dying_or_untargetable(oe)
        for oe in alive_enemies
    )

    def enemy_priority(e):
        if enemy_will_die_before_attack(e):
            return -1000
        if is_enemy_dying_or_untargetable(e):
            return -1000
        # If enemy is already guaranteed to die to Doom at the END of its turn (`hp <= doom`), do NOT waste attacks on it unless we can kill it pre-attack!
        if enemy_already_doomed_post_attack(e):
            return -600
        # Never wake up a sleeping enemy (e.g. Slumbering Beetle) while other awake enemies (e.g. Bowlbug) are alive!
        if is_enemy_asleep(e) and has_awake_enemy and len(alive_enemies) > 1:
            return -550
        eid = e.get("entity_id", "").lower()
        name = e.get("name", "").lower()
        threat = enemy_threats.get(e.get("entity_id"), 0)
        p = 0
        if ("eye_with_teeth" in eid or "eye with teeth" in name) and has_fogmog_alive:
            return -500
        if "fat_gremlin" in eid or "fat gremlin" in name:
            p += 200  # Steals gold and flees!
        elif "gas_bomb" in eid or "gas bomb" in name:
            p += 180  # Living Fog exploding bomb!
        elif "damp" in name or "damp" in eid:
            p += 150
        elif "sneaky_gremlin" in eid or "sneaky gremlin" in name:
            p += 130
        elif "byrdonis" in name:
            p += 120
        elif "kin_follower" in eid or "follower" in name:
            p += 95   # Eliminate The Kin's front attackers fast!
        elif "calcified" in name:
            p += 90
        elif "jaxfruit" in eid or "jaxfruit" in name or "rat" in name:
            p += 85
        elif "shrinker" in eid or "shrinker" in name or "assassin" in eid or "crossbow" in eid:
            p += 80
        elif "seapunk" in name or "strangler" in eid:
            p += 70
        elif "fogmog" in eid or "fogmog" in name:
            p += 125  # High-priority summoner: focus down main body!
        elif "haunted" in name:
            p += 60
        elif "slime" in name or "slug" in eid or "inklet" in eid:
            p += 45
        p += float(e.get("focus_priority_bonus", 0.0))
        p += monster_engine.get_monster_combat_focus_bonus(e, round_num=round_num, alive_enemies=alive_enemies)
        p += threat * 2
        ef_hp = max(1, enemy_remaining_hp_before_attack(e)) + e.get("block", 0)
        if e.get("hp", 0) < e.get("max_hp", 0):
            p += 45
        p += max(0, 120 - ef_hp) * 2
        if has_live_non_minion_leader and _is_reviving_or_fleeing_minion(e) and not _is_high_value_minion_override(e):
            # Deprioritize fleeing/reviving minions (e.g. Tough Egg, Parafright) behind live leaders.
            p -= 250 if (_is_illusion_reviving_enemy(e) or threat <= 0) else 160
        return p

    if alive_non_thorns:
        attack_target = max(alive_non_thorns, key=enemy_priority)
    else:
        attack_target = min(alive_thorns, key=lambda x: x.get("hp", 999) + x.get("block", 0))

    # Main-Monster Pre-Attack Lethal Lock: if any non-minion main monster can be killed BEFORE attacking, lock onto it so damage is NEVER diverted to minions!
    main_candidates = [
        e for e in alive_non_thorns
        if not is_minion_enemy(e)
        and not enemy_will_die_before_attack(e)
        and not is_enemy_dying_or_untargetable(e)
        and not (is_enemy_asleep(e) and has_awake_enemy and len(alive_enemies) > 1)
    ]
    lethal_main_lock = None
    lethal_spent_e = 0
    lethal_atk_hits = 0
    for me in sorted(main_candidates, key=lambda x: (x.get("max_hp", 0), enemy_priority(x)), reverse=True):
        is_l, l_card, l_dmg, l_se, l_ah = solve_lethal_knapsack(
            hand, energy, stars, me, orbs=orbs, alive_enemy_count=len(alive_enemies),
            alive_enemies=alive_enemies, player=player, round_num=round_num, allow_post_attack_doom=False,
            max_cards_to_play=_rem_card_plays, battle=battle,
        )
        if is_l and l_card:
            # Safety check in multi-enemy fights: if killing `me` still leaves OTHER non-minion enemies dealing lethal or heavy unblocked damage,
            # do not blindly lock if `me` isn't even attacking this turn!
            me_id = me.get("entity_id")
            other_main_dmg = sum(
                enemy_threats.get(oe.get("entity_id"), 0)
                for oe in alive_enemies
                if oe.get("entity_id") != me_id and not is_minion_enemy(oe)
            ) + hand_status_dmg
            other_unblk = max(0, other_main_dmg - effective_block)
            if other_unblk >= hp and (energy - l_se) * 6 < (other_unblk - hp + 1):
                continue
            if enemy_threats.get(me_id, 0) == 0 and other_unblk >= 8 and len(main_candidates) > 1:
                continue
            lethal_main_lock = (me, is_l, l_card, l_dmg, l_se, l_ah)
            break

    _skip_preempt_minion_lock = (
        has_live_non_minion_leader
        and _is_reviving_or_fleeing_minion(attack_target)
        and not _is_high_value_minion_override(attack_target)
    )
    if lethal_main_lock:
        attack_target, is_lethal_primary, lethal_card_primary, lethal_dmg_primary, lethal_spent_e, lethal_atk_hits = lethal_main_lock
    elif _skip_preempt_minion_lock:
        is_lethal_primary, lethal_card_primary, lethal_dmg_primary = False, None, 0
    elif not enemy_will_die_before_attack(attack_target) and not enemy_already_doomed_post_attack(attack_target):
        is_lethal_primary, lethal_card_primary, lethal_dmg_primary, lethal_spent_e, lethal_atk_hits = solve_lethal_knapsack(
            hand, energy, stars, attack_target, orbs=orbs, alive_enemy_count=len(alive_enemies),
            alive_enemies=alive_enemies, player=player, round_num=round_num, allow_post_attack_doom=False,
            max_cards_to_play=_rem_card_plays, battle=battle,
        )
        other_main_dmg = sum(
            enemy_threats.get(oe.get("entity_id"), 0)
            for oe in alive_enemies
            if oe.get("entity_id") != attack_target.get("entity_id") and not is_minion_enemy(oe)
        ) + hand_status_dmg
        other_unblk = max(0, other_main_dmg - effective_block)
        if is_lethal_primary and other_unblk >= hp and (energy - lethal_spent_e) * 6 < (other_unblk - hp + 1):
            is_lethal_primary = False
    else:
        # Even if `attack_target` is already doomed post-attack, check if we can kill it PRE-ATTACK when it is attacking us for unblocked damage!
        if unblocked > 0 and enemy_threats.get(attack_target.get("entity_id"), 0) > 0:
            is_lethal_primary, lethal_card_primary, lethal_dmg_primary, lethal_spent_e, lethal_atk_hits = solve_lethal_knapsack(
                hand, energy, stars, attack_target, orbs=orbs, alive_enemy_count=len(alive_enemies),
                alive_enemies=alive_enemies, player=player, round_num=round_num, allow_post_attack_doom=False,
                max_cards_to_play=_rem_card_plays, battle=battle,
            )
        else:
            is_lethal_primary, lethal_card_primary, lethal_dmg_primary = False, None, 0

    target_id = attack_target.get("entity_id")
    target_thorns = get_enemy_thorns(attack_target)
    can_attack = True
    if target_thorns > 0:
        if not is_lethal_primary:
            # 未达斩杀线时保守：仅在能坦住反伤时才攻击反伤怪
            live_block = player.get("block", 0)
            if (live_block - incoming_damage) >= (target_thorns * 2) and hp >= 35:
                can_attack = True
            else:
                log(f"Holding back attacks against {attack_target.get('name')} due to {target_thorns} Thorns/Spikes (Anti-Self-Harm)")
                can_attack = False
        elif lethal_card_primary:
            # 斩杀反伤怪：先算反伤总量，护甲不够则先起防或本回合苟下回合斩杀，绝不裸砍吃反伤
            ehp = int(attack_target.get("hp", 0)) + int(attack_target.get("block", 0))
            is_atk = lethal_card_primary.get("type") == "Attack"
            if lethal_atk_hits > 0:
                hits_needed = lethal_atk_hits
            elif is_atk:
                hits_needed = max(1, _estimate_card_hit_count(
                    lethal_card_primary, current_energy=energy, orbs=orbs, player=player
                ) * (1 + get_card_replay_count(lethal_card_primary)))
            else:
                hits_needed = 0
            other_incoming = sum(v for k, v in enemy_threats.items() if k != target_id) + hand_status_dmg
            thorns_to_player = target_thorns * hits_needed + other_incoming
            block = player.get("block", 0)

            if block < thorns_to_player:
                # Case 1：有 0 费格挡牌，或 1 费格挡技能牌且砍掉它后还能斩杀 → 先起防再斩杀
                block_cards_in_hand = [
                    c for c in hand
                    if c.get("can_play") and is_block_card(c) and c.get("type") == "Skill"
                    and get_card_energy_cost(c, energy) <= energy
                ]
                best_blk_card = None
                for c in sorted(block_cards_in_hand, key=lambda x: get_card_energy_cost(x, energy)):
                    c_cost = get_card_energy_cost(c, energy)
                    if c_cost == 0:
                        best_blk_card = c
                        break
                    if c_cost == 1 and energy >= 1:
                        hand_without = [x for x in hand if x.get("index") != c.get("index")]
                        is_l2, _, _, _, _ = solve_lethal_knapsack(
                            hand_without, energy - 1, stars, attack_target, orbs=orbs,
                            alive_enemy_count=len(alive_enemies), alive_enemies=alive_enemies,
                            player=player, round_num=round_num, allow_post_attack_doom=False,
                            max_cards_to_play=(None if _rem_card_plays is None else max(0, _rem_card_plays - 1)),
                            battle=battle,
                        )
                        if is_l2:
                            best_blk_card = c
                            break
                if best_blk_card is not None:
                    log(f"*** 反伤怪 {attack_target.get('name')} 需先起防：打 {best_blk_card.get('name')} 起防后再斩杀 ***")
                    if play_card_safely(best_blk_card, target_id):
                        return
                else:
                    # Case 2：起防 + 斩杀费用不够，但现有格挡能全挡本回合伤害 → 本回合全起防，下回合无伤斩杀
                    playable_skill_block = sum(
                        estimate_card_block(c, current_energy=energy, player=player)
                        for c in hand
                        if c.get("can_play") and is_block_card(c) and c.get("type") == "Skill"
                        and get_card_energy_cost(c, energy) <= energy
                    )
                    if block + playable_skill_block + pet_hp + eot_auto_block >= incoming_damage:
                        is_lethal_primary = False
                        can_attack = False
                        log(
                            f"*** 无法无伤斩杀反伤怪 {attack_target.get('name')}（需抵挡 {thorns_to_player} 伤，现护甲 {block}），"
                            f"本回合全起防，下回合再斩杀 ***"
                        )
                    else:
                        log(f"*** 护甲不足挡反伤且无格挡牌可打，暂不攻击反伤怪 {attack_target.get('name')} ***")
                        can_attack = False

    potions = player.get("potions", [])
    state_bucket = compute_combat_state_bucket(player, alive_enemies)
    pot_outcome = _decide_combat_potions(
        state=state,
        player=player,
        alive_enemies=alive_enemies,
        attack_target=attack_target,
        target_id=target_id,
        hand=hand,
        energy=energy,
        stars=stars,
        unblocked=unblocked,
        effective_block=effective_block,
        hand_status_dmg=hand_status_dmg,
        round_num=round_num,
        is_dps_race=is_dps_race,
        has_enrage_enemy=has_enrage_enemy,
        has_fogmog_alive=has_fogmog_alive,
        can_attack=can_attack,
        is_lethal_primary=is_lethal_primary,
        yield_for_agent=yield_for_agent,
        allow_proactive_potions=allow_proactive_potions,
        session_cache=session_cache,
        api_post_fn=api_post,
        enemy_priority_fn=enemy_priority,
        is_minion_fn=is_minion_enemy,
        enemy_threats=enemy_threats,
        enemy_will_die_before_attack_fn=enemy_will_die_before_attack,
        potions=potions,
        state_bucket=state_bucket,
        orbs=orbs,
        orb_empty_slots=orb_empty_slots,
        acceptable_chip=2,
        _should_sleep=_should_sleep,
        enemy_already_doomed_post_attack_fn=enemy_already_doomed_post_attack,
        beam_details=beam_details,
    )
    if pot_outcome is not None:
        if isinstance(pot_outcome, dict):
            return pot_outcome
        return

    # Mandatory Play-First Curse (Enthralled: "must be played before other cards")
    for card in hand:
        if card.get("can_play") and "ENTHRALLED" in card.get("id", "").upper():
            if play_card_safely(card, target_id):
                return

    # =========================================================================
    # PRIMARY LETHAL LOCK PREEMPTION (主目标已达斩杀线时置顶执行，严禁被 Stage 1 过牌/能力牌抢费或分流给爪牙)
    # =========================================================================
    _harvest_guard = _check_harvest_lock_context(hand, player, alive_enemies, is_minion_fn=is_minion_enemy)
    _playable_blk_cap = _estimate_hand_playable_block_cap(hand, energy, player=player, alive_enemies=alive_enemies)
    _can_stall_zero = (effective_block + _playable_blk_cap) >= (sum(enemy_threats.values()) + hand_status_dmg)
    _skip_non_harvest_preempt = bool(
        _harvest_guard.get("active")
        and _harvest_guard.get("has_harvest_card")
        and _can_stall_zero
        and lethal_card_primary is not None
        and _norm_card_id(lethal_card_primary.get("id")) not in _HARVEST_CARD_IDS
    )
    _harvest_suppressed_kill = bool(can_attack and is_lethal_primary and _skip_non_harvest_preempt)
    _defer_primary_knap = bool(
        can_attack
        and is_lethal_primary
        and lethal_card_primary
        and not _skip_non_harvest_preempt
        and _should_defer_partial_knapsack_to_beam(
            target_enemy=attack_target,
            lethal_card=lethal_card_primary,
            hand=hand,
            energy=energy,
            effective_block=effective_block,
            hand_status_dmg=hand_status_dmg,
            alive_enemies=alive_enemies,
            enemy_threats=enemy_threats,
            is_minion_fn=is_minion_enemy,
            enemy_will_die_before_attack_fn=enemy_will_die_before_attack,
        )
    )
    if (
        not _defer_primary_knap
        and can_attack
        and is_lethal_primary
        and lethal_card_primary
        and not _skip_non_harvest_preempt
        and os.environ.get("STS2_P0_MECHANICS_V1", "1") != "0"
    ):
        _act_k_meta = int(state.get("act") or (state.get("run") or {}).get("act") or run_history.get("act") or 0)
        _is_fb_k = (_act_k_meta >= 3 and stype == "boss")
        _open_pot_k = (not player_has_relic(player, "SOZU")) and (len(potions) < int(player.get("max_potion_slots") or 3))
        _lc_cost_k = get_card_energy_cost(lethal_card_primary, energy)
        for _mc in hand:
            if not _mc.get("can_play") or _mc.get("index") == lethal_card_primary.get("index"):
                continue
            _mc_id = _norm_card_id(_mc.get("id"))
            _mc_cost = get_card_energy_cost(_mc, energy)
            _is_meta_c = (
                (_mc_id == "ALCHEMIZE" and _open_pot_k)
                or (_mc_id == "NOT_YET" and hp < max_hp)
                or (
                    not _is_fb_k
                    and (
                        _mc_id in ("GENETIC_ALGORITHM", "ROYALTIES", "FORBIDDEN_GRIMOIRE", "THE_SCYTHE")
                        or _card_has_goopy_enchant(_mc)
                    )
                )
            )
            if _is_meta_c and (_mc_cost + _lc_cost_k <= energy or (_mc_id == "THE_SCYTHE" and _mc_cost <= energy)):
                _defer_primary_knap = True
                break
    if can_attack and is_lethal_primary and lethal_card_primary and not _skip_non_harvest_preempt and not _defer_primary_knap:
        if len(alive_enemies) == 1 and player_has_relic(player, "DELICATE_FROND"):
            _fl_num = int(state.get("floor") or (state.get("run") or {}).get("floor") or run_history.get("floor", 1) or 1)
            _act_num_l = int(state.get("act") or (state.get("run") or {}).get("act") or run_history.get("act") or 0)
            if not ((_act_num_l >= 3 or _fl_num >= 45) and stype == "boss"):
                _missing_hp_l = max(0, max_hp - hp)
                for _lp in potions:
                    if not isinstance(_lp, dict) or not _lp.get("can_use_in_combat"):
                        continue
                    _lpid = str(_lp.get("potion_id") or _lp.get("id") or "").upper()
                    _lpname = str(_lp.get("potion_name") or _lp.get("name") or "").lower()
                    if ("BLOOD_POTION" in _lpid or "blood" in _lpname) and _missing_hp_l >= max(10, int(max_hp * 0.16)):
                        _lres = api_post({"action": "use_potion", "slot": _lp.get("slot", 0)})
                        if str((_lres or {}).get("status") or "").lower() == "ok":
                            log(f"[Delicate Frond] Used '{_lp.get('name')}' before lethal blow to gain value & free slot -> ok")
                            if _should_sleep:
                                time.sleep(0.4)
                            return
    if can_attack and is_lethal_primary and lethal_card_primary and not _skip_non_harvest_preempt and not _defer_primary_knap:
        target_ehp = attack_target.get("hp", 0) + attack_target.get("block", 0)
        _passive_note = " incl. passive/poison" if int(lethal_dmg_primary or 0) < int(target_ehp or 0) else ""
        log(f"*** KNAPSACK LETHAL on {attack_target.get('name')} (EHP {target_ehp} <= Constrained Dmg {lethal_dmg_primary}{_passive_note}, Energy {energy}) ***")
        if play_card_safely(lethal_card_primary, target_id):
            return

    if _handle_combat_stage1_accelerators(
        hand=hand,
        player=player,
        battle=battle,
        rem_card_plays=_rem_card_plays,
        energy=energy,
        stars=stars,
        effective_block=effective_block,
        orbs=orbs,
        orb_empty_slots=orb_empty_slots,
        has_enrage_enemy=has_enrage_enemy,
        alive_enemies=alive_enemies,
        attack_target=attack_target,
        target_id=target_id,
        target_thorns=target_thorns,
        hp=hp,
        has_awake_enemy=has_awake_enemy,
        harvest_guard=_harvest_guard,
        can_stall_zero=_can_stall_zero,
        play_card_safely_fn=play_card_safely,
        api_post_fn=api_post,
        log_fn=log,
        should_sleep=_should_sleep,
        enemy_will_die_before_attack_fn=enemy_will_die_before_attack,
    ):
        return
    _s2_taken, _s2_h_supp, is_lethal_primary, lethal_card_primary, lethal_dmg_primary = _handle_combat_stage2_knapsack(
        can_attack=can_attack,
        is_lethal_primary=is_lethal_primary,
        unblocked=unblocked,
        attack_target=attack_target,
        lethal_card_primary=lethal_card_primary,
        lethal_dmg_primary=lethal_dmg_primary,
        hand=hand,
        energy=energy,
        stars=stars,
        orbs=orbs,
        alive_enemies=alive_enemies,
        player=player,
        round_num=round_num,
        skip_non_harvest_preempt=_skip_non_harvest_preempt,
        target_id=target_id,
        play_card_safely_fn=play_card_safely,
        alive_non_thorns=alive_non_thorns,
        has_awake_enemy=has_awake_enemy,
        has_fogmog_alive=has_fogmog_alive,
        enemy_threats=enemy_threats,
        harvest_guard=_harvest_guard,
        can_stall_zero=_can_stall_zero,
        log_fn=log,
        enemy_will_die_before_attack_fn=enemy_will_die_before_attack,
        enemy_already_doomed_post_attack_fn=enemy_already_doomed_post_attack,
        max_cards_to_play=_rem_card_plays,
        battle=battle,
        effective_block=effective_block,
        hand_status_dmg=hand_status_dmg,
    )
    if _s2_h_supp:
        _harvest_suppressed_kill = True
    if _s2_taken:
        return
    # STAGE 3 & 4 PRE-GUARDS + TURN-LEVEL BEAM SEARCH (单回合状态树束搜索推演)
    # =========================================================================
    if hp_pct <= 0.28 or hp <= 14 or unblocked >= hp:
        acceptable_chip = 0
    elif is_dps_race and hp_pct >= 0.50:
        acceptable_chip = int(get_macro_param("acceptable_chip_dps_race", 4))
    else:
        acceptable_chip = int(get_macro_param("acceptable_chip_normal", 2))
    if get_player_status_amount(player, "GAMBIT") > 0:
        acceptable_chip = 0

    if len(hand) >= 8 and not enemy_will_die_before_attack(attack_target) and any(c.get("can_play") and c.get("id", "").upper() in ["BLADE_DANCE", "CLOAK_AND_DAGGER", "HIDDEN_DAGGERS", "WHITE_NOISE", "INFERNAL_BLADE"] for c in hand):
        for card in hand:
            if not card.get("can_play"):
                continue
            cid = card.get("id", "").upper()
            if card.get("type") == "Attack" and get_card_energy_cost(card, energy) == 0 and cid in ["SHIV", "BACKSTAB", "NEUTRALIZE"]:
                if target_thorns > 0 and (player.get("block", 0) < target_thorns and hp <= target_thorns):
                    continue
                if ((monster_engine.is_slumbering_beetle(attack_target) and monster_engine.get_beetle_slumber(attack_target) > 0) or is_enemy_asleep(attack_target)) and has_awake_enemy:
                    continue
                if _harvest_guard.get("active") and _harvest_guard.get("has_harvest_card") and _can_stall_zero:
                    continue
                if play_card_safely(card, target_id):
                    return

    _begone_skip = _should_skip_begone(hand)

    _bs_det = beam_details if isinstance(beam_details, dict) else {}
    bs_card, bs_target, bs_score, bs_trace, bs_unblk = beam_search_best_turn_action(
        hand=hand,
        energy=energy,
        stars=stars,
        player=player,
        alive_enemies=alive_enemies,
        enemy_threats=enemy_threats,
        enemy_priority_fn=enemy_priority,
        is_minion_fn=is_minion_enemy,
        effective_block=effective_block,
        hand_status_dmg=hand_status_dmg,
        orbs=orbs,
        orb_empty_slots=orb_empty_slots,
        round_num=round_num,
        is_dps_race=is_dps_race,
        has_enrage=has_enrage_enemy,
        acceptable_chip=acceptable_chip,
        begone_skip=_begone_skip,
        has_fogmog_alive=has_fogmog_alive,
        session_cache=session_cache,
        state_bucket=state_bucket,
        max_cards_to_play=_rem_card_plays,
        combat_state=state,
        _out_details=_bs_det,
    )
    if (
        (_harvest_suppressed_kill or (_harvest_guard.get("active") and _harvest_guard.get("has_harvest_card") and bs_card is None))
        and run_history.get("_harvest_last_stall_round", 0) != round_num
    ):
        run_history["harvest_stall_turns"] = int(run_history.get("harvest_stall_turns", 0) or 0) + 1
        run_history["_harvest_last_stall_round"] = round_num

    if bs_card is not None:
        _cdiag = _bs_det.get("crn_reranker_diag")
        if isinstance(_cdiag, dict) and _cdiag.get("flipped"):
            _beam0_card_ids = _cdiag.get("beam0_card_ids") or []
            _chosen_card_ids = _cdiag.get("chosen_card_ids") or []
            _beam0_cards = " -> ".join(str(cid) for cid in _beam0_card_ids) or "?"
            _chosen_cards = " -> ".join(str(cid) for cid in _chosen_card_ids) or "?"
            log(
                f"[CRN Reranker] Overrode Beam #0 [{_beam0_cards}] "
                f"(unblk={_cdiag.get('beam0_unblk', '?')}) -> "
                f"cand[{_cdiag.get('chosen_idx')}] [{_chosen_cards}] "
                f"(pred={float(_cdiag.get('pred') or 0.0):+.3f}, "
                f"unblk={_cdiag.get('chosen_unblk', bs_unblk)})"
            )
        log(f"[Beam Search] Plan (score={bs_score}, est_unblocked={bs_unblk}): {' -> '.join(bs_trace)}")
        if play_card_safely(bs_card, bs_target if bs_target is not None else target_id):
            return
    elif get_macro_param("beam_search_enabled", True) and any(c.get("can_play") for c in hand):
        _cdiag_et = _bs_det.get("crn_reranker_diag")
        if isinstance(_cdiag_et, dict) and _cdiag_et.get("flipped") and _cdiag_et.get("chose_end_turn"):
            _beam0_cards = " -> ".join(str(cid) for cid in (_cdiag_et.get("beam0_card_ids") or [])) or "?"
            log(
                f"[CRN Reranker] Overrode Beam #0 [{_beam0_cards}] "
                f"(unblk={_cdiag_et.get('beam0_unblk', '?')}) -> "
                f"[END_TURN] (pred={float(_cdiag_et.get('pred') or 0.0):+.3f}, "
                f"unblk={_cdiag_et.get('chosen_unblk', bs_unblk)})"
            )
        log("[Beam Search] Intentional hold (respecting non-play optimum). Ending turn.")
        res = api_post({"action": "end_turn"})
        log(f"Ending turn -> {res.get('status')}")
        if _should_sleep:
            _wait_for_live_turn_end(state)
        return

    if _handle_combat_stage3_fallback(
        alive_enemies=alive_enemies,
        incoming_damage=incoming_damage,
        hand=hand,
        has_enrage_enemy=has_enrage_enemy,
        can_attack=can_attack,
        enemy_threats=enemy_threats,
        target_id=target_id,
        play_card_safely_fn=play_card_safely,
        energy=energy,
        unblocked=unblocked,
        hp=hp,
        is_dps_race=is_dps_race,
        player=player,
        target_thorns=target_thorns,
        attack_target=attack_target,
        has_awake_enemy=has_awake_enemy,
        harvest_guard=_harvest_guard,
        can_stall_zero=_can_stall_zero,
        orbs=orbs,
        enemy_will_die_before_attack_fn=enemy_will_die_before_attack,
    ):
        return
    _handle_combat_stage4_fallback(
        unblocked=unblocked,
        acceptable_chip=acceptable_chip,
        hand=hand,
        energy=energy,
        player=player,
        alive_enemies=alive_enemies,
        is_dps_race=is_dps_race,
        hp=hp,
        target_id=target_id,
        play_card_safely_fn=play_card_safely,
        can_attack=can_attack,
        attack_target=attack_target,
        has_enrage_enemy=has_enrage_enemy,
        orbs=orbs,
        orb_empty_slots=orb_empty_slots,
        effective_block=effective_block,
        incoming_damage=incoming_damage,
        api_post_fn=api_post,
        log_fn=log,
        should_sleep=_should_sleep,
        enemy_will_die_before_attack_fn=enemy_will_die_before_attack,
        enemy_already_doomed_post_attack_fn=enemy_already_doomed_post_attack,
    )
def build_combat_advisor(
    state: Dict[str, Any],
    session_cache: Optional[SessionCache] = None,
) -> Dict[str, Any]:
    """
    Mathematical Advisor for COMBAT_TURN_PLAN:
    Computes guaranteed lethal sequences, Beam Search recommended sequences,
    incoming/block/chip budgets, and structured risk warnings without mutating `state`.
    """
    battle = state.get("battle") or {}
    enemies = battle.get("enemies") or []
    alive_enemies = [
        dict(e) for e in enemies
        if int(e.get("hp") or 0) > 0 and not e.get("is_dead")
    ]
    player = state.get("player") or {}
    hand = list(player.get("hand") or battle.get("hand") or [])
    energy = int(player.get("energy") or 0)
    stars = int(player.get("stars") or 0)
    orbs = list(player.get("orbs") or [])
    orb_empty_slots = int(player.get("orb_empty_slots") or 0)
    hp = int(player.get("hp") or 0)
    max_hp = max(1, int(player.get("max_hp") or 75))
    hp_pct = hp / max_hp
    stype = str(state.get("state_type") or "monster").lower()
    round_num = int(battle.get("round") or 1)
    accel_amt = get_player_status_amount(player, "ACCELERANT")
    has_gambit_player = get_player_status_amount(player, "GAMBIT") > 0
    max_cards_to_play, card_limit_reasons = get_remaining_card_play_limit(player, hand=hand, battle=battle)

    enemy_threats: Dict[Any, int] = {}
    has_enrage_enemy = any(enemy_has_status(e, "ENRAGE") for e in alive_enemies)
    is_dps_race = (stype in ["elite", "boss"]) or has_enrage_enemy
    for e in alive_enemies:
        ename_l = str(e.get("name") or "").lower()
        eid_l = str(e.get("entity_id") or e.get("id") or "").lower()
        if any(w in ename_l or w in eid_l for w in [
            "byrdonis", "seapunk", "rat", "haunted", "slime", "merc",
            "fog", "chosen", "effigy", "gardener", "eel", "colony",
            "jaxfruit", "strangler", "shrinker", "raider", "slug", "inklet", "kin_",
        ]):
            is_dps_race = True
        dmg = 0
        for intent in (e.get("intents") or []):
            itype = str(intent.get("type", ""))
            label = str(intent.get("label", "")).strip()
            if _is_attack_intent(intent):
                t_dmg, _, _ = _parse_attack_intent_label(label)
                dmg += t_dmg
            elif itype in ["Buff", "Debuff"]:
                if any(w in ename_l or w in eid_l for w in ["byrdonis", "seapunk"]):
                    is_dps_race = True
        enemy_threats[e.get("entity_id") or e.get("id")] = dmg

    fog_enemy = next((e for e in alive_enemies if monster_engine.is_living_fog(e)), None)
    can_kill_fog = False
    if fog_enemy:
        can_kill_fog, _, _, _, _ = solve_lethal_knapsack(
            hand, energy, stars, fog_enemy, orbs=orbs,
            alive_enemy_count=len(alive_enemies), alive_enemies=alive_enemies, player=player,
            max_cards_to_play=max_cards_to_play,
        )
    monster_engine.adjust_fog_and_gas_bombs(alive_enemies, can_kill_fog_this_turn=can_kill_fog)
    for e in alive_enemies:
        eid = e.get("entity_id") or e.get("id")
        if e.get("threat") is not None:
            enemy_threats[eid] = max(enemy_threats.get(eid, 0), int(e.get("threat", 0)))

    def _rem_hp_before_atk(e):
        e_hp = int(e.get("hp") or 0)
        e_blk = int(e.get("block") or 0)
        is_intan = enemy_has_status(e, "INTANGIBLE")
        rem_slip = max(0, get_enemy_status_amount(e, "SLIPPERY"))
        htk_cap = get_enemy_status_amount(e, "HARD_TO_KILL")
        eot_dmg = compute_passive_eot_damage(e, player, orbs=orbs, alive_enemies=alive_enemies, round_num=round_num)
        unblk_eot = max(0, eot_dmg - e_blk)
        if is_intan and unblk_eot > 0:
            unblk_eot = min(unblk_eot, 1)
        elif htk_cap > 0 and unblk_eot > 0:
            unblk_eot = min(unblk_eot, htk_cap)
        if (not is_intan) and rem_slip > 0 and unblk_eot > 0:
            orb_src_cnt = sum(1 for o in (orbs or ()) if _orb_kind(o) in ("lightning", "glass"))
            unblk_eot, _, rem_slip = _apply_slippery_cap_to_hits(unblk_eot, max(1, orb_src_cnt), 0, rem_slip)
        p_amt = get_enemy_status_amount(e, "POISON")
        if (not is_intan) and rem_slip > 0 and p_amt > 0:
            p_dmg, rem_slip = _compute_poison_with_slippery(p_amt, accel_amt, rem_slip)
        else:
            p_dmg = compute_poison_turn_damage(p_amt, accel_amt, is_intangible=is_intan)
        if htk_cap > 0 and p_dmg > 0:
            p_dmg = min(p_dmg, htk_cap * (1 + max(0, int(accel_amt))))
        return e_hp - unblk_eot - p_dmg

    def _dies_before_atk(e):
        return _rem_hp_before_atk(e) <= 0

    def _doomed_post_atk(e):
        rem_hp = _rem_hp_before_atk(e)
        if rem_hp <= 0:
            return False
        doom_amt = get_enemy_status_amount(e, "DOOM")
        demise_amt = get_enemy_status_amount(e, "DEMISE")
        return (rem_hp - demise_amt) <= doom_amt and (doom_amt > 0 or demise_amt > 0)

    for e in alive_enemies:
        eid = e.get("entity_id") or e.get("id")
        if _dies_before_atk(e):
            enemy_threats[eid] = 0

    hand_status_dmg, eot_unblockable_hp_loss = _compute_hand_and_player_eot_damage(hand, player, alive_enemies=alive_enemies)

    incoming_damage = sum(enemy_threats.values()) + hand_status_dmg
    block = int(player.get("block") or 0)
    pet_hp = sum(int(p.get("hp") or 0) + int(p.get("block") or 0) for p in (player.get("pets") or []) if p.get("alive"))
    if pet_hp == 0 and "osty" in str(player.get("character", "")).lower():
        pet_hp = int(player.get("osty_hp") or 0)
    _adv_eff_atks = int(player.get("attacks_played_this_turn") or 0) if isinstance(player, dict) else 0
    eot_auto_block = compute_eot_auto_block(player, orbs=orbs, hand=hand, attacks_played=_adv_eff_atks)
    effective_block = block + pet_hp + eot_auto_block
    unblocked = max(0, incoming_damage - effective_block) + eot_unblockable_hp_loss
    if hp_pct <= 0.28 or hp <= 14 or unblocked >= hp:
        acceptable_chip = 0
    elif is_dps_race and hp_pct >= 0.50:
        acceptable_chip = int(get_macro_param("acceptable_chip_dps_race", 4))
    else:
        acceptable_chip = int(get_macro_param("acceptable_chip_normal", 2))
    if has_gambit_player:
        acceptable_chip = 0
    if any(is_enemy_dying_or_untargetable(e) for e in alive_enemies) and unblocked > 0:
        acceptable_chip = 0
    if any(get_enemy_status_amount(e, "PAPER_CUTS") > 0 and enemy_threats.get(e.get("entity_id") or e.get("id"), 0) > 0 for e in alive_enemies):
        acceptable_chip = 0

    has_fogmog_alive = any(
        "fogmog" in str(e.get("entity_id") or "").lower() or "fogmog" in str(e.get("name") or "").lower()
        for e in alive_enemies
    )

    def _is_enemy_asleep(e):
        return enemy_has_status(e, "SLUMBER") or enemy_has_status(e, "ASLEEP") or enemy_has_status(e, "SLEEP")

    has_awake_enemy = any(not _is_enemy_asleep(e) for e in alive_enemies)

    def _advisor_is_minion(e):
        return _is_minion_enemy_default(e)

    _adv_has_live_leader = any(
        not _advisor_is_minion(oe)
        and not _dies_before_atk(oe)
        and not is_enemy_dying_or_untargetable(oe)
        for oe in alive_enemies
    )

    def _advisor_enemy_priority(e):
        if _dies_before_atk(e):
            return -1000
        if is_enemy_dying_or_untargetable(e):
            return -1000
        if _doomed_post_atk(e):
            return -600
        if _is_enemy_asleep(e) and has_awake_enemy and len(alive_enemies) > 1:
            return -550
        eid_l = str(e.get("entity_id") or "").lower()
        name_l = str(e.get("name") or "").lower()
        threat = enemy_threats.get(e.get("entity_id") or e.get("id"), 0)
        p = 0
        if ("eye_with_teeth" in eid_l or "eye with teeth" in name_l) and has_fogmog_alive:
            return -500
        if "fat_gremlin" in eid_l or "fat gremlin" in name_l:
            p += 200
        elif "gas_bomb" in eid_l or "gas bomb" in name_l:
            p += 180
        elif "damp" in name_l or "damp" in eid_l:
            p += 150
        elif "sneaky_gremlin" in eid_l or "sneaky gremlin" in name_l:
            p += 130
        elif "byrdonis" in name_l:
            p += 120
        elif "kin_follower" in eid_l or "follower" in name_l:
            p += 95
        elif "calcified" in name_l:
            p += 90
        elif "jaxfruit" in eid_l or "jaxfruit" in name_l or "rat" in name_l:
            p += 85
        elif "shrinker" in eid_l or "shrinker" in name_l or "assassin" in eid_l or "crossbow" in eid_l:
            p += 80
        elif "seapunk" in name_l or "strangler" in eid_l:
            p += 70
        elif "fogmog" in eid_l or "fogmog" in name_l:
            p += 125
        elif "haunted" in name_l:
            p += 60
        elif "slime" in name_l or "slug" in eid_l or "inklet" in eid_l:
            p += 45
        p += float(e.get("focus_priority_bonus", 0.0))
        p += monster_engine.get_monster_combat_focus_bonus(e, round_num=round_num, alive_enemies=alive_enemies)
        p += threat * 2
        if not _advisor_is_minion(e) and any("debuff" in str(it.get("type") or "").lower() for it in (e.get("intents") or [])):
            p += 15
        ef_hp = max(1, _rem_hp_before_atk(e)) + int(e.get("block") or 0)
        if int(e.get("hp") or 0) < int(e.get("max_hp") or 0):
            p += 45
        p += max(0, 120 - ef_hp) * 2
        if _adv_has_live_leader and _is_reviving_or_fleeing_minion(e) and not _is_high_value_minion_override(e):
            p -= 250 if (_is_illusion_reviving_enemy(e) or threat <= 0) else 160
        return p

    _begone_skip = _should_skip_begone(hand)

    end_turn_step = {"action": "end_turn", "force": False, "label": "End Turn"}
    harvest_ctx = _check_harvest_lock_context(hand, player, alive_enemies, is_minion_fn=_advisor_is_minion)
    state_bucket = compute_combat_state_bucket(player, alive_enemies)
    bs_details: Dict[str, Any] = {}

    _adv_non_minions = [e for e in alive_enemies if not _advisor_is_minion(e)]
    _adv_passive_group = _adv_non_minions if _adv_non_minions else alive_enemies
    passive_all_dead = bool(_adv_passive_group) and all(_dies_before_atk(e) for e in _adv_passive_group) and unblocked == 0
    has_split_enemy = any(
        monster_engine.does_enemy_split_on_death(e)
        or monster_engine.does_enemy_respawn_on_death(e)
        for e in _adv_passive_group
    )
    if not alive_enemies:
        has_guaranteed_lethal = False
        lethal_sequence = []
        recommended_sequence = [dict(end_turn_step)]
        est_unblocked = int(unblocked)
    elif passive_all_dead and not has_split_enemy and not (harvest_ctx.get("active") and (harvest_ctx.get("has_harvest_card") or harvest_ctx.get("goopy_in_hand"))):
        has_guaranteed_lethal = True
        lethal_sequence: List[Dict[str, Any]] = [dict(end_turn_step)]
        recommended_sequence: List[Dict[str, Any]] = [dict(end_turn_step)]
        est_unblocked = 0
    else:
        beam_search_best_turn_action(
            hand=hand,
            energy=energy,
            stars=stars,
            player=player,
            alive_enemies=alive_enemies,
            enemy_threats=dict(enemy_threats),
            enemy_priority_fn=_advisor_enemy_priority,
            is_minion_fn=_advisor_is_minion,
            effective_block=effective_block,
            hand_status_dmg=hand_status_dmg,
            orbs=orbs,
            orb_empty_slots=orb_empty_slots,
            round_num=round_num,
            is_dps_race=is_dps_race,
            has_enrage=has_enrage_enemy,
            acceptable_chip=acceptable_chip,
            begone_skip=_begone_skip,
            has_fogmog_alive=has_fogmog_alive,
            session_cache=session_cache,
            state_bucket=state_bucket,
            _out_details=bs_details,
            max_cards_to_play=max_cards_to_play,
            combat_state=state,
        )
        has_guaranteed_lethal = bool(bs_details.get("has_guaranteed_lethal", False))
        if not has_guaranteed_lethal and not (harvest_ctx.get("active") and harvest_ctx.get("has_harvest_card")):
            _rm_lethal_step = _check_random_multihit_guaranteed_lethal(
                hand=hand,
                energy=energy,
                stars=stars,
                alive_enemies=alive_enemies,
                player=player,
                orbs=orbs,
                round_num=round_num,
                max_cards_to_play=max_cards_to_play,
            )
            if _rm_lethal_step is not None:
                has_guaranteed_lethal = True
                bs_details["has_guaranteed_lethal"] = True
                bs_details["lethal_plan_steps"] = [_rm_lethal_step]
        if has_guaranteed_lethal:
            lethal_steps = list(bs_details.get("lethal_plan_steps") or [])
            lethal_sequence = lethal_steps + [dict(end_turn_step)]
            recommended_sequence = list(lethal_steps) + [dict(end_turn_step)]
            est_unblocked = 0
        else:
            lethal_sequence = []
            rec_steps = list(bs_details.get("best_plan_steps") or [])
            recommended_sequence = rec_steps + [dict(end_turn_step)]
            if "best_unblocked" in bs_details and (rec_steps or any(c.get("can_play") for c in hand)):
                est_unblocked = int(bs_details.get("best_unblocked", unblocked))
            else:
                est_unblocked = int(unblocked)

    warnings: List[str] = []
    if not alive_enemies and (battle.get("has_pending_revive") or battle.get("reviving_enemies")):
        rev_names = ", ".join(
            str(r.get("name") or r.get("id") or "Enemy")
            for r in (battle.get("reviving_enemies") or [])
            if isinstance(r, dict)
        ) or "Enemy"
        warnings.append(
            f"Pending enemy revive ({rev_names}): no targetable enemies on board; play remaining self-buffs/block or end_turn to advance phase"
        )
    for e in alive_enemies:
        ename = str(e.get("name") or e.get("entity_id") or "Enemy")
        th = get_enemy_thorns(e)
        if th > 0:
            warnings.append(f"Thorns: {ename} has {th} Thorns/Spikes (takes {th} damage per attack hit)")
        slumber_amt = monster_engine.get_beetle_slumber(e)
        asleep_amt = monster_engine.get_enemy_asleep_amount(e)
        sleep_amt = max(slumber_amt, asleep_amt)
        if sleep_amt > 0:
            label_kw = "Asleep" if (asleep_amt > 0 and slumber_amt == 0) else "Slumber"
            warnings.append(f"Slumber: {ename} is asleep ({label_kw}={sleep_amt}); avoid waking early")
        eid_u = str(e.get("entity_id") or e.get("id") or "").upper()
        ename_u = ename.upper()
        if monster_engine.does_enemy_split_on_death(e):
            warnings.append(f"Split on death: {ename} splits at 0 HP; reserve follow-up AOE/energy")
        stock_amt = monster_engine.get_enemy_stock_amount(e)
        infested_amt = get_enemy_status_amount(e, "INFESTED")
        if stock_amt > 0:
            warnings.append(
                f"Respawn on death: {ename} has Stock={stock_amt} (summons replacement on kill); combat will not end"
            )
        elif infested_amt > 0:
            warnings.append(
                f"Infested on death: killing {ename} summons {infested_amt} enemies (Infested={infested_amt}); combat will not end"
            )
        elif "DECIMILLIPEDE" in eid_u or "DECIMILLIPEDE" in ename_u or enemy_has_status(e, "REATTACH") or enemy_has_status(e, "LIFE_LINK"):
            warnings.append(f"Multi-segment/Symbiote: {ename} reattaches/links segments; coordinate kills")
        if is_enemy_dying_or_untargetable(e):
            warnings.append(
                f"DeathBlow/Dying: {ename} is in locked death-blow phase (HP={e.get('hp')}); prioritize Block/Weak survival instead of attacking"
            )
        hive_amt = get_enemy_status_amount(e, "PERSONAL_HIVE")
        if hive_amt > 0:
            warnings.append(
                f"Personal Hive: attacks hitting {ename} add {hive_amt} Dazed into Draw Pile"
            )
        vital_warn = get_enemy_status_amount(e, "VITAL_SPARK")
        if vital_warn > 0:
            warnings.append(
                f"Vital Spark: {ename} makes all Skills apply {vital_warn} Tainted (+{vital_warn} dmg per incoming Attack hit this turn)"
            )
        sandpit_warn = get_enemy_status_amount(e, "SANDPIT")
        if sandpit_warn == 1:
            if has_guaranteed_lethal or _dies_before_atk(e):
                warnings.append(
                    f"Sandpit=1 (resolved): {ename} dies to Poison/pre-attack damage before eating you"
                )
            else:
                warnings.append(
                    f"Sandpit=1 CRITICAL: {ename} will eat & kill you this turn unless killed before acting or extended via Frantic Escape"
                )
        plow_warn = get_enemy_status_amount(e, "PLOW")
        if plow_warn > 0 and int(e.get("hp") or 0) > plow_warn and (int(e.get("hp") or 0) - plow_warn) <= 45:
            warnings.append(
                f"Plow threshold: {ename} stuns (0 dmg) & wipes all Strength at <= {plow_warn} HP ({int(e.get('hp') or 0) - plow_warn} dmg needed)"
            )
        intan_warn = get_enemy_status_amount(e, "INTANGIBLE")
        if intan_warn > 0:
            warnings.append(
                f"Intangible: {ename} has Intangible={intan_warn} (all damage and Poison ticks capped to 1)"
            )
        pc_warn = get_enemy_status_amount(e, "PAPER_CUTS")
        if pc_warn > 0:
            warnings.append(
                f"Paper Cuts: {ename} reduces Max HP by {pc_warn} on unblocked attack damage; prioritize full block"
            )
        wp_warn = get_enemy_status_amount(e, "WITHERING_PRESENCE")
        if 0 < wp_warn <= 2:
            warnings.append(
                f"Withering Presence: {ename} will add Wither to Hand in {wp_warn} card(s)"
            )
        if "KNOWLEDGE" in eid_u or "KNOWLEDGE" in ename_u:
            warnings.append(
                "Knowledge Demon cycle: Curse of Knowledge (3x) -> Slap (17/18) -> 8x3(9x3) -> Ponder (11/13 + Heal 30 + Str +2/+3); prioritize Weak/Str-down and burst before Ponder heals"
            )

    tender_warn_amt = get_player_status_amount(player, "TENDER")
    if tender_warn_amt > 0:
        warnings.append(
            f"Tender: each card played reduces Strength & Dexterity by 1 (currently -{tender_warn_amt} this turn); play Attacks/Block before Poison/Skills"
        )

    hazard_cards = []
    for c in hand:
        cid = _norm_card_id(c.get("id"))
        ctype_w = str(c.get("type") or "").strip().lower()
        if cid in _EOT_HAZARD_EXACT_IDS or (ctype_w in ("status", "curse") and _is_malignant_status_or_curse(c)):
            hazard_cards.append(str(c.get("name") or cid))
    if hazard_cards:
        warnings.append(f"End-of-turn hand hazards: {', '.join(hazard_cards)}")
    debuff_eot_notes = []
    for st in (player.get("status") or player.get("statuses") or player.get("powers") or []):
        if not isinstance(st, dict):
            continue
        sid = str(st.get("id") or "").upper()
        amt = max(0, int(st.get("amount") or 0))
        if amt <= 0:
            continue
        if any(k in sid for k in ("DISINTEGRATION", "CONSTRICT", "MAGIC_BOMB", "BURN")):
            debuff_eot_notes.append(f"{st.get('name') or sid}={amt} (blockable EOT dmg)")
        elif "POISON" in sid:
            debuff_eot_notes.append(f"{st.get('name') or sid}={amt} (unblockable HP loss)")
    if debuff_eot_notes:
        warnings.append(f"Player EOT debuffs: {', '.join(debuff_eot_notes)}")
    if harvest_ctx.get("active"):
        h_sources = []
        if harvest_ctx.get("has_harvest_card"):
            all_piles = list(hand) + list(player.get("draw_pile") or []) + list(player.get("discard_pile") or [])
            if any(_norm_card_id(c.get("id")) == "FEED" for c in all_piles):
                h_sources.append("Feed")
            if any(_norm_card_id(c.get("id")) == "HAND_OF_GREED" for c in all_piles):
                h_sources.append("Hand of Greed")
            if any(_norm_card_id(c.get("id")) == "THE_HUNT" for c in all_piles):
                h_sources.append("The Hunt")
            if not h_sources:
                h_sources.append("Harvest Card")
        if harvest_ctx.get("goopy_in_hand"):
            h_sources.append("Goopy")
        warnings.append(
            f"Harvest Lock active ({'/'.join(h_sources)}, stall_turns={harvest_ctx.get('stall_turns', 0)}): hold non-harvest kill when zero-damage stall is available"
        )
    if card_limit_reasons:
        warnings.append(f"Card-play limit: {'; '.join(card_limit_reasons)}")
    if any(_is_bound_card(c) for c in hand) or get_player_status_amount(player, "CHAINS_OF_BINDING") > 0:
        warnings.append("Bound limit: only 1 Bound card may be played this turn")
    _track_arr_warn, _init_arr_warn = _get_initial_arrow_state(player, hand)
    if _track_arr_warn and _init_arr_warn is not None:
        _playable_shots = sum(1 for c in hand if c.get("can_play") and _card_shoots_arrow(c))
        if _playable_shots > _init_arr_warn:
            if _init_arr_warn == 0:
                warnings.append(
                    f"Arrow ammo: 0 Arrow(s) available ({_playable_shots} Shot card(s) in hand deal 0 damage until Dislodge/Quiver/kill-return)"
                )
            else:
                warnings.append(
                    f"Arrow ammo: {_init_arr_warn} Arrow(s) available ({_playable_shots} Shot cards in hand require Dislodge/Quiver)"
                )
    if est_unblocked >= 10 and get_player_status_amount(player, "NO_DRAW") == 0:
        for _gp in (player.get("potions") or []):
            if not isinstance(_gp, dict):
                continue
            if _gp.get("can_use_in_combat") is False:
                continue
            _gp_id = str(_gp.get("id") or "").upper()
            _gp_name = str(_gp.get("name") or "").lower()
            _gp_desc = str(_gp.get("description") or "").lower()
            if "GLOWWATER" in _gp_id or "glowwater" in _gp_name or ("exhaust your hand" in _gp_desc and "draw" in _gp_desc):
                warnings.append(
                    f"Glowwater Potion available (slot {_gp.get('slot', 0)}): can exhaust bricked hand and draw 10 cards before taking {est_unblocked} unblocked damage"
                )
                break
    _adv_room_type = str(battle.get("room_type") or stype or "monster").lower()
    _adv_total_ehp = sum(int(e.get("hp") or 0) + int(e.get("block") or 0) for e in alive_enemies)
    _adv_missing_hp = max(0, max_hp - hp)
    _adv_long_fight = (
        _adv_room_type == "boss"
        or (_adv_room_type == "elite" and _adv_total_ehp >= 55)
        or (_adv_total_ehp >= 45 and round_num <= 2)
    )
    _adv_has_frond = player_has_relic(player, "DELICATE_FROND")
    _adv_frond_exp = []
    _adv_frond_prot = []
    for _rp in (player.get("potions") or []):
        if not isinstance(_rp, dict) or _rp.get("can_use_in_combat") is False:
            continue
        _rp_id = str(_rp.get("id") or "").upper()
        _rp_name = str(_rp.get("name") or "").lower()
        _rp_desc = str(_rp.get("description") or "").lower()
        if _adv_has_frond:
            if _is_delicate_frond_protected_potion(_rp, player=player):
                _adv_frond_prot.append(f"{_rp.get('name') or _rp_id}(slot {_rp.get('slot', 0)})")
            else:
                _adv_frond_exp.append(f"{_rp.get('name') or _rp_id}(slot {_rp.get('slot', 0)})")
        if "REGEN_POTION" in _rp_id or "regen" in _rp_name or re.search(r"\bgain\s+\d+\s+regen\b", _rp_desc):
            if _adv_missing_hp >= 12 and _adv_long_fight:
                warnings.append(
                    f"Regen Potion available (slot {_rp.get('slot', 0)}): optimal timing (missing {_adv_missing_hp} HP >= 12 in multi-turn fight -> full 15 HP value)"
                )
            elif _adv_has_frond and _adv_missing_hp >= 10:
                warnings.append(
                    f"Regen Potion available (slot {_rp.get('slot', 0)}): DELICATE_FROND active (missing {_adv_missing_hp} HP >= 10 -> drink to heal & refill slot next fight)"
                )
            else:
                warnings.append(
                    f"Regen Potion hold advisory (slot {_rp.get('slot', 0)}): hold unless lethal-save (missing {_adv_missing_hp} HP, total_enemy_hp={_adv_total_ehp}, round={round_num}; wait for >=12 missing HP and >=4 expected turns)"
                )
    if _adv_has_frond and (_adv_frond_exp or _adv_frond_prot):
        warnings.append(
            f"Delicate Frond active: empty potion slots refill next combat (spend expendable: {_adv_frond_exp or ['none']}; protect S-tier: {_adv_frond_prot or ['none']})"
        )
    return {
        "has_guaranteed_lethal": bool(has_guaranteed_lethal),
        "lethal_sequence": lethal_sequence,
        "recommended_sequence": recommended_sequence,
        "est_unblocked": int(est_unblocked),
        "acceptable_chip": int(acceptable_chip),
        "incoming_damage": int(incoming_damage),
        "effective_block": int(effective_block),
        "max_cards_playable": max_cards_to_play,
        "harvest_lock_active": bool(harvest_ctx.get("active")),
        "warnings": warnings,
    }

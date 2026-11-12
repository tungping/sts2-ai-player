"""
STS2 Monster Engine: Mechanics, Threat Synthesis, Target Focus & Encounters.
Implements calibrated rules for Thieving Hopper, Living Fog & Gas Bomb,
Gremlin Merc split detection, Slumbering Beetle sleep counter, and Boss drafting bonuses.
"""

from typing import Dict, Any, List, Optional
import re


def _norm(s: Any) -> str:
    return str(s or "").upper().replace("MONSTER.", "").replace("ENCOUNTER.", "").strip()


def get_enemy_status_amount(enemy: Dict[str, Any], status_name: str) -> int:
    sname_norm = status_name.upper().strip()
    statuses = enemy.get("status") or enemy.get("statuses") or enemy.get("powers") or []
    for st in statuses:
        if isinstance(st, dict):
            sid = str(st.get("id") or st.get("name") or "").upper().strip()
            if sid == sname_norm or sid.endswith("." + sname_norm):
                return int(st.get("amount") or st.get("count") or 1)
        elif isinstance(st, str):
            if st.upper().strip() == sname_norm:
                return 1
    return 0


# === 1. THIEVING HOPPER (Act 2 Hive) ===
def is_thieving_hopper(enemy: Dict[str, Any]) -> bool:
    eid = _norm(enemy.get("id") or enemy.get("name"))
    return "THIEVING_HOPPER" in eid


def get_hopper_combat_focus(enemy: Dict[str, Any], turn_num: int) -> float:
    """
    On Turns 3-5, Thieving Hopper is about to Escape with the stolen card.
    Focus priority increases by +220.0 to secure the intercept.
    """
    if is_thieving_hopper(enemy) and 3 <= turn_num <= 5:
        return 220.0
    return 0.0


# === 2. LIVING FOG & GAS BOMB (Act 1 Underdocks) ===
def is_living_fog(enemy: Dict[str, Any]) -> bool:
    eid = _norm(enemy.get("id") or enemy.get("name"))
    return "LIVING_FOG" in eid


def is_gas_bomb(enemy: Dict[str, Any]) -> bool:
    eid = _norm(enemy.get("id") or enemy.get("name"))
    return "GAS_BOMB" in eid


def adjust_fog_and_gas_bombs(enemies: List[Dict[str, Any]], can_kill_fog_this_turn: bool = False) -> None:
    """
    Resolves the Living Fog vs Gas Bomb priority:
    1. If Living Fog can be directly killed this turn, focus Fog.
    2. Otherwise, for any alive Gas Bomb:
       - Set synthetic threat >= 20 (prevent ignoring bomb due to non-attack intent).
       - Disarm minion low-priority flag.
       - Inject +350.0 focus priority.
    """
    fog = next((e for e in enemies if is_living_fog(e) and not e.get("is_dead") and int(e.get("hp", 0)) > 0), None)
    bombs = [e for e in enemies if is_gas_bomb(e) and not e.get("is_dead") and int(e.get("hp", 0)) > 0]

    if not fog or not bombs:
        return

    if can_kill_fog_this_turn:
        # Prioritize killing Fog directly
        fog["focus_priority_bonus"] = float(fog.get("focus_priority_bonus", 0.0)) + 150.0
        return

    for b in bombs:
        # Elevate bomb threat and focus priority
        cur_threat = int(b.get("threat") or 0)
        if cur_threat < 20:
            b["threat"] = 20
        b["is_minion"] = False
        b["focus_priority_bonus"] = float(b.get("focus_priority_bonus", 0.0)) + 350.0


# === 3. GREMLIN MERC (Act 1 Underdocks) ===
def does_enemy_split_on_death(enemy: Dict[str, Any]) -> bool:
    """
    Gremlin Merc splits into Sneaky Gremlin & Fat Gremlin upon reaching 0 HP.
    Identified by the SURPRISE passive or gremlin_merc id.
    """
    if get_enemy_status_amount(enemy, "SURPRISE") > 0:
        return True
    eid = _norm(enemy.get("id") or enemy.get("name"))
    return "GREMLIN_MERC" in eid or "GREMLINMERC" in eid


def get_split_kill_reward(rem_energy: int, hp_pct: float, has_unplayed_zero_cost: bool = False) -> float:
    """
    Scoring bonus/penalty when Gremlin Merc is reduced to 0 HP:
    - If remaining energy >= 1 or unplayed 0-cost attacks are ready: +15.0
    - If rem_energy == 0 and player HP is critically low (<= 35%): -12.0
    """
    if rem_energy >= 1 or has_unplayed_zero_cost:
        return 15.0
    if rem_energy == 0 and hp_pct <= 0.35:
        return -12.0
    return 0.0


# === 4. SLUMBERING BEETLE (Act 2 Hive) ===
def is_slumbering_beetle(enemy: Dict[str, Any]) -> bool:
    eid = _norm(enemy.get("id") or enemy.get("name"))
    return "SLUMBERING_BEETLE" in eid or get_enemy_status_amount(enemy, "SLUMBER") > 0


def get_beetle_slumber(enemy: Dict[str, Any]) -> int:
    return get_enemy_status_amount(enemy, "SLUMBER")


def evaluate_slumbering_beetle_penalty(
    beetle_damaged_hp: bool,
    slumber_woke_up: bool,
    other_enemies_alive: bool,
    beetle_hp: int,
    beetle_max_hp: int,
) -> float:
    """
    Applies penalties for prematurely waking up Slumbering Beetle:
    - In multi-enemy combat: ANY HP damage dealt to the beetle is penalized with -250.0.
    - In solo combat: waking it up without lethal or reducing to <= 50% HP is penalized with -65.0.
    """
    if other_enemies_alive and beetle_damaged_hp:
        return -250.0
    if not other_enemies_alive and slumber_woke_up:
        if beetle_hp > (beetle_max_hp * 0.5):
            return -65.0
    return 0.0


# === 5. BOSS DRAFT BONUS HELPER ===
def get_boss_draft_bonus(card: Dict[str, Any], boss_id: str, cur_floor: int) -> float:
    """
    Provides targeted draft bonuses starting floor 5 against known Act Bosses.
    """
    if cur_floor < 5 or not boss_id:
        return 0.0

    bid = _norm(boss_id)
    desc = str(card.get("description") or "").lower()
    cname = str(card.get("name") or "").lower()

    # SOUL_FYSH: Hand status card purging
    if "SOUL_FYSH" in bid:
        if any(w in desc or w in cname for w in ["discard", "exhaust", "purity", "cleanse"]):
            return 14.0

    # WATERFALL_GIANT / CEREMONIAL_BEAST: Heavy single block (>=11) or Weak / Strength down
    if "WATERFALL_GIANT" in bid or "CEREMONIAL_BEAST" in bid:
        blk_match = re.search(r"gain\s+(\d+)\s+block", desc)
        block_val = int(blk_match.group(1)) if blk_match else 0
        if block_val >= 11 or any(w in desc for w in ["weak", "lose strength", "strength down"]):
            return 10.0

    # LAGAVULIN_MATRIARCH: Power setup or high burst damage
    if "LAGAVULIN_MATRIARCH" in bid:
        ctype = str(card.get("type") or "").title()
        if ctype == "Power" or ("damage" in desc and ("vulnerable" in desc or "heavy" in desc or card.get("cost", 0) >= 2)):
            return 10.0

    return 0.0


def get_monster_combat_focus_bonus(enemy: Dict[str, Any], round_num: int = 1) -> float:
    """
    Aggregates runtime focus bonuses across all monster mechanics.
    """
    bonus = float(enemy.get("focus_priority_bonus", 0.0))
    if is_thieving_hopper(enemy):
        bonus += get_hopper_combat_focus(enemy, round_num)
    return bonus


KNOWN_ENEMY_STATUS_IDS = frozenset(
    {
        "VULNERABLE",
        "WEAK",
        "FRAIL",
        "POISON",
        "DOOM",
        "DEMISE",
        "THORNS",
        "SPIKES",
        "SPIKE",
        "SPINES",
        "CURL_UP",
        "CURLUP",
        "SKITTISH",
        "SLUMBER",
        "SURPRISE",
        "STRENGTH",
        "DEXTERITY",
        "PLATING",
        "METALLICIZE",
        "RITUAL",
        "BARRICADE",
        "ARTIFACT",
        "INTANGIBLE",
        "MINION",
        "ILLUSION",
        "SUMMON",
        "ENRAGE",
        "ANGER",
        "SLEEP",
        "ASLEEP",
        "STUN",
        "UNCONSCIOUS",
        "FLIGHT",
        "STRANGLE",
        "SHACKLED",
        "THIEVING",
    }
)


def normalize_enemy_status_id(raw_id: Any) -> str:
    """Normalizes an enemy status/power identifier for JIT cache matching."""
    sid = str(raw_id or "").upper().strip()
    for prefix in ("POWER.", "STATUS.", "MONSTER_POWER."):
        if sid.startswith(prefix):
            sid = sid[len(prefix):]
    if sid.endswith("_POWER"):
        sid = sid[: -len("_POWER")]
    return sid.replace(" ", "_").replace("-", "_")


def is_known_enemy_status(norm_sid: str) -> bool:
    """Returns True if the normalized enemy status is already natively modeled."""
    if not norm_sid:
        return True
    if norm_sid in KNOWN_ENEMY_STATUS_IDS:
        return True
    return any(tok in norm_sid for tok in KNOWN_ENEMY_STATUS_IDS)


def find_unknown_enemy_statuses(alive_enemies: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Scans alive enemies for unmodeled special statuses/powers requiring JIT scalarization.
    """
    unknowns: List[Dict[str, Any]] = []
    seen = set()
    for enemy in alive_enemies or []:
        eid = str(enemy.get("entity_id") or enemy.get("id") or "")
        ename = str(enemy.get("name") or eid or "Enemy")
        statuses = enemy.get("status") or enemy.get("statuses") or enemy.get("powers") or []
        for st in statuses:
            if isinstance(st, dict):
                raw_id = str(st.get("id") or st.get("name") or "")
                norm_sid = normalize_enemy_status_id(raw_id)
                desc = str(st.get("description") or "")
                amt = st.get("amount") if st.get("amount") is not None else st.get("count", 1)
                sname = str(st.get("name") or norm_sid)
            else:
                raw_id = str(st or "")
                norm_sid = normalize_enemy_status_id(raw_id)
                desc = ""
                amt = 1
                sname = raw_id
            if not norm_sid or is_known_enemy_status(norm_sid):
                continue
            dedup_key = (eid, norm_sid)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            unknowns.append(
                {
                    "cache_key": f"ENEMY_STATUS::{norm_sid}",
                    "status_id": norm_sid,
                    "raw_id": raw_id,
                    "name": sname,
                    "amount": amt,
                    "description": desc,
                    "enemy_id": eid,
                    "enemy_name": ename,
                }
            )
    return unknowns

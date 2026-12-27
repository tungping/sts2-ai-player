"""
STS2 Monster Engine: Mechanics, Threat Synthesis, Target Focus & Encounters.
Implements calibrated rules for Thieving Hopper, Living Fog & Gas Bomb,
Gremlin Merc split detection, Slumbering Beetle sleep counter, and Boss drafting bonuses.
"""

from typing import Dict, Any, List, Optional, Tuple
from pathlib import Path
import json
import re


_RE_NORM_SEP = re.compile(r"[\s\-]+")
_RE_CAMEL = re.compile(r"([a-z0-9])([A-Z])")
_RE_MULTI_US = re.compile(r"_+")


def _norm(s: Any) -> str:
    if isinstance(s, dict):
        raw = s.get("entity_id") or s.get("id") or s.get("name") or ""
    else:
        raw = str(s or "")
    raw = _RE_CAMEL.sub(r"\1_\2", str(raw or "").strip())
    raw = raw.upper().replace("MONSTER.", "").replace("ENCOUNTER.", "").strip()
    if " " in raw or "-" in raw:
        raw = _RE_NORM_SEP.sub("_", raw)
    return _RE_MULTI_US.sub("_", raw).strip("_")


def get_enemy_status_amount(enemy: Dict[str, Any], status_name: str) -> int:
    if not enemy:
        return 0
    statuses = enemy.get("status") or enemy.get("statuses") or enemy.get("powers") or []
    if not statuses:
        return 0
    sname_norm = status_name.upper().strip()
    for st in statuses:
        if isinstance(st, dict):
            sid = str(st.get("id") or st.get("name") or "").upper().strip()
            sname = str(st.get("name") or "").upper().strip()
            if (
                sid == sname_norm
                or sid.endswith("." + sname_norm)
                or sid == f"{sname_norm}_POWER"
                or (sname and sname == sname_norm)
            ):
                raw_amt = st.get("amount") if st.get("amount") is not None else (st.get("count") if st.get("count") is not None else 1)
                return int(raw_amt)
        elif isinstance(st, str):
            st_up = st.upper().strip()
            if st_up == sname_norm or st_up == f"{sname_norm}_POWER":
                return 1
    return 0


# === 1. THIEVING HOPPER (Act 2 Hive) ===
def is_thieving_hopper(enemy: Dict[str, Any]) -> bool:
    eid = _norm(enemy)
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
    eid = _norm(enemy)
    return "LIVING_FOG" in eid


def is_gas_bomb(enemy: Dict[str, Any]) -> bool:
    eid = _norm(enemy)
    return "GAS_BOMB" in eid


def adjust_fog_and_gas_bombs(enemies: List[Dict[str, Any]], can_kill_fog_this_turn: bool = False) -> None:
    """
    Resolves the Living Fog vs Gas Bomb priority:
    1. If Living Fog can be directly killed this turn, focus Fog.
    2. Otherwise, for any alive Gas Bomb:
       - Set synthetic threat >= 20 (prevent ignoring bomb due to non-attack intent).
       - Neutralize minion low-priority flag.
       - Inject +350.0 focus priority (idempotent).
    """
    fog = next((e for e in enemies if is_living_fog(e) and not e.get("is_dead") and int(e.get("hp", 0)) > 0), None)
    bombs = [e for e in enemies if is_gas_bomb(e) and not e.get("is_dead") and int(e.get("hp", 0)) > 0]

    if not fog or not bombs:
        return

    if can_kill_fog_this_turn:
        # Prioritize killing Fog directly
        if not fog.get("_fog_adjusted"):
            fog["focus_priority_bonus"] = float(fog.get("focus_priority_bonus", 0.0)) + 150.0
            fog["_fog_adjusted"] = True
        return

    for b in bombs:
        # Elevate bomb threat and focus priority
        if not b.get("_gas_bomb_adjusted"):
            cur_threat = int(b.get("threat") or 0)
            if cur_threat < 20:
                b["threat"] = 20
            b["is_minion"] = False
            b["focus_priority_bonus"] = float(b.get("focus_priority_bonus", 0.0)) + 350.0
            b["_gas_bomb_adjusted"] = True


# === 3. GREMLIN MERC (Act 1 Underdocks) ===
def does_enemy_split_on_death(enemy: Dict[str, Any]) -> bool:
    """
    Gremlin Merc splits into Sneaky Gremlin & Fat Gremlin upon reaching 0 HP.
    Identified by the SURPRISE passive or gremlin_merc id.
    """
    if not isinstance(enemy, dict):
        return False
    if get_enemy_status_amount(enemy, "SURPRISE") > 0:
        return True
    eid = _norm(enemy)
    return "GREMLIN_MERC" in eid or "GREMLINMERC" in eid


def get_enemy_stock_amount(enemy: Dict[str, Any]) -> int:
    return get_enemy_status_amount(enemy, "STOCK")


def does_enemy_respawn_on_death(enemy: Dict[str, Any]) -> bool:
    """
    Enemies with STOCK_POWER, INFESTED_POWER (summons Wrigglers on death),
    ILLUSION_POWER, ADAPTABLE (Test Subject), REATTACH, LIFE_LINK, STEAM_ERUPTION, etc.
    revive, summon, or transition phases upon reaching 0 HP, so killing them does NOT end combat.
    """
    if not isinstance(enemy, dict):
        return False
    if get_enemy_stock_amount(enemy) > 0:
        return True
    if get_enemy_status_amount(enemy, "INFESTED") > 0:
        return True
    if get_enemy_status_amount(enemy, "ILLUSION") > 0:
        return True
    if get_enemy_status_amount(enemy, "ADAPTABLE") > 0:
        return True
    if get_enemy_status_amount(enemy, "REATTACH") > 0:
        return True
    if get_enemy_status_amount(enemy, "LIFE_LINK") > 0:
        return True
    if get_enemy_status_amount(enemy, "STEAM_ERUPTION") > 0:
        return True
    eid = _norm(enemy)
    if "TEST_SUBJECT" in eid or "TESTSUBJECT" in eid:
        # Phase 3 (final phase) carries NEMESIS_POWER and no longer has ADAPTABLE_POWER.
        if get_enemy_status_amount(enemy, "NEMESIS") > 0 and get_enemy_status_amount(enemy, "ADAPTABLE") <= 0:
            return False
        return True
    return False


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
    eid = _norm(enemy)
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

def get_enemy_asleep_amount(enemy: Dict[str, Any]) -> int:
    return max(
        get_enemy_status_amount(enemy, "ASLEEP"),
        get_enemy_status_amount(enemy, "SLEEP"),
    )


def is_enemy_asleep_state(enemy: Dict[str, Any]) -> bool:
    return get_beetle_slumber(enemy) > 0 or get_enemy_asleep_amount(enemy) > 0

def evaluate_asleep_wake_penalty(
    damaged_hp: bool,
    init_asleep: int,
    other_enemies_alive: bool,
    enemy_hp: int,
    enemy_max_hp: int,
) -> float:
    """
    Applies penalties for prematurely waking up enemies with ASLEEP_POWER (e.g. Lagavulin Matriarch):
    - ASLEEP awakens immediately upon losing ANY HP (even 1 HP), whereas hitting Block alone does not wake it.
    - Killing the enemy (hp <= 0) is never penalized.
    - Multi-enemy combat: waking via HP damage while awake enemies remain is penalized with -250.0.
    - Solo combat: if init_asleep >= 2 and enemy remains above 50% HP, penalize early wake-up scaled by remaining sleep turns.
    """
    if enemy_hp <= 0 or not damaged_hp:
        return 0.0
    if other_enemies_alive:
        return -250.0
    if init_asleep >= 2 and enemy_hp > (enemy_max_hp * 0.5):
        return -120.0 * min(2, init_asleep - 1)
    return 0.0


# === 5. UNIFIED ACT BOSS PREP PROFILES & TARGETED DECISION HELPERS ===
ACT_BOSS_PREP_PROFILES: Dict[str, Dict[str, Any]] = {
    "VANTOM_BOSS": {
        "id": "VANTOM_BOSS",
        "name": "Vantom",
        "act": 1,
        "biome": "Overgrowth",
        "hp": 173,
        "tags": ("multi_hit", "status_resilience", "heavy_block", "poison_or_doom"),
        "rest_hp_pct_delta": 0.0,
        "reserve_potion_floor": 11,
        "preferred_potions": ("poison", "block", "dexterity", "weak", "draw"),
        "summary": "Vantom(173HP): Slippery(8)每击伤上限1需多段/Dot剥层；Dismember 26重击+Wound需高防或清状态",
    },
    "CEREMONIAL_BEAST_BOSS": {
        "id": "CEREMONIAL_BEAST_BOSS",
        "name": "Ceremonial Beast",
        "act": 1,
        "biome": "Overgrowth",
        "hp": 252,
        "tags": ("heavy_block", "weak_str_down", "high_single_card_value"),
        "rest_hp_pct_delta": 0.03,
        "reserve_potion_floor": 11,
        "preferred_potions": ("block", "weak", "strength", "dexterity"),
        "summary": "Ceremonial Beast(252HP): Ringing限出牌+150伤Plow晕厥窗口；优先单卡高防(>=11)、虚弱/减力与高单发爆发",
    },
    "THE_KIN_BOSS": {
        "id": "THE_KIN_BOSS",
        "name": "The Kin",
        "act": 1,
        "biome": "Overgrowth",
        "hp": 190,
        "tags": ("aoe_or_cleave", "burst", "weak_str_down"),
        "rest_hp_pct_delta": 0.0,
        "reserve_potion_floor": 11,
        "preferred_potions": ("aoe", "strength", "block", "weak"),
        "summary": "The Kin(Priest 190HP+Followers): 多怪协同Ritual叠力+Frail/Weak；优先AOE或速秒Followers",
    },
    "LAGAVULIN_MATRIARCH_BOSS": {
        "id": "LAGAVULIN_MATRIARCH_BOSS",
        "name": "Lagavulin Matriarch",
        "act": 1,
        "biome": "Underdocks",
        "hp": 222,
        "tags": ("power_setup", "burst", "weak_str_down"),
        "rest_hp_pct_delta": 0.0,
        "reserve_potion_floor": 11,
        "preferred_potions": ("strength", "dexterity", "vulnerable", "weak"),
        "summary": "Lagavulin Matriarch(222HP): 开局沉睡+Plating，醒后Soul Siphon -2力/-2敏+19攻/9x2；利用沉睡期开能力牌并准备爆发",
    },
    "SOUL_FYSH_BOSS": {
        "id": "SOUL_FYSH_BOSS",
        "name": "Soul Fysh",
        "act": 1,
        "biome": "Underdocks",
        "hp": 211,
        "tags": ("status_cleanse", "burst", "poison_or_doom"),
        "rest_hp_pct_delta": 0.03,
        "reserve_potion_floor": 11,
        "preferred_potions": ("draw", "poison", "block", "strength"),
        "summary": "Soul Fysh(211HP): 塞Beckon状态+Vulnerable+Fade无形；需弃牌/消耗清手牌并兼顾爆发或Dot穿透无形",
    },
    "WATERFALL_GIANT_BOSS": {
        "id": "WATERFALL_GIANT_BOSS",
        "name": "Waterfall Giant",
        "act": 1,
        "biome": "Underdocks",
        "hp": 240,
        "tags": ("heavy_block", "weak_str_down", "burst"),
        "rest_hp_pct_delta": 0.03,
        "reserve_potion_floor": 11,
        "preferred_potions": ("block", "weak", "dexterity", "strength"),
        "summary": "Waterfall Giant(240HP): Pressurize叠伤+Stomp弱化+死前Explode倒计时；需高单卡防(>=11)/减力与斩杀爆发",
    },
    "KNOWLEDGE_DEMON_BOSS": {
        "id": "KNOWLEDGE_DEMON_BOSS",
        "name": "Knowledge Demon",
        "act": 2,
        "biome": "Hive",
        "hp": 379,
        "tags": ("sustained_block", "weak_str_down", "high_single_card_value", "draw", "burst", "energy_gen"),
        "rest_hp_pct_delta": 0.06,
        "reserve_potion_floor": 26,
        "preferred_potions": ("block", "dexterity", "strength", "weak", "draw", "energy"),
        "summary": "Knowledge Demon(379/399HP): 固定4步循环[Curse of Knowledge(Disintegration 6/7/8回合末伤 vs Mind Rot/Sloth/Waste Away) -> Slap 17(18) -> Knowledge Overwhelming 8x3(9x3) -> Ponder 11(13)+回30HP+2(3)力]；需长线高防、减力/虚弱、高单卡质量(抗Sloth)与高DPS防Ponder拖死",
    },
    "THE_INSATIABLE_BOSS": {
        "id": "THE_INSATIABLE_BOSS",
        "name": "The Insatiable",
        "act": 2,
        "biome": "Hive",
        "hp": 321,
        "tags": ("burst", "heavy_block", "status_resilience"),
        "rest_hp_pct_delta": 0.04,
        "reserve_potion_floor": 26,
        "preferred_potions": ("strength", "vulnerable", "block", "dexterity"),
        "summary": "The Insatiable(321HP): Sandpit(4)竞速+Frantic Escape状态+28伤Bite+Salivate叠力；需高爆发DPS与大额单卡格挡",
    },
    "KAISER_CRAB_BOSS": {
        "id": "KAISER_CRAB_BOSS",
        "name": "Kaiser Crab",
        "act": 2,
        "biome": "Hive",
        "hp": 360,
        "tags": ("aoe_or_cleave", "burst", "weak_str_down", "heavy_block"),
        "rest_hp_pct_delta": 0.04,
        "reserve_potion_floor": 26,
        "preferred_potions": ("aoe", "weak", "block", "strength"),
        "summary": "Kaiser Crab(Crusher+Rocket双Boss): Surrounded包夹+Plating+CrabRage+Weak/Frail；需AOE或速秒一侧+虚弱/高防",
    },
    "AEONGLASS_BOSS": {
        "id": "AEONGLASS_BOSS",
        "name": "Aeonglass",
        "act": 3,
        "biome": "Glory",
        "hp": 512,
        "tags": ("sustained_block", "scaling", "status_cleanse", "artifact_strip"),
        "rest_hp_pct_delta": 0.06,
        "reserve_potion_floor": 44,
        "preferred_potions": ("dexterity", "block", "strength", "draw", "energy"),
        "summary": "Aeonglass(512HP): 开局Artifact+WitheringPresence塞Wither+22攻33甲+11x2+3力成长；需长线高防、强成长、清Wither与多段剥Artifact",
    },
    "QUEEN_BOSS": {
        "id": "QUEEN_BOSS",
        "name": "Queen",
        "act": 3,
        "biome": "Glory",
        "hp": 400,
        "tags": ("sustained_block", "aoe_or_cleave", "draw", "scaling"),
        "rest_hp_pct_delta": 0.05,
        "reserve_potion_floor": 44,
        "preferred_potions": ("block", "dexterity", "draw", "strength"),
        "summary": "Queen(400HP+TorchHeadAmalgam): ChainsOfBinding限牌+三色Debuff+Amalgam死后Enrage叠力；需强防/抽牌与纪律集火/AOE",
    },
    "TEST_SUBJECT_BOSS": {
        "id": "TEST_SUBJECT_BOSS",
        "name": "Test Subject",
        "act": 3,
        "biome": "Glory",
        "hp": 600,
        "tags": ("burst", "heavy_block", "weak_str_down", "status_resilience", "high_single_card_value"),
        "rest_hp_pct_delta": 0.06,
        "reserve_potion_floor": 44,
        "preferred_potions": ("block", "dexterity", "weak", "strength", "vulnerable"),
        "summary": "Test Subject(100->200->300三阶段): Adaptable复活+Enrage+PainfulStabs+Nemesis+45重击/10x3+Burn；需单卡高防高爆(忌无效0费刷Enrage)+减力/虚弱",
    },
}


def get_boss_prep_profile(boss_id: str) -> Optional[Dict[str, Any]]:
    """Resolves a normalized STS2 Act Boss prep profile from raw boss_id/name."""
    bid = _norm(boss_id)
    if not bid:
        return None
    for prefix in ("BOSS.", "ENCOUNTER.", "MONSTER."):
        if bid.startswith(prefix):
            bid = bid[len(prefix):]
    if bid in ACT_BOSS_PREP_PROFILES:
        return ACT_BOSS_PREP_PROFILES[bid]
    if f"{bid}_BOSS" in ACT_BOSS_PREP_PROFILES:
        return ACT_BOSS_PREP_PROFILES[f"{bid}_BOSS"]
    for key, prof in ACT_BOSS_PREP_PROFILES.items():
        stem = key[:-5] if key.endswith("_BOSS") else key
        if stem in bid or _norm(prof.get("name")) in bid:
            return prof
    return None


def get_boss_draft_bonus(card: Dict[str, Any], boss_id: str, cur_floor: int) -> float:
    """
    Provides targeted draft bonuses starting floor 5 against all known STS2 Act Bosses.
    """
    if cur_floor < 5 or not boss_id:
        return 0.0

    bid = _norm(boss_id)
    desc = str(card.get("description") or "").lower()
    cname = str(card.get("name") or "").lower()
    ctype = str(card.get("type") or "").title()
    raw_cost = str(card.get("cost", "1")).strip().upper()
    cost_val = 2 if raw_cost == "X" else (int(raw_cost) if raw_cost.isdigit() else 1)

    blk_match = re.search(r"gain\s+(\d+)\s+block", desc)
    block_val = int(blk_match.group(1)) if blk_match else 0
    dmg_match = re.search(r"deal\s+(\d+)\s+damage", desc)
    dmg_val = int(dmg_match.group(1)) if dmg_match else 0
    has_weak_or_str_down = any(w in desc for w in ["weak", "lose strength", "strength down"])
    has_multi_hit = bool(re.search(r"(?:\d+\s+times|twice|two times|three times)", desc))
    has_aoe = ("all enemies" in desc) or (str(card.get("target_type") or "") == "AllEnemies")
    has_cleanse = any(w in desc or w in cname for w in ["discard", "exhaust", "purity", "cleanse"])
    has_draw = "draw" in desc
    has_energy = "energy" in desc or "_energy_icon" in desc

    # Act 1: SOUL_FYSH — Hand status card purging (Beckon)
    if "SOUL_FYSH" in bid:
        if has_cleanse:
            return 14.0

    # Act 1: WATERFALL_GIANT / CEREMONIAL_BEAST — Heavy single block (>=11) or Weak / Strength down
    if "WATERFALL_GIANT" in bid or "CEREMONIAL_BEAST" in bid:
        if block_val >= 11 or has_weak_or_str_down:
            return 10.0

    # Act 1: LAGAVULIN_MATRIARCH — Power setup during Sleep or high burst damage
    if "LAGAVULIN_MATRIARCH" in bid:
        if ctype == "Power" or ("damage" in desc and ("vulnerable" in desc or "heavy" in desc or cost_val >= 2)):
            return 10.0

    # Act 1: VANTOM — Multi-hit / Poison / Doom to strip or bypass Slippery(8), or high block vs Dismember
    if "VANTOM" in bid:
        if has_multi_hit or any(w in desc for w in ["poison", "doom", "shiv"]):
            return 10.0
        if block_val >= 11 or has_cleanse:
            return 6.0

    # Act 1: THE_KIN — AoE / multi-target clear for Followers + Weak/Str-down
    if "THE_KIN" in bid or "KIN_PRIEST" in bid:
        if has_aoe:
            return 11.0
        if has_weak_or_str_down or (dmg_val >= 12 and cost_val <= 2):
            return 7.0

    # Act 2: KNOWLEDGE_DEMON — Sustained defense, Str-down/Weak vs 8x3, high single-card impact (Sloth), draw (Mind Rot), DPS vs Ponder heal
    if "KNOWLEDGE_DEMON" in bid:
        bonus = 0.0
        if has_weak_or_str_down:
            bonus = max(bonus, 12.0)
        if block_val >= 10 or (ctype == "Power" and any(w in desc for w in ["dexterity", "block", "plating", "focus"])):
            bonus = max(bonus, 11.0)
        elif "block" in desc and cost_val <= 1 and block_val >= 7:
            bonus = max(bonus, 7.0)
        if has_draw and cost_val <= 1:
            bonus = max(bonus, 8.0)
        if dmg_val >= 14 or "vulnerable" in desc or (ctype == "Power" and any(w in desc for w in ["strength", "aim", "accuracy"])):
            bonus = max(bonus, 8.0)
        if has_energy and cost_val <= 1:
            bonus = max(bonus, 7.0)
        return bonus

    # Act 2: THE_INSATIABLE — Fast single-target DPS race (Sandpit) + big block vs 28 Bite
    if "INSATIABLE" in bid:
        if block_val >= 12 or has_weak_or_str_down:
            return 10.0
        if dmg_val >= 14 or "vulnerable" in desc or (ctype == "Power" and "strength" in desc):
            return 9.0

    # Act 2: KAISER_CRAB — AoE vs dual-boss Surrounded + Weak/Block
    if "KAISER_CRAB" in bid:
        if has_aoe:
            return 12.0
        if has_weak_or_str_down or block_val >= 11:
            return 9.0

    # Act 3: AEONGLASS — 512 HP scaling + sustained block + Wither clean + multi-hit Artifact strip
    if "AEONGLASS" in bid:
        if block_val >= 11 or (ctype == "Power" and any(w in desc for w in ["dexterity", "strength", "focus", "block"])):
            return 11.0
        if has_cleanse or has_multi_hit or has_draw:
            return 8.0

    # Act 3: QUEEN — Sustained block, AoE/draw vs ChainsOfBinding + Amalgam
    if "QUEEN" in bid:
        if has_aoe or block_val >= 11:
            return 10.0
        if has_draw or (ctype == "Power" and any(w in desc for w in ["dexterity", "strength", "focus"])):
            return 8.0

    # Act 3: TEST_SUBJECT — 3-phase burst/block + Weak/Str-down vs 10x3 / 45 Pounce, avoid pure 0-cost spam into Enrage
    if "TEST_SUBJECT" in bid:
        if has_weak_or_str_down or block_val >= 12:
            return 11.0
        if dmg_val >= 16 or "vulnerable" in desc:
            return 9.0

    return 0.0


def compute_act_relative_floor(cur_floor: int = 1, act: Optional[int] = None) -> int:
    """
    Computes floor index relative to current Act start (1-based) without modulo-17 drift.
    STS2 3-Act Structure:
      Act 1: Floors 1..17 (Boss on F17)
      Act 2: Floors 18..33 (Boss on F33)
      Act 3: Floors 34..50 (Boss on F49/50)
    """
    f = max(1, int(cur_floor or 1))
    if act == 1 or (act is None and f <= 17):
        return f
    elif act == 2 or (act is None and 18 <= f <= 33):
        return max(1, f - 17)
    elif act is not None and act >= 3:
        return max(1, f - 33)
    elif f >= 34:
        return max(1, f - 33)
    return max(1, ((f - 1) % 17) + 1)


def is_boss_ahead_by_floor(act: int, cur_floor: int) -> bool:
    """
    Returns True if `cur_floor` is at or past the pre-boss threshold for `act`,
    avoiding modulo-17 drift (e.g., floor 34 in Act 3 is relative floor 1, not boss).
    """
    act_i = int(act or 1)
    act_rel_floor = compute_act_relative_floor(cur_floor, act=act_i)
    if act_i == 1:
        return act_rel_floor >= 15
    if act_i == 2:
        return act_rel_floor >= 14
    return act_rel_floor >= 15


_PUBLIC_ACT_POOLS_CACHE: Dict[str, Dict[str, Any]] = {}


def load_public_act_encounter_pools(build_id: str = "v0.115.0") -> Dict[str, Dict[str, Any]]:
    """
    Loads read-only public act encounter pools (weak/regular/elite/boss definitions only;
    never peeks into pre-generated room queues or RNG state).
    """
    bid = str(build_id or "v0.115.0").strip() or "v0.115.0"
    if bid in _PUBLIC_ACT_POOLS_CACHE:
        return _PUBLIC_ACT_POOLS_CACHE[bid]
    data_dir = Path(__file__).resolve().parent.parent / "data"
    path = data_dir / f"act_encounter_pools_{bid}.json"
    if not path.exists():
        path = data_dir / "act_encounter_pools_v0.115.0.json"
    acts_map: Dict[str, Dict[str, Any]] = {}
    if path.exists():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            raw_acts = payload.get("acts")
            if isinstance(raw_acts, dict):
                for aid, entry in raw_acts.items():
                    if isinstance(entry, dict):
                        acts_map[_norm(aid)] = entry
        except Exception:
            acts_map = {}
    _PUBLIC_ACT_POOLS_CACHE[bid] = acts_map
    return acts_map


def build_read_only_act_encounter_model(
    act_id: str,
    *,
    normal_encounters: Optional[List[str]] = None,
    elite_encounters: Optional[List[str]] = None,
    boss_encounters: Optional[List[str]] = None,
    build_id: str = "v0.115.0",
) -> Optional[Dict[str, Any]]:
    """Builds a read-only `act_encounter_model` from public pool defs + already-visited history."""
    aid = _norm(act_id)
    if not aid:
        return None
    act_def = load_public_act_encounter_pools(build_id=build_id).get(aid)
    if not isinstance(act_def, dict):
        return None
    pools = act_def.get("pools") or {}
    if not isinstance(pools, dict) or not pools:
        return None
    return {
        "act_id": aid,
        "act_title": str(act_def.get("act_title") or aid),
        "number_of_weak_encounters": int(
            act_def.get("number_of_weak_encounters") or (2 if aid in ("HIVE", "GLORY") else 3)
        ),
        "pools": pools,
        "history": {
            "normal_encounters": [_norm(x) for x in (normal_encounters or []) if _norm(x)],
            "elite_encounters": [_norm(x) for x in (elite_encounters or []) if _norm(x)],
            "boss_encounters": [_norm(x) for x in (boss_encounters or []) if _norm(x)],
        },
    }


def get_boss_potion_bonus(potion: Dict[str, Any], boss_id: str, cur_floor: int = 1) -> float:
    """Evaluates shop/reward potion bonus tuned to the current Act Boss."""
    prof = get_boss_prep_profile(boss_id)
    if not prof:
        return 0.0
    pdesc = str(potion.get("potion_description") or potion.get("description") or "").lower()
    pname = str(potion.get("potion_name") or potion.get("name") or potion.get("id") or "").lower()
    text = f"{pname} {pdesc}"
    bonus = 0.0
    for tag in prof.get("preferred_potions") or ():
        if tag == "block" and ("block" in text or "armor" in text):
            bonus += 8.0
        elif tag == "dexterity" and ("dexterity" in text or "speed" in text):
            bonus += 10.0
        elif tag == "strength" and "strength" in text:
            bonus += 8.0
        elif tag == "weak" and "weak" in text:
            bonus += 8.0
        elif tag == "vulnerable" and "vulnerable" in text:
            bonus += 7.0
        elif tag == "draw" and "draw" in text:
            bonus += 6.0
        elif tag == "energy" and "energy" in text:
            bonus += 7.0
        elif tag == "poison" and "poison" in text:
            bonus += 8.0
        elif tag == "aoe" and "all enemies" in text:
            bonus += 8.0
    # Extra urgency in second half of Act
    act_rel_floor = compute_act_relative_floor(cur_floor)
    if act_rel_floor < 7:
        bonus *= 0.5
    return min(15.0, bonus)


def get_boss_rest_hp_delta(boss_id: str, cur_floor: int = 1, boss_ahead: bool = False) -> float:
    """Returns additional rest-site HP threshold buffer needed for high-pressure Act Bosses."""
    prof = get_boss_prep_profile(boss_id)
    if not prof:
        return 0.0
    delta = float(prof.get("rest_hp_pct_delta") or 0.0)
    act_rel_floor = compute_act_relative_floor(cur_floor)
    if boss_ahead or act_rel_floor >= 12:
        return delta
    if act_rel_floor >= 8:
        return round(delta * 0.5, 3)
    return 0.0


def evaluate_knowledge_demon_curse_choice(
    cards: List[Dict[str, Any]],
    player: Optional[Dict[str, Any]] = None,
    deck: Optional[List[Dict[str, Any]]] = None,
    enemies: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Evaluates Knowledge Demon's Curse of Knowledge two-option debuff popup:
      Set 1: Disintegration (6 EOT dmg) vs Mind Rot (-1 draw/turn)
      Set 2: Disintegration (7 EOT dmg) vs Sloth (max 3 cards/turn)
      Set 3: Disintegration (8 EOT dmg) vs Waste Away (-1 energy/turn)
    Returns scores and a concrete recommendation tailored to player HP/deck/enemy HP.
    """
    cards = [c for c in (cards or []) if isinstance(c, dict)]
    kd_ids = {"DISINTEGRATION", "MIND_ROT", "SLOTH", "WASTE_AWAY"}
    norm_ids = [
        str(c.get("id") or "").upper().replace("CARD.", "").strip()
        for c in cards
    ]
    if not cards or not any(nid in kd_ids for nid in norm_ids):
        return {"is_curse_of_knowledge": False, "scores": {}, "recommended_id": None, "reason": ""}

    player = player or {}
    deck_list = list(deck or player.get("deck") or [])
    hp = int(player.get("hp") or 60)
    max_hp = max(1, int(player.get("max_hp") or 75))
    hp_pct = hp / max_hp
    base_energy = int(player.get("max_energy") or player.get("energy") or 3)

    # Summarize deck tempo/draw/block structure
    numeric_costs: List[int] = []
    zero_cost_cnt = 0
    draw_cnt = 0
    energy_cnt = 0
    block_cnt = 0
    for dc in deck_list:
        if not isinstance(dc, dict):
            continue
        rc = str(dc.get("cost", "1")).strip().upper()
        if rc.isdigit():
            cv = int(rc)
            numeric_costs.append(cv)
            if cv == 0:
                zero_cost_cnt += 1
        dd = str(dc.get("description") or "").lower()
        if "draw" in dd:
            draw_cnt += 1
        if "energy" in dd or "_energy_icon" in dd:
            energy_cnt += 1
        if "block" in dd or str(dc.get("id") or "").upper().startswith("DEFEND"):
            block_cnt += 1
    avg_cost = (sum(numeric_costs) / len(numeric_costs)) if numeric_costs else 1.1

    # Existing Disintegration stacks & enemy remaining HP
    cur_disint = 0
    has_pyramid = False
    has_pocketwatch = False
    for st in (player.get("status") or player.get("statuses") or player.get("powers") or []):
        if isinstance(st, dict) and "DISINTEGRATION" in str(st.get("id") or st.get("name") or "").upper():
            cur_disint = max(cur_disint, int(st.get("amount") or 0))
    for rel in (player.get("relics") or []):
        rtxt = str(rel.get("id") or rel.get("name") if isinstance(rel, dict) else rel).upper()
        if "RUNIC_PYRAMID" in rtxt or "PYRAMID" in rtxt:
            has_pyramid = True
        if "POCKETWATCH" in rtxt:
            has_pocketwatch = True

    boss_hp = 379
    for en in (enemies or []):
        if isinstance(en, dict) and int(en.get("hp") or 0) > 0:
            if "KNOWLEDGE" in str(en.get("id") or en.get("name") or "").upper():
                boss_hp = int(en.get("hp") or 379)
                break
            boss_hp = max(boss_hp, int(en.get("hp") or 0))

    scores: Dict[str, float] = {}
    reasons: Dict[str, str] = {}
    for c, nid in zip(cards, norm_ids):
        cdesc = str(c.get("description") or "").lower()
        if nid == "DISINTEGRATION":
            m_d = re.search(r"(\d+)\s+damage", cdesc)
            add_dmg = int(m_d.group(1)) if m_d else 7
            # Disintegration stacks linearly and taxes every turn's block across the remaining fight horizon
            eot_after = cur_disint + add_dmg
            est_turns = max(2.0, min(10.0, boss_hp / 42.0))
            pen = -(add_dmg * (3.2 + 0.35 * est_turns) + cur_disint * 3.2)
            if hp_pct <= 0.55:
                pen -= 22.0
            if block_cnt <= 5:
                pen -= 15.0
            if boss_hp <= 110 and hp >= eot_after * 3:
                pen += 14.0  # short fight remaining: 2-3 turns of EOT dmg is manageable
            scores[nid] = round(pen, 1)
            reasons[nid] = f"每回合末受+{add_dmg}(总{eot_after})可格挡固伤; HP={hp}/{max_hp}, BossHP={boss_hp}, 预估{est_turns:.1f}回合"
        elif nid == "MIND_ROT":
            # Draw 1 fewer card/turn: mild if we have Pyramid, Pocketwatch, or >=3 draw cards
            pen = -24.0
            if has_pyramid or has_pocketwatch:
                pen += 14.0
            if draw_cnt >= 3:
                pen += 8.0
            elif draw_cnt == 0:
                pen -= 8.0
            scores[nid] = round(pen, 1)
            reasons[nid] = f"每回合少抽1牌(抽牌卡={draw_cnt}, avg_cost={avg_cost:.2f})"
        elif nid == "SLOTH":
            # Max 3 cards/turn: very safe for high avg_cost / Pocketwatch, devastating for 0-cost spam
            pen = -22.0
            if has_pocketwatch or avg_cost >= 1.25:
                pen += 12.0
            if zero_cost_cnt <= 2:
                pen += 6.0
            elif zero_cost_cnt >= 4:
                pen -= (zero_cost_cnt - 2) * 8.0
            if base_energy >= 4 and avg_cost <= 1.0:
                pen -= 12.0
            scores[nid] = round(pen, 1)
            reasons[nid] = f"每回合限打3牌(0费卡={zero_cost_cnt}, avg_cost={avg_cost:.2f})"
        elif nid == "WASTE_AWAY":
            # -1 energy/turn: punishing unless high energy gen/relics or low avg_cost
            pen = -30.0
            if base_energy >= 4 or energy_cnt >= 2:
                pen += 14.0
            elif avg_cost <= 0.95:
                pen += 8.0
            if avg_cost >= 1.35 and energy_cnt == 0:
                pen -= 12.0
            scores[nid] = round(pen, 1)
            reasons[nid] = f"每回合少1能量(基础能量={base_energy}, 产费卡={energy_cnt}, avg_cost={avg_cost:.2f})"
        else:
            scores[nid] = -50.0
            reasons[nid] = nid

    best_id = max(scores, key=lambda k: scores[k])
    return {
        "is_curse_of_knowledge": True,
        "scores": scores,
        "recommended_id": best_id,
        "reason": reasons.get(best_id, ""),
        "details": reasons,
    }


def is_torch_head_amalgam(enemy: Dict[str, Any]) -> bool:
    if not isinstance(enemy, dict):
        return False
    eid = _norm(enemy.get("entity_id") or enemy.get("id"))
    ename = _norm(enemy.get("name"))
    return "TORCH_HEAD_AMALGAM" in eid or "TORCH_HEAD" in eid or "TORCH_HEAD" in ename or "AMALGAM" in eid or "AMALGAM" in ename


def has_live_queen_boss(alive_enemies: Optional[List[Dict[str, Any]]]) -> bool:
    for oe in (alive_enemies or []):
        if not isinstance(oe, dict) or int(oe.get("hp") or 0) <= 0 or oe.get("is_dead"):
            continue
        oid = _norm(oe.get("entity_id") or oe.get("id"))
        oname = _norm(oe.get("name"))
        if "QUEEN" in oid or oname == "QUEEN":
            return True
    return False


def get_enemy_avoid_kill_penalty(enemy: Dict[str, Any], alive_enemies: Optional[List[Dict[str, Any]]] = None) -> float:
    if is_torch_head_amalgam(enemy) and has_live_queen_boss(alive_enemies):
        return 250.0
    return 0.0


def is_phantasmal_gardener(enemy: Dict[str, Any]) -> bool:
    if not isinstance(enemy, dict):
        return False
    eid = str(enemy.get("entity_id") or enemy.get("id") or "").lower()
    name = str(enemy.get("name") or "").lower()
    return "phantasmal_gardener" in eid or "phantasmal gardener" in name


def get_monster_combat_focus_bonus(
    enemy: Dict[str, Any],
    round_num: int = 1,
    alive_enemies: Optional[List[Dict[str, Any]]] = None,
) -> float:
    """
    Aggregates runtime focus bonuses across all monster mechanics.
    """
    bonus = float(enemy.get("focus_priority_bonus", 0.0))
    if is_thieving_hopper(enemy):
        bonus += get_hopper_combat_focus(enemy, round_num)
    if is_torch_head_amalgam(enemy) and has_live_queen_boss(alive_enemies):
        bonus -= 250.0
    # PhantasmalGardeners (4x26-32 HP, Skittish): each rotates into Buff (+3 Str), scaling its 1x3 multi-hit sharply.
    # Use a relative bonus above the lowest live Gardener so uniform Str stacks never saturate Beam's prio cap.
    if is_phantasmal_gardener(enemy) and alive_enemies and len(alive_enemies) > 1:
        def _raw_gardener_threat(en: Dict[str, Any]) -> float:
            s_amt = 0
            for st in (en.get("powers") or en.get("statuses") or en.get("status") or []):
                if isinstance(st, dict) and "STRENGTH" in str(st.get("id") or st.get("name") or "").upper():
                    s_amt += int(st.get("amount") or 0)
            if s_amt >= 2:
                return min(90.0, s_amt * 25.0)
            for intent in (en.get("intents") or []):
                if isinstance(intent, dict) and str(intent.get("type") or "").lower() == "buff":
                    return 55.0
            return 0.0

        live_g = [oe for oe in alive_enemies if is_phantasmal_gardener(oe)]
        if len(live_g) > 1:
            min_g = min(_raw_gardener_threat(oe) for oe in live_g)
            bonus += max(0.0, _raw_gardener_threat(enemy) - min_g)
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
        "STRANGLE",
        "THIEVING",
        "PERSONAL_HIVE",
        "STOCK",
        "IMPALED",
        "BURROWED",
        "STEAM_ERUPTION",
        "FLUTTER",
        "BACK_ATTACK_LEFT",
        "BACK_ATTACK_RIGHT",
        "CRAB_RAGE",
        "SANDPIT",
        "GALVANIC",
        "SLIPPERY",
        "SLOW",
        "IMBALANCED",
        "HATCH",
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
    for pref in ("ENEMY_", "MONSTER_", "BOSS_"):
        if norm_sid.startswith(pref) and norm_sid[len(pref):] in KNOWN_ENEMY_STATUS_IDS:
            return True
    for tok in KNOWN_ENEMY_STATUS_IDS:
        if norm_sid.startswith(tok + "_") and norm_sid[len(tok) + 1:].isdigit():
            return True
    return False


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


# === 6. ACT ENCOUNTER DISTRIBUTION MODEL & NEXT-TURN INTENT FORECAST ===
VERIFIED_MODEL_BUILD_ID = "v0.115.0"

ELITE_ENCOUNTER_PROFILES: Dict[str, Dict[str, Any]] = {
    "BYGONE_EFFIGY_ELITE": {
        "id": "BYGONE_EFFIGY_ELITE",
        "act": 1,
        "biome": "Overgrowth",
        "needs": ("burst", "heavy_block", "weak_str_down", "power_setup"),
        "summary": "BygoneEffigy(127-132HP): 开局Sleep可安全开能力与攒爆发；苏醒后Slow+力量成长+单段重击，需高防/虚弱与速杀",
    },
    "BYRDONIS_ELITE": {
        "id": "BYRDONIS_ELITE",
        "act": 1,
        "biome": "Overgrowth",
        "needs": ("burst", "weak_str_down", "heavy_block"),
        "summary": "Byrdonis(81-90HP): Territorial叠力+Peck多段/Swoop重击；需高DPS竞速与虚弱/减力",
    },
    "PHROG_PARASITE_ELITE": {
        "id": "PHROG_PARASITE_ELITE",
        "act": 1,
        "biome": "Overgrowth",
        "needs": ("aoe", "burst", "status_resilience", "weak_str_down"),
        "summary": "PhrogParasite(61-68HP)+Wrigglers(17-22HP): Infested塞状态牌+多怪协同攻击；需AOE清场与爆发",
    },
    "PHANTASMAL_GARDENERS_ELITE": {
        "id": "PHANTASMAL_GARDENERS_ELITE",
        "act": 1,
        "biome": "Underdocks",
        "needs": ("aoe", "burst", "weak_str_down"),
        "summary": "PhantasmalGardeners(4x26-32HP): Skittish受击叠甲+群体叠力多段；需强AOE或高单段速清减员",
    },
    "SKULKING_COLONY_ELITE": {
        "id": "SKULKING_COLONY_ELITE",
        "act": 1,
        "biome": "Underdocks",
        "needs": ("multi_hit", "heavy_block", "weak_str_down", "poison_or_doom"),
        "summary": "SkulkingColony(75-80HP): HardenedShell限伤+叠力多段穿刺；需多段/Dot剥壳与高防/减力",
    },
    "TERROR_EEL_ELITE": {
        "id": "TERROR_EEL_ELITE",
        "act": 1,
        "biome": "Underdocks",
        "needs": ("heavy_block", "weak_str_down", "burst"),
        "summary": "TerrorEel(140-150HP): Shriek易伤+Vigor蓄力+Thrash多段重击；需大额单卡防与虚弱/减力",
    },
    "DECIMILLIPEDE_ELITE": {
        "id": "DECIMILLIPEDE_ELITE",
        "act": 2,
        "biome": "Hive",
        "needs": ("aoe", "sustained_block", "scaling"),
        "summary": "Decimillipede(三段Reattach): 单段击杀会复活，需AOE压血同步收割+持久格挡",
    },
    "ENTOMANCER_ELITE": {
        "id": "ENTOMANCER_ELITE",
        "act": 2,
        "biome": "Hive",
        "needs": ("heavy_block", "weak_str_down", "burst"),
        "summary": "Entomancer(145-165HP): PersonalHive攻击塞Dazed+Bees多段+Spear重击；忌无效高频刮痧，需高单发与厚防",
    },
    "INFESTED_PRISMS_ELITE": {
        "id": "INFESTED_PRISMS_ELITE",
        "act": 2,
        "biome": "Hive",
        "needs": ("heavy_block", "weak_str_down", "burst", "scaling"),
        "summary": "InfestedPrism(161-171HP): VitalSpark+Vulnerable+Whirlwind多段爆发；需高防/虚弱与中速击杀",
    },
    "KNIGHTS_ELITE": {
        "id": "KNIGHTS_ELITE",
        "act": 3,
        "biome": "Glory",
        "needs": ("aoe", "sustained_block", "weak_str_down", "burst"),
        "summary": "Knights(Flail+Spectral+Magi三骑士): Hex/Dampen干扰+叠甲+合力多段输出；需AOE/速点SpectralKnight与持续格挡",
    },
    "MECHA_KNIGHT_ELITE": {
        "id": "MECHA_KNIGHT_ELITE",
        "act": 3,
        "biome": "Glory",
        "needs": ("heavy_block", "status_resilience", "artifact_strip", "weak_str_down", "scaling"),
        "summary": "MechaKnight(300-320HP): Artifact+力量成长+Flamethrower塞状态+高伤重斩；需厚防、剥Artifact后上弱与稳健成长",
    },
    "SOUL_NEXUS_ELITE": {
        "id": "SOUL_NEXUS_ELITE",
        "act": 3,
        "biome": "Glory",
        "needs": ("sustained_block", "weak_str_down", "scaling", "burst"),
        "summary": "SoulNexus(234-254HP): Vulnerable/Weak双重减益+Maelstrom多段+DrainLife；需高防/减力与足额输出",
    },
}


def get_elite_encounter_profile(enc_id: str) -> Optional[Dict[str, Any]]:
    """Resolves a normalized STS2 Elite encounter profile from encounter ID."""
    eid = _norm(enc_id)
    if not eid:
        return None
    if eid in ELITE_ENCOUNTER_PROFILES:
        return ELITE_ENCOUNTER_PROFILES[eid]
    if f"{eid}_ELITE" in ELITE_ENCOUNTER_PROFILES:
        return ELITE_ENCOUNTER_PROFILES[f"{eid}_ELITE"]
    for key, prof in ELITE_ENCOUNTER_PROFILES.items():
        stem = key[:-6] if key.endswith("_ELITE") else key
        if stem in eid:
            return prof
    return None


def _normalize_pool_entries(raw_entries: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in (raw_entries or []):
        if isinstance(item, str):
            eid = _norm(item)
            tags: List[str] = []
            monsters: List[str] = []
        elif isinstance(item, dict):
            eid = _norm(item.get("id") or item.get("encounter_id"))
            tags = [str(t).strip() for t in (item.get("tags") or []) if str(t).strip()]
            monsters = [_norm(m) for m in (item.get("monsters") or []) if _norm(m)]
        else:
            continue
        if not eid or eid in seen:
            continue
        seen.add(eid)
        out.append({"id": eid, "tags": tags, "monsters": monsters})
    return out


def _simulate_grabbag_posterior(
    pool_entries: List[Dict[str, Any]],
    history_ids: List[str],
    last_encounter_id: Optional[str] = None,
    last_encounter_tags: Optional[set] = None,
) -> List[Dict[str, Any]]:
    """
    Models STS2's ActModel.GenerateRooms GrabBag-without-replacement +
    AddWithoutRepeatingTags rule to compute exact posterior probabilities
    for the next encounter drawn from `pool_entries`.
    """
    if not pool_entries:
        return []

    all_ids = [e["id"] for e in pool_entries]
    entry_by_id = {e["id"]: e for e in pool_entries}
    bag = list(all_ids)

    for raw_hid in (history_ids or []):
        hid = _norm(raw_hid)
        if not hid:
            continue
        if not bag:
            bag = list(all_ids)
        if hid in bag:
            bag.remove(hid)
        if not bag:
            bag = list(all_ids)

    if not bag:
        bag = list(all_ids)

    last_id = _norm(last_encounter_id) if last_encounter_id else ""
    last_tags = set(last_encounter_tags or ())

    filtered = []
    for cand_id in bag:
        entry = entry_by_id[cand_id]
        cand_tags = set(entry.get("tags") or ())
        if last_id and cand_id == last_id:
            continue
        if last_tags and not cand_tags.isdisjoint(last_tags):
            continue
        filtered.append(cand_id)

    active = filtered if filtered else bag
    prob = 1.0 / len(active)
    results: List[Dict[str, Any]] = []
    for cand_id in active:
        entry = entry_by_id[cand_id]
        results.append(
            {
                "id": cand_id,
                "prob": round(prob, 4),
                "tags": list(entry.get("tags") or []),
                "monsters": list(entry.get("monsters") or []),
            }
        )
    results.sort(key=lambda x: (-x["prob"], x["id"]))
    return results


def compute_act_encounter_distribution(
    act_model: Optional[Dict[str, Any]],
    build_id: str = "",
) -> Optional[Dict[str, Any]]:
    """
    Computes exact conditional encounter distributions (normal weak/regular + elite)
    from `run.act_encounter_model` and checks build_id / unknown-encounter drift.
    """
    if not isinstance(act_model, dict) or not act_model:
        return None

    act_id = _norm(act_model.get("act_id") or act_model.get("id"))
    pools = act_model.get("pools") or {}
    weak_pool = _normalize_pool_entries(pools.get("weak"))
    regular_pool = _normalize_pool_entries(pools.get("regular"))
    elite_pool = _normalize_pool_entries(pools.get("elite"))
    boss_pool = _normalize_pool_entries(pools.get("boss"))
    if not (weak_pool or regular_pool or elite_pool):
        return None

    history = act_model.get("history") or {}
    normal_hist = [_norm(x) for x in (history.get("normal_encounters") or []) if _norm(x)]
    elite_hist = [_norm(x) for x in (history.get("elite_encounters") or []) if _norm(x)]

    weak_count = int(act_model.get("number_of_weak_encounters") or (2 if act_id in ("HIVE", "GLORY") else 3))
    weak_count = max(0, weak_count)

    all_norm_by_id = {e["id"]: e for e in (weak_pool + regular_pool)}
    last_norm_id = normal_hist[-1] if normal_hist else None
    last_norm_tags = set(all_norm_by_id.get(last_norm_id or "", {}).get("tags") or ())

    if len(normal_hist) < weak_count and weak_pool:
        normal_phase = "weak"
        weak_remaining = weak_count - len(normal_hist)
        next_normal = _simulate_grabbag_posterior(
            weak_pool,
            normal_hist,
            last_encounter_id=last_norm_id,
            last_encounter_tags=last_norm_tags,
        )
    else:
        normal_phase = "regular"
        weak_remaining = 0
        reg_hist = normal_hist[weak_count:]
        next_normal = _simulate_grabbag_posterior(
            regular_pool or weak_pool,
            reg_hist,
            last_encounter_id=last_norm_id,
            last_encounter_tags=last_norm_tags,
        )

    elite_by_id = {e["id"]: e for e in elite_pool}
    last_elite_id = elite_hist[-1] if elite_hist else None
    last_elite_tags = set(elite_by_id.get(last_elite_id or "", {}).get("tags") or ())
    raw_elites = _simulate_grabbag_posterior(
        elite_pool,
        elite_hist,
        last_encounter_id=last_elite_id,
        last_encounter_tags=last_elite_tags,
    )

    next_elites: List[Dict[str, Any]] = []
    need_weights: Dict[str, float] = {}
    for item in raw_elites:
        prof = get_elite_encounter_profile(item["id"])
        needs = list(prof.get("needs") or ()) if prof else []
        summary = str(prof.get("summary") or "") if prof else ""
        for tag in needs:
            need_weights[tag] = round(need_weights.get(tag, 0.0) + float(item["prob"]), 4)
        next_elites.append(
            {
                "id": item["id"],
                "prob": item["prob"],
                "tags": item["tags"],
                "monsters": item["monsters"],
                "needs": needs,
                "summary": summary,
            }
        )

    sorted_needs = dict(sorted(need_weights.items(), key=lambda kv: (-kv[1], kv[0])))

    warnings: List[str] = []
    cur_build = str(build_id or "").strip()
    if cur_build and VERIFIED_MODEL_BUILD_ID and cur_build != VERIFIED_MODEL_BUILD_ID:
        warnings.append(
            f"build_id mismatch ({cur_build} != verified {VERIFIED_MODEL_BUILD_ID}); encounter/monster priors may need re-verification"
        )
    for ep in elite_pool:
        if get_elite_encounter_profile(ep["id"]) is None:
            warnings.append(f"uncalibrated_elite_encounter:{ep['id']}")
    for bp in boss_pool:
        if get_boss_prep_profile(bp["id"]) is None:
            warnings.append(f"uncalibrated_boss_encounter:{bp['id']}")

    return {
        "act_id": act_id,
        "act_title": str(act_model.get("act_title") or act_id),
        "number_of_weak_encounters": weak_count,
        "normal_fought": len(normal_hist),
        "elites_fought": len(elite_hist),
        "normal_phase": normal_phase,
        "weak_remaining": weak_remaining,
        "next_normal_candidates": next_normal,
        "next_elite_candidates": next_elites,
        "boss_pool": boss_pool,
        "dominant_elite_needs": sorted_needs,
        "model_warnings": warnings,
    }


def compile_upcoming_pool_profile(
    act_model: Optional[Dict[str, Any]],
    build_id: str = "",
    elites_ahead: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """
    Compiles a low-token conditional distribution summary of upcoming Act encounters
    for route_context, card drafting, shop decisions, and Agent yields.
    """
    dist = compute_act_encounter_distribution(act_model, build_id=build_id)
    if not dist:
        return None

    tag_weights: Dict[str, float] = {}
    for nc in dist.get("next_normal_candidates") or []:
        p = float(nc.get("prob") or 0.0)
        for t in (nc.get("tags") or []):
            tag_weights[t] = round(tag_weights.get(t, 0.0) + p, 3)
    top_tags = [
        {"tag": k, "prob": v}
        for k, v in sorted(tag_weights.items(), key=lambda kv: (-kv[1], kv[0]))[:4]
    ]

    profile: Dict[str, Any] = {
        "act_id": dist["act_id"],
        "normal_phase": dist["normal_phase"],
        "weak_remaining": dist["weak_remaining"],
        "normal_fought": dist["normal_fought"],
        "elites_fought": dist["elites_fought"],
        "next_normal_sample_count": len(dist.get("next_normal_candidates") or []),
        "next_normal_top_tags": top_tags,
        "next_elite_candidates": [
            {
                "id": ec["id"],
                "prob": ec["prob"],
                "needs": ec["needs"],
                "summary": ec["summary"],
            }
            for ec in (dist.get("next_elite_candidates") or [])
        ],
        "dominant_elite_needs": dist.get("dominant_elite_needs") or {},
    }
    if elites_ahead is not None:
        profile["elites_ahead"] = max(0, int(elites_ahead))
    if dist.get("model_warnings"):
        profile["model_warnings"] = list(dist["model_warnings"])
    return profile


def summarize_enemy_next_turn_forecast(enemy: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Normalizes `enemy['next_turn_forecast']` exposed by STS2_MCP."""
    if not isinstance(enemy, dict):
        return None
    raw = enemy.get("next_turn_forecast")
    if not isinstance(raw, dict):
        return None

    def _clean_moves(items: Any, limit: int) -> List[Dict[str, Any]]:
        cleaned: List[Dict[str, Any]] = []
        for mv in (items or [])[:limit]:
            if not isinstance(mv, dict):
                continue
            entry: Dict[str, Any] = {
                "move_id": str(mv.get("move_id") or ""),
                "prob": round(float(mv.get("prob") or 0.0), 4),
                "total_damage": max(0, int(mv.get("total_damage") or 0)),
                "repeats": max(0, int(mv.get("repeats") or 0)),
                "intent_types": [str(t) for t in (mv.get("intent_types") or []) if t],
            }
            if mv.get("conditional"):
                entry["conditional"] = True
            slim_intents = []
            for it in (mv.get("intents") or []):
                if not isinstance(it, dict):
                    continue
                si: Dict[str, Any] = {"type": str(it.get("type") or "")}
                if it.get("label"):
                    si["label"] = str(it["label"])
                if it.get("single_damage") is not None:
                    si["single_damage"] = int(it["single_damage"])
                if it.get("repeats") is not None:
                    si["repeats"] = int(it["repeats"])
                if it.get("card_count") is not None:
                    si["card_count"] = int(it["card_count"])
                slim_intents.append(si)
            if slim_intents:
                entry["intents"] = slim_intents
            cleaned.append(entry)
        return cleaned

    moves = _clean_moves(raw.get("moves"), 6)
    cond_alts = _clean_moves(raw.get("conditional_alternatives"), 4)
    if not moves and not cond_alts:
        return None

    out: Dict[str, Any] = {
        "current_move_id": str(raw.get("current_move_id") or ""),
        "expected_damage": round(float(raw.get("expected_damage") or 0.0), 1),
        "max_damage": max(0, int(raw.get("max_damage") or 0)),
        "min_damage": max(0, int(raw.get("min_damage") or 0)),
        "attack_prob": round(max(0.0, min(1.0, float(raw.get("attack_prob") or 0.0))), 3),
        "has_conditional_branch": bool(raw.get("has_conditional_branch", False)),
        "moves": moves,
    }
    if raw.get("move_history"):
        out["move_history"] = [str(m) for m in (raw.get("move_history") or [])[-8:]]
    if cond_alts:
        out["conditional_alternatives"] = cond_alts
    return out


def get_upcoming_pool_draft_bonus(
    card: Dict[str, Any],
    pool_profile: Optional[Dict[str, Any]],
    cur_floor: int = 1,
    elites_ahead: int = 1,
) -> float:
    """
    Lightweight draft bonus (capped at <= 8.0) reflecting conditional upcoming
    Elite mechanics and weak->regular pool transition urgency.
    """
    if not isinstance(pool_profile, dict) or not isinstance(card, dict):
        return 0.0

    desc = str(card.get("description") or "").lower()
    cname = str(card.get("name") or "").lower()
    ctype = str(card.get("type") or "").title()
    raw_cost = str(card.get("cost", "1")).strip().upper()
    cost_val = 2 if raw_cost == "X" else (int(raw_cost) if raw_cost.isdigit() else 1)

    blk_match = re.search(r"gain\s+(\d+)\s+block", desc)
    block_val = int(blk_match.group(1)) if blk_match else 0
    dmg_match = re.search(r"deal\s+(\d+)\s+damage", desc)
    dmg_val = int(dmg_match.group(1)) if dmg_match else 0
    has_weak_or_str_down = any(w in desc for w in ["weak", "lose strength", "strength down"])
    has_multi_hit = bool(re.search(r"(?:\d+\s+times|twice|two times|three times)", desc))
    has_aoe = ("all enemies" in desc) or (str(card.get("target_type") or "") == "AllEnemies")
    has_cleanse = any(w in desc or w in cname for w in ["discard", "exhaust", "purity", "cleanse"])

    bonus = 0.0
    needs = pool_profile.get("dominant_elite_needs") or {}
    if elites_ahead > 0 and isinstance(needs, dict):
        if has_aoe and needs.get("aoe", 0.0) > 0:
            bonus += 7.5 * float(needs["aoe"])
        if has_weak_or_str_down and needs.get("weak_str_down", 0.0) > 0:
            bonus += 5.5 * float(needs["weak_str_down"])
        if (block_val >= 11 or ("block" in desc and ctype == "Power")) and (
            needs.get("heavy_block", 0.0) > 0 or needs.get("sustained_block", 0.0) > 0
        ):
            w_blk = max(float(needs.get("heavy_block", 0.0)), float(needs.get("sustained_block", 0.0)))
            bonus += 5.5 * w_blk
        if (has_multi_hit or "poison" in desc or "doom" in desc) and needs.get("multi_hit", 0.0) > 0:
            bonus += 6.0 * float(needs["multi_hit"])
        if (dmg_val >= 12 and cost_val <= 2 or "vulnerable" in desc) and needs.get("burst", 0.0) > 0:
            bonus += 4.5 * float(needs["burst"])
        if has_cleanse and needs.get("status_resilience", 0.0) > 0:
            bonus += 4.0 * float(needs["status_resilience"])

    if pool_profile.get("normal_phase") == "weak" and int(pool_profile.get("weak_remaining") or 0) <= 1:
        if ctype == "Attack" and dmg_val >= 10 and cost_val <= 2:
            bonus += 2.5

    if cur_floor <= 1:
        bonus *= 0.65
    return round(min(8.0, bonus), 2)


def get_upcoming_pool_potion_bonus(
    potion: Dict[str, Any],
    pool_profile: Optional[Dict[str, Any]],
    elites_ahead: int = 1,
) -> float:
    """
    Lightweight shop potion bonus (capped at <= 8.0) aligned with remaining
    Act Elite conditional needs.
    """
    if elites_ahead <= 0 or not isinstance(pool_profile, dict) or not isinstance(potion, dict):
        return 0.0
    needs = pool_profile.get("dominant_elite_needs") or {}
    if not isinstance(needs, dict) or not needs:
        return 0.0

    pdesc = str(potion.get("potion_description") or potion.get("description") or "").lower()
    pname = str(potion.get("potion_name") or potion.get("name") or potion.get("id") or "").lower()
    text = f"{pname} {pdesc}"

    bonus = 0.0
    if "all enemies" in text and needs.get("aoe", 0.0) > 0:
        bonus += 7.0 * float(needs["aoe"])
    if ("block" in text or "armor" in text or "dexterity" in text) and (
        needs.get("heavy_block", 0.0) > 0 or needs.get("sustained_block", 0.0) > 0
    ):
        w_blk = max(float(needs.get("heavy_block", 0.0)), float(needs.get("sustained_block", 0.0)))
        bonus += 6.0 * w_blk
    if "weak" in text and needs.get("weak_str_down", 0.0) > 0:
        bonus += 6.0 * float(needs["weak_str_down"])
    if ("strength" in text or "vulnerable" in text) and needs.get("burst", 0.0) > 0:
        bonus += 5.0 * float(needs["burst"])
    if "poison" in text and needs.get("poison_or_doom", 0.0) > 0:
        bonus += 5.5 * float(needs["poison_or_doom"])
    return round(min(8.0, bonus), 2)


def resolve_upcoming_pool_profile(
    state: Optional[Dict[str, Any]] = None,
    run_hist: Optional[Dict[str, Any]] = None,
    elites_ahead: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """
    Resolves `upcoming_pool_profile` from live `state.run.act_encounter_model` or
    cached `run_hist`, compiling it on demand without duplicating fallback logic.
    """
    state = state if isinstance(state, dict) else {}
    run_hist = run_hist if isinstance(run_hist, dict) else {}
    run_data = state.get("run") or {}
    act_model = run_data.get("act_encounter_model") or run_hist.get("act_encounter_model")
    build_id = str(run_data.get("build_id") or run_hist.get("game_version") or "")
    if isinstance(act_model, dict):
        compiled = compile_upcoming_pool_profile(act_model, build_id=build_id, elites_ahead=elites_ahead)
        if compiled is not None:
            return compiled
    cached = run_hist.get("upcoming_pool_profile")
    if isinstance(cached, dict):
        return dict(cached)
    rc = state.get("route_context") or run_hist.get("route_context") or {}
    if isinstance(rc, dict) and isinstance(rc.get("upcoming_pool_profile"), dict):
        return dict(rc["upcoming_pool_profile"])
    return None


def resolve_risk_gate_pool_profile(
    state: Optional[Dict[str, Any]] = None,
    run_hist: Optional[Dict[str, Any]] = None,
    base_pool: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Builds a Risk Gate encounter-pool dict containing concrete candidate encounters
    (`next_normal_candidates`, `next_elite_candidates` with `tags`/`monsters`, `boss_pool`,
    `act_boss`/`act_bosses`, `normal_phase`) without bloating Agent-yield `upcoming_pool_profile`.
    """
    state = state if isinstance(state, dict) else {}
    run_hist = run_hist if isinstance(run_hist, dict) else {}
    run_data = state.get("run") or {}
    pool: Dict[str, Any] = dict(base_pool) if isinstance(base_pool, dict) else {}
    if not pool:
        resolved = resolve_upcoming_pool_profile(state, run_hist)
        if isinstance(resolved, dict):
            pool = dict(resolved)

    act_model = run_data.get("act_encounter_model") or run_hist.get("act_encounter_model")
    build_id = str(run_data.get("build_id") or run_hist.get("game_version") or "")
    if isinstance(act_model, dict):
        dist = compute_act_encounter_distribution(act_model, build_id=build_id)
        if isinstance(dist, dict):
            pool.setdefault("act_id", dist["act_id"])
            pool["normal_phase"] = dist["normal_phase"]
            pool["weak_remaining"] = dist["weak_remaining"]
            if dist.get("next_normal_candidates") and not (pool.get("normal_pool") or pool.get("monster_pool")):
                pool["next_normal_candidates"] = list(dist["next_normal_candidates"])
            if dist.get("next_elite_candidates") and not (pool.get("elite_pool") or pool.get("remaining_elites")):
                pool["next_elite_candidates"] = list(dist["next_elite_candidates"])
            if dist.get("boss_pool") and not pool.get("boss_pool"):
                pool["boss_pool"] = list(dist["boss_pool"])

    map_data = state.get("map") if isinstance(state.get("map"), dict) else {}
    boss_info = map_data.get("boss") if isinstance(map_data.get("boss"), dict) else {}
    act_boss = _norm(boss_info.get("id") or run_hist.get("act_boss") or pool.get("act_boss") or "")
    if act_boss and not pool.get("act_boss"):
        pool["act_boss"] = act_boss
    if not pool.get("act_bosses"):
        bosses_raw = map_data.get("bosses") or run_hist.get("act_bosses") or []
        bosses_norm = [_norm(b) for b in bosses_raw if _norm(b)]
        if bosses_norm:
            pool["act_bosses"] = bosses_norm
    return pool or None

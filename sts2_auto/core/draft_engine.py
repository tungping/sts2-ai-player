import os
import re
from ..config import is_status_or_curse_id
from ..state import run_history, get_current_deck, get_wiki_card
from ..adaptive import (
    get_macro_param,
    normalize_char_key,
)
from ..profiles import get_profile
from . import monster_engine
from .semantic_sieve import sieve_card_text, diff_card_upgrade

# Static expected role map for zero-latency rework detection when a game patch changes a known card's core purpose
STATIC_EXPECTED_ROLES = {
    "STORM": "Power",
    "SUBROUTINE": "Power",
    "ECHO_FORM": "Power",
    "CORRUPTION": "Power",
    "BIASED_COGNITION": "Power",
    "DEFRAGMENT": "orb",
    "CAPACITOR": "orb",
    "GLACIER": "block",
    "CHARGE_BATTERY": "block",
    "BOOT_SEQUENCE": "block",
    "IMPERVIOUS": "block",
    "FLAME_BARRIER": "block",
    "SHRUG_IT_OFF": "block",
    "LEG_SWEEP": "block",
    "BLUR": "block",
    "BACKFLIP": "block",
    "FOOTWORK": "Power",
    "ACCURACY": "Power",
    "WRAITH_FORM": "Power",
    "NOXIOUS_FUMES": "poison",
    "DEADLY_POISON": "poison",
    "BOUNCING_FLASK": "poison",
    "BUBBLE_BUBBLE": "poison",
    "ACCELERANT": "poison",
    "REFLEX": "sly",
    "TACTICIAN": "sly",
    "VENERATE": "star_gen",
    "GLOW": "star_gen",
    "HIDDEN_CACHE": "star_gen",
    "CONVERGENCE": "star_gen",
    "QUASAR": "star_spend",
    "ASTRAL_PULSE": "star_spend",
    "GAMMA_BLAST": "star_spend",
    "FALLING_STAR": "star_spend",
}


def get_card_energy_cost(card, current_energy=0):
    cost_str = str(card.get("cost", "1")).strip().upper()
    if cost_str == "X":
        return max(0, current_energy)
    if cost_str.isdigit():
        return int(cost_str)
    return 0


def get_card_star_cost(card):
    sc = card.get("star_cost")
    if sc is not None and str(sc).strip().isdigit():
        return int(str(sc).strip())
    return 0


def get_card_replay_count(card):
    """
    Returns the number of extra Replay triggers on `card` (0 if none, >=1 if enchanted with Spiral/Glam or granted Replay).
    A card with replay_count == N executes (1 + N) times for a single cost!
    """
    if not isinstance(card, dict):
        return 0
    desc = str(card.get("description") or "").lower()
    live_card = card.get("can_play") is not None
    enc = card.get("enchantment")
    has_glam_enc = False
    if isinstance(enc, dict):
        enc_id = str(enc.get("id", "")).upper()
        has_glam_enc = "GLAM" in enc_id
        if "SPIRAL" in enc_id or "REPLAY" in enc_id or (has_glam_enc and (not live_card or "replay" in desc)):
            return max(1, int(enc.get("amount") or 1))
    elif isinstance(enc, str):
        enc_up = enc.upper()
        has_glam_enc = "GLAM" in enc_up
        if "SPIRAL" in enc_up or "REPLAY" in enc_up or (has_glam_enc and (not live_card or "replay" in desc)):
            return 1
    _grants_replay_to_other = (
        "add replay" in desc
        or "gains replay" in desc
        or "without replay" in desc
    )
    if not _grants_replay_to_other:
        for kw in (card.get("keywords") or []):
            kname = str(kw.get("name", "") if isinstance(kw, dict) else kw).lower()
            if "replay" in kname or "spiral" in kname:
                if has_glam_enc and "replay" in kname and "spiral" not in kname and live_card and "replay" not in desc:
                    continue
                m_k = re.search(r"(\d+)", kname)
                return int(m_k.group(1)) if m_k else 1

    if "replay" in desc and not _grants_replay_to_other:
        m_r = re.search(r"replay\s+(\d+)", desc)
        return int(m_r.group(1)) if m_r else 1
    return 0


def get_card_enchantment_bonus(card):
    """
    Evaluates the extra value conferred by an Enchantment or Replay modifier on `card`.
    """
    if not isinstance(card, dict):
        return 0.0
    replay_cnt = get_card_replay_count(card)
    bonus = 0.0
    if replay_cnt > 0:
        bonus += 55.0 * replay_cnt
    enc = card.get("enchantment")
    enc_id = str(enc.get("id", "") if isinstance(enc, dict) else (enc or "")).upper()
    if enc_id and "SPIRAL" not in enc_id and "GLAM" not in enc_id:
        if any(k in enc_id for k in ["SHARP", "NIMBLE", "SWIFT", "ADROIT", "SOWN", "MOMENTUM", "VIGOROUS", "IMBUED", "STEADY", "ROYALLY_APPROVED", "CLONE", "INSTINCT", "SOULS_POWER"]):
            bonus += 24.0
        elif "CORRUPTED" not in enc_id and "GOOPY" not in enc_id:
            bonus += 14.0
    return bonus

def is_osty_attack(card):
    cid = card.get("id", "").upper().replace("CARD.", "").strip()
    desc = (card.get("description") or "").lower()
    return ("osty deals" in desc) or cid in [
        "SIC_EM", "POKE", "SNAP", "FETCH", "UNLEASH", "HIGH_FIVE", "FLATTEN", "RATTLE", "SQUEEZE",
    ]


def is_block_card(card):
    if card.get("type") == "Power":
        return False
    cid = card.get("id", "").upper()
    name = card.get("name", "").lower()
    desc = card.get("description", "").lower()
    # Dynamic text check first so reworked cards that lost Block are never misclassified as block cards!
    if desc:
        if "if you draw a skill" in desc:
            return False
        has_block_gain = (
            ("block" in desc)
            and bool(
                re.search(r"\b(?:gain|apply)\s+(?:\d+|!b!|x)?\s*block\b", desc)
                or re.search(r"\b(?:\d+|!b!)\s+block\b", desc)
                or ("gain block" in desc)
                or ("block next turn" in desc)
                or ("block equal to" in desc)
                or ("double" in desc and "block" in desc)
            )
        )
        is_enemy_block_only = bool(
            ("enemy gains" in desc or "target's block" in desc or "enemy's block" in desc or "ignore block" in desc or "remove all block" in desc)
            and not has_block_gain
        )
        if not is_enemy_block_only and (
            ((has_block_gain and card.get("type") in ["Skill", "Attack"]) or ("summon " in desc and card.get("type") == "Skill"))
            and ("unblocked" not in desc or "THE_GAMBIT" in cid)
            and "next turn, summon" not in desc
        ):
            return True
        if not has_block_gain and ("summon " not in desc or card.get("type") != "Skill") and "shield" not in name and "defend" not in name:
            return False
    if any(k in cid for k in [
        "DEFEND", "DEFY", "CHARGE_BATTERY", "BOOT_SEQUENCE", "LEAP", "GLACIER",
        "IMPERVIOUS", "FLAME_BARRIER", "ENTRENCH", "DODGE_AND_ROLL", "LEG_SWEEP", "BLUR",
        "BACKFLIP", "DEFLECT", "GRAVE_WARDEN", "BODYGUARD", "ULTIMATE_DEFEND",
        "FINESSE", "TRUE_GRIT", "SHRUG_IT_OFF", "ARMAMENTS", "TAUNT", "COLOSSUS",
        "EVIL_EYE", "BLOOD_WALL", "IRON_WAVE", "DASH", "CLOAK_AND_DAGGER", "SURVIVOR",
        "ESCAPE_PLAN", "UNTOUCHABLE", "HOLOGRAM", "COMPACT", "GLASSWORK", "SHADOW_SHIELD",
        "BOOST_AWAY", "FIGHT_THROUGH", "GENETIC_ALGORITHM", "FISTICUFFS", "HAND_TRICK",
        "COSMIC_INDIFFERENCE", "CLOAK_OF_STARS", "REFLECT", "BULWARK", "PATTER",
        "PARTICLE_WALL", "GLITTERSTREAM", "GATHER_LIGHT", "MANIFEST_AUTHORITY",
        "DELAY", "PULL_AGGRO", "NEGATIVE_PULSE", "MELANCHOLY", "MIRAGE", "THE_GAMBIT"
    ]):
        return True
    if "defend" in name or "shield" in name:
        return True
    return False


def applies_vulnerable(card):
    cid = card.get("id", "").upper()
    desc = card.get("description", "").lower()
    if desc:
        return (
            not re.search(r"whenever\s+you\s+apply\s+vulnerable", desc)
            and bool(re.search(r"\bappl(?:y|ies)\b[^.;\n]*\bvulnerable\b|\bdouble\b[^.;\n]*\bvulnerable\b", desc))
        )
    return any(w in cid for w in [
        "BASH", "UPPERCUT", "THUNDERCLAP", "TREMBLE", "TAUNT", "MOLTEN_FIST",
        "EXPOSE", "DEBILITATE", "PUTREFY", "BEAM_CELL", "FEAR", "DOMINATE",
        "HIGH_FIVE", "FALLING_STAR", "GAMMA_BLAST", "KNOW_THY_PLACE"
    ])


def applies_weak_or_str_down(card):
    cid = card.get("id", "").upper()
    desc = card.get("description", "").lower()
    if desc:
        return bool(re.search(
            r"\bappl(?:y|ies)\b[^.;\n]*\bweak\b|\b(?:enemy|enemies)\s+loses?\s+(?:\d+|x)\s+strength\b|-\s*(?:\d+|x)\s+strength\b",
            desc,
        ))
    return any(w in cid for w in [
        "NEUTRALIZE", "LEG_SWEEP", "UPPERCUT", "MALAISE", "PIERCING_WAIL",
        "DARK_SHACKLES", "GO_FOR_THE_EYES", "FALLING_STAR", "KNOW_THY_PLACE",
        "ENFEEBLING_TOUCH", "PUTREFY", "CRUSH_UNDER", "DEFY", "HAZE",
        "SUCKER_PUNCH", "DEATHBRINGER", "NULL", "GAMMA_BLAST"
    ])


def _fallback_structural_card_score(c):
    """Fallback structural score when a card dict omits description (e.g., stub objects)."""
    cid = str(c.get("id") or "").upper().replace("CARD.", "").strip()
    cname = str(c.get("name") or "").strip()
    rarity = str(c.get("rarity") or "").strip()
    ctype = str(c.get("type") or "Skill")
    if cid.startswith("STRIKE_") or cname.replace("+", "") == "Strike":
        return 10.0
    if cid.startswith("DEFEND_") or cname.replace("+", "") == "Defend":
        return 15.0
    if cid in {"BASH", "NEUTRALIZE", "SURVIVOR", "ZAP", "DUALCAST", "VENERATE"}:
        return 40.0
    if cid in {"FALLING_STAR", "BODYGUARD", "UNLEASH"}:
        return 45.0
    if cid in {"APOTHEOSIS", "SCRAWL", "MASTER_OF_STRATEGY", "DARK_SHACKLES", "FLASH_OF_STEEL"}:
        return 88.0
    if cid in {"FISTICUFFS", "SEEKER_STRIKE", "ETERNAL_ARMOR", "PROLONG", "FINESSE", "SECRET_TECHNIQUE", "SECRET_WEAPON", "PANACHE", "PURITY"}:
        return 74.0
    if rarity == "Rare":
        return 78.0
    if rarity == "Uncommon":
        return 66.0
    if rarity == "Common":
        return 48.0 if ctype != "Power" else 58.0
    return 56.0


def evaluate_card_dynamic_semantics(c, arch=None, character=""):
    """
    Pure text + semantic-sieve card evaluator driving out-of-combat base scoring
    without static tier tables.
    """
    ctype = c.get("type", "Skill")
    if ctype in ["Status", "Curse"]:
        return -1000
    desc = (c.get("description") or "").lower()
    if not desc.strip():
        score = _fallback_structural_card_score(c)
        return round(score, 1)

    sieved = sieve_card_text(c, in_combat=False)
    atomic = sieved.get("atomic", {})
    cost = get_card_energy_cost(c, 3)
    cid_up = str(c.get("id") or "").upper().replace("CARD.", "").strip()
    is_x_star = str(c.get("star_cost", "")).strip().upper() == "X" or cid_up == "STARDUST"
    star_cost = 2 if is_x_star else get_card_star_cost(c)
    # Cards that permanently reduce their own cost each draw/turn (e.g. Melancholy, Kingly Kick)
    # effectively cost ~1 less over a combat. Single-play self-reductions (e.g. Up My Sleeve:
    # "Reduce this card's cost by 1" after paying printed 2 cost once) still brick early Act 1 hands.
    if cost >= 2 and (
        "reduce its cost" in desc
        or cid_up in ("MELANCHOLY", "KINGLY_KICK")
    ):
        eff_cost = max(1.0, (cost - 1.0) + 0.55 * star_cost)
    elif cost >= 2 and "reduce this card's cost" in desc:
        eff_cost = max(1.0, (cost - 0.35) + 0.55 * star_cost)
    else:
        eff_cost = max(0.6, cost + 0.55 * star_cost)
    util_denom = max(0.75, 0.55 + 0.45 * cost + 0.28 * star_cost)
    scaling_denom = max(0.80, 0.55 + 0.45 * cost + 0.30 * star_cost)

    score = 42.0
    rarity = c.get("rarity", "")
    if rarity == "Rare":
        score += 14.0
    elif rarity == "Uncommon":
        score += 7.0

    draw_cnt = int(atomic.get("draw") or 0)
    e_gain = int(atomic.get("energy_gain") or 0)
    s_gain = int(atomic.get("star_gain") or 0)
    # Pure 0-cost filler without draw/energy/scaling pays draw-slot friction vs 0.6 raw divisor
    is_pure_zero_filler = (cost == 0 and star_cost == 0 and draw_cnt == 0 and e_gain == 0 and s_gain == 0 and ctype != "Power")
    atk_blk_eff_cost = 0.72 if is_pure_zero_filler else eff_cost

    dmg = int(atomic.get("damage") or 0)
    osty_dmg = int(atomic.get("osty_damage") or 0)
    if dmg > 0 or osty_dmg > 0:
        hits = max(1, int(atomic.get("hits") or 1))
        effective_hits = hits if not atomic.get("x_times") else (2.5 if is_x_star else 3)
        total_dmg = dmg * effective_hits + osty_dmg
        if atomic.get("is_aoe") or atomic.get("aoe_damage"):
            total_dmg *= 1.45
        score += (total_dmg / atk_blk_eff_cost) * 2.2

    blk = int(atomic.get("block") or 0)
    if blk > 0:
        score += (blk / atk_blk_eff_cost) * 2.1

    if draw_cnt > 0:
        eff_draw = float(draw_cnt)
        # Scrape discards all non-0-cost cards drawn: scale draw value by actual 0-cost density
        if "discard all cards drawn" in desc or cid_up == "SCRAPE":
            zero_cnt = int((arch or {}).get("zero_cost_cards", 0))
            tot_cnt = max(10, int((arch or {}).get("total_cards", 12)))
            zero_ratio = min(0.85, max(0.12, zero_cnt / float(tot_cnt)))
            eff_draw = draw_cnt * zero_ratio
        # Draw-then-discard (e.g. Acrobatics, Dagger Throw) yields net (draw - discard) cards unless discard synergy is online
        elif "discard" in desc and "discard pile" not in desc:
            has_disc_syn = bool(arch and "SILENT_DISCARD" in (arch.get("synergies") or ()))
            if not has_disc_syn:
                eff_draw = max(0.25, draw_cnt - 0.85)
        # Draw-then-put-on-top (e.g. Glimmer: Draw 3, put 1 on top of draw pile) yields net (draw - 1) cards
        elif "on top of your draw pile" in desc and draw_cnt >= 2:
            eff_draw = max(0.5, draw_cnt - 1.0)
        # 2+-cost pure draw (e.g. Prophesize: 2 cost Draw 6) bricks 3-energy Act 1 hands without energy gen
        if cost >= 2 and dmg == 0 and blk == 0 and e_gain == 0:
            has_e_gen = int((arch or {}).get("energy_gen_cards", 0)) >= 2
            if not has_e_gen:
                eff_draw = min(eff_draw, 2.5)
        score += (eff_draw * 10.5) / max(0.85, 0.65 + 0.40 * cost + 0.25 * star_cost)

    if e_gain > 0:
        turn_cost_delta = int(atomic.get("turn_cost_delta") or 0)
        if turn_cost_delta > 0:
            # Cards like Borrowed Time (+4E, all cards +1E this turn) yield net +0 plays in a 1-cost
            # starter deck and only turn positive with multiple 2+-cost cards in deck.
            high_cost_cnt = int((arch or {}).get("high_cost_cards", 0))
            bt_base = 10.0 + 4.0 * min(3, max(0, high_cost_cnt - 1))
            if e_gain > 4:
                bt_base += (e_gain - 4) * 5.0
            score += bt_base / max(0.85, 0.75 + 0.25 * cost)
        else:
            score += (18.0 + max(0, e_gain - 1) * 8.0) / max(0.85, 0.75 + 0.25 * cost)
    if s_gain > 0:
        score += (14.0 + max(0, s_gain - 1) * 6.0) / max(0.85, 0.75 + 0.25 * cost)

    # Debuffs & scaling mechanics normalized by cost-efficiency denominators
    score += int(atomic.get("vulnerable") or 0) * (6.5 / util_denom)
    score += int(atomic.get("weak") or 0) * (5.0 / util_denom)
    score += int(atomic.get("poison") or 0) * (2.5 / util_denom)
    if "doom to yourself" not in desc:
        score += int(atomic.get("doom") or 0) * (1.2 / util_denom)
    score += int(atomic.get("strength") or 0) * (8.5 / scaling_denom)
    score += int(atomic.get("temp_strength") or 0) * (4.5 / util_denom)
    score += int(atomic.get("dexterity") or 0) * (8.5 / scaling_denom)
    score += int(atomic.get("temp_dexterity") or 0) * (2.2 / util_denom)
    score += int(atomic.get("focus") or 0) * (10.5 / scaling_denom)
    score += int(atomic.get("temp_focus") or 0) * (2.8 / util_denom)
    score += len(atomic.get("channel") or []) * (10.0 / scaling_denom)
    score += int(atomic.get("forge") or 0) * (2.5 / util_denom)
    score += int(atomic.get("summon") or 0) * (2.5 / util_denom)
    score += int(atomic.get("stretch") or 0) * (2.4 / util_denom)
    score += int(atomic.get("orb_slots") or 0) * (8.0 / scaling_denom)
    m_lose_orb = re.search(r"\blose\s+(\d+)\s+orb\s+slots?\b", desc)
    if m_lose_orb:
        score -= int(m_lose_orb.group(1)) * (10.0 / scaling_denom)
    if "at the end of your turn" not in desc and not atomic.get("x_times"):
        _ev_cnt = max(0, int(atomic.get("evoke_count") or 0))
        if atomic.get("evoke_all"):
            score += (7.0 * max(1, _ev_cnt)) / util_denom
        elif _ev_cnt >= 1:
            score += min(30.0, _ev_cnt * 7.5) / util_denom

    # High-impact STS2 native mechanics not captured by basic atomic counts:
    # 1. Enemy Strength reduction (temporary "this turn" e.g. Piercing Wail/Enfeebling Touch vs permanent e.g. Resonance/Shared Fate)
    m_str_dn = re.search(r"(all\s+enemies|enemies|enemy)\s+loses?\s+(\d+)\s+strength(\s+this\s+turn)?", desc)
    if m_str_dn:
        is_all_str_dn = "all" in m_str_dn.group(1)
        str_dn_amt = int(m_str_dn.group(2))
        is_perm_str_dn = m_str_dn.group(3) is None
        _str_dn_w = (6.5 if is_all_str_dn else 3.0) if is_perm_str_dn else (4.6 if is_all_str_dn else 1.8)
        score += (str_dn_amt * _str_dn_w) / util_denom
    # 2. Plating (Stone Armor, Neutron Aegis, Eternal Armor)
    m_plat = re.search(r"gain\s+(\d+)\s+plating", desc)
    if m_plat:
        score += (int(m_plat.group(1)) * 6.5) / scaling_denom
    # 3. Extra play / double-cast powers (Echo Form)
    if "first card you play each turn is played an extra time" in desc or cid_up == "ECHO_FORM":
        score += 48.0
    # 4. Free random Power generation (White Noise)
    if "random power into your hand" in desc and "free" in desc:
        score += 22.0 / util_denom
    # 5. Exhaust non-Attacks for Block (Second Wind)
    if "exhaust all non-attack cards" in desc and "block" in desc:
        score += 26.0 / util_denom
    # 6. First Attack damage multiplier (Lethality)
    if "first attack each turn deals 50% additional damage" in desc or cid_up == "LETHALITY":
        score += 22.0 / scaling_denom
    # 7. Shiv generation (STS2 Shiv = 0-cost, Deal 4 dmg, Exhaust)
    m_shivs = re.search(r"add\s+(\d+)\s+shivs?\s+(?:into|to)\s+your\s+hand", desc)
    if m_shivs:
        n_shivs = int(m_shivs.group(1))
        shiv_denom = max(1.0, eff_cost) if "discard" in desc else atk_blk_eff_cost
        score += ((n_shivs * 4.0) / shiv_denom) * 2.2
    # 8. Discard-pile tutor back to hand (Hologram, Graveblast)
    if re.search(r"put\s+a\s+card\s+from\s+your\s+discard\s+pile\s+into\s+your\s+hand", desc):
        score += 12.0 / util_denom
    # 9. In-combat card upgrades (Armaments, Drain Power)
    if re.search(r"upgrade\s+all\s+cards?\s+in\s+your\s+(?:hand|discard)", desc) or re.search(r"upgrade\s+[2-9]\s+(?:random\s+)?cards?", desc):
        score += 15.0 / util_denom
    elif re.search(r"upgrade\s+(?:a|1)\s+(?:random\s+)?card\s+in\s+your\s+(?:hand|discard)", desc):
        score += 10.0 / util_denom
    # 10. Exhaust-triggered Block Power (Feel No Pain)
    m_fnp = re.search(r"whenever\s+a\s+card\s+is\s+exhausted,\s+gain\s+(\d+)\s+block", desc)
    if m_fnp:
        score += (int(m_fnp.group(1)) * 6.0) / scaling_denom
    # 11. Generic STS2-native scaling, delayed-turn, X-cost, and tutor mechanics (solo cards only)
    is_mp_card = (
        cid_up in _MULTIPLAYER_CARD_IDS
        or any(mp in desc for mp in ("another player", "all players", "other players", "all allies", "an ally", "random ally", "allies", "teammate"))
    )
    if not is_mp_card:
        # 11a. Delayed next-turn Block / Energy / Summon / Tutor / Retain Hand
        m_nt_blk = re.search(r"next\s+turn,\s+gain\s+(\d+)\s+block", desc)
        if m_nt_blk:
            score += ((int(m_nt_blk.group(1)) * 0.75) / atk_blk_eff_cost) * 2.1
        m_nt_sum = re.search(r"next\s+turn,\s+summon\s+(\d+)", desc)
        if m_nt_sum:
            score += (int(m_nt_sum.group(1)) * 2.2) / util_denom
        nt_e_match = re.search(r"next\s+turn,.*?\bgain\s+((?:\[[^\]]*energy_icon[^\]]*\]\s*)+)", desc)
        if nt_e_match:
            n_nt_e = len(re.findall(r"energy_icon", nt_e_match.group(1)))
            if n_nt_e > 0:
                score += (8.0 + max(0, n_nt_e - 1) * 5.0) / max(0.85, 0.75 + 0.25 * cost)
        m_nt_tut = re.search(r"next\s+turn,\s+put\s+(\d+)\s+cards?\s+from\s+your\s+(?:draw|discard)\s+pile\s+into\s+your\s+hand", desc)
        if m_nt_tut:
            score += (min(3, int(m_nt_tut.group(1))) * 10.0) / util_denom
        if "retain your hand this turn" in desc:
            score += 6.0
        # Multi-card discard-pile tutor (e.g. Dredge: Put 3 cards)
        m_put_multi = re.search(r"put\s+([2-9])\s+cards?\s+from\s+your\s+discard\s+pile\s+into\s+your\s+hand", desc)
        if m_put_multi:
            score += (min(3, int(m_put_multi.group(1))) * 11.0) / util_denom
        # 11b. Turn-start recurring Power engines
        m_st_str = re.search(r"at\s+the\s+start\s+of\s+your\s+turn,\s+gain\s+(\d+)\s+strength", desc)
        if m_st_str:
            score += 22.0 + int(m_st_str.group(1)) * 6.0
        if re.search(r"at\s+the\s+start\s+of\s+your\s+turn,\s+draw\s+(\d+)", desc):
            score += 24.0 / scaling_denom
        if re.search(r"at\s+the\s+start\s+of\s+your\s+turn,\s+add\s+(?:a|1)\s+random\s+power", desc):
            score += 38.0
        elif re.search(r"at\s+the\s+start\s+of\s+your\s+turn,\s+add\s+(?:a|1)\s+random\s+(?:colorless\s+)?card", desc):
            score += 18.0 / scaling_denom
        if re.search(r"at\s+the\s+start\s+of\s+your\s+turn,\s+gain\s+\d+\s+block\s+for\s+each\s+unique\s+orb", desc):
            score += 24.0 / scaling_denom
        if re.search(r"at\s+the\s+start\s+of\s+your\s+turn,\s+put\s+a\s+random\s+attack\s+from\s+your\s+discard", desc):
            score += 24.0 / scaling_denom
        m_st_vig = re.search(r"at\s+the\s+start\s+of\s+your\s+turn,\s+gain\s+(\d+)\s+vigor", desc)
        if m_st_vig:
            score += (int(m_st_vig.group(1)) * 4.5) / scaling_denom
        m_st_strch = re.search(r"at\s+the\s+start\s+of\s+your\s+turn,\s+gain\s+(\d+)\s+stretch", desc)
        if m_st_strch:
            score += (int(m_st_strch.group(1)) * 5.0) / scaling_denom
        m_st_aim = re.search(r"at\s+the\s+start\s+of\s+your\s+turn,\s+gain\s+(\d+)\s+aim", desc)
        if m_st_aim:
            score += (int(m_st_aim.group(1)) * 3.0) / scaling_denom
        if re.search(r"gain\s+\[[^\]]*energy_icon[^\]]*\]\s+at\s+the\s+start\s+of\s+each\s+turn", desc):
            score += 38.0 / scaling_denom
        m_st_en_dr = re.search(
            r"at\s+the\s+start\s+of\s+your\s+turn,\s+gain\s+((?:\[[^\]]*energy_icon[^\]]*\]\s*)+)(?:\s*and\s+draw\s+(\d+)\s+(?:additional\s+)?cards?)?",
            desc,
        )
        if m_st_en_dr and e_gain == 0:
            _n_en = len(re.findall(r"\[[^\]]*energy_icon[^\]]*\]", m_st_en_dr.group(1)))
            score += (_n_en * 24.0) / scaling_denom
            if m_st_en_dr.group(2) and draw_cnt == 0:
                score += (int(m_st_en_dr.group(2)) * 18.0) / scaling_denom
        m_st_poison = re.search(r"at\s+the\s+start\s+of\s+your\s+turn,\s+apply\s+(\d+)\s+poison\s+to\s+all\s+enemies", desc)
        if m_st_poison:
            score += (int(m_st_poison.group(1)) * (14.0 if int(atomic.get("poison") or 0) == 0 else 10.0)) / scaling_denom
        # 11c. Iconic survival / multiplicative / trigger Powers & Skills
        if "prevent the next time you would lose hp" in desc:
            score += 38.0 / scaling_denom
        if "block is not removed at the start of your turn" in desc:
            score += 32.0
        if re.search(r"first\s+2\s+cards\s+you\s+play\s+each\s+turn\s+are\s+free", desc):
            score += 22.0 if "end your turn" in desc else 48.0
        m_play_dmg = re.search(r"whenever\s+you\s+play\s+a\s+card,\s+deal\s+(\d+)\s+damage", desc)
        if m_play_dmg:
            score += int(m_play_dmg.group(1)) * 8.0
        if re.search(r"whenever\s+you\s+play\s+a\s+card,\s+gain\s+\[star_icon", desc):
            score += 34.0
        if re.search(r"whenever\s+you\s+apply\s+vulnerable,\s+draw\s+1\s+card", desc):
            score += 18.0 / scaling_denom
        m_vuln_pct = re.search(r"vulnerable\s+enemies\s+take\s+an\s+additional\s+(\d+)%\s+damage", desc)
        if m_vuln_pct:
            score += min(28.0, int(m_vuln_pct.group(1)) * 0.8) / scaling_denom
        if re.search(r"your\s+next\s+(?:attack|skill)\s+is\s+played\s+an\s+extra\s+time", desc):
            score += 20.0 / util_denom
        if "discard your hand, then draw that many cards" in desc:
            score += 10.0
        if "all cards in your hand are free to play this turn" in desc:
            score += 36.0
        if re.search(r"next\s+turn,\s+add\s+3\s+copies\s+of\s+that\s+card", desc):
            score += 30.0
        if "double your energy" in desc:
            score += 22.0 / util_denom
        if "double your block gain" in desc:
            score += 22.0 / util_denom
        if "return this card to your hand" in desc and "next turn" not in desc:
            score += 16.0 / atk_blk_eff_cost
        m_vig = re.search(r"(?<!turn, )gain\s+(\d+)\s+vigor", desc)
        if m_vig:
            score += (int(m_vig.group(1)) * 1.2) / util_denom
        m_obliv = re.search(r"whenever\s+you\s+play\s+a\s+card\s+this\s+turn,\s+apply\s+(\d+)\s+doom", desc)
        if m_obliv:
            score += int(m_obliv.group(1)) * 7.0
        # 11d. High-value X-cost cards
        if re.search(r"\bchannel\s+x(?:\+\d+)?\s+(?:lightning|frost|dark|plasma)", desc):
            score += 32.0
        if re.search(r"\bevoke\s+your\s+rightmost\s+orb\s+x(?:\+\d+)?\s+times", desc):
            score += 30.0
        if re.search(r"enemy\s+loses\s+x\s+strength", desc) or re.search(r"\bapply\s+x\s+weak\b", desc):
            score += 36.0
        m_sum_x = re.search(r"\bsummon\s+(\d+)\s+x\s+times", desc)
        if m_sum_x:
            score += int(m_sum_x.group(1)) * 7.0
        # 11e. Conditional Osty AoE+Block (Bone Shards)
        m_osty_ab = re.search(r"if\s+osty\s+is\s+alive,\s+he\s+deals\s+(\d+)\s+damage\s+to\s+all\s+enemies\s+and\s+you\s+gain\s+(\d+)\s+block", desc)
        if m_osty_ab:
            od, ob = int(m_osty_ab.group(1)), int(m_osty_ab.group(2))
            score += (((od * 1.45) * 2.2 + ob * 2.1) * 0.70) / atk_blk_eff_cost
        # 11f. Class-native scaling / conditional / payoff patterns verified against catalog v0.115.0 (solo only)
        # Conditional enemy-count orb channeling (e.g. Chill: Channel 1 Frost for each enemy)
        m_ch_each = re.search(r"channel\s+(\d+)\s+(frost|lightning|dark|plasma)\s+for\s+each\s+enemy", desc)
        if m_ch_each and not atomic.get("channel"):
            score += (int(m_ch_each.group(1)) * 18.0) / scaling_denom
        # Multi-turn delayed orb channeling (e.g. Lightning Rod: At the start of the next 2 turns, Channel 1 Lightning)
        m_nt_ch = re.search(r"at\s+the\s+start\s+of\s+the\s+next\s+(\d+)\s+turns?,\s+channel\s+(\d+)\s+(lightning|frost|dark|plasma)", desc)
        if m_nt_ch:
            _n_turns = int(m_nt_ch.group(1))
            _n_orbs = int(m_nt_ch.group(2))
            _already_counted = len(atomic.get("channel") or [])
            _extra_orbs = max(0, _n_turns * _n_orbs - _already_counted)
            score += (_extra_orbs * 9.0) / scaling_denom
        m_spend_star_blk = re.search(r"whenever\s+you\s+spend\s+\[star_icon[^\]]*\],\s+gain\s+(\d+)\s+block", desc)
        if m_spend_star_blk:
            score += (int(m_spend_star_blk.group(1)) * 12.0) / scaling_denom
        m_star_aoe = re.search(r"whenever\s+you\s+spend\s+or\s+gain\s+\[star_icon[^\]]*\],\s+deal\s+(\d+)\s+damage\s+to\s+all\s+enemies", desc)
        if m_star_aoe:
            score += (int(m_star_aoe.group(1)) * 8.0) / scaling_denom
        m_sb_blk = re.search(r"sovereign\s+blade\s+now\s+gains?\s+(\d+)\s+block", desc)
        if m_sb_blk:
            score += (int(m_sb_blk.group(1)) * 2.4) / scaling_denom
        if "sovereign blade deals double damage" in desc:
            score += 18.0 / util_denom
        m_debuff_dmg = re.search(r"whenever\s+you\s+apply\s+a\s+debuff\s+to\s+an\s+enemy,\s+they\s+take\s+(\d+)\s+damage", desc)
        if m_debuff_dmg:
            score += (int(m_debuff_dmg.group(1)) * 2.8) / scaling_denom
        m_doom_scale = re.search(r"additional\s+(\d+)\s+doom\s+for\s+every\s+10\s+doom", desc)
        if m_doom_scale:
            score += (int(m_doom_scale.group(1)) * 1.6) / util_denom
        if "exhaust 1 card from your draw pile" in desc:
            score += 9.0 / util_denom
        m_perm_blk = re.search(r"permanently\s+increase\s+this\s+card's\s+block\s+by\s+(\d+)", desc)
        if m_perm_blk:
            score += (min(12.0, int(m_perm_blk.group(1)) * 3.0) * 2.1) / atk_blk_eff_cost
        m_cond_weak = re.search(r"if\s+the\s+enemy\s+intends\s+to\s+attack,\s+apply\s+(\d+)\s+weak", desc)
        if m_cond_weak:
            score += (int(m_cond_weak.group(1)) * 8.0) / util_denom
        m_orb_hits = re.search(r"deal\s+(\d+)\s+damage\s+for\s+each\s+channeled\s+orb", desc)
        if m_orb_hits:
            score += ((int(m_orb_hits.group(1)) * 2.2) / atk_blk_eff_cost) * 2.2
        if "trigger all lightning" in desc:
            score += 10.0 / util_denom
        m_draw_aoe = re.search(r"whenever\s+you\s+draw\s+a\s+card\s+during\s+your\s+turn,\s+deal\s+(\d+)\s+damage\s+to\s+all\s+enemies", desc)
        if m_draw_aoe:
            score += (int(m_draw_aoe.group(1)) * 8.0) / scaling_denom
        m_fin = re.search(r"deal\s+(\d+)\s+damage\s+for\s+each\s+attack\s+already\s+played\s+this\s+turn", desc)
        if m_fin:
            score += ((int(m_fin.group(1)) * 1.6) / atk_blk_eff_cost) * 2.2
        m_atk_blk = re.search(r"whenever\s+you\s+play\s+an\s+attack\s+this\s+turn,\s+gain\s+(\d+)\s+block", desc)
        if m_atk_blk:
            score += ((int(m_atk_blk.group(1)) * 2.0) / atk_blk_eff_cost) * 2.1
        if "deal damage equal to your block" in desc:
            score += 14.0 / atk_blk_eff_cost
        # Fool v0.115.0 native mechanics (Blossom Shot, Wrest, Rhythm Strike)
        m_blossom = re.search(r"deal\s+(\d+)\s+damage\s+and\s+gain\s+stretch\s+equal\s+to\s+(?:the\s+)?damage\s+dealt", desc)
        if m_blossom and dmg == 0:
            _bd = int(m_blossom.group(1))
            score += (_bd / atk_blk_eff_cost) * 2.2 + (_bd * 2.0) / util_denom
        m_wrest = re.search(r"if\s+the\s+enemy\s+is\s+impaled,\s+dislodge\s+and\s+draw\s+(\d+)\s+cards?", desc)
        if m_wrest and (int((arch or {}).get("fool_shots", 0)) >= 1 or "fool" in str(character or "").lower()):
            score += (int(m_wrest.group(1)) * 7.5) / util_denom
        if "hits an additional time for each melody you have" in desc and dmg > 0:
            _mel_cnt = int((arch or {}).get("fool_melody_total", 0))
            if _mel_cnt >= 1:
                _extra_h = min(2.5, 0.75 * _mel_cnt)
                score += ((dmg * _extra_h) / atk_blk_eff_cost) * 2.2

    for kw, val in [("retain", 6.0), ("innate", 4.0), ("replay", 18.0)]:
        if kw == "retain" and "retain your hand this turn" in desc:
            continue  # Already scored in section 11a above; avoid double-counting Retain!
        if kw == "replay" and ("add replay" in desc or "gains replay" in desc or "without replay" in desc):
            continue  # Grants Replay to another card (TRANSFIGURE / SWORD_SAGE / HIDDEN_GEM), not self!
        if kw in desc:
            score += val

    # Penalize self-harm, fatal risk ("DIE"), or clunky high cost without immediate payoff
    if re.search(r"\bdie\b", desc):
        score -= 75.0
    m_self_hp = re.search(r"(?<!they )(?<!enemies )(?<!enemy )(?:lose|take)\s+(\d+)\s+(?:hp|damage)", desc)
    if m_self_hp:
        hp_n = int(m_self_hp.group(1))
        if hp_n <= 2:
            score -= hp_n * 2.5
        else:
            score -= 6.0 + (hp_n - 2) * 3.0
    _desc_no_e_icon = re.sub(r"\[[^\]]*energy_icon[^\]]*\]", "", desc)
    _has_e_gain_or_reduce = (
        "energy" in _desc_no_e_icon
        or "reduce" in _desc_no_e_icon
        or bool(re.search(r"gain\s+\[[^\]]*energy_icon[^\]]*\]", desc))
        or bool(re.search(r"\bcosts?\s+(?:\d+\s+less|(?:\[[^\]]*energy_icon[^\]]*\]\s*)+less|0\b)|free to play", desc))
    )
    if str(c.get("cost", "")).strip().upper() != "X" and cost >= 3 and not _has_e_gain_or_reduce:
        score -= 8.0
    if "skills cost 0" in desc:
        score += 22.0
    m_lose_str = re.search(r"(?<!enemies )(?<!enemy )\blose\s+(\d+)\s+strength\b", desc)
    if m_lose_str:
        score -= min(18.0, int(m_lose_str.group(1)) * 6.0)
    m_self_doom = re.search(r"\bapply\s+(\d+)\s+doom\s+to\s+yourself\b", desc)
    if m_self_doom:
        score -= min(24.0, int(m_self_doom.group(1)) * 6.0)
    # Sadness ("Unplayable. Retain.") permanently clogs a hand slot unless cleaned/converted
    n_sadness = 0
    m_sad = re.search(r"\badd\s+(\d+|a|an)\s+sadness\s+(?:into|to)\s+your\s+hand", desc)
    if m_sad:
        _sv = m_sad.group(1)
        n_sadness += 1 if _sv in ("a", "an") else int(_sv)
    if "transform this into sadness" in desc:
        n_sadness += 1
    if n_sadness > 0 and int((arch or {}).get("fool_sadness_payoffs", 0)) == 0:
        score -= min(12.0, n_sadness * 5.0)
    return round(max(15.0, min(115.0, score)), 1)


_ARCHETYPE_CACHE = {}


_MULTIPLAYER_CARD_IDS = frozenset({
    "BEACON_OF_HOPE", "BELIEVE_IN_YOU", "BLADE_SYMPHONY", "BLAZE", "CACOPHONY",
    "COMPOST", "CONCOCT", "CONSTELLATION", "COORDINATE", "COVERING_FIRE",
    "DEMONIC_SHIELD", "ENERGY_SURGE", "ENRAPTURE", "ENSEMBLE", "FADE",
    "FLANKING", "GANG_UP", "GLIMPSE_BEYOND", "HAMMER_TIME", "HIBERNATE",
    "HUDDLE_UP", "IGNITION", "IMITATION_LEARNING", "INTERCEPT", "KNOCKDOWN",
    "LARGESSE", "LEGION_OF_BONE", "LIFT", "MIMIC", "ONE_FOR_ALL",
    "OUTRAGE", "PLOT", "RALLY", "SELF_DEPRECATE", "SNEAKY",
    "SOULBOUND", "TAG_TEAM", "TANK", "THE_BALL", "TUTOR",
    "UNDERWORLD", "YOGA",
})

_CREATE_PAYOFF_IDS = {
    "ARSENAL", "PILLAR_OF_CREATION", "ROCKET_PUNCH",
    "SMOKESTACK", "TRASH_TO_TREASURE", "ALL_IS_WELL",
}
_CREATE_FORGE_IDS = {
    "BEAT_INTO_SHAPE", "BIG_BANG", "BULWARK", "CONQUEROR",
    "FURNACE", "REFINE_BLADE", "SEEKING_EDGE",
    "SPOILS_OF_BATTLE", "SUMMON_FORTH", "THE_SMITH", "WROUGHT_IN_WAR",
}
_CREATE_EXTRA_IDS = {
    # Silent Shivs (excludes multiplayer-only BLADE_SYMPHONY)
    "BLADE_DANCE", "CLOAK_AND_DAGGER", "INFINITE_BLADES", "STORM_OF_STEEL",
    "HIDDEN_DAGGERS", "FAN_OF_KNIVES", "LEADING_STRIKE", "BLADE_OF_INK",
    "UP_MY_SLEEVE", "NIGHTMARE",
    # Necrobinder Souls / generators (excludes multiplayer-only GLIMPSE_BEYOND, SOULBOUND)
    "CAPTURE_SPIRIT", "GRAVE_WARDEN", "DIRGE", "SEVERANCE", "REAVE", "UNDEATH",
    "SEANCE", "SENTRY_MODE", "CALL_OF_THE_VOID",
    # Regent / Colorless / Event / Token (excludes multiplayer-only LARGESSE)
    "QUASAR", "MANIFEST_AUTHORITY", "SPECTRUM_SHIFT", "BUNDLE_OF_JOY",
    "COLLISION_COURSE", "CRASH_LANDING", "HEIRLOOM_HAMMER",
    "DISCOVERY", "SPLASH", "JACKPOT", "JACK_OF_ALL_TRADES", "CALAMITY", "ENTROPY",
    "ABUNDANCE", "DISTRACTION", "DUAL_WIELD", "HELLO_WORLD",
    "METAMORPHOSIS", "MIGHTY_SHIELD", "MIGHTY_WEAPON",
    "BEGONE", "CHARGE", "GUARDS",
    "THE_HIEROPHANT", "THE_LOVERS", "THE_MOON",
    # Defect
    "WHITE_NOISE", "CREATIVE_AI", "ADAPTIVE_STRIKE", "BOOST_AWAY",
    "GUNK_UP", "OVERCLOCK", "TURBO", "FIGHT_THROUGH", "COMPACT",
    # Ironclad (excludes multiplayer-only OUTRAGE)
    "INFERNAL_BLADE", "STOKE", "ANGER", "JUGGLING", "PRIMAL_FORCE",
    # Fool (excludes multiplayer-only SELF_DEPRECATE)
    "BLOT_OUT_THE_SKY", "MYTHIC_FORM", "RUMMAGE",
    "BRIGHTEN_UP", "ECSTASY", "ENNUI", "FLORESCENCE", "GROWTH", "JEST",
    "MOURNING_BLOW", "PUNCH_OF_JOY", "SORROWFUL_STRIKE", "VITRIOL",
}
_CREATE_EXCLUDED_IDS = {"BLADE_SYMPHONY", "SEEKER_STRIKE", "TUTOR", "LARGESSE"} | _MULTIPLAYER_CARD_IDS
_UNPLAYABLE_BLOAT_CREATORS = {
    "BRIGHTEN_UP", "ENNUI", "JEST", "MOURNING_BLOW", "SORROWFUL_STRIKE", "VITRIOL",
    "GUNK_UP", "OVERCLOCK", "TURBO", "BOOST_AWAY", "FIGHT_THROUGH",
    "MIGHTY_SHIELD", "MIGHTY_WEAPON",
}


def _is_create_enabler_text(desc: str) -> bool:
    return (
        not ("whenever you create" in desc or "for each card you created" in desc)
        and bool(re.search(
            r"\b(?:add|adds)\s+(?:\d+|a|an)\b|\bfill\s+your\s+hand\s+with\b|\btransform\b|\bchoose\s+1\s+of\s+3\b.{0,40}\bto\s+add\b",
            desc,
        ))
        and "from your" not in desc
        and "in your draw pile to add" not in desc
        and "from your discard pile" not in desc
        and "in your discard pile" not in desc
        and "another player" not in desc
        and "an ally" not in desc
        and "all allies" not in desc
        and "random ally" not in desc
        and "teammate" not in desc
    )


def _create_trigger_weight(card_id: str, card: dict) -> int:
    """IL-verified per-play / recurring AfterCardGeneratedForCombat trigger weight for Regent/Colorless create payoffs."""
    upg = bool(card.get("is_upgraded")) or "+" in str(card.get("name") or "")
    if card_id == "BUNDLE_OF_JOY":
        return 4 if upg else 3
    if card_id == "JACKPOT":
        return 3
    if card_id == "CRASH_LANDING":
        return 3
    if card_id == "SPECTRUM_SHIFT":
        return 2
    if card_id == "JACK_OF_ALL_TRADES":
        return 2 if upg else 1
    return 1


def _is_solo_create_enabler(card_id: str, desc: str) -> bool:
    if card_id in _CREATE_PAYOFF_IDS or card_id in _CREATE_EXCLUDED_IDS:
        return False
    return card_id in _CREATE_EXTRA_IDS or _is_create_enabler_text(desc)


def analyze_deck_archetype(deck, character=""):
    ckey = None
    if deck:
        ckey = (
            str(character or "").upper().strip(),
            tuple(
                (
                    card.get("id", ""),
                    card.get("name", ""),
                    card.get("type", ""),
                    str(card.get("cost", "1")),
                    str(card.get("star_cost", "")),
                    card.get("description", ""),
                )
                for card in deck
            ),
        )
        cached = _ARCHETYPE_CACHE.get(ckey)
        if cached is not None:
            res = dict(cached)
            res["synergies"] = set(cached["synergies"])
            res["card_counts"] = dict(cached["card_counts"])
            return res
    analysis = {
        "total_cards": len(deck),
        "attacks": 0,
        "non_starter_attacks": 0,
        "tempo_attacks": 0,
        "blocks": 0,
        "powers": 0,
        "power_synergy_cards": 0,
        "draw_energy": 0,
        "poison_appliers": 0,
        "discard_enablers": 0,
        "create_enablers": 0,
        "create_triggers": 0,
        "playable_create_enablers": 0,
        "create_forge_seen": False,
        "create_payoffs": 0,
        "status_creators": 0,
        "status_payoffs": 0,
        "non_starter_orb_cards": 0,
        "necro_debuffers": 0,
        "osty_summoners": 0,
        "osty_attacks": 0,
        "self_hp_loss_enablers": 0,
        "vuln_enablers": 0,
        "ethereal_cards": 0,
        "high_cost_cards": 0,
        "zero_cost_cards": 0,
        "energy_gen_cards": 0,
        "draw_cards": 0,
        "numeric_cost_sum": 0,
        "numeric_cost_cnt": 0,
        "avg_cost": 1.0,
        "frost_cards": 0,
        "lightning_cards": 0,
        "star_generators": 0,
        "non_starter_star_gen": 0,
        "star_gen_total": 0,
        "star_spenders": 0,
        "star_spend_total": 0,
        "forge_cards": 0,
        "fool_shots": 0,
        "fool_quivers": 0,
        "fool_dislodgers": 0,
        "fool_melody_wah": 0,
        "fool_melody_cho": 0,
        "fool_melody_ki": 0,
        "fool_melody_total": 0,
        "fool_sadness_payoffs": 0,
        "synergies": set(),
        "card_counts": {},
    }
    for card in deck:
        card_id = card.get("id", "").upper().replace("CARD.", "")
        card_name = card.get("name", "")
        card_type = card.get("type", "")
        desc = card.get("description", "").lower()

        if card_name:
            analysis["card_counts"][card_name] = analysis["card_counts"].get(card_name, 0) + 1
        if card_id and card_id != card_name:
            analysis["card_counts"][card_id] = analysis["card_counts"].get(card_id, 0) + 1

        raw_c_str = str(card.get("cost", "1")).strip().upper()
        c_cost = get_card_energy_cost(card, 3)
        if raw_c_str.isdigit():
            c_num = int(raw_c_str)
            analysis["numeric_cost_sum"] += c_num
            analysis["numeric_cost_cnt"] += 1
        if c_cost >= 2:
            analysis["high_cost_cards"] += 1
        elif raw_c_str == "0" and not is_status_or_curse_id(card_id, card_type) and "unplayable" not in desc:
            analysis["zero_cost_cards"] += 1
        if (
            bool(re.search(r"(?:^|[.;\n,])\s*ethereal\s*(?:$|[.;\n,])", desc))
            or card_id in {"DEFILE", "DEMESNE", "LETHALITY", "VOID_FORM", "ECHO_FORM"}
        ):
            analysis["ethereal_cards"] += 1

        if card_type == "Attack":
            analysis["attacks"] += 1
            if "STRIKE_" not in card_id and card_name != "Strike":
                analysis["non_starter_attacks"] += 1
                if c_cost <= 2 and card_id not in {"FEED", "HAND_OF_GREED"}:
                    analysis["tempo_attacks"] += 1
        elif card_type == "Power":
            if card_id in ["SUBROUTINE", "STORM"]:
                analysis["power_synergy_cards"] += 1
            else:
                analysis["powers"] += 1

        if "block" in desc or "summon " in desc or (not desc and any(k in card_id for k in ["DEFEND", "DEFY", "GLACIER", "BLUR", "PARRY", "BULWARK", "BODYGUARD"])):
            analysis["blocks"] += 1

        if "draw" in desc:
            analysis["draw_cards"] += 1
        if ("gain" in desc and ("energy" in desc or "energy_icon" in desc) and "cost an additional" not in desc) or card_id in {"TURBO", "ADRENALINE", "OFFERING", "BLOODLETTING", "CHARGE_BATTERY", "DOUBLE_ENERGY"}:
            analysis["energy_gen_cards"] += 1
        if any(w in desc for w in ["draw", "energy", "gain [star", "retain"]):
            analysis["draw_energy"] += 1
        if applies_vulnerable(card) or "vulnerable" in desc:
            analysis["vuln_enablers"] += 1

        if (("lose" in desc and "hp" in desc and re.search(r"lose\s+\d+\s+hp", desc)) or any(w in card_id for w in ["BLOODLETTING", "OFFERING", "HEMOKINESIS", "BREAKTHROUGH", "INFERNO", "BRAND", "CRIMSON_MANTLE", "SPITE"])):
            analysis["self_hp_loss_enablers"] += 1

        if "frost" in desc or any(w in card_id for w in ["GLACIER", "COOLHEADED", "COLD_SNAP", "CHILL", "RAINBOW"]):
            analysis["frost_cards"] += 1
        if "lightning" in desc or any(w in card_id for w in ["ZAP", "BALL_LIGHTNING", "TEMPEST", "RAINBOW"]):
            analysis["lightning_cards"] += 1
        # True Poison appliers (driven by description when present so reworked cards are accurately counted)
        if ("poison" in desc and "apply" in desc) or (not desc and any(w in card_id for w in ["DEADLY_POISON", "POISONED_STAB", "BOUNCING_FLASK", "NOXIOUS_FUMES", "HAZE", "OUTBREAK", "SNAKEBITE", "ENVENOM", "CORROSIVE_WAVE"])):
            analysis["poison_appliers"] += 1
            analysis["synergies"].add("SILENT_POISON")

        # True Discard enablers
        if ("discard" in desc and "sly" not in desc) or (not desc and any(w in card_id for w in ["SURVIVOR", "ACROBATICS", "DAGGER_THROW", "PREPARED", "CALCULATED_GAMBLE", "TOOLS_OF_THE_TRADE", "HIDDEN_DAGGERS", "STORM_OF_STEEL", "SHADOW_STEP"])):
            analysis["discard_enablers"] += 1
            if analysis["discard_enablers"] >= 3:
                analysis["synergies"].add("SILENT_DISCARD")

        # True Card Creation enablers (IL-verified against sts2.dll AfterCardGeneratedForCombat / CardCmd.Transform).
        # Excludes pure payoffs ("Whenever you create..."), BLADE_SYMPHONY (creator=null), draw/discard tutors, and co-op LARGESSE.
        if card_id in {"ARSENAL", "PILLAR_OF_CREATION", "SUPERMASSIVE"}:
            analysis["create_payoffs"] += 1
        if card_id in _CREATE_FORGE_IDS:
            if not analysis["create_forge_seen"]:
                analysis["create_forge_seen"] = True
                analysis["create_enablers"] += 1
                analysis["create_triggers"] += 1
        elif _is_solo_create_enabler(card_id, desc):
            analysis["create_enablers"] += 1
            analysis["create_triggers"] += _create_trigger_weight(card_id, card)
            if card_id not in _UNPLAYABLE_BLOAT_CREATORS:
                analysis["playable_create_enablers"] += 1

        if any(w in card_id for w in ["OVERCLOCK", "TURBO", "GUNK_UP", "BOOST_AWAY", "FIGHT_THROUGH"]):
            analysis["status_creators"] += 1
        if card_id in {"SMOKESTACK", "TRASH_TO_TREASURE", "ROCKET_PUNCH", "ITERATION", "COMPACT"}:
            analysis["status_payoffs"] += 1
        if any(w in card_id for w in ["DEBILITATE", "ENFEEBLING_TOUCH", "PUTREFY", "SCOURGE", "BLIGHT_STRIKE", "FEAR"]) or any(w in desc for w in ["weak", "vulnerable", "doom", "scourge", "putrefy", "debilitate", "enfeebling", "fear"]):
            analysis["necro_debuffers"] += 1

        if any(w in card_id for w in ["BLADE_DANCE", "SHIV", "ACCURACY", "CLOAK_AND_DAGGER", "AFTERIMAGE", "INFINITE_BLADES", "FAN_OF_KNIVES", "PHANTOM_BLADES", "HIDDEN_DAGGERS", "UP_MY_SLEEVE", "BLADE_OF_INK", "LEADING_STRIKE", "STORM_OF_STEEL"]) or "shiv" in desc:
            analysis["synergies"].add("SILENT_SHIV")

        TRUE_STAR_GEN_IDS = {"VENERATE", "GLOW", "SOLAR_STRIKE", "GATHER_LIGHT", "HIDDEN_CACHE", "CONVERGENCE", "BIG_BANG", "SHINING_STRIKE", "THE_SEALED_THRONE", "KNOCKOUT_BLOW", "GENESIS"}
        if ("gain" in desc and ("[star" in desc or ("star" in desc and bool(re.search(r"\bstars?\b", desc)))) and card_id != "ROYAL_GAMBLE") or (not desc and card_id in TRUE_STAR_GEN_IDS):
            analysis["star_generators"] += 1
            if card_id != "VENERATE":
                analysis["non_starter_star_gen"] += 1
            _c_upg = bool(card.get("is_upgraded")) or "+" in str(card.get("name") or "")
            _parsed_sg = int(sieve_card_text(card, in_combat=False).get("atomic", {}).get("star_gain") or 0) if desc else 0
            if "next turn, gain" in desc:
                _nt_part = desc.split("next turn, gain", 1)[1]
                _nt_sg = len(re.findall(r"\[[^\]]*star[^\]]*\]", _nt_part))
                _parsed_sg += _nt_sg
            if _parsed_sg > 0 and card_id not in ("THE_SEALED_THRONE", "GENESIS"):
                gen_amt = _parsed_sg
            elif card_id == "KNOCKOUT_BLOW":
                gen_amt = 5
            elif card_id == "HIDDEN_CACHE":
                gen_amt = 5 if _c_upg else 4
            elif card_id in ("THE_SEALED_THRONE", "GENESIS"):
                gen_amt = 3 if (card_id == "THE_SEALED_THRONE" or _c_upg) else 2
            elif card_id == "VENERATE":
                gen_amt = 3 if _c_upg else 2
            elif card_id == "SHINING_STRIKE":
                gen_amt = 2
            elif card_id in ("SOLAR_STRIKE", "GLOW", "CONVERGENCE"):
                gen_amt = 2 if _c_upg else 1
            else:
                gen_amt = 1
            analysis["star_gen_total"] += gen_amt

        if analysis["non_starter_star_gen"] >= 1 or analysis["star_gen_total"] >= 4:
            analysis["synergies"].add("REGENT_STAR_GEN")

        sc_val = get_card_star_cost(card)
        if str(card.get("star_cost", "")).upper() == "X" or card_id == "STARDUST":
            sc_val = 2
        if sc_val == 0 and not desc and card_id in {"FALLING_STAR", "ALIGNMENT", "QUASAR", "PARTICLE_WALL"}:
            sc_val = 2
        if sc_val == 0 and not desc and card_id in {"ASTRAL_PULSE", "GAMMA_BLAST", "REFLECT", "THE_SEALED_THRONE"}:
            sc_val = 3
        if sc_val == 0 and not desc and card_id in {"GUIDING_STAR", "CLOAK_OF_STARS", "CRESCENT_SPEAR"}:
            sc_val = 1
        if sc_val == 0 and not desc and card_id == "ROYAL_GAMBLE":
            sc_val = 5
        if sc_val > 0:
            analysis["star_spenders"] += 1
            analysis["star_spend_total"] += sc_val
            analysis["synergies"].add("REGENT_STAR_SPEND")

        if "forge" in desc or (not desc and card_id in {"BULWARK", "CONQUEROR", "REFINE_BLADE", "FURNACE", "SPOILS_OF_BATTLE", "SUMMON_FORTH", "BIG_BANG", "WROUGHT_IN_WAR", "BEAT_INTO_SHAPE"}):
            analysis["forge_cards"] += 1
            analysis["synergies"].add("REGENT_FORGE")

        if card_id in {"DEFRAGMENT", "BIASED_COGNITION", "CAPACITOR", "SIGNAL_BOOST", "LOOP"} or bool(re.search(r"\bgain\s+\d+\s+focus\b(?!\s+this\s+turn)", desc)):
            analysis["synergies"].add("DEFECT_FOCUS")
        if card_id in {"BALL_LIGHTNING", "GLACIER", "COOLHEADED", "COLD_SNAP", "CHILL", "STORM", "DARKNESS", "TEMPEST", "THUNDER", "CHAOS", "VOLTAIC", "HAILSTORM"} or "channel" in desc:
            analysis["synergies"].add("DEFECT_ORBS")
            if card_id not in ("ZAP", "DUALCAST"):
                analysis["non_starter_orb_cards"] += 1
        if card_id in {"TURBO", "COMPILE_DRIVER", "HOLOGRAM", "SKIM", "OVERCLOCK", "DOUBLE_ENERGY", "ECHO_FORM"}:
            analysis["synergies"].add("DEFECT_TURBO")

        if card_id in {"INVOKE", "SNAP", "DIRGE", "BODYGUARD", "FETCH", "SIC_EM", "HIGH_FIVE", "POKE", "UNLEASH", "FLATTEN", "RATTLE", "SQUEEZE", "CALCIFY", "REANIMATE", "AFTERLIFE", "CLEANSE", "PULL_AGGRO", "NECRO_MASTERY"} or "osty" in desc or "summon" in desc:
            analysis["synergies"].add("NECRO_MINION")
        if "summon " in desc or card_id in {"BODYGUARD", "DIRGE", "SPUR", "INVOKE", "SIC_EM", "PULL_AGGRO", "AFTERLIFE", "REANIMATE", "NECRO_MASTERY", "CLEANSE"}:
            analysis["osty_summoners"] += 1
        if is_osty_attack(card) or card_id in {"UNLEASH", "FETCH", "HIGH_FIVE", "SIC_EM", "SNAP", "POKE", "FLATTEN", "RATTLE", "SQUEEZE"}:
            analysis["osty_attacks"] += 1
        if card_id in {"SOUL_STORM", "SEANCE", "CAPTURE_SPIRIT", "HAUNT", "GRAVE_WARDEN", "DIRGE", "SEVERANCE"} or "soul" in desc:
            analysis["synergies"].add("NECRO_SOUL")
        if card_id in {"NEGATIVE_PULSE", "SCOURGE", "BLIGHT_STRIKE", "DEATHBRINGER", "END_OF_DAYS", "COUNTDOWN", "OBLIVION", "REAPER_FORM", "SHROUD", "TIMES_UP"} or ("doom" in desc and card_id != "NEUROSURGE"):
            analysis["synergies"].add("NECRO_DOOM")

        if card_id in {"FEEL_NO_PAIN", "DARK_EMBRACE", "TRUE_GRIT", "BURNING_PACT", "SECOND_WIND", "STOKE", "ASHEN_STRIKE", "FORGOTTEN_RITUAL", "PYRE", "CORRUPTION", "FIEND_FIRE", "EVIL_EYE"}:
            analysis["synergies"].add("IRONCLAD_EXHAUST")
        if card_id in {"INFLAME", "DEMON_FORM", "RUPTURE", "DOMINATE", "BRAND"} or bool(re.search(r"\bgain\s+\d+\s+strength\b(?!\s+this\s+turn)", desc)):
            analysis["synergies"].add("IRONCLAD_STRENGTH")

        # Fool v0.115.0 native archetype tracking (Arrow/Shot saturation, Melody types, Sadness payoffs)
        if ("shoot an arrow" in desc and "whenever you shoot an arrow" not in desc) or (not desc and card_id in {
            "FOOLISH_SHOT", "HEAVY_SHOT", "HOBBLING_SHOT", "QUICK_SHOT", "RAIN_SHOT",
            "REPEAT_SHOT", "TWIN_SHOT", "SKY_SHOT", "TRICK_SHOT", "MELODIC_SHOT",
            "BLOSSOM_SHOT", "DIVINE_SHOT", "THE_SHOT",
        }):
            analysis["fool_shots"] += 1
        if card_id == "QUIVER" or "additional arrow" in desc:
            analysis["fool_quivers"] += 1
        if card_id == "WREST" or "dislodge" in desc:
            analysis["fool_dislodgers"] += 1
        if card_id.startswith("WAH_") or card_id == "WAH":
            analysis["fool_melody_wah"] += 1
        if card_id.startswith("CHO_") or "_CHO" in card_id:
            analysis["fool_melody_cho"] += 1
        if card_id.startswith("KI_") or "_KI" in card_id:
            analysis["fool_melody_ki"] += 1
        if card_id in {"ALL_IS_WELL", "ANGUISH", "ECSTASY", "OPTIMISM", "GROWTH", "PUNCH_OF_JOY"}:
            analysis["fool_sadness_payoffs"] += 1

    analysis["fool_melody_total"] = analysis["fool_melody_wah"] + analysis["fool_melody_cho"] + analysis["fool_melody_ki"]
    if analysis["fool_melody_total"] >= 2:
        analysis["synergies"].add("FOOL_MELODY")

    if analysis["numeric_cost_cnt"] > 0:
        analysis["avg_cost"] = round(analysis["numeric_cost_sum"] / analysis["numeric_cost_cnt"], 2)
    if ckey is not None:
        if len(_ARCHETYPE_CACHE) >= 512:
            _ARCHETYPE_CACHE.clear()
        stored = dict(analysis)
        stored["synergies"] = frozenset(analysis["synergies"])
        stored["card_counts"] = dict(analysis["card_counts"])
        _ARCHETYPE_CACHE[ckey] = stored
    return analysis


def evaluate_card(c, deck=None, character="", relics=None, include_duplicate_penalty=True, player=None, arch=None):
    cid = c.get("id", "").upper().replace("CARD.", "").strip()
    cname = c.get("name", "")
    cname_key = cname.upper().replace(" ", "_").strip()
    ctype = c.get("type", "")
    if is_status_or_curse_id(cid, ctype):
        return -1000
    if cid in _MULTIPLAYER_CARD_IDS:
        # Multiplayer-only cards are completely isolated from solo pools.
        return -200

    if deck is None:
        deck = get_current_deck()
    if not character:
        character = run_history.get("character", "")
    if player is None:
        player = run_history.get("last_combat_state", {}).get("player") or {}

    if relics is None:
        if isinstance(player, dict) and "relics" in player and player.get("relics") is not None:
            relics = player["relics"]
        else:
            relics = run_history.get("tracked_relics", [])
    char_low = (character or "").lower()
    if arch is None:
        arch = analyze_deck_archetype(deck, character) if deck else {"total_cards": 10, "attacks": 4, "blocks": 4, "powers": 0, "draw_energy": 0, "synergies": set(), "card_counts": {}}
    synergies = arch["synergies"]
    desc = (c.get("description") or "").lower()

    # === ZERO-LATENCY DYNAMIC SEMANTIC SCORING ===
    is_reworked = False

    # === GLOBAL CROSS-CLASS EXCLUSIVE MECHANIC HARD GATE ===
    char_norm = normalize_char_key(character)
    if char_norm != "DEFAULT":
        if char_norm != "REGENT" and "REGENT_STAR_GEN" not in synergies:
            star_cost_val = get_card_star_cost(c)
            is_star_gen = ("gain " in desc and ("[star" in desc or ("star" in desc and bool(re.search(r"\bstars?\b", desc)))))
            if (
                star_cost_val > 0
                or is_star_gen
                or "[star]" in desc
                or ("spend" in desc and "star" in desc and bool(re.search(r"\bspend\b.*\bstars?\b", desc)))
                or "sovereign blade" in desc
                or (not is_reworked and cid in {
                    "REFLECT", "PARTICLE_WALL", "GUIDING_STAR", "ASTRAL_PULSE",
                    "CLOAK_OF_STARS", "QUASAR", "GAMMA_BLAST", "STARDUST",
                    "FALLING_STAR", "BLACK_HOLE", "CHILD_OF_THE_STARS", "RADIATE",
                    "REFINE_BLADE", "CONQUEROR", "SOVEREIGN_BLADE", "PARRY",
                    "SUMMON_FORTH", "CRESCENT_SPEAR", "THE_SEALED_THRONE", "ALIGNMENT",
                    "ROYAL_GAMBLE", "SOLAR_STRIKE", "VENERATE", "GLOW", "HIDDEN_CACHE", "CONVERGENCE"
                })
            ):
                return -500.0

        if char_norm != "NECROBINDER":
            if (not is_reworked and cid in {"SOUL_STORM", "HAUNT"}) or ("for each soul" in desc):
                if "NECRO_SOUL" not in synergies and "NECRO_MINION" not in synergies:
                    return -500.0
            if "NECRO_MINION" not in synergies and (
                is_osty_attack(c)
                or "if osty is alive" in desc
                or ("osty" in desc and "summon" not in desc)
                or (not is_reworked and cid in {
                    "TIMES_UP", "BONE_SHARDS", "SACRIFICE", "POKE", "SNAP", "SIC_EM",
                    "HIGH_FIVE", "FETCH", "FLATTEN", "RATTLE", "SQUEEZE", "CALCIFY",
                    "UNLEASH", "DIRGE", "AFTERLIFE", "DEATH_MARCH", "BURY"
                })
            ):
                return -500.0

        if char_norm != "DEFECT" and "DEFECT_ORBS" not in synergies:
            desc_no_lose_focus = re.sub(r"\blose\s+\d+\s+focus\b", "", desc)
            if (
                (not is_reworked and cid in {
                    "DUALCAST", "MULTI_CAST", "QUADCAST", "BARRAGE", "SYNCHRONIZE",
                    "SHATTER", "TESLA_COIL", "HAILSTORM", "DEFRAGMENT", "CAPACITOR",
                    "LOOP", "COMPILE_DRIVER", "BIASED_COGNITION", "VOLTAIC"
                })
                or ("evoke" in desc and "channel" not in desc)
                or ("gain " in desc and "focus" in desc_no_lose_focus)
                or ("focus" in desc_no_lose_focus and "channel" not in desc)
            ):
                return -500.0

    score = evaluate_card_dynamic_semantics(c, arch=arch, character=character)

    if cid == "APOTHEOSIS":
        if deck and len(deck) >= 5:
            unupgraded_non_starters = sum(
                1 for dc in deck
                if not dc.get("is_upgraded")
                and "+" not in str(dc.get("name", ""))
                and not str(dc.get("id", "")).upper().startswith(("STRIKE_", "DEFEND_"))
                and str(dc.get("name", "")).replace("+", "").strip() not in ("Strike", "Defend")
                and dc.get("type") not in ("Status", "Curse")
            )
            score = min(105.0, 35.0 + unupgraded_non_starters * 11.0)
        else:
            score = 95.0

    if c.get("is_upgraded"):
        score += 15
    score += get_card_enchantment_bonus(c)
    prof = get_profile(character)
    score += prof.score_card_residual(c, arch, player or {})
    cand_star_cost = get_card_star_cost(c)
    if cand_star_cost == 0 and not is_reworked:
        if cid == "ROYAL_GAMBLE":
            cand_star_cost = 5
        elif cid in {"ASTRAL_PULSE", "GAMMA_BLAST", "REFLECT", "THE_SEALED_THRONE"}:
            cand_star_cost = 3
        elif cid in {"FALLING_STAR", "ALIGNMENT", "QUASAR", "PARTICLE_WALL", "STARDUST"} or str(c.get("star_cost", "")).upper() == "X":
            cand_star_cost = 2
        elif cid in {"GUIDING_STAR", "CLOAK_OF_STARS", "CRESCENT_SPEAR"}:
            cand_star_cost = 1

    star_cost = c.get("star_cost")
    # === CROSS-CLASS EXCLUSIVE MECHANIC FILTER ===
    has_star_cost = star_cost is not None and str(star_cost).strip() not in ["", "0", "None", "null"]
    if "regent" not in char_low and "REGENT_STAR_GEN" not in synergies:
        if (
            has_star_cost
            or (not is_reworked and cid in [
                "REFLECT", "PARTICLE_WALL", "GUIDING_STAR", "ASTRAL_PULSE",
                "CLOAK_OF_STARS", "QUASAR", "GAMMA_BLAST", "STARDUST",
                "FALLING_STAR", "BLACK_HOLE", "CHILD_OF_THE_STARS", "RADIATE",
                "REFINE_BLADE", "CONQUEROR", "SOVEREIGN_BLADE", "PARRY",
                "SUMMON_FORTH", "CRESCENT_SPEAR", "THE_SEALED_THRONE", "ALIGNMENT",
                "ROYAL_GAMBLE"
            ])
            or "sovereign blade" in desc
            or ("spend" in desc and "star" in desc and bool(re.search(r"\bspend\b.*\bstars?\b", desc)))
        ):
            return -500

    if "defect" not in char_low and "DEFECT_ORBS" not in synergies:
        desc_no_lose_focus = re.sub(r"\blose\s+\d+\s+focus\b", "", desc)
        if (
            (not is_reworked and cid in [
                "DEFRAGMENT", "CAPACITOR", "BIASED_COGNITION", "LOOP", "SIGNAL_BOOST",
                "SYNCHRONIZE", "DUALCAST", "TESLA_COIL", "SHATTER", "COMPILE_DRIVER",
                "VOLTAIC", "THUNDER", "HAILSTORM", "BULK_UP"
            ])
            or ("focus" in desc_no_lose_focus and "channel" not in desc)
            or ("evoke" in desc and "channel" not in desc)
        ):
            return -500

    if "necro" not in char_low:
        if "NECRO_MINION" not in synergies and (
            (not is_reworked and cid in ["UNLEASH", "SIC_EM", "HIGH_FIVE", "FETCH", "SNAP", "CALCIFY", "RATTLE", "POKE", "FLATTEN", "SQUEEZE", "TIMES_UP", "BONE_SHARDS", "SACRIFICE", "DIRGE", "AFTERLIFE", "DEATH_MARCH", "BURY"])
            or ("osty" in desc and "summon" not in desc)
            or is_osty_attack(c)
            or "if osty is alive" in desc
        ):
            return -500
        if "NECRO_SOUL" not in synergies and "NECRO_MINION" not in synergies and (
            (not is_reworked and cid in ["SOUL_STORM", "HAUNT"])
            or ("for each soul" in desc)
        ):
            return -500

    # === EIDOLON Ethereal Synergy (Necrobinder) ===
    if cid == "EIDOLON":
        _eth_cnt_d = sum(
            1 for dc in (deck or [])
            if isinstance(dc, dict)
            and str(dc.get("id") or "").upper().replace("CARD.", "").strip() != "EIDOLON"
            and (
                any("ethereal" in str(k.get("name") or k.get("id") or "" if isinstance(k, dict) else k).lower() for k in (dc.get("keywords") or ()))
                or "ethereal" in str(dc.get("description") or "").lower()
            )
            and not is_status_or_curse_id(dc.get("id", ""), dc.get("type", ""))
        )
        if _eth_cnt_d >= 3:
            score += min(24.0, 6.0 * _eth_cnt_d)
        elif _eth_cnt_d == 0:
            score -= 22.0

    # === THE_GAMBIT Retention Synergy ===
    if cid == "THE_GAMBIT":
        held_rids = {str(r.get("id") or r.get("name") if isinstance(r, dict) else r).upper() for r in (relics or [])}
        deck_cids = {str(dc.get("id", "")).upper() for dc in (deck or [])}
        has_retention = any(k in deck_cids for k in ["BARRICADE", "BLUR", "PROLONG"]) or any("STURDY_CLAMP" in r for r in held_rids)
        has_amp_invuln = any(k in deck_cids for k in ["ENTRENCH", "BODY_SLAM", "WRAITH_FORM", "APPARITION"])
        if has_retention:
            score = max(score + 54.0, 82.0)
            if has_amp_invuln:
                score = max(score + 12.0, 94.0)
        else:
            score = min(score - 20.0, 12.0)

    # === X-COST CARD & CHEMICAL X COUPLING ===
    is_x_cost = (
        str(c.get("cost", "")).upper() == "X"
        or ("x" in desc and bool(re.search(r"\bcosts?\s+x\b|\bx\s+times\b", desc)))
        or cid in ["WHIRLWIND", "SKEWER", "MALAISE", "TEMPEST", "MULTI_CAST", "DIRGE", "STARDUST"]
    )
    if is_x_cost:
        has_chem_x = any(
            "CHEMICAL_X" in str(r.get("id") or r.get("name") if isinstance(r, dict) else r).upper()
            for r in (relics or [])
        )
        if has_chem_x:
            score += 24.0
        else:
            deck_x_cnt = sum(
                1 for dc in (deck or [])
                if str(dc.get("cost", "")).upper() == "X"
                or ("x" in (dc.get("description") or "").lower() and bool(re.search(r"\bcosts?\s+x\b|\bx\s+times\b", (dc.get("description") or "").lower())))
                or (dc.get("id", "")).upper() in ["WHIRLWIND", "SKEWER", "MALAISE", "TEMPEST", "MULTI_CAST", "DIRGE", "STARDUST"]
            )
            if deck_x_cnt >= 1:
                score -= 30.0

    if not deck:
        return score

    # === SCRAPE 0-Cost Synergy (Defect) ===
    if cid == "SCRAPE" and "defect" in char_low:
        zero_cnt = arch.get("zero_cost_cards", 0)
        tot_cnt = max(10, int(arch.get("total_cards", 12)))
        zero_ratio = zero_cnt / float(tot_cnt)
        if zero_cnt >= 4 and zero_ratio >= 0.25:
            score += 22.0
        elif zero_cnt < 2 or zero_ratio < 0.20:
            score -= 18.0

    # === DEATH_MARCH Draw Synergy (Necrobinder) ===
    if cid == "DEATH_MARCH" and "necro" in char_low:
        if arch.get("draw_energy", 0) >= 3:
            score += 16.0

    # === STRICT SYNERGY PREREQUISITE GATES (Guarded by not is_reworked or dynamic text check) ===
    kw_names = [str(k.get("name", "")).lower() for k in (c.get("keywords") or []) if isinstance(k, dict)]
    is_sly_card = (
        "sly" in kw_names
        or "sly." in desc
        or (not is_reworked and cid in ["REFLEX", "TACTICIAN", "ABRASIVE", "UNTOUCHABLE", "RICOCHET", "FLICK_FLACK", "MEMENTO_MORI"])
    )
    if is_sly_card:
        # Only hard-gate Sly cards that are unplayable/dead outside discard (e.g., 3-cost Reflex/Tactician/Abrasive/Memento Mori,
        # 2-cost 6-Block Untouchable). Playable 1-cost Sly cards like Flick-Flack (7 AoE) score normally.
        c_cost_sly = get_card_energy_cost(c, 3)
        is_hard_gated_sly = (
            c_cost_sly >= 2
            or "another player" in desc
            or cid in ["REFLEX", "TACTICIAN", "ABRASIVE", "UNTOUCHABLE", "MEMENTO_MORI"]
        )
        if arch.get("discard_enablers", 0) < 3:
            if is_hard_gated_sly:
                return -200
        else:
            score += 30

    if not is_reworked and cid in ["BUBBLE_BUBBLE", "ACCELERANT", "MIRAGE"]:
        if arch.get("poison_appliers", 0) < 1:
            return -200
        score += 32

    if not is_reworked and cid in ["SUBROUTINE", "STORM"]:
        if arch.get("powers", 0) < 2:
            return -150
        score += 28

    if not is_reworked and cid in ["PILLAR_OF_CREATION", "ARSENAL", "SUPERMASSIVE"]:
        if arch.get("create_triggers", arch.get("create_enablers", 0)) < 2:
            return -150
        score += 28

    if arch.get("create_payoffs", 0) >= 1 and cid not in _CREATE_PAYOFF_IDS and cid not in _CREATE_EXCLUDED_IDS:
        if cid in _CREATE_FORGE_IDS:
            if not arch.get("create_forge_seen", False):
                score += 10
        elif _is_solo_create_enabler(cid, desc):
            score += min(28, 10 * _create_trigger_weight(cid, c))

    if not is_reworked and cid in ["SMOKESTACK", "TRASH_TO_TREASURE", "ROCKET_PUNCH", "ITERATION"]:
        min_sc = 1 if cid == "ITERATION" else 2
        if arch.get("status_creators", 0) < min_sc:
            return -120
        score += 25

    if not is_reworked and cid == "PHANTOM_BLADES":
        if "SILENT_SHIV" not in synergies:
            return -150
        score += 32

    if not is_reworked and cid == "KNIFE_TRAP":
        if deck:
            if "SILENT_SHIV" not in synergies:
                return -120
            score += 35

    if not is_reworked and cid == "RUPTURE":
        if arch.get("self_hp_loss_enablers", 0) < 1:
            return -150
        score += 24 + min(16, arch.get("self_hp_loss_enablers", 0) * 6)

    if not is_reworked and cid == "PAGESTORM":
        if arch.get("ethereal_cards", 0) < 2:
            return -150
        score += 28

    if not is_reworked and cid == "DANSE_MACABRE":
        if arch.get("high_cost_cards", 0) < 3:
            return -120
        score += 26

    if not is_reworked and cid in ["PALE_BLUE_DOT", "PANACHE"]:
        # IL: PALE_BLUE_DOT/PANACHE trigger on AfterCardPlayed (5 cards/turn), not unplayable Status/Sadness bloat creation.
        spam_cnt = arch.get("zero_cost_cards", 0) + arch.get("playable_create_enablers", 0)
        if spam_cnt < 3:
            return -120
        score += 26

    if not is_reworked and cid == "SHROUD":
        if "NECRO_DOOM" not in synergies:
            return -120
        score += 22

    if not is_reworked and cid == "HAILSTORM":
        if arch.get("frost_cards", 0) < 1:
            return -120
        score += 20

    if not is_reworked and cid in ["THUNDER", "VOLTAIC"]:
        if arch.get("lightning_cards", 0) < 2:
            score -= 35
        else:
            score += 18

    if not is_reworked and cid == "HOWL_FROM_BEYOND":
        if "IRONCLAD_EXHAUST" not in synergies:
            score -= 35
        else:
            score += 24

    if not is_reworked and cid in ["COLOSSUS", "CRUELTY", "VICIOUS", "MOLTEN_FIST", "BULLY"]:
        vuln_cnt = arch.get("vuln_enablers", 0)
        if vuln_cnt == 0:
            score -= 22
        elif vuln_cnt == 1:
            score -= 6
        elif vuln_cnt >= 2:
            score += 16

    if not is_reworked and cid == "EXPECT_A_FIGHT":
        if "IRONCLAD_STRENGTH" in synergies or arch.get("attacks", 0) >= 7:
            score += 18

    # === 摄政王产星/耗星供需比与铸剑动态评分 ===
    if cand_star_cost > 0:
        non_starter_gen = arch.get("non_starter_star_gen", 0)
        gen_tot = arch.get("star_gen_total", 2)
        spend_tot = arch.get("star_spend_total", 2)
        star_spenders = arch.get("star_spenders", 0)

        if cid == "ROYAL_GAMBLE" and (gen_tot < 5 or non_starter_gen < 2):
            return -200

        if non_starter_gen == 0:
            if star_spenders >= 2 or spend_tot >= 4:
                if cand_star_cost >= 2:
                    score -= 65
                elif cand_star_cost == 1:
                    score -= 30
            elif star_spenders <= 1:
                if cand_star_cost >= 2:
                    score -= 18

        if non_starter_gen >= 1:
            star_deficit = (spend_tot + cand_star_cost) - gen_tot
            if star_deficit <= 1:
                score += 18
            elif star_deficit in (2, 3):
                score -= 10 * (star_deficit - 1)
            elif star_deficit >= 4:
                score -= 18 * (star_deficit - 1)

    # === SYNERGY ADJUSTMENTS ===
    _skip_slow_scaling_pen = False
    if not is_reworked:
        if cid == "ACCURACY":
            score += 35 if "SILENT_SHIV" in synergies else -45
        elif cid in ["BLADE_DANCE", "CLOAK_AND_DAGGER", "HIDDEN_DAGGERS", "PHANTOM_BLADES"]:
            if "SILENT_SHIV" in synergies:
                score += 20
        elif cid == "AFTERIMAGE":
            if "SILENT_SHIV" in synergies:
                score += 15
        elif any(w in cid for w in ["POISON", "NOXIOUS", "FLASK", "OUTBREAK", "HAZE", "SNAKEBITE"]):
            if "SILENT_POISON" in synergies:
                score += 18
        elif cid in ["CALCULATED_GAMBLE", "ACROBATICS", "PREPARED", "TOOLS_OF_THE_TRADE", "DAGGER_THROW"]:
            if "SILENT_DISCARD" in synergies:
                score += 15
        elif cid in ["DEFRAGMENT", "BIASED_COGNITION", "CAPACITOR", "SIGNAL_BOOST", "SYNCHRONIZE", "LOOP"]:
            if cid == "SIGNAL_BOOST":
                if arch.get("powers", 0) >= 2:
                    score += 20
            elif "DEFECT_ORBS" in synergies:
                _has_ns_orb = int(arch.get("non_starter_orb_cards", 0)) >= 1
                if cid == "CAPACITOR":
                    # `orb_slots` already scores +16/+24 via semantic sieve; keep only a light orb-deck synergy bump.
                    score += 8 if _has_ns_orb else 0
                else:
                    score += 25
        elif cid in ["GLACIER", "COOLHEADED", "BALL_LIGHTNING", "CHILL", "HAILSTORM", "THUNDER", "VOLTAIC"]:
            if "DEFECT_FOCUS" in synergies:
                score += 20
        elif cid in ["DIRGE", "BODYGUARD", "CALCIFY", "NECRO_MASTERY", "REANIMATE", "SPUR", "AFTERLIFE", "PULL_AGGRO", "INVOKE"]:
            if "NECRO_MINION" in synergies:
                if cid == "SPUR":
                    summ_cnt = int(arch.get("osty_summoners", 0))
                    oatk_cnt = int(arch.get("osty_attacks", 0))
                    score += 10 if (summ_cnt >= 2 or oatk_cnt >= 2) else 4
                else:
                    score += 20
        elif cid in ["FETCH", "HIGH_FIVE", "SQUEEZE", "SNAP", "SIC_EM", "POKE", "FLATTEN", "RATTLE"]:
            # Bound Phylactery guarantees Summon 1 at turn start, so core Osty attacks remain live every turn.
            # Keep full +20 on core attacks, taper once heavily stacked without summoners, and curb SIC_EM (low A1 Boss WR).
            if "NECRO_MINION" in synergies:
                summ_cnt = int(arch.get("osty_summoners", 0))
                oatk_cnt = int(arch.get("osty_attacks", 0))
                if oatk_cnt >= 5 and summ_cnt < 2 and cid not in ("HIGH_FIVE", "SIC_EM", "FETCH"):
                    score += 8
                elif cid == "SNAP" and summ_cnt < 3:
                    score += 8
                elif cid == "SIC_EM":
                    score += 10 if (summ_cnt >= 2 and oatk_cnt >= 2) else 4
                else:
                    score += 20
        elif cid in ["SOUL_STORM", "SEANCE", "CAPTURE_SPIRIT", "HAUNT", "GRAVE_WARDEN", "SEVERANCE"]:
            if "NECRO_SOUL" in synergies:
                score += 20
        elif cid in ["SHROUD", "TIMES_UP", "END_OF_DAYS", "DEATHBRINGER", "SCOURGE", "REAPER_FORM", "COUNTDOWN"]:
            if "NECRO_DOOM" in synergies:
                score += 20
        elif cid in ["SWORD_BOOMERANG", "TWIN_STRIKE", "THRASH", "STAMPEDE"]:
            if "IRONCLAD_STRENGTH" in synergies:
                score += 20
        elif cid in ["FEEL_NO_PAIN", "DARK_EMBRACE", "ASHEN_STRIKE", "FORGOTTEN_RITUAL", "STOKE"]:
            if "IRONCLAD_EXHAUST" in synergies:
                score += 20
        elif cid == "SLEIGHT_OF_FLESH":
            nd_cnt = arch.get("necro_debuffers", 0)
            if nd_cnt == 0:
                score -= 45
                _skip_slow_scaling_pen = True
            elif nd_cnt == 1:
                score -= 20
                _skip_slow_scaling_pen = True
            elif nd_cnt >= 3:
                score += 14
        if cid in {"GLOW", "SOLAR_STRIKE", "SHINING_STRIKE", "GATHER_LIGHT", "HIDDEN_CACHE", "CONVERGENCE", "BIG_BANG", "VENERATE", "THE_SEALED_THRONE"}:
            _is_pure_delayed_star_gen = (
                "next turn, gain" in desc
                and int(sieve_card_text(c, in_combat=False).get("atomic", {}).get("damage") or 0) == 0
                and int(sieve_card_text(c, in_combat=False).get("atomic", {}).get("block") or 0) == 0
                and int(sieve_card_text(c, in_combat=False).get("atomic", {}).get("draw") or 0) == 0
            )
            if arch.get("non_starter_star_gen", 0) == 0:
                if arch.get("star_spenders", 0) <= 1 and arch.get("star_spend_total", 2) <= 2:
                    # Starter FALLING_STAR + VENERATE already balances; avoid +28 over-stacking Common generators like SOLAR_STRIKE.
                    score += 6 if _is_pure_delayed_star_gen else 8
                else:
                    score += 28
            if arch.get("star_spend_total", 2) > arch.get("star_gen_total", 2):
                score += min(35, (arch.get("star_spend_total", 2) - arch.get("star_gen_total", 2)) * 10)
        if cid == "RADIATE" and arch.get("non_starter_star_gen", 0) < 2:
            score -= 45
        if cid in ["CONQUEROR", "SUMMON_FORTH", "PARRY", "SWORD_SAGE"]:
            _has_fencing_manual = any(
                "FENCING_MANUAL" in str(r.get("id") or r.get("name") if isinstance(r, dict) else r).upper()
                for r in (relics or [])
            )
            if arch.get("forge_cards", 0) == 0 and not _has_fencing_manual:
                score -= 60
        elif cid in ["REFINE_BLADE", "BULWARK", "FURNACE", "SPOILS_OF_BATTLE", "WROUGHT_IN_WAR"]:
            if arch.get("forge_cards", 0) >= 1:
                score += 18
        # Fool Arrow/Shot saturation & Melody payoff synergies (v0.115.0)
        _is_fool_shot = ("shoot an arrow" in desc and "whenever you shoot an arrow" not in desc) or (not desc and cid in {
            "FOOLISH_SHOT", "HEAVY_SHOT", "HOBBLING_SHOT", "QUICK_SHOT", "RAIN_SHOT",
            "REPEAT_SHOT", "TWIN_SHOT", "SKY_SHOT", "TRICK_SHOT", "MELODIC_SHOT",
            "BLOSSOM_SHOT", "DIVINE_SHOT", "THE_SHOT",
        })
        if _is_fool_shot:
            _shot_cnt = int(arch.get("fool_shots", 0))
            _ammo_off = int(arch.get("fool_quivers", 0)) + int(arch.get("fool_dislodgers", 0))
            _eff_shots = max(0, _shot_cnt - _ammo_off)
            _is_util_shot = cid in {"TRICK_SHOT", "HOBBLING_SHOT", "BLOSSOM_SHOT", "SKY_SHOT", "MELODIC_SHOT", "DIVINE_SHOT"}
            if _eff_shots == 2:
                score -= 5.0 if _is_util_shot else 14.0
            elif _eff_shots >= 3:
                score -= (12.0 + 5.0 * (_eff_shots - 3)) if _is_util_shot else (24.0 + 8.0 * (_eff_shots - 3))
        if cid == "QUIVER" or "additional arrow" in desc:
            score += 18.0 if int(arch.get("fool_shots", 0)) >= 2 else 8.0
        if cid == "HARMONIC_SHIELD":
            _mel_tot = int(arch.get("fool_melody_total", 0))
            if _mel_tot == 0:
                score -= 10.0
            elif _mel_tot >= 2:
                score += min(24.0, 6.0 * _mel_tot)
        elif cid == "CODA":
            _mel_tot = int(arch.get("fool_melody_total", 0))
            if _mel_tot >= 2:
                score += min(24.0, 8.0 * _mel_tot)
            elif _mel_tot == 0:
                score -= 18.0
        elif cid == "STEADY_CADENCE":
            _mel_tot = int(arch.get("fool_melody_total", 0))
            score += min(20.0, 7.0 * _mel_tot) if _mel_tot >= 2 else -8.0
        elif cid == "VIOLENT_CHORD":
            _w = int(arch.get("fool_melody_wah", 0))
            score += min(24.0, 9.0 * _w) if _w >= 1 else -4.0
        elif cid == "SONG_PATH":
            _c = int(arch.get("fool_melody_cho", 0))
            score += min(20.0, 7.0 * _c) if _c >= 1 else -4.0
        elif cid == "TUNE":
            _k = int(arch.get("fool_melody_ki", 0))
            score += min(18.0, 6.0 * _k) if _k >= 1 else -4.0
        if ("sadness" in desc and ("add " in desc or "transform this into sadness" in desc)) and relics:
            if any("FERTILIZER" in str(r.get("id") or r.get("name") if isinstance(r, dict) else r).upper() for r in relics):
                score += 6.0

    # === DIMENSION 1: TEMPO (TRANSITION) VS. SCALING (CEILING) & SATURATION CURVE ===
    cur_floor = int(run_history.get("floor", 1) or 1)
    cur_act = int(run_history.get("act", 1) or 1)
    c_cost = get_card_energy_cost(c, 3)
    act1_tempo_w = float(get_macro_param("act1_tempo_weight", 1.25))
    tempo_sat_cnt = int(get_macro_param("tempo_saturation_count", 2))
    scaling_pivot = int(get_macro_param("scaling_pivot_floor", 9))

    non_starter_atks = arch.get("non_starter_attacks", 0)
    tempo_atks = arch.get("tempo_attacks", 0)

    # 1A. Early Act 1 Slow/High-Cost Scaling Penalty: keep Act 2/3 ceiling viable without bricking F1-F10 hands.
    # Tier penalty by card cost (3-cost vs 2-cost Power) and avoid double-stacking when a card already took a synergy deficit penalty.
    is_slow_scaling = (
        (c_cost >= 3 and (ctype == "Power" or cid in {"REAPER_FORM", "ECHO_FORM", "SERPENT_FORM", "DEMESNE", "VOID_FORM", "END_OF_DAYS", "VOLTAIC", "OUTBREAK", "HOWL_FROM_BEYOND", "REANIMATE", "BARRICADE", "CREATIVE_AI", "NIGHTMARE", "BULLET_TIME", "DEMON_FORM"}))
        or (c_cost == 2 and ctype == "Power" and cid not in {"BUFFER", "NECRO_MASTERY", "PYRE", "FAN_OF_KNIVES"})
    )
    if is_slow_scaling and cur_act == 1 and not _skip_slow_scaling_pen:
        if c_cost >= 3:
            if cur_floor <= 5 and tempo_atks < tempo_sat_cnt:
                score -= round(24.0 * act1_tempo_w, 1)
            elif cur_floor < scaling_pivot or tempo_atks < tempo_sat_cnt:
                score -= round(14.0 * act1_tempo_w, 1)
        else:
            if cur_floor <= 5 and tempo_atks < tempo_sat_cnt:
                score -= round(14.0 * act1_tempo_w, 1)
            elif cur_floor < scaling_pivot or tempo_atks < tempo_sat_cnt:
                score -= round(8.0 * act1_tempo_w, 1)

    # 1B. Tempo Attack Boost (0..1 cards) & Soft Saturation (never penalize AoE/debuff/multi-hit/scaling attacks)
    _atk_atomic = sieve_card_text(c, in_combat=False).get("atomic", {}) if ctype == "Attack" else {}
    _is_strategic_atk = bool(
        _atk_atomic.get("is_aoe")
        or int(_atk_atomic.get("vulnerable") or 0) > 0
        or int(_atk_atomic.get("weak") or 0) > 0
        or int(_atk_atomic.get("poison") or 0) > 0
        or int(_atk_atomic.get("doom") or 0) > 0
        or int(_atk_atomic.get("hits") or 1) >= 2
        or _atk_atomic.get("x_times")
        or _atk_atomic.get("channel")
        or int(_atk_atomic.get("forge") or 0) > 0
        or int(_atk_atomic.get("star_gain") or 0) > 0
        or "exhaust 1 card" in desc
        or "discard pile into your hand" in desc
        or "upgrade " in desc
        or "shiv" in desc
    )
    is_tempo_filler_atk = (
        ctype == "Attack"
        and c_cost <= 2
        and cid not in {"FEED", "HAND_OF_GREED"}
        and "draw" not in desc
        and not _is_strategic_atk
    )
    if ctype == "Attack" and c_cost <= 2 and score >= 52:
        if tempo_atks == 0:
            score += round(20.0 * act1_tempo_w, 1)
        elif tempo_atks < tempo_sat_cnt:
            score += round(11.0 * act1_tempo_w, 1)
        elif is_tempo_filler_atk and tempo_atks > tempo_sat_cnt:
            # Softly penalize pure single-target filler attacks once basic tempo is covered.
            excess_tempo = tempo_atks - tempo_sat_cnt
            score -= min(12.0, 6.0 * excess_tempo)

    if tempo_atks < tempo_sat_cnt and ctype == "Skill" and "block" in desc and "draw" not in desc and "vulnerable" not in desc and "weak" not in desc and "vigor" not in desc and "star_icon" not in desc and c_cost >= 1:
        score -= 10

    # === EGG RELIC UPGRADE BONUS (Molten Egg / Toxic Egg / Frozen Egg) ===
    if relics and not c.get("is_upgraded"):
        _egg_rids = {
            str(r.get("id") or r.get("name") if isinstance(r, dict) else r).upper()
            for r in (relics or [])
        }
        if (
            (ctype == "Attack" and any("MOLTEN_EGG" in r for r in _egg_rids))
            or (ctype == "Skill" and any("TOXIC_EGG" in r for r in _egg_rids))
            or (ctype == "Power" and any("FROZEN_EGG" in r for r in _egg_rids))
        ):
            score += 5.5

    # === PHASE 3B: STS2 v0.115.0 DRAFT/SYNERGY OOC RELICS ===
    if relics and os.environ.get("STS2_PHASE3_MECH_V1", "1") != "0":
        _p3_rids = {
            str((r.get("id") or r.get("relic_id") or r.get("name")) if isinstance(r, dict) else r).upper().replace("RELIC.", "").strip()
            for r in (relics or [])
        }
        if ctype == "Attack" and c.get("is_upgraded") and any("MINIATURE_CANNON" in r for r in _p3_rids):
            score += 8.0
        if ctype == "Attack" and (c.get("enchantment") or c.get("enchantment_id")) and any("MYSTIC_LIGHTER" in r for r in _p3_rids):
            score += 14.0
        if any("FRESNEL_LENS" in r for r in _p3_rids) and ("block" in desc.lower() and "gain" in desc.lower()):
            score += 10.0
        if any("LUCKY_FYSH" in r for r in _p3_rids) and arch.get("total_cards", 0) <= 28:
            score += 4.0

    # === DIMENSION 2: POWER STARTUP DENSITY CAP (Unlocked by Power Relics / Synergies) ===
    if ctype == "Power":
        relic_ids_up = {
            str(r.get("id") or r.get("name") if isinstance(r, dict) else r).upper()
            for r in (relics or [])
        }
        has_power_relic_or_syn = (
            arch.get("power_synergy_cards", 0) >= 1
            or any(
                any(pk in rid for pk in ["MUMMIFIED_HAND", "FROZEN_EGG", "PERMAFROST", "LOST_WISP"])
                for rid in relic_ids_up
            )
        )
        power_soft_cap = int(get_macro_param("power_base_soft_cap", 2))
        if has_power_relic_or_syn:
            power_soft_cap += 3
        cur_powers = arch.get("powers", 0)
        if cur_powers >= power_soft_cap and cid not in {"APOTHEOSIS", "SUBROUTINE", "STORM"}:
            over_cap = cur_powers - power_soft_cap + 1
            score -= 15.0 * over_cap + (10.0 if c_cost >= 2 else 0.0)

    if arch["total_cards"] >= 26:
        score -= min(12.0, (arch["total_cards"] - 25) * 1.5)

    # === DIMENSION 1C: DYNAMIC ENERGY CURVE SUPPLY/DEMAND & 0-COST DRAW-SLOT OPPORTUNITY COST ===
    boss_id = str(run_history.get("act_boss") or run_history.get("boss_id") or "").upper()
    boss_ids = [str(b).upper() for b in (run_history.get("act_bosses") or []) if b]
    if boss_id and boss_id not in boss_ids:
        boss_ids.append(boss_id)
    if deck and len(deck) >= 5:
        cand_sieved = sieve_card_text(c, in_combat=False)
        cand_atomic = cand_sieved.get("atomic", {})
        cand_e_gain = int(cand_atomic.get("energy_gain") or 0)
        cand_draw = int(cand_atomic.get("draw") or 0)
        cand_s_gain = int(cand_atomic.get("star_gain") or 0)
        cand_dmg = int(cand_atomic.get("damage") or 0)
        cand_blk = int(cand_atomic.get("block") or 0)
        has_energy_relic = any(
            isinstance(r, dict) and (
                ("start of each turn" in str(r.get("description") or "").lower() and ("energy" in str(r.get("description") or "").lower() or "energy_icon" in str(r.get("description") or "").lower()))
                or any(
                    rk in str(r.get("id") or r.get("name") or "").upper()
                    for rk in (
                        "BLESSED_ANTLER", "BLOOD_SOAKED_ROSE", "BREAD", "ECTOPLASM",
                        "PAELS_FLESH", "PHILOSOPHERS_STONE", "PRISMATIC_GEM", "PUMPKIN_CANDLE",
                        "SOZU", "SPIKED_GAUNTLETS", "VELVET_CHOKER", "WHISPERING_EARRING",
                    )
                )
            )
            for r in (relics or [])
        )
        has_snecko = any(
            "SNECKO_EYE" in str(r.get("id") or r.get("name") if isinstance(r, dict) else r).upper()
            or (isinstance(r, dict) and "confused" in str(r.get("description") or "").lower())
            for r in (relics or [])
        )
        energy_supply = int(arch.get("energy_gen_cards", 0)) + (2 if has_energy_relic else 0)
        high_cost_cnt = int(arch.get("high_cost_cards", 0))
        avg_cost = float(arch.get("avg_cost", 1.0))
        play_cap_boss = any(
            any(bk in b_id for bk in ("KNOWLEDGE_DEMON", "CEREMONIAL_BEAST", "TEST_SUBJECT"))
            for b_id in boss_ids
        )

        if c_cost >= 2 and cand_e_gain == 0 and not has_snecko:
            congestion_thresh = 4 + energy_supply
            if high_cost_cnt >= congestion_thresh or avg_cost >= (1.38 + 0.14 * energy_supply):
                cong_pen = min(14.0, 5.0 + max(0, high_cost_cnt - congestion_thresh + 1) * 3.0)
                if play_cap_boss:
                    cong_pen *= 0.5
                score -= cong_pen

        if cand_e_gain > 0 and int(cand_atomic.get("turn_cost_delta") or 0) == 0 and (high_cost_cnt >= 3 or avg_cost >= 1.25):
            score += min(14.0, 6.0 + max(0, high_cost_cnt - 2) * 2.5)

        if c_cost == 0 and cand_star_cost == 0:
            draw_cnt_deck = int(arch.get("draw_cards", 0))
            zero_cnt_deck = int(arch.get("zero_cost_cards", 0))
            if cand_draw == 0 and cand_e_gain == 0 and cand_s_gain == 0 and ctype != "Power":
                if draw_cnt_deck <= 1 and (zero_cnt_deck >= 2 or len(deck) >= 16) and score < 72.0:
                    score -= min(10.0, 4.0 + max(0, zero_cnt_deck - 1) * 2.0)
                if play_cap_boss and cur_floor >= 5 and score < 74.0:
                    score -= 7.0
            elif draw_cnt_deck >= 3 and ctype != "Power":
                score += 4.0

        if play_cap_boss and cur_floor >= 5 and c_cost >= 2 and (cand_dmg >= 14 or cand_blk >= 12):
            score += 5.0

    # === ACT BOSS & UPCOMING POOL TARGETED DRAFTING ===
    if boss_ids:
        score += max(monster_engine.get_boss_draft_bonus(c, b_id, cur_floor) for b_id in boss_ids)
    else:
        score += monster_engine.get_boss_draft_bonus(c, "", cur_floor)
    pool_profile = monster_engine.resolve_upcoming_pool_profile(run_hist=run_history)
    if pool_profile is not None:
        elites_ahead = 0 if run_history.get("next_node_is_boss") else 1
        score += monster_engine.get_upcoming_pool_draft_bonus(
            c, pool_profile, cur_floor=cur_floor, elites_ahead=elites_ahead
        )
    # === STRICT DUPLICATE PENALTY (Scaled by macro duplicate_penalty_scale) ===
    if include_duplicate_penalty:
        dup_scale = float(get_macro_param("duplicate_penalty_scale", 1.0))
        card_count = max(arch["card_counts"].get(cname, 0), arch["card_counts"].get(cid, 0))
    else:
        dup_scale = 0.0
        card_count = 0
    if card_count >= 1:
        if cur_act >= 2 and card_count == 1:
            # Act 2+ keeps Act 1 tempo consistency intact while allowing 2nd copies of core scaling/engine cards
            if ctype == "Power":
                if cid in ["DEFRAGMENT", "FOOTWORK", "CAPACITOR", "LOOP", "INFLAME", "ACCURACY", "DARK_EMBRACE", "FEEL_NO_PAIN", "AFTERIMAGE", "WELL_LAID_PLANS"]:
                    score -= 6 * dup_scale
                else:
                    score -= 22 * dup_scale
            elif ctype == "Attack":
                if cid in ["BLADE_DANCE", "POMMEL_STRIKE", "BALL_LIGHTNING", "SWORD_BOOMERANG", "LEADING_STRIKE"]:
                    score -= 5 * dup_scale
                else:
                    score -= 16 * dup_scale
            else:
                if cid in ["ADRENALINE", "OFFERING", "PREPARED", "ACROBATICS", "BACKFLIP", "COOLHEADED", "SCRAWL", "CALCULATED_GAMBLE", "GLACIER", "CLOAK_AND_DAGGER", "BURNING_PACT", "LEG_SWEEP"]:
                    score -= 4 * dup_scale
                else:
                    score -= 14 * dup_scale
        elif ctype == "Power":
            if cid in ["DEFRAGMENT", "FOOTWORK", "CAPACITOR", "LOOP", "INFLAME", "ACCURACY"]:
                score -= (18 if card_count == 1 else 45 * card_count) * dup_scale
            else:
                score -= (35 * card_count) * dup_scale
        elif ctype == "Attack":
            if cid in ["BLADE_DANCE", "POMMEL_STRIKE", "BALL_LIGHTNING", "SWORD_BOOMERANG"]:
                score -= (14 if card_count == 1 else 30 * card_count) * dup_scale
            else:
                score -= (25 * card_count) * dup_scale
        else:
            if cid in ["ADRENALINE", "OFFERING", "PREPARED", "ACROBATICS", "BACKFLIP", "COOLHEADED", "SCRAWL", "CALCULATED_GAMBLE"]:
                score -= (12 if card_count == 1 else 28 * card_count) * dup_scale
            else:
                score -= (22 * card_count) * dup_scale
    return round(score, 1)


def is_infinite_upgrade_card(c):
    if not isinstance(c, dict):
        return False
    cid = str(c.get("id") or "").upper().replace("CARD.", "").strip()
    desc = str(c.get("description") or "").lower()
    try:
        max_upg = int(c.get("max_upgrade_level") or 0)
    except Exception:
        max_upg = 0
    return (
        max_upg > 1
        or cid == "DINGY_DAGGER"
        or "can be upgraded any number of times" in desc
    )


def is_card_upgradable(c):
    if not isinstance(c, dict):
        return False
    cid = str(c.get("id") or "").upper().replace("CARD.", "").strip()
    ctype = str(c.get("type") or "").strip()
    if ctype == "Quest" or is_status_or_curse_id(cid, ctype):
        return False
    if c.get("is_upgradable") is not None:
        return bool(c.get("is_upgradable"))
    if is_infinite_upgrade_card(c):
        try:
            max_upg = int(c.get("max_upgrade_level") or 0)
            cur_upg = int(c.get("current_upgrade_level") or 0)
            if max_upg > 1 and cur_upg >= max_upg:
                return False
        except Exception:
            pass
        return True
    cname = str(c.get("name") or "")
    return not (bool(c.get("is_upgraded")) or "+" in cname)


def evaluate_card_upgrade(c, deck=None, character=""):
    """
    Evaluates the net upgrade delta (升级收益) of a card already in deck/hand,
    querying /api/v1/wiki for exact base vs upgraded cost & description changes,
    without applying draft duplicate penalties.
    """
    if not is_card_upgradable(c):
        return -1000
    cid = c.get("id", "").upper().replace("CARD.", "").strip()
    cname = c.get("name", "")
    ctype = c.get("type", "")
    if is_status_or_curse_id(cid, ctype):
        return -1000
    if cid in _MULTIPLAYER_CARD_IDS:
        # Multiplayer-only cards are completely isolated from solo pools.
        return -200
    replay_cnt = get_card_replay_count(c)
    if "STRIKE_" in cid or cname == "Strike":
        return 44 if replay_cnt > 0 else 12
    if "DEFEND_" in cid or cname == "Defend":
        return 48 if replay_cnt > 0 else 10
    base_tier = evaluate_card_dynamic_semantics(c, character=character)
    
    # 1. Base anchor reduced to base_tier * 0.20 (prioritizing marginal upgrade improvements)
    delta_score = base_tier * 0.20

    arch = analyze_deck_archetype(deck or [], character)
    if cid == "PREPARED" and "SILENT_DISCARD" not in arch["synergies"]:
        delta_score -= 28
    if cid in ["SUBROUTINE", "STORM"] and arch.get("powers", 0) < 2:
        delta_score -= 45
    if arch.get("non_starter_attacks", 0) <= 3 and ctype == "Attack":
        delta_score += 18

    # 2. Semantic qualitative leaps (Armaments all-upgrade, True Grit targeted exhaust, Apparition non-ethereal)
    if cid == "MAD_SCIENCE":
        desc_chk = (c.get("description") or "").lower()
        if any(k in desc_chk for k in ["draw 3", "energy", "powers cost", "strength", "2 additional times", "3 times"]):
            return 68.0
        return 48.0
    elif cid == "ARMAMENTS":
        unupg_cnt = sum(1 for dc in (deck or []) if is_card_upgradable(dc))
        delta_score += 60.0 + min(24.0, unupg_cnt * 3.0)
    elif cid == "TRUE_GRIT":
        delta_score += 38.0
    elif cid == "APPARITION":
        delta_score += 55.0

    wiki_entry = get_wiki_card(cid, cname)
    b_desc = ""
    u_desc = ""
    if wiki_entry and wiki_entry.get("base") and wiki_entry.get("upgraded"):
        b = wiki_entry["base"]
        u = wiki_entry["upgraded"]
        b_desc = (b.get("description") or "").lower()
        u_desc = (u.get("description") or "").lower()
        sdiff = diff_card_upgrade(c, b, u)
        adiffs = sdiff.get("atomic_diffs") or {}

        cost_reduction = -int(sdiff.get("cost_diff") or 0)
        if cost_reduction > 0:
            delta_score += 55 * cost_reduction

        star_reduction = -int(sdiff.get("star_cost_diff") or 0)
        if star_reduction > 0:
            delta_score += 35 * star_reduction

        if "exhaust" in b_desc and "exhaust" not in u_desc:
            delta_score += 38
        if "retain" in u_desc and "retain" not in b_desc:
            delta_score += 32
        if "innate" in u_desc and "innate" not in b_desc:
            delta_score += 25

        if sdiff.get("has_semantic_leap"):
            leap_val = sdiff.get("leap_summary") or ""
            if isinstance(leap_val, (list, tuple)):
                leap_txt = " ".join(str(item) for item in leap_val).lower()
            else:
                leap_txt = str(leap_val).lower()
            if "all cards" in leap_txt:
                if cid != "ARMAMENTS":
                    delta_score += 60.0
            elif "targeted" in leap_txt:
                if cid != "TRUE_GRIT":
                    delta_score += 38.0
            elif "ethereal" in leap_txt:
                # Removing Ethereal alone (e.g. Echo Form+) is a low-priority upgrade
                # compared to cost reductions or scaling stats like Focus+/Orb Slots+.
                # Apparition is handled explicitly above (+55.0).
                if cid != "APPARITION":
                    delta_score += 10.0
            else:
                delta_score += 25.0

        draw_diff = int(adiffs.get("draw") or 0)
        if draw_diff > 0:
            delta_score += 26.0 * draw_diff
        star_gen_diff = int(adiffs.get("star_gain") or 0)
        if star_gen_diff > 0:
            delta_score += 32 * star_gen_diff
        energy_gen_diff = int(adiffs.get("energy_gain") or 0)
        if energy_gen_diff > 0:
            delta_score += 45 * energy_gen_diff
        next_turn_energy_diff = int(adiffs.get("next_turn_energy") or 0)
        if next_turn_energy_diff > 0:
            delta_score += 32 * next_turn_energy_diff

        scaling_keys = ("strength", "dexterity", "focus", "channel_count")
        for sk in scaling_keys:
            if int(adiffs.get(sk) or 0) > 0:
                delta_score += int(adiffs[sk]) * 35
        orb_slots_diff = int(adiffs.get("orb_slots") or 0)
        if orb_slots_diff > 0:
            delta_score += orb_slots_diff * 30

        dmg_diff = int(adiffs.get("damage") or 0)
        if dmg_diff > 0:
            hits_diff = int(adiffs.get("hits") or 0)
            if "all enemies" in u_desc:
                delta_score += dmg_diff * 13
            elif hits_diff > 0 or int(sieve_card_text(u, in_combat=False).get("atomic", {}).get("hits") or 1) >= 2:
                delta_score += dmg_diff * 11
            else:
                delta_score += dmg_diff * 6

        for sk in ("block", "poison", "doom", "forge", "summon", "vulnerable", "weak"):
            dv = int(adiffs.get(sk) or 0)
            if dv > 0:
                if sk == "poison" and "at the start of your turn" in u_desc and "all enemies" in u_desc:
                    delta_score += dv * 24
                else:
                    delta_score += dv * (10 if sk not in ("block",) else 6)
    elif is_infinite_upgrade_card(c):
        delta_score += 24.0

    # 3. Single-combat cycle frequency multiplier
    c_desc_low = (c.get("description") or "").lower()
    is_exhaust_card = ("exhaust" in u_desc or "exhaust" in c_desc_low) and cid not in ["APOTHEOSIS", "APPARITION"]
    raw_cost = get_card_energy_cost(c, 3)
    if is_exhaust_card:
        delta_score *= 0.68
    elif raw_cost <= 1 and ctype != "Power":
        delta_score *= 1.28

    if is_infinite_upgrade_card(c):
        delta_score += 12.0 if raw_cost == 0 else 8.0
    if replay_cnt > 0:
        delta_score *= (1.0 + 0.65 * replay_cnt)
    return round(delta_score, 1)


_NON_ATTACK_INTENT_TYPES_DRAFT = frozenset({
    "statuscard", "status", "heal", "summon", "escape",
    "unknown", "hidden", "carddebuff", "buff", "debuff",
    "defend", "block", "sleep", "stun",
})


def evaluate_retain_target(c, deck=None, character="", state=None):
    """
    Evaluates which card in hand/deck should receive Retain (e.g., Snap, Well-Laid Plans, Steady enchantment).
    Strictly excludes Quest cards (Spoils Map), Ethereal cards, Statuses, Curses, Powers, and cards that already Retain.
    In combat, accounts for remaining energy, unblocked damage, and avoids wasting Retain on 0-cost cards about to be played
    or unplayable 3-cost situational bricks (like End of Days with 0 Doom).
    """
    cid = c.get("id", "").upper().replace("CARD.", "").strip()
    cname = c.get("name", "")
    ctype = c.get("type", "")
    crarity = c.get("rarity", "")
    desc = (c.get("description") or "").lower()
    kw_names = [str(k.get("name", "")).lower() for k in (c.get("keywords") or []) if isinstance(k, dict)]

    if (
        ctype in ["Status", "Curse", "Quest"]
        or crarity == "Quest"
        or "quest" in kw_names
        or is_status_or_curse_id(cid, ctype)
        or any(q in cid for q in ["SPOILS_MAP", "DOWSING", "BYRDONIS_EGG", "LANTERN_KEY"])
    ):
        return -2000
    if "ethereal" in desc or any("ethereal" in k for k in kw_names):
        return -1000
    if "retain" in desc or any("retain" in k for k in kw_names):
        return -500
    if ctype == "Power":
        return -200

    c_cost = get_card_energy_cost(c, 3)
    base_tier = evaluate_card_dynamic_semantics(c, character=character)
    is_defensive = is_block_card(c) or applies_weak_or_str_down(c) or cid in ["BODYGUARD", "DELAY", "GLACIER", "CLOAK_OF_STARS", "LEG_SWEEP", "PIERCING_WAIL"]
    bonus = 20 if is_defensive else (12 if applies_vulnerable(c) else 0)
    if cid in ["DEFEND", "DEFEND_IRONCLAD", "DEFEND_SILENT", "DEFEND_DEFECT", "DEFEND_REGENT", "DEFEND_NECROBINDER", "DEFEND_FOOL"] or cname == "Defend":
        bonus = 32
    elif cid == "BODYGUARD":
        bonus = 40
    elif cid in ["UNLEASH", "RATTLE"]:
        bonus = 36
    elif cid == "END_OF_DAYS":
        # End of Days (3-cost Doom execute) is a brick to hold in hand early unless an enemy has meaningful Doom!
        bonus = -45
    if (cid in ["STRIKE", "STRIKE_IRONCLAD", "STRIKE_SILENT", "STRIKE_DEFECT", "STRIKE_REGENT", "STRIKE_NECROBINDER", "STRIKE_FOOL"] or cname == "Strike") and not c.get("is_upgraded"):
        bonus = -25
    if c.get("is_upgraded"):
        bonus += 10
    bonus += get_card_enchantment_bonus(c)

    # Combat-specific context adjustments when selecting a card in hand (e.g. Snap)
    if isinstance(state, dict):
        player = state.get("player", {}) or {}
        rem_energy = int(player.get("energy") or 0)
        # Avoid putting Retain on a 0-cost card (e.g. Squeeze / Fetch) when it can and will be played immediately this turn!
        if c_cost == 0 and str(c.get("cost", "")).strip() == "0" and c.get("can_play", True) and cid not in {"DEFLECT", "FINESSE"}:
            bonus -= 65
        # If we still have energy to play this card this turn and it's a basic Attack, deprioritize retaining it
        if rem_energy >= c_cost and ctype == "Attack" and cid not in {"UNLEASH", "RATTLE"}:
            bonus -= 20
        # Check if we are currently taking unblocked damage this turn
        battle = state.get("battle", {}) or {}
        inc_dmg = 0
        for en in (battle.get("enemies") or []):
            if en.get("hp", 0) > 0:
                for intent in (en.get("intents") or []):
                    itype_l = str(intent.get("type") or "").strip().lower()
                    if itype_l in _NON_ATTACK_INTENT_TYPES_DRAFT and "attack" not in itype_l and "blow" not in itype_l:
                        continue
                    lbl = str(intent.get("label", "")).strip()
                    m_x = re.match(r"^(\d+)\s*[xX×]\s*(\d+)", lbl)
                    if m_x:
                        inc_dmg += int(m_x.group(1)) * int(m_x.group(2))
                    else:
                        m_num = re.match(r"^(\d+)\b", lbl)
                        if m_num:
                            inc_dmg += int(m_num.group(1))
        cur_blk = int(player.get("block") or 0) + sum(p.get("hp", 0) for p in (player.get("pets") or []) if p.get("alive"))
        if inc_dmg <= cur_blk:
            # Safe this turn -> strongly prefer retaining Block / Summon cards or scaling finishers for next turn!
            if is_defensive:
                bonus += 28
            elif cid in ["UNLEASH", "RATTLE", "BUBBLE_BUBBLE"]:
                bonus += 22

    return base_tier + bonus


def evaluate_enchant_target_gain(c, enchant_type, deck=None, character=""):
    """
    Evaluates the net marginal gain delta V(enchant, c) of applying `enchant_type` to card `c`.
    Used in Phase 1 (Event option evaluation across valid deck targets) and
    Phase 2 (Card selection screen for applying the enchantment).
    Strictly follows STS2 mechanics from Spire Codex / slaythespire2.net.
    """
    cid = str(c.get("id") or "").upper().replace("CARD.", "").strip()
    cname = str(c.get("name") or "")
    ctype = str(c.get("type") or "Skill")
    desc = (c.get("description") or "").lower()
    cost_str = str(c.get("cost", "1")).strip().upper()
    is_x_cost = (cost_str == "X" or ("x" in desc and bool(re.search(r"\bcosts?\s+x\b|\bx\s+times\b", desc))))
    raw_cost = 0 if cost_str == "0" else (int(cost_str) if cost_str.isdigit() else 1)

    etype = str(enchant_type or "").upper().strip()

    # Existing enchantment check: cannot re-enchant an already enchanted card
    if c.get("enchantment") or c.get("is_enchanted"):
        return -1000.0
    # Statuses / Curses cannot be enchanted
    if is_status_or_curse_id(cid, ctype):
        return -1000.0
    if cid in _MULTIPLAYER_CARD_IDS:
        # Multiplayer-only cards are completely isolated from solo pools.
        return -200.0

    # 1. SLITHER (Wood Carvings: Snake): Cost becomes random 0..3 (expected 1.5) when drawn
    if "SLITHER" in etype or "SNAKE" in etype:
        if is_x_cost or raw_cost <= 1:
            return -500.0  # Ruining 0-cost or 1-cost cards
        base_val = evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False)
        if raw_cost >= 3:
            # 3+ cost powerhouses (Bludgeon, Demon Form, Echo Form, Sunder, Reaper Form, Bullet Time, etc.)
            return 90.0 + min(15.0, max(0.0, (base_val - 70) * 0.3))
        elif raw_cost == 2:
            if base_val >= 72:
                return 52.0
            return 35.0
        return -500.0

    # 2. SHARP / SHARP 2 (Self-Help Book): +2 damage on Attacks
    if "SHARP" in etype:
        if ctype != "Attack":
            return -500.0
        # Multi-hit or 0-cost attacks benefit massively
        is_multi_hit = any(w in desc for w in ["times", "twice", "3 times", "4 times", "5 times"]) or cid in [
            "TWIN_STRIKE", "SWORD_BOOMERANG", "FINISHER", "RICOCHET", "DAGGER_SPRAY", "THRASH", "SPITE", "DISMANTLE", "TEAR_ASUNDER"
        ]
        if is_multi_hit:
            return 72.0
        if raw_cost == 0:
            return 60.0
        if raw_cost >= 2:
            return 24.0
        return 38.0

    # 3. NIMBLE / NIMBLE 2 (Self-Help Book): +2 Block on Skills
    if "NIMBLE" in etype:
        if ctype != "Skill":
            return -500.0
        if not is_block_card(c) and "block" not in desc:
            return -200.0  # Pure draw/energy skill has no block to enhance
        if raw_cost <= 1:
            return 55.0
        return 32.0

    # 4. SWIFT / SWIFT 2 (Self-Help Book): Draw 2 cards the first time this Power is played
    if "SWIFT" in etype:
        if ctype != "Power":
            return -500.0
        if raw_cost >= 2:
            return 62.0
        return 42.0

    # 5. SPIRAL (Spiraling Whirlpool: Observe): Grants Replay 1 to Strike or Defend
    if "SPIRAL" in etype:
        is_strike = cid.startswith("STRIKE_") or cname.replace("+", "").strip() == "Strike"
        is_defend = cid.startswith("DEFEND_") or cname.replace("+", "").strip() == "Defend"
        if not (is_strike or is_defend):
            return -500.0
        is_upg = c.get("is_upgraded", False) or "+" in cname
        if is_defend:
            return 75.0 if is_upg else 60.0
        if is_strike:
            return 50.0 if is_upg else 40.0
        return -500.0

    # 6. STEADY (Waterlogged Scriptorium: Retain): Retain this card
    if "STEADY" in etype or "RETAIN" in etype:
        return float(evaluate_retain_target(c, deck=deck, character=character))

    # 7. CORRUPTED (Symbiote): Attacks deal +50% damage but lose 2 HP when played
    if "CORRUPTED" in etype:
        if ctype != "Attack":
            return -500.0
        # High damage / finisher attack
        base_dmg = 0
        m_d = re.search(r"deal\s+(\d+)\s+damage", desc)
        if m_d:
            base_dmg = int(m_d.group(1))
        if base_dmg >= 18 or cid in ["BLUDGEON", "HAND_OF_GREED", "KNOCKOUT_BLOW", "BURY", "METEOR_STRIKE"]:
            return 45.0
        if raw_cost == 0 or "times" in desc:
            return -100.0  # Spams self-harm
        return 15.0

    # 8. PERFECT_FIT (Field of Man-Sized Holes: Put on top of draw pile on shuffle)
    if "PERFECT_FIT" in etype:
        base_val = evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False)
        if ctype == "Power" or base_val >= 75:
            return 48.0
        return 20.0

    # 9. SOULS_POWER (Grave of the Forgotten: Remove Exhaust)
    if "SOULS_POWER" in etype:
        if "exhaust" in desc and ctype != "Power":
            base_val = evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False)
            return 40.0 + (base_val * 0.2)
        return -200.0

    # 10. INSTINCT (Tri-Boomerang: This card's attack damage is doubled)
    if "INSTINCT" in etype:
        if ctype != "Attack":
            return -500.0
        hit_dmg = 0
        hits = 1
        m_dmg = re.search(r"deal\s+(\d+)\s+damage", desc)
        if m_dmg:
            hit_dmg = int(m_dmg.group(1))
        elif cid == "BLUDGEON":
            hit_dmg = 42 if (c.get("is_upgraded") or "+" in cname) else 32
        elif cid == "METEOR_STRIKE":
            hit_dmg = 30 if (c.get("is_upgraded") or "+" in cname) else 24
        elif cid.startswith("STRIKE_") or cname.replace("+", "").strip() == "Strike":
            hit_dmg = 9 if (c.get("is_upgraded") or "+" in cname) else 6

        if "twice" in desc or cid == "TWIN_STRIKE":
            hits = 2
        elif "thrice" in desc or "three times" in desc or "3 times" in desc or cid == "SWORD_BOOMERANG":
            hits = 3
        else:
            m_h = re.search(r"(\d+)\s+times", desc)
            if m_h:
                hits = int(m_h.group(1))

        if hit_dmg == 0:
            m_any = re.search(r"(\d+)", desc)
            if m_any:
                hit_dmg = int(m_any.group(1))

        total_dmg = hit_dmg * hits
        if total_dmg <= 0:
            return -200.0
        return min(110.0, total_dmg * 3.2 + (18.0 if hits >= 2 else 0.0) + (12.0 if raw_cost >= 2 else 0.0))

    # 11. GOOPY (Pael's Claw: Defends get Exhaust, permanent +1 block on play across runs)
    if "GOOPY" in etype:
        is_defend = cid.startswith("DEFEND_") or cname.replace("+", "").strip() == "Defend"
        if not is_defend:
            return -500.0
        return 25.0

    # 12. VIGOROUS (Stone of All Time: The first time this card is played, it deals X additional damage)
    # Only Attacks can be enchanted; multi-hit and AoE Attacks yield the highest burst value.
    if "VIGOROUS" in etype:
        if ctype != "Attack":
            return -500.0
        eff_hits = 1.0
        if "twice" in desc or cid in ["TWIN_STRIKE", "DAGGER_SPRAY"]:
            eff_hits = 2.0
        elif "thrice" in desc or "three times" in desc or "3 times" in desc or cid == "SWORD_BOOMERANG":
            eff_hits = 3.0
        else:
            m_h = re.search(r"(\d+)\s+times", desc)
            if m_h:
                eff_hits = float(max(1, int(m_h.group(1))))
            elif is_x_cost and "x times" in desc:
                eff_hits = 3.0
            elif "for each attack" in desc or cid == "FINISHER":
                eff_hits = 2.5

        is_aoe = ("all enemies" in desc) or (str(c.get("target_type") or "") == "AllEnemies")
        aoe_bonus = 10.0 if is_aoe else 0.0
        cost_adj = 8.0 if raw_cost == 0 else (0.0 if raw_cost == 1 else -4.0)
        is_starter_strike = cid.startswith("STRIKE_") or cname.replace("+", "").strip() == "Strike"
        starter_pen = -4.0 if is_starter_strike else 0.0
        setup_pen = -6.0 if ("for each attack" in desc or cid == "FINISHER") else 0.0
        if eff_hits >= 2.0:
            return 45.0 + eff_hits * 18.0 + aoe_bonus + cost_adj + setup_pen
        return 28.0 + aoe_bonus + cost_adj + starter_pen

    # Default general enchant
    return evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False) * 0.4


def evaluate_potion_quality(pot, character=""):
    """
    Scores a potion (0..100) for reward claiming, slot replacement, shop purchasing, and combat conservation.
    """
    pid = str(pot.get("potion_id") or pot.get("id") or "").upper()
    pname = str(pot.get("potion_name") or pot.get("name") or "").lower()
    pdesc = str(pot.get("potion_description") or pot.get("description") or "").lower()
    char_low = (character or run_history.get("character", "")).lower()

    if "snecko" in pname or "SNECKO" in pid:
        return 20
    if ("orb slot" in pdesc or "focus" in pdesc or "ESSENCE_OF_DARKNESS" in pid or "essence of darkness" in pname) and "defect" not in char_low:
        return 5
    if ("star" in pname or "STAR_POTION" in pid) and "regent" not in char_low:
        return 5
    if ("soul" in pname or "summon" in pdesc or "BONE_BREW" in pid or "POT_OF_GHOULS" in pid) and "necrobinder" not in char_low:
        # Bone Brew (Summon 15) / Pot of Ghouls (2 Souls) are off-kit outside Necrobinder, though Souls can still exhaust/draw
        if "BONE_BREW" in pid or "bone brew" in pname:
            return 12

    if "fairy" in pname or "revive" in pdesc or "FAIRY" in pid:
        return 100
    if "AMBERGRIS" in pid or "ambergris" in pname or ("50% of your max hp" in pdesc and "extra turn" in pdesc):
        return 98
    if "ghost" in pname or "intangible" in pdesc or "GHOST_IN_A_JAR" in pid:
        return 95
    if "ENTROPIC_BREW" in pid or "entropic" in pname or "empty potion slots with random potions" in pdesc:
        return 92
    if "LUCKY_TONIC" in pid or "lucky tonic" in pname or "1 buffer" in pdesc:
        return 90
    if "SHACKLING_POTION" in pid or "shackling" in pname or ("lose 7 strength" in pdesc and "all enemies" in pdesc):
        return 90
    if "blood" in pname or "regen" in pname or "fruit" in pname or "heal" in pdesc or "max hp" in pdesc:
        return 90
    if "BEETLE_JUICE" in pid or "beetle juice" in pname or "30% less damage" in pdesc:
        return 88
    if "GLOWWATER" in pid or "glowwater" in pname or ("exhaust your hand" in pdesc and "draw" in pdesc):
        return 85
    if "DUPLICATOR" in pid or "duplicator" in pname or "next card is played an extra time" in pdesc:
        return 85
    if "LIQUID_MEMORIES" in pid or "memories" in pname or ("discard pile into your hand" in pdesc and "free to play" in pdesc):
        return 85
    if any(k in pname for k in ["heart of iron", "capacity", "essence", "droplet of precognition"]):
        return 85
    if "DISTILLED_CHAOS" in pid or "distilled chaos" in pname or "BOTTLED_POTENTIAL" in pid or "bottled potential" in pname:
        return 82
    if any(k in pname for k in ["dexterity", "strength", "focus", "liquid bronze", "thorns"]) and "lose" not in pdesc:
        return 80
    if any(k in pname for k in ["gambler", "mazaleth", "soldier", "gigantification", "orobic", "cosmic concoction", "touch of insanity"]):
        return 78
    if "BLESSING_OF_THE_FORGE" in pid or "blessing of the forge" in pname:
        return 76
    if "POWER_POTION" in pid or ("power potion" in pname):
        return 76
    if "CRYSTALLINE_EUPHORIA" in pid or "crystalline euphoria" in pname:
        return 75
    if any(k in pname for k in ["ship in a bottle", "fortifier"]):
        return 72
    if any(k in pname for k in ["fire", "explosive", "block", "swift", "energy", "cure all", "fysh oil"]):
        return 70
    if any(k in pname for k in ["radiant", "clarity", "binding", "stable serum", "potion-shaped rock", "rock"]):
        return 64
    if any(k in pname for k in ["flex", "speed", "weak", "vulnerable", "poison", "doom", "powdered demise", "cunning"]):
        return 52
    if "FOUL_POTION" in pid or "foul potion" in pname:
        return 45
    if any(k in pname for k in ["attack", "skill", "power", "colorless"]):
        return 42
    return 55

def evaluate_deck_card_retention(c, deck=None, character="", is_transform=False, arch=None):
    """
    Scores how valuable a card currently in the deck is to KEEP when removing or transforming.
    Lower score = higher priority to remove or transform!
    """
    cid = c.get("id", "").upper().replace("CARD.", "").strip()
    cname = c.get("name", "")
    cname_clean = cname.replace("+", "").strip()
    ctype = c.get("type", "")
    crarity = c.get("rarity", "")
    desc = (c.get("description") or "").lower()
    kw_names = [str(k.get("name", "")).lower() for k in (c.get("keywords") or []) if isinstance(k, dict)]

    # 1. Quest cards: NEVER remove or transform
    if (
        ctype == "Quest"
        or crarity == "Quest"
        or "quest" in kw_names
        or any(q in cid for q in ["SPOILS_MAP", "DOWSING", "BYRDONIS_EGG", "LANTERN_KEY"])
    ):
        return 10000

    # 2. Eternal cards & Ascender's Bane: cannot be removed/transformed
    if "ASCENDERS_BANE" in cid or "eternal" in desc or "eternal" in kw_names:
        return 10000

    # 3. Guilty: let it self-remove after 5 combats
    if "GUILTY" in cid or "guilty" in cname.lower() or "removed from your deck after" in desc:
        return 10000

    # 4. Curses: NEVER transform, ONLY remove!
    is_curse = (ctype == "Curse") or is_status_or_curse_id(cid, ctype)
    if is_curse:
        if is_transform:
            return 10000
        return -900 if cid in {"REGRET", "BAD_LUCK", "NORMALITY", "DECAY", "DOUBT", "SHAME", "ENTHRALLED"} else -800

    if arch is None:
        if deck is None:
            deck = get_current_deck()
        if not character:
            character = run_history.get("character", "")
        arch = analyze_deck_archetype(deck or [], character)
    cur_floor = run_history.get("floor", 1)
    is_upg = bool(c.get("is_upgraded") or cname.endswith("+"))

    enc_bonus = get_card_enchantment_bonus(c)
    replay_cnt = get_card_replay_count(c)

    # 5. Basic Strike: lower efficiency the further the run goes & as non-starter attacks are added (UNLESS enchanted/Replay!)
    if cid.startswith("STRIKE_") or cname_clean == "Strike":
        if replay_cnt > 0 or enc_bonus > 0:
            return (65 if is_upg else 52) + enc_bonus
        base = 20 if is_upg else 8
        decay = arch.get("non_starter_attacks", 0) * 4 + cur_floor
        return base - decay

    # 6. Basic Defend: kept above basic Strike unless we have excessive block cards (PROTECTED if enchanted/Replay!)
    if cid.startswith("DEFEND_") or cname_clean == "Defend":
        if replay_cnt > 0 or enc_bonus > 0:
            return (78 if is_upg else 65) + enc_bonus
        base = 30 if is_upg else 18
        excess_block_decay = max(0, arch.get("blocks", 4) - 5) * 3
        return base - excess_block_decay

    # 7. All other cards: evaluate efficiency + synergy with the rest of the deck (excluding duplicate penalty)
    other_cards = [x for x in (deck or []) if x is not c]
    raw_score = evaluate_card(c, deck=other_cards, character=character, include_duplicate_penalty=False, arch=arch)
    if raw_score < 0:
        return -50
    return raw_score + (12 if is_upg else 0)

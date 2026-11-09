import re
from .config import CARD_PRIORITIES, STATUS_AND_CURSE_IDS
from .state import run_history, get_current_deck, get_wiki_card
from .adaptive import (
    get_adaptive_card_adjustment,
    get_macro_param,
    check_and_handle_card_rework,
    compute_relic_card_synergy,
)

# Static expected role map for zero-latency rework detection when a game patch changes a known card's core purpose
STATIC_EXPECTED_ROLES = {
    "STORM": "Power",
    "SUBROUTINE": "Power",
    "ECHO_FORM": "Power",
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


def is_block_card(card):
    if card.get("type") == "Power":
        return False
    cid = card.get("id", "").upper()
    name = card.get("name", "").lower()
    desc = card.get("description", "").lower()
    # Dynamic text check first so reworked cards that lost Block are never misclassified as block cards!
    if desc:
        if "block" in desc and card.get("type") in ["Skill", "Attack"] and "unblocked" not in desc:
            return True
        if "block" not in desc and "shield" not in name and "defend" not in name:
            return False
    if any(k in cid for k in [
        "DEFEND", "DEFY", "CHARGE_BATTERY", "BOOT_SEQUENCE", "LEAP", "GLACIER",
        "IMPERVIOUS", "FLAME_BARRIER", "DODGE_AND_ROLL", "LEG_SWEEP", "BLUR",
        "BACKFLIP", "DEFLECT", "GRAVE_WARDEN", "BODYGUARD", "ULTIMATE_DEFEND",
        "FINESSE", "TRUE_GRIT", "SHRUG_IT_OFF", "ARMAMENTS", "TAUNT", "COLOSSUS",
        "EVIL_EYE", "BLOOD_WALL", "IRON_WAVE", "DASH", "CLOAK_AND_DAGGER", "SURVIVOR",
        "ESCAPE_PLAN", "UNTOUCHABLE", "HOLOGRAM", "COMPACT", "GLASSWORK", "SHADOW_SHIELD",
        "BOOST_AWAY", "FIGHT_THROUGH", "GENETIC_ALGORITHM", "FISTICUFFS", "HAND_TRICK",
        "COSMIC_INDIFFERENCE", "CLOAK_OF_STARS", "REFLECT", "BULWARK", "PATTER",
        "PARTICLE_WALL", "GLITTERSTREAM", "GATHER_LIGHT", "MANIFEST_AUTHORITY",
        "DELAY", "PULL_AGGRO", "NEGATIVE_PULSE", "MELANCHOLY", "MIRAGE"
    ]):
        return True
    if "defend" in name or "shield" in name:
        return True
    return False


def applies_vulnerable(card):
    cid = card.get("id", "").upper()
    desc = card.get("description", "").lower()
    if desc:
        return "vulnerable" in desc
    return any(w in cid for w in [
        "BASH", "UPPERCUT", "THUNDERCLAP", "TREMBLE", "TAUNT", "MOLTEN_FIST",
        "EXPOSE", "DEBILITATE", "PUTREFY", "BEAM_CELL", "FEAR", "DOMINATE",
        "HIGH_FIVE", "FALLING_STAR", "GAMMA_BLAST", "KNOW_THY_PLACE"
    ])


def applies_weak_or_str_down(card):
    cid = card.get("id", "").upper()
    desc = card.get("description", "").lower()
    if desc:
        return "weak" in desc or ("lose" in desc and "strength" in desc) or ("-" in desc and "strength" in desc)
    return any(w in cid for w in [
        "NEUTRALIZE", "LEG_SWEEP", "UPPERCUT", "MALAISE", "PIERCING_WAIL",
        "DARK_SHACKLES", "GO_FOR_THE_EYES", "FALLING_STAR", "KNOW_THY_PLACE",
        "ENFEEBLING_TOUCH", "PUTREFY", "CRUSH_UNDER", "DEFY", "HAZE",
        "SUCKER_PUNCH", "DEATHBRINGER", "NULL", "GAMMA_BLAST"
    ])


def evaluate_card_dynamic_semantics(c, arch=None, character=""):
    """
    Pure text-driven semantic card evaluator used for unknown new cards OR zero-latency reworked cards
    whose static ID rating in CARD_PRIORITIES no longer matches their actual runtime description.
    """
    ctype = c.get("type", "Skill")
    if ctype in ["Status", "Curse"]:
        return -1000
    desc = (c.get("description") or "").lower()
    cost = get_card_energy_cost(c, 3)
    star_cost = get_card_star_cost(c)
    eff_cost = max(0.6, cost + 0.55 * star_cost)

    score = 42.0
    rarity = c.get("rarity", "")
    if rarity == "Rare":
        score += 14.0
    elif rarity == "Uncommon":
        score += 7.0

    # Parse direct damage & hits
    m_dmg = re.search(r"deal\s+(\d+)\s+damage", desc)
    if m_dmg:
        dmg = int(m_dmg.group(1))
        hits = 1
        if "twice" in desc:
            hits = 2
        elif "thrice" in desc or "three times" in desc:
            hits = 3
        else:
            m_t = re.search(r"(\d+)\s+times", desc)
            if m_t:
                hits = int(m_t.group(1))
        total_dmg = dmg * hits
        if "all enemies" in desc:
            total_dmg *= 1.45
        score += (total_dmg / eff_cost) * 2.2

    # Parse block
    m_blk = re.search(r"gain\s+(\d+)\s+block", desc)
    if m_blk:
        blk = int(m_blk.group(1))
        score += (blk / eff_cost) * 2.1

    # Parse draw & energy/star generation
    m_draw = re.search(r"draw\s+(\d+)\s+card", desc)
    if m_draw:
        score += int(m_draw.group(1)) * (11.0 if cost <= 1 else 7.0)
    elif "draw a card" in desc:
        score += 9.0 if cost <= 1 else 5.0

    if re.search(r"gain\s+.*?(?:energy|\[energy)", desc):
        score += 18.0
    if re.search(r"gain\s+.*?(?:star|\[star)", desc):
        score += 14.0

    # Scaling & debuffs
    for kw, val in [
        ("vulnerable", 10.0),
        ("weak", 10.0),
        ("strength", 13.0),
        ("dexterity", 13.0),
        ("focus", 15.0),
        ("channel", 11.0),
        ("evoke", 9.0),
        ("poison", 11.0),
        ("doom", 10.0),
        ("forge", 11.0),
        ("osty", 10.0),
        ("retain", 6.0),
    ]:
        if kw in desc:
            score += val

    # Penalize self-harm or clunky high cost without immediate payoff
    if re.search(r"(?:lose|take)\s+\d+\s+(?:hp|damage)", desc):
        score -= 10.0
    if cost >= 3 and "energy" not in desc:
        score -= 8.0

    return round(max(15.0, min(96.0, score)), 1)


def analyze_deck_archetype(deck, character=""):
    analysis = {
        "total_cards": len(deck),
        "attacks": 0,
        "non_starter_attacks": 0,
        "blocks": 0,
        "powers": 0,
        "draw_energy": 0,
        "poison_appliers": 0,
        "discard_enablers": 0,
        "create_enablers": 0,
        "status_creators": 0,
        "necro_debuffers": 0,
        "star_generators": 0,
        "non_starter_star_gen": 0,
        "star_gen_total": 0,
        "star_spenders": 0,
        "star_spend_total": 0,
        "forge_cards": 0,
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

        if card_type == "Attack":
            analysis["attacks"] += 1
            if "STRIKE_" not in card_id and card_name != "Strike":
                analysis["non_starter_attacks"] += 1
        elif card_type == "Power":
            if card_id not in ["SUBROUTINE", "STORM"]:
                analysis["powers"] += 1

        if "block" in desc or (not desc and any(k in card_id for k in ["DEFEND", "DEFY", "GLACIER", "BLUR", "PARRY", "BULWARK"])):
            analysis["blocks"] += 1

        if any(w in desc for w in ["draw", "energy", "gain [star", "retain"]):
            analysis["draw_energy"] += 1

        # True Poison appliers (driven by description when present so reworked cards are accurately counted)
        if ("poison" in desc and "apply" in desc) or (not desc and any(w in card_id for w in ["DEADLY_POISON", "POISONED_STAB", "BOUNCING_FLASK", "NOXIOUS_FUMES", "HAZE", "OUTBREAK", "SNAKEBITE", "ENVENOM", "CORROSIVE_WAVE"])):
            analysis["poison_appliers"] += 1
            analysis["synergies"].add("SILENT_POISON")

        # True Discard enablers
        if ("discard" in desc and "sly" not in desc) or (not desc and any(w in card_id for w in ["SURVIVOR", "ACROBATICS", "DAGGER_THROW", "PREPARED", "CALCULATED_GAMBLE", "TOOLS_OF_THE_TRADE", "HIDDEN_DAGGERS", "STORM_OF_STEEL", "SHADOW_STEP"])):
            analysis["discard_enablers"] += 1
            if analysis["discard_enablers"] >= 3:
                analysis["synergies"].add("SILENT_DISCARD")

        # True Card Creation enablers
        if any(w in card_id for w in [
            "BLADE_DANCE", "CLOAK_AND_DAGGER", "INFINITE_BLADES", "STORM_OF_STEEL",
            "HIDDEN_DAGGERS", "FAN_OF_KNIVES", "LEADING_STRIKE", "SEVERANCE",
            "CAPTURE_SPIRIT", "GRAVE_WARDEN", "DIRGE", "QUASAR", "MANIFEST_AUTHORITY",
            "SPECTRUM_SHIFT", "CALL_OF_THE_VOID", "WHITE_NOISE", "CREATIVE_AI",
            "INFERNAL_BLADE", "STOKE", "ANGER"
        ]) or "add a " in desc or "create " in desc:
            analysis["create_enablers"] += 1

        if any(w in card_id for w in ["OVERCLOCK", "TURBO", "GUNK_UP", "BOOST_AWAY", "FIGHT_THROUGH"]):
            analysis["status_creators"] += 1
        if any(w in card_id for w in ["DEBILITATE", "ENFEEBLING_TOUCH", "PUTREFY", "SCOURGE", "BLIGHT_STRIKE", "FEAR"]) or any(w in desc for w in ["weak", "vulnerable", "doom", "scourge", "putrefy", "debilitate", "enfeebling", "fear"]):
            analysis["necro_debuffers"] += 1

        if any(w in card_id for w in ["BLADE_DANCE", "SHIV", "ACCURACY", "CLOAK_AND_DAGGER", "AFTERIMAGE", "INFINITE_BLADES", "FAN_OF_KNIVES", "PHANTOM_BLADES", "HIDDEN_DAGGERS"]) or "shiv" in desc:
            analysis["synergies"].add("SILENT_SHIV")

        TRUE_STAR_GEN_IDS = {"VENERATE", "GLOW", "SOLAR_STRIKE", "GATHER_LIGHT", "HIDDEN_CACHE", "CONVERGENCE", "BIG_BANG", "SHINING_STRIKE", "THE_SEALED_THRONE", "KNOCKOUT_BLOW"}
        if ("gain" in desc and ("star" in desc or "[star" in desc) and card_id != "ROYAL_GAMBLE") or (not desc and card_id in TRUE_STAR_GEN_IDS):
            analysis["star_generators"] += 1
            if card_id != "VENERATE":
                analysis["non_starter_star_gen"] += 1
            gen_amt = 4 if card_id == "HIDDEN_CACHE" else (3 if card_id == "THE_SEALED_THRONE" else (2 if card_id == "VENERATE" else 1))
            analysis["star_gen_total"] += gen_amt

        if analysis["non_starter_star_gen"] >= 1 or analysis["star_gen_total"] >= 4:
            analysis["synergies"].add("REGENT_STAR_GEN")

        sc_val = get_card_star_cost(card)
        if str(card.get("star_cost", "")).upper() == "X" or card_id == "STARDUST":
            sc_val = 2
        if sc_val == 0 and not desc and card_id in {"FALLING_STAR", "ALIGNMENT", "QUASAR", "PARTICLE_WALL"}:
            sc_val = 2
        if sc_val == 0 and not desc and card_id in {"ASTRAL_PULSE", "GAMMA_BLAST", "REFLECT"}:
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

        if any(w in card_id for w in ["DEFRAGMENT", "BIASED_COGNITION", "CAPACITOR", "SIGNAL_BOOST", "SYNCHRONIZE", "LOOP"]) or "focus" in desc:
            analysis["synergies"].add("DEFECT_FOCUS")
        if any(w in card_id for w in ["BALL_LIGHTNING", "GLACIER", "COOLHEADED", "COLD_SNAP", "CHILL", "STORM", "DARKNESS", "TEMPEST", "THUNDER", "CHAOS", "VOLTAIC", "HAILSTORM"]) or "channel" in desc:
            analysis["synergies"].add("DEFECT_ORBS")
        if any(w in card_id for w in ["TURBO", "COMPILE_DRIVER", "HOLOGRAM", "SKIM", "OVERCLOCK", "DOUBLE_ENERGY", "ECHO_FORM"]):
            analysis["synergies"].add("DEFECT_TURBO")

        if any(w in card_id for w in ["INVOKE", "SNAP", "DIRGE", "BODYGUARD", "FETCH", "SIC_EM", "HIGH_FIVE", "POKE", "UNLEASH", "FLATTEN", "RATTLE", "SQUEEZE", "CALCIFY", "REANIMATE", "AFTERLIFE", "CLEANSE", "PULL_AGGRO", "NECRO_MASTERY"]) or "osty" in desc or "summon" in desc:
            analysis["synergies"].add("NECRO_MINION")
        if any(w in card_id for w in ["SOUL_STORM", "SEANCE", "CAPTURE_SPIRIT", "HAUNT", "GRAVE_WARDEN", "DIRGE", "SEVERANCE"]) or "soul" in desc:
            analysis["synergies"].add("NECRO_SOUL")
        if any(w in card_id for w in ["NEGATIVE_PULSE", "SCOURGE", "BLIGHT_STRIKE", "DEATHBRINGER", "END_OF_DAYS", "COUNTDOWN", "OBLIVION", "REAPER_FORM", "SHROUD", "TIMES_UP"]) or ("doom" in desc and card_id != "NEUROSURGE"):
            analysis["synergies"].add("NECRO_DOOM")

        if any(w in card_id for w in ["FEEL_NO_PAIN", "DARK_EMBRACE", "TRUE_GRIT", "BURNING_PACT", "SECOND_WIND", "STOKE", "ASHEN_STRIKE", "FORGOTTEN_RITUAL", "PYRE", "CORRUPTION", "FIEND_FIRE", "EVIL_EYE"]):
            analysis["synergies"].add("IRONCLAD_EXHAUST")
        if any(w in card_id for w in ["INFLAME", "DEMON_FORM", "RUPTURE", "MONOLOGUE", "DOMINATE", "BRAND", "SETUP_STRIKE"]) or ("gain" in desc and "strength" in desc):
            analysis["synergies"].add("IRONCLAD_STRENGTH")

    return analysis


def evaluate_card(c, deck=None, character="", relics=None):
    cid = c.get("id", "").upper().replace("CARD.", "").strip()
    cname = c.get("name", "")
    cname_key = cname.upper().replace(" ", "_").strip()
    ctype = c.get("type", "")
    if ctype in ["Status", "Curse"] or any(w in cid for w in STATUS_AND_CURSE_IDS):
        return -1000

    if deck is None:
        deck = get_current_deck()
    if not character:
        character = run_history.get("character", "")

    if relics is None:
        relics = run_history.get("tracked_relics", [])
    char_low = (character or "").lower()
    arch = analyze_deck_archetype(deck, character) if deck else {"total_cards": 10, "attacks": 4, "blocks": 4, "powers": 0, "draw_energy": 0, "synergies": set(), "card_counts": {}}
    synergies = arch["synergies"]
    desc = (c.get("description") or "").lower()

    # === ZERO-LATENCY CARD REWORK DETECTION ===
    expected_role = STATIC_EXPECTED_ROLES.get(cid or cname_key)
    is_reworked = check_and_handle_card_rework(c, expected_static_role=expected_role)

    if is_reworked:
        # Card mechanics were reworked by a game patch! Bypass stale static ID tables and score directly from runtime text.
        score = evaluate_card_dynamic_semantics(c, arch=arch, character=character)
    else:
        score = CARD_PRIORITIES.get(cid)
        if score is None:
            score = CARD_PRIORITIES.get(cname_key)
        if score is None:
            score = evaluate_card_dynamic_semantics(c, arch=arch, character=character)

    if c.get("is_upgraded"):
        score += 15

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
            or ("spend" in desc and "star" in desc)
        ):
            return -500

    if "defect" not in char_low and "DEFECT_ORBS" not in synergies:
        if (
            (not is_reworked and cid in [
                "DEFRAGMENT", "CAPACITOR", "BIASED_COGNITION", "LOOP", "SIGNAL_BOOST",
                "SYNCHRONIZE", "DUALCAST", "TESLA_COIL", "SHATTER", "COMPILE_DRIVER",
                "VOLTAIC", "THUNDER", "HAILSTORM", "BULK_UP"
            ])
            or ("focus" in desc and "channel" not in desc)
            or ("evoke" in desc and "channel" not in desc)
        ):
            return -500

    if "necro" not in char_low:
        if "NECRO_MINION" not in synergies and (
            (not is_reworked and cid in ["UNLEASH", "SIC_EM", "HIGH_FIVE", "FETCH", "SNAP", "CALCIFY", "RATTLE", "POKE", "FLATTEN", "SQUEEZE"])
            or ("osty" in desc and "summon" not in desc)
        ):
            return -500
        if "NECRO_SOUL" not in synergies and not is_reworked and cid in ["SOUL_STORM", "HAUNT"]:
            return -500

    if not deck:
        return score

    # === STRICT SYNERGY PREREQUISITE GATES (Guarded by not is_reworked or dynamic text check) ===
    kw_names = [str(k.get("name", "")).lower() for k in (c.get("keywords") or []) if isinstance(k, dict)]
    is_sly_card = (
        "sly" in kw_names
        or "sly." in desc
        or (not is_reworked and cid in ["REFLEX", "TACTICIAN", "ABRASIVE", "UNTOUCHABLE", "RICOCHET", "FLICK_FLACK", "MEMENTO_MORI", "SNEAKY"])
    )
    if is_sly_card:
        if arch.get("discard_enablers", 0) < 3:
            return -200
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
        if arch.get("create_enablers", 0) < 2:
            return -150
        score += 28

    if not is_reworked and cid in ["SMOKESTACK", "TRASH_TO_TREASURE", "ROCKET_PUNCH"]:
        if arch.get("status_creators", 0) < 2:
            return -120
        score += 25

    if not is_reworked and cid == "EXPECT_A_FIGHT":
        score += 30 if "IRONCLAD_STRENGTH" in synergies else -30

    # === ONLINE SELF-CALIBRATED TELEMETRY ADJUSTMENT (EMA + UCB) ===
    score += get_adaptive_card_adjustment(cid or cname_key, include_ucb=True)
    # === CROSS-DOMAIN RELIC <-> CARD SYNERGY (Zero-shot Semantic Tags + Online Pairwise EMA) ===
    if relics:
        score += compute_relic_card_synergy(c, relics, deck_arch=arch)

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
            if "DEFECT_ORBS" in synergies:
                score += 25
        elif cid in ["GLACIER", "COOLHEADED", "BALL_LIGHTNING", "CHILL", "HAILSTORM", "THUNDER", "VOLTAIC"]:
            if "DEFECT_FOCUS" in synergies:
                score += 20
        elif cid in ["DIRGE", "BODYGUARD", "FETCH", "HIGH_FIVE", "SQUEEZE", "CALCIFY", "NECRO_MASTERY", "REANIMATE", "SNAP", "SIC_EM"]:
            if "NECRO_MINION" in synergies:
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
            if arch.get("necro_debuffers", 0) < 2:
                score -= 45
        if cid in {"GLOW", "SOLAR_STRIKE", "GATHER_LIGHT", "HIDDEN_CACHE", "CONVERGENCE", "BIG_BANG", "VENERATE", "THE_SEALED_THRONE"}:
            if arch.get("non_starter_star_gen", 0) == 0:
                score += 28
            if arch.get("star_spend_total", 2) > arch.get("star_gen_total", 2):
                score += min(35, (arch.get("star_spend_total", 2) - arch.get("star_gen_total", 2)) * 10)
        if cid == "RADIATE" and arch.get("non_starter_star_gen", 0) < 2:
            score -= 45
        if cid in ["CONQUEROR", "SUMMON_FORTH", "PARRY"]:
            if arch.get("forge_cards", 0) == 0:
                score -= 60
        elif cid in ["REFINE_BLADE", "BULWARK", "FURNACE", "SPOILS_OF_BATTLE", "WROUGHT_IN_WAR"]:
            if arch.get("forge_cards", 0) >= 1:
                score += 18

    # === DECK BALANCE & ACT 1 ATTACK DENSITY ===
    non_starter_atks = arch.get("non_starter_attacks", 0)
    if non_starter_atks < 2 and ctype == "Attack" and score >= 52:
        score += 22
    elif non_starter_atks < 4 and ctype == "Attack" and score >= 55:
        score += 15
    elif non_starter_atks >= 6 and ctype == "Attack":
        score -= 16

    if non_starter_atks < 3 and ctype == "Skill" and "block" in desc and "draw" not in desc:
        score -= 12

    if arch["total_cards"] >= 19:
        score -= (arch["total_cards"] - 18) * 3
    # === STRICT DUPLICATE PENALTY (Scaled by macro duplicate_penalty_scale) ===
    dup_scale = float(get_macro_param("duplicate_penalty_scale", 1.0))
    card_count = max(arch["card_counts"].get(cname, 0), arch["card_counts"].get(cid, 0))
    if card_count >= 1:
        if ctype == "Power":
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


def evaluate_card_upgrade(c, deck=None, character=""):
    """
    Evaluates the net upgrade delta (升级收益) of a card already in deck/hand,
    querying /api/v1/wiki for exact base vs upgraded cost & description changes,
    without applying draft duplicate penalties.
    """
    if c.get("is_upgraded"):
        return -1000
    cid = c.get("id", "").upper().replace("CARD.", "").strip()
    cname = c.get("name", "")
    ctype = c.get("type", "")
    if ctype in ["Status", "Curse"] or any(w in cid for w in STATUS_AND_CURSE_IDS):
        return -1000
    if "STRIKE_" in cid or cname == "Strike":
        return 12
    if "DEFEND_" in cid or cname == "Defend":
        return 10

    base_tier = CARD_PRIORITIES.get(cid, CARD_PRIORITIES.get(cname.upper().replace(" ", "_"), 55))
    delta_score = base_tier * 0.55

    arch = analyze_deck_archetype(deck or [], character)
    if cid == "PREPARED" and "SILENT_DISCARD" not in arch["synergies"]:
        delta_score -= 28
    if cid == "EXPECT_A_FIGHT" and "IRONCLAD_STRENGTH" not in arch["synergies"]:
        delta_score -= 55
    if cid in ["SUBROUTINE", "STORM"] and arch.get("powers", 0) < 2:
        delta_score -= 45
    if arch.get("non_starter_attacks", 0) <= 3 and ctype == "Attack":
        delta_score += 18

    wiki_entry = get_wiki_card(cid, cname)
    if wiki_entry and wiki_entry.get("base") and wiki_entry.get("upgraded"):
        b = wiki_entry["base"]
        u = wiki_entry["upgraded"]
        b_desc = (b.get("description") or "").lower()
        u_desc = (u.get("description") or "").lower()

        if str(b.get("cost", "")).isdigit() and str(u.get("cost", "")).isdigit():
            cost_diff = int(b["cost"]) - int(u["cost"])
            if cost_diff > 0:
                delta_score += 55 * cost_diff

        if str(b.get("star_cost", "")).isdigit() and str(u.get("star_cost", "")).isdigit():
            star_diff = int(b["star_cost"]) - int(u["star_cost"])
            if star_diff > 0:
                delta_score += 35 * star_diff

        if "exhaust" in b_desc and "exhaust" not in u_desc:
            delta_score += 38
        if "retain" in u_desc and "retain" not in b_desc:
            delta_score += 32
        if "innate" in u_desc and "innate" not in b_desc:
            delta_score += 25

        star_gen_diff = u_desc.count("[star_icon.png]") - b_desc.count("[star_icon.png]")
        if star_gen_diff > 0:
            delta_score += 32 * star_gen_diff
        energy_gen_diff = u_desc.count("energy_icon.png]") - b_desc.count("energy_icon.png]")
        if energy_gen_diff > 0:
            delta_score += 45 * energy_gen_diff

        b_nums = [int(x) for x in re.findall(r"\b(\d+)\b", b_desc)]
        u_nums = [int(x) for x in re.findall(r"\b(\d+)\b", u_desc)]
        if b_nums and u_nums and len(b_nums) == len(u_nums):
            total_num_diff = sum(max(0, un - bn) for bn, un in zip(b_nums, u_nums))
            grants_scaling_stat = bool(re.search(r"gain \d+ (?:focus|dexterity|strength|orb slot)", u_desc))
            if grants_scaling_stat:
                delta_score += total_num_diff * 35
            elif ("all enemies" in u_desc or "twice" in u_desc or "times" in u_desc) and ctype == "Attack":
                delta_score += total_num_diff * 16
            elif any(k in u_desc for k in ["vulnerable", "weak", "poison", "doom", "forge", "osty"]):
                delta_score += total_num_diff * 10
            else:
                delta_score += total_num_diff * 6

    return delta_score


def evaluate_retain_target(c, deck=None, character=""):
    """
    Evaluates which card in hand/deck should receive Retain (e.g., Snap, Well-Laid Plans, Steady enchantment).
    Strictly excludes Ethereal cards (Retain does nothing on Ethereal!), Statuses, Curses, and cards that already Retain.
    """
    cid = c.get("id", "").upper().replace("CARD.", "").strip()
    cname = c.get("name", "")
    ctype = c.get("type", "")
    desc = (c.get("description") or "").lower()
    kw_names = [str(k.get("name", "")).lower() for k in (c.get("keywords") or []) if isinstance(k, dict)]

    if ctype in ["Status", "Curse"] or any(w in cid for w in STATUS_AND_CURSE_IDS):
        return -1000
    if "ethereal" in desc or any("ethereal" in k for k in kw_names):
        return -1000
    if "retain" in desc or any("retain" in k for k in kw_names):
        return -500
    if ctype == "Power":
        return -100

    base_tier = CARD_PRIORITIES.get(cid, CARD_PRIORITIES.get(cname.upper().replace(" ", "_"), 50))
    bonus = 15 if is_block_card(c) or applies_weak_or_str_down(c) or applies_vulnerable(c) else 0
    if cid in ["DEFEND", "DEFEND_IRONCLAD", "DEFEND_SILENT", "DEFEND_DEFECT", "DEFEND_REGENT", "DEFEND_NECROBINDER"] or cname == "Defend":
        bonus = 25
    if (cid in ["STRIKE", "STRIKE_IRONCLAD", "STRIKE_SILENT", "STRIKE_DEFECT", "STRIKE_REGENT", "STRIKE_NECROBINDER"] or cname == "Strike") and not c.get("is_upgraded"):
        bonus = -15
    if c.get("is_upgraded"):
        bonus += 10
    return base_tier + bonus


def evaluate_potion_quality(pot, character=""):
    """
    Scores a potion (0..100) for reward claiming, slot replacement, shop purchasing, and combat conservation.
    """
    pid = str(pot.get("potion_id") or pot.get("id") or "").upper()
    pname = str(pot.get("potion_name") or pot.get("name") or "").lower()
    pdesc = str(pot.get("description") or "").lower()
    char_low = (character or run_history.get("character", "")).lower()

    if "snecko" in pname or "SNECKO" in pid:
        return 20
    if ("orb slot" in pdesc or "focus" in pdesc) and "defect" not in char_low:
        return 5
    if "star" in pname and "regent" not in char_low:
        return 5

    if "fairy" in pname or "revive" in pdesc or "FAIRY" in pid:
        return 100
    if "ghost" in pname or "intangible" in pdesc:
        return 95
    if "blood" in pname or "regen" in pname or "fruit" in pname or "heal" in pdesc or "max hp" in pdesc:
        return 90
    if any(k in pname for k in ["cultist", "heart of iron", "capacity", "ambrosia", "essence"]):
        return 85
    if any(k in pname for k in ["dexterity", "strength", "focus", "liquid bronze", "thorns"]) and "lose" not in pdesc:
        return 80
    if any(k in pname for k in ["fire", "explosive", "orobic", "block", "ship in a bottle", "fortifier", "gambler", "swift", "energy", "memories", "stable serum"]):
        return 70
    if any(k in pname for k in ["flex", "speed", "steroid", "weak", "fear", "vulnerable", "binding", "poison", "radiant"]):
        return 50
    if any(k in pname for k in ["attack", "skill", "power", "colorless"]):
        return 42
    return 55


def evaluate_deck_card_retention(c, deck=None, character="", is_transform=False):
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
    is_curse = (ctype == "Curse") or any(w in cid for w in [
        "INJURY", "REGRET", "BAD_LUCK", "DECAY", "DOUBT", "SHAME",
        "WRITHE", "CLUMSY", "POOR_SLEEP", "DEBT", "NORMALITY", "SPORE_MIND",
        "CURSE_OF_THE_BELL", "FOLLY", "ENTHRALLED"
    ])
    if is_curse:
        if is_transform:
            return 10000
        return -900 if any(w in cid for w in ["REGRET", "BAD_LUCK", "NORMALITY", "DECAY", "DOUBT", "SHAME", "ENTHRALLED"]) else -800

    if deck is None:
        deck = get_current_deck()
    if not character:
        character = run_history.get("character", "")
    arch = analyze_deck_archetype(deck or [], character)
    cur_floor = run_history.get("floor", 1)
    is_upg = bool(c.get("is_upgraded") or cname.endswith("+"))

    # 5. Basic Strike: lower efficiency the further the run goes & as non-starter attacks are added
    if cid.startswith("STRIKE_") or cname_clean == "Strike":
        base = 20 if is_upg else 8
        decay = arch.get("non_starter_attacks", 0) * 4 + cur_floor
        return base - decay

    # 6. Basic Defend: kept above basic Strike unless we have excessive block cards
    if cid.startswith("DEFEND_") or cname_clean == "Defend":
        base = 30 if is_upg else 18
        excess_block_decay = max(0, arch.get("blocks", 4) - 5) * 3
        return base - excess_block_decay

    # 7. All other cards: evaluate efficiency + synergy with the rest of the deck (excluding duplicate penalty)
    other_cards = [x for x in (deck or []) if x is not c]
    raw_score = evaluate_card(c, deck=other_cards, character=character)
    if raw_score < 0:
        return -50
    return raw_score + (12 if is_upg else 0)

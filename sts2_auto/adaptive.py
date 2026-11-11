import copy
import json
import math
import os
import re
import time
from .config import PACKAGE_DIR, PROJECT_DIR, RECAP_DIR, STARTER_CARD_IDS
from .profiles import get_profile

STRATEGY_PARAMS_PATH = os.path.join(PROJECT_DIR, "strategy_params.json")
PARAMS_DIR = os.path.join(PACKAGE_DIR, "params")
SHARED_KNOWLEDGE_PATH = os.path.join(PARAMS_DIR, "shared_knowledge.json")

# Safe guardrails (min, max) for macro parameters so automatic tuning never drifts into suicidal extremes
MACRO_BOUNDS = {
    "rest_hp_threshold": (0.40, 0.62),
    "act2_rest_hp_threshold": (0.50, 0.70),
    "boss_rest_hp_threshold": (0.62, 0.82),
    "forced_elite_rest_hp_threshold": (0.60, 0.82),
    "elite_min_hp_pct": (0.64, 0.84),
    "elite_min_deck_power": (2, 5),
    "duplicate_penalty_scale": (0.75, 1.35),
    "acceptable_chip_normal": (1, 4),
    "acceptable_chip_dps_race": (2, 6),
    "event_hp_loss_caution_scale": (0.70, 1.40),
    "event_high_reward_hp_trade_scale": (0.45, 1.15),
    "shop_ahead_gold_synergy_scale": (1.00, 2.00),
    "card_loss_hp_exchange_rate": (1.50, 4.00),
    "act1_tempo_weight": (0.90, 1.65),
    "tempo_saturation_count": (1, 4),
    "scaling_pivot_floor": (6, 13),
    "power_base_soft_cap": (1, 4),
    "shop_hungry_gold_threshold": (100, 150),
    "ucb_exploration_weight": (0.0, 5.0),
    "ema_alpha": (0.08, 0.35),
    "beam_search_width": (8, 48),
    "beam_search_max_depth": (3, 8),
}

DEFAULT_STRATEGY_PARAMS = {
    "version": 2,
    "last_updated": "",
    "total_runs_calibrated": 0,
    "macro_params": {
        "rest_hp_threshold": 0.48,
        "act2_rest_hp_threshold": 0.58,
        "boss_rest_hp_threshold": 0.72,
        "forced_elite_rest_hp_threshold": 0.72,
        "elite_min_hp_pct": 0.72,
        "elite_min_deck_power": 3,
        "card_skip_thresholds": [54, 62, 70, 76],
        "duplicate_penalty_scale": 1.0,
        "acceptable_chip_normal": 2,
        "acceptable_chip_dps_race": 4,
        "event_hp_loss_caution_scale": 0.95,
        "event_high_reward_hp_trade_scale": 0.70,
        "shop_ahead_gold_synergy_scale": 1.45,
        "card_loss_hp_exchange_rate": 2.50,
        "act1_tempo_weight": 1.25,
        "tempo_saturation_count": 2,
        "scaling_pivot_floor": 9,
        "power_base_soft_cap": 2,
        "shop_hungry_gold_threshold": 115,
        "ucb_exploration_weight": 2.2,
        "ema_alpha": 0.18,
        "beam_search_enabled": True,
        "beam_search_width": 24,
        "beam_search_max_depth": 6,
    },
    "character_baselines": {
        "DEFAULT": {"runs": 0, "avg_floor": 12.0, "avg_combat_dmg": 6.5},
        "IRONCLAD": {"runs": 0, "avg_floor": 12.5, "avg_combat_dmg": 7.0},
        "SILENT": {"runs": 0, "avg_floor": 11.5, "avg_combat_dmg": 6.2},
        "DEFECT": {"runs": 0, "avg_floor": 12.0, "avg_combat_dmg": 6.5},
        "REGENT": {"runs": 0, "avg_floor": 13.5, "avg_combat_dmg": 6.0},
        "NECROBINDER": {"runs": 0, "avg_floor": 11.0, "avg_combat_dmg": 6.5},
    },
    "learned_card_deltas": {},
    "learned_ancient_deltas": {},
    "learned_event_deltas": {},
    "learned_enemy_focus_deltas": {},
    "learned_synergy_deltas": {},
    "card_signatures": {},
    "reworked_cards": {},
    "batch_history": [],
    "best_batch_snapshot": {
        "batch_num": 0,
        "fitness": 0.0,
        "macro_params": None,
    },
    "processed_run_seeds": [],
}

_CACHED_PARAMS = None
_CACHED_MTIME = 0.0
_CACHED_CHAR_PARAMS = {}
_CACHED_CHAR_MTIME = {}
_CACHED_SHARED = None
_CACHED_SHARED_MTIME = 0.0


def get_char_params_path(character):
    ck = normalize_char_key(character)
    if ck == "DEFAULT":
        ck = "IRONCLAD"
    return os.path.join(PARAMS_DIR, f"{ck.lower()}_params.json")


def load_char_params(character, force_reload=False):
    global _CACHED_CHAR_PARAMS, _CACHED_CHAR_MTIME
    ck = normalize_char_key(character)
    if ck == "DEFAULT":
        ck = "IRONCLAD"
    fpath = get_char_params_path(ck)
    if not os.path.exists(fpath):
        prof = get_profile(ck)
        initial = {
            "character": ck,
            "version": 2,
            "last_updated": "",
            "total_runs_calibrated": 0,
            "macro_params": copy.deepcopy(prof.default_macro_params),
            "pending_runs": [],
            "processed_run_seeds": [],
            "batch_history": [],
            "best_batch_snapshot": {
                "batch_num": 0,
                "fitness": 0.0,
                "macro_params": None,
            },
        }
        os.makedirs(os.path.dirname(fpath), exist_ok=True)
        with open(fpath, "w", encoding="utf-8") as fp:
            json.dump(initial, fp, indent=2, ensure_ascii=False)
        _CACHED_CHAR_PARAMS[ck] = initial
        _CACHED_CHAR_MTIME[ck] = os.path.getmtime(fpath)
        return copy.deepcopy(initial)

    try:
        mtime = os.path.getmtime(fpath)
        if not force_reload and ck in _CACHED_CHAR_PARAMS and mtime <= _CACHED_CHAR_MTIME.get(ck, 0.0):
            return _CACHED_CHAR_PARAMS[ck]
        with open(fpath, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        _CACHED_CHAR_PARAMS[ck] = data
        _CACHED_CHAR_MTIME[ck] = mtime
        return _CACHED_CHAR_PARAMS[ck]
    except Exception:
        prof = get_profile(ck)
        return {
            "character": ck,
            "version": 2,
            "last_updated": "",
            "total_runs_calibrated": 0,
            "macro_params": copy.deepcopy(prof.default_macro_params),
            "pending_runs": [],
            "processed_run_seeds": [],
            "batch_history": [],
            "best_batch_snapshot": {"batch_num": 0, "fitness": 0.0, "macro_params": None},
        }


def save_char_params(character, params_data):
    global _CACHED_CHAR_PARAMS, _CACHED_CHAR_MTIME
    ck = normalize_char_key(character)
    if ck == "DEFAULT":
        ck = "IRONCLAD"
    fpath = get_char_params_path(ck)
    os.makedirs(os.path.dirname(fpath), exist_ok=True)
    params_data["last_updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(fpath, "w", encoding="utf-8") as fp:
        json.dump(params_data, fp, indent=2, ensure_ascii=False)
    _CACHED_CHAR_PARAMS[ck] = params_data
    _CACHED_CHAR_MTIME[ck] = os.path.getmtime(fpath)


def _clean_pollution_keys(data):
    if not isinstance(data, dict):
        return data
    ef_map = data.get("learned_enemy_focus_deltas")
    if isinstance(ef_map, dict):
        ef_map.pop("LOOTER", None)
        ef_map.pop("SLAVER", None)
    seeds = data.get("processed_run_seeds")
    if isinstance(seeds, list):
        data["processed_run_seeds"] = [
            s for s in seeds if not (str(s).startswith("necro_seed_") or str(s).startswith("iron_seed_"))
        ]
    return data


def load_shared_knowledge(force_reload=False):
    global _CACHED_SHARED, _CACHED_SHARED_MTIME
    initial_template = {
        "version": 2,
        "last_updated": "",
        "total_runs_calibrated": 0,
        "processed_run_seeds": [],
        "character_baselines": {},
        "card_signatures": {},
        "reworked_cards": {},
        "learned_event_deltas": {},
        "learned_enemy_focus_deltas": {},
        "learned_card_deltas": {},
        "learned_ancient_deltas": {},
        "learned_synergy_deltas": {},
    }

    def _migrate_from_strategy_params():
        migrated = copy.deepcopy(initial_template)
        if os.path.exists(STRATEGY_PARAMS_PATH):
            try:
                with open(STRATEGY_PARAMS_PATH, "r", encoding="utf-8") as sfp:
                    old_data = json.load(sfp)
                _clean_pollution_keys(old_data)
                for k in [
                    "card_signatures", "reworked_cards", "learned_card_deltas",
                    "learned_ancient_deltas", "learned_event_deltas",
                    "learned_enemy_focus_deltas", "learned_synergy_deltas",
                    "total_runs_calibrated", "processed_run_seeds", "character_baselines"
                ]:
                    if k in old_data:
                        migrated[k] = copy.deepcopy(old_data[k])
            except Exception:
                pass
        return migrated

    if not os.path.exists(SHARED_KNOWLEDGE_PATH):
        data = _migrate_from_strategy_params()
        os.makedirs(os.path.dirname(SHARED_KNOWLEDGE_PATH), exist_ok=True)
        with open(SHARED_KNOWLEDGE_PATH, "w", encoding="utf-8") as fp:
            json.dump(data, fp, indent=2, ensure_ascii=False)
        _CACHED_SHARED = data
        _CACHED_SHARED_MTIME = os.path.getmtime(SHARED_KNOWLEDGE_PATH)
        return copy.deepcopy(data)

    try:
        mtime = os.path.getmtime(SHARED_KNOWLEDGE_PATH)
        if not force_reload and _CACHED_SHARED is not None and mtime <= _CACHED_SHARED_MTIME:
            return _CACHED_SHARED
        with open(SHARED_KNOWLEDGE_PATH, "r", encoding="utf-8") as fp:
            data = json.load(fp)

        _clean_pollution_keys(data)
        _CACHED_SHARED = data
        _CACHED_SHARED_MTIME = mtime
        return _CACHED_SHARED
    except Exception:
        return {}


def save_shared_knowledge(data=None):
    global _CACHED_SHARED, _CACHED_SHARED_MTIME
    if data is None:
        data = _CACHED_SHARED or {}
    # Rule B.2.3: Strictly forbid observed_card_effects
    data.pop("observed_card_effects", None)
    data["last_updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    os.makedirs(os.path.dirname(SHARED_KNOWLEDGE_PATH), exist_ok=True)
    with open(SHARED_KNOWLEDGE_PATH, "w", encoding="utf-8") as fp:
        json.dump(data, fp, indent=2, ensure_ascii=False)
    _CACHED_SHARED = data
    _CACHED_SHARED_MTIME = os.path.getmtime(SHARED_KNOWLEDGE_PATH)


def normalize_char_key(character):
    c = str(character or "").upper()
    for k in ["IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER"]:
        if k in c:
            return k
    cn_map = {
        "铁甲战士": "IRONCLAD",
        "静默猎手": "SILENT",
        "故障机器人": "DEFECT",
        "摄政王": "REGENT",
        "死灵术士": "NECROBINDER",
        "亡灵契约师": "NECROBINDER",
    }
    for cn, en in cn_map.items():
        if cn in str(character or ""):
            return en
    return "DEFAULT"


def normalize_card_key(name_or_id):
    s = str(name_or_id or "").upper().replace("CARD.", "").replace("+", "").strip()
    s = re.sub(r"[^A-Z0-9]+", "_", s).strip("_")
    return s


def normalize_entity_key(name_or_id):
    s = str(name_or_id or "").upper()
    for prefix in ["ENCOUNTER.", "EVENT.", "RELIC.", "MONSTER."]:
        s = s.replace(prefix, "")
    for suffix in ["_NORMAL", "_WEAK", "_ELITE", "_BOSS"]:
        if s.endswith(suffix):
            s = s[: -len(suffix)]
    s = re.sub(r"[^A-Z0-9]+", "_", s).strip("_")
    return s


def clamp(val, low, high):
    return max(low, min(high, val))


def compute_card_semantic_signature(card):
    """
    Computes an upgrade-invariant, buff-invariant structural mechanic fingerprint for a card:
      "<CARD_TYPE>|<sorted_mechanic_tags>"
    Numbers (e.g., 6 vs 9 damage on upgrade or Strength buffs) are intentionally abstracted out
    so normal upgrades or combat buffs NEVER trigger false-positive rework alerts, whereas
    patch reworks that change a card's type or core mechanics are detected with zero latency!
    """
    ctype = str(card.get("type") or "Unknown").strip().title()
    desc = str(card.get("description") or "").lower()
    if not desc:
        return ""
    kw_names = [
        str(k.get("name", "")).lower() if isinstance(k, dict) else str(k).lower()
        for k in (card.get("keywords") or [])
    ]
    full_text = desc + " " + " ".join(kw_names)

    tags = []
    if re.search(r"deal\s+\d+\s+damage", desc) or "deals damage" in desc:
        tags.append("dmg")
    if "all enemies" in desc:
        tags.append("aoe")
    if re.search(r"gain\s+\d+\s+block", desc) or ("block" in desc and ctype in ("Skill", "Attack")):
        tags.append("blk")
    if "draw" in desc:
        tags.append("draw")
    if "discard" in desc:
        tags.append("discard")
    if "sly" in full_text:
        tags.append("sly")
    if re.search(r"gain\s+.*?(?:energy|\[energy)", desc):
        tags.append("energy_gen")
    if re.search(r"gain\s+.*?(?:star|\[star)", desc):
        tags.append("star_gen")
    sc = card.get("star_cost")
    if (sc is not None and str(sc).strip() not in ("", "0", "None", "null")) or ("spend" in desc and "star" in desc):
        tags.append("star_spend")
    if "forge" in full_text or "sovereign blade" in full_text:
        tags.append("forge")
    if "vulnerable" in full_text:
        tags.append("vuln")
    if "weak" in full_text:
        tags.append("weak")
    if "poison" in full_text:
        tags.append("poison")
    if "doom" in full_text:
        tags.append("doom")
    if "channel" in full_text:
        tags.append("channel")
    if "evoke" in full_text:
        tags.append("evoke")
    if "focus" in full_text:
        tags.append("focus")
    if "strength" in full_text:
        tags.append("strength")
    if "dexterity" in full_text:
        tags.append("dexterity")
    if "osty" in full_text or "summon" in full_text:
        tags.append("osty")
    if "soul" in full_text:
        tags.append("soul")
    if "retain" in full_text:
        tags.append("retain")
    if "ethereal" in full_text:
        tags.append("ethereal")
    if "transform" in full_text:
        tags.append("transform")
    if "replay" in full_text:
        tags.append("replay")
    if re.search(r"(?:lose|take)\s+\d+\s+(?:hp|damage)", desc) or "damage to yourself" in desc:
        tags.append("self_dmg")

    return f"{ctype}|{','.join(sorted(set(tags)))}"


def extract_entity_mechanic_tags(item, item_kind="card"):
    """
    Extracts a set of standardized mechanic tags from any card, relic, or event option dict
    using both runtime text (description/keywords) and known IDs.
    Enables zero-shot cross-domain synergy discovery (Relic <-> Card <-> Event).
    """
    if not isinstance(item, dict):
        item = {"id": str(item or ""), "name": str(item or "")}

    raw_id = (
        item.get("id")
        or item.get("relic_id")
        or item.get("card_id")
        or item.get("relic_name")
        or item.get("card_name")
        or item.get("name")
        or item.get("title")
        or ""
    )
    eid = normalize_entity_key(raw_id)
    name_low = str(item.get("name") or item.get("relic_name") or item.get("title") or "").lower()
    ctype = str(item.get("type") or item.get("card_type") or "").strip().title()
    desc = str(
        item.get("description")
        or item.get("relic_description")
        or item.get("card_description")
        or ""
    ).lower()
    kw_names = [
        str(k.get("name", "")).lower() if isinstance(k, dict) else str(k).lower()
        for k in (item.get("keywords") or [])
    ]
    text = f"{name_low} {desc} {' '.join(kw_names)}"

    tags = set()

    if "poison" in text or any(w in eid for w in ["SNECKO_SKULL", "TWISTED_FUNNEL", "DEADLY_POISON", "NOXIOUS_FUMES", "ACCELERANT", "BOUNCING_FLASK", "OUTBREAK", "HAZE", "SNAKEBITE", "ENVENOM", "BUBBLE_BUBBLE", "CORROSIVE_WAVE", "MIRAGE", "POISONED_STAB"]):
        tags.add("poison")

    if "shiv" in text or any(w in eid for w in ["BLADE_DANCE", "CLOAK_AND_DAGGER", "ACCURACY", "INFINITE_BLADES", "PHANTOM_BLADES", "HIDDEN_DAGGERS", "FAN_OF_KNIVES", "LEADING_STRIKE"]):
        tags.add("shiv")

    cost_str = str(item.get("cost") if item.get("cost") is not None else item.get("card_cost", "")).strip()
    if (item_kind == "card" and cost_str == "0") or "cost 0" in text or "0-cost" in text or "costs 0" in text or "zero-cost" in text or "POWER_CELL" in eid:
        tags.add("zero_cost")

    if (
        any(w in text for w in ["twice", "thrice", "three times", "every 3 attacks", "every 10th attack", "first attack each combat deals", "every time you play 3 attacks", "every time you play 10 attacks"])
        or re.search(r"\b\d+\s+times\b", text)
        or any(w in eid for w in ["BLADE_DANCE", "SWORD_BOOMERANG", "TWIN_STRIKE", "THRASH", "STAMPEDE", "KUNAI", "SHURIKEN", "ORNAMENTAL_FAN", "NUNCHAKU", "PEN_NIB", "AKABEKO", "VAJRA", "GIRYA", "KUSARIGAMA", "DAUGHTER_OF_THE_WIND"])
    ):
        tags.add("multi_attack")

    if ("strength" in text and "lose" not in text) or any(w in eid for w in ["VAJRA", "GIRYA", "BRIMSTONE", "SLING_OF_COURAGE", "INFLAME", "DEMON_FORM", "RUPTURE", "MONOLOGUE", "DOMINATE", "BRAND", "SETUP_STRIKE"]):
        tags.add("strength")

    if "dexterity" in text or any(w in eid for w in ["ODDLY_SMOOTH_STONE", "FOOTWORK", "KUNAI", "ANTICIPATE"]):
        tags.add("dexterity")

    if (
        (item_kind == "relic" and any(w in text for w in ["doubles block", "block is not removed", "gain block", "additional block", "block persists"]))
        or (item_kind == "card" and ("gain" in text and "block" in text))
        or any(w in eid for w in ["PAELS_LEGION", "DIAMOND_DIADEM", "STURDY_CLAMP", "ODDLY_SMOOTH_STONE", "PARRYING_SHIELD", "CLOAK_CLASP", "ORICHALCUM", "GLACIER", "BLUR", "IMPERVIOUS", "SHRUG_IT_OFF", "LEG_SWEEP", "BODY_SLAM", "BARRICADE", "FISTICUFFS"])
    ):
        tags.add("block_scaling")

    if "discard" in text or "sly" in text or any(w in eid for w in ["TOUGH_BANDAGES", "TINGSHA", "ACROBATICS", "PREPARED", "CALCULATED_GAMBLE", "DAGGER_THROW", "SURVIVOR", "REFLEX", "TACTICIAN", "TOOLS_OF_THE_TRADE", "ABRASIVE", "UNTOUCHABLE", "RICOCHET", "FLICK_FLACK", "MEMENTO_MORI", "HAND_TRICK", "MASTER_PLANNER", "SHADOW_STEP"]):
        tags.add("discard")

    if "exhaust" in text or any(w in eid for w in ["CHARONS_ASHES", "FORGOTTEN_SOUL", "BURNING_STICKS", "DARK_EMBRACE", "FEEL_NO_PAIN", "SECOND_WIND", "TRUE_GRIT", "BURNING_PACT", "CORRUPTION", "FIEND_FIRE", "OFFERING", "STOKE", "ASHEN_STRIKE", "EVIL_EYE", "DRUM_OF_BATTLE"]):
        tags.add("exhaust")

    if "osty" in text or "summon" in text or any(w in eid for w in ["BONE_FLUTE", "INVOKE", "SNAP", "DIRGE", "BODYGUARD", "FETCH", "SIC_EM", "HIGH_FIVE", "POKE", "UNLEASH", "FLATTEN", "RATTLE", "SQUEEZE", "CALCIFY", "REANIMATE", "AFTERLIFE", "CLEANSE", "PULL_AGGRO", "NECRO_MASTERY"]):
        tags.add("osty")

    if ("doom" in text and "to yourself" not in text) or any(w in eid for w in ["BOOK_REPAIR_KNIFE", "UNDYING_SIGIL", "BLIGHT_STRIKE", "NEGATIVE_PULSE", "SCOURGE", "DEATHBRINGER", "END_OF_DAYS", "COUNTDOWN", "OBLIVION", "REAPER_FORM", "SHROUD", "TIMES_UP"]):
        tags.add("doom")

    if ("soul" in text and "forgotten soul" not in text) or any(w in eid for w in ["SOUL_STORM", "SEANCE", "CAPTURE_SPIRIT", "HAUNT", "GRAVE_WARDEN", "DIRGE", "SEVERANCE"]):
        tags.add("soul")

    if "from your discard pile" in text or any(w in eid for w in ["DREDGE", "GRAVEBLAST"]):
        tags.add("discard_retrieval")

    if re.search(r"\b(?:channel|evoke|orb slot|passive effect|lightning|frost|dark|plasma|glass)\b", text) or any(w in eid for w in ["GOLD_PLATED_CABLES", "SYMBIOTIC_VIRUS", "RUNIC_CAPACITOR", "DATA_DISK", "CRACKED_CORE", "BALL_LIGHTNING", "GLACIER", "COOLHEADED", "CHILL", "ZAP", "DUALCAST", "CAPACITOR", "LOOP", "DEFRAGMENT", "BIASED_COGNITION", "VOLTAIC", "THUNDER", "HAILSTORM", "SPINNER", "REFRACT", "GLASSWORK", "SHADOW_SHIELD"]):
        tags.add("orb")

    if "focus" in text or any(w in eid for w in ["DATA_DISK", "DEFRAGMENT", "BIASED_COGNITION", "SIGNAL_BOOST", "SYNCHRONIZE", "LOOP", "HOTFIX"]):
        tags.add("focus")

    if ("gain" in text and ("star" in text or "[star" in text)) or any(w in eid for w in ["VENERATE", "GLOW", "SOLAR_STRIKE", "GATHER_LIGHT", "HIDDEN_CACHE", "CONVERGENCE", "BIG_BANG", "SHINING_STRIKE", "THE_SEALED_THRONE", "KNOCKOUT_BLOW"]):
        tags.add("star_gen")

    sc = item.get("star_cost") if item.get("star_cost") is not None else item.get("card_star_cost")
    if (sc is not None and str(sc).strip() not in ("", "0", "None", "null")) or ("spend" in text and "star" in text) or any(w in eid for w in ["GALACTIC_DUST", "MINI_REGENT", "FALLING_STAR", "ASTRAL_PULSE", "GAMMA_BLAST", "QUASAR", "PARTICLE_WALL", "GUIDING_STAR", "ROYAL_GAMBLE", "CLOAK_OF_STARS", "CRESCENT_SPEAR", "STARDUST", "REFLECT", "CHILD_OF_THE_STARS", "BLACK_HOLE", "ALIGNMENT"]):
        tags.add("star_spend")

    if "forge" in text or "sovereign blade" in text or any(w in eid for w in ["REFINE_BLADE", "BULWARK", "FURNACE", "CONQUEROR", "SUMMON_FORTH", "SPOILS_OF_BATTLE", "WROUGHT_IN_WAR", "BEAT_INTO_SHAPE", "PARRY", "SOVEREIGN_BLADE"]):
        tags.add("forge")

    if any(w in text for w in ["add a ", "create ", "into your hand", "into your deck", "whenever you add a card", "cards you add to your deck"]) or any(w in eid for w in ["BING_BONG", "BOOK_OF_FIVE_RINGS", "REGALITE", "PILLAR_OF_CREATION", "ARSENAL", "SUPERMASSIVE", "BLADE_DANCE", "CLOAK_AND_DAGGER", "WHITE_NOISE", "CREATIVE_AI", "INFERNAL_BLADE", "MANIFEST_AUTHORITY", "SPECTRUM_SHIFT", "CALL_OF_THE_VOID"]):
        tags.add("create_card")

    if (item_kind == "card" and ctype == "Power") or (item_kind != "card" and "power" in text) or any(w in eid for w in ["MUMMIFIED_HAND", "FROZEN_EGG", "PERMAFROST", "LOST_WISP", "STORM", "SUBROUTINE"]):
        tags.add("power")

    if (item_kind == "card" and ctype == "Skill") or (item_kind != "card" and "skill" in text) or any(w in eid for w in ["LETTER_OPENER", "TUNING_FORK", "TOXIC_EGG"]):
        tags.add("skill")

    if (re.search(r"(?:lose|take|suffer)\s+\d+\s+(?:hp|damage)", text) and "max hp" not in text and "start of each combat" not in text) or ("lose hp" in text and "whenever" in text) or any(w in eid for w in ["CENTENNIAL_PUZZLE", "SELF_FORMING_CLAY", "RED_SKULL", "DEMON_TONGUE", "HEMOKINESIS", "BLOODLETTING", "OFFERING", "RUPTURE", "BLOOD_WALL", "BREAKTHROUGH", "BRAND", "INFERNO", "CRIMSON_MANTLE", "SPITE"]):
        tags.add("self_hp_loss")
    if any(w in eid for w in ["DARKSTONE_PERIAPT", "CURSED_PEARL", "CALLING_BELL"]) or (item_kind == "relic" and "curse" in text and "obtain" not in text):
        tags.add("curse_mitigation")

    if any(w in eid for w in ["PAELS_WING", "DRIFTWOOD", "PRAYER_WHEEL", "WHITE_STAR", "ORRERY", "DREAM_CATCHER"]) or any(w in text for w in ["sacrifice card reward", "reroll each card reward"]):
        tags.add("reward_manipulation")
    enc = item.get("enchantment")
    enc_id = str(enc.get("id", "") if isinstance(enc, dict) else (enc or "")).upper()
    if "replay" in text or "SPIRAL" in enc_id or "GLAM" in enc_id:
        tags.add("replay")
    return tags

def check_and_handle_card_rework(card, expected_static_role=None):
    """
    Zero-latency Card Rework Detector:
    1. Computes the runtime structural mechanic signature of `card`.
    2. Compares against the stored signature in `strategy_params.json["card_signatures"]`
       AND optional `expected_static_role` (e.g., if static code assumed the card was a 'poison_payoff',
       'star_gen', 'block', or 'power', but its runtime text no longer has that mechanic).
    3. If a rework is detected:
       - Records the rework in `strategy_params.json["reworked_cards"][cid]`
       - Updates `card_signatures[cid]` to the new signature
       - Wipes any stale `learned_card_deltas[cid]` from the old patch so UCB exploration + dynamic
         semantic scoring take over immediately on the very same turn!
    Returns True if the card is currently flagged as reworked (so `cards.py` uses pure dynamic scoring).
    """
    cid = normalize_card_key(card.get("id") or card.get("name"))
    if not cid or cid in STARTER_CARD_IDS:
        return False

    sig = compute_card_semantic_signature(card)
    if not sig:
        return False

    shared = load_shared_knowledge()
    sig_map = shared.setdefault("card_signatures", {})
    reworked_map = shared.setdefault("reworked_cards", {})

    old_sig = sig_map.get(cid)
    role_contradiction = False
    if expected_static_role and "|" in sig:
        ctype_part, tags_part = sig.split("|", 1)
        tag_set = set(tags_part.split(",")) if tags_part else set()
        if expected_static_role == "Power" and ctype_part != "Power":
            role_contradiction = True
        elif expected_static_role == "Attack" and ctype_part != "Attack":
            role_contradiction = True
        elif expected_static_role == "Skill" and ctype_part != "Skill":
            role_contradiction = True
        elif expected_static_role == "block" and "blk" not in tag_set:
            role_contradiction = True
        elif expected_static_role == "poison" and "poison" not in tag_set:
            role_contradiction = True
        elif expected_static_role == "sly" and "sly" not in tag_set and "discard" not in tag_set:
            role_contradiction = True
        elif expected_static_role == "star_gen" and "star_gen" not in tag_set:
            role_contradiction = True
        elif expected_static_role == "star_spend" and "star_spend" not in tag_set:
            role_contradiction = True
        elif expected_static_role == "orb" and not ({"channel", "evoke", "focus"} & tag_set):
            role_contradiction = True

    if old_sig is None:
        sig_map[cid] = sig
        if role_contradiction:
            reworked_map[cid] = {
                "detected_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "old_sig": f"static_role:{expected_static_role}",
                "new_sig": sig,
            }
            # Reset any stale learned delta so UCB + dynamic semantic evaluation take over immediately
            shared.get("learned_card_deltas", {}).pop(cid, None)
            save_shared_knowledge(shared)
            return True
        return cid in reworked_map

    if old_sig != sig or (role_contradiction and cid not in reworked_map):
        reworked_map[cid] = {
            "detected_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "old_sig": old_sig,
            "new_sig": sig,
        }
        sig_map[cid] = sig
        shared.get("learned_card_deltas", {}).pop(cid, None)
        save_shared_knowledge(shared)
        return True

    return cid in reworked_map


def load_strategy_params(force_reload=False):
    global _CACHED_PARAMS, _CACHED_MTIME
    if not os.path.exists(STRATEGY_PARAMS_PATH):
        _CACHED_PARAMS = copy.deepcopy(DEFAULT_STRATEGY_PARAMS)
        save_strategy_params(_CACHED_PARAMS)
        return _CACHED_PARAMS

    try:
        mtime = os.path.getmtime(STRATEGY_PARAMS_PATH)
        if not force_reload and _CACHED_PARAMS is not None and mtime <= _CACHED_MTIME:
            return _CACHED_PARAMS
        with open(STRATEGY_PARAMS_PATH, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        merged = copy.deepcopy(DEFAULT_STRATEGY_PARAMS)
        for k, v in data.items():
            if isinstance(v, dict) and isinstance(merged.get(k), dict):
                merged[k].update(v)
            else:
                merged[k] = v
        _CACHED_PARAMS = merged
        _CACHED_MTIME = mtime
        return _CACHED_PARAMS
    except Exception:
        _CACHED_PARAMS = copy.deepcopy(DEFAULT_STRATEGY_PARAMS)
        return _CACHED_PARAMS


def save_strategy_params(params=None):
    global _CACHED_PARAMS, _CACHED_MTIME
    if params is None:
        params = _CACHED_PARAMS or copy.deepcopy(DEFAULT_STRATEGY_PARAMS)
    params["last_updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(STRATEGY_PARAMS_PATH, "w", encoding="utf-8") as fp:
        json.dump(params, fp, indent=2, ensure_ascii=False)
    _CACHED_PARAMS = params
    _CACHED_MTIME = os.path.getmtime(STRATEGY_PARAMS_PATH)


def get_macro_param(key, default=None, character=None):
    if not character:
        try:
            from .state import run_history
            character = run_history.get("character")
        except Exception:
            character = None
    ck = normalize_char_key(character)
    if ck != "DEFAULT":
        char_data = load_char_params(ck)
        macro = char_data.get("macro_params", {})
        if key in macro:
            return macro[key]
        prof = get_profile(ck)
        if key in prof.default_macro_params:
            return prof.default_macro_params[key]
    params = load_strategy_params()
    macro = params.get("macro_params", {})
    if key in macro:
        return macro[key]
    return DEFAULT_STRATEGY_PARAMS["macro_params"].get(key, default)


def get_adaptive_card_adjustment(card_id_or_name, include_ucb=True):
    """
    Returns the learned score adjustment (EMA delta + optional decaying UCB exploration bonus)
    for a card. Bounded within [-28.0, +28.0] so hard synergy/cross-class rules stay authoritative.
    """
    key = normalize_card_key(card_id_or_name)
    if not key or key in STARTER_CARD_IDS:
        return 0.0
    shared = load_shared_knowledge()
    entry = shared.get("learned_card_deltas", {}).get(key)
    total_runs = max(1, int(shared.get("total_runs_calibrated", 0)))
    ucb_w = float(get_macro_param("ucb_exploration_weight", 2.2))

    if not entry:
        if include_ucb and total_runs >= 5:
            return round(min(4.5, ucb_w * math.sqrt(math.log(total_runs + 1) / 1.0)), 2)
        return 0.0

    delta = float(entry.get("delta", 0.0))
    picks = max(1, int(entry.get("picks", 1)))
    ucb_bonus = 0.0
    if include_ucb and ucb_w > 0 and picks < 12:
        if delta > -12.0:
            ucb_bonus = min(5.0, ucb_w * math.sqrt(math.log(total_runs + 2) / (picks + 1)))
    return round(clamp(delta + ucb_bonus, -28.0, 28.0), 2)


def get_adaptive_ancient_adjustment(relic_name_or_id):
    key = normalize_entity_key(relic_name_or_id)
    if not key:
        return 0.0
    shared = load_shared_knowledge()
    entry = shared.get("learned_ancient_deltas", {}).get(key)
    if not entry:
        return 0.0
    return round(clamp(float(entry.get("delta", 0.0)), -22.0, 22.0), 2)


def get_adaptive_event_adjustment(event_id, option_title=""):
    ekey = normalize_entity_key(event_id)
    okey = normalize_entity_key(option_title)
    if not ekey:
        return 0.0
    shared = load_shared_knowledge()
    ev_map = shared.get("learned_event_deltas", {})
    combo_key = f"{ekey}::{okey}" if okey else ekey
    entry = ev_map.get(combo_key)
    if not entry and "COLORFUL_PHILOSOPHERS" in ekey and okey:
        color_to_class = {
            "PINK": "NECROBINDER",
            "PURPLE": "NECROBINDER",
            "RED": "IRONCLAD",
            "GREEN": "SILENT",
            "BLUE": "DEFECT",
            "GOLD": "REGENT",
            "ORANGE": "REGENT",
            "YELLOW": "REGENT",
            "WHITE": "REGENT",
        }
        mapped_okey = color_to_class.get(okey)
        if mapped_okey:
            entry = ev_map.get(f"{ekey}::{mapped_okey}")
    if not entry:
        entry = ev_map.get(ekey)
    if not entry:
        return 0.0
    return round(clamp(float(entry.get("delta", 0.0)), -30.0, 20.0), 2)


def get_adaptive_enemy_focus_bonus(enemy_id_or_name):
    """
    Returns extra target-priority points for enemies that historically inflict heavy damage or end runs.
    """
    key = normalize_entity_key(enemy_id_or_name)
    if not key:
        return 0.0
    shared = load_shared_knowledge()
    en_map = shared.get("learned_enemy_focus_deltas", {})
    if key in en_map:
        return round(clamp(float(en_map[key].get("delta", 0.0)), 0.0, 80.0), 2)
    for k, entry in en_map.items():
        if len(k) >= 4 and (k in key or key in k):
            return round(clamp(float(entry.get("delta", 0.0)), 0.0, 80.0), 2)
    return 0.0


def compute_relic_card_synergy(card, relics, deck_arch=None):
    """
    Lightweight cross-domain synergy scorer (Relic <-> Card):
    Combines zero-shot mechanic tag co-occurrence between `card` and held `relics`
    with online learned pairwise adjustments from `strategy_params.json["learned_synergy_deltas"]`.
    """
    if not relics or not card:
        return 0.0

    c_tags = extract_entity_mechanic_tags(card, "card")
    if not c_tags:
        return 0.0

    ckey = normalize_card_key(card.get("id") or card.get("name"))
    ctype = str(card.get("type") or "").strip().title()
    cost_str = str(card.get("cost", "1")).strip()
    is_low_cost = cost_str in ("0", "1")

    shared = load_shared_knowledge()
    syn_map = shared.get("learned_synergy_deltas", {})

    relic_tag_counts = {}
    learned_bonus = 0.0

    for r in relics:
        rkey = normalize_entity_key(r.get("id") or r.get("relic_id") or r.get("name") or r.get("relic_name") if isinstance(r, dict) else r)
        r_tags = extract_entity_mechanic_tags(r, "relic")
        for rt in r_tags:
            relic_tag_counts[rt] = relic_tag_counts.get(rt, 0) + 1

        if rkey and ckey:
            pair_entry = syn_map.get(f"REL_CARD::{rkey}::{ckey}")
            if pair_entry:
                learned_bonus += float(pair_entry.get("delta", 0.0))
        for rt in r_tags:
            for ct in c_tags:
                tp_entry = syn_map.get(f"TAG_PAIR::{rt}::{ct}")
                if tp_entry:
                    learned_bonus += float(tp_entry.get("delta", 0.0)) * 0.4

    sem_bonus = 0.0
    for high_tag, weight in [
        ("poison", 13.0),
        ("discard", 13.0),
        ("exhaust", 12.0),
        ("osty", 13.0),
        ("doom", 13.0),
        ("soul", 11.0),
        ("forge", 12.0),
        ("star_spend", 12.0),
        ("star_gen", 11.0),
        ("focus", 12.0),
        ("orb", 10.0),
        ("self_hp_loss", 11.0),
        ("create_card", 9.0),
    ]:
        if high_tag in c_tags and relic_tag_counts.get(high_tag, 0) > 0:
            cnt = relic_tag_counts[high_tag]
            sem_bonus += weight + min(6.0, (cnt - 1) * 4.0)

    if "star_gen" in c_tags and relic_tag_counts.get("star_spend", 0) > 0 and "star_gen" not in relic_tag_counts:
        sem_bonus += 11.0
    if "orb" in c_tags and relic_tag_counts.get("focus", 0) > 0 and "orb" not in relic_tag_counts:
        sem_bonus += 10.0
    if ("multi_attack" in c_tags or "shiv" in c_tags or ("zero_cost" in c_tags and ctype == "Attack")):
        atk_relics = relic_tag_counts.get("multi_attack", 0) + relic_tag_counts.get("strength", 0)
        if atk_relics > 0:
            sem_bonus += min(16.0, 9.0 + (atk_relics - 1) * 4.0)
    if "block_scaling" in c_tags and (relic_tag_counts.get("block_scaling", 0) + relic_tag_counts.get("dexterity", 0)) > 0:
        sem_bonus += 8.0
    if "power" in c_tags and relic_tag_counts.get("power", 0) > 0:
        sem_bonus += 11.0
    if "skill" in c_tags and is_low_cost and relic_tag_counts.get("skill", 0) > 0:
        sem_bonus += 7.0

    return round(clamp(sem_bonus + learned_bonus, -15.0, 28.0), 2)


def compute_deck_relic_synergy(relic_item, deck, held_relics=None, character=""):
    """
    Lightweight cross-domain synergy scorer (Deck/Relics <-> Candidate Relic):
    Evaluates how well a shop/ancient/boss relic fits the current deck's mechanics,
    penalizing dead narrow relics (e.g., Bone Flute with 0 Osty, Snecko Skull with 0 Poison)
    and boosting relics that supercharge the deck's active engine.
    """
    if not relic_item:
        return 0.0
    r_tags = extract_entity_mechanic_tags(relic_item, "relic")
    if not r_tags:
        return 0.0

    rkey = normalize_entity_key(
        relic_item.get("relic_id") or relic_item.get("id") or relic_item.get("relic_name") or relic_item.get("name")
        if isinstance(relic_item, dict)
        else relic_item
    )
    rdesc = str(
        (relic_item.get("relic_description") or relic_item.get("description") or "")
        if isinstance(relic_item, dict)
        else ""
    ).lower()

    deck_tag_counts = {}
    deck_ckeys = []
    for c in (deck or []):
        ck = normalize_card_key(c.get("id") or c.get("name"))
        if ck:
            deck_ckeys.append(ck)
        for t in extract_entity_mechanic_tags(c, "card"):
            deck_tag_counts[t] = deck_tag_counts.get(t, 0) + 1

    score_adj = 0.0
    is_conditional_relic = any(w in rdesc for w in ["whenever", "every", "if ", "dies to", "additional", "orb", "osty", "poison", "doom", "discard", "exhaust", "star", "forge"])
    for narrow_tag in ["poison", "osty", "doom", "soul", "orb", "focus", "star_spend", "forge"]:
        if narrow_tag in r_tags:
            cnt = deck_tag_counts.get(narrow_tag, 0)
            if narrow_tag == "focus":
                cnt = max(cnt, deck_tag_counts.get("orb", 0))
            elif narrow_tag == "star_spend":
                cnt = max(cnt, deck_tag_counts.get("star_gen", 0))
            if cnt == 0 and is_conditional_relic:
                if not any(w in rdesc for w in ["start of each combat, channel", "summon osty"]):
                    score_adj -= 32.0
            elif cnt >= 2:
                score_adj += min(24.0, 6.5 * cnt)
            elif cnt == 1:
                score_adj += 6.0

    for broad_tag in ["discard", "exhaust", "shiv", "self_hp_loss", "create_card", "power"]:
        if broad_tag in r_tags:
            cnt = deck_tag_counts.get(broad_tag, 0)
            if cnt >= 2:
                score_adj += min(20.0, 5.5 * cnt)
            elif cnt == 0 and broad_tag in ("discard", "shiv") and is_conditional_relic:
                score_adj -= 20.0

    if ("multi_attack" in r_tags or "strength" in r_tags):
        multi_cnt = deck_tag_counts.get("multi_attack", 0) + deck_tag_counts.get("shiv", 0)
        if multi_cnt >= 2:
            score_adj += min(18.0, 5.0 * multi_cnt)

    if ("dexterity" in r_tags or "block_scaling" in r_tags) and deck_tag_counts.get("block_scaling", 0) >= 4:
        score_adj += 9.0

    shared = load_shared_knowledge()
    syn_map = shared.get("learned_synergy_deltas", {})
    learned_bonus = 0.0
    for ck in set(deck_ckeys):
        pair_entry = syn_map.get(f"REL_CARD::{rkey}::{ck}")
        if pair_entry:
            learned_bonus += float(pair_entry.get("delta", 0.0)) * 0.5
    for rt in r_tags:
        for dt, dcnt in deck_tag_counts.items():
            if dcnt >= 2:
                tp_entry = syn_map.get(f"TAG_PAIR::{rt}::{dt}")
                if tp_entry:
                    learned_bonus += float(tp_entry.get("delta", 0.0)) * 0.4

    return round(clamp(score_adj + learned_bonus, -35.0, 30.0), 2)


def compute_event_synergy_adjustment(opt, event_id, deck=None, held_relics=None, player=None, character="", route_context=None):
    """
    Cross-domain synergy scorer (Deck + Held Relics + Route Lookahead + Player State <-> Event Option):
    Evaluates how an event option interacts with the player's current relics, deck state, and upcoming map nodes.
    """
    if not opt:
        return 0.0
    title = str(opt.get("title") or "").lower()
    desc = str(opt.get("description") or "").lower()
    text = f"{title} {desc}"
    ekey = normalize_entity_key(event_id)
    okey = normalize_entity_key(opt.get("title") or "")

    held_relics = held_relics or (player.get("relics", []) if isinstance(player, dict) else []) or []
    relic_ids = {
        normalize_entity_key(r.get("id") or r.get("name") if isinstance(r, dict) else r)
        for r in held_relics
    }
    relic_tags = set()
    for r in held_relics:
        relic_tags |= extract_entity_mechanic_tags(r, "relic")

    deck = deck or []
    deck_tag_counts = {}
    curse_cnt = 0
    starter_strikes = 0
    unupgraded_core = 0
    for c in deck:
        cid = str(c.get("id") or "").upper()
        cname = str(c.get("name") or "")
        ctype = str(c.get("type") or "")
        if ctype in ("Curse", "Status") or any(w in cid for w in ["CURSE", "INJURY", "REGRET", "DOUBT", "WRITHE", "SHAME", "DECAY", "NORMALITY", "BAD_LUCK", "CLUMSY", "DEBT", "FOLLY", "SPORE_MIND", "ENTHRALLED"]):
            if "ASCENDERS_BANE" not in cid and "GUILTY" not in cid:
                curse_cnt += 1
        elif cid.startswith("STRIKE_") or cname.replace("+", "").strip() == "Strike":
            if not c.get("is_upgraded"):
                starter_strikes += 1
        elif not c.get("is_upgraded") and "DEFEND" not in cid:
            unupgraded_core += 1
        for t in extract_entity_mechanic_tags(c, "card"):
            deck_tag_counts[t] = deck_tag_counts.get(t, 0) + 1

    adj = 0.0
    is_card_reward_opt = (
        "COLORFUL_PHILOSOPHERS" in ekey
        or any(w in text for w in ["card reward", "3 card", "obtain a card", "add a card", "choose a card", "cards to your deck"])
    )
    if is_card_reward_opt and not opt.get("is_proceed"):
        if "PAELS_WING" in relic_ids:
            adj += 26.0
        if "DRIFTWOOD" in relic_ids:
            adj += 12.0
        if "BOOK_OF_FIVE_RINGS" in relic_ids or "BING_BONG" in relic_ids or "create_card" in relic_tags:
            adj += 14.0

    has_curse = any(w in text for w in ["curse", "injury", "regret", "writhe", "doubt", "shame", "clumsy", "greed"])
    if has_curse:
        if "curse_mitigation" in relic_tags:
            adj += 25.0
    if any(w in text for w in ["remove", "purge"]):
        if curse_cnt >= 1:
            adj += 24.0 * min(2, curse_cnt)
        if starter_strikes >= 4:
            adj += 10.0
    elif "transform" in text:
        if starter_strikes >= 4:
            adj += 14.0
    if ("upgrade" in text or "enchant" in text) and unupgraded_core >= 3:
        adj += 12.0

    hp = int(player.get("hp", 50)) if isinstance(player, dict) else 50
    max_hp = max(1, int(player.get("max_hp", 75))) if isinstance(player, dict) else 75
    gold = int(player.get("gold", 0)) if isinstance(player, dict) else 0
    hp_pct = hp / max_hp
    if hp_pct >= 0.65 and any(r in relic_ids for r in ["BLOOD_VIAL", "MEAT_ON_THE_BONE", "ETERNAL_FEATHER", "MEAL_TICKET", "BOOK_OF_FIVE_RINGS", "BURNING_BLOOD"]):
        if re.search(r"(?:lose|take|suffer)\s+\d+\s+(?:hp|damage)", desc):
            adj += 12.0

    # === ROUTE LOOKAHEAD <-> EVENT REWARD <-> PLAYER STATE SYNERGY ===
    route_ctx = route_context or {}
    has_shop_ahead = bool(route_ctx.get("has_shop_ahead", False))
    has_rest_ahead = bool(route_ctx.get("has_rest_ahead", False))
    shop_gold_scale = float(get_macro_param("shop_ahead_gold_synergy_scale", 1.45))
    hp_trade_scale = float(get_macro_param("event_high_reward_hp_trade_scale", 0.70))

    m_gold = re.search(r"(?:gain|obtain|find)\s+(\d+)\s+gold", text)
    gold_gained = int(m_gold.group(1)) if m_gold else (250 if "250" in text else (150 if "150" in text else (100 if "100" in text else (65 if "gold" in text else 0))))
    m_dmg = re.search(r"(?:lose|take|suffer)\s+(\d+)\s+(?:hp|damage|health)", desc)
    dmg_val = int(m_dmg.group(1)) if m_dmg else 0

    if has_shop_ahead and gold_gained >= 90 and "lose all" not in text:
        # 1. Taking <=12 HP loss for big gold (>=90g) when Shop is ahead and HP remains safe
        if 0 < dmg_val <= 12 and (hp - dmg_val) >= 24:
            adj += round(18.0 * shop_gold_scale, 1)
        elif dmg_val == 0 and not has_curse:
            adj += round(12.0 * shop_gold_scale, 1)
        # 2. Taking a Curse for big gold (>=150g) when Shop is ahead and total gold covers Curse removal (85g) + surplus!
        if has_curse and gold_gained >= 150 and (gold + gold_gained) >= 160 and curse_cnt == 0:
            adj += round(32.0 * shop_gold_scale, 1)
    elif has_shop_ahead and has_curse and ("relic" in text or opt.get("relic_name")) and gold >= 100 and curse_cnt == 0:
        # Taking a Curse for a Relic (e.g. This or That: Ornate) when we ALREADY have >=100g and a Shop is ahead to immediately purge the Curse!
        adj += round(28.0 * shop_gold_scale, 1)

    if has_rest_ahead and 0 < dmg_val <= 15 and (hp - dmg_val) >= 20:
        # Campfire is within 1-2 floors ahead: safe to trade moderate HP for permanent upgrades/relics/colorless cards/gold
        adj += round(16.0 / max(0.5, hp_trade_scale), 1)

    shared = load_shared_knowledge()
    syn_map = shared.get("learned_synergy_deltas", {})
    for dt, dcnt in deck_tag_counts.items():
        if dcnt >= 2 and ekey and okey:
            ev_syn = syn_map.get(f"EV_TAG::{ekey}::{okey}::{dt}")
            if ev_syn:
                adj += float(ev_syn.get("delta", 0.0)) * 0.5

    return round(clamp(adj, -30.0, 50.0), 2)


def _evolve_char_macro_params(char_key, char_params, runs):
    n = len(runs)
    if n == 0:
        return
    avg_floor = sum(r["floor"] for r in runs) / n
    act1_boss_reaches = sum(1 for r in runs if r.get("is_win") or r.get("floor", 0) >= 17 or r.get("act", 1) >= 2)
    act1_boss_rate = act1_boss_reaches / n
    avg_major_dmg = sum(r.get("major_dmg", 0) for r in runs) / n

    early_hallway_deaths = sum(
        1 for r in runs if not r.get("is_win") and r.get("floor", 0) <= 11 and "BOSS" not in str(r.get("killer_name", "")).upper()
    )
    boss_deaths = sum(
        1 for r in runs if not r.get("is_win") and ("BOSS" in str(r.get("killer_name", "")).upper() or r.get("floor", 0) == 17)
    )
    heavy_deck_runs = sum(1 for r in runs if r.get("picked_cards_count", 0) >= 11)
    event_self_harm_runs = sum(1 for r in runs if r.get("event_self_harm", False))

    fitness = round(avg_floor + (8.0 * act1_boss_rate) - (0.12 * avg_major_dmg), 2)
    macro = char_params.setdefault("macro_params", {})
    best_snap = char_params.setdefault("best_batch_snapshot", {})
    best_fitness = float(best_snap.get("fitness", 0.0))

    action_notes = []
    batch_num = len(char_params.get("batch_history", [])) + 1

    if best_snap.get("macro_params") and batch_num >= 3 and fitness < (best_fitness - 2.2):
        macro.update(copy.deepcopy(best_snap["macro_params"]))
        action_notes.append(f"Rollback triggered: Batch {batch_num} fitness ({fitness}) < best ({best_fitness})")
    else:
        if fitness >= best_fitness or not best_snap.get("macro_params"):
            best_snap["batch_num"] = batch_num
            best_snap["fitness"] = fitness
            best_snap["macro_params"] = copy.deepcopy(macro)
            action_notes.append(f"New best batch fitness ({fitness})")

        if early_hallway_deaths / n >= 0.40 or avg_major_dmg >= 38.0:
            macro["rest_hp_threshold"] = round(clamp(macro.get("rest_hp_threshold", 0.48) + 0.03, *MACRO_BOUNDS["rest_hp_threshold"]), 2)
            macro["act2_rest_hp_threshold"] = round(clamp(macro.get("act2_rest_hp_threshold", 0.58) + 0.03, *MACRO_BOUNDS["act2_rest_hp_threshold"]), 2)
            macro["act1_tempo_weight"] = round(clamp(macro.get("act1_tempo_weight", 1.25) + 0.08, *MACRO_BOUNDS["act1_tempo_weight"]), 2)
            macro["scaling_pivot_floor"] = int(clamp(macro.get("scaling_pivot_floor", 9) + 1, *MACRO_BOUNDS["scaling_pivot_floor"]))
            action_notes.append("Hallway attrition adjusted")
        elif early_hallway_deaths / n <= 0.25 and boss_deaths / n >= 0.30:
            macro["rest_hp_threshold"] = round(clamp(macro.get("rest_hp_threshold", 0.48) - 0.02, *MACRO_BOUNDS["rest_hp_threshold"]), 2)
            macro["scaling_pivot_floor"] = int(clamp(macro.get("scaling_pivot_floor", 9) - 1, *MACRO_BOUNDS["scaling_pivot_floor"]))
            action_notes.append("Boss scaling adjusted")

        if heavy_deck_runs / n >= 0.30 and boss_deaths / n >= 0.25:
            old_thresh = macro.get("card_skip_thresholds", [56, 64, 72, 78])
            macro["card_skip_thresholds"] = [min(82, int(x) + 2) for x in old_thresh]
            action_notes.append("Deck bloat adjusted")

        if event_self_harm_runs / n >= 0.25:
            macro["event_hp_loss_caution_scale"] = round(clamp(macro.get("event_hp_loss_caution_scale", 0.95) + 0.10, *MACRO_BOUNDS["event_hp_loss_caution_scale"]), 2)
            action_notes.append("Event self harm adjusted")

    summary = {
        "batch_num": batch_num,
        "runs_count": n,
        "avg_floor": round(avg_floor, 2),
        "act1_boss_rate": round(act1_boss_rate, 2),
        "avg_major_dmg": round(avg_major_dmg, 1),
        "fitness": fitness,
        "adjustments": action_notes,
        "macro_snapshot": copy.deepcopy(macro),
    }
    char_params.setdefault("batch_history", []).append(summary)
    char_params["total_runs_calibrated"] = int(char_params.get("total_runs_calibrated", 0)) + n


def update_from_run_telemetry(
    seed,
    character,
    total_floor,
    is_win=False,
    picked_cards=None,
    ancient_relic="",
    damage_events=None,
    event_choices=None,
    killer_name="",
    killer_dmg=0,
    floor_records=None,
    relics_obtained=None,
):
    """
    Online EMA / Bandit self-calibration from a completed run (.run file or run_history).
    """
    char_key = normalize_char_key(character)
    seed_str = str(seed or "").strip()

    # 1. Update per-character pending runs & roll over if >= 10
    char_params = load_char_params(char_key, force_reload=True)
    c_seeds = char_params.setdefault("processed_run_seeds", [])
    if not (seed_str and seed_str != "UNKNOWN" and seed_str in c_seeds):
        total_major_dmg = sum(d for d, _ in (damage_events or [])) + int(killer_dmg or 0)
        event_self_harm = any(ev_dmg >= 7 for _, _, ev_dmg in (event_choices or [])) or "BATHS" in str(killer_name or "").upper()
        act_val = 3 if is_win else (2 if int(total_floor or 1) >= 17 else 1)

        run_summary = {
            "seed": seed_str,
            "character": char_key,
            "act": act_val,
            "floor": int(total_floor or 1),
            "is_win": bool(is_win),
            "major_dmg": int(total_major_dmg),
            "killer_name": str(killer_name or ""),
            "killer_dmg": int(killer_dmg or 0),
            "picked_cards_count": len(picked_cards or []),
            "event_self_harm": bool(event_self_harm),
            "ancient_relic": str(ancient_relic or ""),
        }
        pending = char_params.setdefault("pending_runs", [])
        pending.append(run_summary)
        if seed_str and seed_str != "UNKNOWN":
            c_seeds.append(seed_str)
            if len(c_seeds) > 500:
                char_params["processed_run_seeds"] = c_seeds[-500:]

        if len(char_params["pending_runs"]) >= 10:
            batch_runs = char_params["pending_runs"][:10]
            char_params["pending_runs"] = char_params["pending_runs"][10:]
            _evolve_char_macro_params(char_key, char_params, batch_runs)

        save_char_params(char_key, char_params)

    shared = load_shared_knowledge(force_reload=True)
    seed_str = str(seed or "").strip()
    if seed_str and seed_str != "UNKNOWN" and seed_str in shared.get("processed_run_seeds", []):
        return shared

    char_key = normalize_char_key(character)
    alpha = float(get_macro_param("ema_alpha", 0.18, character=char_key))
    shared_baselines = shared.setdefault("character_baselines", {})
    default_base = shared_baselines.setdefault(
        "DEFAULT", {"runs": 0, "avg_floor": 12.0, "avg_combat_dmg": 12.0}
    )
    char_base = shared_baselines.setdefault(
        char_key, {"runs": 0, "avg_floor": float(default_base.get("avg_floor", 12.0)), "avg_combat_dmg": float(default_base.get("avg_combat_dmg", 12.0))}
    )

    prev_avg_floor = float(char_base.get("avg_floor", default_base.get("avg_floor", 12.0)))
    prev_avg_dmg = float(char_base.get("avg_combat_dmg", default_base.get("avg_combat_dmg", 12.0)))

    effective_floor = max(1, int(total_floor or 1)) + (15 if is_win else 0)
    floor_diff = effective_floor - prev_avg_floor

    card_local_dmg_bonus = {}
    if floor_records:
        combat_dmgs = [
            float(r.get("damage_taken", 0))
            for r in floor_records
            if r.get("is_combat", False)
        ]
        run_avg_combat_dmg = (sum(combat_dmgs) / len(combat_dmgs)) if combat_dmgs else prev_avg_dmg
        for idx, r in enumerate(floor_records):
            gained = r.get("cards_gained", [])
            if not gained:
                continue
            window = floor_records[idx + 1 : idx + 6]
            win_dmgs = [float(w.get("damage_taken", 0)) for w in window if w.get("is_combat", False)]
            if win_dmgs:
                post_dmg = sum(win_dmgs) / len(win_dmgs)
                local_signal = clamp((prev_avg_dmg - post_dmg) * 0.85, -8.0, 8.0)
                for c in gained:
                    ck = normalize_card_key(c)
                    if ck:
                        card_local_dmg_bonus[ck] = card_local_dmg_bonus.get(ck, 0.0) + local_signal
    else:
        total_major_dmg = sum(d for d, _ in (damage_events or [])) + int(killer_dmg or 0)
        run_avg_combat_dmg = max(2.0, total_major_dmg / max(3.0, effective_floor * 0.55))

    # 1. Update character & global baselines
    char_base["runs"] = int(char_base.get("runs", 0)) + 1
    char_base["avg_floor"] = round((1.0 - alpha) * prev_avg_floor + alpha * effective_floor, 2)
    char_base["avg_combat_dmg"] = round((1.0 - alpha) * prev_avg_dmg + alpha * run_avg_combat_dmg, 2)

    default_base["runs"] = int(default_base.get("runs", 0)) + 1
    default_base["avg_floor"] = round(
        (1.0 - alpha * 0.5) * float(default_base.get("avg_floor", 12.0)) + (alpha * 0.5) * effective_floor, 2
    )
    default_base["avg_combat_dmg"] = round(
        (1.0 - alpha * 0.5) * float(default_base.get("avg_combat_dmg", 6.5)) + (alpha * 0.5) * run_avg_combat_dmg, 2
    )

    # 2. Update learned card deltas
    cards_list = picked_cards or []
    seen_counts = {}
    for c in cards_list:
        ck = normalize_card_key(c)
        if ck and ck not in STARTER_CARD_IDS:
            seen_counts[ck] = seen_counts.get(ck, 0) + 1

    card_deltas = shared.setdefault("learned_card_deltas", {})
    for ck, cnt in seen_counts.items():
        entry = card_deltas.setdefault(
            ck, {"delta": 0.0, "picks": 0, "avg_floor_diff": 0.0, "last_char": char_key}
        )
        old_delta = float(entry.get("delta", 0.0))
        local_sig = card_local_dmg_bonus.get(ck, 0.0)
        global_sig = clamp(floor_diff * 1.1, -14.0, 16.0)
        dup_factor = 1.25 if (cnt >= 2 and floor_diff < -2.0) else 1.0
        target_delta = clamp((global_sig + local_sig) * dup_factor, -26.0, 26.0)

        new_delta = (1.0 - alpha) * old_delta + alpha * target_delta
        entry["delta"] = round(clamp(new_delta, -26.0, 26.0), 2)
        entry["picks"] = int(entry.get("picks", 0)) + cnt
        entry["avg_floor_diff"] = round(
            (1.0 - alpha) * float(entry.get("avg_floor_diff", 0.0)) + alpha * floor_diff, 2
        )
        entry["last_char"] = char_key

    # 3. Update Ancient / Neow relic delta
    anc_key = normalize_entity_key(ancient_relic)
    if anc_key and anc_key != "NONE":
        anc_map = shared.setdefault("learned_ancient_deltas", {})
        a_entry = anc_map.setdefault(anc_key, {"delta": 0.0, "picks": 0, "avg_floor": prev_avg_floor})
        old_ad = float(a_entry.get("delta", 0.0))
        anc_target = clamp(floor_diff * 1.25, -20.0, 20.0)
        a_entry["delta"] = round(clamp((1.0 - alpha) * old_ad + alpha * anc_target, -22.0, 22.0), 2)
        a_entry["picks"] = int(a_entry.get("picks", 0)) + 1
        a_entry["avg_floor"] = round(
            (1.0 - alpha) * float(a_entry.get("avg_floor", prev_avg_floor)) + alpha * effective_floor, 2
        )

    # 4. Update Event option deltas
    ev_map = shared.setdefault("learned_event_deltas", {})
    for ev_item in (event_choices or []):
        if isinstance(ev_item, (list, tuple)) and len(ev_item) >= 2:
            ev_name, opt_title = ev_item[0], ev_item[1]
            ev_dmg = float(ev_item[2]) if len(ev_item) >= 3 else 0.0
        else:
            continue
        ekey = normalize_entity_key(ev_name)
        okey = normalize_entity_key(opt_title)
        if not ekey:
            continue
        combo = f"{ekey}::{okey}" if okey else ekey
        e_entry = ev_map.setdefault(combo, {"delta": 0.0, "picks": 0})
        old_ed = float(e_entry.get("delta", 0.0))
        ev_sig = clamp(floor_diff * 0.9 - (ev_dmg * 0.65 if floor_diff < 0 else ev_dmg * 0.2), -28.0, 18.0)
        e_entry["delta"] = round(clamp((1.0 - alpha) * old_ed + alpha * ev_sig, -30.0, 20.0), 2)
        e_entry["picks"] = int(e_entry.get("picks", 0)) + 1

    # 5. Update Enemy focus priority deltas
    en_map = shared.setdefault("learned_enemy_focus_deltas", {})
    all_dmg_encounters = list(damage_events or [])
    if killer_name and not is_win:
        all_dmg_encounters.append((max(18, int(killer_dmg or 20)), killer_name))

    for dmg_val, enc_raw in all_dmg_encounters:
        en_key = normalize_entity_key(enc_raw)
        if not en_key or en_key in ["UNKNOWN", "NONE"] or "BOSS" in en_key:
            continue
        en_entry = en_map.setdefault(en_key, {"delta": 0.0, "high_dmg_hits": 0, "avg_dmg": 0.0})
        old_end = float(en_entry.get("delta", 0.0))
        target_boost = clamp((float(dmg_val) - 10.0) * 1.6, 4.0, 65.0)
        en_entry["delta"] = round(clamp((1.0 - alpha) * old_end + alpha * target_boost, 0.0, 80.0), 2)
        en_entry["high_dmg_hits"] = int(en_entry.get("high_dmg_hits", 0)) + 1
        en_entry["avg_dmg"] = round(
            (1.0 - alpha) * float(en_entry.get("avg_dmg", dmg_val)) + alpha * float(dmg_val), 1
        )

    # 6. Update Cross-Domain Pairwise Synergy Deltas (Relic <-> Card, Tag <-> Tag, Event <-> Tag)
    syn_map = shared.setdefault("learned_synergy_deltas", {})
    run_relics = list(relics_obtained or [])
    if ancient_relic and ancient_relic not in run_relics:
        run_relics.append(ancient_relic)

    active_card_tags = {}
    for ck in seen_counts:
        for ct in extract_entity_mechanic_tags({"id": ck, "name": ck}, "card"):
            active_card_tags[ct] = active_card_tags.get(ct, 0) + seen_counts[ck]

    for raw_r in run_relics:
        rkey = normalize_entity_key(raw_r)
        if not rkey or rkey in ("NONE", "UNKNOWN"):
            continue
        r_tags = extract_entity_mechanic_tags({"id": rkey, "name": rkey}, "relic")
        for ck in seen_counts:
            c_tags = extract_entity_mechanic_tags({"id": ck, "name": ck}, "card")
            shared_tags = r_tags & c_tags
            if shared_tags or rkey == anc_key:
                local_sig = card_local_dmg_bonus.get(ck, 0.0)
                syn_sig = clamp(floor_diff * 0.75 + local_sig * 0.5, -16.0, 16.0)
                rc_key = f"REL_CARD::{rkey}::{ck}"
                rc_entry = syn_map.setdefault(rc_key, {"delta": 0.0, "picks": 0})
                rc_entry["delta"] = round(
                    clamp((1.0 - alpha) * float(rc_entry.get("delta", 0.0)) + alpha * syn_sig, -18.0, 18.0), 2
                )
                rc_entry["picks"] = int(rc_entry.get("picks", 0)) + 1
                for st in shared_tags:
                    tp_key = f"TAG_PAIR::{st}::{st}"
                    tp_entry = syn_map.setdefault(tp_key, {"delta": 0.0, "picks": 0})
                    tp_entry["delta"] = round(
                        clamp((1.0 - alpha) * float(tp_entry.get("delta", 0.0)) + alpha * syn_sig, -15.0, 15.0), 2
                    )
                    tp_entry["picks"] = int(tp_entry.get("picks", 0)) + 1

    for ev_item in (event_choices or []):
        if isinstance(ev_item, (list, tuple)) and len(ev_item) >= 2:
            ekey = normalize_entity_key(ev_item[0])
            okey = normalize_entity_key(ev_item[1])
            ev_dmg = float(ev_item[2]) if len(ev_item) >= 3 else 0.0
            if ekey and okey:
                ev_sig = clamp(floor_diff * 0.7 - (ev_dmg * 0.4 if floor_diff < 0 else 0.0), -15.0, 15.0)
                for dt, dcnt in active_card_tags.items():
                    if dcnt >= 2:
                        et_key = f"EV_TAG::{ekey}::{okey}::{dt}"
                        et_entry = syn_map.setdefault(et_key, {"delta": 0.0, "picks": 0})
                        et_entry["delta"] = round(
                            clamp((1.0 - alpha) * float(et_entry.get("delta", 0.0)) + alpha * ev_sig, -15.0, 15.0), 2
                        )
                        et_entry["picks"] = int(et_entry.get("picks", 0)) + 1

    shared["total_runs_calibrated"] = int(shared.get("total_runs_calibrated", 0)) + 1
    if seed_str and seed_str != "UNKNOWN":
        seeds = shared.setdefault("processed_run_seeds", [])
        seeds.append(seed_str)
        if len(seeds) > 500:
            shared["processed_run_seeds"] = seeds[-500:]

    save_shared_knowledge(shared)

    params = load_strategy_params(force_reload=True)
    params["total_runs_calibrated"] = shared["total_runs_calibrated"]
    params["processed_run_seeds"] = shared["processed_run_seeds"]
    params["character_baselines"] = shared["character_baselines"]
    params["learned_card_deltas"] = shared["learned_card_deltas"]
    params["learned_ancient_deltas"] = shared["learned_ancient_deltas"]
    params["learned_event_deltas"] = shared["learned_event_deltas"]
    params["learned_enemy_focus_deltas"] = shared["learned_enemy_focus_deltas"]
    params["learned_synergy_deltas"] = shared["learned_synergy_deltas"]
    save_strategy_params(params)
    return shared


def parse_recap_markdown_runs(filepath):
    """
    Parses a recap_batch_N.md file to extract structured run telemetry for batch evaluation and bootstrapping.
    """
    if not os.path.exists(filepath):
        return []
    with open(filepath, "r", encoding="utf-8") as fp:
        content = fp.read()

    blocks = content.split("### 对局")
    runs = []
    for blk in blocks[1:]:
        m_char = re.search(r"\*\*职业\*\*：([^\n]+)", blk)
        m_seed = re.search(r"\*\*种子\*\*：`([^`]+)`", blk)
        is_win = bool(re.search(r"\*\*(?:对局结果|战况|战绩|结果)\*\*：\s*通关", blk) or "通关" in blk)
        m_floor = re.search(r"(?:\*\*止步层数\*\*：|第)\s*(\d+)\s*幕\s*第\s*(\d+)\s*层", blk)
        character = m_char.group(1).strip() if m_char else "UNKNOWN"
        seed = m_seed.group(1).strip() if m_seed else "UNKNOWN"
        if m_floor:
            act = int(m_floor.group(1))
            floor = int(m_floor.group(2))
        elif is_win:
            act = 3
            floor = 33
        else:
            act = 1
            floor = 1

        killer_name = ""
        killer_dmg = 0
        ancient_relic = ""
        picked_cards = []
        damage_events = []
        event_choices = []

        m_comment = re.search(
            r"<!--\s*客观记录：败于【([^】]+)】\(-(\d+)血\)\s*\|\s*开局：([^|]+)\|\s*抓牌：([^|]+)\|\s*事件：([^|]+)\|\s*道中大战损：([^-]+)-->",
            blk,
        )
        if m_comment:
            killer_name = m_comment.group(1).strip()
            killer_dmg = int(m_comment.group(2))
            ancient_relic = m_comment.group(3).strip()
            cards_raw = m_comment.group(4).strip()
            if cards_raw and cards_raw != "无":
                picked_cards = [c.strip() for c in cards_raw.split("、") if c.strip()]
            events_raw = m_comment.group(5).strip()
            if events_raw and events_raw != "无":
                for ev_part in events_raw.split("、"):
                    m_ev = re.search(r"第\d+层【([^:：]+)[:：]([^】]+)】(?:\(-(\d+)血\))?", ev_part)
                    if m_ev:
                        event_choices.append((m_ev.group(1), m_ev.group(2), int(m_ev.group(3) or 0)))
            dmg_raw = m_comment.group(6).strip()
            if dmg_raw and dmg_raw != "无":
                for d_part in dmg_raw.split("、"):
                    m_d = re.search(r"第\d+层【([^】]+)】\(-(\d+)血\)", d_part)
                    if m_d:
                        damage_events.append((int(m_d.group(2)), m_d.group(1)))
        else:
            if not is_win:
                m_k_bullet = re.search(r"\*\*战败原因\*\*：(?:【([^】]+)】)?(?:\(-(\d+)血\))?", blk)
                if m_k_bullet and m_k_bullet.group(1):
                    killer_name = m_k_bullet.group(1).strip()
                    killer_dmg = int(m_k_bullet.group(2) or 0)
                else:
                    m_k = re.search(r"面对【([^】]+)】战败\(-(\d+)血\)", blk)
                    if m_k:
                        killer_name = m_k.group(1).strip()
                        killer_dmg = int(m_k.group(2))

            m_a_bullet = re.search(r"\*\*开局遗物\*\*：([^\n]+)", blk)
            if m_a_bullet:
                ancient_relic = m_a_bullet.group(1).strip()
                if ancient_relic == "无":
                    ancient_relic = ""
            else:
                m_a = re.search(r"开局选【([^】]+)】", blk)
                if m_a:
                    ancient_relic = m_a.group(1).strip()

            m_c_bullet = re.search(r"\*\*抓牌记录\*\*：([^\n]+)", blk)
            if m_c_bullet:
                cards_raw = m_c_bullet.group(1).strip()
                if cards_raw and cards_raw != "无":
                    picked_cards = [c.strip() for c in cards_raw.split("、") if c.strip()]
            else:
                m_c = re.search(r"主要抓牌为([^。]+)。", blk)
                if m_c and m_c.group(1).strip() != "无":
                    picked_cards = [c.strip() for c in m_c.group(1).split("、") if c.strip()]

            m_e_bullet = re.search(r"\*\*事件选择\*\*：([^\n]+)", blk)
            if m_e_bullet:
                events_raw = m_e_bullet.group(1).strip()
                if events_raw and events_raw != "无":
                    for ev_part in events_raw.split("、"):
                        m_ev = re.search(r"第\d+层【([^:：]+)[:：]([^】]+)】(?:\(-(\d+)血\))?", ev_part)
                        if m_ev:
                            event_choices.append((m_ev.group(1), m_ev.group(2), int(m_ev.group(3) or 0)))

            if not is_win:
                for m_d in re.finditer(r"第\d+层【([^】]+)】\(-(\d+)血\)", blk):
                    damage_events.append((int(m_d.group(2)), m_d.group(1)))
        runs.append({
            "seed": seed,
            "character": character,
            "act": act,
            "floor": floor,
            "is_win": is_win,
            "killer_name": killer_name,
            "killer_dmg": killer_dmg,
            "ancient_relic": ancient_relic,
            "picked_cards": picked_cards,
            "damage_events": damage_events,
            "event_choices": event_choices,
        })
    return runs


def evolve_macro_strategy_on_batch_complete(batch_num, recap_filepath=None):
    """
    Evaluates a completed 10-run batch, checks if the current macro parameters improved or regressed
    compared to the best prior batch (rolling back on significant regression), and adapts macro thresholds
    toward fixing the batch's dominant failure modes.
    """
    params = load_strategy_params(force_reload=True)
    if any(b.get("batch_num") == batch_num for b in params.get("batch_history", [])):
        return params, "already_evaluated"

    if recap_filepath is None:
        recap_filepath = os.path.join(RECAP_DIR, f"recap_batch_{batch_num}.md")
    runs = parse_recap_markdown_runs(recap_filepath)
    if not runs:
        return params, "no_runs_found"

    n = len(runs)
    avg_floor = sum(r["floor"] for r in runs) / n
    act1_boss_reaches = sum(1 for r in runs if r.get("is_win") or r["floor"] >= 17 or r["act"] >= 2)
    act1_boss_rate = act1_boss_reaches / n
    avg_major_dmg = sum(sum(d for d, _ in r["damage_events"]) for r in runs) / n

    early_hallway_deaths = sum(1 for r in runs if not r.get("is_win") and r["floor"] <= 11 and "BOSS" not in r["killer_name"].upper())
    boss_deaths = sum(1 for r in runs if not r.get("is_win") and ("BOSS" in r["killer_name"].upper() or r["floor"] == 17))
    heavy_deck_runs = sum(1 for r in runs if len(r["picked_cards"]) >= 11)
    event_self_harm_runs = sum(
        1 for r in runs
        if any(ev_dmg >= 7 for _, _, ev_dmg in r.get("event_choices", []))
        or "BATHS" in r["killer_name"].upper()
    )

    fitness = round(avg_floor + (8.0 * act1_boss_rate) - (0.12 * avg_major_dmg), 2)

    macro = params["macro_params"]
    best_snap = params.get("best_batch_snapshot", {})
    best_fitness = float(best_snap.get("fitness", 0.0))

    action_notes = []

    if best_snap.get("macro_params") and batch_num >= 3 and fitness < (best_fitness - 2.2):
        macro = copy.deepcopy(best_snap["macro_params"])
        params["macro_params"] = macro
        action_notes.append(
            f"Rollback triggered: Batch {batch_num} fitness ({fitness}) dropped below Best Batch {best_snap.get('batch_num')} ({best_fitness}); restored best macro_params"
        )
    else:
        if fitness >= best_fitness or not best_snap.get("macro_params"):
            params["best_batch_snapshot"] = {
                "batch_num": batch_num,
                "fitness": fitness,
                "macro_params": copy.deepcopy(macro),
            }
            action_notes.append(f"New best batch fitness achieved ({fitness})")

        if early_hallway_deaths / n >= 0.40 or avg_major_dmg >= 38.0:
            macro["rest_hp_threshold"] = round(
                clamp(macro["rest_hp_threshold"] + 0.03, *MACRO_BOUNDS["rest_hp_threshold"]), 2
            )
            macro["act2_rest_hp_threshold"] = round(
                clamp(macro["act2_rest_hp_threshold"] + 0.03, *MACRO_BOUNDS["act2_rest_hp_threshold"]), 2
            )
            macro["act1_tempo_weight"] = round(
                clamp(macro.get("act1_tempo_weight", 1.25) + 0.08, *MACRO_BOUNDS["act1_tempo_weight"]), 2
            )
            macro["scaling_pivot_floor"] = int(
                clamp(macro.get("scaling_pivot_floor", 9) + 1, *MACRO_BOUNDS["scaling_pivot_floor"])
            )
            action_notes.append(
                f"High hallway attrition ({early_hallway_deaths}/{n} early deaths) -> raised rest_hp_threshold to {macro['rest_hp_threshold']} & act1_tempo_weight to {macro['act1_tempo_weight']}"
            )
        elif early_hallway_deaths / n <= 0.25 and boss_deaths / n >= 0.30:
            macro["rest_hp_threshold"] = round(
                clamp(macro["rest_hp_threshold"] - 0.02, *MACRO_BOUNDS["rest_hp_threshold"]), 2
            )
            macro["scaling_pivot_floor"] = int(
                clamp(macro.get("scaling_pivot_floor", 9) - 1, *MACRO_BOUNDS["scaling_pivot_floor"])
            )
            macro["event_hp_loss_caution_scale"] = round(
                clamp(macro.get("event_hp_loss_caution_scale", 0.95) - 0.06, *MACRO_BOUNDS["event_hp_loss_caution_scale"]), 2
            )
            macro["event_high_reward_hp_trade_scale"] = round(
                clamp(macro.get("event_high_reward_hp_trade_scale", 0.70) - 0.05, *MACRO_BOUNDS["event_high_reward_hp_trade_scale"]), 2
            )
            action_notes.append(
                f"Low hallway deaths but high Boss losses ({boss_deaths}/{n}) -> lowered scaling_pivot_floor to {macro['scaling_pivot_floor']} & event caution for stronger Boss scaling"
            )

        if heavy_deck_runs / n >= 0.30 and boss_deaths / n >= 0.25:
            old_thresh = macro.get("card_skip_thresholds", [54, 62, 70, 76])
            macro["card_skip_thresholds"] = [min(82, int(x) + 2) for x in old_thresh]
            macro["duplicate_penalty_scale"] = round(
                clamp(macro.get("duplicate_penalty_scale", 1.0) + 0.08, *MACRO_BOUNDS["duplicate_penalty_scale"]), 2
            )
            macro["tempo_saturation_count"] = int(
                clamp(macro.get("tempo_saturation_count", 2) - 1, *MACRO_BOUNDS["tempo_saturation_count"])
            )
            action_notes.append(
                f"Deck bloat detected ({heavy_deck_runs}/{n} heavy decks) -> raised card_skip_thresholds to {macro['card_skip_thresholds']} & tightened tempo_saturation_count to {macro['tempo_saturation_count']}"
            )

        if event_self_harm_runs / n >= 0.25:
            macro["event_hp_loss_caution_scale"] = round(
                clamp(macro.get("event_hp_loss_caution_scale", 0.95) + 0.10, *MACRO_BOUNDS["event_hp_loss_caution_scale"]), 2
            )
            action_notes.append(
                f"Event HP loss attrition ({event_self_harm_runs}/{n}) -> increased event_hp_loss_caution_scale to {macro['event_hp_loss_caution_scale']}"
            )
        elif event_self_harm_runs == 0 and macro.get("event_hp_loss_caution_scale", 0.95) > 0.90:
            macro["event_hp_loss_caution_scale"] = round(
                clamp(macro.get("event_hp_loss_caution_scale", 0.95) - 0.04, *MACRO_BOUNDS["event_hp_loss_caution_scale"]), 2
            )
    summary = {
        "batch_num": batch_num,
        "runs_count": n,
        "avg_floor": round(avg_floor, 2),
        "act1_boss_rate": round(act1_boss_rate, 2),
        "avg_major_dmg": round(avg_major_dmg, 1),
        "fitness": fitness,
        "adjustments": action_notes,
        "macro_snapshot": copy.deepcopy(params["macro_params"]),
    }
    params.setdefault("batch_history", []).append(summary)
    save_strategy_params(params)
    participating_chars = {normalize_char_key(r.get("character")) for r in (runs or [])}
    for ck in participating_chars:
        if ck != "DEFAULT":
            char_params = load_char_params(ck)
            if "macro_params" not in char_params:
                char_params["macro_params"] = {}
            for mk, mv in params["macro_params"].items():
                char_params["macro_params"][mk] = mv
            save_char_params(ck, char_params)
    return params, "; ".join(action_notes) if action_notes else "no_macro_change"


def bootstrap_from_existing_recaps():
    """
    Bootstraps strategy_params.json from all existing STS2 Recap/recap_batch_*.md files
    so the AI starts with calibrated weights from the 34+ runs already played.
    """
    params = load_strategy_params(force_reload=True)
    if not os.path.exists(RECAP_DIR):
        return params

    recap_files = sorted(
        [f for f in os.listdir(RECAP_DIR) if f.startswith("recap_batch_") and f.endswith(".md")],
        key=lambda name: int(name.replace("recap_batch_", "").replace(".md", ""))
        if name.replace("recap_batch_", "").replace(".md", "").isdigit()
        else 999,
    )
    for fname in recap_files:
        b_str = fname.replace("recap_batch_", "").replace(".md", "")
        b_num = int(b_str) if b_str.isdigit() else 1
        fpath = os.path.join(RECAP_DIR, fname)
        runs = parse_recap_markdown_runs(fpath)
        for r in runs:
            update_from_run_telemetry(
                seed=r["seed"],
                character=r["character"],
                total_floor=r["floor"],
                is_win=bool(r.get("is_win", False)),
                picked_cards=r["picked_cards"],
                ancient_relic=r["ancient_relic"],
                damage_events=r["damage_events"],
                event_choices=r["event_choices"],
                killer_name=r["killer_name"],
                killer_dmg=r["killer_dmg"],
            )
        if len(runs) >= 10:
            evolve_macro_strategy_on_batch_complete(b_num, fpath)

    return load_strategy_params(force_reload=True)


if __name__ == "__main__":
    p = bootstrap_from_existing_recaps()
    print(f"Calibrated strategy_params.json across {p.get('total_runs_calibrated')} runs.")
    print("Macro params:", json.dumps(p.get("macro_params"), indent=2, ensure_ascii=False))
    print("Character baselines:", json.dumps(p.get("character_baselines"), indent=2, ensure_ascii=False))
    print("Batch history count:", len(p.get("batch_history", [])))

"""
STS2 AI Sieve: Atomic Regular Expression Sieve & Upgrade Skeleton Differ.

Performs:
1. Deterministic atomic elimination on card text using Span Erasure (16 STS2-native atomic primitives).
2. Bracket live combat truth value extraction (Deal X damage / Gain X Block / Hits X times).
3. Conditional token infection prevention (if / when / whenever / next turn / per / for each / piles).
4. In-combat vs Out-of-combat functional card segregation (Bullet Time, Dredge, Powers).
5. Upgrade skeleton diffing: numeric deltas (including channel_count & replay_mult) vs qualitative semantic leaps.
"""

import re
from typing import Any, Dict, List, Optional

CONDITIONAL_PATTERNS = re.compile(
    r"\b(?:if|when|whenever|the first time|each turn|next turn|at the start of|at the end of|per|for each|equal to|draw pile|discard pile|exhaust pile|hand)\b|(?<!for )\bevery\b",
    re.I,
)

CONDITIONAL_TOKENS = (
    "if",
    "when",
    "whenever",
    "every",
    "the first time",
    "each turn",
    "next turn",
    "at the start of",
    "at the end of",
    "per",
    "for each",
    "equal to",
    "draw pile",
    "discard pile",
    "exhaust pile",
    "hand",
)

# Cards/mechanics in STS2 known to generate/discover random cards
RANDOM_GENERATION_PATTERNS = (
    r"\b(?:add|adds|create|creates)\s+(?:\d+|a|an)\s+random\s+(?:upgraded\s+)?(?:colorless\s+)?(?:0\[[^\]]*energy[^\]]*\]\s+)?(?:cards?|attacks?|skills?|powers?)\b",
    r"\bchoose\s+1\s+of\s+3\s+random\s+(?:upgraded\s+)?(?:colorless\s+)?(?:cards?|attacks?|skills?|powers?)\b",
    r"\bfill\s+your\s+hand\s+with\s+random\b",
    r"\badd\s+a\s+random\b",
    r"\bcreate\s+a\s+random\b",
    r"\bdiscovery\b",
    r"\bwhite\s*noise\b",
    r"\bsplash\b",
    r"\btoolbox\b",
)

CARD_KEYWORDS_SET = (
    "exhaust",
    "ethereal",
    "innate",
    "retain",
    "sly",
    "eternal",
    "unplayable",
)

ENERGY_ICON_RE = r"\[(?:[a-z_]*_)?energy[^\]]*\]"
STAR_ICON_RE = r"\[(?:[a-z_]*_)?star[^\]]*\]"


def _erase_span(text: str, start: int, end: int) -> str:
    """Replaces text[start:end] with spaces of equal length to preserve indices."""
    return text[:start] + (" " * (end - start)) + text[end:]


def _clean_residual_fragment(rem: str) -> str:
    """Cleans leftover whitespace, punctuation, and standalone connectors after span erasure."""
    s = re.sub(r"\s+", " ", rem).strip()
    prev = None
    while s != prev:
        prev = s
        s = re.sub(r"^[,;:\.\-&•]+|[,;:\.\-&•]+$", "", s).strip()
        s = re.sub(r"^(?:and|then|plus)\b\s*|\s*\b(?:and|then|plus)$", "", s, flags=re.IGNORECASE).strip()
    return s


def _extract_replay_from_keywords(kw_list: List[Any]) -> int:
    """Extracts max Replay K count from card keywords list."""
    max_rep = 0
    for k in kw_list or []:
        if isinstance(k, dict):
            name = str(k.get("name") or k.get("id") or "").lower()
            amt = k.get("amount")
            if "replay" in name:
                if amt is not None and str(amt).isdigit():
                    max_rep = max(max_rep, int(amt))
                else:
                    m = re.search(r"replay\s+(\d+)", name)
                    max_rep = max(max_rep, int(m.group(1)) if m else 1)
        else:
            name = str(k or "").lower()
            if "replay" in name:
                m = re.search(r"replay\s+(\d+)", name)
                max_rep = max(max_rep, int(m.group(1)) if m else 1)
    return max_rep


def _extract_replay_from_enchantment(enc: Any) -> int:
    """Extracts Replay count from card enchantment (SPIRAL / GLAM default +1)."""
    if not enc:
        return 0
    if isinstance(enc, dict):
        enc_id = str(enc.get("id") or enc.get("name") or "").upper()
        amt = enc.get("amount")
        if any(tag in enc_id for tag in ("SPIRAL", "GLAM", "REPLAY")):
            if amt is not None and str(amt).isdigit():
                return int(amt)
            m = re.search(r"REPLAY[_\s]+(\d+)", enc_id)
            return int(m.group(1)) if m else 1
    else:
        enc_str = str(enc).upper()
        if any(tag in enc_str for tag in ("SPIRAL", "GLAM", "REPLAY")):
            m = re.search(r"REPLAY[_\s]+(\d+)", enc_str)
            return int(m.group(1)) if m else 1
    return 0


def _apply_keyword_string(kw_str: str, atomic: Dict[str, Any]) -> None:
    """Populates atomic keyword flags from a keyword name string."""
    k_low = kw_str.strip().lower()
    if k_low == "exhaust":
        atomic["exhaust"] = True
    elif k_low == "ethereal":
        atomic["ethereal"] = True
    elif k_low == "innate":
        atomic["innate"] = True
    elif k_low == "retain":
        atomic["retain"] = True
    elif k_low == "sly":
        atomic["sly"] = True
    elif k_low == "eternal":
        atomic["eternal"] = True
    elif k_low == "unplayable":
        atomic["unplayable"] = True
    else:
        m_rep = re.fullmatch(r"replay(?:\s+(\d+))?", k_low)
        if m_rep:
            val = int(m_rep.group(1)) if m_rep.group(1) else 1
            atomic["replay"] = max(atomic["replay"], val)


def _normalize_skeleton(clauses: List[str]) -> List[str]:
    """Normalizes digits in residual clauses to <N> for structural skeleton diffing."""
    return sorted(
        re.sub(r"\b\d+\b", "<N>", c.strip().lower())
        for c in clauses
        if c.strip()
    )


_SIEVE_CACHE: Dict[Any, Dict[str, Any]] = {}


def _copy_sieve_result(res: Dict[str, Any]) -> Dict[str, Any]:
    atom = dict(res["atomic"])
    if "channel" in atom and isinstance(atom["channel"], list):
        atom["channel"] = list(atom["channel"])
    return {
        "atomic": atom,
        "residual_clauses": list(res["residual_clauses"]),
        "is_pure_atomic": res["is_pure_atomic"],
        "context_sensitive": res["context_sensitive"],
        "creates_random_card": res["creates_random_card"],
    }


def sieve_card_text(card: Dict[str, Any], in_combat: bool = True) -> Dict[str, Any]:
    """
    Sieves card text into pure atomic primitives and isolated residual clauses
    using Span Erasure so unparsed compound side-effects are never swallowed.

    Returns:
        {
            "atomic": { ... },
            "residual_clauses": [str, ...],
            "is_pure_atomic": bool,
            "context_sensitive": bool,
            "creates_random_card": bool,
        }
    """
    if not isinstance(card, dict):
        card = {}

    desc = str(
        card.get("description")
        or card.get("text")
        or card.get("card_description")
        or ""
    ).strip()

    ctype = str(card.get("type") or card.get("card_type") or "").strip().title()
    card_id = str(card.get("id") or card.get("card_id") or "").upper()
    card_name = str(card.get("name") or card.get("card_name") or "").upper()
    kw_raw = card.get("keywords")
    kw_key = tuple(str(k) for k in kw_raw) if isinstance(kw_raw, (list, tuple)) else None

    cache_key = (desc, ctype, card_id, card_name, in_combat, kw_key)
    cached = _SIEVE_CACHE.get(cache_key)
    if cached is not None:
        return _copy_sieve_result(cached)

    atomic: Dict[str, Any] = {
        "damage": 0,
        "hits": 0,
        "x_times": False,
        "is_aoe": False,
        "block": 0,
        "draw": 0,
        "energy_gain": 0,
        "star_gain": 0,
        "summon": 0,
        "osty_damage": 0,
        "doom": 0,
        "channel": [],
        "evoke": False,
        "evoke_count": 0,
        "evoke_all": False,
        "focus": 0,
        "forge": 0,
        "strength": 0,
        "temp_strength": 0,
        "dexterity": 0,
        "temp_dexterity": 0,
        "temp_focus": 0,
        "vigor": 0,
        "plating": 0,
        "stretch": 0,
        "vulnerable": 0,
        "weak": 0,
        "poison": 0,
        "self_hp_loss": 0,
        "exhaust": False,
        "ethereal": False,
        "innate": False,
        "retain": False,
        "sly": False,
        "eternal": False,
        "replay": 0,
        "unplayable": False,
        # Built-in single-turn/next-turn counters
        "orb_slots": 0,
        "next_turn_energy": 0,
        # Built-in turn operators (when in_combat=True)
        "turn_cost_delta": 0,
        "no_draw": False,
        "free_hand": False,
        "osty_dies": False,
        "strangle": 0,
        "rage": 0,
        "bounce_return": False,
        "retain_stretch": False,
    }

    # 1. Bracket Live Combat Truth Value Extraction (Highest priority)
    bracket_dmg: Optional[int] = None
    m_bdmg = (
        re.search(r"\((?:deal\s+)?(\d+)\s+damage\)", desc, re.IGNORECASE)
        or re.search(r"\[(?:deal\s+)?(\d+)\s+damage\]", desc, re.IGNORECASE)
        or re.search(r"\bdeals?\s+(?:\d+|!\w+!)\s*\((\d+)\)\s+damage\b", desc, re.IGNORECASE)
    )
    if m_bdmg:
        bracket_dmg = int(m_bdmg.group(1))

    bracket_blk: Optional[int] = None
    m_bblk = (
        re.search(r"\((?:gain\s+)?(\d+)\s+block\)", desc, re.IGNORECASE)
        or re.search(r"\[(?:gain\s+)?(\d+)\s+block\]", desc, re.IGNORECASE)
        or re.search(r"\bgain\s+(?:\d+|!\w+!)\s*\((\d+)\)\s+block\b", desc, re.IGNORECASE)
    )
    if m_bblk:
        bracket_blk = int(m_bblk.group(1))

    bracket_hits: Optional[int] = None
    m_bhits = (
        re.search(r"\((?:hits\s+)?(\d+)\s+times?\)", desc, re.IGNORECASE)
        or re.search(r"\[(?:hits\s+)?(\d+)\s+times?\]", desc, re.IGNORECASE)
        or re.search(r"\bhits\s+(?:\d+|!\w+!)\s*\((\d+)\)\s+times?\b", desc, re.IGNORECASE)
    )
    if m_bhits:
        bracket_hits = int(m_bhits.group(1))

    # 2. Extract structured keywords from card["keywords"]
    # Note: McpMod.Wiki.cs serializes card.HoverTips as keywords. Because Ethereal's hover tip
    # references Exhaust, cards with Ethereal (e.g. Echo Form) leak "Exhaust" into keywords.
    # Only trust "exhaust" from keywords alongside "ethereal" when description actually carries
    # a standalone Exhaust keyword clause.
    kw_list = card.get("keywords") or []
    kw_names = [
        str(k.get("name", "") if isinstance(k, dict) else k).lower() for k in kw_list
    ]
    has_ethereal_kw = any(re.search(r"\bethereal\b", kw) for kw in kw_names)
    desc_has_standalone_exhaust = bool(
        re.search(r"(?:^|[.;\n,])\s*exhaust\s*(?:$|[.;\n,])", desc, re.IGNORECASE)
    )
    desc_mentions_exhaust_ref = bool(re.search(r"\bexhaust\w*\b", desc, re.IGNORECASE))
    desc_mentions_ethereal_ref = bool(
        re.search(r"\b(?:ethereal\s+cards?|(?:gains?|add(?:s|ed)?)\s+ethereal)\b", desc, re.IGNORECASE)
    )
    desc_has_standalone_ethereal = bool(
        re.search(r"(?:^|[.;\n,])\s*ethereal\s*(?:$|[.;\n,])", desc, re.IGNORECASE)
    )
    desc_has_standalone_retain = bool(
        re.search(r"(?:^|[.;\n,])\s*retain\s*(?:$|[.;\n,])", desc, re.IGNORECASE)
    )
    desc_mentions_forge_or_retain_ref = bool(re.search(r"\b(?:forge|sovereign blade|retain)\b", desc, re.IGNORECASE))
    desc_has_standalone_sly = bool(
        re.search(r"(?:^|[.;\n,])\s*sly\s*(?:$|[.;\n,])", desc, re.IGNORECASE)
    )
    desc_mentions_sly_ref = bool(re.search(r"\bsly\b", desc, re.IGNORECASE))
    desc_has_standalone_unplayable = bool(
        re.search(r"(?:^|[.;\n,])\s*unplayable\s*(?:$|[.;\n,])", desc, re.IGNORECASE)
    )
    desc_mentions_unplayable_token_ref = bool(
        re.search(r"\b(?:soot|dazed|wound|void|sadness|unplayable)\b", desc, re.IGNORECASE)
    )
    desc_mentions_replay_ref = bool(
        re.search(r"\b(?:gains?|add(?:s|ed)?|without)\s+replay\b", desc, re.IGNORECASE)
    )
    for kw in kw_names:
        for base_kw in CARD_KEYWORDS_SET:
            if re.search(rf"\b{base_kw}\b", kw):
                if desc.strip():
                    # Live MCP omits keyword text from description occasionally (e.g. Echo Form Ethereal),
                    # so suppress hover-tip leaks when description references the keyword non-standalone or pulls it in indirectly.
                    if base_kw == "exhaust" and (has_ethereal_kw or desc_mentions_exhaust_ref) and not desc_has_standalone_exhaust:
                        continue
                    if base_kw == "ethereal" and desc_mentions_ethereal_ref and not desc_has_standalone_ethereal:
                        continue
                    if base_kw == "retain" and desc_mentions_forge_or_retain_ref and not desc_has_standalone_retain:
                        continue
                    if base_kw == "sly" and desc_mentions_sly_ref and not desc_has_standalone_sly:
                        continue
                    if base_kw == "unplayable" and desc_mentions_unplayable_token_ref and not desc_has_standalone_unplayable:
                        continue
                atomic[base_kw] = True
    if not (desc.strip() and desc_mentions_replay_ref):
        atomic["replay"] = max(atomic["replay"], _extract_replay_from_keywords(kw_list))

    full_text_lower = (desc + " " + " ".join(kw_names)).lower()

    # 3. Detect random card creation (exclude delayed Powers in combat so they don't get
    #    bogus Information-First RNG bonuses or block Stage 1A-1 0-cost accelerators).
    creates_random_card = False
    if not (in_combat and ctype == "Power"):
        for pat in RANDOM_GENERATION_PATTERNS:
            if (
                re.search(pat, full_text_lower)
                or re.search(pat, card_id.lower())
                or re.search(pat, card_name.lower())
            ):
                creates_random_card = True
                break

    # 4. Clause splitting
    # Mask '.png' inside [energy_icon.png] / [star_icon.png] to protect clause boundary splitting
    protected_desc = desc.replace(".png", "_png_masked")
    raw_clauses = [
        c.strip().replace("_png_masked", ".png")
        for c in re.split(r"[\;\n]+|(?<!\w\.\w)\.(?!\d)", protected_desc)
        if c.strip()
    ]

    residual_clauses: List[str] = []
    has_rule_operator = False
    context_sensitive = False

    kw_clause_re = re.compile(
        r"^(?:exhaust|ethereal|innate|retain|sly|eternal|unplayable|replay(?:\s+\d+)?)"
        r"(?:\s*,\s*(?:exhaust|ethereal|innate|retain|sly|eternal|unplayable|replay(?:\s+\d+)?))*$",
        re.IGNORECASE,
    )

    for clause in raw_clauses:
        rem = clause.strip()
        if not rem:
            continue

        # Standalone keyword-only clause (e.g. "Exhaust", "Innate, Retain", "Replay 2")
        if kw_clause_re.fullmatch(rem):
            for kw_part in rem.split(","):
                _apply_keyword_string(kw_part, atomic)
            continue

        # Built-in single-turn rule operators (Span Erasure when in_combat=True)
        rule_patterns = [
            ("turn_cost_delta", re.compile(rf"cards\s+cost\s+an\s+additional\s+(?:(\d+)(?:\s+energy\b|\s*{ENERGY_ICON_RE})|({ENERGY_ICON_RE}(?:\s*{ENERGY_ICON_RE})*))\s+this\s+turn", re.I)),
            ("no_draw", re.compile(r"cannot\s+draw\s+(?:additional\s+)?cards\s+this\s+turn", re.I)),
            ("free_hand", re.compile(r"all\s+cards\s+in\s+your\s+hand\s+are\s+free\s+to\s+play\s+this\s+turn", re.I)),
            ("osty_dies", re.compile(r"(?<!\bif\s)(?<!\bwhen\s)(?<!\bwhenever\s)\b(?:osty\s+dies|he\s+dies)\b", re.I)),
            ("strangle", re.compile(r"whenever\s+you\s+play\s+a\s+card\s+this\s+turn[,\s]+the\s+enemy\s+loses\s+(\d+)\s+hp", re.I)),
            ("rage", re.compile(r"whenever\s+you\s+play\s+an\s+attack\s+this\s+turn[,\s]+gain\s+(\d+)\s+block", re.I)),
            ("bounce_return", re.compile(r"(?:at\s+the\s+start\s+of\s+your\s+)?next\s+turn[,\s]+return\s+this(?:\s+card)?\s+to\s+your\s+hand", re.I)),
            ("retain_stretch", re.compile(r"stretch\s+is\s+not\s+consumed\s+by\s+this\s+card", re.I)),
        ]

        matched_rule_out_of_combat = False
        for op_name, pat in rule_patterns:
            for m in list(pat.finditer(rem)):
                has_rule_operator = True
                if op_name == "turn_cost_delta":
                    if m.group(1):
                        atomic[op_name] = int(m.group(1))
                    else:
                        atomic[op_name] = len(re.findall(ENERGY_ICON_RE, m.group(2) or m.group(0), re.I))
                if in_combat:
                    if op_name in ("no_draw", "free_hand", "osty_dies", "bounce_return", "retain_stretch"):
                        atomic[op_name] = True
                    elif op_name != "turn_cost_delta":
                        atomic[op_name] = int(m.group(1))
                    rem = _erase_span(rem, m.start(), m.end())
                else:
                    matched_rule_out_of_combat = True
        if matched_rule_out_of_combat:
            residual_clauses.append(clause)
            continue

        # Next-turn energy extraction (before CONDITIONAL_PATTERNS catches "next turn")
        for m in list(re.finditer(rf"\bnext\s+turn[,\s]+gain\s+(\d+)(?:\s+energy\b|\s*{ENERGY_ICON_RE})", rem, re.I)):
            atomic["next_turn_energy"] += int(m.group(1))
            rem = _erase_span(rem, m.start(), m.end())

        for m in list(re.finditer(rf"\bnext\s+turn[,\s]+gain\s+({ENERGY_ICON_RE}(?:\s*(?:(?:,|and)\s*)?{ENERGY_ICON_RE})*)", rem, re.I)):
            atomic["next_turn_energy"] += len(re.findall(ENERGY_ICON_RE, m.group(1), re.I))
            rem = _erase_span(rem, m.start(), m.end())

        rem_clean_pre = _clean_residual_fragment(rem)
        if not rem_clean_pre:
            continue

        # Check for conditional infection tokens on the remaining unconsumed text
        rem_low = rem.lower()
        if CONDITIONAL_PATTERNS.search(rem_low):
            residual_clauses.append(rem_clean_pre)
            if any(
                t in rem_low
                for t in (
                    "draw pile",
                    "discard pile",
                    "exhaust pile",
                    "hand",
                    "per ",
                    "for each",
                    "equal to",
                )
            ):
                context_sensitive = True
            continue

        # Atomic primitive Span Erasure on uninfected rem
        had_damage_in_clause = False
        had_hits_modifier = False

        # 0. Osty deals X damage (must run BEFORE generic dmg_pat so Osty attacks aren't hijacked)
        for m in re.finditer(r"\bosty\s+deals\s+(\d+)\s+damage\b", rem, re.I):
            atomic["osty_damage"] += int(m.group(1))
            rem = _erase_span(rem, m.start(), m.end())

        # 1. Base Damage & Hits & AOE & X times
        dmg_pat = re.compile(r"\(?\bdeals?\s+(?:(\d+)|!\w+!)(?:\s*\((\d+)\))?\s+damage\b\)?", re.I)
        for m in dmg_pat.finditer(rem):
            dyn_val = int(m.group(2)) if m.group(2) else None
            base_val = int(m.group(1)) if m.group(1) else 0
            val = bracket_dmg if bracket_dmg is not None else (dyn_val if dyn_val is not None else base_val)
            if bracket_dmg is not None and atomic["damage"] == 0:
                atomic["damage"] = val
            elif bracket_dmg is None:
                atomic["damage"] += val
            rem = _erase_span(rem, m.start(), m.end())
            had_damage_in_clause = True

        if bracket_dmg is not None:
            for m in re.finditer(r"[\(\[]\s*(?:deal\s+)?\d+\s+damage\s*[\)\]]", rem, re.I):
                rem = _erase_span(rem, m.start(), m.end())

        # AOE check & enemy lose HP (record in damage, hits=1, is_aoe=True)
        for m in re.finditer(r"\ball\s+enemies\s+lose\s+(\d+)\s+hp\b", rem, re.I):
            atomic["is_aoe"] = True
            atomic["damage"] = int(m.group(1))
            atomic["hits"] = max(1, atomic["hits"])
            had_damage_in_clause = True
            rem = _erase_span(rem, m.start(), m.end())

        # Note: 'all enemies gain/lose/take/heal ...' is a debuff/buff/HP clause; do not erase so it remains in residual_clauses
        for m in re.finditer(r"\b(?:to\s+)?all\s+enemies(?!\s+(?:gain|lose|take|heal))\b", rem, re.I):
            atomic["is_aoe"] = True
            rem = _erase_span(rem, m.start(), m.end())

        # Standalone or parenthesized hits modifiers
        for m in re.finditer(r"\(\s*hits\s+(\d+)\s+times?\s*\)|\bhits\s+(\d+)\s+times?\b", rem, re.I):
            h_val = int(m.group(1) or m.group(2))
            atomic["hits"] = h_val
            rem = _erase_span(rem, m.start(), m.end())
            had_hits_modifier = True

        for m in re.finditer(r"\bx(?:\+\d+)?\s+times\b", rem, re.I):
            atomic["x_times"] = True
            rem = _erase_span(rem, m.start(), m.end())
            had_hits_modifier = True

        # Evoke (consume before 'twice' so 'Evoke your next/rightmost Orb twice' or 'Evoke all of your Orbs twice' doesn't mis-set damage hits)
        for m in re.finditer(r"\bevoke\s+all(?:\s+of\s+your)?\s+orbs(?:\s+(\d+)\s+times?|\s+twice)?\b", rem, re.I):
            atomic["evoke"] = True
            atomic["evoke_all"] = True
            cnt = int(m.group(1)) if m.group(1) else (2 if "twice" in m.group(0).lower() else 1)
            atomic["evoke_count"] = max(atomic["evoke_count"], cnt)
            rem = _erase_span(rem, m.start(), m.end())

        for m in re.finditer(r"\bevoke(?:\s+(?:your\s+(?:(?:next|rightmost|leftmost)\s+)?orb|an\s+orb))?(?:\s+(\d+)\s+times?|\s+twice)?\b", rem, re.I):
            atomic["evoke"] = True
            cnt = int(m.group(1)) if m.group(1) else (2 if "twice" in m.group(0).lower() else 1)
            atomic["evoke_count"] = max(atomic["evoke_count"], cnt)
            rem = _erase_span(rem, m.start(), m.end())

        if had_damage_in_clause:
            for m in re.finditer(r"\btwice\b", rem, re.I):
                atomic["hits"] = 2
                rem = _erase_span(rem, m.start(), m.end())
                had_hits_modifier = True
            for m in re.finditer(r"\b(?:thrice|three\s+times)\b", rem, re.I):
                atomic["hits"] = 3
                rem = _erase_span(rem, m.start(), m.end())
                had_hits_modifier = True
            for m in re.finditer(r"\b(\d+)\s+times\b", rem, re.I):
                atomic["hits"] = int(m.group(1))
                rem = _erase_span(rem, m.start(), m.end())
                had_hits_modifier = True

            if not had_hits_modifier and not atomic["x_times"]:
                if bracket_hits is not None:
                    atomic["hits"] = bracket_hits
                elif atomic["hits"] == 0:
                    atomic["hits"] = 1

        # 2. Base Block
        blk_pat = re.compile(
            r"\[?\(?\bgain\s+(?:(\d+)|!\w+!)(?:\s*\[?\(?(?:gain\s+)?(\d+)\s+block\)?\]?|\s*\((\d+)\))?\s+block\b\)?\]?",
            re.I,
        )
        matched_blk = False
        for m in blk_pat.finditer(rem):
            matched_blk = True
            if bracket_blk is not None and atomic["block"] == 0:
                atomic["block"] = bracket_blk
            elif bracket_blk is None:
                for grp in reversed(m.groups()):
                    if grp and grp.isdigit():
                        atomic["block"] += int(grp)
                        break
            rem = _erase_span(rem, m.start(), m.end())

        if not matched_blk:
            for m in re.finditer(r"\[?\(?gain\s+(\d+)\s+block\)?\]?", rem, re.I):
                if bracket_blk is not None and atomic["block"] == 0:
                    atomic["block"] = bracket_blk
                elif bracket_blk is None:
                    atomic["block"] += int(m.group(1))
                rem = _erase_span(rem, m.start(), m.end())
        if bracket_blk is not None:
            for m in re.finditer(r"[\(\[]\s*(?:gain\s+)?\d+\s+block\s*[\)\]]", rem, re.I):
                rem = _erase_span(rem, m.start(), m.end())
        if matched_blk and not had_damage_in_clause:
            m_bt = re.search(r"\btwice\b", rem, re.I)
            if m_bt:
                atomic["block"] *= 2
                rem = _erase_span(rem, m_bt.start(), m_bt.end())

        # 3. Draw
        for m in re.finditer(r"\bdraw\s+(\d+|a|an)\s+cards?\b", rem, re.I):
            cnt_str = m.group(1).lower()
            atomic["draw"] += 1 if cnt_str in ("a", "an") else int(cnt_str)
            rem = _erase_span(rem, m.start(), m.end())

        # 4. Energy & Stars (Numeric + Multi-icon, including character-prefixed icons)
        for m in re.finditer(rf"\bgain\s+(\d+)(?:\s+energy\b|\s*{ENERGY_ICON_RE})", rem, re.I):
            atomic["energy_gain"] += int(m.group(1))
            rem = _erase_span(rem, m.start(), m.end())

        for m in re.finditer(rf"\bgain\s+({ENERGY_ICON_RE}(?:\s*(?:(?:,|and)\s*)?{ENERGY_ICON_RE})*)", rem, re.I):
            atomic["energy_gain"] += len(re.findall(ENERGY_ICON_RE, m.group(1), re.I))
            rem = _erase_span(rem, m.start(), m.end())

        if re.fullmatch(rf"\s*(?:{ENERGY_ICON_RE}\s*)+", rem, re.I):
            atomic["energy_gain"] += len(re.findall(ENERGY_ICON_RE, rem, re.I))
            rem = " " * len(rem)

        for m in re.finditer(rf"\bgain\s+(\d+)\s+stars?\b|\bgain\s+(\d+)\s*{STAR_ICON_RE}", rem, re.I):
            val_str = m.group(1) or m.group(2)
            atomic["star_gain"] += int(val_str)
            rem = _erase_span(rem, m.start(), m.end())

        for m in re.finditer(rf"\bgain\s+({STAR_ICON_RE}(?:\s*(?:(?:,|and)\s*)?{STAR_ICON_RE})*)", rem, re.I):
            atomic["star_gain"] += len(re.findall(STAR_ICON_RE, m.group(1), re.I))
            rem = _erase_span(rem, m.start(), m.end())

        if re.fullmatch(rf"\s*(?:{STAR_ICON_RE}\s*)+", rem, re.I):
            atomic["star_gain"] += len(re.findall(STAR_ICON_RE, rem, re.I))
            rem = " " * len(rem)

        # 5. Necrobinder Summon (Osty attacks are extracted before dmg_pat; Doom is handled with debuff_pat)
        for m in re.finditer(r"\bsummon\s+(\d+)\b", rem, re.I):
            atomic["summon"] += int(m.group(1))
            rem = _erase_span(rem, m.start(), m.end())

        # 6. Defect Channel N Orbs & Focus
        chan_pat = re.compile(
            r"\bchannel\s+((?:(?:a|an|\d+)\s+)?(?:lightning|frost|dark|glass|plasma)"
            r"(?:\s*(?:,|and)\s*(?:(?:a|an|\d+)\s+)?(?:lightning|frost|dark|glass|plasma))*)\b",
            re.I,
        )
        for m in chan_pat.finditer(rem):
            orb_pairs = re.findall(
                r"(?:(a|an|\d+)\s+)?(lightning|frost|dark|glass|plasma)",
                m.group(1),
                re.I,
            )
            for qty_str, orb_type in orb_pairs:
                qty = 1 if (not qty_str or qty_str.lower() in ("a", "an")) else int(qty_str)
                atomic["channel"].extend([orb_type.lower()] * qty)
            rem = _erase_span(rem, m.start(), m.end())

        for m in re.finditer(r"\bgain\s+(\d+)\s+focus(\s+this\s+turn)?\b", rem, re.I):
            if m.group(2):
                atomic["temp_focus"] += int(m.group(1))
            else:
                atomic["focus"] += int(m.group(1))
            rem = _erase_span(rem, m.start(), m.end())

        for m in re.finditer(r"\bgain\s+(\d+)\s+orb\s+slots?\b", rem, re.I):
            atomic["orb_slots"] += int(m.group(1))
            rem = _erase_span(rem, m.start(), m.end())

        # 7. Regent Forge
        for m in re.finditer(r"\bforge\s+(\d+)\b", rem, re.I):
            atomic["forge"] += int(m.group(1))
            rem = _erase_span(rem, m.start(), m.end())

        # 8. Regular status & attributes (split "this turn" temporary buffs out of permanent scaling)
        buff_pat = re.compile(
            r"(?<!enemies\s)\bgain\s+(\d+\s+(?:strength|dexterity|vigor|plating|stretch)"
            r"(?:\s*(?:,|and)\s*\d+\s+(?:strength|dexterity|vigor|plating|stretch))*)\b(\s+this\s+turn\b)?",
            re.I,
        )
        for m in buff_pat.finditer(rem):
            is_temp_turn = bool(m.group(2))
            for val_s, stat_name in re.findall(r"(\d+)\s+(strength|dexterity|vigor|plating|stretch)", m.group(1), re.I):
                sk = stat_name.lower()
                if is_temp_turn and sk in ("strength", "dexterity"):
                    atomic[f"temp_{sk}"] += int(val_s)
                else:
                    atomic[sk] += int(val_s)
            rem = _erase_span(rem, m.start(), m.end())

        debuff_shared_pat = re.compile(
            r"\b(?:apply|applies)\s+(\d+)\s+(vulnerable|weak|poison)\s+and\s+(vulnerable|weak|poison)\b",
            re.I,
        )
        for m in debuff_shared_pat.finditer(rem):
            if re.match(r"\s+to\s+(?:you|yourself)\b", rem[m.end():], re.I):
                continue
            qty = int(m.group(1))
            atomic[m.group(2).lower()] += qty
            atomic[m.group(3).lower()] += qty
            rem = _erase_span(rem, m.start(), m.end())

        debuff_pat = re.compile(
            r"\b(?:apply|applies)\s+(\d+\s+(?:doom|vulnerable|weak|poison)"
            r"(?:\s*(?:,|and)\s*\d+\s+(?:doom|vulnerable|weak|poison))*)\b",
            re.I,
        )
        for m in debuff_pat.finditer(rem):
            if re.match(r"\s+to\s+(?:you|yourself)\b", rem[m.end():], re.I):
                continue
            for val_s, deb_name in re.findall(r"(\d+)\s+(doom|vulnerable|weak|poison)", m.group(1), re.I):
                atomic[deb_name.lower()] += int(val_s)
            rem = _erase_span(rem, m.start(), m.end())

        for m in re.finditer(r"(?<!all enemies\s)(?<!enemy\s)(?<!target\s)\blose\s+(\d+)\s+hp\b", rem, re.I):
            atomic["self_hp_loss"] += int(m.group(1))
            rem = _erase_span(rem, m.start(), m.end())

        # Check leftover text after Span Erasure
        leftover = _clean_residual_fragment(rem)
        if leftover:
            # Handle trailing standalone keywords (e.g. "Deal 6 damage, Exhaust")
            if kw_clause_re.fullmatch(leftover):
                for kw_part in leftover.split(","):
                    _apply_keyword_string(kw_part, atomic)
            else:
                residual_clauses.append(leftover)

    # Pure atomic check
    is_pure = len(residual_clauses) == 0

    # In/Out of combat segregation:
    # When out of combat, Powers, functional rule modifiers, deck-manipulating (e.g. Dredge) cards
    # are strictly NOT pure atomic so they are delegated to Agent strategy.
    is_dredge_or_retrieval = (
        "dredge" in card_id.lower()
        or "discard pile" in full_text_lower
        or "from your discard" in full_text_lower
    )
    if not in_combat:
        if ctype == "Power" or has_rule_operator or is_dredge_or_retrieval or creates_random_card:
            is_pure = False

    res = {
        "atomic": atomic,
        "residual_clauses": residual_clauses,
        "is_pure_atomic": is_pure,
        "context_sensitive": context_sensitive,
        "creates_random_card": creates_random_card,
    }
    _SIEVE_CACHE[cache_key] = res
    return _copy_sieve_result(res)


def diff_card_upgrade(
    card: Optional[Dict[str, Any]],
    base_wiki: Optional[Dict[str, Any]],
    upg_wiki: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Compares unupgraded base wiki representation against upgraded wiki representation.

    Calculates:
      - cost_diff: upg_cost - base_cost (e.g. 1 - 2 = -1)
      - star_cost_diff: upg_star_cost - base_star_cost
      - atomic_diffs: numeric deltas for extracted atomic primitives (including channel_count)
      - replay_mult: 1 + max(base_replay, card_replay) (SPIRAL/GLAM +1, Replay K +K)
      - has_semantic_leap: bool (qualitative leap or residual skeleton change)
      - leap_summary: str (human/agent-readable summary of the qualitative leap)
    """
    card = card or {}
    base_wiki = base_wiki or card
    upg_wiki = upg_wiki or card

    # Cost differences
    leap_notes: List[str] = []
    b_cost_raw = base_wiki.get("cost") if base_wiki.get("cost") is not None else card.get("cost")
    u_cost_raw = upg_wiki.get("cost") if upg_wiki.get("cost") is not None else card.get("cost")
    b_cost_s = str(b_cost_raw or "").strip().upper()
    u_cost_s = str(u_cost_raw or "").strip().upper()
    if b_cost_s.isdigit() and u_cost_s.isdigit():
        cost_diff = int(u_cost_s) - int(b_cost_s)
    elif b_cost_s != u_cost_s:
        cost_diff = 0
        leap_notes.append(f"Cost changed from {b_cost_s} to {u_cost_s}")
    else:
        cost_diff = 0

    b_star_raw = base_wiki.get("star_cost") if base_wiki.get("star_cost") is not None else card.get("star_cost")
    u_star_raw = upg_wiki.get("star_cost") if upg_wiki.get("star_cost") is not None else card.get("star_cost")
    b_star = int(b_star_raw) if str(b_star_raw or "").isdigit() else 0
    u_star = int(u_star_raw) if str(u_star_raw or "").isdigit() else 0
    star_cost_diff = u_star - b_star

    # Sieve both
    base_sieve = sieve_card_text(base_wiki, in_combat=True)
    upg_sieve = sieve_card_text(upg_wiki, in_combat=True)

    atomic_diffs: Dict[str, int] = {}
    numeric_fields = [
        "damage",
        "hits",
        "block",
        "draw",
        "energy_gain",
        "next_turn_energy",
        "star_gain",
        "summon",
        "osty_damage",
        "doom",
        "focus",
        "temp_focus",
        "orb_slots",
        "forge",
        "strength",
        "temp_strength",
        "dexterity",
        "temp_dexterity",
        "vigor",
        "plating",
        "stretch",
        "vulnerable",
        "weak",
        "poison",
        "self_hp_loss",
        "turn_cost_delta",
        "strangle",
        "rage",
        "evoke_count",
    ]
    for field in numeric_fields:
        delta = upg_sieve["atomic"].get(field, 0) - base_sieve["atomic"].get(field, 0)
        if delta != 0:
            atomic_diffs[field] = delta

    # Channel orb count delta
    base_chan_cnt = len(base_sieve["atomic"].get("channel") or [])
    upg_chan_cnt = len(upg_sieve["atomic"].get("channel") or [])
    if upg_chan_cnt - base_chan_cnt != 0:
        atomic_diffs["channel_count"] = upg_chan_cnt - base_chan_cnt

    # Replay multiplier: 1 + max(base_replay, card_replay)
    base_replay = max(
        int(base_sieve["atomic"].get("replay", 0)),
        int(upg_sieve["atomic"].get("replay", 0)),
    )
    card_sieve_replay = sieve_card_text(card, in_combat=True)["atomic"].get("replay", 0)
    card_desc_low = str(card.get("description") or card.get("text") or "").lower()
    card_mentions_replay_ref = bool(
        re.search(r"\b(?:gains?|add(?:s|ed)?|without)\s+replay\b", card_desc_low)
    )
    card_kw_replay = 0 if (card_desc_low.strip() and card_mentions_replay_ref) else _extract_replay_from_keywords(card.get("keywords") or [])
    enc_replay = _extract_replay_from_enchantment(card.get("enchantment"))
    card_replay = max(card_sieve_replay, card_kw_replay, enc_replay)
    replay_mult = 1 + max(base_replay, card_replay)

    # Qualitative Semantic Leap Detection
    b_desc = str(base_wiki.get("description") or "").lower()
    u_desc = str(upg_wiki.get("description") or "").lower()

    # 1. Gains/Removes Innate
    if upg_sieve["atomic"]["innate"] and not base_sieve["atomic"]["innate"]:
        leap_notes.append("Gains Innate")
    elif base_sieve["atomic"]["innate"] and not upg_sieve["atomic"]["innate"]:
        leap_notes.append("Removes Innate")

    # 2. Gains/Removes Retain
    if upg_sieve["atomic"]["retain"] and not base_sieve["atomic"]["retain"]:
        leap_notes.append("Gains Retain")
    elif base_sieve["atomic"]["retain"] and not upg_sieve["atomic"]["retain"]:
        leap_notes.append("Removes Retain")

    # 3. Removes/Gains Exhaust
    if base_sieve["atomic"]["exhaust"] and not upg_sieve["atomic"]["exhaust"]:
        leap_notes.append("Removes Exhaust")
    elif not base_sieve["atomic"]["exhaust"] and upg_sieve["atomic"]["exhaust"]:
        leap_notes.append("Gains Exhaust")

    # 4. Removes/Gains Ethereal
    if base_sieve["atomic"]["ethereal"] and not upg_sieve["atomic"]["ethereal"]:
        leap_notes.append("Removes Ethereal")
    elif not base_sieve["atomic"]["ethereal"] and upg_sieve["atomic"]["ethereal"]:
        leap_notes.append("Gains Ethereal")

    # 5. Targeted instead of random selection (e.g. True Grit: "random card" -> "a card")
    if "random card" in b_desc and ("a card" in u_desc or "random card" not in u_desc):
        leap_notes.append("Targeted selection instead of random ('random card' -> 'a card')")

    # 6. Single to ALL (e.g. Armaments: "a card" -> "all cards")
    if "a card" in b_desc and "all cards" in u_desc:
        leap_notes.append("Scope expanded from single card to ALL cards")

    # 7. Single enemy to all enemies
    if not base_sieve["atomic"]["is_aoe"] and upg_sieve["atomic"]["is_aoe"]:
        leap_notes.append("Expands targeting to ALL enemies")

    # 8. Non-scalar atomic capability shifts (Evoke, new Orb species, X-times, Replay, Sly, Rule operators)
    if not base_sieve["atomic"]["evoke"] and upg_sieve["atomic"]["evoke"]:
        leap_notes.append("Gains Evoke")
    if upg_sieve["atomic"].get("evoke_all") and not base_sieve["atomic"].get("evoke_all"):
        leap_notes.append("Evokes ALL orbs instead of single orb")

    new_orbs = sorted(set(upg_sieve["atomic"]["channel"]) - set(base_sieve["atomic"]["channel"]))
    if new_orbs:
        leap_notes.append(f"Adds orb type(s): {', '.join(new_orbs)}")

    if base_sieve["atomic"]["x_times"] != upg_sieve["atomic"]["x_times"]:
        leap_notes.append("Alters X-times mechanic")

    # Detect X -> X+1 trigger upgrade (e.g. Multi-Cast: "Evoke your rightmost Orb X times." -> "X+1 times.")
    if re.search(r"\bx\s+times\b", b_desc) and re.search(r"\bx\s*\+\s*1\s+times\b", u_desc):
        if "evoke" in b_desc and "evoke_count" not in atomic_diffs:
            atomic_diffs["evoke_count"] = 1
        leap_notes.append("Expands X times to X+1 times")

    # Fallback numeric deltas inside conditional / passive clauses (e.g. Bone Shards Osty dmg/block, Countdown Doom)
    if not atomic_diffs:
        _fallback_num_pats = [
            ("osty_damage", re.compile(r"\b(?:osty|he)\s+deals?\s+(\d+)\s+damage\b", re.I)),
            ("damage", re.compile(r"\bdeals?\s+(\d+)\s+damage\b", re.I)),
            ("block", re.compile(r"\bgains?\s+(\d+)\s+block\b", re.I)),
            ("doom", re.compile(r"\bapply\s+(\d+)\s+doom\b", re.I)),
            ("poison", re.compile(r"\bapply\s+(\d+)\s+poison\b", re.I)),
            ("weak", re.compile(r"\bapply\s+(\d+)\s+weak\b", re.I)),
            ("vulnerable", re.compile(r"\bapply\s+(\d+)\s+vulnerable\b", re.I)),
            ("strength", re.compile(r"\bgains?\s+(\d+)\s+strength\b", re.I)),
            ("dexterity", re.compile(r"\bgains?\s+(\d+)\s+dexterity\b", re.I)),
            ("plating", re.compile(r"\bgains?\s+(\d+)\s+plating\b", re.I)),
            ("focus", re.compile(r"\bgains?\s+(\d+)\s+focus\b", re.I)),
            ("forge", re.compile(r"\bforge\s+(\d+)\b", re.I)),
            ("summon", re.compile(r"\bsummon\s+(\d+)\b", re.I)),
        ]
        for _fname, _fpat in _fallback_num_pats:
            if _fname == "damage" and "osty_damage" in atomic_diffs:
                continue
            bm = _fpat.search(b_desc)
            um = _fpat.search(u_desc)
            if bm and um:
                _fd = int(um.group(1)) - int(bm.group(1))
                if _fd != 0:
                    atomic_diffs[_fname] = _fd

    if upg_sieve["atomic"]["replay"] > base_sieve["atomic"]["replay"]:
        leap_notes.append(f"Gains Replay {upg_sieve['atomic']['replay']}")

    for bool_flag in ("sly", "eternal", "unplayable", "no_draw", "free_hand", "osty_dies"):
        if base_sieve["atomic"][bool_flag] != upg_sieve["atomic"][bool_flag]:
            leap_notes.append(f"Keyword/operator '{bool_flag}' changed")

    # 9. General Residual Skeleton Comparison (normalized digits \b\d+\b -> <N>)
    base_skel = _normalize_skeleton(base_sieve["residual_clauses"])
    upg_skel = _normalize_skeleton(upg_sieve["residual_clauses"])
    if base_skel != upg_skel:
        added_skel = sorted(set(upg_skel) - set(base_skel))
        removed_skel = sorted(set(base_skel) - set(upg_skel))
        if added_skel:
            leap_notes.append(f"Adds residual mechanic: {'; '.join(added_skel)}")
        if removed_skel:
            leap_notes.append(f"Removes residual mechanic: {'; '.join(removed_skel)}")
        if not added_skel and not removed_skel:
            leap_notes.append("Residual mechanic skeleton changed")

    has_semantic_leap = len(leap_notes) > 0
    leap_summary = "; ".join(leap_notes) if leap_notes else ""

    return {
        "cost_diff": cost_diff,
        "star_cost_diff": star_cost_diff,
        "atomic_diffs": atomic_diffs,
        "replay_mult": replay_mult,
        "has_semantic_leap": has_semantic_leap,
        "leap_summary": leap_summary,
    }

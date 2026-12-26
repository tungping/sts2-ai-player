"""
Ironclad Character Profile for STS2.
80 Base HP, Burning Blood (+6 HP sustain), Exhaust, Self-Harm, Strength + Cruelty.
"""

import re
from typing import Dict, Any
from .base_profile import CharacterProfile


class IroncladProfile(CharacterProfile):
    name: str = "IRONCLAD"
    max_hp: int = 80
    default_macro_params: Dict[str, Any] = {
        **CharacterProfile.default_macro_params,
        "rest_hp_threshold": 0.42,
        "act2_rest_hp_threshold": 0.54,
        "acceptable_chip_normal": 3,
        "acceptable_chip_dps_race": 5,
        "power_base_soft_cap": 2,
        "card_skip_thresholds": [58, 66, 74, 80],
    }

    def score_card_residual(self, card: Dict[str, Any], deck_arch: Dict[str, Any], player: Dict[str, Any]) -> float:
        cid = str(card.get("id") or "").upper().replace("CARD.", "").strip()
        desc = (card.get("description") or "").lower()
        bonus = 0.0

        # High base damage and gold execution cards synergy
        if cid in ["HAND_OF_GREED", "DRAMATIC_ENTRANCE"]:
            bonus += 14.0
        elif cid in ["PANACHE", "FISTICUFFS"]:
            bonus += 4.0

        # Permanent Strength / multi-attack / self-harm scaling (exclude "this turn" temp Strength)
        if "strength" in desc and "lose" not in desc and not re.search(r"strength\s+this\s+turn", desc):
            bonus += 6.0
        if "exhaust" in desc and deck_arch.get("synergies") and "IRONCLAD_EXHAUST" in deck_arch["synergies"]:
            bonus += 8.0

        return bonus

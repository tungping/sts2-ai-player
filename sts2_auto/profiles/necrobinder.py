"""
Necrobinder Character Profile for STS2.
66 Base HP, Osty shield & sacrifice ratios, Borrowed Time + Danse Macabre, Doom/Soul engine.
"""

import re
from typing import Dict, Any
from .base_profile import CharacterProfile


class NecrobinderProfile(CharacterProfile):
    name: str = "NECROBINDER"
    max_hp: int = 66
    default_macro_params: Dict[str, Any] = {
        **CharacterProfile.default_macro_params,
        "rest_hp_threshold": 0.54,
        "act2_rest_hp_threshold": 0.64,
        "acceptable_chip_normal": 1,
        "acceptable_chip_dps_race": 3,
        "power_base_soft_cap": 3,
        "card_skip_thresholds": [58, 66, 74, 80],
    }

    def score_card_residual(self, card: Dict[str, Any], deck_arch: Dict[str, Any], player: Dict[str, Any]) -> float:
        cid = str(card.get("id") or "").upper().replace("CARD.", "").strip()
        desc = (card.get("description") or "").lower()
        bonus = 0.0

        # High value colorless synergies for Necrobinder
        if cid in ["APOTHEOSIS", "MASTER_OF_STRATEGY"]:
            bonus += 12.0
        elif cid in ["DARK_SHACKLES", "PURITY"]:
            bonus += 10.0
        elif cid == "THE_BOMB":
            bonus += 6.0

        # Self-harm risk penalty based on player max hp (B.3); exclude Osty HP loss (e.g. NECRO_MASTERY)
        if re.search(r"(?<!osty )(?<!enemies )(?<!enemy )lose\s+\d+\s+hp", desc):
            cur_max = player.get("max_hp", self.max_hp) if player else self.max_hp
            if cur_max < 50:
                bonus -= 18.0
            else:
                bonus -= 8.0

        # Osty / Soul / Doom synergies
        if "osty" in desc or "soul" in desc:
            bonus += 8.0
        if "doom" in desc:
            bonus += 6.0

        return bonus

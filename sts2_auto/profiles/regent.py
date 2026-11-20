"""
Regent Character Profile for STS2.
75 Base HP, Star bank & gen/spend balance, Radiate burst, Forge + Sovereign Blade.
"""

import re
from typing import Dict, Any
from .base_profile import CharacterProfile


class RegentProfile(CharacterProfile):
    name: str = "REGENT"
    max_hp: int = 75
    default_macro_params: Dict[str, Any] = {
        **CharacterProfile.default_macro_params,
        "rest_hp_threshold": 0.48,
        "act2_rest_hp_threshold": 0.58,
        "acceptable_chip_normal": 2,
        "acceptable_chip_dps_race": 4,
        "power_base_soft_cap": 3,
        "card_skip_thresholds": [57, 65, 73, 79],
    }

    def score_card_residual(self, card: Dict[str, Any], deck_arch: Dict[str, Any], player: Dict[str, Any]) -> float:
        cid = str(card.get("id") or "").upper().replace("CARD.", "").strip()
        desc = (card.get("description") or "").lower()
        bonus = 0.0

        if cid in ["APOTHEOSIS", "MASTER_OF_STRATEGY"]:
            bonus += 12.0
        elif cid in ["FLASH_OF_STEEL", "FINESSE"]:
            bonus += 8.0
        elif cid in ["PANACHE", "THE_BOMB"]:
            bonus += 10.0

        # Star bank / Sovereign blade synergies
        if "[star" in desc or bool(re.search(r"\bstars?\b", desc)):
            bonus += 10.0
        if "forge" in desc or "sovereign blade" in desc:
            bonus += 8.0

        return bonus

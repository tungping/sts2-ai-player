"""
Defect Character Profile for STS2.
75 Base HP, Orb queues & Focus, high power soft cap (4), Claw/0-cost cycles.
"""

import re
from typing import Dict, Any
from .base_profile import CharacterProfile


class DefectProfile(CharacterProfile):
    name: str = "DEFECT"
    max_hp: int = 75
    default_macro_params: Dict[str, Any] = {
        **CharacterProfile.default_macro_params,
        "rest_hp_threshold": 0.50,
        "act2_rest_hp_threshold": 0.60,
        "acceptable_chip_normal": 2,
        "acceptable_chip_dps_race": 4,
        "power_base_soft_cap": 4,
        "card_skip_thresholds": [56, 64, 72, 78],
    }

    def score_card_residual(self, card: Dict[str, Any], deck_arch: Dict[str, Any], player: Dict[str, Any]) -> float:
        cid = str(card.get("id") or "").upper().replace("CARD.", "").strip()
        desc = (card.get("description") or "").lower()
        bonus = 0.0

        if cid in ["DISCOVERY", "SECRET_TECHNIQUE", "SECRET_WEAPON"]:
            bonus += 12.0
        elif cid in ["FLASH_OF_STEEL", "FINESSE"]:
            bonus += 10.0
        elif cid == "THE_BOMB":
            bonus += 8.0

        # Permanent Focus / orb channel synergy (exclude "Lose X Focus" and "Focus this turn")
        has_perm_focus = (
            bool(re.search(r"\bfocus\b", desc))
            and not bool(re.search(r"\blose\s+\d+\s+focus\b", desc))
            and not bool(re.search(r"focus\s+this\s+turn", desc))
        )
        if has_perm_focus or "channel" in desc:
            bonus += 8.0

        return bonus

"""
Silent Character Profile for STS2.
70 Base HP, Sly 0-cost discard chains, Shiv + Accuracy/Envenom, Poison + Accelerant/Outbreak.
"""

import re
from typing import Dict, Any
from .base_profile import CharacterProfile


class SilentProfile(CharacterProfile):
    name: str = "SILENT"
    max_hp: int = 70
    default_macro_params: Dict[str, Any] = {
        **CharacterProfile.default_macro_params,
        "rest_hp_threshold": 0.52,
        "act2_rest_hp_threshold": 0.62,
        "acceptable_chip_normal": 1,
        "acceptable_chip_dps_race": 3,
        "power_base_soft_cap": 3,
        "card_skip_thresholds": [55, 63, 70, 77],
    }

    def score_card_residual(self, card: Dict[str, Any], deck_arch: Dict[str, Any], player: Dict[str, Any]) -> float:
        cid = str(card.get("id") or "").upper().replace("CARD.", "").strip()
        desc = (card.get("description") or "").lower()
        bonus = 0.0

        # 0-cost cycle and multi-trigger colorless cards
        if cid in ["FLASH_OF_STEEL", "FINESSE"]:
            bonus += 16.0
        elif cid == "PANACHE":
            bonus += 18.0
        elif cid == "DARK_SHACKLES":
            bonus += 14.0
        elif cid == "PURITY":
            bonus += 8.0

        # Sly / Discard / Shiv synergy (exclude "from your Discard Pile" non-discard cards)
        if re.search(r"\bdiscard\s+(?:\d+|a|an|your|any|up\s+to)\b", desc):
            bonus += 8.0
        if "poison" in desc:
            bonus += 6.0

        return bonus

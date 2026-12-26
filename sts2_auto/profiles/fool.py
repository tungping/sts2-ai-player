"""
The Fool Character Profile for STS2.
Aim / Arrow / Impale / Melody (Wah / Cho / Ki) mechanics.
"""

from typing import Dict, Any
from .base_profile import CharacterProfile


class FoolProfile(CharacterProfile):
    name: str = "FOOL"
    max_hp: int = 77
    default_macro_params: Dict[str, Any] = {
        **CharacterProfile.default_macro_params,
        "rest_hp_threshold": 0.45,
        "act2_rest_hp_threshold": 0.56,
        "acceptable_chip_normal": 2,
        "acceptable_chip_dps_race": 4,
        "power_base_soft_cap": 3,
        "card_skip_thresholds": [58, 66, 74, 80],
    }

    def score_card_residual(self, card: Dict[str, Any], deck_arch: Dict[str, Any], player: Dict[str, Any]) -> float:
        cid = str(card.get("id") or "").upper().replace("CARD.", "").strip()
        desc = (card.get("description") or "").lower()
        bonus = 0.0

        if "impaled" in desc or "aim" in desc:
            bonus += 5.0
        elif "arrow" in desc and int((deck_arch or {}).get("fool_shots", 0)) <= 1:
            bonus += 5.0
        if any(k in cid for k in ("WAH_", "CHO_", "KI_")):
            bonus += 3.0

        return bonus

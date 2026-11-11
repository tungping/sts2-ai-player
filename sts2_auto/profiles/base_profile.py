"""
Base Character Profile interface for Slay the Spire 2.
Defines archetype evaluation hooks, default macro tuning parameters, and card/event residuals.
"""

from typing import Dict, Any, Optional


class CharacterProfile:
    name: str = "DEFAULT"
    max_hp: int = 75
    default_macro_params: Dict[str, Any] = {
        "rest_hp_threshold": 0.48,
        "act2_rest_hp_threshold": 0.58,
        "boss_rest_hp_threshold": 0.72,
        "forced_elite_rest_hp_threshold": 0.72,
        "elite_min_hp_pct": 0.72,
        "elite_min_deck_power": 3,
        "card_skip_thresholds": [56, 64, 72, 78],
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
    }

    def score_card_residual(self, card: Dict[str, Any], deck_arch: Dict[str, Any], player: Dict[str, Any]) -> float:
        """
        Calculates character-specific bonus or penalty for colorless cards or cross-archetype cards.
        """
        return 0.0

    def score_event_residual(self, event_id: str, title: str, desc: str, player: Dict[str, Any]) -> float:
        """
        Character-specific event option evaluation adjustments.
        """
        return 0.0

    def get_combat_priority_adjustments(self, card: Dict[str, Any], state: Dict[str, Any]) -> float:
        """
        Dynamic priority adjustment in combat.
        """
        return 0.0

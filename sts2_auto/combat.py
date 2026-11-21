"""
Façade for STS2 Combat Engine (SimState, Beam Search, Knapsack, and Combat Execution).
Re-exports combat engine functions and forwards `api_post` dynamically to preserve mock points.
"""

import sys
from .state import api_post
from .core import combat_engine as _ce
from .core.combat_engine import *  # noqa: F401, F403
from .core.combat_engine import (
    _init_turn_action_state,
    _evaluate_turn_sim_state,
    _decide_combat_potions,
    build_combat_advisor,
)


def play_card_safely(card, target_id=None, api_post_fn=None):
    return _ce.play_card_safely(card, target_id=target_id, api_post_fn=api_post_fn or api_post)


def handle_combat(state, api_post_fn=None, session_cache=None, yield_for_agent=False, allow_proactive_potions=True):
    return _ce.handle_combat(
        state,
        api_post_fn=api_post_fn or api_post,
        session_cache=session_cache,
        yield_for_agent=yield_for_agent,
        allow_proactive_potions=allow_proactive_potions,
    )


_EXCLUDED_TYPING = {
    "List", "Dict", "Any", "Optional", "Tuple", "Set", "Callable", "Union", "Iterable", "Sequence", "Mapping"
}

__all__ = sorted(
    (
        {
            k
            for k in dir(_ce)
            if not k.startswith("_")
            and k not in _EXCLUDED_TYPING
            and not isinstance(getattr(_ce, k), type(sys))
        }
        | {
            "play_card_safely",
            "handle_combat",
            "build_combat_advisor",
            "_init_turn_action_state",
            "_evaluate_turn_sim_state",
            "_decide_combat_potions",
        }
    )
    - _EXCLUDED_TYPING
)

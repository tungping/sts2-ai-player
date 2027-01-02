"""
Façade for STS2 Event and Reward Decision Engine.
Re-exports event functions and forwards `api_post` dynamically to preserve mock points.
"""

from .state import api_post
from .core import event_engine as _ee
from .core.event_engine import (
    evaluate_ancient_option,
    combat_card_select_score,
)


def handle_rewards(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    return _ee.handle_rewards(
        state,
        api_post_fn=api_post_fn or api_post,
        yield_for_agent=yield_for_agent,
        session_cache=session_cache,
    )


def _trigger_card_reward_alternative(card_reward, option_id, api_post_fn=None):
    return _ee._trigger_card_reward_alternative(card_reward, option_id, api_post_fn=api_post_fn or api_post)


def handle_card_reward(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    return _ee.handle_card_reward(
        state, api_post_fn=api_post_fn or api_post, yield_for_agent=yield_for_agent, session_cache=session_cache
    )


def handle_event(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    return _ee.handle_event(
        state, api_post_fn=api_post_fn or api_post, yield_for_agent=yield_for_agent, session_cache=session_cache
    )


def handle_bundle_select(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    return _ee.handle_bundle_select(
        state, api_post_fn=api_post_fn or api_post, yield_for_agent=yield_for_agent, session_cache=session_cache
    )


def handle_card_select(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    return _ee.handle_card_select(
        state, api_post_fn=api_post_fn or api_post, yield_for_agent=yield_for_agent, session_cache=session_cache
    )


def handle_hand_select(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    return _ee.handle_hand_select(
        state, api_post_fn=api_post_fn or api_post, yield_for_agent=yield_for_agent, session_cache=session_cache
    )


def handle_relic_select(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    return _ee.handle_relic_select(
        state, api_post_fn=api_post_fn or api_post, yield_for_agent=yield_for_agent, session_cache=session_cache
    )


def handle_crystal_sphere(state, api_post_fn=None):
    return _ee.handle_crystal_sphere(state, api_post_fn=api_post_fn or api_post)


__all__ = [
    "handle_rewards",
    "_trigger_card_reward_alternative",
    "handle_card_reward",
    "evaluate_ancient_option",
    "handle_event",
    "handle_bundle_select",
    "combat_card_select_score",
    "handle_card_select",
    "handle_hand_select",
    "handle_relic_select",
    "handle_crystal_sphere",
]

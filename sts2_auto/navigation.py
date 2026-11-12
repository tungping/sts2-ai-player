"""
Façade for STS2 Route and Shop Decision Engine.
Re-exports navigation functions and forwards `api_post` dynamically to preserve mock points.
"""

from .state import api_post, log, run_history, get_current_deck
from .core import route_shop_engine as _rs
from .core.route_shop_engine import evaluate_shop_relic
from .core.context_compiler import compile_route_outlook, compile_shop_manifest, compile_upgrade_candidates


def handle_map(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    return _rs.handle_map(state, api_post_fn=api_post_fn or api_post, yield_for_agent=yield_for_agent, session_cache=session_cache)


def handle_rest_site(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    return _rs.handle_rest_site(state, api_post_fn=api_post_fn or api_post, yield_for_agent=yield_for_agent, session_cache=session_cache)


def handle_shop(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    return _rs.handle_shop(state, api_post_fn=api_post_fn or api_post, yield_for_agent=yield_for_agent, session_cache=session_cache)


def handle_fake_merchant(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    return _rs.handle_fake_merchant(state, api_post_fn=api_post_fn or api_post, yield_for_agent=yield_for_agent, session_cache=session_cache)


__all__ = [
    "handle_map",
    "handle_rest_site",
    "handle_shop",
    "handle_fake_merchant",
    "evaluate_shop_relic",
    "compile_route_outlook",
    "compile_shop_manifest",
    "compile_upgrade_candidates",
]

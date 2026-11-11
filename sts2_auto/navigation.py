"""
Façade for STS2 Route and Shop Decision Engine.
Re-exports navigation functions and forwards `api_post` dynamically to preserve mock points.
"""

from .state import api_post, log, run_history, get_current_deck
from .core import route_shop_engine as _rs
from .core.route_shop_engine import evaluate_shop_relic


def handle_map(state):
    return _rs.handle_map(state, api_post_fn=api_post)


def handle_rest_site(state):
    return _rs.handle_rest_site(state, api_post_fn=api_post)


def handle_shop(state):
    return _rs.handle_shop(state, api_post_fn=api_post)


def handle_fake_merchant(state):
    return _rs.handle_fake_merchant(state, api_post_fn=api_post)


__all__ = [
    "handle_map",
    "handle_rest_site",
    "handle_shop",
    "handle_fake_merchant",
    "evaluate_shop_relic",
]

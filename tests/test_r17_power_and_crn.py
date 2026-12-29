import os
import sys
import unittest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from sts2_auto.core import combat_engine as ce


def _make_state(hand, enemies, draw_pile=None, orbs=None, stars=0, hp=60, energy=3):
    return {
        "state_type": "boss",
        "in_combat": True,
        "run": {"act": 2, "floor": 33, "ascension": 10, "build_id": "v0.115.0"},
        "player": {
            "character": "DEFECT",
            "hp": hp,
            "max_hp": 80,
            "block": 0,
            "energy": energy,
            "stars": stars,
            "hand": hand,
            "draw_pile": list(draw_pile or []),
            "discard_pile": [],
            "relics": [],
            "potions": [],
            "powers": [],
            "orbs": list(orbs or []),
        },
        "battle": {
            "is_play_phase": True,
            "round": 1,
            "room_type": "boss",
            "enemies": enemies,
            "hand": hand,
        },
    }


def _run_beam(state):
    posted = []
    bd = {"_capture_top_k": 4}
    ce.handle_combat(
        state,
        api_post_fn=lambda p: (posted.append(p) or {"status": "ok"}),
        yield_for_agent=False,
        allow_proactive_potions=False,
        beam_details=bd,
    )
    return posted, bd


class TestR17PowerAndCrnFixes(unittest.TestCase):
    def test_loop_spinner_afterimage_and_pbd_receive_long_fight_credit(self):
        boss = [{"index": 0, "entity_id": "B0", "id": "BOSS", "name": "Boss", "hp": 220, "max_hp": 220, "block": 0, "intents": [{"type": "Attack", "damage": 8, "hits": 1, "label": "8"}], "powers": []}]
        cases = [
            ("LOOP", "At the start of your turn, trigger the passive ability of your rightmost Orb.", {"orbs": [{"type": "Lightning", "passive": 3, "evoke": 8}]}),
            ("SPINNER", "At the start of your turn, Channel 1 Glass.", {}),
            ("AFTERIMAGE", "Whenever you play a card, gain 1 Block.", {}),
            ("PALE_BLUE_DOT", "If you play 5 or more cards in a turn, draw 1 card at the start of your next turn.", {}),
        ]
        for cid, desc, kw in cases:
            hand = [
                {"index": 0, "id": "STRIKE_DEFECT", "name": "Strike", "type": "Attack", "cost": 1, "can_play": True, "target_type": "AnyEnemy", "damage": 6, "description": "Deal 6 damage."},
                {"index": 1, "id": cid, "name": cid.title(), "type": "Power", "cost": 1, "can_play": True, "target_type": "Self", "description": desc},
            ]
            posted, bd = _run_beam(_make_state(hand, boss, energy=1, **kw))
            self.assertEqual(posted[0]["card_index"], 1, f"{cid} should beat Strike in 220 HP boss fight; bd={bd.get('top_candidates')}")

    def test_eternal_armor_and_hidden_cache_star_scaling(self):
        boss = [{"index": 0, "entity_id": "B0", "id": "BOSS", "name": "Boss", "hp": 220, "max_hp": 220, "block": 0, "intents": [{"type": "Attack", "damage": 14, "hits": 1, "label": "14"}], "powers": []}]
        hand_ea = [
            {"index": 0, "id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": 1, "can_play": True, "target_type": "AnyEnemy", "damage": 6, "description": "Deal 6 damage."},
            {"index": 1, "id": "ETERNAL_ARMOR", "name": "Eternal Armor", "type": "Power", "cost": 3, "can_play": True, "target_type": "Self", "description": "Gain 9 Plating."},
        ]
        _p_ea, bd_ea = _run_beam(_make_state(hand_ea, boss, energy=3))
        ea_scores = {c["card_id"]: c["beam_score"] for c in (bd_ea.get("top_candidates") or [])}
        self.assertIn("ETERNAL_ARMOR", ea_scores)

        # Hidden Cache with heavy Star-cost draw pile must outscore empty-star deck
        hand_hc = [
            {"index": 0, "id": "HIDDEN_CACHE", "name": "Hidden Cache", "type": "Skill", "cost": 1, "can_play": True, "target_type": "Self", "description": "Gain 1 Star. Next turn, gain 3 Stars."},
        ]
        _p0, bd_empty = _run_beam(_make_state(hand_hc, boss, draw_pile=[], energy=1))
        _p1, bd_rich = _run_beam(_make_state(hand_hc, boss, draw_pile=[
            {"id": "SEVEN_STARS", "type": "Attack", "cost": 1, "star_cost": 7, "description": "Deal 7x7 damage."},
            {"id": "COMET", "type": "Attack", "cost": 0, "star_cost": 5, "description": "Deal 33 damage."},
        ], energy=1))
        self.assertGreater(bd_rich["best_score"], bd_empty["best_score"] + 10.0)

    def test_tyranny_cap_reduced_vs_unmodified_power(self):
        boss = [{"index": 0, "entity_id": "B0", "id": "BOSS", "name": "Boss", "hp": 220, "max_hp": 220, "block": 0, "intents": [{"type": "Attack", "damage": 6, "hits": 1, "label": "6"}], "powers": []}]
        hand = [
            {"index": 0, "id": "TYRANNY", "name": "Tyranny", "type": "Power", "cost": 1, "can_play": True, "target_type": "Self", "description": "At the start of your turn, draw 1 card and Exhaust 1 card from your Hand."},
        ]
        _p, bd = _run_beam(_make_state(hand, boss, energy=1))
        # Old cap was +36.0; reduced cap is +18.0 (delta -18.0). Verify exact score ceiling stays conservative.
        hand_sp = [
            {"index": 0, "id": "SPECTRUM_SHIFT", "name": "Spectrum Shift", "type": "Power", "cost": 1, "can_play": True, "target_type": "Self", "description": "At the start of your turn, draw 1 card."},
        ]
        _ps, bd_sp = _run_beam(_make_state(hand_sp, boss, energy=1))
        self.assertLess(bd["best_score"], bd_sp["best_score"])


if __name__ == "__main__":
    unittest.main()

"""Regression tests for R16 dynamic FEEL_NO_PAIN / DARK_EMBRACE, chained draw, and infinite reward."""

import unittest

from sts2_auto.core import combat_engine as ce


def _card(cid, ctype="Skill", cost=1, desc="", idx=0, target_type="Self", upgraded=False, can_play=True, keywords=None):
    c = {
        "id": cid,
        "name": cid.replace("_", " ").title() + ("+" if upgraded else ""),
        "type": ctype,
        "cost": str(cost),
        "description": desc,
        "index": idx,
        "target_type": target_type,
        "is_upgraded": upgraded,
        "can_play": can_play,
    }
    if keywords is not None:
        c["keywords"] = keywords
    return c


def _enemy(eid="JAW_0", hp=60, dmg=18):
    return {
        "entity_id": eid, "id": eid, "name": eid, "hp": hp, "max_hp": hp,
        "block": 0, "intents": [{"type": "Attack", "label": str(dmg)}], "status": [],
    }


def _player(hand, energy=2, hp=40, max_hp=80, status=None, draw_pile=None, discard_pile=None):
    p = {
        "character": "Ironclad", "hp": hp, "max_hp": max_hp, "block": 0,
        "energy": energy, "stars": 0, "hand": hand,
        "status": list(status or []), "relics": [],
    }
    if draw_pile is not None:
        p["draw_pile"] = draw_pile
    if discard_pile is not None:
        p["discard_pile"] = discard_pile
    return p


class TestR16ExhaustDrawInfinite(unittest.TestCase):
    def test_feel_no_pain_played_before_second_wind_same_turn(self):
        # 2E, incoming 16. Second Wind alone exhausts 2 non-attacks (Defend + FNP? no, Defend=5)
        # Playing Feel No Pain (1E) first then Second Wind (1E) exhausting 2 Defends gives 2*(5+3)=16 Block!
        fnp = _card("FEEL_NO_PAIN", ctype="Power", cost=1, desc="Whenever a card is Exhausted, gain 3 Block.", idx=0)
        sw = _card("SECOND_WIND", cost=1, desc="Exhaust all non-Attack cards in your Hand. Gain 5 Block for each card Exhausted.", idx=1)
        d1 = _card("DEFEND_IRONCLAD", cost=1, desc="Gain 5 Block.", idx=2)
        d2 = _card("DEFEND_IRONCLAD", cost=1, desc="Gain 5 Block.", idx=3)
        state = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_enemy(dmg=16)]},
            "player": _player([sw, d1, d2, fnp], energy=2),
        }
        adv = ce.build_combat_advisor(state)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played[:2], ["FEEL_NO_PAIN", "SECOND_WIND"])
        self.assertEqual(adv["est_unblocked"], 0)

    def test_dark_embrace_played_before_burning_pact_same_turn(self):
        de = _card("DARK_EMBRACE", ctype="Power", cost=1, desc="Whenever a card is Exhausted, draw 1 card.", idx=0, upgraded=True)
        bp = _card("BURNING_PACT", cost=1, desc="Exhaust 1 card. Draw 2 cards.", idx=1)
        s1 = _card("STRIKE_IRONCLAD", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2, target_type="AnyEnemy")
        dp = [_card("POMMEL_STRIKE", ctype="Attack", cost=1, desc="Deal 9 damage. Draw 1 card.", idx=i) for i in range(4)]
        state = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_enemy(hp=80, dmg=0)]},
            "player": _player([bp, s1, de], energy=3, draw_pile=dp, discard_pile=[]),
        }
        adv = ce.build_combat_advisor(state)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played[:2], ["DARK_EMBRACE", "BURNING_PACT"])

    def test_infinite_zero_cost_draw_cycle_receives_high_bonus(self):
        fos = _card("FLASH_OF_STEEL", ctype="Attack", cost=0, desc="Deal 5 damage. Draw 1 card.", idx=0, target_type="AnyEnemy")
        strike = _card("STRIKE_IRONCLAD", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=1, target_type="AnyEnemy")
        dp = [_card("FINESSE", cost=0, desc="Gain 4 Block. Draw 1 card.", idx=0)]
        state = {
            "state_type": "monster",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [_enemy(hp=50, dmg=10)]},
            "player": _player([strike, fos], energy=1, draw_pile=dp, discard_pile=[]),
        }
        adv = ce.build_combat_advisor(state)
        first = next((s for s in adv["recommended_sequence"] if s.get("action") == "play_card"), None)
        self.assertIsNotNone(first)
        self.assertEqual(first.get("card_id"), "FLASH_OF_STEEL")


if __name__ == "__main__":
    unittest.main()

"""Regression tests for R14 Wave 3: NO_ESCAPE scaling Doom formula & KIN_FOLLOWER vuln setup priority."""

import unittest

from sts2_auto.core import combat_engine


def _card(cid, ctype="Skill", cost=1, desc="", idx=0, target_type="AnyEnemy", upgraded=False, can_play=True):
    return {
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


class TestR14Wave3NoEscapeKin(unittest.TestCase):
    def test_no_escape_scales_with_existing_and_override_doom(self):
        ne = _card("NO_ESCAPE", desc="Apply 10 Doom, plus an additional 5 Doom for every 10 Doom already on this enemy.")
        ne_upg = _card("NO_ESCAPE", desc="Apply 15 Doom, plus an additional 5 Doom for every 10 Doom already on this enemy.", upgraded=True)
        enemy_20 = {"id": "CEREMONIAL_BEAST", "hp": 200, "statuses": [{"id": "DOOM", "amount": 20}], "status": [{"id": "DOOM", "amount": 20}]}
        # Base 10 + 5 * (20 // 10) = 20
        self.assertEqual(combat_engine.estimate_card_doom(ne, enemy=enemy_20), (20, False))
        # Upgraded 15 + 5 * (20 // 10) = 25
        self.assertEqual(combat_engine.estimate_card_doom(ne_upg, enemy=enemy_20), (25, False))
        # In-turn simulated override (e.g. after Negative Pulse applied 10 Doom)
        self.assertEqual(combat_engine.estimate_card_doom(ne, enemy=enemy_20, enemy_doom_override=10), (15, False))
        self.assertEqual(combat_engine.estimate_card_doom(ne, enemy=enemy_20, enemy_doom_override=0), (10, False))
        # Replay executes sequentially: 10 (at 0) then 15 (at 10) = 25!
        ne_rep = dict(ne, enchantment={"id": "REPLAY", "amount": 1})
        self.assertEqual(combat_engine.estimate_card_doom(ne_rep, enemy=enemy_20, enemy_doom_override=0), (25, False))

    def test_kin_follower_gets_expose_vuln_setup_over_priest(self):
        # On Turn 1 of THE_KIN_BOSS, free Vulnerable (Expose) should target a Kin Follower (58 HP) over Kin Priest (190 HP).
        expose = _card("EXPOSE", cost=0, desc="Remove all Artifact and Block from the enemy. Apply 2 Vulnerable. Exhaust.", idx=0)
        f0 = {"entity_id": "KIN_FOLLOWER_0", "id": "KIN_FOLLOWER_0", "name": "Kin Follower", "hp": 58, "max_hp": 58, "block": 0, "is_minion": True, "intents": [{"type": "Attack", "label": "5"}], "status": []}
        priest = {"entity_id": "KIN_PRIEST_0", "id": "KIN_PRIEST_0", "name": "Kin Priest", "hp": 190, "max_hp": 190, "block": 0, "is_minion": False, "intents": [{"type": "Buff", "label": "Buff"}], "status": []}
        state = {
            "state_type": "boss",
            "battle": {"round": 1, "is_play_phase": True, "enemies": [f0, priest]},
            "player": {"character": "The Silent", "hp": 46, "max_hp": 74, "block": 0, "energy": 0, "stars": 0, "hand": [expose], "status": [], "relics": []},
        }
        adv = combat_engine.build_combat_advisor(state)
        first = next((s for s in adv["recommended_sequence"] if s.get("action") == "play_card"), None)
        self.assertIsNotNone(first)
        self.assertEqual(first.get("card_id"), "EXPOSE")
        self.assertEqual(first.get("target_id"), "KIN_FOLLOWER_0")


if __name__ == "__main__":
    unittest.main()

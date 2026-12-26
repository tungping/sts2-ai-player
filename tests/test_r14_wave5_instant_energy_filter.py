"""Regression tests for R14 Wave 5: _is_unconditional_instant_energy_card must require actual energy gain."""

import unittest

from sts2_auto.core import combat_engine


def _card(cid, ctype="Skill", cost=1, desc="", idx=0, can_play=True, keywords=None):
    c = {
        "id": cid,
        "name": cid.replace("_", " ").title(),
        "type": ctype,
        "cost": str(cost),
        "description": desc,
        "index": idx,
        "target_type": "Self",
        "is_upgraded": False,
        "can_play": can_play,
    }
    if keywords is not None:
        c["keywords"] = keywords
    return c


class TestR14Wave5InstantEnergyFilter(unittest.TestCase):
    def test_non_energy_cards_do_not_match_instant_energy(self):
        self.assertFalse(combat_engine._is_unconditional_instant_energy_card(
            _card("STRIKE_SILENT", "Attack", 1, "Deal 6 damage."), "deal 6 damage."
        ))
        self.assertFalse(combat_engine._is_unconditional_instant_energy_card(
            _card("SURVIVOR", "Skill", 1, "Gain 8 Block. Discard 1 card."), "gain 8 block. discard 1 card."
        ))
        self.assertTrue(combat_engine._is_unconditional_instant_energy_card(
            _card("ADRENALINE", "Skill", 0, "Gain [silent_energy_icon.png]. Draw 2 cards. Exhaust."),
            "gain [silent_energy_icon.png]. draw 2 cards. exhaust."
        ))
        self.assertTrue(combat_engine._is_unconditional_instant_energy_card(
            _card("BORROWED_TIME", "Skill", 1, "Gain 4 Energy. Cards cost an additional 1 Energy this turn."),
            "gain 4 energy. cards cost an additional 1 energy this turn."
        ))
        self.assertTrue(combat_engine._is_unconditional_instant_energy_card(
            _card("ALIGNMENT", "Skill", 0, "Gain [regent_energy_icon.png][regent_energy_icon.png]."),
            "gain [regent_energy_icon.png][regent_energy_icon.png]."
        ))

    def test_sly_discard_only_indices_now_activates_without_energy_gen(self):
        survivor = _card("SURVIVOR", cost=1, desc="Gain 8 Block. Discard 1 card.", idx=0)
        untouchable = _card(
            "UNTOUCHABLE",
            cost=2,
            desc="Sly. Gain 6 Block.",
            idx=1,
            can_play=False,
            keywords=[{"name": "Sly", "description": "If discarded, play it for free."}],
        )
        big_atk = _card("PREDATOR", ctype="Attack", cost=2, desc="Deal 15 damage. Draw 2 cards next turn.", idx=2, can_play=False)
        enemy = {"entity_id": "J0", "id": "J0", "name": "J", "hp": 60, "max_hp": 60, "block": 0, "intents": [{"type": "Attack", "label": "14"}], "status": []}
        player = {"character": "The Silent", "hp": 40, "max_hp": 70, "block": 0, "energy": 1, "stars": 0, "hand": [survivor, untouchable, big_atk], "status": [], "relics": []}
        ctx = combat_engine._init_turn_action_state(player["hand"], 1, 0, player, [enemy], {"J0": 14}, lambda x: 1.0, lambda x: False, 0, 0)
        # Predator (2E unaffordable, non-Sly) is NOT dumped into playable_cards, while Untouchable (Sly) IS tracked as discard-only!
        self.assertEqual([c["id"] for c in ctx["playable_cards"]], ["SURVIVOR", "UNTOUCHABLE"])
        self.assertEqual(ctx["sly_discard_only_indices"], frozenset({1}))
        self.assertEqual(ctx["init_unplayable_all"], 1)


if __name__ == "__main__":
    unittest.main()

"""Regression tests for R14 Wave 2: Conqueror/Forge Sovereign Blade beam sim & BEGONE target checks."""

import unittest

from sts2_auto.core import combat_engine
import scripts.headless_sampler as hs


def _card(cid, ctype="Skill", cost=1, desc="", idx=0, target_type="Self", upgraded=False, can_play=True):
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


def _enemy(eid="JAW_WORM_0", hp=60, dmg=0, statuses=None):
    intents = [{"type": "Attack", "label": str(dmg)}] if dmg > 0 else [{"type": "Buff", "label": "Buff"}]
    return {
        "entity_id": eid,
        "id": eid,
        "name": eid,
        "hp": hp,
        "max_hp": hp,
        "block": 0,
        "intents": intents,
        "status": list(statuses or []),
    }


def _player(hand, energy=3, hp=50, max_hp=75):
    return {
        "character": "The Regent",
        "hp": hp,
        "max_hp": max_hp,
        "block": 0,
        "energy": energy,
        "stars": 0,
        "hand": hand,
        "status": [],
        "relics": [],
    }


class TestR14Wave2RegentConquerorBegone(unittest.TestCase):
    def test_conqueror_requires_sovereign_blade_or_summon_forth_in_engine_skill(self):
        conq = _card("CONQUEROR", cost=1, desc="Forge 3. Sovereign Blade deals double damage to the enemy this turn.", target_type="AnyEnemy")
        strike = _card("STRIKE_REGENT", ctype="Attack", cost=1, desc="Deal 6 damage.", target_type="AnyEnemy", idx=1)
        sb = _card("SOVEREIGN_BLADE", ctype="Attack", cost=2, desc="Retain. Deal 10 damage.", target_type="AnyEnemy", idx=2)
        self.assertFalse(combat_engine.is_scaling_or_engine_skill(conq, hand=[conq, strike], energy=3))
        self.assertTrue(combat_engine.is_scaling_or_engine_skill(conq, hand=[conq, sb], energy=3))
        self.assertFalse(combat_engine.is_scaling_or_engine_skill(conq, hand=[conq, sb], energy=2))

    def test_beam_search_plays_conqueror_before_sovereign_blade_for_double_dmg_lethal(self):
        # Sovereign Blade deals 10; Conqueror adds Forge 3 -> 13 * 2 = 26 dmg -> lethal on 25 HP enemy!
        # Strike (6) + Sovereign Blade (10) = 16 dmg -> NOT lethal!
        sb = _card("SOVEREIGN_BLADE", ctype="Attack", cost=2, desc="Retain. Deal 10 damage.", idx=0, target_type="AnyEnemy")
        conq = _card("CONQUEROR", ctype="Skill", cost=1, desc="Forge 3. Sovereign Blade deals double damage to the enemy this turn.", idx=1, target_type="AnyEnemy")
        strike = _card("STRIKE_REGENT", ctype="Attack", cost=1, desc="Deal 6 damage.", idx=2, target_type="AnyEnemy")
        state = {
            "state_type": "monster",
            "battle": {"round": 2, "is_play_phase": True, "enemies": [_enemy(hp=25, dmg=15)]},
            "player": _player([sb, conq, strike], energy=3),
        }
        adv = combat_engine.build_combat_advisor(state)
        played = [s.get("card_id") for s in adv["recommended_sequence"] if s.get("action") == "play_card"]
        self.assertEqual(played[:2], ["CONQUEROR", "SOVEREIGN_BLADE"])
        self.assertTrue(adv.get("has_guaranteed_lethal"))

    def test_begone_recognizes_unplayable_status_and_sampler_protects_sly(self):
        begone = _card("BEGONE", cost=1, desc="Choose a card in your Hand to Transform into Minion Strike.", idx=0)
        wound = _card("WOUND", ctype="Status", cost=0, desc="Unplayable.", idx=1, can_play=False)
        high_card = _card("ADRENALINE", cost=0, desc="Gain 1 Energy. Draw 2 cards. Exhaust.", idx=2, can_play=True)
        sb = _card("SOVEREIGN_BLADE", ctype="Attack", cost=2, desc="Retain. Deal 25 damage.", idx=3, can_play=True)
        # Previously filtered out Wound via can_play=True, falsely skipping BEGONE.
        self.assertFalse(combat_engine._should_skip_begone([begone, wound, high_card]))
        # Hand with only high-value cards or Sovereign Blade skips BEGONE.
        self.assertTrue(combat_engine._should_skip_begone([begone, high_card, sb]))

        # Sampler transform handler picks Wound over Sly Reflex and Sovereign Blade!
        class _StubHydrator:
            def hydrate_card(self, raw, in_combat=False):
                return dict(raw)

        reflex = {"id": "REFLEX", "type": "Skill", "description": "Sly. Draw 2 cards.", "index": 0, "keywords": [{"name": "Sly"}]}
        w_opt = {"id": "WOUND", "type": "Status", "description": "Unplayable.", "index": 1}
        sb_opt = {"id": "SOVEREIGN_BLADE", "type": "Attack", "description": "Retain. Deal 25 damage.", "index": 2}
        act, idxs = hs.choose_card_select_indices(
            {"in_combat": True, "cards": [reflex, w_opt, sb_opt], "min_select": 1, "max_select": 1, "trigger_card": "BEGONE"},
            _StubHydrator(),
            "Regent",
            "BEGONE",
            ["REFLEX", "WOUND", "SOVEREIGN_BLADE"],
        )
        self.assertEqual(act, "select_cards")
        self.assertEqual(idxs, [1])
        # Never transform Sovereign Blade ahead of Strike!
        strike_opt = {"id": "STRIKE_REGENT", "type": "Attack", "description": "Deal 6 damage.", "index": 0}
        act2, idxs2 = hs.choose_card_select_indices(
            {"in_combat": True, "cards": [strike_opt, sb_opt], "min_select": 1, "max_select": 1, "trigger_card": "BEGONE"},
            _StubHydrator(),
            "Regent",
            "BEGONE",
            ["STRIKE_REGENT", "SOVEREIGN_BLADE"],
        )
        self.assertEqual(act2, "select_cards")
        self.assertEqual(idxs2, [0])


if __name__ == "__main__":
    unittest.main()

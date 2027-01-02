"""Regression tests for STS2 v0.115.0 in-combat CardSelect v2 & Respawn lethal-lock guard."""

import os
import unittest
from unittest.mock import patch

from scripts import headless_sampler as hs
from sts2_auto.core import combat_engine as ce
from sts2_auto.core import event_engine as ee


class _FakeHydrator:
    def hydrate_card(self, raw_card, in_combat=True):
        c = dict(raw_card)
        c["id"] = hs.norm_id(c.get("id"))
        c.setdefault("name", c["id"].title())
        c.setdefault("type", "Skill")
        c.setdefault("cost", 1)
        c.setdefault("description", "")
        c.setdefault("keywords", [])
        return c

    def hydrate_relic(self, raw_relic):
        return dict(raw_relic) if isinstance(raw_relic, dict) else {"id": str(raw_relic)}

    def hydrate_potion(self, raw_potion):
        return dict(raw_potion) if isinstance(raw_potion, dict) else {"id": str(raw_potion)}


def _raw_card(idx, cid, ctype="Skill", cost=1, desc="", upgraded=False, keywords=None, star_cost=0):
    out = {
        "index": idx,
        "id": cid,
        "name": cid.title() + ("+" if upgraded else ""),
        "type": ctype,
        "cost": cost,
        "description": desc,
        "upgraded": upgraded,
        "is_upgraded": upgraded,
        "keywords": keywords or [],
    }
    if star_cost:
        out["star_cost"] = star_cost
    return out


def _adapted_combat(energy=3, block=0, hp=60, hand=None, enemies=None, statuses=None, stars=0):
    return {
        "player": {
            "energy": energy,
            "max_energy": 3,
            "stars": stars,
            "block": block,
            "hp": hp,
            "max_hp": 75,
            "hand": list(hand or []),
            "status": list(statuses or []),
            "powers": list(statuses or []),
            "relics": [],
            "orbs": [],
        },
        "battle": {
            "round": 2,
            "enemies": list(enemies or [
                {
                    "entity_id": "TEST_SUBJECT_0",
                    "id": "TEST_SUBJECT",
                    "name": "Test Subject",
                    "hp": 120,
                    "max_hp": 200,
                    "block": 0,
                    "threat": 24,
                    "intents": [{"type": "Attack", "label": "24"}],
                    "status": [],
                }
            ]),
        },
    }


def _select_resp(cards, min_select=1, max_select=1, block=0, hp=60, relics=None):
    return {
        "decision": "card_select",
        "in_combat": True,
        "room_class": "CombatRoom",
        "min_select": min_select,
        "max_select": max_select,
        "cards": cards,
        "player": {
            "hp": hp,
            "max_hp": 75,
            "block": block,
            "deck": [],
            "relics": list(relics or []),
        },
    }


class TestRespawnLethalLockGuard(unittest.TestCase):
    def test_01_test_subject_phase1_defers_knapsack_even_in_mode_0(self):
        p1_boss = {
            "entity_id": "TEST_SUBJECT_0",
            "id": "TEST_SUBJECT",
            "name": "Test Subject",
            "hp": 14,
            "max_hp": 100,
            "block": 0,
            "status": [{"id": "ADAPTABLE_POWER", "amount": 1}],
        }
        hand = [_raw_card(0, "STRIKE_IRONCLAD", ctype="Attack", cost=1, desc="Deal 15 damage.")]
        with patch.dict(os.environ, {"STS2_DEFER_PARTIAL_KNAPSACK": "0", "STS2_PREEMPT_RESPAWN_GUARD": "1"}):
            self.assertTrue(
                ce._should_defer_partial_knapsack_to_beam(
                    target_enemy=p1_boss,
                    lethal_card=hand[0],
                    hand=hand,
                    energy=3,
                    effective_block=0,
                    hand_status_dmg=0,
                    alive_enemies=[p1_boss],
                    enemy_threats={"TEST_SUBJECT_0": 30},
                    is_minion_fn=lambda e: False,
                )
            )

    def test_02_test_subject_phase3_still_allows_combat_ending_lethal(self):
        p3_boss = {
            "entity_id": "TEST_SUBJECT_0",
            "id": "TEST_SUBJECT",
            "name": "Test Subject",
            "hp": 14,
            "max_hp": 300,
            "block": 0,
            "status": [{"id": "NEMESIS_POWER", "amount": 1}],
        }
        hand = [_raw_card(0, "STRIKE_IRONCLAD", ctype="Attack", cost=1, desc="Deal 15 damage.")]
        with patch.dict(os.environ, {"STS2_DEFER_PARTIAL_KNAPSACK": "2", "STS2_PREEMPT_RESPAWN_GUARD": "1"}):
            self.assertFalse(
                ce._should_defer_partial_knapsack_to_beam(
                    target_enemy=p3_boss,
                    lethal_card=hand[0],
                    hand=hand,
                    energy=3,
                    effective_block=0,
                    hand_status_dmg=0,
                    alive_enemies=[p3_boss],
                    enemy_threats={"TEST_SUBJECT_0": 30},
                    is_minion_fn=lambda e: False,
                )
            )

    def test_03_decimillipede_reattach_defers_knapsack(self):
        seg = {
            "entity_id": "DECIMILLIPEDE_0",
            "id": "DECIMILLIPEDE",
            "name": "Decimillipede",
            "hp": 12,
            "max_hp": 60,
            "block": 0,
            "status": [{"id": "REATTACH_POWER", "amount": 1}],
        }
        hand = [_raw_card(0, "STRIKE_SILENT", ctype="Attack", cost=1, desc="Deal 15 damage.")]
        with patch.dict(os.environ, {"STS2_DEFER_PARTIAL_KNAPSACK": "0", "STS2_PREEMPT_RESPAWN_GUARD": "1"}):
            self.assertTrue(
                ce._should_defer_partial_knapsack_to_beam(
                    target_enemy=seg,
                    lethal_card=hand[0],
                    hand=hand,
                    energy=3,
                    effective_block=0,
                    hand_status_dmg=0,
                    alive_enemies=[seg],
                    enemy_threats={"DECIMILLIPEDE_0": 18},
                    is_minion_fn=lambda e: False,
                )
            )


class TestHeadlessCardSelectV2(unittest.TestCase):
    def setUp(self):
        self.hyd = _FakeHydrator()

    def test_04_abundance_passes_free_play_at_zero_remaining_energy(self):
        # Played Abundance (1E) from 1E -> 0E left. Echo Form+ (3E) is FREE this turn!
        played_hand = [dict(_raw_card(0, "ABUNDANCE", cost=1, desc="Choose 1 of 3 Upgraded Powers."), can_play=True)]
        adapted = _adapted_combat(energy=1, hand=played_hand)
        opts = [
            _raw_card(0, "INFINITE_BLADES", ctype="Power", cost=1, desc="At the start of your turn, add a Shiv into your Hand.", upgraded=True),
            _raw_card(1, "ECHO_FORM", ctype="Power", cost=3, desc="Ethereal. The first card you play each turn is played twice.", upgraded=True),
            _raw_card(2, "TOOLS_OF_THE_TRADE", ctype="Power", cost=1, desc="At the start of your turn, draw 1 card and discard 1 card.", upgraded=True),
        ]
        # Force 0E remaining so old free_play=False would penalize all 3 (or 3E Echo Form)
        with patch.dict(os.environ, {"STS2_CARD_SELECT_V2": "1"}):
            act, idxs = hs.choose_card_select_indices(
                _select_resp(opts),
                self.hyd,
                character="Defect",
                last_played_card_id="ABUNDANCE",
                last_hand_ids=["ABUNDANCE"],
                last_combat_adapted_state=adapted,
            )
        self.assertEqual(act, "select_cards")
        self.assertEqual(idxs, [1], "Abundance must treat chosen Upgraded Power as free_play=True and pick Echo Form+")

    def test_05_armaments_upgrades_best_card_not_worst_strike(self):
        hand = [
            dict(_raw_card(0, "ARMAMENTS", cost=1, desc="Gain 5 Block. Upgrade a card in your Hand."), can_play=True),
            dict(_raw_card(1, "STRIKE_IRONCLAD", ctype="Attack", cost=1, desc="Deal 6 damage."), can_play=True),
            dict(_raw_card(2, "BASH", ctype="Attack", cost=2, desc="Deal 8 damage. Apply 2 Vulnerable."), can_play=True),
            dict(_raw_card(3, "BURN", ctype="Status", cost=-2, desc="Unplayable. At the end of your turn, take 2 damage."), can_play=False),
        ]
        adapted = _adapted_combat(energy=3, hand=hand)
        opts = [
            _raw_card(0, "STRIKE_IRONCLAD", ctype="Attack", cost=1, desc="Deal 6 damage."),
            _raw_card(1, "BASH", ctype="Attack", cost=2, desc="Deal 8 damage. Apply 2 Vulnerable."),
            _raw_card(2, "BURN", ctype="Status", cost=-2, desc="Unplayable. At the end of your turn, take 2 damage."),
        ]
        with patch.dict(os.environ, {"STS2_CARD_SELECT_V2": "1"}):
            act, idxs = hs.choose_card_select_indices(
                _select_resp(opts),
                self.hyd,
                character="Ironclad",
                last_played_card_id="ARMAMENTS",
                last_hand_ids=["ARMAMENTS", "STRIKE_IRONCLAD", "BASH", "BURN"],
                last_combat_adapted_state=adapted,
            )
        self.assertEqual(act, "select_cards")
        self.assertEqual(idxs, [1], "Armaments must NOT fall into _discard_prio and upgrade Burn/Strike")

    def test_06_decisions_decisions_and_nightmare_pick_best_card(self):
        hand = [
            dict(_raw_card(0, "NIGHTMARE", cost=3, desc="Choose a card. Next turn, add 3 copies."), can_play=True),
            dict(_raw_card(1, "STRIKE_SILENT", ctype="Attack", cost=1, desc="Deal 6 damage."), can_play=True),
            dict(_raw_card(2, "FOOTWORK", ctype="Power", cost=1, desc="Gain 2 Dexterity."), can_play=True),
            dict(_raw_card(3, "DEFEND_SILENT", ctype="Skill", cost=1, desc="Gain 5 Block."), can_play=True),
        ]
        adapted = _adapted_combat(energy=3, hand=hand)
        opts = [
            _raw_card(0, "STRIKE_SILENT", ctype="Attack", cost=1, desc="Deal 6 damage."),
            _raw_card(1, "FOOTWORK", ctype="Power", cost=1, desc="Gain 2 Dexterity."),
            _raw_card(2, "DEFEND_SILENT", ctype="Skill", cost=1, desc="Gain 5 Block."),
        ]
        with patch.dict(os.environ, {"STS2_CARD_SELECT_V2": "1"}):
            act, idxs = hs.choose_card_select_indices(
                _select_resp(opts),
                self.hyd,
                character="Silent",
                last_played_card_id="NIGHTMARE",
                last_hand_ids=["NIGHTMARE", "STRIKE_SILENT", "FOOTWORK", "DEFEND_SILENT"],
                last_combat_adapted_state=adapted,
            )
        self.assertEqual(act, "select_cards")
        self.assertEqual(idxs, [1], "Nightmare must copy Footwork, not Strike")

    def test_07_hologram_uses_post_play_energy_instead_of_to_draw_pile(self):
        # 2E before playing Hologram (1E) -> 1E remaining! Must pick affordable Ball Lightning (1E) over unaffordable Meteor Strike (5E).
        hand = [dict(_raw_card(0, "HOLOGRAM", cost=1, desc="Gain 3 Block. Put a card from your Discard Pile into your Hand."), can_play=True)]
        adapted = _adapted_combat(energy=2, hand=hand)
        opts = [
            _raw_card(0, "METEOR_STRIKE", ctype="Attack", cost=5, desc="Deal 24 damage. Channel 3 Plasma."),
            _raw_card(1, "BALL_LIGHTNING", ctype="Attack", cost=1, desc="Deal 7 damage. Channel 1 Lightning."),
        ]
        with patch.dict(os.environ, {"STS2_CARD_SELECT_V2": "1"}):
            act, idxs = hs.choose_card_select_indices(
                _select_resp(opts, block=3),
                self.hyd,
                character="Defect",
                last_played_card_id="HOLOGRAM",
                last_hand_ids=["HOLOGRAM"],
                last_combat_adapted_state=adapted,
            )
        self.assertEqual(act, "select_cards")
        self.assertEqual(idxs, [1], "Hologram brings card to Hand (1E left), so affordable Ball Lightning must beat 5E Meteor Strike")

    def test_08_cosmic_indifference_puts_best_card_on_top_for_next_turn(self):
        # 1E before Cosmic Indifference (1E) -> 0E left this turn, but card goes to top of Draw Pile for NEXT turn!
        hand = [dict(_raw_card(0, "COSMIC_INDIFFERENCE", cost=1, desc="Gain 6 Block. Put a card from your Discard Pile on top of your Draw Pile."), can_play=True)]
        adapted = _adapted_combat(energy=1, hand=hand)
        opts = [
            _raw_card(0, "DEFLECT", ctype="Skill", cost=0, desc="Gain 4 Block."),
            _raw_card(1, "STRIKE_REGENT", ctype="Attack", cost=1, desc="Deal 6 damage."),
            _raw_card(2, "SOVEREIGN_BLADE", ctype="Attack", cost=2, desc="Retain. Deal 25 damage."),
        ]
        with patch.dict(os.environ, {"STS2_CARD_SELECT_V2": "1"}):
            act, idxs = hs.choose_card_select_indices(
                _select_resp(opts, block=6),
                self.hyd,
                character="Regent",
                last_played_card_id="COSMIC_INDIFFERENCE",
                last_hand_ids=["COSMIC_INDIFFERENCE"],
                last_combat_adapted_state=adapted,
            )
        self.assertEqual(act, "select_cards")
        self.assertEqual(idxs, [2], "Cosmic Indifference puts card on top of Draw Pile for next turn, so 2E Sovereign Blade must beat 0E Deflect")

    def test_09_charge_transforms_worst_draw_pile_cards(self):
        hand = [dict(_raw_card(0, "CHARGE", cost=1, desc="Choose 2 cards in your Draw Pile to Transform into Minion Dive Bombs."), can_play=True)]
        adapted = _adapted_combat(energy=2, hand=hand)
        opts = [
            _raw_card(0, "SOVEREIGN_BLADE", ctype="Attack", cost=2, desc="Retain. Deal 20 damage."),
            _raw_card(1, "STRIKE_REGENT", ctype="Attack", cost=1, desc="Deal 6 damage."),
            _raw_card(2, "DEFEND_REGENT", ctype="Skill", cost=1, desc="Gain 5 Block."),
            _raw_card(3, "GAMMA_BLAST", ctype="Attack", cost=0, star_cost=3, desc="Deal 13 damage. Apply 2 Weak. Apply 2 Vulnerable."),
        ]
        with patch.dict(os.environ, {"STS2_CARD_SELECT_V2": "1"}):
            act, idxs = hs.choose_card_select_indices(
                _select_resp(opts, min_select=2, max_select=2),
                self.hyd,
                character="Regent",
                last_played_card_id="CHARGE",
                last_hand_ids=["CHARGE"],
                last_combat_adapted_state=adapted,
            )
        self.assertEqual(act, "select_cards")
        self.assertEqual(set(idxs), {1, 2}, "Charge must transform Strike+Defend, NOT Sovereign Blade / Gamma Blast")

    def test_10_survivor_discards_unplayable_2e_card_to_keep_playable_0e_deflect(self):
        # 1E before Survivor (1E) -> 0E left, no Retain, facing 24 incoming dmg!
        # Must discard unplayable Dash (2E) and keep playable Deflect (0E, 4 Block)!
        hand = [
            dict(_raw_card(0, "SURVIVOR", cost=1, desc="Gain 8 Block. Discard 1 card."), can_play=True),
            dict(_raw_card(1, "DEFLECT", cost=0, desc="Gain 4 Block."), can_play=True),
            dict(_raw_card(2, "DASH", ctype="Attack", cost=2, desc="Gain 10 Block. Deal 10 damage."), can_play=False),
        ]
        adapted = _adapted_combat(energy=1, hand=hand)
        opts = [
            _raw_card(0, "DEFLECT", cost=0, desc="Gain 4 Block."),
            _raw_card(1, "DASH", ctype="Attack", cost=2, desc="Gain 10 Block. Deal 10 damage."),
        ]
        with patch.dict(os.environ, {"STS2_CARD_SELECT_V2": "1"}):
            act, idxs = hs.choose_card_select_indices(
                _select_resp(opts, block=8),
                self.hyd,
                character="Silent",
                last_played_card_id="SURVIVOR",
                last_hand_ids=["SURVIVOR", "DEFLECT", "DASH"],
                last_combat_adapted_state=adapted,
            )
        self.assertEqual(act, "select_cards")
        self.assertEqual(idxs, [1], "At 0 remaining energy (no Retain), Survivor must discard unplayable Dash (2E) over playable Deflect (0E)")

        # With WELL_LAID_PLANS active (Retain Hand), keep Dash (2E) for next turn instead of treating it as free discard!
        adapted_wlp = _adapted_combat(energy=1, hand=hand, statuses=[{"id": "WELL_LAID_PLANS", "amount": 1}])
        with patch.dict(os.environ, {"STS2_CARD_SELECT_V2": "1"}):
            act_w, idxs_w = hs.choose_card_select_indices(
                _select_resp(opts, block=8),
                self.hyd,
                character="Silent",
                last_played_card_id="SURVIVOR",
                last_hand_ids=["SURVIVOR", "DEFLECT", "DASH"],
                last_combat_adapted_state=adapted_wlp,
            )
        self.assertEqual(act_w, "select_cards")
        self.assertEqual(idxs_w, [0], "With Well-Laid Plans active, Dash is retained for next turn so Deflect should be discarded")

    def test_11_live_handle_hand_select_discards_unaffordable_non_retain_card(self):
        posted = []
        state = {
            "screen_type": "hand_select",
            "player": {
                "character": "Silent",
                "energy": 0,
                "stars": 0,
                "hp": 50,
                "max_hp": 70,
                "block": 8,
                "status": [],
                "deck": [],
            },
            "battle": {
                "enemies": [{"entity_id": "E0", "hp": 80, "intents": [{"type": "Attack", "label": "20"}]}]
            },
            "hand_select": {
                "prompt": "Choose a card to Discard.",
                "mode": "discard",
                "min_select": 1,
                "max_select": 1,
                "cards": [
                    _raw_card(0, "DEFLECT", cost=0, desc="Gain 4 Block."),
                    _raw_card(1, "DASH", ctype="Attack", cost=2, desc="Gain 10 Block. Deal 10 damage."),
                ],
            },
        }
        ee.handle_hand_select(state, api_post_fn=lambda p: (posted.append(p) or {"status": "ok"}))
        picked = [p["card_index"] for p in posted if p.get("action") == "combat_select_card"]
        self.assertEqual(picked, [1], "Live handle_hand_select should also discard unplayable Dash (2E) at 0 energy")

    def test_12_photon_cut_puts_unaffordable_card_on_top_of_draw_pile(self):
        # 1E left after Photon Cut (1E from 2E), facing 24 dmg: keep playable Backflip (1E), top-deck unaffordable Dash (2E)!
        hand = [
            dict(_raw_card(0, "PHOTON_CUT", ctype="Attack", cost=1, desc="Deal 10 damage. Draw 1 card. Put 1 card from your Hand on top of your Draw Pile."), can_play=True),
            dict(_raw_card(1, "BACKFLIP", cost=1, desc="Gain 5 Block. Draw 2 cards."), can_play=True),
            dict(_raw_card(2, "DASH", ctype="Attack", cost=2, desc="Gain 10 Block. Deal 10 damage."), can_play=True),
        ]
        adapted = _adapted_combat(energy=2, hand=hand)
        opts = [
            _raw_card(0, "BACKFLIP", cost=1, desc="Gain 5 Block. Draw 2 cards."),
            _raw_card(1, "DASH", ctype="Attack", cost=2, desc="Gain 10 Block. Deal 10 damage."),
        ]
        with patch.dict(os.environ, {"STS2_CARD_SELECT_V2": "1"}):
            act, idxs = hs.choose_card_select_indices(
                _select_resp(opts),
                self.hyd,
                character="Regent",
                last_played_card_id="PHOTON_CUT",
                last_hand_ids=["PHOTON_CUT", "BACKFLIP", "DASH"],
                last_combat_adapted_state=adapted,
            )
        self.assertEqual(act, "select_cards")
        self.assertEqual(idxs, [1], "Photon Cut should put unaffordable 2E Dash on top of Draw Pile and keep playable 1E Backflip")

    def test_13_neows_fury_picks_up_to_max_select_positive_cards(self):
        hand = [dict(_raw_card(0, "NEOWS_FURY", ctype="Attack", cost=1, desc="Deal 10 damage. Put up to 2 cards from your Discard Pile into your Hand."), can_play=True)]
        adapted = _adapted_combat(energy=3, hand=hand)
        opts = [
            _raw_card(0, "BACKFLIP", cost=1, desc="Gain 5 Block. Draw 2 cards."),
            _raw_card(1, "BLUR", cost=1, desc="Gain 5 Block. Block is not removed at the start of your next turn."),
            _raw_card(2, "BURN", ctype="Status", cost=-2, desc="Unplayable."),
        ]
        with patch.dict(os.environ, {"STS2_CARD_SELECT_V2": "1"}):
            act, idxs = hs.choose_card_select_indices(
                _select_resp(opts, min_select=0, max_select=2),
                self.hyd,
                character="Silent",
                last_played_card_id="NEOWS_FURY",
                last_hand_ids=["NEOWS_FURY"],
                last_combat_adapted_state=adapted,
            )
        self.assertEqual(act, "select_cards")
        self.assertEqual(set(idxs), {0, 1}, "Neow's Fury (up to 2) should pick both positive cards and skip Burn")

    def test_14_the_hermit_discards_ethereal_curse_to_exhaust_it(self):
        hand = [
            dict(_raw_card(0, "THE_HERMIT", cost=0, desc="Discard a card. Draw 3 cards. Discarded Curses are Exhausted."), can_play=True),
            dict(_raw_card(1, "ASCENDERS_BANE", ctype="Curse", cost=-2, desc="Unplayable. Ethereal. Cannot be removed."), can_play=False),
            dict(_raw_card(2, "STRIKE_SILENT", ctype="Attack", cost=1, desc="Deal 6 damage."), can_play=True),
        ]
        adapted = _adapted_combat(energy=3, hand=hand)
        opts = [
            _raw_card(0, "ASCENDERS_BANE", ctype="Curse", cost=-2, desc="Unplayable. Ethereal. Cannot be removed."),
            _raw_card(1, "STRIKE_SILENT", ctype="Attack", cost=1, desc="Deal 6 damage."),
        ]
        with patch.dict(os.environ, {"STS2_CARD_SELECT_V2": "1"}):
            act, idxs = hs.choose_card_select_indices(
                _select_resp(opts),
                self.hyd,
                character="Silent",
                last_played_card_id="THE_HERMIT",
                last_hand_ids=["THE_HERMIT", "ASCENDERS_BANE", "STRIKE_SILENT"],
                last_combat_adapted_state=adapted,
            )
        self.assertEqual(act, "select_cards")
        self.assertEqual(idxs, [0], "The Hermit exhausts discarded Curses, so it should discard Ascender's Bane")


if __name__ == "__main__":
    unittest.main()

import unittest

from sts2_auto.core import draft_engine as de


class TestDraftWave1Fixes(unittest.TestCase):
    def _ironclad_mid_act1_deck(self):
        return (
            [{"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."}] * 5
            + [{"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block."}] * 4
            + [
                {"id": "BASH", "name": "Bash", "type": "Attack", "cost": "2", "description": "Deal 8 damage. Apply 2 Vulnerable."},
                {"id": "ASCENDERS_BANE", "name": "Ascender's Bane", "type": "Curse", "cost": "-2", "description": "Unplayable. Ethereal. Eternal."},
                {"id": "POMMEL_STRIKE", "name": "Pommel Strike", "type": "Attack", "cost": "1", "description": "Deal 9 damage. Draw 1 card."},
                {"id": "SHRUG_IT_OFF", "name": "Shrug It Off", "type": "Skill", "cost": "1", "description": "Gain 8 Block. Draw 1 card."},
                {"id": "SETUP_STRIKE", "name": "Setup Strike", "type": "Attack", "cost": "1", "description": "Deal 7 damage. Gain 2 Strength this turn."},
                {"id": "HEADBUTT", "name": "Headbutt", "type": "Attack", "cost": "1", "description": "Deal 9 damage. Put a card from your Discard Pile on top of your Draw Pile."},
                {"id": "ANGER", "name": "Anger", "type": "Attack", "cost": "0", "description": "Deal 6 damage. Add a copy of this card into your Discard Pile."},
            ]
        )

    def _silent_early_deck(self):
        return (
            [{"id": "STRIKE_SILENT", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."}] * 5
            + [{"id": "DEFEND_SILENT", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block."}] * 5
            + [
                {"id": "NEUTRALIZE", "name": "Neutralize", "type": "Attack", "cost": "0", "description": "Deal 3 damage. Apply 1 Weak."},
                {"id": "SURVIVOR", "name": "Survivor", "type": "Skill", "cost": "1", "description": "Gain 8 Block. Discard 1 card."},
            ]
        )

    def test_strategic_attacks_not_crushed_by_tempo_saturation(self):
        deck = self._ironclad_mid_act1_deck()
        thunderclap = {"id": "THUNDERCLAP", "name": "Thunderclap", "type": "Attack", "rarity": "Common", "cost": "1", "description": "Deal 4 damage and apply 1 Vulnerable to ALL enemies."}
        cinder = {"id": "CINDER", "name": "Cinder", "type": "Attack", "rarity": "Common", "cost": "2", "description": "Deal 18 damage. Exhaust 1 card at random."}
        sc_tc = de.evaluate_card(thunderclap, deck=deck, character="IRONCLAD")
        sc_ci = de.evaluate_card(cinder, deck=deck, character="IRONCLAD")
        self.assertGreaterEqual(sc_tc, 58.0)
        self.assertGreaterEqual(sc_ci, 58.0)

    def test_flick_flack_playable_sly_not_banned_while_reflex_remains_gated(self):
        deck = self._silent_early_deck()
        flick_flack = {
            "id": "FLICK_FLACK",
            "name": "Flick-Flack",
            "type": "Attack",
            "rarity": "Common",
            "cost": "1",
            "description": "Sly. Deal 7 damage to ALL enemies.",
            "keywords": [{"name": "Sly"}],
        }
        reflex = {
            "id": "REFLEX",
            "name": "Reflex",
            "type": "Skill",
            "rarity": "Uncommon",
            "cost": "3",
            "description": "Sly. Draw 2 cards.",
            "keywords": [{"name": "Sly"}],
        }
        self.assertGreaterEqual(de.evaluate_card(flick_flack, deck=deck, character="SILENT"), 58.0)
        self.assertEqual(de.evaluate_card(reflex, deck=deck, character="SILENT"), -200)

    def test_shiv_fetch_upgrade_and_feel_no_pain_valued(self):
        blade_dance = {"id": "BLADE_DANCE", "name": "Blade Dance", "type": "Skill", "rarity": "Common", "cost": "1", "description": "Add 3 Shivs into your Hand. Exhaust."}
        hologram = {"id": "HOLOGRAM", "name": "Hologram", "type": "Skill", "rarity": "Common", "cost": "1", "description": "Gain 3 Block. Put a card from your Discard Pile into your Hand. Exhaust."}
        armaments = {"id": "ARMAMENTS", "name": "Armaments", "type": "Skill", "rarity": "Common", "cost": "1", "description": "Gain 5 Block. Upgrade a card in your Hand."}
        fnp = {"id": "FEEL_NO_PAIN", "name": "Feel No Pain", "type": "Power", "rarity": "Uncommon", "cost": "1", "description": "Whenever a card is Exhausted, gain 3 Block."}
        blood_wall = {"id": "BLOOD_WALL", "name": "Blood Wall", "type": "Skill", "rarity": "Common", "cost": "2", "description": "Lose 2 HP. Gain 16 Block."}

        self.assertGreaterEqual(de.evaluate_card_dynamic_semantics(blade_dance), 64.0)
        self.assertGreaterEqual(de.evaluate_card_dynamic_semantics(hologram), 58.0)
        self.assertGreaterEqual(de.evaluate_card_dynamic_semantics(armaments), 60.0)
        self.assertGreaterEqual(de.evaluate_card_dynamic_semantics(fnp), 65.0)
        self.assertGreaterEqual(de.evaluate_card_dynamic_semantics(blood_wall), 52.0)

    def test_no_severe_deck_size_double_penalty_at_24_cards(self):
        deck24 = self._ironclad_mid_act1_deck() + [
            {"id": f"FILLER_{i}", "name": f"Filler {i}", "type": "Skill", "cost": "1", "description": "Gain 6 Block."}
            for i in range(8)
        ]
        self.assertEqual(len(deck24), 24)
        shrug = {"id": "SHRUG_IT_OFF", "name": "Shrug It Off", "type": "Skill", "rarity": "Common", "cost": "1", "description": "Gain 8 Block. Draw 1 card."}
        # Only one copy exists in deck24 (duplicate penalty applies), no extra -21 bloat penalty on top!
        sc_24 = de.evaluate_card(shrug, deck=deck24, character="IRONCLAD", include_duplicate_penalty=False)
        sc_16 = de.evaluate_card(shrug, deck=self._ironclad_mid_act1_deck(), character="IRONCLAD", include_duplicate_penalty=False)
        self.assertAlmostEqual(sc_24, sc_16, delta=2.0)

    def test_risk_gate_borderline_elite_uses_smooth_penalty_not_cliff(self):
        import os
        from unittest import mock
        from sts2_auto.core import route_shop_engine as rse, risk_gate
        from sts2_auto import state as sts_state

        map_state = {
            "state_type": "map",
            "run": {"act": 1, "floor": 7, "ascension": 10, "build_id": "v0.115.0"},
            "player": {
                "character": "IRONCLAD",
                "hp": 64,
                "max_hp": 80,
                "gold": 80,
                "potions": [{"id": "FIRE_POTION", "name": "Fire Potion"}],
                "relics": [{"id": "BURNING_BLOOD", "name": "Burning Blood"}],
                "deck": self._ironclad_mid_act1_deck(),
            },
            "map": {
                "nodes": [
                    {"col": 0, "row": 7, "type": "Elite", "children": []},
                    {"col": 1, "row": 7, "type": "Monster", "children": []},
                ],
                "next_options": [
                    {"index": 0, "col": 0, "row": 7, "type": "Elite", "leads_to": []},
                    {"index": 1, "col": 1, "row": 7, "type": "Monster", "leads_to": []},
                ],
            },
        }
        old_pending = sts_state.run_history.get("_pending_map_transition")
        borderline_risks = {
            "monster": {"p50_hp_loss": 6.0, "p90_hp_loss": 14.0, "rem_hp_p90": 38.0, "lethal_prob": 0.01, "veto": False},
            "elite": {"p50_hp_loss": 22.0, "p90_hp_loss": 43.0, "rem_hp_p90": 9.0, "lethal_prob": 0.05, "veto": True},
            "boss": {"p50_hp_loss": 35.0, "p90_hp_loss": 55.0, "rem_hp_p90": 0.0, "lethal_prob": 0.20, "veto": True},
        }
        lethal_risks = {
            **borderline_risks,
            "elite": {"p50_hp_loss": 35.0, "p90_hp_loss": 50.0, "rem_hp_p90": 2.0, "lethal_prob": 0.25, "veto": True},
        }
        try:
            with mock.patch.dict(os.environ, {"STS2_RISK_GATE_ENABLED": "1"}), \
                 mock.patch.object(risk_gate, "load_risk_gate", return_value=object()), \
                 mock.patch.object(risk_gate, "evaluate_map_room_risks", return_value=borderline_risks):
                sts_state.run_history["_pending_map_transition"] = None
                picked = []
                rse.handle_map(map_state, api_post_fn=lambda p: (picked.append(p), {"status": "ok"})[1], yield_for_agent=False)
                self.assertEqual(picked[0]["index"], 0)  # Borderline rem90=9, let=0.05 still beats Monster (76-6=70 > 48/58)

            with mock.patch.dict(os.environ, {"STS2_RISK_GATE_ENABLED": "1"}), \
                 mock.patch.object(risk_gate, "load_risk_gate", return_value=object()), \
                 mock.patch.object(risk_gate, "evaluate_map_room_risks", return_value=lethal_risks):
                sts_state.run_history["_pending_map_transition"] = None
                picked2 = []
                rse.handle_map(map_state, api_post_fn=lambda p: (picked2.append(p), {"status": "ok"})[1], yield_for_agent=False)
                self.assertEqual(picked2[0]["index"], 1)  # Genuinely lethal elite still hard-vetoed -> Monster
        finally:
            sts_state.run_history["_pending_map_transition"] = old_pending

    def test_wave3_scaling_powers_delayed_and_bash_vuln_enabler(self):
        ic_deck = self._ironclad_mid_act1_deck()
        arch = de.analyze_deck_archetype(ic_deck, "IRONCLAD")
        self.assertGreaterEqual(arch["vuln_enablers"], 1)  # Bash counts as Vulnerable enabler

        demon_form = {"id": "DEMON_FORM", "name": "Demon Form", "type": "Power", "rarity": "Rare", "cost": "3", "description": "At the start of your turn, gain 3 Strength."}
        buffer_card = {"id": "BUFFER", "name": "Buffer", "type": "Power", "rarity": "Rare", "cost": "2", "description": "Prevent the next time you would lose HP."}
        barricade = {"id": "BARRICADE", "name": "Barricade", "type": "Power", "rarity": "Rare", "cost": "3", "description": "Block is not removed at the start of your turn."}
        invoke = {"id": "INVOKE", "name": "Invoke", "type": "Skill", "rarity": "Common", "cost": "1", "description": "Next turn, Summon 2 and gain [necrobinder_energy_icon.png][necrobinder_energy_icon.png]."}
        dredge = {"id": "DREDGE", "name": "Dredge", "type": "Skill", "rarity": "Uncommon", "cost": "1", "description": "Put 3 cards from your Discard Pile into your Hand. Exhaust."}
        tempest = {"id": "TEMPEST", "name": "Tempest", "type": "Skill", "rarity": "Uncommon", "cost": "X", "description": "Channel X Lightning."}
        malaise = {"id": "MALAISE", "name": "Malaise", "type": "Skill", "rarity": "Rare", "cost": "X", "description": "Enemy loses X Strength. Apply X Weak. Exhaust."}
        mp_card = {"id": "BELIEVE_IN_YOU", "name": "Believe In You", "type": "Skill", "rarity": "Uncommon", "cost": "0", "description": "Another player gains [colorless_energy_icon.png][colorless_energy_icon.png]."}

        self.assertGreaterEqual(de.evaluate_card_dynamic_semantics(demon_form), 85.0)
        self.assertGreaterEqual(de.evaluate_card_dynamic_semantics(buffer_card), 78.0)
        self.assertGreaterEqual(de.evaluate_card_dynamic_semantics(barricade), 78.0)
        self.assertGreaterEqual(de.evaluate_card_dynamic_semantics(invoke), 58.0)
        self.assertGreaterEqual(de.evaluate_card_dynamic_semantics(dredge), 75.0)
        self.assertGreaterEqual(de.evaluate_card_dynamic_semantics(tempest), 70.0)
        self.assertGreaterEqual(de.evaluate_card_dynamic_semantics(malaise), 82.0)
        self.assertLessEqual(de.evaluate_card_dynamic_semantics(mp_card), 50.0)


if __name__ == "__main__":
    unittest.main()

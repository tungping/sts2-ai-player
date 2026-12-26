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

    def test_wave4_zero_pick_sts2_class_mechanics_valued(self):
        # Regent
        child = {"id": "CHILD_OF_THE_STARS", "type": "Power", "rarity": "Uncommon", "cost": "1", "description": "Whenever you spend [star_icon.png], gain 2 Block for each [star_icon.png] spent."}
        black_hole = {"id": "BLACK_HOLE", "type": "Power", "rarity": "Rare", "cost": "1", "description": "Whenever you spend or gain [star_icon.png], deal 3 damage to ALL enemies."}
        parry = {"id": "PARRY", "type": "Power", "rarity": "Uncommon", "cost": "1", "description": "Sovereign Blade now gains 10 Block."}
        conqueror = {"id": "CONQUEROR", "type": "Skill", "rarity": "Uncommon", "cost": "1", "description": "Forge 3. Sovereign Blade deals double damage to the enemy this turn."}
        # Necrobinder
        sleight = {"id": "SLEIGHT_OF_FLESH", "type": "Power", "rarity": "Uncommon", "cost": "2", "description": "Whenever you apply a debuff to an enemy, they take 9 damage."}
        no_escape = {"id": "NO_ESCAPE", "type": "Skill", "rarity": "Uncommon", "cost": "1", "description": "Apply 10 Doom, plus an additional 5 Doom for every 10 Doom already on this enemy."}
        cleanse = {"id": "CLEANSE", "type": "Skill", "rarity": "Uncommon", "cost": "1", "description": "Summon 3. Exhaust 1 card from your Draw Pile."}
        enfeeble = {"id": "ENFEEBLING_TOUCH", "type": "Skill", "rarity": "Uncommon", "cost": "1", "description": "Ethereal. Enemy loses 8 Strength this turn."}
        # Defect
        gen_alg = {"id": "GENETIC_ALGORITHM", "type": "Skill", "rarity": "Uncommon", "cost": "1", "description": "Gain 1 Block. Permanently increase this card's Block by 3. Exhaust."}
        gfte = {"id": "GO_FOR_THE_EYES", "type": "Attack", "rarity": "Common", "cost": "0", "description": "Deal 3 damage. If the enemy intends to attack, apply 1 Weak."}
        barrage = {"id": "BARRAGE", "type": "Attack", "rarity": "Common", "cost": "1", "description": "Deal 5 damage for each Channeled Orb."}
        tesla = {"id": "TESLA_COIL", "type": "Attack", "rarity": "Uncommon", "cost": "0", "description": "Deal 3 damage. Trigger all Lightning against the enemy."}
        # Silent & Ironclad
        speedster = {"id": "SPEEDSTER", "type": "Power", "rarity": "Uncommon", "cost": "2", "description": "Whenever you draw a card during your turn, deal 3 damage to ALL enemies."}
        finisher = {"id": "FINISHER", "type": "Attack", "rarity": "Uncommon", "cost": "1", "description": "Deal 6 damage for each Attack already played this turn."}
        rage = {"id": "RAGE", "type": "Skill", "rarity": "Uncommon", "cost": "0", "description": "Whenever you play an Attack this turn, gain 3 Block."}
        body_slam = {"id": "BODY_SLAM", "type": "Attack", "rarity": "Common", "cost": "1", "description": "Deal damage equal to your Block."}

        for card, floor in [
            (child, 70.0), (black_hole, 76.0), (parry, 70.0), (conqueror, 70.0),
            (sleight, 62.0), (no_escape, 66.0), (cleanse, 64.0), (enfeeble, 62.0),
            (gen_alg, 66.0), (gfte, 60.0), (barrage, 64.0), (tesla, 68.0),
            (speedster, 60.0), (finisher, 66.0), (rage, 64.0), (body_slam, 54.0),
        ]:
            self.assertGreaterEqual(de.evaluate_card_dynamic_semantics(card), floor, msg=card["id"])

        # Synergy guards stay intact (no forge -> Parry penalized; <2 debuffers -> Sleight penalized)
        regent_no_forge = [{"id": "STRIKE_REGENT", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."}] * 5 + [
            {"id": "DEFEND_REGENT", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block."}
        ] * 5
        self.assertLess(de.evaluate_card(parry, deck=regent_no_forge, character="REGENT"), 25.0)
        regent_with_forge = regent_no_forge + [{"id": "WROUGHT_IN_WAR", "name": "Wrought in War", "type": "Attack", "cost": "1", "description": "Deal 7 damage. Forge 5."}]
        self.assertGreaterEqual(de.evaluate_card(parry, deck=regent_with_forge, character="REGENT"), 68.0)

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

    def test_wave2_slow_scaling_tiered_and_no_sleight_double_penalty(self):
        necro_0_debuff = (
            [{"id": "STRIKE_NECROBINDER", "name": "Strike", "type": "Attack", "cost": "1", "description": "Deal 6 damage."}] * 4
            + [{"id": "DEFEND_NECROBINDER", "name": "Defend", "type": "Skill", "cost": "1", "description": "Gain 5 Block."}] * 4
            + [{"id": "BODYGUARD", "name": "Bodyguard", "type": "Skill", "cost": "1", "description": "Summon 5."}]
            + [{"id": "UNLEASH", "name": "Unleash", "type": "Attack", "cost": "1", "description": "Osty deals 6 damage."}]
        )
        sleight = {
            "id": "SLEIGHT_OF_FLESH",
            "name": "Sleight of Flesh",
            "type": "Power",
            "rarity": "Uncommon",
            "cost": "2",
            "description": "Whenever you apply a debuff to an enemy, they take 9 damage.",
        }
        demesne = {
            "id": "DEMESNE",
            "name": "Demesne",
            "type": "Power",
            "rarity": "Rare",
            "cost": "3",
            "description": "Ethereal. At the start of your turn, gain [necrobinder_energy_icon.png] and draw 1 additional card.",
        }
        # Previously: -45 - 52.5 = -97.5 on Sleight (<= 10) and -52.5 on Demesne (<= 20).
        # Now: Sleight takes only its single -45 synergy deficit (no extra slow-scaling stack), and 3-cost Demesne takes -30 (not -52.5).
        self.assertGreaterEqual(de.evaluate_card(sleight, deck=necro_0_debuff, character="NECROBINDER"), 20.0)
        self.assertGreaterEqual(de.evaluate_card(demesne, deck=necro_0_debuff, character="NECROBINDER"), 35.0)
        self.assertGreaterEqual(
            de.evaluate_card(
                {"id": "WELL_LAID_PLANS", "name": "Well-Laid Plans", "type": "Power", "rarity": "Rare", "cost": "2", "description": "At the end of your turn, you no longer discard your Hand."},
                deck=self._silent_early_deck(),
                character="SILENT",
            ),
            40.0,
        )


if __name__ == "__main__":
    unittest.main()

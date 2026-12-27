"""Regression tests for R23 Phase 1 IL-verified STS2 v0.115.0 fixes across Necrobinder, Regent, and Fool."""

import unittest

from sts2_auto.core import combat_engine as ce
from sts2_auto.core import draft_engine as de
from sts2_auto.core import semantic_sieve as ss
from sts2_auto.core import turn_planner as tp


def _card(cid, name, ctype, cost, desc, *, target="Self", star_cost=None, upg=False, keywords=None, index=0, rarity="Common"):
    d = {
        "id": cid,
        "name": name + ("+" if upg else ""),
        "type": ctype,
        "cost": cost,
        "description": desc,
        "target_type": target,
        "target": target,
        "is_upgraded": upg,
        "upgraded": upg,
        "keywords": list(keywords or []),
        "index": index,
        "rarity": rarity,
        "can_play": True,
    }
    if star_cost is not None:
        d["star_cost"] = star_cost
    return d


def _enemy(eid="E1", hp=80, dmg=15, hits=1, block=0, statuses=None):
    st = list(statuses or [])
    return {
        "entity_id": eid,
        "id": eid,
        "name": eid,
        "hp": hp,
        "max_hp": hp,
        "block": block,
        "alive": True,
        "intents": [{"type": "Attack", "damage": dmg, "hits": hits}],
        "intends_attack": dmg > 0,
        "status": st,
        "powers": st,
    }


def _player(char="REGENT", hp=70, max_hp=70, stars=0, statuses=None, melodies=None):
    st = list(statuses or [])
    p = {
        "character": char,
        "hp": hp,
        "max_hp": max_hp,
        "block": 0,
        "stars": stars,
        "status": st,
        "statuses": st,
        "powers": st,
        "relics": [],
        "draw_pile": [],
        "discard_pile": [],
        "exhaust_pile": [],
    }
    if melodies is not None:
        p["melodies_played_this_turn"] = list(melodies)
        p["melodies_this_turn"] = len(melodies)
    return p


class TestR23NecrobinderAndCrossCharFixes(unittest.TestCase):
    def test_call_of_the_void_not_ethereal_and_power_not_rng_gen(self):
        cotv = _card(
            "CALL_OF_THE_VOID", "Call of the Void", "Power", 1,
            "At the start of your turn, add 1 random card into your Hand. It gains Ethereal.",
            keywords=["Ethereal"], rarity="Rare",
        )
        sv = ss.sieve_card_text(cotv, in_combat=True)
        self.assertFalse(sv["atomic"]["ethereal"])
        self.assertFalse(sv["creates_random_card"])
        self.assertFalse(ce._card_has_keyword(cotv, "ethereal"))

        # True Ethereal card must remain Ethereal.
        fear = _card(
            "FEAR", "Fear", "Skill", 1, "Ethereal. Apply 2 Vulnerable.",
            target="AnyEnemy", keywords=["Vulnerable", "Ethereal", "Exhaust"],
        )
        self.assertTrue(ce._card_has_keyword(fear, "ethereal"))
        self.assertTrue(ss.sieve_card_text(fear, in_combat=True)["atomic"]["ethereal"])

        # Draft archetype must not count CALL_OF_THE_VOID as ethereal_cards.
        arch = de.analyze_deck_archetype([cotv], character="NECROBINDER")
        self.assertEqual(arch["ethereal_cards"], 0)

        # Out-of-combat still flags creates_random_card for segregation.
        self.assertTrue(ss.sieve_card_text(cotv, in_combat=False)["creates_random_card"])

        # turn_planner must not force mid-turn replan after playing delayed Power.
        p = _player("NECROBINDER")
        p["hand"] = [cotv]
        self.assertFalse(tp._should_replan_after_step(
            {"action": "play_card", "card_id": "CALL_OF_THE_VOID"},
            cotv, [], p, [_enemy()],
        ) if hasattr(tp, "_should_replan_after_step") else False)


class TestR23RegentFixes(unittest.TestCase):
    def test_enemy_thorns_ignores_reflect_duration_counter(self):
        en = _enemy(statuses=[{"id": "REFLECT_POWER", "name": "Reflect", "amount": 1}])
        self.assertEqual(ce.get_enemy_thorns(en), 0)
        en_th = _enemy(statuses=[{"id": "THORNS", "name": "Thorns", "amount": 3}])
        self.assertEqual(ce.get_enemy_thorns(en_th), 3)

    def test_reflect_preferred_over_equal_block_when_enemy_attacks(self):
        refl = _card(
            "REFLECT", "Reflect", "Skill", 1,
            "Gain 15 Block. Blocked attack damage is reflected to your attacker this turn.",
            star_cost=3, index=0, rarity="Uncommon",
        )
        blk = _card("PLAIN_BLK", "Plain Block", "Skill", 1, "Gain 15 Block.", index=1)
        p = _player("REGENT", stars=3)
        en = _enemy(hp=12, dmg=15)
        res = ce.beam_search_best_turn_action(
            [refl, blk], 1, 3, p, [en], {"E1": 15}, lambda e: 100.0, lambda e: False, 0, 0,
        )
        self.assertEqual(res[0]["id"], "REFLECT")

    def test_orbit_sequenced_first_refunds_energy_for_strike(self):
        orb = _card(
            "ORBIT", "Orbit", "Power", 1,
            "Every [regent_energy_icon.png][regent_energy_icon.png][regent_energy_icon.png][regent_energy_icon.png] you spend, gain [regent_energy_icon.png].",
            upg=True, index=0, rarity="Uncommon",
        )
        g1 = _card("G1", "Heavy A", "Attack", 2, "Deal 8 damage.", target="AnyEnemy", index=1)
        g2 = _card("G2", "Heavy B", "Attack", 2, "Deal 8 damage.", target="AnyEnemy", index=2)
        s1 = _card("STRIKE_REGENT", "Strike", "Attack", 1, "Deal 6 damage.", target="AnyEnemy", index=3)
        p = _player("REGENT")
        en = _enemy(hp=80, dmg=0)
        res = ce.beam_search_best_turn_action(
            [orb, g1, g2, s1], 5, 0, p, [en], {"E1": 0}, lambda e: 100.0, lambda e: False, 0, 0,
        )
        self.assertEqual(res[0]["id"], "ORBIT")
        self.assertEqual(len(res[3]), 4)

    def test_particle_wall_returns_to_hand_for_multiple_plays(self):
        pw = _card(
            "PARTICLE_WALL", "Particle Wall", "Skill", 0,
            "Gain 9 Block. Return this card to your Hand.", star_cost=2, index=0, rarity="Uncommon",
        )
        p = _player("REGENT", stars=4)
        en = _enemy(hp=40, dmg=18)
        res = ce.beam_search_best_turn_action(
            [pw], 0, 4, p, [en], {"E1": 18}, lambda e: 100.0, lambda e: False, 0, 0,
        )
        self.assertEqual(res[0]["id"], "PARTICLE_WALL")
        self.assertEqual(res[3], ["Particle Wall", "Particle Wall"])
        self.assertEqual(res[4], 0)


class TestR23FoolFixes(unittest.TestCase):
    def test_ki_verse_replays_wah_attack_additively(self):
        kv = _card(
            "KI_VERSE", "Ki Verse", "Skill", 1,
            "The next “Wah” or “Cho” card you play is played an additional time.", index=0, rarity="Rare",
        )
        ws = _card("WAH_SLAP", "Wah Slap", "Attack", 1, "Deal 10 damage.", target="AnyEnemy", index=1)
        p = _player("FOOL", melodies=[])
        en = _enemy(hp=19, dmg=15)
        res = ce.beam_search_best_turn_action(
            [kv, ws], 2, 0, p, [en], {"E1": 15}, lambda e: 100.0, lambda e: False, 0, 0,
        )
        self.assertEqual(res[0]["id"], "KI_VERSE")
        self.assertEqual(res[3], ["Ki Verse", "Wah Slap->E1"])
        self.assertEqual(res[4], 0)

    def test_cho_chorus_autoplays_wah_and_ki_from_hand(self):
        cc = _card(
            "CHO_CHORUS", "Cho Chorus", "Skill", 2,
            "Gain 10 Block. Play ALL “Wah” and “Ki” cards in your Hand.", index=0, rarity="Rare",
        )
        ws = _card("WAH_SLAP", "Wah Slap", "Attack", 1, "Deal 10 damage.", target="AnyEnemy", index=1)
        kh = _card("KI_REST", "Ki Rest", "Skill", 1, "Gain 4 Block.", index=2)
        p = _player("FOOL", melodies=[])
        en = _enemy(hp=10, dmg=14)
        res = ce.beam_search_best_turn_action(
            [cc, ws, kh], 2, 0, p, [en], {"E1": 14}, lambda e: 100.0, lambda e: False, 0, 0,
        )
        self.assertEqual(res[0]["id"], "CHO_CHORUS")
        self.assertEqual(res[3], ["Cho Chorus"])
        self.assertEqual(res[4], 0)

    def test_wah_symphony_fallback_counts_cho_and_ki_piles(self):
        ws = _card(
            "WAH_SYMPHONY", "Wah Symphony", "Attack", 2,
            "Deal 6 damage to ALL enemies. Deals 4 additional damage for ALL your “Cho” or “Ki” cards.",
            target="AllEnemies", rarity="Rare",
        )
        p = _player("FOOL")
        p["hand"] = [_card("CHO_KI", "Cho Ki", "Skill", 1, "Gain 8 Block.")]
        p["draw_pile"] = [_card("KI_REST", "Ki Rest", "Skill", 1, "Gain 4 Block.")]
        p["discard_pile"] = [_card("CHO_CHORUS", "Cho Chorus", "Skill", 2, "Gain 10 Block.")]
        self.assertEqual(ce.estimate_card_damage(ws, player=p, enemy=_enemy(hp=50, dmg=0)), 18)
        # Resolved CalculatedDamage must NOT be overwritten.
        ws_res = dict(ws, description="Deal 30 damage to ALL enemies. (Deals 30 damage). Deals 4 additional damage for ALL your “Cho” or “Ki” cards.")
        self.assertEqual(ce.estimate_card_damage(ws_res, player=p, enemy=_enemy(hp=50, dmg=0)), 30)


if __name__ == "__main__":
    unittest.main()

import os
import re
import time
from ..config import STATUS_AND_CURSE_IDS
from ..combat import estimate_card_damage, estimate_card_block, solve_lethal_knapsack
from ..state import log, api_post as _default_api_post, run_history, get_current_deck
from ..cards import (
    evaluate_card,
    evaluate_card_upgrade,
    evaluate_enchant_target_gain,
    evaluate_retain_target,
    evaluate_potion_quality,
    evaluate_deck_card_retention,
    get_card_energy_cost,
    get_card_star_cost,
    get_card_replay_count,
    get_card_enchantment_bonus,
    is_block_card,
    analyze_deck_archetype,
)
from ..adaptive import (
    get_macro_param,
    get_adaptive_ancient_adjustment,
    get_adaptive_event_adjustment,
    compute_deck_relic_synergy,
    compute_event_synergy_adjustment,
    normalize_char_key,
)


def handle_rewards(state, api_post_fn=None):
    api_post = api_post_fn or _default_api_post
    rewards = state.get("rewards", {})
    items = rewards.get("items", [])
    player = state.get("player", {})
    character = player.get("character", run_history.get("character", ""))
    potions = player.get("potions", [])
    max_potions = player.get("max_potion_slots", 2)
    potions_full = len(potions) >= max_potions
    cur_floor = run_history.get("floor", -2)
    skipped_pot_floor = run_history.get("skipped_potion_on_floor", -1)
    skipped_special_floor = run_history.get("skipped_special_card_floor", -1)

    if run_history.get("skipped_card_rewards_floor", -1) != cur_floor:
        run_history["skipped_card_rewards_floor"] = cur_floor
        run_history["skipped_card_rewards_count"] = 0
        run_history["last_claimed_card_items_count"] = None
        run_history["rerolled_pack_sigs"] = []
        run_history["sacrificed_pack_sigs"] = []

    # 1. First evaluate special_card rewards (Thieving Hopper stolen card return)
    deck = get_current_deck(state)
    special_card_items = [it for it in items if it.get("type") == "special_card"]
    for sc_it in special_card_items:
        if skipped_special_floor == cur_floor:
            continue
        sc_idx = sc_it.get("index", 0)
        card_obj = sc_it.get("card")
        if not isinstance(card_obj, dict):
            cid = sc_it.get("card_id") or sc_it.get("id") or sc_it.get("name")
            if cid:
                card_obj = {"id": cid, "name": sc_it.get("name") or cid}

        # Safety gate: if cannot identify the card, reclaim it immediately
        if not card_obj or not (card_obj.get("id") or card_obj.get("name")):
            res = api_post({"action": "claim_reward", "index": sc_idx})
            log(f"Reclaimed unidentified special card (idx {sc_idx}) -> {res.get('status')}")
            time.sleep(0.6)
            return

        ret_score = evaluate_deck_card_retention(card_obj, deck=deck, character=character, is_transform=False)
        if ret_score < 28:
            run_history["skipped_special_card_floor"] = cur_floor
            log(f"[Hopper Purge] Intentionally skipped reclaiming low-retention stolen card: {card_obj.get('name') or card_obj.get('id')} (retention={ret_score} < 28)")
            continue
        else:
            res = api_post({"action": "claim_reward", "index": sc_idx})
            log(f"Reclaimed high-value stolen card {card_obj.get('name') or card_obj.get('id')} (retention={ret_score}) (idx {sc_idx}) -> {res.get('status')}")
            time.sleep(0.6)
            return

    card_items = [it for it in items if it.get("type") == "card"]
    last_card_cnt = run_history.get("last_claimed_card_items_count")
    if last_card_cnt is not None:
        # Returning from card_reward screen:
        # If the reward button was NOT removed (i.e. normal Skip rather than Pick or Pael's Wing Sacrifice),
        # len(card_items) is still >= last_card_cnt, so advance past this skipped pack.
        if len(card_items) >= last_card_cnt:
            run_history["skipped_card_rewards_count"] = run_history.get("skipped_card_rewards_count", 0) + 1
        run_history["last_claimed_card_items_count"] = None

    skipped_card_cnt = max(0, int(run_history.get("skipped_card_rewards_count", 0)))

    non_card_claimable = []
    for it in items:
        itype = it.get("type")
        if itype in ["card", "special_card"]:
            continue
        if itype == "potion":
            if skipped_pot_floor == cur_floor:
                continue
            if potions_full:
                new_q = evaluate_potion_quality(it, character)
                worst_pot = min(potions, key=lambda p: evaluate_potion_quality(p, character)) if potions else None
                worst_q = evaluate_potion_quality(worst_pot, character) if worst_pot else 100
                if worst_pot and new_q >= worst_q + 12 and worst_q < 80:
                    slot = worst_pot.get("slot", 0)
                    d_res = api_post({"action": "discard_potion", "slot": slot})
                    log(f"Replaced low-tier potion '{worst_pot.get('name')}' (q={worst_q}) for '{it.get('potion_name')}' (q={new_q}) -> {d_res.get('status')}")
                    time.sleep(0.4)
                    non_card_claimable.append(it)
                else:
                    run_history["skipped_potion_on_floor"] = cur_floor
                continue
        non_card_claimable.append(it)

    if non_card_claimable:
        item = non_card_claimable[0]
        idx = item.get("index", 0)
        itype = item.get("type")
        res = api_post({"action": "claim_reward", "index": idx})
        log(f"Claimed reward {itype} (idx {idx}) -> {res.get('status')}")
        time.sleep(0.6)
        return

    unvisited_card_items = card_items[skipped_card_cnt:]
    if unvisited_card_items:
        item = unvisited_card_items[0]
        idx = item.get("index", 0)
        itype = item.get("type")
        run_history["last_claimed_card_items_count"] = len(card_items)
        run_history["current_pack_rerolled"] = False
        res = api_post({"action": "claim_reward", "index": idx})
        log(f"Claimed reward {itype} (idx {idx}, pack {skipped_card_cnt + 1}/{len(card_items)}) -> {res.get('status')}")
        time.sleep(0.6)
    elif rewards.get("can_proceed"):
        run_history["skipped_card_rewards_count"] = 0
        run_history["last_claimed_card_items_count"] = None
        res = api_post({"action": "proceed"})
        log(f"Proceeding from rewards -> {res.get('status')}")
        time.sleep(0.8)


def _trigger_card_reward_alternative(card_reward, option_id, api_post_fn=None):
    api_post = api_post_fn or _default_api_post
    """
    Triggers a card reward alternative ("REROLL" for Driftwood, "SACRIFICE" for Pael's Wing, or "Skip").
    Uses the native MCP option parameter when available, and falls back to the game's built-in
    alternative hotkey ('x', macOS key code 7) if running against an older in-memory STS2_MCP.dll.
    """
    if option_id.upper() in ["REROLL", "SACRIFICE"] and "alternatives" not in card_reward and "can_reroll" not in card_reward:
        os.system(
            "osascript -e 'tell application \"SlayTheSpire2\" to activate' "
            "-e 'delay 0.12' "
            "-e 'tell application \"System Events\" to key code 7'"
        )
        return {"status": "ok", "option_id": option_id, "via": "hotkey_x"}
    return api_post({"action": "skip_card_reward", "option": option_id})


def handle_card_reward(state, api_post_fn=None):
    api_post = api_post_fn or _default_api_post
    card_reward = state.get("card_reward", {})
    cards = card_reward.get("cards", [])
    if not cards:
        run_history["skipped_card_on_floor"] = run_history.get("floor", 0)
        api_post({"action": "skip_card_reward"})
        time.sleep(0.6)
        return

    player = state.get("player", {})
    character = player.get("character", run_history.get("character", ""))
    relics = player.get("relics", []) or []
    deck = get_current_deck(state)
    deck_size = len(deck)
    skip_thresholds = get_macro_param("card_skip_thresholds", [54, 62, 70, 76])
    if not isinstance(skip_thresholds, list) or len(skip_thresholds) < 4:
        skip_thresholds = [54, 62, 70, 76]

    if deck_size <= 14:
        min_score = skip_thresholds[0]
    elif deck_size <= 18:
        min_score = skip_thresholds[1]
    elif deck_size <= 23:
        min_score = skip_thresholds[2]
    else:
        min_score = skip_thresholds[3]

    paels_wing = next(
        (
            r for r in relics
            if "PAELS_WING" in str(r.get("id", "")).upper()
            or "PAEL'S WING" in str(r.get("name", "")).upper()
            or "PAELS WING" in str(r.get("name", "")).upper()
        ),
        None,
    )
    has_driftwood = any(
        "DRIFTWOOD" in str(r.get("id", "")).upper() or "DRIFTWOOD" in str(r.get("name", "")).upper()
        for r in relics
    )

    pack_sig = "|".join(f"{c.get('id', c.get('name', ''))}:{int(bool(c.get('is_upgraded')))}" for c in cards)
    rerolled_sigs = run_history.setdefault("rerolled_pack_sigs", [])
    sacrificed_sigs = run_history.setdefault("sacrificed_pack_sigs", [])

    already_rerolled = bool(run_history.get("current_pack_rerolled", False)) or (pack_sig in rerolled_sigs)
    if "can_reroll" in card_reward:
        can_reroll = bool(card_reward.get("can_reroll")) and not already_rerolled
    else:
        can_reroll = has_driftwood and bool(card_reward.get("can_skip", True)) and not already_rerolled
    if "can_sacrifice" in card_reward:
        can_sacrifice = bool(card_reward.get("can_sacrifice"))
    else:
        can_sacrifice = (paels_wing is not None) and bool(card_reward.get("can_skip", True))

    # Pael's Wing opportunity cost: sacrificing 2 card rewards grants a Relic.
    # Raise the pick threshold slightly so mediocre filler cards are sacrificed for a Relic instead.
    pael_bonus = 0
    if can_sacrifice or paels_wing is not None:
        pw_counter = paels_wing.get("counter") if isinstance(paels_wing, dict) else None
        if pw_counter == 1 and deck_size >= 14:
            pael_bonus = 8
        else:
            pael_bonus = 5
    effective_min_score = min_score + pael_bonus

    best_card = None
    best_score = -999
    for c in cards:
        score = evaluate_card(c, deck=deck, character=character, player=player)
        if score > best_score:
            best_score = score
            best_card = c

    # Driftwood reroll strategy: if no card meets effective_min_score, or the best card is only
    # borderline filler (< max(effective_min_score + 6, 68)), use our free reroll to see 3 new cards!
    reroll_satisfied_score = max(effective_min_score + 6, 68)
    if can_reroll and best_score < reroll_satisfied_score:
        run_history["current_pack_rerolled"] = True
        rerolled_sigs.append(pack_sig)
        res = _trigger_card_reward_alternative(card_reward, "REROLL", api_post_fn=api_post)
        log(
            f"[Driftwood] Rerolled card reward (best was {best_card.get('name') if best_card else 'None'} "
            f"score {best_score:.1f} < reroll target {reroll_satisfied_score}) -> {res.get('status')}"
        )
        time.sleep(0.6)
        return

    if best_card and best_score >= effective_min_score:
        res = api_post({"action": "select_card_reward", "card_index": best_card["index"]})
        log(f"Selected card reward: {best_card['name']} (score {best_score}, thresh {effective_min_score}) -> {res.get('status')}")
        run_history["picked_cards"].append(best_card["name"])
        run_history["tracked_deck"].append(best_card)
    elif can_sacrifice and pack_sig not in sacrificed_sigs:
        sacrificed_sigs.append(pack_sig)
        res = _trigger_card_reward_alternative(card_reward, "SACRIFICE", api_post_fn=api_post)
        log(
            f"[Pael's Wing] Sacrificed card reward to Pael (best was {best_card.get('name') if best_card else 'None'} "
            f"score {best_score}, threshold {effective_min_score}) -> {res.get('status')}"
        )
    else:
        run_history["skipped_card_on_floor"] = run_history.get("floor", 0)
        res = api_post({"action": "skip_card_reward", "option": "Skip"})
        log(f"Skipped card reward (best was {best_card.get('name') if best_card else 'None'} score {best_score}, threshold {effective_min_score}) -> {res.get('status')}")
    time.sleep(0.6)


def evaluate_ancient_option(opt, event_id, act, character, player):
    relic_name = opt.get("relic_name", "").upper().replace(" ", "_").replace("-", "_")
    desc = opt.get("description", "").lower()
    hp_pct = player.get("hp", 50) / max(1, player.get("max_hp", 75))
    deck = get_current_deck({"player": player}) if player else get_current_deck()
    score = 50

    if "NEOW" in event_id or act == 1:
        if "ARCANE_SCROLL" in relic_name:
            score = 132
        elif "SMALL_CAPSULE" in relic_name:
            score = 128
        elif "LARGE_CAPSULE" in relic_name:
            score = 126
        elif "NEW_LEAF" in relic_name:
            score = 124
        elif "LEAFY_POULTICE" in relic_name:
            score = 122
        elif "SCROLL_BOXES" in relic_name:
            score = 120
        elif "HEFTY_TABLET" in relic_name:
            score = 68
        elif "LOST_COFFER" in relic_name:
            score = 116
        elif "SILVER_CRUCIBLE" in relic_name:
            score = 114
        elif "NEOWS_TALISMAN" in relic_name:
            score = 112
        elif "GOLDEN_PEARL" in relic_name:
            score = 110
        elif "WINGED_BOOTS" in relic_name:
            score = 108
        elif "POMANDER" in relic_name:
            score = 105
        elif "LEAD_PAPERWEIGHT" in relic_name:
            score = 102
        elif "BOOMING_CONCH" in relic_name:
            score = 100
        elif "FISHING_ROD" in relic_name:
            score = 96
        elif "PRECISE_SCISSORS" in relic_name:
            score = 88
        elif "PRECARIOUS_SHEARS" in relic_name:
            score = 86 if hp_pct >= 0.75 else -30
        elif "CURSED_PEARL" in relic_name:
            score = 85
        elif "STONE_HUMIDIFIER" in relic_name:
            score = 82
        elif "NUTRITIOUS_OYSTER" in relic_name:
            score = 78
        elif "DOWSING_ROD" in relic_name:
            score = 76
        elif "NEOWS_TORMENT" in relic_name:
            score = 74
        elif "PHIAL_HOLSTER" in relic_name:
            score = 58
        elif "KALEIDOSCOPE" in relic_name:
            score = 52
        elif "NEOWS_BONES" in relic_name:
            score = 45
        elif "LAVA_ROCK" in relic_name:
            score = 20
        elif "NEOWS_SACRIFICE" in relic_name:
            score = 15
        elif "SILKEN_TRESS" in relic_name:
            score = 15

    elif "OROBAS" in event_id:
        if "TOUCH_OF_OROBAS" in relic_name:
            score = 135
        elif "ALCHEMICAL_COFFER" in relic_name:
            score = 120
        elif "SAND_CASTLE" in relic_name:
            score = 115
        elif "PRISMATIC_GEM" in relic_name:
            score = 110
        elif "DRIFTWOOD" in relic_name:
            score = 95
        elif "RADIANT_PEARL" in relic_name:
            score = 90
        elif "ELECTRIC_SHRYMP" in relic_name:
            score = 85
        elif "GLASS_EYE" in relic_name:
            score = 80
        elif "SEA_GLASS" in relic_name:
            score = 70
        elif "ARCHAIC_TOOTH" in relic_name:
            score = 75

    elif "PAEL" in event_id:
        is_necro = "necro" in character.lower()
        if "PAELS_LEGION" in relic_name:
            score = 125 if is_necro else 105
        elif "PAELS_GROWTH" in relic_name:
            score = 115
        elif "PAELS_WING" in relic_name:
            score = 105
        elif "PAELS_BLOOD" in relic_name:
            score = 100
        elif "PAELS_EYE" in relic_name:
            score = 95
        elif "PAELS_CLAW" in relic_name:
            non_basic_block_cnt = 0
            for dc in (deck or []):
                dc_id = str(dc.get("id", "")).upper()
                dc_name = str(dc.get("name", "")).replace("+", "").strip()
                dc_desc = str(dc.get("description", "")).lower()
                if not dc_id.startswith("DEFEND_") and dc_name != "Defend":
                    if is_block_card(dc) or any(w in dc_desc for w in ["frost", "channel", "barricade", "blur", "intangible", "buffer", "feel no pain", "afterimage"]):
                        non_basic_block_cnt += 1
            if deck and len(deck) >= 8 and non_basic_block_cnt < 3:
                score = -70.0
            elif non_basic_block_cnt >= 3:
                score = 115.0 + min(20.0, (non_basic_block_cnt - 3) * 5.0)
            else:
                score = 85
        elif "PAELS_TEARS" in relic_name:
            score = 80
        elif "PAELS_FLESH" in relic_name:
            score = 75
        elif "PAELS_TOOTH" in relic_name:
            score = 70
        elif "PAELS_HORN" in relic_name:
            score = 65

    elif "TEZCATARA" in event_id:
        if "YUMMY_COOKIE" in relic_name:
            if deck:
                upg_gains = sorted(
                    [evaluate_card_upgrade(dc, deck=deck, character=character) for dc in deck if not dc.get("is_upgraded") and "+" not in str(dc.get("name", ""))],
                    reverse=True
                )
                score = 55.0 + sum(upg_gains[:4]) * 0.30
            else:
                score = 125
        elif "VERY_HOT_COCOA" in relic_name:
            score = 120
        elif "NUTRITIOUS_SOUP" in relic_name:
            score = 115.0
            char_norm = normalize_char_key(character)
            if char_norm in ("NECROBINDER", "SILENT", "DEFECT") and deck and len(deck) >= 14:
                score -= 25.0
            relic_ids = [str(r.get("id") or r.get("name") if isinstance(r, dict) else r).upper() for r in (player.get("relics") or [])]
            deck_ids = [str(dc.get("id", "")).upper() for dc in (deck or [])]
            if any("STRIKE_DUMMY" in r for r in relic_ids) or any("PERFECTED_STRIKE" in cid for cid in deck_ids):
                score += 25.0
        elif "SEAL_OF_GOLD" in relic_name:
            score = 105
        elif "PUMPKIN_CANDLE" in relic_name:
            score = 100
        elif "BIIIG_HUG" in relic_name:
            score = 95
        elif "GOLDEN_COMPASS" in relic_name:
            score = 90
        elif "STORYBOOK" in relic_name:
            score = 85
        elif "TOASTY_MITTENS" in relic_name:
            score = 80
        elif "TOY_BOX" in relic_name:
            score = 75

    elif "TANX" in event_id:
        if "WAR_HAMMER" in relic_name:
            score = 120
        elif "TRI_BOOMERANG" in relic_name:
            if deck:
                instinct_gains = sorted(
                    [evaluate_enchant_target_gain(dc, "INSTINCT", deck=deck, character=character) for dc in deck if dc.get("type") == "Attack"],
                    reverse=True
                )
                top3_instinct = sum(g for g in instinct_gains[:3] if g > 0)
                score = 65.0 + top3_instinct * 0.45
            else:
                score = 115
        elif "IRON_CLUB" in relic_name:
            score = 110
        elif "CROSSBOW" in relic_name:
            score = 105
        elif "SAI" in relic_name:
            score = 100
        elif "CLAWS" in relic_name:
            if deck and len(deck) >= 5:
                junk_cards = [
                    dc for dc in deck
                    if "eternal" not in str(dc.get("description", "")).lower()
                    and str(dc.get("enchantment", "")).upper() != "TEZCATARAS_EMBER"
                    and evaluate_deck_card_retention(dc, deck=deck, character=character, is_transform=True) < 42.0
                ]
                k_junk = min(6, len(junk_cards))
                k_upg_junk = sum(1 for dc in junk_cards[:6] if dc.get("is_upgraded") or "+" in str(dc.get("name", "")))
                if k_junk < 3:
                    score = -50.0
                else:
                    score = 28.0 * k_junk + 6.5 * (k_junk ** 2) + 18.0 * k_upg_junk
            else:
                score = 95
        elif "THROWING_AXE" in relic_name:
            score = 90
        elif "SPIKED_GAUNTLETS" in relic_name:
            score = 80
        else:
            score = 80

    elif "NONUPEIPE" in event_id:
        if "SIGNET_RING" in relic_name:
            score = 125
        elif "LOOMING_FRUIT" in relic_name:
            score = 120
        elif "BEAUTIFUL_BRACELET" in relic_name:
            score = 115
        elif "JEWELRY_BOX" in relic_name:
            score = 110
        elif "DIAMOND_DIADEM" in relic_name:
            score = 105
        elif "GLITTER" in relic_name:
            score = 95
        elif "BLESSED_ANTLER" in relic_name:
            score = 90
        else:
            score = 80

    elif "VAKUU" in event_id:
        if "PRESERVED_FOG" in relic_name:
            score = 115
        elif "CHOICES_PARADOX" in relic_name:
            score = 110
        elif "MUSIC_BOX" in relic_name:
            score = 100
        elif "BLOOD_SOAKED_ROSE" in relic_name:
            score = 95 if hp_pct >= 0.70 else 40
        elif "SERE_TALON" in relic_name:
            score = 65
        elif "DISTINGUISHED_CAPE" in relic_name:
            cur_max_hp = int(player.get("max_hp", 66)) if isinstance(player, dict) else 66
            post_max_hp = cur_max_hp - 9
            if post_max_hp < 36:
                score = -80.0
            elif post_max_hp < 46:
                score = 78.0
            else:
                score = 122.0
        else:
            score = 70

    elif "DARV" in event_id:
        if "RUNIC_PYRAMID" in relic_name:
            score = 130
        elif "BLACK_STAR" in relic_name:
            score = 120
        elif "ASTROLABE" in relic_name:
            score = 115
        elif "EMPTY_CAGE" in relic_name:
            score = 110
        elif "PANDORAS_BOX" in relic_name:
            score = 105
        elif "SNECKO_EYE" in relic_name:
            score = 100
        elif "DUSTY_TOME" in relic_name:
            score = 95
        elif "CALLING_BELL" in relic_name:
            score = 90
        elif "PHILOSOPHERS_STONE" in relic_name:
            score = 85
        elif "SOZU" in relic_name:
            score = 80
        elif "VELVET_CHOKER" in relic_name:
            score = 75
        elif "ECTOPLASM" in relic_name:
            score = 70
        else:
            score = 80

    if score == 50:
        if "gold" in desc:
            score += 35
        if "relic" in desc or opt.get("relic_name"):
            score += 30
        if "remove" in desc or "purge" in desc:
            score += 25
        if "max hp" in desc and "lose" not in desc:
            score += 20
        if "curse" in desc:
            score -= 50
        if ("lose" in desc and "hp" in desc) or ("take" in desc and "damage" in desc):
            score -= 30

    score += get_adaptive_ancient_adjustment(relic_name or opt.get("title", ""))
    if act >= 2 or "DARV" in event_id or "OROBAS" in event_id or "PAEL" in event_id:
        deck = get_current_deck({"player": player}) if player else get_current_deck()
        score += compute_deck_relic_synergy(opt, deck, held_relics=player.get("relics", []), character=character)
    return score


def handle_event(state, api_post_fn=None):
    api_post = api_post_fn or _default_api_post
    event_data = state.get("event", {})
    if event_data.get("in_dialogue"):
        api_post({"action": "advance_dialogue"})
        log("Advanced event dialogue")
        time.sleep(0.6)
        return

    options = event_data.get("options", [])
    if not options:
        time.sleep(0.5)
        return

    proceed_opt = next((o for o in options if o.get("is_proceed")), None)
    if proceed_opt:
        api_post({"action": "choose_event_option", "index": proceed_opt["index"]})
        log("Event: Proceeding")
        time.sleep(0.8)
        return

    unlocked_options = [o for o in options if not o.get("is_locked")]
    if not unlocked_options:
        unlocked_options = options

    is_ancient = event_data.get("is_ancient", False)
    event_id = str(event_data.get("event_id") or event_data.get("id") or "").upper()
    act = run_history.get("act", 1)
    character = run_history.get("character", "")
    player = state.get("player", {})

    if is_ancient or any(a in event_id for a in ["NEOW", "OROBAS", "PAEL", "TEZCATARA", "TANX", "NONUPEIPE", "VAKUU", "DARV"]):
        best_opt = max(unlocked_options, key=lambda o: evaluate_ancient_option(o, event_id, act, character, player))
        choice_name = best_opt.get("relic_name") or best_opt.get("title") or "Unknown"
        run_history["ancient_choice"] = choice_name
        log(f"Ancient Choice ({event_id} Act {act}): Picked '{best_opt.get('title')}' (Relic: {best_opt.get('relic_name')})")
    else:
        recent_events = [e.lower() for e in run_history.get("events", [])[-6:]]
        caution_scale = float(get_macro_param("event_hp_loss_caution_scale", 0.95))
        high_reward_hp_scale = float(get_macro_param("event_high_reward_hp_trade_scale", 0.70))
        card_loss_exchange = float(get_macro_param("card_loss_hp_exchange_rate", 2.50))
        route_context = state.get("route_context") or state.get("map", {}).get("route_lookahead") or run_history.get("route_context", {}) or {}
        deck = get_current_deck(state)
        arch = analyze_deck_archetype(deck, character) if deck else {"total_cards": 10, "attacks": 4, "blocks": 4, "powers": 0, "draw_energy": 0, "synergies": set(), "card_counts": {}}

        # Pre-inspect Slippery Bridge Overcome card if in SLIPPERY_BRIDGE
        bridge_lost_ret_score = None
        if "SLIPPERY_BRIDGE" in event_id:
            for uo in unlocked_options:
                utitle = (uo.get("title") or "").lower()
                udesc = (uo.get("description") or "")
                if "overcome" in utitle or ("lose" in udesc.lower() and "hp" not in udesc.lower()):
                    udesc_low = udesc.lower()
                    matched_c = None
                    for dc in (deck or []):
                        dc_name = (dc.get("name") or "").strip()
                        dc_clean = dc_name.replace("+", "").strip()
                        if dc_clean and dc_clean.lower() in udesc_low:
                            matched_c = dc
                            break
                    if matched_c is not None:
                        bridge_lost_ret_score = evaluate_deck_card_retention(matched_c, deck=deck, character=character, is_transform=False)
                    elif "strike" in udesc_low:
                        bridge_lost_ret_score = -5
                    elif "defend" in udesc_low:
                        bridge_lost_ret_score = 15
                    else:
                        bridge_lost_ret_score = 72
                    break

        def score_event_option(opt):
            title = opt.get("title", "").lower()
            desc = opt.get("description", "").lower()
            hp = int(player.get("hp", 50))
            max_hp = max(1, int(player.get("max_hp", 75)))
            hp_pct = hp / max_hp

            score = 50.0
            if "COLORFUL_PHILOSOPHERS" in event_id:
                combined_opt = f"{title} {desc}"
                if re.search(r"\b(?:green|silent)\b", combined_opt):
                    score += 28
                elif re.search(r"\b(?:red|ironclad)\b", combined_opt):
                    score += 24
                elif re.search(r"\b(?:blue|defect)\b", combined_opt):
                    score += 14
                elif re.search(r"\b(?:gold|orange|yellow|white|regent)\b", combined_opt):
                    score += 4
                elif re.search(r"\b(?:pink|purple|necrobinder)\b", combined_opt):
                    score -= 18

            # === TWO-STAGE ENCHANTMENT MARGINAL GAIN & EVENT MODEL ===
            if "WOOD_CARVINGS" in event_id:
                if any(w in title for w in ["snake", "slither"]):
                    gains = [evaluate_enchant_target_gain(c, "SLITHER", deck=deck, character=character) for c in (deck or [])]
                    max_gain = max(gains) if gains else -500.0
                    if max_gain >= 80:
                        score += 95.0
                    elif max_gain >= 40:
                        score += 50.0
                    else:
                        score -= 100.0  # Prohibit polluting low-cost decks
                elif any(w in title for w in ["bird", "peck"]):
                    score += 28.0
                elif any(w in title for w in ["torus", "toric"]):
                    score += 26.0

            if "SELF_HELP_BOOK" in event_id:
                if "sharp" in title or "sharp" in desc:
                    gains = [evaluate_enchant_target_gain(c, "SHARP", deck=deck, character=character) for c in (deck or [])]
                    score += max(gains) if gains else 0.0
                elif "nimble" in title or "nimble" in desc:
                    gains = [evaluate_enchant_target_gain(c, "NIMBLE", deck=deck, character=character) for c in (deck or [])]
                    score += max(gains) if gains else 0.0
                elif "swift" in title or "swift" in desc:
                    gains = [evaluate_enchant_target_gain(c, "SWIFT", deck=deck, character=character) for c in (deck or [])]
                    score += max(gains) if gains else 0.0

            if "SPIRALING_WHIRLPOOL" in event_id:
                if any(w in title for w in ["observe", "spiral"]):
                    gains = [evaluate_enchant_target_gain(c, "SPIRAL", deck=deck, character=character) for c in (deck or [])]
                    max_spiral = max(gains) if gains else 0.0
                    if hp_pct >= 0.45 or route_context.get("has_rest_ahead"):
                        score += 45.0 + max_spiral * 0.2
                    else:
                        score -= 20.0
                elif any(w in title for w in ["drink", "heal"]):
                    score += 55.0 if hp_pct < 0.45 else 15.0

            if "MORPHIC_GROVE" in event_id:
                gold_cnt = int(player.get("gold", 0))
                if any(w in title for w in ["group", "all gold"]):
                    # Explicit gold opportunity cost: -min(110.0, gold * 0.35)
                    gold_loss_cost = min(110.0, gold_cnt * 0.35)
                    score -= gold_loss_cost
                    if route_context.get("has_shop_ahead"):
                        score -= 35.0
                elif any(w in title for w in ["loner", "max hp"]):
                    score += 35.0

            if "WATERLOGGED_SCRIPTORIUM" in event_id:
                gold_cnt = int(player.get("gold", 0))
                gains = sorted([evaluate_enchant_target_gain(c, "STEADY", deck=deck, character=character) for c in (deck or [])], reverse=True)
                m_ws_cost = re.search(r"(?:pay|lose|spend)\s+(\d+)\s+gold", desc)
                if any(w in title for w in ["bloody ink", "ink", "max hp"]):
                    score += 48.0
                elif any(w in title for w in ["tentacle quill", "quill"]):
                    quill_cost = int(m_ws_cost.group(1)) if m_ws_cost else 65
                    if gold_cnt < quill_cost:
                        score -= 500.0
                    else:
                        steady_gain = (gains[0] if gains else 0.0) - (quill_cost * 0.28)
                        if route_context.get("has_shop_ahead") and (gold_cnt - quill_cost) < 120:
                            steady_gain -= 25.0
                        score += steady_gain
                elif any(w in title for w in ["prickly sponge", "sponge"]):
                    sponge_cost = int(m_ws_cost.group(1)) if m_ws_cost else 155
                    if gold_cnt < sponge_cost:
                        score -= 500.0
                    else:
                        top2_sum = sum(gains[:2]) if len(gains) >= 2 else (gains[0] if gains else 0.0)
                        steady_gain = top2_sum - (sponge_cost * 0.28)
                        if route_context.get("has_shop_ahead") and (gold_cnt - sponge_cost) < 120:
                            steady_gain -= 35.0
                        score += steady_gain

            if "SYMBIOTE" in event_id:
                if any(w in title for w in ["approach", "corrupted"]):
                    gains = [evaluate_enchant_target_gain(c, "CORRUPTED", deck=deck, character=character) for c in (deck or [])]
                    max_gain = max(gains) if gains else 0.0
                    if normalize_char_key(character) != "IRONCLAD" and hp_pct < 0.55:
                        max_gain -= 25.0
                    score += max_gain
                elif any(w in title for w in ["kill with fire", "fire", "transform"]):
                    score += 25.0

            if "FIELD_OF_MAN_SIZED_HOLES" in event_id:
                if any(w in title for w in ["resist", "normality"]):
                    score -= 90.0
                elif any(w in title for w in ["enter", "hole", "perfect_fit"]):
                    gains = [evaluate_enchant_target_gain(c, "PERFECT_FIT", deck=deck, character=character) for c in (deck or [])]
                    score += max(gains) if gains else 0.0

            if "GRAVE_OF_THE_FORGOTTEN" in event_id:
                if any(w in title for w in ["confront", "truth", "soul"]):
                    has_high_exhaust = any(c.get("id", "").upper() in ["APPARITION", "MIRAGE", "FORGOTTEN_RITUAL", "FIEND_FIRE"] for c in (deck or []))
                    if has_high_exhaust and (route_context.get("has_shop_ahead") or hp_pct >= 0.65):
                        score += 65.0
                    else:
                        score -= 65.0
                elif any(w in title for w in ["accept", "forgotten soul"]):
                    score += 42.0

            if "TINKER_TIME" in event_id:
                # Intro step
                if "accept" in title or "create a custom card" in desc:
                    score += 80.0
                # Step 1: Base card selection
                elif "protector" in title or "make a skill" in desc or "create a skill" in desc:
                    score += 85.0
                    if arch.get("draw_energy", 0) < 2 or any(get_card_energy_cost(dc, 1) >= 2 for dc in (deck or [])):
                        score += 20.0
                elif "weapon" in title or "make an attack" in desc or "create an attack" in desc:
                    score += 75.0
                    relic_ids = [str(r.get("id") or r.get("name") if isinstance(r, dict) else r).upper() for r in (player.get("relics") or [])]
                    has_str_synergy = "strength" in arch.get("synergies", set()) or any(k in r for r in relic_ids for k in ["VAJRA", "GIRYA", "RED_SKULL", "SHURIKEN"])
                    if has_str_synergy:
                        score += 28.0
                elif "gadget" in title or "make a power" in desc or "create a power" in desc:
                    score += 68.0
                    if arch.get("powers", 0) >= 3:
                        score += 22.0
                # Step 2: Riders
                # Attack Riders
                elif "violence" in title or "2 additional times" in desc or "3 times" in desc:
                    score += 110.0
                elif "sapping" in title or ("weak" in desc and "vulnerable" in desc):
                    score += 85.0
                elif "choking" in title or "loses 6 hp" in desc:
                    score += (92.0 if arch.get("zero_cost_cards", 0) >= 3 else 70.0)
                # Skill Riders
                elif "wisdom" in title or "draw 3" in desc:
                    score += (120.0 if arch.get("draw_energy", 0) < 2 else 105.0)
                elif "energized" in title or "gain 2" in desc or desc.count("energy_icon") >= 2 or "gain 2 energy" in desc:
                    score += 102.0
                elif "chaos" in title or "random card" in desc:
                    score += 55.0
                # Power Riders
                elif "expertise" in title or ("strength" in desc and "dexterity" in desc):
                    score += 95.0
                elif "curious" in title or "powers cost 1" in desc:
                    score += (105.0 if arch.get("powers", 0) >= 3 else 80.0)
                elif "improvement" in title or "upgrade a random card" in desc:
                    score += 60.0

            if "AMALGAMATOR" in event_id:
                n_strikes = sum(1 for dc in (deck or []) if (str(dc.get("id", "")).upper().startswith("STRIKE_") or str(dc.get("name", "")).replace("+", "").strip() == "Strike") and not dc.get("enchantment"))
                n_defends = sum(1 for dc in (deck or []) if (str(dc.get("id", "")).upper().startswith("DEFEND_") or str(dc.get("name", "")).replace("+", "").strip() == "Defend") and not dc.get("enchantment"))
                relic_ids = [str(r.get("id") or r.get("name") if isinstance(r, dict) else r).upper() for r in (player.get("relics") or [])]
                has_dex_synergy = ("dexterity" in arch.get("synergies", set())) or any(any(k in r for k in ["KUNAI", "ODDLY_SMOOTH_STONE", "FOOTWORK"]) for r in relic_ids) or any("FOOTWORK" in str(dc.get("id", "")).upper() for dc in (deck or []))
                has_strike_dummy = any("STRIKE_DUMMY" in r for r in relic_ids)
                if "combine strikes" in title or "ultimate strike" in desc:
                    score += 30.0 + (n_strikes - n_defends) * 14.0 + (25.0 if has_strike_dummy else 0.0)
                elif "combine defends" in title or "ultimate defend" in desc:
                    score += 30.0 + (n_defends - n_strikes) * 14.0 - (18.0 if has_dex_synergy else 0.0) + (22.0 if arch.get("blocks", 0) <= 4 and not has_dex_synergy else 0.0)

            # Note: "overcome" is intentionally excluded here because Slippery Bridge Overcome loses a card from deck!
            if opt.get("is_proceed") or any(w in title for w in ["leave", "proceed", "exit", "abstain", "extract", "walk away", "ignore", "decline"]):
                score += 14

            if "heal" in desc:
                if hp_pct >= 0.88:
                    score += 0
                else:
                    score += 35 if hp_pct < 0.70 else 15
            if "DENSE_VEGETATION" in event_id and "rest" in title:
                score -= 45
            m_gold_ev = re.search(r"(\d+)\s+gold", desc)
            if m_gold_ev and "lose" not in desc:
                g_amt = int(m_gold_ev.group(1))
                score += min(72.0, max(22.0, g_amt * 0.26))
            elif ("gold" in desc or "gold" in title) and "lose" not in desc:
                score += 32

            grants_relic = (
                "relic" in desc
                or "relic" in title
                or bool(opt.get("relic_name"))
                or any(rk in desc for rk in [
                    "fresnel lens", "chosen cheese", "sword of stone", "dream catcher",
                    "whetstone", "war paint", "reptile trinket", "mr. struggles",
                    "daughter of the wind", "bing bong", "potion belt"
                ])
            )
            if grants_relic:
                score += 48
                if "DOLL_ROOM" in event_id:
                    if "take some time" in title or "2 " in desc:
                        score += 18
                    elif "examine" in title or "3 " in desc or "all " in desc:
                        score += 26 if hp >= 45 else 8

            if "remove" in desc or "transform" in desc or "purge" in desc:
                score += 32
            if "upgrade" in desc or "enchant" in desc:
                score += 26

            is_colorless_choice = ("colorless" in desc or ("BRAIN_LEECH" in event_id and "rip" in title))
            if is_colorless_choice:
                score += 44
            elif "rare card" in desc or "rare cards" in desc:
                score += 28
            elif "random card" in desc and "choose" not in desc:
                # Uncontrolled random card added directly to deck (e.g. Trash Heap: Grab Random Junk) risks deck bloat
                score -= 6
            elif any(w in desc for w in ["card reward", "add a card", "obtain a card", "choose a card", "cards to your deck", "3 card"]):
                score += 22

            if "THE_LEGENDS_WERE_TRUE" in event_id:
                if "nab" in title or "map" in title or "spoils map" in desc:
                    # Spoils Map is a dead-draw unplayable Quest card throughout Act 1!
                    score -= 32 if (hp >= 36 and hp_pct >= 0.50) else 12
                elif "exit" in title or "potion" in desc:
                    score += 18

            if "potion" in desc and "lose" not in desc:
                score += 22
            if "max hp" in desc:
                if "lose" in desc or "reduce" in desc or "-" in desc:
                    if grants_relic and hp_pct > 0.45:
                        # Trading small Max HP for a permanent Relic (e.g., Drowning Beacon: Climb -> Fresnel Lens) is high EV!
                        score -= 18 * high_reward_hp_scale
                    else:
                        score -= (120 if hp_pct <= 0.50 else 45) * caution_scale
                else:
                    score += 24

            if "curse" in desc or "injury" in desc or "regret" in desc or "writhe" in desc or "clumsy" in desc:
                score -= 60

            dmg_match = re.search(r"(?:lose|take|suffer)\s+(\d+)\s+(?:hp|damage|health)", desc)
            dmg_val = int(dmg_match.group(1)) if dmg_match else 0
            is_repeatable_self_harm = any(w in title for w in ["linger", "hold on", "reach deeper", "immerse"])
            is_hp_loss = (
                dmg_val > 0
                or ("lose" in desc and "hp" in desc and "max hp" not in desc)
                or ("take" in desc and "damage" in desc)
                or is_repeatable_self_harm
            )

            # === SLIPPERY BRIDGE DYNAMIC CARD-RETENTION VS. HP EVALUATION ===
            if "SLIPPERY_BRIDGE" in event_id and bridge_lost_ret_score is not None:
                safe_hp_floor = 16 if route_context.get("has_rest_ahead") else 22
                if "overcome" in title:
                    if bridge_lost_ret_score <= 22:
                        # Free removal of a Curse, Status, or basic Strike/Defend!
                        score += 95
                    else:
                        card_val_delta = max(0.0, bridge_lost_ret_score - 15.0)
                        score -= card_val_delta * 0.95
                elif "hold on" in title:
                    est_hold_dmg = dmg_val if dmg_val > 0 else 3
                    if bridge_lost_ret_score <= 22:
                        # Never pay HP to reroll when Overcome already removes a basic Strike/Defend/Curse!
                        score -= 120
                    else:
                        card_val_delta = max(0.0, bridge_lost_ret_score - 15.0)
                        max_willing_dmg = max(4.0, min(9.0, card_val_delta / max(1.0, card_loss_exchange * 3.5)))
                        if (hp - est_hold_dmg) >= safe_hp_floor and est_hold_dmg <= max_willing_dmg:
                            score += 68
                        else:
                            score -= 250
                return score + get_adaptive_event_adjustment(event_id, title)

            if is_hp_loss:
                est_dmg = dmg_val if dmg_val > 0 else (5 if ("BRAIN_LEECH" in event_id and "rip" in title) else (8 if is_repeatable_self_harm else 10))
                is_high_reward_trade = grants_relic or is_colorless_choice or ("max hp" in desc and "gain" in desc) or bool(route_context.get("has_rest_ahead"))
                eff_scale = high_reward_hp_scale if is_high_reward_trade else caution_scale
                safe_floor = 14 if route_context.get("has_rest_ahead") else 18

                if est_dmg >= hp or (hp - est_dmg) <= 10:
                    score -= 9999
                elif hp <= 20 or hp_pct <= 0.32 or (hp - est_dmg) <= safe_floor:
                    score -= 300 * caution_scale
                elif hp_pct <= 0.50 or (hp - est_dmg) <= 25:
                    score -= (42 if is_high_reward_trade else 75) * eff_scale
                else:
                    score -= (18 if is_high_reward_trade else 28) * eff_scale

                if (
                    est_dmg >= 7
                    and hp_pct < 0.72
                    and not is_high_reward_trade
                    and not ("remove" in desc or "transform" in desc or "purge" in desc)
                ):
                    score -= 28 * caution_scale

                if is_repeatable_self_harm:
                    repeat_cnt = sum(1 for e in recent_events if any(w in e for w in ["linger", "immerse", "hold on", "reach deeper"]))
                    score -= repeat_cnt * 25
                    if repeat_cnt >= 2 or hp <= 36 or hp_pct <= 0.52:
                        score -= 300
                    elif "ABYSSAL_BATHS" in event_id and repeat_cnt == 0 and hp >= 48 and hp_pct >= 0.68:
                        score += 28

            score += compute_event_synergy_adjustment(
                opt, event_id, deck=deck, held_relics=player.get("relics", []), player=player, character=character, route_context=route_context
            )
            score += get_adaptive_event_adjustment(event_id, title)
            return score

        best_opt = max(unlocked_options, key=score_event_option)
        log(f"Event Choice ({event_id}): Picked '{best_opt.get('title')}' (HP: {player.get('hp')}/{player.get('max_hp')}, RouteShop={route_context.get('has_shop_ahead')}, RouteRest={route_context.get('has_rest_ahead')})")

        # Record pending enchant type for phase 2 card selection
        b_title = (best_opt.get("title") or "").lower()
        b_desc = (best_opt.get("description") or "").lower()
        b_text = f"{b_title} {b_desc}"
        if "WOOD_CARVINGS" in event_id and any(w in b_title for w in ["snake", "slither"]):
            run_history["pending_enchant_type"] = "SLITHER"
        elif "SELF_HELP_BOOK" in event_id:
            if "sharp" in b_text:
                run_history["pending_enchant_type"] = "SHARP"
            elif "nimble" in b_text:
                run_history["pending_enchant_type"] = "NIMBLE"
            elif "swift" in b_text:
                run_history["pending_enchant_type"] = "SWIFT"
        elif "SPIRALING_WHIRLPOOL" in event_id and any(w in b_title for w in ["observe", "spiral"]):
            run_history["pending_enchant_type"] = "SPIRAL"
        elif "WATERLOGGED_SCRIPTORIUM" in event_id and any(w in b_text for w in ["tentacle", "sponge", "steady", "quill"]):
            run_history["pending_enchant_type"] = "STEADY"
        elif "SYMBIOTE" in event_id and any(w in b_text for w in ["approach", "corrupted"]):
            run_history["pending_enchant_type"] = "CORRUPTED"
        elif "FIELD_OF_MAN_SIZED_HOLES" in event_id and any(w in b_text for w in ["enter", "hole", "perfect_fit", "fit"]):
            run_history["pending_enchant_type"] = "PERFECT_FIT"
        elif "GRAVE_OF_THE_FORGOTTEN" in event_id and any(w in b_text for w in ["confront", "truth", "soul"]):
            run_history["pending_enchant_type"] = "SOULS_POWER"

    run_history["skipped_card_rewards_count"] = 0
    run_history["last_claimed_card_items_count"] = None
    api_post({"action": "choose_event_option", "index": best_opt["index"]})
    run_history["events"].append(best_opt.get("title", "EventOption"))
    time.sleep(0.8)


def handle_bundle_select(state, api_post_fn=None):
    api_post = api_post_fn or _default_api_post
    bundle_data = state.get("bundle_select", {})
    if bundle_data.get("preview_showing") or bundle_data.get("can_confirm"):
        res = api_post({"action": "confirm_bundle_selection"})
        log(f"Confirmed bundle selection -> {res.get('status')}")
        time.sleep(1.0)
        return

    bundles = bundle_data.get("bundles", [])
    if not bundles:
        api_post({"action": "proceed"})
        time.sleep(0.8)
        return

    player = state.get("player", {})
    character = player.get("character", run_history.get("character", ""))
    deck = get_current_deck(state)

    cur_deck_len = len(deck) if deck else 10
    if cur_deck_len <= 15:
        skip_thresh = 48.0
    elif cur_deck_len <= 22:
        skip_thresh = 54.0
    elif cur_deck_len <= 30:
        skip_thresh = 60.0
    else:
        skip_thresh = 66.0

    def score_bundle(b):
        bcards = b.get("cards", [])
        if not bcards:
            return -999.0
        baseline = skip_thresh - 8.0
        return sum(max(-60.0, evaluate_card(c, deck=deck, character=character, player=player)) - baseline for c in bcards)

    best_bundle = max(bundles, key=score_bundle)
    b_idx = best_bundle.get("index", 0)
    card_names = [c.get("name", "Card") for c in best_bundle.get("cards", [])]
    log(f"Selected card bundle {b_idx}: {', '.join(card_names)}")
    api_post({"action": "select_bundle", "index": b_idx})
    time.sleep(0.6)
    res2 = api_post({"action": "confirm_bundle_selection"})
    log(f"Confirmed bundle {b_idx} -> {res2.get('status')}")
    for c in best_bundle.get("cards", []):
        run_history["picked_cards"].append(c.get("name", "Card"))
        run_history["tracked_deck"].append(c)
    time.sleep(1.0)


def combat_card_select_score(c, state, deck=None, character="", is_to_draw_pile=False):
    """战斗内从弃牌堆/抽牌堆/药水奖励中选牌：按本回合剩余能量能否打出、斩杀价值与实际伤害/格挡打分，且绝不触发同名卡重复惩罚！"""
    last_combat = run_history.get("last_combat_state", {}) or {}
    player = state.get("player") or last_combat.get("player") or {}
    battle = state.get("battle") or last_combat.get("battle") or {}
    energy = int(player.get("energy") if player.get("energy") is not None else last_combat.get("energy", 0))
    hand = player.get("hand") or last_combat.get("hand") or []
    alive_enemies = [e for e in (battle.get("enemies") or []) if e.get("hp", 0) > 0]
    orbs = player.get("orbs") or last_combat.get("orbs") or []
    round_num = int(battle.get("round", 1))
    stars = int(player.get("stars") if player.get("stars") is not None else last_combat.get("stars", 0))
    unblocked = int(state.get("unblocked") if state.get("unblocked") is not None else last_combat.get("unblocked", 0))

    cid = c.get("id", "").upper().replace("CARD.", "").strip()
    cname = c.get("name", "")
    ctype = c.get("type", "")
    c_cost = get_card_energy_cost(c, energy)
    s_cost = get_card_star_cost(c)
    desc = (c.get("description") or "").lower()
    replay_mult = 1 + get_card_replay_count(c)

    if ctype in ["Status", "Curse", "Quest"] or any(w in cid for w in STATUS_AND_CURSE_IDS) or "SPOILS_MAP" in cid:
        return -2000

    if is_to_draw_pile:
        if (cid.startswith("STRIKE_") or cname.replace("+", "").strip() == "Strike") and replay_mult == 1:
            return -300
        if (cid.startswith("DEFEND_") or cname.replace("+", "").strip() == "Defend") and replay_mult == 1:
            return -200 if unblocked == 0 else 15
        # Pass deck=[] so cards already in our deck NEVER suffer draft duplicate penalties when retrieved by Headbutt!
        return evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False) + (15 if c.get("is_upgraded") else 0) + get_card_enchantment_bonus(c)

    score = 0.0
    can_afford_now = (c_cost <= energy and s_cost <= stars)
    if not can_afford_now and "retain" not in desc:
        # Cannot play this card this turn! Still rank by intrinsic card quality (without duplicate penalty) so if all choices cost > energy, we pick the best card rather than Strike!
        base_q = evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False)
        if cid.startswith("STRIKE_") and replay_mult == 1:
            base_q = 5
        elif cid.startswith("DEFEND_") and replay_mult == 1:
            base_q = 12
        return -400 + base_q * 0.5

    fetch_played = any(
        x.get("index") != c.get("index") and x.get("id", "").upper() == "FETCH"
        for x in (player.get("discard_pile", []) or [])
    )
    if cid == "FETCH" and fetch_played:
        score -= 60

    if cid == "COLOSSUS" and not any(
        any("VULNERABLE" in str(st.get("id", "")).upper() for st in (en.get("status") or en.get("statuses") or en.get("powers") or []))
        for en in alive_enemies
    ):
        score -= 45

    if alive_enemies and can_afford_now:
        hand_plus = list(hand) + [c]
        is_lethal_any = False
        lethal_dmg = 0
        for e in alive_enemies:
            is_l, _, dmg, _, _ = solve_lethal_knapsack(
                hand_plus, energy, stars, e, orbs=orbs, alive_enemy_count=len(alive_enemies),
                alive_enemies=alive_enemies, player=player, round_num=round_num, allow_post_attack_doom=False,
            )
            if is_l:
                is_lethal_any = True
                lethal_dmg = max(lethal_dmg, dmg)
        if is_lethal_any:
            return 2000 + lethal_dmg

    dmg = 0
    for e in (alive_enemies or [None]):
        dmg = max(dmg, estimate_card_damage(c, current_energy=energy, enemy=e, player=player))
    blk = estimate_card_block(c, current_energy=energy, player=player)
    intrinsic = evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False) * 0.35
    if cid.startswith("STRIKE_") and replay_mult == 1:
        intrinsic = 2.0
    elif cid.startswith("DEFEND_") and replay_mult == 1:
        intrinsic = 4.0

    w_blk = 4.2 if unblocked > 0 else 2.0
    score += dmg * 3.5 + blk * w_blk + intrinsic + get_card_enchantment_bonus(c) * 0.5
    return score


def handle_card_select(state, api_post_fn=None):
    api_post = api_post_fn or _default_api_post
    card_select = state.get("card_select", {})
    cards = card_select.get("cards", [])
    if not cards:
        api_post({"action": "confirm_selection"})
        time.sleep(0.5)
        return

    prompt = (card_select.get("prompt") or "").lower()
    is_to_draw_pile = ("draw pile" in prompt and "from your draw pile" not in prompt) or ("on top of" in prompt)
    screen_type = (card_select.get("screen_type") or "").lower()
    selected_cards = card_select.get("selected_cards") or []
    selected_indices = {c.get("index") if isinstance(c, dict) else c for c in selected_cards}
    if not selected_indices and card_select.get("selected_indices"):
        selected_indices = set(card_select.get("selected_indices"))

    target_count = int(card_select.get("target_count") or 1)
    match = re.search(r"(?:choose|select)\s+(\d+)", prompt)
    if match:
        target_count = int(match.group(1))

    unselected = [c for c in cards if c.get("index") not in selected_indices]
    can_confirm = bool(card_select.get("can_confirm"))

    if not unselected or (can_confirm and len(selected_indices) >= target_count):
        api_post({"action": "confirm_selection"})
        log("Confirmed card selection")
        run_history["pending_enchant_type"] = None
        time.sleep(0.8)
        return

    player = state.get("player", {}) or {}
    deck = get_current_deck(state)
    character = player.get("character", run_history.get("character", ""))

    # Special case: "up to N" cards selection (e.g., Purity, remove up to 3 cards; Claws transform up to 6 cards)
    is_up_to = ("up to" in prompt or "up to" in screen_type)
    if can_confirm and is_up_to and len(selected_indices) >= 1:
        if any(w in prompt for w in ["exhaust", "remove", "purge"]) or screen_type in ["exhaust", "remove", "purge"]:
            worth_removing = any(
                c.get("type") in ["Status", "Curse"]
                or str(c.get("id", "")).upper() in STATUS_AND_CURSE_IDS
                or str(c.get("id", "")).upper().startswith("STRIKE_")
                or str(c.get("id", "")).upper().startswith("DEFEND_")
                for c in unselected
            )
            if not worth_removing:
                api_post({"action": "confirm_selection"})
                log("Confirmed card selection early (no more junk to remove/exhaust)")
                run_history["pending_enchant_type"] = None
                time.sleep(0.8)
                return
        elif any(w in prompt for w in ["transform", "turn ", "maul"]) or screen_type == "transform":
            worth_transforming = any(
                evaluate_deck_card_retention(c, deck=deck, character=character, is_transform=True) < 42.0
                for c in unselected
            )
            if not worth_transforming:
                api_post({"action": "confirm_selection"})
                log("Confirmed card selection early (no more low-retention junk to transform)")
                run_history["pending_enchant_type"] = None
                time.sleep(0.8)
                return

    # Early stop guard for "any number" / "sea glass" / optional additive selection (E.1)
    if can_confirm and ("any number" in prompt or "sea glass" in prompt or (is_up_to and any(w in prompt for w in ["add", "choose", "obtain"]))):
        if unselected:
            best_c = max(unselected, key=lambda c: evaluate_card(c, deck=deck, character=character, player=player))
            best_sc = evaluate_card(best_c, deck=deck, character=character, player=player)
            if best_sc < 62.0:
                api_post({"action": "confirm_selection"})
                log(f"Confirmed card selection early (best candidate {best_c.get('name')} score {best_sc} < 62.0)")
                run_history["pending_enchant_type"] = None
                time.sleep(0.8)
                return

    is_in_combat = (
        bool(state.get("battle"))
        or bool(player.get("hand"))
        or bool(player.get("draw_pile"))
        or bool(player.get("discard_pile"))
        or any(w in prompt for w in ["hand", "draw pile", "discard pile", "exhaust pile", "this turn"])
    )

    if "upgrade" in prompt or "smith" in prompt or screen_type == "upgrade":
        unselected_upg = [c for c in unselected if not c.get("is_upgraded")]
        pool = unselected_upg if unselected_upg else unselected
        best_card = max(pool, key=lambda c: evaluate_card_upgrade(c, deck=deck, character=character))
        upg_score = evaluate_card_upgrade(best_card, deck=deck, character=character)
        api_post({"action": "select_card", "index": best_card["index"]})
        log(f"Selected card to upgrade: {best_card.get('name')} (upgrade score {upg_score:.1f})")
        time.sleep(0.4)
    elif any(w in prompt for w in ["exhaust", "recycle"]) or screen_type == "exhaust":
        # Combat draw/discard pile Exhaust (e.g. Cleanse): exhaust Statuses/Curses/Spoils Map/unenchanted Strikes FIRST, NEVER Reaper Form!
        def combat_exhaust_priority(c):
            ctype = c.get("type", "")
            cid = c.get("id", "").upper().replace("CARD.", "").strip()
            cname = c.get("name", "").replace("+", "").strip()
            if ctype in ["Status", "Curse"] or any(w in cid for w in STATUS_AND_CURSE_IDS):
                return -2000
            if ctype == "Quest" or "SPOILS_MAP" in cid:
                return -1500
            enc_b = get_card_enchantment_bonus(c)
            rep_c = get_card_replay_count(c)
            if cid.startswith("STRIKE_") or cname == "Strike":
                return (-300 if not c.get("is_upgraded") else -180) + enc_b + rep_c * 140
            if cid.startswith("DEFEND_") or cname == "Defend":
                return (-200 if not c.get("is_upgraded") else -90) + enc_b + rep_c * 140
            return evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False) + enc_b + rep_c * 140

        target_card = min(unselected, key=combat_exhaust_priority)
        ex_score = combat_exhaust_priority(target_card)
        api_post({"action": "select_card", "index": target_card["index"]})
        log(f"Selected card to exhaust: {target_card.get('name')} (exhaust priority {ex_score:.1f})")
        time.sleep(0.4)
    elif any(w in prompt for w in ["remove", "purge", "transform", "turn ", "replace", "sacrifice", "combine"]) or screen_type in ["transform", "remove", "purge", "combine"]:
        is_transform = ("transform" in prompt or "turn " in prompt or "maul" in prompt or screen_type == "transform")
        if "maul" in prompt:
            def _maul_transform_key(c):
                ret = evaluate_deck_card_retention(c, deck=deck, character=character, is_transform=True)
                cid_up = str(c.get("id", "")).upper()
                cname_clean = str(c.get("name", "")).replace("+", "").strip()
                is_upg = bool(c.get("is_upgraded")) or "+" in str(c.get("name", ""))
                if ret < 42.0 and (cid_up.startswith("STRIKE_") or cname_clean == "Strike") and is_upg:
                    return ret - 35.0
                return ret
            target_card = min(unselected, key=_maul_transform_key)
        else:
            target_card = min(
                unselected,
                key=lambda c: evaluate_deck_card_retention(c, deck=deck, character=character, is_transform=is_transform),
            )
        ret_score = evaluate_deck_card_retention(target_card, deck=deck, character=character, is_transform=is_transform)
        api_post({"action": "select_card", "index": target_card["index"]})
        log(f"Selected card to {'transform' if is_transform else 'remove'}: {target_card.get('name')} (retention score {ret_score})")
        # Sync removal with tracked_deck (C.3)
        t_deck = run_history.get("tracked_deck", [])
        tgt_cid = str(target_card.get("id", "")).upper()
        tgt_name = target_card.get("name", "")
        for idx_d, dc in enumerate(t_deck):
            if str(dc.get("id", "")).upper() == tgt_cid or dc.get("name") == tgt_name:
                t_deck.pop(idx_d)
                break
        time.sleep(0.4)
    elif "enchant" in prompt or "spiral" in prompt or "steady" in prompt or "instinct" in prompt or "goopy" in prompt or screen_type == "enchant" or run_history.get("pending_enchant_type"):
        enchant_type = run_history.get("pending_enchant_type")
        if not enchant_type:
            p_up = prompt.upper()
            for et in ["SLITHER", "SHARP", "NIMBLE", "SWIFT", "SPIRAL", "STEADY", "CORRUPTED", "PERFECT_FIT", "SOULS_POWER", "INSTINCT", "GOOPY"]:
                if et in p_up:
                    enchant_type = et
                    break
        best_card = max(
            unselected,
            key=lambda c: evaluate_enchant_target_gain(c, enchant_type or "GENERAL", deck=deck, character=character),
        )
        api_post({"action": "select_card", "index": best_card["index"]})
        log(f"Selected card to enchant with {enchant_type}: {best_card.get('name')}")
        time.sleep(0.4)
    elif "retain" in prompt:
        best_card = max(unselected, key=lambda c: evaluate_retain_target(c, deck=deck, character=character, state=state))
        api_post({"action": "select_card", "index": best_card["index"]})
        log(f"Selected card for Retain: {best_card.get('name')}")
        time.sleep(0.4)
    else:
        if is_in_combat:
            best_card = max(unselected, key=lambda c: combat_card_select_score(c, state, deck=deck, character=character, is_to_draw_pile=is_to_draw_pile))
            log(f"Selected card (combat): {best_card.get('name')}")
        else:
            best_card = max(unselected, key=lambda c: evaluate_card(c, deck=deck, character=character))
            if not any(w in prompt for w in ["deck", "enchant", "upgrade"]):
                run_history["tracked_deck"].append(best_card)
            log(f"Selected card: {best_card.get('name')}")
        api_post({"action": "select_card", "index": best_card["index"]})
        time.sleep(0.4)
    if screen_type != "choose" and len(selected_indices) + 1 >= target_count:
        api_post({"action": "confirm_selection"})
        log("Confirmed card selection")
        run_history["pending_enchant_type"] = None
        time.sleep(0.8)


def handle_hand_select(state, api_post_fn=None):
    api_post = api_post_fn or _default_api_post
    hand_select = state.get("hand_select", {})
    cards = hand_select.get("cards", [])
    prompt = (hand_select.get("prompt") or "").lower()
    mode = (hand_select.get("mode") or "").lower()
    selected_cards = hand_select.get("selected_cards") or []
    can_confirm = hand_select.get("can_confirm", False)

    if can_confirm and (selected_cards or mode == "upgrade_select"):
        api_post({"action": "combat_confirm_selection"})
        log("Confirmed hand selection")
        time.sleep(0.5)
        return

    if cards:
        deck = get_current_deck(state)
        character = state.get("player", {}).get("character", run_history.get("character", ""))
        if mode == "upgrade_select" or "upgrade" in prompt:
            unupgraded = [c for c in cards if not c.get("is_upgraded")]
            pool = unupgraded if unupgraded else cards
            target = max(pool, key=lambda c: evaluate_card_upgrade(c, deck=deck, character=character))
        elif any(w in prompt for w in ["exhaust", "discard", "recycle", "put", "transform", "turn ", "replace"]) or "transform" in mode:
            is_discard = "discard" in prompt

            battle = state.get("battle", {})
            player_st = state.get("player", {})
            incoming_now = 0
            for e in (battle.get("enemies") or []):
                if e.get("hp", 0) > 0:
                    for intent in e.get("intents", []):
                        itype = str(intent.get("type", ""))
                        label = str(intent.get("label", ""))
                        if ("attack" in itype.lower() or "blow" in itype.lower()) and any(ch.isdigit() for ch in label):
                            try:
                                if "x" in label:
                                    base, mult = label.split("x")
                                    incoming_now += int(base) * int(mult)
                                else:
                                    incoming_now += int(label)
                            except Exception:
                                incoming_now += 6
            facing_damage = incoming_now > (player_st.get("block", 0) or 0)

            def discard_priority(c):
                ctype = c.get("type", "")
                cid = c.get("id", "").upper()
                cname = c.get("name", "")
                cdesc = (c.get("description") or "").lower()
                kw_names = [str(k.get("name", "")).lower() for k in (c.get("keywords") or []) if isinstance(k, dict)]
                is_upg = bool(c.get("is_upgraded") or cname.endswith("+"))
                enc_bonus = get_card_enchantment_bonus(c)
                replay_cnt = get_card_replay_count(c)
                replay_protect = replay_cnt * 150.0 + enc_bonus

                # BEGONE! / transform 保护：优先变形自残/诅咒/状态牌，其次未升级基础 Strike/Defend 和低价值牌，严禁变形高分主力卡或附魔/Replay卡
                if "transform" in prompt or "transform" in mode:
                    if ctype in ["Status", "Curse"] or cid in ["BECKON", "TOXIC", "BURN", "DECAY", "REGRET", "INFECTION", "WITHER", "SHAME", "PARASITE", "PAIN", "NORMALITY"] or any(w in cid for w in STATUS_AND_CURSE_IDS):
                        return -5000
                    ec = evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False) + replay_protect
                    if ec >= 70 or replay_cnt > 0:
                        return ec + 300
                    if cid.startswith("STRIKE_") or cname.replace("+", "").strip() == "Strike":
                        return (-300 if not is_upg else -180) + replay_protect
                    if cid.startswith("DEFEND_") or cname.replace("+", "").strip() == "Defend":
                        return (-240 if facing_damage else -200) + replay_protect
                    return ec

                # 1. End-of-turn self-harm status cards (BECKON, TOXIC, BURN, DECAY, REGRET):
                # When hp <= 12, prioritize above Sly (-5000) with -5500; otherwise -4500 (just after Sly)
                if cid in ["BECKON", "TOXIC", "BURN", "DECAY", "REGRET", "INFECTION", "WITHER"] or (
                    ctype in ["Status", "Curse"] and any(w in cdesc for w in ["take ", "lose hp", "damage at the end of your turn"])
                ):
                    player_hp = state.get("player", {}).get("hp", 50)
                    return -5500 if player_hp <= 12 else -4500

                # 2. Sly / discard-triggered cards: ALWAYS discard first when discarding!
                if is_discard and (
                    "sly" in kw_names
                    or "sly." in cdesc
                    or cid in ["REFLEX", "TACTICIAN", "ABRASIVE", "UNTOUCHABLE", "RICOCHET", "FLICK_FLACK"]
                ):
                    return -5000
                # 3. Never discard Ethereal Curses/Statuses (like Ascender's Bane / Dazed / Clumsy) into the Discard Pile!
                #    Conversely, when EXHAUSTING (not is_discard), gladly exhaust them first!
                if "ASCENDERS_BANE" in cid or ("ethereal" in cdesc and ctype in ["Status", "Curse"]):
                    return 500 if is_discard else -1500
                if ctype in ["Status", "Curse"] or any(w in cid for w in STATUS_AND_CURSE_IDS):
                    return -1000
                if ctype == "Quest" or "SPOILS_MAP" in cid:
                    return -600
                # 4. Protect Replay / Enchanted starter cards so Replay Defend/Strike is NEVER discarded/exhausted as fodder!
                if cid.startswith("STRIKE_") or cname.replace("+", "").strip() == "Strike":
                    if replay_cnt > 0 or enc_bonus > 0:
                        return (80 if is_upg else 65) + replay_protect
                    return -220 if not is_upg else -140
                if cid.startswith("DEFEND_") or cname.replace("+", "").strip() == "Defend":
                    if replay_cnt > 0 or enc_bonus > 0:
                        return (95 if is_upg else 80) + replay_protect + (30 if facing_damage else 0)
                    base = -160 if not is_upg else -60
                    if facing_damage:
                        base += 40
                    return base
                return evaluate_card(c, deck=deck, character=character, include_duplicate_penalty=False) + replay_protect

            target = min(cards, key=discard_priority)
        elif "retain" in prompt:
            target = max(cards, key=lambda c: evaluate_retain_target(c, deck=deck, character=character, state=state))
        else:
            target = max(cards, key=lambda c: evaluate_card(c, deck=deck, character=character))

        idx = target.get("index", 0)
        api_post({"action": "combat_select_card", "card_index": idx})
        log(f"Hand select ({prompt or mode}): picked {target.get('name')} (idx {idx})")
        time.sleep(0.4)

    api_post({"action": "combat_confirm_selection"})
    log("Confirmed hand selection")
    time.sleep(0.5)


def handle_relic_select(state, api_post_fn=None):
    api_post = api_post_fn or _default_api_post
    relic_select = state.get("relic_select", {})
    relics = relic_select.get("relics", [])
    if not relics:
        api_post({"action": "skip_relic_selection"})
        time.sleep(0.8)
        return
    player = state.get("player", {})
    act = run_history.get("act", 1)
    character = run_history.get("character", "")
    best_relic = max(
        relics,
        key=lambda r: evaluate_ancient_option(
            {"relic_name": r.get("id") or r.get("name", ""), "title": r.get("name", ""), "description": r.get("description", "")},
            "DARV",
            act,
            character,
            player,
        ),
    )
    idx = best_relic.get("index", 0)
    res = api_post({"action": "select_relic", "index": idx})
    log(f"Selected Boss relic: {best_relic.get('name')} (idx {idx}) -> {res.get('status')}")
    time.sleep(1.0)


def handle_crystal_sphere(state, api_post_fn=None):
    api_post = api_post_fn or _default_api_post
    cs = state.get("crystal_sphere", {})
    clickable = cs.get("clickable_cells", [])
    if cs.get("can_proceed") or not clickable:
        api_post({"action": "crystal_sphere_proceed"})
        log("Crystal Sphere: proceeding")
        time.sleep(0.8)
        return
    mid_x = cs.get("grid_width", 5) / 2.0
    mid_y = cs.get("grid_height", 5) / 2.0
    cell = min(clickable, key=lambda c: abs(c.get("x", 0) - mid_x) + abs(c.get("y", 0) - mid_y))
    api_post({"action": "crystal_sphere_click_cell", "x": cell["x"], "y": cell["y"]})
    log(f"Crystal Sphere: clicked cell ({cell['x']}, {cell['y']})")
    time.sleep(0.5)
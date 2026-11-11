import time
import re
from ..config import STATUS_AND_CURSE_IDS
from ..state import log, api_post as _default_api_post, run_history, get_current_deck
from ..cards import evaluate_card, evaluate_potion_quality, evaluate_deck_card_retention
from ..adaptive import get_macro_param, compute_deck_relic_synergy


def handle_map(state, api_post_fn=None):
    api_post = api_post_fn or _default_api_post
    map_data = state.get("map", {})
    boss_info = map_data.get("boss") or {}
    boss_id = str(boss_info.get("id", "")).upper()
    if boss_id:
        run_history["act_boss"] = boss_id

    next_options = map_data.get("next_options", [])
    if not next_options:
        log("No next options on map!")
        time.sleep(1)
        return

    run_history["skipped_card_on_floor"] = -1
    run_history["skipped_card_rewards_count"] = 0
    run_history["last_claimed_card_items_count"] = None
    run_history["rerolled_pack_sigs"] = []
    run_history["sacrificed_pack_sigs"] = []
    run_history["last_combat_state"] = {}
    player = state.get("player", {})
    hp = player.get("hp", 50)
    max_hp = max(1, player.get("max_hp", 75))
    hp_pct = hp / max_hp
    gold = player.get("gold", 0)
    current_floor = run_history["floor"]
    act_num = state.get("run", {}).get("act", run_history.get("act", 1))
    deck_power = len(run_history.get("picked_cards", []))
    character = player.get("character", run_history.get("character", ""))
    potions = player.get("potions", [])
    good_potions = sum(1 for p in potions if evaluate_potion_quality(p, character) >= 48)

    deck = get_current_deck(state)
    has_removable_curse = any(
        evaluate_deck_card_retention(c, deck=deck, character=character, is_transform=False) <= -500
        for c in deck
    )
    elite_min_hp_pct = float(get_macro_param("elite_min_hp_pct", 0.72))
    elite_min_deck_power = int(get_macro_param("elite_min_deck_power", 3))
    rest_hp_thresh = float(get_macro_param("rest_hp_threshold", 0.48))
    shop_hungry_gold = int(get_macro_param("shop_hungry_gold_threshold", 115))

    ready_for_elite = (hp_pct >= elite_min_hp_pct and (deck_power >= elite_min_deck_power or good_potions >= 1))
    is_underdocks = any(k in boss_id for k in ["WATERFALL", "FYSH", "LAGAVULIN"])
    act_biome = "UNDERDOCKS" if is_underdocks else "OVERGROWTH"
    node_lookup = {}
    nodes = map_data.get("nodes", [])
    for nd in nodes:
        c, r = nd.get("col"), nd.get("row")
        if c is not None and r is not None:
            node_lookup[(c, r)] = nd

    # Identify connected children of current_position to avoid wasting Winged Boots charges
    curr_pos = map_data.get("current_position") or {}
    curr_col, curr_row = curr_pos.get("col"), curr_pos.get("row")
    connected_coords = set()
    if curr_col is not None and curr_row is not None and (curr_col, curr_row) in node_lookup:
        for ch in node_lookup[(curr_col, curr_row)].get("children", []):
            if isinstance(ch, (list, tuple)) and len(ch) >= 2:
                connected_coords.add((ch[0], ch[1]))

    winged_charges = 0
    for rel in player.get("relics", []):
        if "WINGED_BOOTS" in str(rel.get("id", "")).upper():
            winged_charges = rel.get("counter") or 0

    def base_node_score(ntype, row_val, is_lookahead=False):
        if ntype == "Boss":
            return 0 if is_lookahead else 1000
        if ntype == "RestSite":
            if hp <= 22 or hp_pct <= 0.35:
                return 260
            return 140 if hp_pct < rest_hp_thresh else 98
        if ntype == "Shop":
            # Shop is a 0-damage combat-avoidance floor, Curse purge stop, potion stop, and early deck-power spike!
            safety_bonus = 35 if hp_pct < 0.58 else (18 if hp_pct < 0.70 else 0)
            hungry_bonus = 18 if (gold >= shop_hungry_gold and deck_power <= 3 and not is_lookahead) else 0
            curse_purge_bonus = 50 if (has_removable_curse and gold >= 80) else 0
            if gold >= 200:
                return 105 + safety_bonus + hungry_bonus + curse_purge_bonus
            if gold >= 140:
                return 88 + safety_bonus + hungry_bonus + curse_purge_bonus
            if gold >= 95:
                return 70 + safety_bonus + hungry_bonus + curse_purge_bonus
            if gold >= 50:
                return 55 + safety_bonus + curse_purge_bonus
            return 68 if hp_pct < 0.55 else 20
        if ntype == "Treasure":
            return 85
        if ntype == "Elite":
            if is_lookahead:
                return 35 if ready_for_elite else (-45 if hp_pct >= 0.65 else -95)
            if row_val <= 5 or hp_pct < (elite_min_hp_pct - 0.04) or not ready_for_elite:
                return -180
            if row_val >= 13 and (hp_pct < 0.82 or deck_power < 5):
                return -90
            return 92 if (hp_pct >= 0.80 and good_potions >= 1) else 76
        if ntype == "Unknown":
            if row_val <= 2:
                return 54
            biome_adj = -6 if is_underdocks else 8
            if hp_pct < 0.58:
                return 84 + biome_adj
            if hp_pct < 0.75:
                return 68 + biome_adj
            return 62 + biome_adj
        if ntype == "Monster":
            if row_val <= 2:
                return 72
            dev_bonus = 12 if (deck_power < 3 and row_val <= 7 and hp_pct >= 0.65) else 0
            if hp_pct < 0.52:
                return 25
            if hp_pct < 0.70:
                return 48 + dev_bonus
            return 58 + dev_bonus
        return 10

    memo_path = {}
    memo_min_elites = {}

    def min_elites_to_boss(col, row, depth=0):
        if depth >= 25 or (col, row) not in node_lookup:
            return 0
        if (col, row) in memo_min_elites:
            return memo_min_elites[(col, row)]
        nd = node_lookup[(col, row)]
        self_elite = 1 if nd.get("type") == "Elite" else 0
        children = nd.get("children", [])
        if not children:
            memo_min_elites[(col, row)] = self_elite
            return self_elite
        child_mins = []
        for ch in children:
            if isinstance(ch, (list, tuple)) and len(ch) >= 2:
                child_mins.append(min_elites_to_boss(ch[0], ch[1], depth + 1))
        res = self_elite + (min(child_mins) if child_mins else 0)
        memo_min_elites[(col, row)] = res
        return res

    def future_path_score(col, row, depth=0):
        if depth >= 22 or (col, row) not in node_lookup:
            return 0.0
        if (col, row) in memo_path:
            return memo_path[(col, row)]
        nd = node_lookup[(col, row)]
        children = nd.get("children", [])
        if not children:
            memo_path[(col, row)] = 0.0
            return 0.0

        child_types = []
        best_child_val = -999.0
        for ch in children:
            if isinstance(ch, (list, tuple)) and len(ch) >= 2:
                cc, cr = ch[0], ch[1]
                cnode = node_lookup.get((cc, cr))
                ctype = cnode.get("type", "") if cnode else ""
                child_types.append(ctype)
                campfire_bonus = 32.0 if ctype == "RestSite" else (26.0 if (ctype == "Shop" and has_removable_curse and gold >= 75) else 0.0)
                step_val = (base_node_score(ctype, cr, is_lookahead=True) * 0.30) + campfire_bonus + (0.88 * future_path_score(cc, cr, depth + 1))
                if step_val > best_child_val:
                    best_child_val = step_val

        res_val = best_child_val if best_child_val > -900 else 0.0
        if child_types and all(t == "Elite" for t in child_types):
            res_val -= 140.0 if not ready_for_elite else 35.0
        if nd.get("type") == "Monster" and child_types and all(t == "Monster" for t in child_types):
            res_val -= 18.0

        memo_path[(col, row)] = res_val
        return res_val

    def score_node(opt):
        ntype = opt.get("type", "")
        col = opt.get("col", 0)
        row = opt.get("row", current_floor)
        immediate = base_node_score(ntype, row, is_lookahead=False)
        lookahead = future_path_score(col, row, 0)

        forced_elites = min_elites_to_boss(col, row, 0)
        # If we are critically low HP and this node IS a RestSite, healing +30% Max HP first is mandatory to survive!
        is_critical_rest = (ntype == "RestSite" and (hp <= 24 or hp_pct <= 0.36))
        if forced_elites > 0 and not is_critical_rest:
            if hp_pct < 0.65:
                immediate -= 180 * forced_elites
            elif not ready_for_elite:
                immediate -= 75 * forced_elites
            elif forced_elites >= 2:
                immediate -= 65 * (forced_elites - 1)

        leads = opt.get("leads_to", [])
        if leads and all(l.get("type") == "Elite" for l in leads) and not is_critical_rest:
            immediate -= 150 if not ready_for_elite else 30
        if curr_pos.get("type") == "Monster" and ntype == "Monster" and leads and all(l.get("type") == "Monster" for l in leads):
            immediate -= 22

        if connected_coords and (col, row) not in connected_coords:
            immediate -= 85 if winged_charges <= 1 else 55

        return int(immediate + lookahead)

    best_opt = max(next_options, key=score_node)
    idx = best_opt.get("index", 0)
    leads = best_opt.get("leads_to", [])
    run_history["next_node_forced_elite"] = bool(leads and all(l.get("type") == "Elite" for l in leads))
    run_history["next_node_is_boss"] = bool(leads and any(l.get("type") == "Boss" for l in leads))

    # Compute 1..3 floor route lookahead from the chosen node so Event decisions know if a Shop or RestSite is ahead!
    def _min_type_dist(start_col, start_row, target_type, max_steps=3):
        frontier = [(start_col, start_row, 0)]
        seen = {(start_col, start_row)}
        while frontier:
            cc, cr, dist = frontier.pop(0)
            if dist >= max_steps:
                continue
            nd = node_lookup.get((cc, cr))
            if not nd:
                continue
            for ch in nd.get("children", []):
                if isinstance(ch, (list, tuple)) and len(ch) >= 2:
                    nc, nr = ch[0], ch[1]
                    cnode = node_lookup.get((nc, nr))
                    if cnode and cnode.get("type") == target_type:
                        return dist + 1
                    if (nc, nr) not in seen:
                        seen.add((nc, nr))
                        frontier.append((nc, nr, dist + 1))
        return 99

    b_col, b_row = best_opt.get("col", 0), best_opt.get("row", current_floor)
    shop_dist = _min_type_dist(b_col, b_row, "Shop", max_steps=3)
    rest_dist = _min_type_dist(b_col, b_row, "RestSite", max_steps=2)
    if shop_dist == 99 and any(l.get("type") == "Shop" for l in leads):
        shop_dist = 1
    if rest_dist == 99 and any(l.get("type") == "RestSite" for l in leads):
        rest_dist = 1
    run_history["route_context"] = {
        "has_shop_ahead": shop_dist <= 3,
        "has_rest_ahead": rest_dist <= 2,
        "shop_distance": shop_dist,
        "rest_distance": rest_dist,
    }
    opts_str = ", ".join([f"{o.get('type')}({o.get('col')},{o.get('row')}): {score_node(o)}" for o in next_options])
    log(f"Map decision [{act_biome}->{boss_id or 'BOSS'}]: picked {best_opt.get('type')} at ({best_opt.get('col')},{best_opt.get('row')}) [Score {score_node(best_opt)}, MinElites={min_elites_to_boss(best_opt.get('col',0), best_opt.get('row',0))}]. Available: [{opts_str}], HP: {hp}/{max_hp}, Gold: {gold}")
    res = api_post({"action": "choose_map_node", "index": idx})
    log(f"Traveled to node {best_opt.get('type')} at ({best_opt.get('col')},{best_opt.get('row')}) -> {res.get('status')}")
    time.sleep(1.0)


def handle_rest_site(state, api_post_fn=None):
    api_post = api_post_fn or _default_api_post
    rest_data = state.get("rest_site", {})
    if rest_data.get("can_proceed"):
        res = api_post({"action": "proceed"})
        log(f"Proceeding from campfire -> {res.get('status')}")
        time.sleep(1.0)
        return

    options = rest_data.get("options", [])
    player = state.get("player", {})
    hp = player.get("hp", 50)
    max_hp = max(1, player.get("max_hp", 75))
    hp_pct = hp / max_hp
    current_floor = run_history["floor"]

    rest_opt = None
    smith_opt = None
    other_opt = None
    for opt in options:
        opt_id = opt.get("id", "").upper()
        opt_enabled = opt.get("is_enabled", False) or opt.get("enabled", False)
        if not opt_enabled:
            continue
        if "HEAL" in opt_id or "REST" in opt_id:
            rest_opt = opt
        elif "SMITH" in opt_id or "UPGRADE" in opt_id:
            smith_opt = opt
        elif not other_opt:
            other_opt = opt

    forced_elite_ahead = run_history.get("next_node_forced_elite", False)
    boss_ahead = run_history.get("next_node_is_boss", False) or (current_floor in [14, 15])
    act_num = state.get("run", {}).get("act", run_history.get("act", 1))

    rest_hp_thresh = float(get_macro_param("rest_hp_threshold", 0.48))
    act2_rest_thresh = float(get_macro_param("act2_rest_hp_threshold", 0.58))
    boss_rest_thresh = float(get_macro_param("boss_rest_hp_threshold", 0.72))
    elite_rest_thresh = float(get_macro_param("forced_elite_rest_hp_threshold", 0.72))

    can_meaningfully_rest = bool(rest_opt) and (hp < max_hp - 2)
    critical_floor_hp = min(18, int(max_hp * 0.28))
    needs_emergency_heal = can_meaningfully_rest and (
        hp <= critical_floor_hp
        or hp_pct < rest_hp_thresh
        or (act_num >= 2 and hp_pct < act2_rest_thresh)
        or (boss_ahead and hp_pct < boss_rest_thresh)
        or (forced_elite_ahead and hp_pct < elite_rest_thresh)
    )

    if needs_emergency_heal and rest_opt:
        res = api_post({"action": "choose_rest_option", "index": rest_opt["index"]})
        log(f"Emergency Resting at campfire (HP: {hp}/{max_hp}, Thresh: {rest_hp_thresh:.2f}, BossAhead: {boss_ahead}, ForcedEliteAhead: {forced_elite_ahead}) -> {res.get('status')}")
        time.sleep(1.2)
    elif smith_opt:
        res = api_post({"action": "choose_rest_option", "index": smith_opt["index"]})
        log(f"Smithing card at campfire (HP: {hp}/{max_hp}) -> {res.get('status')}")
        time.sleep(1.2)
    elif other_opt:
        res = api_post({"action": "choose_rest_option", "index": other_opt["index"]})
        log(f"Choosing rest site option {other_opt.get('name')} -> {res.get('status')}")
        time.sleep(1.2)
    elif rest_opt and can_meaningfully_rest:
        res = api_post({"action": "choose_rest_option", "index": rest_opt["index"]})
        log(f"Resting at campfire -> {res.get('status')}")
        time.sleep(1.2)
    elif rest_opt:
        res = api_post({"action": "choose_rest_option", "index": rest_opt["index"]})
        log(f"Fallback resting at campfire -> {res.get('status')}")
        time.sleep(1.2)
    else:
        res = api_post({"action": "proceed"})
        log(f"Fallback proceeding from campfire -> {res.get('status')}")
        time.sleep(1.0)


def evaluate_shop_relic(it, deck=None, held_relics=None, character=""):
    rid = (it.get("relic_id") or it.get("id") or "").upper()
    rdesc = (it.get("relic_description") or it.get("description") or "").lower()
    score = 72

    if "CHEMICAL_X" in rid:
        deck_x_cnt = sum(
            1 for c in (deck or [])
            if str(c.get("cost", "")).upper() == "X"
            or bool(re.search(r"\bcosts?\s+x\b|\bx\s+times\b", str(c.get("description", "")).lower()))
            or str(c.get("id", "")).upper() in ["WHIRLWIND", "COLLECT", "MALAISE", "DOPPELGANGER", "TRANSMUTE", "REINFORCED_BODY", "TEMPEST", "DIRGE", "STARDUST"]
        )
        if deck_x_cnt >= 1:
            return 115.0
        return -50.0

    if any(k in rid for k in [
        "VAJRA", "ODDLY_SMOOTH_STONE", "ANCHOR", "BAG_OF_PREPARATION", "LANTERN",
        "BLOOD_VIAL", "HAPPY_FLOWER", "CENTENNIAL_PUZZLE", "BRONZE_SCALES",
        "BAG_OF_MARBLES", "HORN_CLEAT", "CAPTAINS_WHEEL", "MEAT_ON_THE_BONE",
        "ETERNAL_FEATHER", "MEAL_TICKET", "PEN_NIB", "AKABEKO", "KUNAI", "SHURIKEN",
        "ORNAMENTAL_FAN", "TUNGSTEN_ROD", "PAPER_KRANE", "PAPER_PHROG", "DATA_DISK",
        "GOLD_PLATED_CABLES", "SYMBIOTIC_VIRUS", "SNECKO_SKULL", "TWISTED_FUNNEL",
        "RUNIC_CAPACITOR", "CHARONS_ASHES", "CLOAK_CLASP", "ORICHALCUM",
        "LETTER_OPENER", "KUSARIGAMA", "BONE_FLUTE", "BOOK_REPAIR_KNIFE",
        "DAUGHTER_OF_THE_WIND", "GALACTIC_DUST", "MINI_REGENT", "PERMAFROST",
        "REGALITE", "STURDY_CLAMP", "THE_ABACUS", "TOUGH_BANDAGES", "TUNING_FORK",
        "UNDYING_SIGIL"
    ]):
        score = 92
    elif any(w in rdesc for w in ["strength", "dexterity", "energy", "focus", "block", "draw", "heal", "vulnerable", "weak"]):
        score = 84
    score += compute_deck_relic_synergy(it, deck=deck, held_relics=held_relics, character=character)
    return score


def handle_shop(state, api_post_fn=None):
    api_post = api_post_fn or _default_api_post
    shop_data = state.get("shop", {})
    player = state.get("player", {})
    gold = player.get("gold", 0)
    hp_pct = player.get("hp", 50) / max(1, player.get("max_hp", 75))
    items = shop_data.get("items", []) or shop_data.get("entries", [])
    deck = get_current_deck(state)
    character = player.get("character", run_history.get("character", ""))

    if not items:
        res = api_post({"action": "proceed"})
        log(f"Empty shop inventory, proceeding -> {res.get('status')}")
        time.sleep(1.0)
        return

    log(f"Visiting Shop (Gold: {gold}). Items offered: {len(items)}")

    scored_cards = []
    for it in items:
        if (it.get("category") == "card" or it.get("type") == "card") and it.get("is_stocked", True) and it.get("can_afford", False):
            c = {
                "id": it.get("card_id") or it.get("id", ""),
                "name": it.get("card_name") or it.get("name", ""),
                "type": it.get("card_type") or it.get("type", "Skill"),
                "cost": it.get("card_cost") or it.get("cost", "1"),
                "star_cost": it.get("card_star_cost"),
                "rarity": it.get("card_rarity") or it.get("rarity", "Common"),
                "description": it.get("card_description") or it.get("description", ""),
            }
            sc = evaluate_card(c, deck=deck, character=character)
            if it.get("on_sale"):
                sc += 8
            scored_cards.append((sc, it, c))
    scored_cards.sort(key=lambda x: x[0], reverse=True)

    scored_relics = []
    for it in items:
        if (it.get("category") == "relic" or it.get("type") == "relic") and it.get("is_stocked", True) and it.get("can_afford", False):
            rsc = evaluate_shop_relic(it, deck=deck, held_relics=player.get("relics", []), character=character)
            price = it.get("price", it.get("cost", 999))
            scored_relics.append((rsc, -price, it))
    scored_relics.sort(key=lambda x: (x[0], x[1]), reverse=True)
    potions = player.get("potions", [])
    max_potions = player.get("max_potion_slots", 3)
    scored_potions = []
    for it in items:
        if (it.get("category") == "potion" or it.get("type") == "potion") and it.get("is_stocked", True) and it.get("can_afford", False):
            pq = evaluate_potion_quality(it, character)
            scored_potions.append((pq, it))
    scored_potions.sort(key=lambda x: x[0], reverse=True)

    best_card_score = scored_cards[0][0] if scored_cards else -1
    best_relic_score = scored_relics[0][0] if scored_relics else -1
    best_pot_score = scored_potions[0][0] if scored_potions else -1

    hp = int(player.get("hp", 50))
    has_removable_curse = any(
        evaluate_deck_card_retention(c, deck=deck, character=character, is_transform=False) <= -500
        for c in deck
    )
    basic_strikes = [
        c for c in deck
        if (c.get("id", "").upper().startswith("STRIKE_") or c.get("name", "").replace("+", "").strip() == "Strike")
        and not c.get("enchantment")
    ]
    removal_item = next(
        (
            it for it in items
            if (it.get("category") == "card_removal" or it.get("type") == "card_removal")
            and it.get("is_stocked", True)
            and it.get("can_afford", False)
        ),
        None,
    )

    # 1. CRITICAL SURVIVAL POTION FIRST: When at critical HP (<=22 HP or <=35% HP) or moderate HP (<58%) with open slots,
    #    buy any combat-saving / healing / block / scaling potion BEFORE spending gold on cards!
    min_emergency_pot_q = 50 if (hp <= 22 or hp_pct <= 0.35) else (70 if hp_pct < 0.58 else 85)
    if scored_potions and hp_pct < 0.58 and best_pot_score >= min_emergency_pot_q and len(potions) < max_potions:
        best_pot = scored_potions[0][1]
        res = api_post({"action": "shop_purchase", "index": best_pot["index"]})
        pname = best_pot.get("potion_name") or best_pot.get("name", "Potion")
        log(f"Purchased emergency survival potion from shop: {pname} (q={best_pot_score}, HP={hp}) -> {res.get('status')}")
        time.sleep(1.0)
        return

    # 2. CURSE REMOVAL PRIORITY: Always purge Curses (Clumsy, Injury, Regret, etc.) before buying normal cards/relics!
    if removal_item and has_removable_curse:
        res = api_post({"action": "shop_purchase", "index": removal_item["index"]})
        log(f"Purchased priority card removal (Curse purge) -> {res.get('status')}")
        time.sleep(1.0)
        return

    floor_key = str(run_history.get("floor", 1))
    shop_cards_bought = run_history.setdefault("shop_cards_bought_on_floor", {})
    cards_bought_this_floor = shop_cards_bought.get(floor_key, 0)
    # Dynamic card buy threshold: floor goes up with deck size, and if already bought 1 card this shop, only God-tier (>=94) is allowed!
    min_shop_card_score = (72.0 + max(0, len(deck) - 16) * 2.5) if cards_bought_this_floor == 0 else 94.0

    # 3. S-Tier Relics: Core relics (score >= 84) decoupled from card score!
    if best_relic_score >= 84:
        best_relic = scored_relics[0][2]
        res = api_post({"action": "shop_purchase", "index": best_relic["index"]})
        rname = best_relic.get("relic_name") or best_relic.get("name", "Relic")
        log(f"Purchased high-tier relic: {rname} (score {best_relic_score}) -> {res.get('status')}")
        time.sleep(1.0)
        return

    # 4. God-Tier Cards (score >= 90)
    if best_card_score >= 90 and best_card_score >= min_shop_card_score:
        sc, it, c = scored_cards[0]
        res = api_post({"action": "shop_purchase", "index": it["index"]})
        log(f"Purchased god-tier card from shop: {c['name']} (score {sc}) -> {res.get('status')}")
        run_history["picked_cards"].append(c["name"])
        run_history["tracked_deck"].append(c)
        shop_cards_bought[floor_key] = cards_bought_this_floor + 1
        time.sleep(1.0)
        return

    # 5. Strike Thinning Before Mediocre Cards: Remove Strike if >=2 unenchanted Strikes and >=11 cards
    if removal_item and len(basic_strikes) >= 2 and len(deck) >= 11:
        res = api_post({"action": "shop_purchase", "index": removal_item["index"]})
        log(f"Purchased card removal (Strike thinning, strikes={len(basic_strikes)}, deck={len(deck)}) -> {res.get('status')}")
        time.sleep(1.0)
        return

    # 6. High-tier cards (score >= 80) subject to quota and min score
    if best_card_score >= 80 and best_card_score >= min_shop_card_score:
        sc, it, c = scored_cards[0]
        res = api_post({"action": "shop_purchase", "index": it["index"]})
        log(f"Purchased high-tier card from shop: {c['name']} (score {sc}) -> {res.get('status')}")
        run_history["picked_cards"].append(c["name"])
        run_history["tracked_deck"].append(c)
        shop_cards_bought[floor_key] = cards_bought_this_floor + 1
        time.sleep(1.0)
        return

    # 7. Good Relics (score >= 70)
    if scored_relics and best_relic_score >= 70:
        best_relic = scored_relics[0][2]
        res = api_post({"action": "shop_purchase", "index": best_relic["index"]})
        rname = best_relic.get("relic_name") or best_relic.get("name", "Relic")
        log(f"Purchased relic: {rname} (score {best_relic_score}) -> {res.get('status')}")
        time.sleep(1.0)
        return

    # 8. Regular good cards (score >= min_shop_card_score) subject to single-card limit
    if scored_cards and best_card_score >= min_shop_card_score and len(deck) <= 21:
        sc, it, c = scored_cards[0]
        res = api_post({"action": "shop_purchase", "index": it["index"]})
        log(f"Purchased good card from shop: {c['name']} (score {sc}) -> {res.get('status')}")
        run_history["picked_cards"].append(c["name"])
        run_history["tracked_deck"].append(c)
        shop_cards_bought[floor_key] = cards_bought_this_floor + 1
        time.sleep(1.0)
        return

    if scored_potions and best_pot_score >= 65:
        best_pot = scored_potions[0][1]
        pname = best_pot.get("potion_name") or best_pot.get("name", "Potion")
        if len(potions) < max_potions:
            res = api_post({"action": "shop_purchase", "index": best_pot["index"]})
            log(f"Purchased quality potion from shop: {pname} (q={best_pot_score}) -> {res.get('status')}")
            time.sleep(1.0)
            return
        elif potions:
            worst_pot = min(potions, key=lambda p: evaluate_potion_quality(p, character))
            worst_q = evaluate_potion_quality(worst_pot, character)
            if best_pot_score >= worst_q + 20:
                api_post({"action": "discard_potion", "slot": worst_pot.get("slot", 0)})
                time.sleep(0.4)
                res = api_post({"action": "shop_purchase", "index": best_pot["index"]})
                log(f"Replaced potion '{worst_pot.get('name')}' with shop potion '{pname}' (q={best_pot_score}) -> {res.get('status')}")
                time.sleep(1.0)
                return

    if removal_item and len(basic_strikes) >= 2 and len(deck) >= 12:
        res = api_post({"action": "shop_purchase", "index": removal_item["index"]})
        log(f"Purchased card removal -> {res.get('status')}")
        time.sleep(1.0)
        return
    res = api_post({"action": "proceed"})
    log(f"Proceeding/Leaving shop -> {res.get('status')}")
    time.sleep(1.0)


def handle_fake_merchant(state, api_post_fn=None):
    api_post = api_post_fn or _default_api_post
    fm = state.get("fake_merchant", {})
    shop_data = fm.get("shop", {})
    items = [it for it in shop_data.get("items", []) if it.get("is_stocked", True) and it.get("can_afford", False)]
    deck = get_current_deck(state)
    held_relics = state.get("player", {}).get("relics", [])
    character = state.get("player", {}).get("character", run_history.get("character", ""))
    if items:
        best = max(items, key=lambda it: evaluate_shop_relic(it, deck=deck, held_relics=held_relics, character=character))
        if evaluate_shop_relic(best, deck=deck, held_relics=held_relics, character=character) >= 70:
            res = api_post({"action": "shop_purchase", "index": best.get("index", 0)})
            log(f"Purchased relic from Fake Merchant: {best.get('relic_name')} -> {res.get('status')}")
            time.sleep(0.8)
            return
    api_post({"action": "proceed"})
    log("Proceeding from Fake Merchant")
    time.sleep(0.8)

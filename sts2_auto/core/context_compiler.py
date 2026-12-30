"""
Out-of-Combat Context Compiler (M3) for Slay the Spire 2.

Aggregates pure factual game telemetry — deck profile, cost curve, semantic-sieve
card mechanics, exact upgrade diffs, map DAG route outlooks, shop manifest, and
Monte-Carlo actuarial advisory — without making prescriptive heuristic picks.
Zero external LLM APIs; offline, fast, and strictly STS2-native.
"""

import re
from typing import Any, Dict, List, Optional, Tuple
from ..config import STATUS_AND_CURSE_IDS, is_status_or_curse_id
from ..state import get_current_deck, get_wiki_card, run_history
from ..adaptive import get_actuarial_advisory
from .semantic_sieve import sieve_card_text, diff_card_upgrade
from .draft_engine import get_card_energy_cost, get_card_star_cost, is_block_card, is_card_upgradable, is_infinite_upgrade_card
from . import monster_engine


def _norm_id(raw_id: Any) -> str:
    return str(raw_id or "").upper().replace("CARD.", "").replace("RELIC.", "").replace("POTION.", "").strip()


def _is_starter_strike(card: Dict[str, Any]) -> bool:
    cid = _norm_id(card.get("id"))
    cname = str(card.get("name") or "").replace("+", "").strip().lower()
    return cid.startswith("STRIKE_") or cid == "STRIKE" or cname == "strike"


def _is_starter_defend(card: Dict[str, Any]) -> bool:
    cid = _norm_id(card.get("id"))
    cname = str(card.get("name") or "").replace("+", "").strip().lower()
    return cid.startswith("DEFEND_") or cid == "DEFEND" or cname == "defend"


def compile_deck_profile(
    deck: Optional[List[Dict[str, Any]]],
    relics: Optional[List[Any]] = None,
    character: str = "",
) -> Dict[str, Any]:
    """
    Compiles a structured factual snapshot of the current deck, cost curve,
    semantic-sieve mechanics (draw/energy/star/forge), and held relics.
    """
    cards = [c for c in (deck or []) if isinstance(c, dict)]
    cost_curve = {"0": 0, "1": 0, "2": 0, "3+": 0, "X": 0}
    numeric_costs: List[int] = []

    attack_count = 0
    block_count = 0
    skill_count = 0
    power_count = 0
    utility_count = 0
    status_curse_count = 0

    draw_cards = 0
    energy_cards = 0
    star_cards = 0
    forge_cards = 0

    unenchanted_starter_strikes = 0
    unenchanted_starter_defends = 0
    non_starter_freq: Dict[str, int] = {}

    for c in cards:
        cid = _norm_id(c.get("id"))
        cname = str(c.get("name") or cid or "Unknown").strip()
        ctype = str(c.get("type") or "Skill").strip()
        base_name = cname.replace("+", "").strip()

        if is_status_or_curse_id(cid, ctype):
            status_curse_count += 1
        else:
            raw_cost = str(c.get("cost", "")).strip().upper()
            if raw_cost == "X":
                cost_curve["X"] += 1
            elif raw_cost.lstrip("-").isdigit():
                c_val = int(raw_cost)
                if c_val >= 0:
                    numeric_costs.append(c_val)
                    if c_val == 0:
                        cost_curve["0"] += 1
                    elif c_val == 1:
                        cost_curve["1"] += 1
                    elif c_val == 2:
                        cost_curve["2"] += 1
                    else:
                        cost_curve["3+"] += 1
            elif not raw_cost:
                # Default unknown cost strings do not skew numeric average
                c_val = get_card_energy_cost(c, 1)
                if str(c.get("cost", "")).strip().upper() == "X":
                    cost_curve["X"] += 1

        is_atk = ctype == "Attack"
        is_pow = ctype == "Power"
        is_blk = is_block_card(c)
        if is_atk:
            attack_count += 1
        elif is_pow:
            power_count += 1
        elif ctype == "Skill":
            skill_count += 1
        if is_blk:
            block_count += 1
        if ctype == "Skill" and not is_blk:
            utility_count += 1

        sieved = sieve_card_text(c, in_combat=False)
        atomic = sieved.get("atomic", {})
        if int(atomic.get("draw") or 0) > 0:
            draw_cards += 1
        if int(atomic.get("energy_gain") or 0) > 0:
            energy_cards += 1
        if int(atomic.get("star_gain") or 0) > 0 or get_card_star_cost(c) > 0:
            star_cards += 1
        if int(atomic.get("forge") or 0) > 0:
            forge_cards += 1

        has_enc = bool(c.get("enchantment") or c.get("is_enchanted"))
        is_stk = _is_starter_strike(c)
        is_dfn = _is_starter_defend(c)
        if is_stk and not has_enc:
            unenchanted_starter_strikes += 1
        if is_dfn and not has_enc:
            unenchanted_starter_defends += 1

        if not is_stk and not is_dfn and not is_status_or_curse_id(cid, ctype):
            display_name = base_name or cid
            non_starter_freq[display_name] = non_starter_freq.get(display_name, 0) + 1

    sorted_non_starters = sorted(non_starter_freq.items(), key=lambda kv: (-kv[1], kv[0]))
    non_starter_cards = [f"{name} x{cnt}" for name, cnt in sorted_non_starters]

    relic_items: List[Dict[str, Any]] = []
    relic_names: List[str] = []
    for r in (relics or []):
        if isinstance(r, dict):
            rid = _norm_id(r.get("id") or r.get("relic_id") or r.get("name"))
            rname = str(r.get("name") or r.get("relic_name") or rid).strip()
            relic_items.append({"id": rid, "name": rname, "counter": r.get("counter")})
            relic_names.append(rname)
        elif r:
            rname = str(r).strip()
            relic_items.append({"id": _norm_id(rname), "name": rname, "counter": None})
            relic_names.append(rname)

    avg_cost = round(sum(numeric_costs) / len(numeric_costs), 2) if numeric_costs else 0.0

    return {
        "character": character or run_history.get("character", ""),
        "total_cards": len(cards),
        "cost_curve": cost_curve,
        "avg_cost": avg_cost,
        "attack_count": attack_count,
        "block_count": block_count,
        "skill_count": skill_count,
        "power_count": power_count,
        "utility_count": utility_count,
        "status_curse_count": status_curse_count,
        "draw_cards": draw_cards,
        "energy_cards": energy_cards,
        "star_cards": star_cards,
        "forge_cards": forge_cards,
        "unenchanted_starter_strikes": unenchanted_starter_strikes,
        "unenchanted_starter_defends": unenchanted_starter_defends,
        "non_starter_cards": non_starter_cards,
        "non_starter_counts": dict(sorted_non_starters),
        "relic_names": relic_names,
        "relics": relic_items,
    }


def _resolve_upgrade_wiki_pair(card: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Resolves (base_wiki, upgraded_wiki) from inline card data or get_wiki_card."""
    if isinstance(card.get("base"), dict) and isinstance(card.get("upgraded"), dict):
        return card["base"], card["upgraded"]
    if isinstance(card.get("upgrade"), dict) or card.get("upgraded_description") is not None:
        upg = dict(card.get("upgrade") or {})
        if card.get("upgraded_description") is not None and "description" not in upg:
            upg["description"] = card.get("upgraded_description")
        if card.get("upgraded_cost") is not None and "cost" not in upg:
            upg["cost"] = card.get("upgraded_cost")
        if card.get("upgraded_star_cost") is not None and "star_cost" not in upg:
            upg["star_cost"] = card.get("upgraded_star_cost")
        return card, upg

    cid = _norm_id(card.get("id"))
    cname = str(card.get("name") or "")
    wiki_entry = get_wiki_card(cid, cname)
    if isinstance(wiki_entry, dict):
        if isinstance(wiki_entry.get("base"), dict) and isinstance(wiki_entry.get("upgraded"), dict):
            return wiki_entry["base"], wiki_entry["upgraded"]
        if isinstance(wiki_entry.get("upgrade"), dict) or wiki_entry.get("upgraded_description") is not None:
            upg = dict(wiki_entry.get("upgrade") or {})
            if wiki_entry.get("upgraded_description") is not None and "description" not in upg:
                upg["description"] = wiki_entry.get("upgraded_description")
            return wiki_entry, upg
    return card, None


def compile_upgrade_candidates(deck: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """
    Compiles all unupgraded upgradeable cards in `deck` along with M1 semantic-sieve
    upgrade deltas (cost_diff, star_cost_diff, atomic_diffs, replay_mult, has_semantic_leap).
    """
    candidates: List[Dict[str, Any]] = []
    seen_groups: Dict[Tuple[str, str, bool, int], Dict[str, Any]] = {}

    for pos, c in enumerate(deck or []):
        if not isinstance(c, dict):
            continue
        cid = _norm_id(c.get("id"))
        cname = str(c.get("name") or cid).strip()
        ctype = str(c.get("type") or "Skill").strip()
        if not is_card_upgradable(c):
            continue

        enc_id = str(c.get("enchantment") or c.get("enchantment_id") or ("ENCHANTED" if c.get("is_enchanted") else "")).upper().strip()
        has_enc = bool(enc_id)
        try:
            if c.get("current_upgrade_level") is not None:
                cur_upg_lvl = int(c.get("current_upgrade_level"))
            else:
                m_lvl = re.search(r"\+(\d+)\b", cname)
                if m_lvl:
                    cur_upg_lvl = int(m_lvl.group(1))
                elif c.get("is_upgraded") or "+" in cname:
                    cur_upg_lvl = 1
                else:
                    cur_upg_lvl = 0
        except Exception:
            cur_upg_lvl = 1 if (c.get("is_upgraded") or "+" in cname) else 0
        group_key = (cid, cname, enc_id, cur_upg_lvl)
        c_index = c.get("index", pos)

        if group_key in seen_groups:
            seen_groups[group_key]["count"] += 1
            seen_groups[group_key]["indices"].append(c_index)
            continue

        base_wiki, upg_wiki = _resolve_upgrade_wiki_pair(c)
        sdiff = diff_card_upgrade(c, base_wiki, upg_wiki)
        entry = {
            "id": cid,
            "name": cname,
            "type": ctype,
            "cost": c.get("cost"),
            "star_cost": c.get("star_cost"),
            "index": c_index,
            "indices": [c_index],
            "count": 1,
            "is_starter": _is_starter_strike(c) or _is_starter_defend(c),
            "enchantment": c.get("enchantment"),
            "cost_diff": sdiff.get("cost_diff", 0),
            "star_cost_diff": sdiff.get("star_cost_diff", 0),
            "atomic_diffs": sdiff.get("atomic_diffs", {}),
            "replay_mult": sdiff.get("replay_mult", 1),
            "has_semantic_leap": sdiff.get("has_semantic_leap", False),
            "leap_summary": sdiff.get("leap_summary", []),
        }
        if is_infinite_upgrade_card(c) or cur_upg_lvl > 0 or c.get("max_upgrade_level") is not None:
            entry["is_upgradable"] = True
            entry["current_upgrade_level"] = cur_upg_lvl
            if c.get("max_upgrade_level") is not None:
                entry["max_upgrade_level"] = c.get("max_upgrade_level")
            elif is_infinite_upgrade_card(c):
                entry["max_upgrade_level"] = 999999999
            if is_infinite_upgrade_card(c):
                entry["is_infinite_upgrade"] = True
        seen_groups[group_key] = entry
        candidates.append(entry)

    return candidates


def _extract_child_coords(node: Dict[str, Any]) -> List[Tuple[int, int]]:
    out: List[Tuple[int, int]] = []
    for ch in node.get("children") or node.get("next") or node.get("edges") or []:
        if isinstance(ch, (list, tuple)) and len(ch) >= 2:
            out.append((int(ch[0]), int(ch[1])))
        elif isinstance(ch, dict) and ch.get("col") is not None and ch.get("row") is not None:
            out.append((int(ch["col"]), int(ch["row"])))
    return out


def compile_route_outlook(map_data: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Traverses the STS2 map DAG from each node in `next_options` and compiles
    min/max elites, reachable shops/rest_sites/unknowns/monsters, next-3-floor
    lookahead, and Winged Boots jump flag.
    """
    if not isinstance(map_data, dict):
        return []
    next_options = map_data.get("next_options") or []
    if not next_options:
        return []

    node_lookup: Dict[Tuple[int, int], Dict[str, Any]] = {}
    for nd in (map_data.get("nodes") or []):
        if isinstance(nd, dict) and nd.get("col") is not None and nd.get("row") is not None:
            node_lookup[(int(nd["col"]), int(nd["row"]))] = nd

    curr_pos = map_data.get("current_position") or {}
    connected_coords = set()
    if isinstance(curr_pos, dict) and curr_pos.get("col") is not None and curr_pos.get("row") is not None:
        curr_key = (int(curr_pos["col"]), int(curr_pos["row"]))
        if curr_key in node_lookup:
            connected_coords = set(_extract_child_coords(node_lookup[curr_key]))

    dp_cache: Dict[Tuple[int, int], Dict[str, Any]] = {}

    def _path_bounds(coord: Tuple[int, int], visiting: Optional[set] = None) -> Dict[str, Any]:
        if coord in dp_cache:
            return dp_cache[coord]
        nd = node_lookup.get(coord)
        if not nd:
            return {
                "elites": (0, 0),
                "shops": (0, 0),
                "rest_sites": (0, 0),
                "unknowns": (0, 0),
                "monsters": (0, 0),
                "reaches_boss": False,
            }
        vis = set(visiting or ())
        if coord in vis:
            return {
                "elites": (0, 0),
                "shops": (0, 0),
                "rest_sites": (0, 0),
                "unknowns": (0, 0),
                "monsters": (0, 0),
                "reaches_boss": False,
            }
        vis.add(coord)

        tl = str(nd.get("type") or "").lower()
        here = {
            "elites": 1 if tl == "elite" else 0,
            "shops": 1 if tl == "shop" else 0,
            "rest_sites": 1 if tl in ("restsite", "rest_site", "rest") else 0,
            "unknowns": 1 if tl in ("unknown", "event") else 0,
            "monsters": 1 if tl == "monster" else 0,
        }
        self_boss = (tl == "boss")

        children = [ch for ch in _extract_child_coords(nd) if ch in node_lookup]
        if not children:
            res: Dict[str, Any] = {k: (v, v) for k, v in here.items()}
            res["reaches_boss"] = self_boss
        else:
            child_dps = [_path_bounds(ch, vis) for ch in children]
            res = {}
            for k, v in here.items():
                res[k] = (
                    v + min(c[k][0] for c in child_dps),
                    v + max(c[k][1] for c in child_dps),
                )
            res["reaches_boss"] = self_boss or any(c["reaches_boss"] for c in child_dps)

        dp_cache[coord] = res
        return res

    outlooks: List[Dict[str, Any]] = []
    for opt_pos, opt in enumerate(next_options):
        if not isinstance(opt, dict):
            continue
        col = int(opt.get("col", 0))
        row = int(opt.get("row", 0))
        start = (col, row)
        ntype = str(opt.get("type") or node_lookup.get(start, {}).get("type") or "Unknown")

        explicit_jump = opt.get("requires_wing_boots")
        if explicit_jump is not None:
            requires_wing_boots = bool(explicit_jump)
        elif opt.get("is_connected") is not None:
            requires_wing_boots = not bool(opt.get("is_connected"))
        else:
            requires_wing_boots = bool(connected_coords and start not in connected_coords)

        if start in node_lookup:
            # BFS up to depth 3 solely for next_3_floors preview
            visited = {start}
            frontier: List[Tuple[Tuple[int, int], int]] = [(start, 0)]
            floors_map: Dict[int, List[Dict[str, Any]]] = {}

            while frontier:
                coord, dist = frontier.pop(0)
                if dist >= 3:
                    continue
                nd = node_lookup.get(coord, {})
                for ch in _extract_child_coords(nd):
                    if ch in node_lookup and ch not in visited:
                        visited.add(ch)
                        ch_type = str(node_lookup[ch].get("type") or "Unknown")
                        floors_map.setdefault(dist + 1, []).append(
                            {"col": ch[0], "row": ch[1], "type": ch_type}
                        )
                        frontier.append((ch, dist + 1))

            dp = _path_bounds(start)
            elites_min, elites_max = dp["elites"]
            shops_min, shops_max = dp["shops"]
            rest_min, rest_max = dp["rest_sites"]
            unknown_min, unknown_max = dp["unknowns"]
            monster_min, monster_max = dp["monsters"]
            reaches_boss = dp["reaches_boss"]
            next_3_floors = [
                {
                    "step": step,
                    "types": sorted({x["type"] for x in floors_map.get(step, [])}),
                    "nodes": floors_map.get(step, []),
                }
                for step in sorted(floors_map.keys())
            ]
        else:
            # Fallback to leads_to preview when full DAG nodes aren't populated
            leads = [x for x in (opt.get("leads_to") or []) if isinstance(x, dict)]
            is_elite = 1 if ntype.lower() == "elite" else 0
            lead_elites = sum(1 for l in leads if str(l.get("type") or "").lower() == "elite")
            elites_min = is_elite + (1 if leads and lead_elites == len(leads) else 0)
            elites_max = is_elite + (1 if lead_elites > 0 else 0)
            is_shop = 1 if ntype.lower() == "shop" else 0
            lead_shops = sum(1 for l in leads if str(l.get("type") or "").lower() == "shop")
            shops_min = is_shop + (1 if leads and lead_shops == len(leads) else 0)
            shops_max = is_shop + (1 if lead_shops > 0 else 0)
            is_rest = 1 if "rest" in ntype.lower() else 0
            lead_rests = sum(1 for l in leads if "rest" in str(l.get("type") or "").lower())
            rest_min = is_rest + (1 if leads and lead_rests == len(leads) else 0)
            rest_max = is_rest + (1 if lead_rests > 0 else 0)
            is_unk = 1 if ntype.lower() in ("unknown", "event") else 0
            lead_unk = sum(1 for l in leads if str(l.get("type") or "").lower() in ("unknown", "event"))
            unknown_min = is_unk + (1 if leads and lead_unk == len(leads) else 0)
            unknown_max = is_unk + (1 if lead_unk > 0 else 0)
            is_mon = 1 if ntype.lower() == "monster" else 0
            lead_mon = sum(1 for l in leads if str(l.get("type") or "").lower() == "monster")
            monster_min = is_mon + (1 if leads and lead_mon == len(leads) else 0)
            monster_max = is_mon + (1 if lead_mon > 0 else 0)
            reaches_boss = ntype.lower() == "boss" or any(
                str(l.get("type") or "").lower() == "boss" for l in leads
            )
            next_3_floors = (
                [{"step": 1, "types": sorted({str(l.get("type") or "") for l in leads}), "nodes": leads}]
                if leads
                else []
            )

        outlooks.append(
            {
                "option_idx": opt.get("index", opt_pos),
                "col": col,
                "row": row,
                "node_type": ntype,
                "requires_wing_boots": requires_wing_boots,
                "path_summary": {
                    "elites_min": elites_min,
                    "elites_max": elites_max,
                    "shops": shops_max,
                    "shops_min": shops_min,
                    "rest_sites": rest_max,
                    "rest_sites_min": rest_min,
                    "unknowns": unknown_max,
                    "unknowns_min": unknown_min,
                    "monsters": monster_max,
                    "monsters_min": monster_min,
                    "reaches_boss": reaches_boss,
                },
                "next_3_floors": next_3_floors,
            }
        )

    return outlooks


def compile_shop_manifest(state: Dict[str, Any]) -> Dict[str, Any]:
    """
    Compiles a complete, structured shop decision manifest: gold, HP, deck profile,
    route outlook/context, actuarial risk advisory, and categorized inventory.
    """
    player = state.get("player", {}) or {}
    shop_data = (state.get("shop") or {}) or ((state.get("fake_merchant") or {}).get("shop") or {}) or {}
    raw_items = shop_data.get("items") or shop_data.get("entries") or []

    hp = int(player.get("hp", 50) or 0)
    max_hp = max(1, int(player.get("max_hp", 75) or 75))
    gold = int(shop_data.get("gold") if shop_data.get("gold") is not None else player.get("gold", 0) or 0)
    character = str(player.get("character") or run_history.get("character", "") or "")
    deck = get_current_deck(state)
    held_relics = player.get("relics") or []

    cards_list: List[Dict[str, Any]] = []
    relics_list: List[Dict[str, Any]] = []
    potions_list: List[Dict[str, Any]] = []
    removal_list: List[Dict[str, Any]] = []

    for pos, it in enumerate(raw_items):
        if not isinstance(it, dict):
            continue
        cat = str(it.get("category") or it.get("type") or "").lower()
        stocked = bool(it.get("is_stocked", True))
        price = int(it.get("price") if it.get("price") is not None else it.get("cost", 0) or 0)
        can_afford = bool(it.get("can_afford")) if "can_afford" in it else (gold >= price and stocked)
        base_entry = {
            "index": it.get("index", pos),
            "category": cat,
            "price": price,
            "is_stocked": stocked,
            "can_afford": can_afford,
            "on_sale": bool(it.get("on_sale", False)),
        }
        if cat == "card":
            cid = _norm_id(it.get("card_id") or it.get("id"))
            base_entry.update(
                {
                    "id": cid,
                    "name": it.get("card_name") or it.get("name") or cid,
                    "card_type": it.get("card_type") or it.get("type") or "",
                    "cost": it.get("card_cost") if it.get("card_cost") is not None else it.get("cost"),
                    "star_cost": it.get("card_star_cost") if it.get("card_star_cost") is not None else it.get("star_cost"),
                    "rarity": it.get("card_rarity") or it.get("rarity") or "",
                    "description": it.get("card_description") or it.get("description") or "",
                }
            )
            cards_list.append(base_entry)
        elif cat == "relic":
            rid = _norm_id(it.get("relic_id") or it.get("id"))
            base_entry.update(
                {
                    "id": rid,
                    "name": it.get("relic_name") or it.get("name") or rid,
                    "description": it.get("relic_description") or it.get("description") or "",
                }
            )
            if rid == "MINIATURE_TENT":
                base_entry["must_buy"] = True
            rname_raw = str(it.get("relic_name") or it.get("name") or "")
            rdesc_raw = str(it.get("relic_description") or it.get("description") or "")
            rname_norm = rname_raw.upper().replace(" ", "_").replace("-", "_").strip()
            if (
                "FAKE_SNECKO_EYE" in rid
                or "FAKE_SNECKO_EYE" in rname_norm
                or (
                    ("SNECKO" in rid or "SNECKO" in rname_norm or "snecko" in rdesc_raw.lower() or "蛇眼" in rname_raw or "蛇眼" in rdesc_raw)
                    and ("FAKE" in rid or "FAKE" in rname_norm or "???" in rname_raw or "???" in rdesc_raw or "？？？" in rname_raw or "？？？" in rdesc_raw)
                )
            ):
                base_entry["avoid_buy"] = True
                base_entry["warning"] = "Do NOT buy Fake Snecko Eye"
            relics_list.append(base_entry)
        elif cat == "potion":
            pid = _norm_id(it.get("potion_id") or it.get("id"))
            base_entry.update(
                {
                    "id": pid,
                    "name": it.get("potion_name") or it.get("name") or pid,
                    "description": it.get("potion_description") or it.get("description") or "",
                }
            )
            potions_list.append(base_entry)
        elif cat in ("card_removal", "purge", "remove"):
            base_entry.update(
                {
                    "id": "CARD_REMOVAL",
                    "name": it.get("name") or "Card Removal Service",
                    "description": it.get("description") or "Remove a card from your deck.",
                }
            )
            removal_list.append(base_entry)

    advisory = safe_advisory(state)

    map_data = state.get("map")
    route_outlook = compile_route_outlook(map_data) if isinstance(map_data, dict) else []
    route_context = dict(state.get("route_context") or run_history.get("route_context") or {})
    pool_prof = monster_engine.resolve_upcoming_pool_profile(state, run_history)
    if pool_prof is not None and "upcoming_pool_profile" not in route_context:
        route_context["upcoming_pool_profile"] = pool_prof

    foul_potions = [
        {
            "slot": p.get("slot", idx),
            "id": _norm_id(p.get("id")),
            "name": p.get("name", ""),
        }
        for idx, p in enumerate(player.get("potions") or [])
        if isinstance(p, dict)
        and (_norm_id(p.get("id")) == "FOUL_POTION" or "foul potion" in str(p.get("name") or "").lower())
    ]
    foul_potion_opportunity = None
    if foul_potions:
        fm_obj = state.get("fake_merchant")
        if isinstance(fm_obj, dict) and not fm_obj.get("started_fight"):
            foul_potion_opportunity = {
                "available": True,
                "slots": [p["slot"] for p in foul_potions],
                "target": "fake_merchant",
                "effect": "Throw Foul Potion at Fake Merchant to start combat and win FakeMerchantsRug plus all unsold stocked relics as post-combat rewards.",
                "action_payload": {"action": "use_potion", "slot": foul_potions[0]["slot"]},
            }
        elif state.get("state_type") == "shop" or isinstance(state.get("shop"), dict):
            foul_potion_opportunity = {
                "available": True,
                "slots": [p["slot"] for p in foul_potions],
                "target": "merchant",
                "effect": "Throw Foul Potion at the Merchant to immediately gain +100 Gold (consumes Foul Potion).",
                "action_payload": {"action": "use_potion", "slot": foul_potions[0]["slot"]},
            }

    manifest = {
        "gold": gold,
        "hp": hp,
        "max_hp": max_hp,
        "hp_pct": round(hp / max_hp, 3),
        "act": (state.get("run") or {}).get("act", run_history.get("act", 1)),
        "floor": (state.get("run") or {}).get("floor", run_history.get("floor", 1)),
        "character": character,
        "potions_held": [
            {
                "slot": p.get("slot", idx),
                "id": _norm_id(p.get("id")),
                "name": p.get("name", ""),
                "description": p.get("description", ""),
            }
            for idx, p in enumerate(player.get("potions") or [])
            if isinstance(p, dict)
        ],
        "max_potion_slots": int(player.get("max_potion_slots", 3) or 3),
        "deck_profile": compile_deck_profile(deck, relics=held_relics, character=character),
        "route_context": route_context,
        "route_outlook": route_outlook,
        "actuarial_advisory": advisory,
        "inventory": {
            "cards": cards_list,
            "relics": relics_list,
            "potions": potions_list,
            "card_removal": removal_list,
        },
    }
    if foul_potion_opportunity is not None:
        manifest["foul_potion_opportunity"] = foul_potion_opportunity
    return manifest


def safe_advisory(state: Dict[str, Any]) -> Dict[str, Any]:
    """Safely computes Monte-Carlo actuarial advisory augmented with Quantile Risk Gate (Track 1)."""
    try:
        adv = get_actuarial_advisory(state)
        if not isinstance(adv, dict):
            adv = {"available": False, "warnings": [], "recommended_actions": []}
    except Exception:
        adv = {"available": False, "warnings": [], "recommended_actions": []}

    try:
        from . import risk_gate
        rg_adv = risk_gate.build_risk_gate_advisory(state, run_history_ref=run_history)
        if isinstance(rg_adv, dict) and rg_adv.get("available"):
            adv = dict(adv)
            adv["risk_gate"] = rg_adv
            rg_warns = list(rg_adv.get("warnings") or [])
            if rg_warns:
                existing_w = list(adv.get("warnings") or [])
                for w in rg_warns:
                    if w not in existing_w:
                        existing_w.append(w)
                adv["warnings"] = existing_w
    except Exception:
        pass
    return adv


def consume_ooc_decision(
    state: Dict[str, Any],
    session_cache: Any,
    decision_kinds: Tuple[str, ...],
    extra_state_keys: Tuple[str, ...] = (),
) -> Any:
    """Consumes a one-shot out-of-combat decision from `state` or `session_cache`."""
    if isinstance(state, dict):
        for sk in ("injected_decision", "out_of_combat_decision") + tuple(extra_state_keys):
            if state.get(sk) is not None:
                return state.pop(sk)
    if session_cache is not None and hasattr(session_cache, "consume_combat_decision"):
        for dk in decision_kinds:
            dec = session_cache.consume_combat_decision(dk, "active")
            if dec is not None:
                return dec
    return None


def set_ooc_binding(session_cache: Any, key: str, value: Any) -> None:
    """Stores a multi-step out-of-combat continuation binding (e.g. rest smith or shop removal)."""
    if session_cache is not None and hasattr(session_cache, "set_combat_decision"):
        session_cache.set_combat_decision("ooc_binding", key, value)
    else:
        run_history.setdefault("pending_ooc_bindings", {})[key] = value


def get_ooc_binding(session_cache: Any, key: str) -> Any:
    if session_cache is not None and hasattr(session_cache, "get_combat_decision"):
        return session_cache.get_combat_decision("ooc_binding", key)
    return (run_history.get("pending_ooc_bindings") or {}).get(key)


def consume_ooc_binding(session_cache: Any, key: str) -> Any:
    if session_cache is not None and hasattr(session_cache, "consume_combat_decision"):
        return session_cache.consume_combat_decision("ooc_binding", key)
    bindings = run_history.get("pending_ooc_bindings")
    if isinstance(bindings, dict) and key in bindings:
        return bindings.pop(key)
    return None


def match_card_indices_by_id(pool: List[Dict[str, Any]], target_ids: List[str], prefer_plain: bool = False) -> List[Any]:
    """
    Resolves an ordered list of card IDs (or names) to distinct `card['index']` values
    from `pool` using normalized ID/name matching.
    """
    matched_indices: List[Any] = []
    used_indices = set()
    for raw_target in target_ids or []:
        t_norm = _norm_id(raw_target)
        t_base = t_norm.rstrip("+").strip()
        if not t_base:
            continue
        chosen = None
        for pass_mode in ("exact_id", "base_id", "exact_name", "base_name"):
            candidates = []
            for pos, c in enumerate(pool or []):
                idx = c.get("index", pos)
                if idx in used_indices:
                    continue
                cid = _norm_id(c.get("id"))
                cname = _norm_id(c.get("name")).replace(" ", "_")
                is_match = (
                    (pass_mode == "exact_id" and cid == t_norm)
                    or (pass_mode == "base_id" and cid.rstrip("+") == t_base)
                    or (
                        pass_mode == "exact_name"
                        and (cname == t_norm or str(c.get("name") or "").strip().lower() == str(raw_target).strip().lower())
                    )
                    or (pass_mode == "base_name" and cname.rstrip("+") == t_base)
                )
                if not is_match:
                    continue
                if not prefer_plain:
                    chosen = idx
                    break
                candidates.append(
                    (
                        (
                            1 if bool(c.get("is_upgraded") or int(c.get("upgrades") or 0) > 0 or "+" in str(c.get("name") or "")) else 0,
                            1 if bool(c.get("enchantment")) else 0,
                            pos,
                        ),
                        idx,
                    )
                )
            if prefer_plain and candidates:
                chosen = min(candidates)[1]
            if chosen is not None:
                break
        if chosen is not None:
            used_indices.add(chosen)
            matched_indices.append(chosen)
    return matched_indices


def record_deck_additions(cards_added: List[Dict[str, Any]]) -> None:
    """Appends out-of-combat acquired cards to run_history['picked_cards'] and ['tracked_deck']."""
    picked = run_history.setdefault("picked_cards", [])
    t_deck = run_history.setdefault("tracked_deck", [])
    for c in cards_added or []:
        if not isinstance(c, dict):
            continue
        cname = str(c.get("name") or c.get("card_name") or c.get("id") or "Card")
        picked.append(cname)
        t_deck.append(dict(c))


def record_deck_removal(card_removed: Optional[Dict[str, Any]]) -> None:
    """Removes one matching card from run_history['tracked_deck'] when purged/removed/transformed."""
    if not isinstance(card_removed, dict):
        return
    t_deck = run_history.get("tracked_deck")
    if not isinstance(t_deck, list) or not t_deck:
        return
    tgt_cid = _norm_id(card_removed.get("id"))
    tgt_name = str(card_removed.get("name") or "").strip().lower()
    for pos, dc in enumerate(t_deck):
        if not isinstance(dc, dict):
            continue
        dc_id = _norm_id(dc.get("id"))
        dc_name = str(dc.get("name") or "").strip().lower()
        if (tgt_cid and dc_id == tgt_cid) or (tgt_name and dc_name == tgt_name):
            t_deck.pop(pos)
            break


__all__ = [
    "compile_deck_profile",
    "compile_upgrade_candidates",
    "compile_route_outlook",
    "compile_shop_manifest",
    "safe_advisory",
    "consume_ooc_decision",
    "set_ooc_binding",
    "get_ooc_binding",
    "consume_ooc_binding",
    "match_card_indices_by_id",
    "record_deck_additions",
    "record_deck_removal",
]

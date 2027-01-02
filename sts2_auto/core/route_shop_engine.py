import os
import time
import re
from ..config import is_status_or_curse_id
from ..state import log, api_post as _default_api_post, run_history, get_current_deck, append_decision_journal
from ..cards import evaluate_card, evaluate_potion_quality, evaluate_deck_card_retention
from .draft_engine import is_card_upgradable, analyze_deck_archetype
from .combat_engine import player_has_relic
from ..adaptive import get_macro_param
from .context_compiler import (
    compile_deck_profile,
    compile_route_outlook,
    compile_shop_manifest,
    compile_upgrade_candidates,
    safe_advisory,
    consume_ooc_decision,
    set_ooc_binding,
    get_ooc_binding,
    consume_ooc_binding,
    record_deck_additions,
)
from . import monster_engine


def flush_shop_session_summary() -> bool:
    """
    Idempotently pops `run_history["shop_session_summary"]` and appends a concise
    shop summary entry to `decision_journal` if gold was spent, items were bought,
    or a card was removed. Returns True if an entry was appended.
    """
    shop_sum = run_history.pop("shop_session_summary", None)
    if not isinstance(shop_sum, dict):
        return False
    bought_items = list(shop_sum.get("bought") or [])
    removed_items = list(shop_sum.get("removed") or [])
    if not removed_items and shop_sum.get("expecting_removal") and shop_sum.get("pending_remove_target"):
        removed_items.append(str(shop_sum["pending_remove_target"]))
    spent_g = int(shop_sum.get("spent") or 0)
    if spent_g > 0 or bought_items or removed_items:
        parts = []
        if bought_items:
            parts.append(f"bought [{', '.join(bought_items)}]")
        if removed_items:
            parts.append(f"removed [{', '.join(removed_items)}]")
        summary_body = ", ".join(parts) if parts else "visited"
        append_decision_journal(
            f"F{shop_sum.get('floor', run_history.get('floor', 1))} Shop (spent {spent_g}g): {summary_body}"
        )
        return True
    return False


def handle_map(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    api_post = api_post_fn or _default_api_post
    _should_sleep = api_post is _default_api_post
    map_data = state.get("map", {})
    boss_info = map_data.get("boss") or {}
    bosses_info = map_data.get("bosses") or []
    boss_id = str(boss_info.get("id", "")).upper()
    if not boss_id and bosses_info and isinstance(bosses_info[0], dict):
        boss_id = str(bosses_info[0].get("id", "")).upper()
    cur_act = int((state.get("run") or {}).get("act") or run_history.get("act") or 1)
    last_act = int(run_history.get("_last_seen_map_act") or cur_act)
    if cur_act != last_act:
        run_history["act_boss"] = ""
        run_history["act_bosses"] = []
        run_history["act_encounter_model"] = None
        run_history["upcoming_pool_profile"] = None
        run_history["next_node_is_boss"] = False
        run_history["next_node_forced_elite"] = False
    run_history["_last_seen_map_act"] = cur_act
    if boss_id:
        run_history["act_boss"] = boss_id
    if bosses_info:
        run_history["act_bosses"] = [str(b.get("id") or "").upper() for b in bosses_info if isinstance(b, dict) and b.get("id")]
    eff_boss_id = boss_id or str(run_history.get("act_boss") or "").upper()
    boss_prof = monster_engine.get_boss_prep_profile(eff_boss_id)
    boss_prep_brief = (
        {
            "id": boss_prof["id"],
            "name": boss_prof["name"],
            "hp": boss_prof["hp"],
            "tags": list(boss_prof["tags"]),
            "summary": boss_prof["summary"],
        }
        if boss_prof
        else None
    )
    run_data = state.get("run") or {}
    act_model = run_data.get("act_encounter_model") or run_history.get("act_encounter_model")
    if isinstance(run_data.get("act_encounter_model"), dict):
        run_history["act_encounter_model"] = run_data["act_encounter_model"]
    build_id_str = str(run_data.get("build_id") or run_history.get("game_version") or "")
    pool_profile = (
        monster_engine.compile_upcoming_pool_profile(act_model, build_id=build_id_str)
        if isinstance(act_model, dict)
        else run_history.get("upcoming_pool_profile")
    )
    if pool_profile is not None:
        run_history["upcoming_pool_profile"] = pool_profile
    next_options = map_data.get("next_options", [])
    if not next_options:
        log("No next options on map!")
        if _should_sleep:
            time.sleep(1)
        return

    run_history["skipped_card_on_floor"] = -1
    run_history["skipped_card_rewards_count"] = 0
    run_history["last_claimed_card_items_count"] = None
    run_history["rerolled_pack_sigs"] = []
    run_history["sacrificed_pack_sigs"] = []
    run_history["last_combat_state"] = {}
    flush_shop_session_summary()
    for _stale_k in ("shop_plan_queue", "shop_removal", "rest_smith", "event_card_select", "card_select_pending"):
        consume_ooc_binding(session_cache, _stale_k)
    player = state.get("player", {})
    hp = player.get("hp", 50)
    max_hp = max(1, player.get("max_hp", 75))
    hp_pct = hp / max_hp
    gold = player.get("gold", 0)
    current_floor = run_history["floor"]
    act_num = state.get("run", {}).get("act", run_history.get("act", 1))
    cur_act = int((state.get("run") or {}).get("act", act_num) or 1)
    cur_floor = int((state.get("run") or {}).get("floor", current_floor) or 1)
    cur_options_sig = [
        [o.get("col"), o.get("row"), o.get("type")] for o in next_options
    ]
    deck_power = len(run_history.get("picked_cards", []))
    character = player.get("character", run_history.get("character", ""))
    potions = player.get("potions", [])
    good_potions = sum(1 for p in potions if evaluate_potion_quality(p, character) >= 48)

    deck = get_current_deck(state)
    deck_arch = analyze_deck_archetype(deck, character) if deck else None
    has_removable_curse = any(
        evaluate_deck_card_retention(c, deck=deck, character=character, is_transform=False, arch=deck_arch) <= -500
        for c in deck
    )
    elite_min_hp_pct = float(get_macro_param("elite_min_hp_pct", 0.72))
    elite_min_deck_power = int(get_macro_param("elite_min_deck_power", 3))
    rest_hp_thresh = float(get_macro_param("rest_hp_threshold", 0.48))
    shop_hungry_gold = int(get_macro_param("shop_hungry_gold_threshold", 115))

    ready_for_elite = (hp_pct >= elite_min_hp_pct and (deck_power >= elite_min_deck_power or good_potions >= 1))
    map_act_id = str(map_data.get("act_id") or run_data.get("act_id") or (pool_profile or {}).get("act_id") or "").upper()
    is_underdocks = False
    if "UNDERDOCKS" in map_act_id:
        is_underdocks = True
        act_biome = "UNDERDOCKS"
    elif "OVERGROWTH" in map_act_id:
        act_biome = "OVERGROWTH"
    elif "HIVE" in map_act_id:
        act_biome = "HIVE"
    elif "GLORY" in map_act_id:
        act_biome = "GLORY"
    elif cur_act == 1:
        is_underdocks = any(k in boss_id for k in ["WATERFALL", "FYSH", "LAGAVULIN_MATRIARCH"])
        act_biome = "UNDERDOCKS" if is_underdocks else "OVERGROWTH"
    elif cur_act == 2:
        act_biome = "ACT2"
    else:
        act_biome = "ACT3"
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

    def _update_route_tracking(chosen_opt):
        leads = chosen_opt.get("leads_to", [])
        run_history["next_node_forced_elite"] = bool(leads and all(l.get("type") == "Elite" for l in leads))
        run_history["next_node_is_boss"] = bool(leads and any(l.get("type") == "Boss" for l in leads))
        def _min_dist(sc, sr, target_type, max_steps=3):
            frontier = [(sc, sr, 0)]
            seen = {(sc, sr)}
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
                        cn = node_lookup.get((nc, nr))
                        if cn and cn.get("type") == target_type:
                            return dist + 1
                        if (nc, nr) not in seen:
                            seen.add((nc, nr))
                            frontier.append((nc, nr, dist + 1))
            return 99
        bc, br = chosen_opt.get("col", 0), chosen_opt.get("row", current_floor)
        s_dist = _min_dist(bc, br, "Shop", 3)
        r_dist = _min_dist(bc, br, "RestSite", 2)
        if s_dist == 99 and any(l.get("type") == "Shop" for l in leads):
            s_dist = 1
        if r_dist == 99 and any(l.get("type") == "RestSite" for l in leads):
            r_dist = 1
        run_history["route_context"] = {
            "has_shop_ahead": s_dist <= 3,
            "has_rest_ahead": r_dist <= 2,
            "shop_distance": s_dist,
            "rest_distance": r_dist,
            "act_boss": eff_boss_id,
            "act_bosses": list(run_history.get("act_bosses") or ([eff_boss_id] if eff_boss_id else [])),
            "boss_prep": boss_prep_brief,
            **({"upcoming_pool_profile": pool_profile} if pool_profile is not None else {}),
        }
    inj_map = consume_ooc_decision(
        state, session_cache, ("map", "out_of_combat_map", "out_of_combat"), ("map_decision",)
    )
    if inj_map is not None:
        raw_idx = inj_map if isinstance(inj_map, int) else (
            inj_map.get("node_index")
            if isinstance(inj_map, dict) and inj_map.get("node_index") is not None
            else (
                inj_map.get("option_idx")
                if isinstance(inj_map, dict) and inj_map.get("option_idx") is not None
                else (inj_map.get("index") if isinstance(inj_map, dict) else None)
            )
        )
        chosen_opt = None
        if raw_idx is not None:
            try:
                req_idx = int(raw_idx)
                chosen_opt = next((o for o in next_options if o.get("index") == req_idx), None)
                if chosen_opt is None and 0 <= req_idx < len(next_options):
                    chosen_opt = next_options[req_idx]
            except (TypeError, ValueError):
                chosen_opt = None
        if chosen_opt is not None:
            run_history["_pending_map_transition"] = None
            _update_route_tracking(chosen_opt)
            res = api_post({"action": "choose_map_node", "index": chosen_opt.get("index", 0)})
            log(f"AI Map Choice: {chosen_opt.get('type')} at ({chosen_opt.get('col')},{chosen_opt.get('row')}) -> {res.get('status')}")
            if (res or {}).get("status") != "error":
                run_history["_pending_map_transition"] = {
                    "act": cur_act,
                    "floor": cur_floor,
                    "row": chosen_opt.get("row"),
                    "options_sig": cur_options_sig,
                    "skips": 0,
                }
            if _should_sleep:
                time.sleep(1.0)
            return

    pending = run_history.get("_pending_map_transition")
    if isinstance(pending, dict):
        same_act = pending.get("act") == cur_act
        same_floor = pending.get("floor") == cur_floor
        same_single_row = (
            len(next_options) == 1
            and next_options[0].get("row") is not None
            and next_options[0].get("row") == pending.get("row")
        )
        prev_sig = pending.get("options_sig") or []
        same_or_subset_opts = bool(cur_options_sig) and bool(prev_sig) and all(
            item in prev_sig for item in cur_options_sig
        )
        if same_act and (same_single_row or (same_floor and same_or_subset_opts)) and int(pending.get("skips", 0)) < 12:
            pending["skips"] = int(pending.get("skips", 0)) + 1
            if _should_sleep:
                time.sleep(0.15)
            return None
        run_history["_pending_map_transition"] = None
    if yield_for_agent:
        outlook = compile_route_outlook(map_data)
        if len(next_options) == 1 and outlook and not outlook[0].get("requires_wing_boots"):
            only_opt = next_options[0]
            _update_route_tracking(only_opt)
            res = api_post({"action": "choose_map_node", "index": only_opt.get("index", 0)})
            log(f"Auto-advanced single map path: {only_opt.get('type')} at ({only_opt.get('col')},{only_opt.get('row')}) -> {res.get('status')}")
            if (res or {}).get("status") != "error":
                run_history["_pending_map_transition"] = {
                    "act": cur_act,
                    "floor": cur_floor,
                    "row": only_opt.get("row"),
                    "options_sig": cur_options_sig,
                    "skips": 0,
                }
            if _should_sleep:
                time.sleep(1.0)
            return
        return {
            "status": "YIELD_FOR_AGENT",
            "yield_type": "OUT_OF_COMBAT_DECISION",
            "screen_type": "map",
            "boss": eff_boss_id,
            "bosses": list(run_history.get("act_bosses") or ([eff_boss_id] if eff_boss_id else [])),
            "boss_prep": boss_prep_brief,
            **({"upcoming_pool_profile": pool_profile} if pool_profile is not None else {}),
            "route_outlook": outlook,
            "deck_profile": compile_deck_profile(deck, relics=player.get("relics"), character=character),
            "player": {
                "hp": hp,
                "max_hp": max_hp,
                "gold": gold,
                "winged_boots_charges": winged_charges,
            },
            "actuarial_advisory": safe_advisory(state),
        }

    # Optional Track 2: Quantile Risk Gate map scoring overlay
    rg_map_risks = None
    try:
        from . import risk_gate
        if risk_gate.is_risk_gate_cruise_enabled() and deck:
            rg_model = risk_gate.load_risk_gate(character, build_id=build_id_str or "v0.115.0")
            if rg_model is not None:
                raw_asc_m = run_data.get("ascension") if run_data.get("ascension") is not None else run_history.get("ascension")
                rg_map_pool = monster_engine.resolve_risk_gate_pool_profile(state, run_history, base_pool=pool_profile)
                rg_map_risks = risk_gate.evaluate_map_room_risks(
                    rg_model,
                    deck=deck, relics=player.get("relics"), potions=potions,
                    hp=hp, max_hp=max_hp, gold=gold, act=cur_act, floor=cur_floor,
                    ascension=int(raw_asc_m) if raw_asc_m is not None else 10,
                    upcoming_pool_profile=rg_map_pool,
                    safety_floor_hp=risk_gate.get_safety_floor_hp(),
                    lethal_prob_veto=risk_gate.get_lethal_prob_veto(),
                )
    except Exception:
        rg_map_risks = None

    _p3_map_on = os.environ.get("STS2_PHASE3_MECH_V1", "1") != "0"
    _has_meal_ticket = _p3_map_on and player_has_relic(player, "MEAL_TICKET")
    _has_active_maw_bank_map = _p3_map_on and any(
        isinstance(r, dict)
        and "MAW_BANK" in str(r.get("id") or r.get("relic_id") or r.get("name") or "").upper().replace(" ", "_")
        and not r.get("used_up")
        and str(r.get("status") or "").lower() != "disabled"
        for r in (player.get("relics") or [])
    )
    _has_planisphere = _p3_map_on and player_has_relic(player, "PLANISPHERE")
    _has_juzu = _p3_map_on and player_has_relic(player, "JUZU_BRACELET")
    _has_prayer_wheel = _p3_map_on and player_has_relic(player, "PRAYER_WHEEL")
    _has_elite_combat_relic = _p3_map_on and (
        player_has_relic(player, "SLING_OF_COURAGE") or player_has_relic(player, "TORMENTOUS_COLLAR")
    )
    _has_elite_reward_relic = _p3_map_on and (
        player_has_relic(player, "WHITE_STAR")
        or player_has_relic(player, "BLACK_STAR")
        or player_has_relic(player, "SWORD_OF_STONE")
    )

    def base_node_score(ntype, row_val, is_lookahead=False):
        if ntype == "Boss":
            return 0 if is_lookahead else 1000
        if ntype == "RestSite":
            rg_rest_bonus = 0
            if rg_map_risks is not None:
                el_let = rg_map_risks["elite"]["lethal_prob"]
                mo_let = rg_map_risks["monster"]["lethal_prob"]
                bo_let = rg_map_risks["boss"]["lethal_prob"]
                if mo_let >= 0.12 or (bo_let >= 0.25 and monster_engine.compute_act_relative_floor(cur_floor, act=cur_act) >= 11):
                    rg_rest_bonus = 75 if not is_lookahead else 35
                elif el_let >= 0.28 and hp_pct < 0.72:
                    rg_rest_bonus = 40 if not is_lookahead else 18
            if hp <= 22 or hp_pct <= 0.35:
                return 260 + rg_rest_bonus
            return (140 if hp_pct < rest_hp_thresh else 98) + rg_rest_bonus
        if ntype == "Shop":
            # Lord's Parasol (sts2.dll IL): entering MerchantRoom auto-purchases ALL cards/relics/potions/removal for FREE!
            if player_has_relic(player, "LORDS_PARASOL"):
                return 210 if not is_lookahead else 140
            # Shop is a 0-damage combat-avoidance floor, Curse purge stop, potion stop, and early deck-power spike!
            safety_bonus = 35 if hp_pct < 0.58 else (18 if hp_pct < 0.70 else 0)
            if _has_meal_ticket:
                safety_bonus += (42 if hp_pct < 0.55 else (26 if hp_pct < 0.72 else 8))
            if rg_map_risks is not None and rg_map_risks["monster"]["lethal_prob"] >= 0.10 and gold >= 50:
                safety_bonus += 28
            hungry_bonus = 18 if (gold >= shop_hungry_gold and deck_power <= 3 and not is_lookahead) else 0
            curse_purge_bonus = 50 if (has_removable_curse and gold >= 80) else 0
            # Maw Bank (sts2.dll): +12 Gold per room until buying in a Shop -> avoid early low-gold shops
            maw_pen = (
                (-35 if not is_lookahead else -20)
                if (_has_active_maw_bank_map and gold < 200 and hp_pct >= 0.60 and not has_removable_curse and cur_floor < 30)
                else 0
            )
            if gold >= 200:
                return 105 + safety_bonus + hungry_bonus + curse_purge_bonus + maw_pen
            if gold >= 140:
                return 88 + safety_bonus + hungry_bonus + curse_purge_bonus + maw_pen
            if gold >= 95:
                return 70 + safety_bonus + hungry_bonus + curse_purge_bonus + maw_pen
            if gold >= 50:
                return 55 + safety_bonus + curse_purge_bonus + maw_pen
            return (68 if hp_pct < 0.55 else 20) + (_has_meal_ticket * (25 if hp_pct < 0.72 else 0)) + maw_pen
        if ntype == "Treasure":
            return 85
        if ntype == "Elite":
            rg_el_adj = 0.0
            if rg_map_risks is not None:
                el = rg_map_risks["elite"]
                el_let = float(el.get("lethal_prob") or 0.0)
                el_rem90 = float(el.get("rem_hp_p90") or 0.0)
                sf_hp = float(risk_gate.get_safety_floor_hp())
                # Hard veto ONLY on genuinely high lethal probability or near-zero worst-case remaining HP;
                # borderline p90 tail shortfalls use a smooth penalty instead of a 300+ point cliff.
                if el_let >= float(risk_gate.get_lethal_prob_veto()) or el_rem90 <= 2.0:
                    return -110 if is_lookahead else -240
                if el_rem90 < sf_hp:
                    rg_el_adj -= (sf_hp - el_rem90) * 6.0
                if el_let > 0.08:
                    rg_el_adj -= (el_let - 0.08) * 300.0
            _el_relic_bonus = (16 if _has_elite_combat_relic else 0) + (24 if _has_elite_reward_relic else 0)
            _eff_ready_el = ready_for_elite or (_has_elite_combat_relic and hp_pct >= (elite_min_hp_pct - 0.08) and deck_power >= 2)
            if is_lookahead:
                base_el = (35 + _el_relic_bonus * 0.5) if _eff_ready_el else (-45 if hp_pct >= 0.65 else -95)
                if rg_map_risks is not None and _eff_ready_el and rg_map_risks["elite"]["lethal_prob"] < 0.08 and rg_map_risks["elite"]["rem_hp_p90"] >= 18:
                    base_el += 15
                return base_el + rg_el_adj * 0.5
            if row_val <= 5 or hp_pct < (elite_min_hp_pct - (0.08 if _has_elite_combat_relic else 0.04)) or not _eff_ready_el:
                return -180
            if row_val >= 13 and (hp_pct < (0.76 if _has_elite_combat_relic else 0.82) or deck_power < 5):
                return -90
            base_el = (92 if (hp_pct >= 0.80 and good_potions >= 1) else 76) + _el_relic_bonus
            if rg_map_risks is not None and rg_map_risks["elite"]["lethal_prob"] < 0.08 and rg_map_risks["elite"]["rem_hp_p90"] >= 18:
                base_el += 20
            return base_el + rg_el_adj
        if ntype == "Unknown":
            _unk_p3_adj = 0
            if _has_planisphere:
                _unk_p3_adj += (30 if hp_pct < 0.70 else 18)
            if _has_juzu:
                if hp_pct < 0.60:
                    _unk_p3_adj += 20
                elif deck_power < 3 and hp_pct >= 0.75 and row_val <= 7:
                    _unk_p3_adj -= 10
            if row_val <= 2:
                return 54 + _unk_p3_adj
            biome_adj = -6 if is_underdocks else 8
            if hp_pct < 0.58:
                return 84 + biome_adj + _unk_p3_adj
            if hp_pct < 0.75:
                return 68 + biome_adj + _unk_p3_adj
            return 62 + biome_adj + _unk_p3_adj
        if ntype == "Monster":
            _mon_p3_adj = (18 if not is_lookahead else 10) if (_has_prayer_wheel and hp_pct >= 0.65) else 0
            if row_val <= 2:
                return 72 + _mon_p3_adj
            dev_bonus = 12 if (deck_power < 3 and row_val <= 7 and hp_pct >= 0.65) else 0
            if hp_pct < 0.52:
                return 25
            if hp_pct < 0.70:
                return 48 + dev_bonus + _mon_p3_adj
            return 58 + dev_bonus + _mon_p3_adj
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
        "act_boss": eff_boss_id,
        "act_bosses": list(run_history.get("act_bosses") or ([eff_boss_id] if eff_boss_id else [])),
        "boss_prep": boss_prep_brief,
        **({"upcoming_pool_profile": pool_profile} if pool_profile is not None else {}),
    }
    opts_str = ", ".join([f"{o.get('type')}({o.get('col')},{o.get('row')}): {score_node(o)}" for o in next_options])
    log(f"Map decision [{act_biome}->{boss_id or 'BOSS'}]: picked {best_opt.get('type')} at ({best_opt.get('col')},{best_opt.get('row')}) [Score {score_node(best_opt)}, MinElites={min_elites_to_boss(best_opt.get('col',0), best_opt.get('row',0))}]. Available: [{opts_str}], HP: {hp}/{max_hp}, Gold: {gold}")
    res = api_post({"action": "choose_map_node", "index": idx})
    log(f"Traveled to node {best_opt.get('type')} at ({best_opt.get('col')},{best_opt.get('row')}) -> {res.get('status')}")
    if (res or {}).get("status") != "error":
        run_history["_pending_map_transition"] = {
            "act": cur_act,
            "floor": cur_floor,
            "row": best_opt.get("row"),
            "options_sig": cur_options_sig,
            "skips": 0,
        }
    if _should_sleep:
        time.sleep(1.0)


def _get_rest_site_relic_flags(player):
    relics = player.get("relics") or [] if isinstance(player, dict) else []
    r_ids = set()
    for r in relics:
        if isinstance(r, dict):
            rid = str(r.get("id") or r.get("relic_id") or r.get("name") or "").upper()
        else:
            rid = str(r or "").upper()
        rid = rid.replace("RELIC.", "").replace(" ", "_").replace("-", "_").strip()
        if rid:
            r_ids.add(rid)
    has_tent = any("MINIATURE_TENT" in x for x in r_ids)
    has_pillow = any("REGAL_PILLOW" in x for x in r_ids)
    has_humidifier = any("STONE_HUMIDIFIER" in x for x in r_ids)
    has_dream_catcher = any("DREAM_CATCHER" in x for x in r_ids)
    has_tiny_mailbox = any("TINY_MAILBOX" in x for x in r_ids)
    has_shovel = any("SHOVEL" in x for x in r_ids)
    has_girya = any("GIRYA" in x for x in r_ids)
    has_cleaver = any("MEAT_CLEAVER" in x for x in r_ids)
    has_candle = any("PUMPKIN_CANDLE" in x for x in r_ids)
    has_tea_set = any("VENERABLE_TEA_SET" in x for x in r_ids)
    has_feather = any("ETERNAL_FEATHER" in x for x in r_ids)
    has_pantograph = any("PANTOGRAPH" in x and "FAKE" not in x for x in r_ids)
    has_blood_vial = any("BLOOD_VIAL" in x and "FAKE" not in x for x in r_ids)
    has_fake_blood_vial = any("FAKE_BLOOD_VIAL" in x for x in r_ids)
    has_royal_poison = any("ROYAL_POISON" in x for x in r_ids)
    has_stone_cracker = any("STONE_CRACKER" in x and "FAKE" not in x for x in r_ids)
    has_bath_robes = any(
        isinstance(r, dict)
        and "BATH_ROBES" in str(r.get("id") or r.get("relic_id") or r.get("name") or "").upper().replace(" ", "_")
        and not r.get("used_up")
        and str(r.get("status") or "").lower() != "disabled"
        for r in relics
    ) or any("BATH_ROBES" in x for x in r_ids if not any(isinstance(r, dict) and "BATH_ROBES" in str(r.get("id") or r.get("relic_id") or r.get("name") or "").upper().replace(" ", "_") for r in relics))
    return {
        "relic_ids": r_ids,
        "has_tent": has_tent,
        "has_pillow": has_pillow,
        "has_humidifier": has_humidifier,
        "has_dream_catcher": has_dream_catcher,
        "has_tiny_mailbox": has_tiny_mailbox,
        "has_shovel": has_shovel,
        "has_girya": has_girya,
        "has_cleaver": has_cleaver,
        "has_candle": has_candle,
        "has_tea_set": has_tea_set,
        "has_feather": has_feather,
        "has_pantograph": has_pantograph,
        "has_bath_robes": has_bath_robes,
        "has_blood_vial": has_blood_vial,
        "has_fake_blood_vial": has_fake_blood_vial,
        "has_royal_poison": has_royal_poison,
        "has_stone_cracker": has_stone_cracker,
        "rest_has_non_hp_reward": has_humidifier or has_dream_catcher or has_tiny_mailbox,
    }


def _card_is_innate(card) -> bool:
    if not isinstance(card, dict):
        return False
    for kw in (card.get("keywords") or []):
        kw_s = str(kw.get("name") or kw.get("id") or "" if isinstance(kw, dict) else kw).lower()
        if "innate" in kw_s:
            return True
    return bool(re.search(r"\binnate\b", str(card.get("description") or "").lower()))


def _is_rest_site_boss_ahead(state, current_floor: int) -> bool:
    if run_history.get("next_node_is_boss") or (isinstance(state, dict) and state.get("next_node_is_boss")):
        return True
    map_data = (state.get("map") or {}) if isinstance(state, dict) else {}
    next_opts = map_data.get("next_options") or []
    if any(str(o.get("type") or "").strip().lower() == "boss" for o in next_opts if isinstance(o, dict)):
        return True
    curr_pos = map_data.get("current_position") or {}
    nodes = map_data.get("nodes") or []
    if curr_pos and nodes:
        node_lookup = {
            (nd.get("col"), nd.get("row")): nd
            for nd in nodes
            if isinstance(nd, dict) and nd.get("col") is not None and nd.get("row") is not None
        }
        cur_nd = node_lookup.get((curr_pos.get("col"), curr_pos.get("row")))
        if cur_nd:
            for ch in (cur_nd.get("children") or []):
                if isinstance(ch, (list, tuple)) and len(ch) >= 2:
                    cnd = node_lookup.get((ch[0], ch[1]))
                    if cnd and str(cnd.get("type") or "").strip().lower() == "boss":
                        return True
    cur_act = int((state.get("run") or {}).get("act") or run_history.get("act") or 1)
    return monster_engine.is_boss_ahead_by_floor(cur_act, current_floor)


def _compute_combat_entry_hp(hp: int, max_hp: int, relic_flags: dict, boss_ahead: bool) -> int:
    if boss_ahead and relic_flags.get("has_bath_robes"):
        # sts2.dll BathRobes.cs: BeforeCombatStart in Boss room heals to full MaxHP!
        return max(1, int(max_hp))
    delta = 0
    if boss_ahead and relic_flags.get("has_pantograph"):
        delta += 25
    if relic_flags.get("has_blood_vial"):
        delta += 2
    if relic_flags.get("has_fake_blood_vial"):
        delta += 1
    if relic_flags.get("has_royal_poison"):
        delta -= 4
    return max(1, min(max(1, int(max_hp)), int(hp) + delta))


def _deck_has_cook_junk(deck, character=""):
    if not deck or len(deck) < 2:
        return False
    junk_cnt = 0
    for c in deck:
        if not isinstance(c, dict):
            continue
        if c.get("is_removable") is False:
            continue
        ctype = str(c.get("type") or "")
        cid = str(c.get("id") or "").upper().replace("CARD.", "").strip()
        if is_status_or_curse_id(cid, ctype):
            junk_cnt += 1
            continue
        if evaluate_deck_card_retention(c, deck=deck, character=character, is_transform=False) < 40.0:
            junk_cnt += 1
    return junk_cnt >= 2


def handle_rest_site(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    api_post = api_post_fn or _default_api_post
    _should_sleep = api_post is _default_api_post
    rest_data = state.get("rest_site", {})
    if rest_data.get("is_animating"):
        if _should_sleep:
            time.sleep(0.3)
        return

    options = rest_data.get("options", [])
    player = state.get("player", {}) or {}
    hp = int(player.get("hp", 50) or 0)
    max_hp = max(1, int(player.get("max_hp", 75) or 75))
    hp_pct = hp / max_hp
    current_floor = int((state.get("run") or {}).get("floor") or run_history.get("floor") or 1)
    relic_flags = _get_rest_site_relic_flags(player)
    rest_has_non_hp_reward = relic_flags["rest_has_non_hp_reward"]
    boss_ahead = _is_rest_site_boss_ahead(state, current_floor)
    combat_entry_hp = _compute_combat_entry_hp(hp, max_hp, relic_flags, boss_ahead)
    entry_hp_pct = combat_entry_hp / max_hp

    rest_opt = None
    smith_opt = None
    other_opt = None
    enabled_by_idx = {}
    enabled_by_id = {}
    for opt in options:
        opt_id = str(opt.get("id") or "").upper().strip()
        opt_enabled = bool(opt.get("is_enabled", False) or opt.get("enabled", False))
        if not opt_enabled:
            continue
        enabled_by_idx[opt.get("index")] = opt
        if opt_id:
            enabled_by_id[opt_id] = opt
        if opt_id in ("HEAL", "REST") or (rest_opt is None and "HEAL" in opt_id):
            rest_opt = opt
        elif opt_id in ("SMITH", "UPGRADE") or (smith_opt is None and ("SMITH" in opt_id or "UPGRADE" in opt_id)):
            smith_opt = opt
        elif not other_opt:
            other_opt = opt

    can_proceed = bool(rest_data.get("can_proceed"))
    deck_cache = None

    def _get_deck():
        nonlocal deck_cache
        if deck_cache is None:
            deck_cache = get_current_deck(state)
        return deck_cache

    # With Miniature Tent, ProceedButton becomes enabled immediately after the 1st choice
    # while remaining options stay in `options`. Only auto-proceed if no actionable options remain.
    if can_proceed:
        actionable_remaining = []
        for opt in enabled_by_idx.values():
            oid = str(opt.get("id") or "").upper().strip()
            if opt is rest_opt:
                if hp < max_hp or rest_has_non_hp_reward:
                    actionable_remaining.append(opt)
            elif oid == "COOK" and not yield_for_agent:
                if _deck_has_cook_junk(_get_deck(), character=player.get("character", run_history.get("character", ""))):
                    actionable_remaining.append(opt)
            else:
                actionable_remaining.append(opt)
        if not actionable_remaining:
            run_history["_rest_empty_polls"] = 0
            res = api_post({"action": "proceed"})
            log(f"Proceeding from campfire -> {res.get('status')}")
            if _should_sleep:
                time.sleep(1.0)
            return

    if not options:
        empty_polls = int(run_history.get("_rest_empty_polls") or 0) + 1
        run_history["_rest_empty_polls"] = empty_polls
        if empty_polls < 15:
            if _should_sleep:
                time.sleep(0.3)
            return
        log("RestSite remained empty (no options, can_proceed=false) after 15 polls; exposing state")
    else:
        run_history["_rest_empty_polls"] = 0

    inj_rest = consume_ooc_decision(
        state, session_cache, ("rest_site", "campfire", "out_of_combat"), ("rest_decision", "rest_site_decision")
    )
    if inj_rest is not None:
        dec = (
            str(inj_rest.get("decision") or inj_rest.get("action") or "").lower()
            if isinstance(inj_rest, dict)
            else str(inj_rest).lower()
        )
        opt_idx = (
            inj_rest.get("option_index")
            if (isinstance(inj_rest, dict) and inj_rest.get("option_index") is not None)
            else (inj_rest.get("index") if isinstance(inj_rest, dict) else None)
        )
        if dec in ("proceed", "skip", "leave"):
            api_post({"action": "proceed"})
            if _should_sleep:
                time.sleep(0.8)
            return
        if dec in ("smith", "upgrade"):
            target_opt = enabled_by_idx.get(opt_idx) or smith_opt
            if target_opt is not None:
                smith_target_id = (inj_rest.get("target_card_id") or inj_rest.get("card_id")) if isinstance(inj_rest, dict) else None
                smith_target_idx = inj_rest.get("target_card_index") if isinstance(inj_rest, dict) else None
                hp_cur = int(player.get("hp") or 0)
                hp_max = max(1, int(player.get("max_hp") or 80))
                greedy_ctx = None
                if hp_cur <= 0.55 * hp_max:
                    target_label = None
                    for dc in _get_deck() or []:
                        if not isinstance(dc, dict):
                            continue
                        dc_id = str(dc.get("id") or "").upper().replace("CARD.", "").strip()
                        if smith_target_id and dc_id == str(smith_target_id).upper().replace("CARD.", "").strip():
                            target_label = str(dc.get("name") or smith_target_id)
                            break
                        if smith_target_idx is not None and dc.get("index") == smith_target_idx:
                            target_label = str(dc.get("name") or dc_id or "Card")
                            break
                    if not target_label and smith_target_id:
                        target_label = str(smith_target_id).replace("_", " ").title()
                    if target_label:
                        append_decision_journal(
                            f"F{run_history.get('floor', 1)} RestSite ({hp_cur}/{hp_max} HP): chose Smith ({target_label}) over Rest"
                        )
                    else:
                        greedy_ctx = {"floor": run_history.get('floor', 1), "hp": hp_cur, "max_hp": hp_max}
                res = api_post({"action": "choose_rest_option", "index": target_opt["index"]})
                log(f"AI Campfire Smith -> {res.get('status')}")
                if isinstance(res, dict) and res.get("status") == "ok":
                    set_ooc_binding(
                        session_cache,
                        "rest_smith",
                        {
                            "action": "smith",
                            "target_card_id": smith_target_id,
                            "target_card_index": smith_target_idx,
                            "log_greedy_smith": greedy_ctx,
                        },
                    )
                if _should_sleep:
                    time.sleep(1.0)
                return
        elif dec in ("rest", "heal"):
            target_opt = enabled_by_idx.get(opt_idx) or rest_opt
            if target_opt is not None:
                res = api_post({"action": "choose_rest_option", "index": target_opt["index"]})
                log(f"AI Campfire Rest -> {res.get('status')}")
                if _should_sleep:
                    time.sleep(1.0)
                return
        elif dec == "cook" or (opt_idx in enabled_by_idx and str(enabled_by_idx[opt_idx].get("id") or "").upper() == "COOK"):
            target_opt = enabled_by_idx.get(opt_idx) or enabled_by_id.get("COOK")
            if target_opt is not None:
                res = api_post({"action": "choose_rest_option", "index": target_opt["index"]})
                log(f"AI Campfire Cook -> {res.get('status')}")
                if isinstance(res, dict) and res.get("status") == "ok":
                    if isinstance(inj_rest, dict) and (
                        inj_rest.get("target_card_ids") or inj_rest.get("target_card_id") or inj_rest.get("target_card_index") is not None
                    ):
                        set_ooc_binding(
                            session_cache,
                            "event_card_select",
                            {
                                "action": "cook",
                                "target_card_ids": inj_rest.get("target_card_ids"),
                                "target_card_id": inj_rest.get("target_card_id"),
                                "target_card_index": inj_rest.get("target_card_index"),
                            },
                        )
                if _should_sleep:
                    time.sleep(1.0)
                return
        elif dec in ("dig", "lift", "train", "kindle", "clone", "hatch", "evolve", "restore", "mend"):
            want_id = "LIFT" if dec == "train" else dec.upper()
            target_opt = enabled_by_idx.get(opt_idx) or enabled_by_id.get(want_id)
            if target_opt is not None:
                res = api_post({"action": "choose_rest_option", "index": target_opt["index"]})
                log(f"AI Campfire {want_id.title()} -> {res.get('status')}")
                if _should_sleep:
                    time.sleep(1.0)
                return
        elif opt_idx in enabled_by_idx:
            res = api_post({"action": "choose_rest_option", "index": opt_idx})
            log(f"AI Campfire Option {opt_idx} -> {res.get('status')}")
            if _should_sleep:
                time.sleep(1.0)
            return

    if yield_for_agent:
        deck = _get_deck()
        character = player.get("character", run_history.get("character", ""))
        upgradable_non_innate_cnt = sum(1 for c in deck if is_card_upgradable(c) and not _card_is_innate(c))
        est_heal = int(max_hp * 0.30) + (15 if relic_flags["has_pillow"] else 0)
        rest_relic_notes = []
        if relic_flags["has_tent"] or (can_proceed and bool(enabled_by_idx)):
            rest_relic_notes.append("MINIATURE_TENT: choose any number of options before proceeding")
        if relic_flags["has_pillow"]:
            rest_relic_notes.append("REGAL_PILLOW: +15 extra HP when Resting")
        if relic_flags["has_humidifier"]:
            rest_relic_notes.append("STONE_HUMIDIFIER: +5 Max HP when Resting")
        if relic_flags["has_dream_catcher"]:
            rest_relic_notes.append("DREAM_CATCHER: extra card reward when Resting")
        if relic_flags["has_tiny_mailbox"]:
            rest_relic_notes.append("TINY_MAILBOX: random potion when Resting")
        if relic_flags["has_tea_set"]:
            rest_relic_notes.append("VENERABLE_TEA_SET: extra Energy on turn 1 of next combat")
        if relic_flags["has_pantograph"]:
            rest_relic_notes.append(
                f"PANTOGRAPH: +25 HP at start of Boss combat ({f'Boss ahead -> entry HP {combat_entry_hp}/{max_hp}' if boss_ahead else 'inactive until Boss'})"
            )
        if relic_flags["has_blood_vial"]:
            rest_relic_notes.append("BLOOD_VIAL: +2 HP at start of each combat")
        if relic_flags["has_fake_blood_vial"]:
            rest_relic_notes.append("FAKE_BLOOD_VIAL: +1 HP at start of each combat")
        if relic_flags["has_royal_poison"]:
            rest_relic_notes.append("ROYAL_POISON: -4 HP at start of each combat")
        if relic_flags["has_stone_cracker"]:
            rest_relic_notes.append(
                f"STONE_CRACKER: upgrades 2 random Draw Pile cards at combat start ({upgradable_non_innate_cnt} upgradable non-Innate card(s) left; Smith redundant if <=2)"
            )
        rest_rc = dict(
            state.get("route_context")
            or run_history.get("route_context")
            or (
                {"act_boss": run_history.get("act_boss", ""), "boss_prep": monster_engine.get_boss_prep_profile(run_history.get("act_boss", ""))}
                if run_history.get("act_boss")
                else {}
            )
        )
        rest_pool_prof = monster_engine.resolve_upcoming_pool_profile(state, run_history)
        if rest_pool_prof is not None and "upcoming_pool_profile" not in rest_rc:
            rest_rc["upcoming_pool_profile"] = rest_pool_prof
        return {
            "status": "YIELD_FOR_AGENT",
            "yield_type": "OUT_OF_COMBAT_DECISION",
            "screen_type": "rest_site",
            "can_proceed": can_proceed,
            "has_miniature_tent": bool(relic_flags["has_tent"] or (can_proceed and bool(enabled_by_idx))),
            "rest_relics": rest_relic_notes,
            "estimated_rest_heal": est_heal,
            "estimated_combat_entry_hp": combat_entry_hp,
            "boss_ahead": bool(boss_ahead),
            "options": [
                {
                    "index": o.get("index"),
                    "id": o.get("id", ""),
                    "name": o.get("name", ""),
                    "description": o.get("description", ""),
                    "is_enabled": bool(o.get("is_enabled") or o.get("enabled")),
                }
                for o in options
            ],
            "upgrade_candidates": compile_upgrade_candidates(deck),
            "deck_profile": compile_deck_profile(deck, relics=player.get("relics"), character=character),
            "player": {"hp": hp, "max_hp": max_hp, "gold": player.get("gold", 0)},
            "route_context": rest_rc,
            "actuarial_advisory": safe_advisory(state),
        }

    forced_elite_ahead = run_history.get("next_node_forced_elite", False)
    act_num = state.get("run", {}).get("act", run_history.get("act", 1))
    act_boss = str(run_history.get("act_boss") or (state.get("route_context") or {}).get("act_boss") or "").upper()
    boss_list = [str(b).upper() for b in (run_history.get("act_bosses") or (state.get("route_context") or {}).get("act_bosses") or []) if b]
    if act_boss and act_boss not in boss_list:
        boss_list.append(act_boss)
    boss_hp_delta = max(
        (monster_engine.get_boss_rest_hp_delta(b_id, cur_floor=current_floor, boss_ahead=boss_ahead) for b_id in boss_list),
        default=0.0,
    )

    rest_hp_thresh = float(get_macro_param("rest_hp_threshold", 0.48))
    act2_rest_thresh = float(get_macro_param("act2_rest_hp_threshold", 0.58)) + (boss_hp_delta if act_num >= 2 else 0.0)
    boss_rest_thresh = float(get_macro_param("boss_rest_hp_threshold", 0.72)) + boss_hp_delta
    elite_rest_thresh = float(get_macro_param("forced_elite_rest_hp_threshold", 0.72))
    can_meaningfully_rest = bool(rest_opt) and ((hp < max_hp - 2) or rest_has_non_hp_reward)
    critical_floor_hp = min(18, int(max_hp * 0.28))
    needs_emergency_heal = bool(rest_opt) and (hp < max_hp - 2) and (
        combat_entry_hp <= critical_floor_hp
        or entry_hp_pct < rest_hp_thresh
        or (act_num >= 2 and entry_hp_pct < act2_rest_thresh)
        or (boss_ahead and entry_hp_pct < boss_rest_thresh)
        or (forced_elite_ahead and entry_hp_pct < elite_rest_thresh)
    )
    # Optional Track 2: Quantile Risk Gate counterfactual Rest vs Smith override
    if rest_opt and (hp < max_hp - 2):
        try:
            from . import risk_gate
            if risk_gate.is_risk_gate_cruise_enabled():
                r_char = player.get("character", run_history.get("character", ""))
                r_bid = str((state.get("run") or {}).get("build_id") or run_history.get("game_version") or "v0.115.0")
                rg_model = risk_gate.load_risk_gate(r_char, build_id=r_bid)
                if rg_model is not None:
                    r_deck = _get_deck()
                    r_asc = (state.get("run") or {}).get("ascension")
                    if r_asc is None:
                        r_asc = run_history.get("ascension")
                    heal_amt = max(1, int(max_hp * 0.30)) + (15 if relic_flags.get("has_pillow") else 0)
                    tgt_rt = "boss" if boss_ahead else ("elite" if forced_elite_ahead else "monster")
                    rvs = risk_gate.evaluate_rest_vs_smith(
                        rg_model,
                        deck=r_deck, relics=player.get("relics"), potions=player.get("potions"),
                        hp=combat_entry_hp, max_hp=max_hp, gold=int(player.get("gold") or 0),
                        act=act_num, floor=current_floor,
                        ascension=int(r_asc) if r_asc is not None else 10,
                        heal_amount=heal_amt,
                        target_room_type=tgt_rt,
                        encounter_profile={"encounter_id": act_boss} if (boss_ahead and act_boss) else None,
                        safety_floor_hp=risk_gate.get_safety_floor_hp(),
                        lethal_prob_veto=risk_gate.get_lethal_prob_veto(),
                    )
                    if rvs["recommend_rest"]:
                        needs_emergency_heal = True
                        log(
                            f"[RiskGate Rest] Vetoed Smith -> Rest "
                            f"(smith_let={rvs['smith']['lethal_prob']:.2f}, rest_let={rvs['rest']['lethal_prob']:.2f}, "
                            f"rem90={rvs['smith']['rem_hp_p90']:.1f}->{rvs['rest']['rem_hp_p90']:.1f})"
                        )
                    elif (
                        smith_opt is not None
                        and combat_entry_hp > critical_floor_hp
                        and rvs["smith"]["lethal_prob"] <= 0.05
                        and rvs["smith"]["rem_hp_p90"] >= risk_gate.get_safety_floor_hp() + 12
                    ):
                        needs_emergency_heal = False
                        log(
                            f"[RiskGate Rest] Safe for Smith "
                            f"(smith_let={rvs['smith']['lethal_prob']:.2f}, rem90={rvs['smith']['rem_hp_p90']:.1f})"
                        )
        except Exception:
            pass
    skip_redundant_smith = False
    if smith_opt and relic_flags["has_stone_cracker"]:
        upgradable_non_innate_cnt = sum(
            1 for c in _get_deck() if is_card_upgradable(c) and not _card_is_innate(c)
        )
        skip_redundant_smith = (upgradable_non_innate_cnt <= 2)

    # Priority for special campfire options (Evolve/Hatch/Kindle/Dig/Lift/Restore/Clone, and Cook when >=2 junk cards exist)
    character = player.get("character", run_history.get("character", ""))
    safe_special_opt = None
    for sp_id in ("EVOLVE", "HATCH", "KINDLE", "DIG", "LIFT", "RESTORE", "CLONE"):
        if sp_id in enabled_by_id:
            safe_special_opt = enabled_by_id[sp_id]
            break
    if safe_special_opt is None and "COOK" in enabled_by_id:
        if _deck_has_cook_junk(_get_deck(), character=character):
            safe_special_opt = enabled_by_id["COOK"]
    if safe_special_opt is None and other_opt is not None:
        if str(other_opt.get("id") or "").upper() != "COOK" or _deck_has_cook_junk(_get_deck(), character=character):
            safe_special_opt = other_opt

    # Multi-option mode (Miniature Tent): pick all useful options sequentially before proceeding
    if relic_flags["has_tent"] or can_proceed:
        if needs_emergency_heal and rest_opt:
            res = api_post({"action": "choose_rest_option", "index": rest_opt["index"]})
            log(f"Emergency Resting at campfire (HP: {hp}/{max_hp}, Thresh: {rest_hp_thresh:.2f}, BossAhead: {boss_ahead}, ForcedEliteAhead: {forced_elite_ahead}) -> {res.get('status')}")
            if _should_sleep:
                time.sleep(1.2)
        elif safe_special_opt is not None:
            res = api_post({"action": "choose_rest_option", "index": safe_special_opt["index"]})
            log(f"Choosing rest site option {safe_special_opt.get('name') or safe_special_opt.get('id')} -> {res.get('status')}")
            if _should_sleep:
                time.sleep(1.2)
        elif smith_opt is not None and not skip_redundant_smith:
            res = api_post({"action": "choose_rest_option", "index": smith_opt["index"]})
            log(f"Smithing card at campfire (HP: {hp}/{max_hp}) -> {res.get('status')}")
            if _should_sleep:
                time.sleep(1.2)
        elif rest_opt and (hp < max_hp or rest_has_non_hp_reward):
            res = api_post({"action": "choose_rest_option", "index": rest_opt["index"]})
            log(f"Resting at campfire (Tent extra action) -> {res.get('status')}")
            if _should_sleep:
                time.sleep(1.2)
        elif smith_opt is not None and not can_proceed:
            res = api_post({"action": "choose_rest_option", "index": smith_opt["index"]})
            log(f"Smithing card at campfire (HP: {hp}/{max_hp}) -> {res.get('status')}")
            if _should_sleep:
                time.sleep(1.2)
        elif rest_opt and not can_proceed:
            res = api_post({"action": "choose_rest_option", "index": rest_opt["index"]})
            log(f"Resting at campfire (Tent fallback non-proceed) -> {res.get('status')}")
            if _should_sleep:
                time.sleep(1.2)
        else:
            res = api_post({"action": "proceed"})
            log(f"Proceeding from campfire (Tent done) -> {res.get('status')}")
            if _should_sleep:
                time.sleep(1.0)
        return

    if needs_emergency_heal and rest_opt:
        res = api_post({"action": "choose_rest_option", "index": rest_opt["index"]})
        log(f"Emergency Resting at campfire (HP: {hp}/{max_hp}, EntryHP: {combat_entry_hp}/{max_hp}, Thresh: {rest_hp_thresh:.2f}, BossAhead: {boss_ahead}, ForcedEliteAhead: {forced_elite_ahead}) -> {res.get('status')}")
        if _should_sleep:
            time.sleep(1.2)
    elif smith_opt and not skip_redundant_smith:
        res = api_post({"action": "choose_rest_option", "index": smith_opt["index"]})
        log(f"Smithing card at campfire (HP: {hp}/{max_hp}) -> {res.get('status')}")
        if _should_sleep:
            time.sleep(1.2)
    elif safe_special_opt is not None:
        res = api_post({"action": "choose_rest_option", "index": safe_special_opt["index"]})
        log(f"Choosing rest site option {safe_special_opt.get('name') or safe_special_opt.get('id')} -> {res.get('status')}")
        if _should_sleep:
            time.sleep(1.2)
    elif rest_opt and can_meaningfully_rest:
        res = api_post({"action": "choose_rest_option", "index": rest_opt["index"]})
        log(f"Resting at campfire -> {res.get('status')}")
        if _should_sleep:
            time.sleep(1.2)
    elif smith_opt:
        res = api_post({"action": "choose_rest_option", "index": smith_opt["index"]})
        log(f"Smithing card at campfire (Stone Cracker fallback, HP: {hp}/{max_hp}) -> {res.get('status')}")
        if _should_sleep:
            time.sleep(1.2)
    elif rest_opt:
        res = api_post({"action": "choose_rest_option", "index": rest_opt["index"]})
        log(f"Fallback resting at campfire -> {res.get('status')}")
        if _should_sleep:
            time.sleep(1.2)
    else:
        res = api_post({"action": "proceed"})
        log(f"Fallback proceeding from campfire -> {res.get('status')}")
        if _should_sleep:
            time.sleep(1.0)


def _is_miniature_tent_item(it):
    if not isinstance(it, dict):
        return False
    rid = str(it.get("relic_id") or it.get("id") or "").upper().replace("RELIC.", "").replace(" ", "_").replace("-", "_").strip()
    rname = str(it.get("relic_name") or it.get("name") or "").upper().replace(" ", "_").replace("-", "_").strip()
    if "FAKE_" in rid or "FAKE_" in rname or "???" in str(it.get("relic_name") or it.get("name") or ""):
        return False
    return "MINIATURE_TENT" in rid or "MINIATURE_TENT" in rname


def _is_fake_snecko_eye(it):
    if not isinstance(it, dict):
        return False
    rid = str(it.get("relic_id") or it.get("id") or "").upper().replace("RELIC.", "").replace(" ", "_").replace("-", "_").strip()
    rname_raw = str(it.get("relic_name") or it.get("name") or "")
    rdesc_raw = str(it.get("relic_description") or it.get("description") or "")
    rname = rname_raw.upper().replace(" ", "_").replace("-", "_").strip()
    if "FAKE_SNECKO_EYE" in rid or "FAKE_SNECKO_EYE" in rname:
        return True
    if ("SNECKO" in rid or "SNECKO" in rname or "snecko" in rdesc_raw.lower() or "蛇眼" in rname_raw or "蛇眼" in rdesc_raw) and (
        "FAKE" in rid
        or "FAKE" in rname
        or "???" in rname_raw
        or "???" in rdesc_raw
        or "？？？" in rname_raw
        or "？？？" in rdesc_raw
    ):
        return True
    return False


def _find_foul_potion_slot(state):
    potions = (state.get("player") or {}).get("potions") or []
    for idx, p in enumerate(potions):
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or "").upper().replace("POTION.", "").replace(" ", "_").strip()
        pname = str(p.get("name") or "").lower()
        if pid == "FOUL_POTION" or "foul potion" in pname:
            slot = p.get("slot", idx)
            return int(slot), p
    return None, None


def _resolve_shop_potion_step(state, step):
    potions = (state.get("player") or {}).get("potions") or []
    act = str((step or {}).get("action") or (step or {}).get("decision") or "").lower()
    raw_slot = (step or {}).get("slot")
    if raw_slot is None:
        raw_slot = (step or {}).get("potion_slot")
    want_pid = str((step or {}).get("potion_id") or (step or {}).get("id") or "").upper().replace("POTION.", "").replace(" ", "_").strip()
    if not want_pid and act in ("throw_foul_potion", "foul_potion"):
        want_pid = "FOUL_POTION"

    if raw_slot is not None:
        try:
            target_slot = int(raw_slot)
        except (TypeError, ValueError):
            return None, None
        for idx, p in enumerate(potions):
            if not isinstance(p, dict):
                continue
            pslot = int(p.get("slot", idx))
            if pslot == target_slot:
                if want_pid:
                    pid = str(p.get("id") or "").upper().replace("POTION.", "").replace(" ", "_").strip()
                    if pid and pid != want_pid:
                        return None, None
                return pslot, p
        return None, None

    if want_pid:
        for idx, p in enumerate(potions):
            if not isinstance(p, dict):
                continue
            pid = str(p.get("id") or "").upper().replace("POTION.", "").replace(" ", "_").strip()
            if pid == want_pid or (want_pid == "FOUL_POTION" and "foul potion" in str(p.get("name") or "").lower()):
                return int(p.get("slot", idx)), p
        return None, None

    return _find_foul_potion_slot(state)

def evaluate_shop_relic(it, deck=None, held_relics=None, character="", hp_pct=None, act=None, potions=None, max_potions=3):
    rid = (it.get("relic_id") or it.get("id") or "").upper()
    rdesc = (it.get("relic_description") or it.get("description") or "").lower()
    if _is_fake_snecko_eye(it):
        return -999.0
    if _is_miniature_tent_item(it):
        return 250.0
    score = 64

    if "CHEMICAL_X" in rid:
        deck_x_cnt = sum(
            1 for c in (deck or [])
            if str(c.get("cost", "")).upper() == "X"
            or bool(re.search(r"\bcosts?\s+x\b|\bx\s+times\b", str(c.get("description", "")).lower()))
            or str(c.get("id", "")).upper() in ["WHIRLWIND", "SKEWER", "MALAISE", "TEMPEST", "MULTI_CAST", "DIRGE", "STARDUST"]
        )
        if deck_x_cnt >= 1:
            return 115.0
        return -50.0

    # Phase 3b (sts2.dll verified Shop Relics): context-aware valuation
    if os.environ.get("STS2_PHASE3_MECH_V1", "1") != "0":
        _eff_act = int(act) if act is not None else int(run_history.get("act") or 1)
        _eff_hp_pct = float(hp_pct) if hp_pct is not None else 0.75
        _held_ids = {
            str((r.get("id") or r.get("relic_id") or r.get("name")) if isinstance(r, dict) else r).upper().replace("RELIC.", "").strip()
            for r in (held_relics or ())
        }
        if "LEES_WAFFLE" in rid:
            return 125.0 if _eff_hp_pct < 0.55 else (98.0 if _eff_hp_pct < 0.72 else 76.0)
        if "SLING_OF_COURAGE" in rid:
            return 94.0 if _eff_act <= 2 else 72.0
        if "WING_CHARM" in rid:
            return 92.0 if _eff_act <= 2 else 66.0
        if "LAVA_LAMP" in rid:
            return 88.0 if _eff_act <= 2 else 64.0
        if "DRAGON_FRUIT" in rid:
            return 90.0 if _eff_act <= 2 else 64.0
        if "MYSTIC_LIGHTER" in rid:
            _enc_atks = sum(1 for c in (deck or ()) if isinstance(c, dict) and str(c.get("type") or "") == "Attack" and (c.get("enchantment") or c.get("enchantment_id")))
            return 100.0 if _enc_atks >= 2 else (86.0 if _enc_atks >= 1 else 62.0)
        if "BELT_BUCKLE" in rid:
            return 90.0 if (not potions or len(potions) == 0) else 76.0
        if "ORRERY" in rid:
            return 90.0 if _eff_act <= 2 else 78.0
        if "DOLLYS_MIRROR" in rid:
            return 92.0 if len(deck or ()) >= 8 else 78.0
        if "CAULDRON" in rid:
            _open_slots = max(0, int(max_potions or 3) - len(potions or ()))
            if "SOZU" in _held_ids or "BELT_BUCKLE" in _held_ids or _open_slots <= 0:
                return 25.0
            return 86.0 if _open_slots >= 2 else 70.0
        if any(k in rid for k in ("PUNCH_DAGGER", "GNARLED_HAMMER", "KIFUDA", "ROYAL_STAMP")):
            return 88.0

    if any(k in rid for k in [
        "VAJRA", "ODDLY_SMOOTH_STONE", "ANCHOR", "BAG_OF_PREPARATION", "LANTERN",
        "BLOOD_VIAL", "HAPPY_FLOWER", "CENTENNIAL_PUZZLE", "BRONZE_SCALES",
        "BAG_OF_MARBLES", "HORN_CLEAT", "CAPTAINS_WHEEL", "MEAT_ON_THE_BONE",
        "ETERNAL_FEATHER", "MEAL_TICKET", "PEN_NIB", "AKABEKO", "KUNAI", "SHURIKEN",
        "ORNAMENTAL_FAN", "TUNGSTEN_ROD", "DATA_DISK",
        "GOLD_PLATED_CABLES", "SYMBIOTIC_VIRUS", "SNECKO_SKULL", "TWISTED_FUNNEL",
        "RUNIC_CAPACITOR", "CHARONS_ASHES", "CLOAK_CLASP", "ORICHALCUM",
        "LETTER_OPENER", "KUSARIGAMA", "BONE_FLUTE", "BOOK_REPAIR_KNIFE",
        "DAUGHTER_OF_THE_WIND", "GALACTIC_DUST", "MINI_REGENT", "PERMAFROST",
        "REGALITE", "STURDY_CLAMP", "THE_ABACUS", "TOUGH_BANDAGES", "TUNING_FORK",
        "UNDYING_SIGIL", "MINIATURE_TENT", "STONE_HUMIDIFIER", "REGAL_PILLOW",
        "TINY_MAILBOX", "DREAM_CATCHER", "VENERABLE_TEA_SET", "MEAT_CLEAVER",
        "PAPER_KRANE", "SHOVEL", "GIRYA", "MEMBERSHIP_CARD", "THE_COURIER"
    ]):
        score = 92
    elif any(w in rdesc for w in ["strength", "dexterity", "energy", "focus", "block", "draw", "heal", "vulnerable", "weak"]):
        score = 84
    return score

def _is_shop_item_purchasable(it, gold=None):
    """Checks whether a shop item is stocked and affordable."""
    if not isinstance(it, dict):
        return False
    if not bool(it.get("is_stocked", True)):
        return False
    if "can_afford" in it:
        return bool(it.get("can_afford"))
    if gold is not None:
        price = int(it.get("price") if it.get("price") is not None else it.get("cost", 0) or 0)
        return int(gold) >= price
    return True


def _resolve_shop_step_index(step, items, gold=None):
    """
    Resolves a shop_plan step against current shop inventory.
    Returns (item_index, matched_item_dict) or (None, None) if missing/sold/unaffordable.
    """
    act = str(step.get("action") or step.get("decision") or "").lower()
    raw_id = str(step.get("id") or "").upper().strip()
    want_cats = ()
    if "relic" in act:
        want_cats = ("relic",)
    elif "potion" in act:
        want_cats = ("potion",)
    elif "remove" in act or "removal" in act or "purge" in act or raw_id == "CARD_REMOVAL":
        want_cats = ("card_removal", "purge", "remove")
    elif "card" in act:
        want_cats = ("card",)

    want_id = (
        str(
            step.get("want_id")
            or step.get("id")
            or step.get("relic_id")
            or step.get("card_id")
            or step.get("potion_id")
            or (step.get("target_card_id") if "remove" not in act and "purge" not in act and raw_id != "CARD_REMOVAL" else "")
            or ""
        )
        .upper()
        .replace("CARD.", "")
        .replace("RELIC.", "")
        .replace("POTION.", "")
        .strip()
    )

    def _normalize_item_id(it):
        return (
            str(it.get("card_id") or it.get("relic_id") or it.get("potion_id") or it.get("id") or "")
            .upper()
            .replace("CARD.", "")
            .replace("RELIC.", "")
            .replace("POTION.", "")
            .strip()
        )

    raw_idx = step.get("index")
    if raw_idx is not None:
        for it in items:
            if it.get("index") == raw_idx:
                if not _is_shop_item_purchasable(it, gold=gold):
                    break
                cat = str(it.get("category") or it.get("type") or "").lower()
                if want_cats and cat not in want_cats:
                    break
                if want_id:
                    it_id = _normalize_item_id(it)
                    if want_id == "CARD_REMOVAL":
                        if cat in ("card_removal", "purge", "remove") or it_id == "CARD_REMOVAL":
                            return it.get("index"), it
                        break
                    if it_id != want_id:
                        break
                return it.get("index"), it
        if not want_id and want_cats != ("card_removal", "purge", "remove"):
            return None, None

    for it in items:
        if not _is_shop_item_purchasable(it, gold=gold):
            continue
        cat = str(it.get("category") or it.get("type") or "").lower()
        if want_cats and cat not in want_cats:
            continue
        if want_id:
            it_id = _normalize_item_id(it)
            if want_id == "CARD_REMOVAL":
                if cat in ("card_removal", "purge", "remove") or it_id == "CARD_REMOVAL":
                    return it.get("index"), it
            elif it_id == want_id:
                return it.get("index"), it
        else:
            return it.get("index"), it
    return None, None


def _leave_shop_via_proceed(api_post, should_sleep: bool = False):
    """Leaves Merchant / Fake Merchant, auto-issuing a follow-up proceed when the first only closes inventory."""
    res = api_post({"action": "proceed"})
    msg = str((res or {}).get("message") or "").lower()
    if any(k in msg for k in ("closing shop inventory", "closing fake merchant inventory", "call proceed again")):
        if should_sleep:
            time.sleep(0.35)
        res = api_post({"action": "proceed"})
    return res


def handle_shop(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    api_post = api_post_fn or _default_api_post
    _should_sleep = api_post is _default_api_post
    shop_data = state.get("shop", {})
    player = state.get("player", {})
    gold = int(shop_data.get("gold") if shop_data.get("gold") is not None else player.get("gold", 0) or 0)
    hp_pct = player.get("hp", 50) / max(1, player.get("max_hp", 75))
    items = shop_data.get("items", []) or shop_data.get("entries", [])
    deck = get_current_deck(state)
    character = player.get("character", run_history.get("character", ""))

    shop_error = shop_data.get("error")
    can_proceed = bool(shop_data.get("can_proceed") if "can_proceed" in shop_data else state.get("can_proceed", False))
    if shop_error or (not items and not can_proceed):
        unready_retries = int(run_history.get("_shop_unready_retries", 0)) + 1
        run_history["_shop_unready_retries"] = unready_retries
        if unready_retries <= 10:
            log(f"Shop not ready yet (error={shop_error}, items={len(items)}, can_proceed={can_proceed}, retry={unready_retries}/10), waiting...")
            if _should_sleep:
                time.sleep(0.5)
            return {"status": "WAIT_FOR_SHOP_READY", "error": shop_error}
        run_history["_shop_unready_retries"] = 0
        log(f"Shop unready timeout exceeded ({unready_retries} retries), falling through")
    else:
        run_history["_shop_unready_retries"] = 0

    foul_slot, _ = _find_foul_potion_slot(state)
    if foul_slot is not None:
        res = api_post({"action": "use_potion", "slot": foul_slot})
        log(f"Auto-used Foul Potion (slot {foul_slot}) at Merchant for +100 Gold -> {res.get('status')}")
        if _should_sleep:
            time.sleep(0.8)
        if not isinstance(res, dict) or res.get("status") != "error":
            return

    inj_shop = consume_ooc_decision(
        state, session_cache, ("shop", "shop_plan", "out_of_combat"), ("shop_decision", "shop_plan")
    )
    queue = None
    if inj_shop is not None:
        if isinstance(inj_shop, dict) and isinstance(inj_shop.get("shop_plan"), list):
            queue = list(inj_shop["shop_plan"])
        elif isinstance(inj_shop, list):
            queue = list(inj_shop)
        elif isinstance(inj_shop, dict):
            queue = [dict(inj_shop)]
        else:
            queue = [{"action": str(inj_shop)}]
    else:
        pending_q = get_ooc_binding(session_cache, "shop_plan_queue")
        if isinstance(pending_q, list) and pending_q:
            queue = list(pending_q)

    if queue is not None:
        while queue:
            step = queue.pop(0)
            if not isinstance(step, dict):
                step = {"action": str(step)}
            act = str(step.get("action") or step.get("decision") or "").lower()
            if act in ("leave_shop", "leave", "proceed", "skip"):
                consume_ooc_binding(session_cache, "shop_plan_queue")
                flush_shop_session_summary()
                res = _leave_shop_via_proceed(api_post, should_sleep=_should_sleep)
                log(f"AI Shop Plan: Leaving shop -> {res.get('status')}")
                if _should_sleep:
                    time.sleep(0.8)
                return
            if act in ("use_potion", "throw_foul_potion", "foul_potion"):
                pot_slot, pot_obj = _resolve_shop_potion_step(state, step)
                if pot_slot is None:
                    log(f"AI Shop Plan: Skipping unavailable potion step {step}")
                    continue
                if queue:
                    set_ooc_binding(session_cache, "shop_plan_queue", queue)
                else:
                    consume_ooc_binding(session_cache, "shop_plan_queue")
                res = api_post({"action": "use_potion", "slot": pot_slot})
                pname = str((pot_obj or {}).get("name") or (pot_obj or {}).get("id") or f"slot {pot_slot}")
                log(f"AI Shop Plan: Used potion '{pname}' (slot {pot_slot}) -> {res.get('status')}")
                if _should_sleep:
                    time.sleep(0.8)
                return


            item_idx, matched_item = _resolve_shop_step_index(step, items, gold=gold)
            if item_idx is None:
                log(f"AI Shop Plan: Skipping unavailable/unaffordable step {step}")
                continue

            if queue:
                set_ooc_binding(session_cache, "shop_plan_queue", queue)
            else:
                consume_ooc_binding(session_cache, "shop_plan_queue")

            item_price = int((matched_item or {}).get("price") or 0)
            if act in ("remove_card", "purge", "remove"):
                set_ooc_binding(
                    session_cache,
                    "shop_removal",
                    {
                        "action": "remove_card",
                        "target_card_id": step.get("target_card_id"),
                        "target_card_index": step.get("target_card_index"),
                    },
                )
                res = api_post({"action": "shop_purchase", "index": item_idx})
                if isinstance(res, dict) and res.get("status") == "ok":
                    cur_floor = run_history.get("floor", 1)
                    shop_sum = run_history.get("shop_session_summary")
                    if not isinstance(shop_sum, dict) or shop_sum.get("floor") != cur_floor:
                        shop_sum = {"floor": cur_floor, "spent": 0, "bought": [], "removed": [], "expecting_removal": False}
                        run_history["shop_session_summary"] = shop_sum
                    shop_sum["spent"] = int(shop_sum.get("spent") or 0) + item_price
                    shop_sum["expecting_removal"] = True
                    if step.get("target_card_id"):
                        shop_sum["pending_remove_target"] = str(step.get("target_card_id"))
                else:
                    consume_ooc_binding(session_cache, "shop_removal")
                log(f"AI Shop Plan: Purchased card removal (idx {item_idx}, target={step.get('target_card_id')}) -> {res.get('status')}")
                if _should_sleep:
                    time.sleep(0.6)
                return

            if act == "buy_potion" and step.get("replace_slot") is not None:
                d_res = api_post({"action": "discard_potion", "slot": int(step["replace_slot"])})
                if isinstance(d_res, dict) and d_res.get("status") == "error":
                    log(f"AI Shop Plan: discard_potion failed (slot {step['replace_slot']}): {d_res.get('error')}")
                    return
                if _should_sleep:
                    time.sleep(0.4)

            res = api_post({"action": "shop_purchase", "index": item_idx})
            if isinstance(res, dict) and res.get("status") == "ok":
                cur_floor = run_history.get("floor", 1)
                shop_sum = run_history.get("shop_session_summary")
                if not isinstance(shop_sum, dict) or shop_sum.get("floor") != cur_floor:
                    shop_sum = {"floor": cur_floor, "spent": 0, "bought": [], "removed": [], "expecting_removal": False}
                    run_history["shop_session_summary"] = shop_sum
                shop_sum["spent"] = int(shop_sum.get("spent") or 0) + item_price
                item_label = str(
                    (matched_item or {}).get("relic_name")
                    or (matched_item or {}).get("card_name")
                    or (matched_item or {}).get("potion_name")
                    or (matched_item or {}).get("name")
                    or (matched_item or {}).get("id")
                    or act
                ).strip()
                if item_label:
                    shop_sum.setdefault("bought", []).append(item_label)
                item_cat = str((matched_item or {}).get("category") or (matched_item or {}).get("type") or "").lower()
                if act == "buy_card" or item_cat == "card":
                    bought_card = {
                        "id": (matched_item or {}).get("card_id") or (matched_item or {}).get("id", ""),
                        "name": (matched_item or {}).get("card_name") or (matched_item or {}).get("name", "Card"),
                        "type": (matched_item or {}).get("card_type") or (matched_item or {}).get("type", "Skill"),
                        "cost": (matched_item or {}).get("card_cost") if (matched_item or {}).get("card_cost") is not None else (matched_item or {}).get("cost", "1"),
                        "star_cost": (matched_item or {}).get("card_star_cost"),
                        "rarity": (matched_item or {}).get("card_rarity") or (matched_item or {}).get("rarity", "Common"),
                        "description": (matched_item or {}).get("card_description") or (matched_item or {}).get("description", ""),
                    }
                    record_deck_additions([bought_card])
            log(f"AI Shop Plan: {act} (idx {item_idx}) -> {res.get('status')}")
            if _should_sleep:
                time.sleep(0.6)
            return

        # Queue exhausted (e.g. only skipped/invalid items with no trailing leave_shop)
        consume_ooc_binding(session_cache, "shop_plan_queue")

    # Always auto-buy Miniature Tent whenever stocked and affordable (before spending gold elsewhere or yielding)
    tent_item = next(
        (
            it for it in items
            if (str(it.get("category") or it.get("type") or "").lower() == "relic")
            and _is_miniature_tent_item(it)
            and _is_shop_item_purchasable(it, gold=gold)
        ),
        None,
    )
    if tent_item is not None and tent_item.get("index") is not None:
        t_price = int(tent_item.get("price") if tent_item.get("price") is not None else tent_item.get("cost", 0) or 0)
        rname = str(tent_item.get("relic_name") or tent_item.get("name") or "Miniature Tent").strip()
        res = api_post({"action": "shop_purchase", "index": tent_item["index"]})
        if isinstance(res, dict) and res.get("status") == "ok":
            cur_floor = run_history.get("floor", 1)
            shop_sum = run_history.get("shop_session_summary")
            if not isinstance(shop_sum, dict) or shop_sum.get("floor") != cur_floor:
                shop_sum = {"floor": cur_floor, "spent": 0, "bought": [], "removed": [], "expecting_removal": False}
                run_history["shop_session_summary"] = shop_sum
            shop_sum["spent"] = int(shop_sum.get("spent") or 0) + t_price
            shop_sum.setdefault("bought", []).append(rname)
        log(f"Auto-purchased must-take relic: {rname} (price={t_price}) -> {res.get('status')}")
        if _should_sleep:
            time.sleep(0.8)
        return

    if yield_for_agent:
        if not items:
            flush_shop_session_summary()
            res = _leave_shop_via_proceed(api_post, should_sleep=_should_sleep)
            log(f"Empty shop inventory, proceeding -> {res.get('status')}")
            if _should_sleep:
                time.sleep(1.0)
            return
        return {
            "status": "YIELD_FOR_AGENT",
            "yield_type": "OUT_OF_COMBAT_DECISION",
            "screen_type": "shop",
            "shop_manifest": compile_shop_manifest(state),
        }

    if not items:
        flush_shop_session_summary()
        res = _leave_shop_via_proceed(api_post, should_sleep=_should_sleep)
        log(f"Empty shop inventory, proceeding -> {res.get('status')}")
        if _should_sleep:
            time.sleep(1.0)
        return

    log(f"Visiting Shop (Gold: {gold}). Items offered: {len(items)}")

    shop_run = state.get("run") or {}
    shop_floor = int(shop_run.get("floor") or run_history.get("floor", 1) or 1)
    shop_act = int(shop_run.get("act") or run_history.get("act", 1) or 1)
    shop_bid = str(shop_run.get("build_id") or run_history.get("game_version") or "v0.115.0")
    shop_asc_raw = shop_run.get("ascension") if shop_run.get("ascension") is not None else run_history.get("ascension")
    shop_asc = int(shop_asc_raw) if shop_asc_raw is not None else 10
    shop_pool_profile = monster_engine.resolve_risk_gate_pool_profile(state, run_history)

    raw_aff_cards = []
    for it in items:
        if (it.get("category") == "card" or it.get("type") == "card") and it.get("is_stocked", True) and it.get("can_afford", False):
            c = {
                "id": it.get("card_id") or it.get("id", ""),
                "name": it.get("card_name") or it.get("name", ""),
                "type": it.get("card_type") or it.get("type", "Skill"),
                "cost": str(it.get("card_cost") if it.get("card_cost") is not None else it.get("cost", "1")),
                "star_cost": it.get("card_star_cost"),
                "rarity": it.get("card_rarity") or it.get("rarity", "Common"),
                "description": it.get("card_description") or it.get("description", ""),
            }
            raw_aff_cards.append((it, c))

    raw_aff_relics = [
        it for it in items
        if (it.get("category") == "relic" or it.get("type") == "relic")
        and it.get("is_stocked", True)
        and it.get("can_afford", False)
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

    # Optional Track 2: Quantile Risk Gate counterfactual shop adjustments (cards, relics, removal)
    rg_shop_card_adj = {}
    rg_shop_relic_adj = {}
    rg_recommend_early_removal = False
    try:
        from . import risk_gate
        if risk_gate.is_risk_gate_cruise_enabled() and deck:
            rg_model = risk_gate.load_risk_gate(character, build_id=shop_bid)
            if rg_model is not None:
                rm_price_arg = (
                    int(removal_item.get("price") if removal_item.get("price") is not None else removal_item.get("cost", 75) or 75)
                    if removal_item is not None else None
                )
                rg_shop = risk_gate.score_shop_risk_adjustments(
                    rg_model,
                    base_deck=deck,
                    card_items=[(it.get("index"), c) for it, c in raw_aff_cards],
                    relic_items=[(it.get("index"), it) for it in raw_aff_relics if not _is_fake_snecko_eye(it)],
                    removal_price=rm_price_arg,
                    relics=player.get("relics", []),
                    potions=player.get("potions", []),
                    hp=int(player.get("hp", 50)),
                    max_hp=max(1, int(player.get("max_hp", 75))),
                    gold=gold,
                    act=shop_act,
                    floor=shop_floor,
                    ascension=shop_asc,
                    upcoming_pool_profile=shop_pool_profile,
                )
                rg_shop_card_adj = rg_shop.get("card_adjustments") or {}
                rg_shop_relic_adj = rg_shop.get("relic_adjustments") or {}
                rg_recommend_early_removal = bool(rg_shop.get("recommend_early_removal"))
    except Exception:
        rg_shop_card_adj = {}
        rg_shop_relic_adj = {}
        rg_recommend_early_removal = False

    # Optional Track 2 Layer-2: Set-Attention Synergy & Upside tie-breaker (only within safe pool)
    syn_shop_card_adj = {}
    syn_shop_relic_adj = {}
    try:
        from . import synergy_head
        if synergy_head.is_synergy_head_cruise_enabled() and deck:
            syn_model = synergy_head.load_synergy_head(build_id=shop_bid)
            if syn_model is not None:
                syn_shop = synergy_head.score_shop_upside_adjustments(
                    syn_model,
                    base_deck=deck,
                    card_items=[(it.get("index"), c) for it, c in raw_aff_cards],
                    relic_items=[(it.get("index"), it) for it in raw_aff_relics if not _is_fake_snecko_eye(it) and not _is_miniature_tent_item(it)],
                    relics=player.get("relics", []),
                    potions=player.get("potions", []),
                    character=character,
                    act=shop_act,
                    floor=shop_floor,
                    ascension=shop_asc,
                    hp=int(player.get("hp", 50)),
                    max_hp=max(1, int(player.get("max_hp", 75))),
                    gold=gold,
                    rg_card_adj=rg_shop_card_adj,
                    rg_relic_adj=rg_shop_relic_adj,
                )
                syn_shop_card_adj = syn_shop.get("card_adjustments") or {}
                syn_shop_relic_adj = syn_shop.get("relic_adjustments") or {}
    except Exception:
        syn_shop_card_adj = {}
        syn_shop_relic_adj = {}

    scored_cards = []
    for it, c in raw_aff_cards:
        sc = evaluate_card(c, deck=deck, character=character, player=player)
        if it.get("on_sale"):
            sc += 8
        c_adj = rg_shop_card_adj.get(it.get("index"))
        if isinstance(c_adj, dict):
            sc += float(c_adj.get("bonus") or 0.0)
        s_adj = syn_shop_card_adj.get(it.get("index"))
        if isinstance(s_adj, dict):
            sc += float(s_adj.get("bonus") or 0.0)
        scored_cards.append((sc, it, c))
    scored_cards.sort(key=lambda x: x[0], reverse=True)

    scored_relics = []
    _shop_act_v = int((state.get("run") or {}).get("act") or run_history.get("act") or 1)
    _shop_hp_pct_v = (int(player.get("hp", 50)) / max(1, int(player.get("max_hp", 80))))
    for it in raw_aff_relics:
        rsc = evaluate_shop_relic(
            it,
            deck=deck,
            held_relics=player.get("relics", []),
            character=character,
            hp_pct=_shop_hp_pct_v,
            act=_shop_act_v,
            potions=player.get("potions", []),
            max_potions=player.get("max_potion_slots", 3),
        )
        if not _is_fake_snecko_eye(it) and not _is_miniature_tent_item(it):
            r_adj = rg_shop_relic_adj.get(it.get("index"))
            if isinstance(r_adj, dict):
                rsc += float(r_adj.get("bonus") or 0.0)
            rs_adj = syn_shop_relic_adj.get(it.get("index"))
            if isinstance(rs_adj, dict):
                rsc += float(rs_adj.get("bonus") or 0.0)
        price = it.get("price", it.get("cost", 999))
        scored_relics.append((rsc, -price, it))
    scored_relics.sort(key=lambda x: (x[0], x[1]), reverse=True)
    potions = player.get("potions", [])
    max_potions = player.get("max_potion_slots", 3)
    scored_potions = []
    act_boss_shop = str(run_history.get("act_boss") or "").upper()
    shop_boss_list = [str(b).upper() for b in (run_history.get("act_bosses") or []) if b]
    if act_boss_shop and act_boss_shop not in shop_boss_list:
        shop_boss_list.append(act_boss_shop)
    shop_elites_ahead = 0 if run_history.get("next_node_is_boss") else 1
    for it in items:
        if (it.get("category") == "potion" or it.get("type") == "potion") and it.get("is_stocked", True) and it.get("can_afford", False):
            boss_pot_bonus = max(
                (monster_engine.get_boss_potion_bonus(it, b_id, cur_floor=shop_floor) for b_id in shop_boss_list),
                default=0.0,
            )
            pool_pot_bonus = monster_engine.get_upcoming_pool_potion_bonus(
                it, shop_pool_profile, elites_ahead=shop_elites_ahead
            )
            pq = evaluate_potion_quality(it, character) + boss_pot_bonus + pool_pot_bonus
            scored_potions.append((pq, it))
    scored_potions.sort(key=lambda x: x[0], reverse=True)
    best_card_score = scored_cards[0][0] if scored_cards else -1
    best_relic_score = scored_relics[0][0] if scored_relics else -1
    best_pot_score = scored_potions[0][0] if scored_potions else -1

    hp = int(player.get("hp", 50))
    deck_arch = analyze_deck_archetype(deck, character) if deck else None
    has_removable_curse = any(
        evaluate_deck_card_retention(c, deck=deck, character=character, is_transform=False, arch=deck_arch) <= -500
        for c in deck
    )
    basic_strikes = [
        c for c in deck
        if (c.get("id", "").upper().startswith("STRIKE_") or c.get("name", "").replace("+", "").strip() == "Strike")
        and not c.get("enchantment")
    ]

    has_delicate_frond = player_has_relic(player, "DELICATE_FROND")
    has_sozu = player_has_relic(player, "SOZU")
    # Maw Bank (sts2.dll IL): +12 Gold per room until first gold spent in a Shop; protect early in Act 1/2 unless buying S-tier!
    has_active_maw_bank = any(
        isinstance(r, dict)
        and "MAW_BANK" in str(r.get("id") or r.get("relic_id") or r.get("name") or "").upper().replace(" ", "_")
        and not r.get("used_up")
        and str(r.get("status") or "").lower() != "disabled"
        for r in (player.get("relics") or [])
    )
    maw_bank_hurdle = 10.0 if (has_active_maw_bank and shop_floor < 30 and hp_pct >= 0.58) else 0.0
    # 1. CRITICAL SURVIVAL POTION FIRST: When at critical HP (<=22 HP or <=35% HP) or moderate HP (<58%) with open slots,
    #    buy any combat-saving / healing / block / scaling potion BEFORE spending gold on cards!
    min_emergency_pot_q = 50 if (hp <= 22 or hp_pct <= 0.35) else (70 if hp_pct < 0.58 else 85)
    if has_delicate_frond and not run_history.get("next_node_is_boss", False):
        min_emergency_pot_q = max(min_emergency_pot_q, 88)
    if not has_sozu and scored_potions and hp_pct < 0.58 and best_pot_score >= min_emergency_pot_q and len(potions) < max_potions:
        best_pot = scored_potions[0][1]
        res = api_post({"action": "shop_purchase", "index": best_pot["index"]})
        pname = best_pot.get("potion_name") or best_pot.get("name", "Potion")
        log(f"Purchased emergency survival potion from shop: {pname} (q={best_pot_score}, HP={hp}) -> {res.get('status')}")
        if _should_sleep:
            time.sleep(1.0)
        return

    # 2. CURSE REMOVAL PRIORITY: Always purge Curses (Clumsy, Injury, Regret, etc.) before buying normal cards/relics!
    def _record_heuristic_shop_buy(it_obj, label_str: str, is_removal: bool = False):
        shop_sum = run_history.get("shop_session_summary")
        if not isinstance(shop_sum, dict) or shop_sum.get("floor") != shop_floor:
            shop_sum = {"floor": shop_floor, "spent": 0, "bought": [], "removed": [], "expecting_removal": False}
            run_history["shop_session_summary"] = shop_sum
        price_val = int((it_obj or {}).get("price") or 0) if isinstance(it_obj, dict) else 0
        shop_sum["spent"] = int(shop_sum.get("spent") or 0) + price_val
        if is_removal:
            shop_sum["expecting_removal"] = True
        elif label_str:
            shop_sum.setdefault("bought", []).append(str(label_str).strip())

    if removal_item and has_removable_curse:
        res = api_post({"action": "shop_purchase", "index": removal_item["index"]})
        if isinstance(res, dict) and res.get("status") == "ok":
            _record_heuristic_shop_buy(removal_item, "Card Removal", is_removal=True)
        log(f"Purchased priority card removal (Curse purge) -> {res.get('status')}")
        if _should_sleep:
            time.sleep(1.0)
        return

    floor_key = str(shop_floor)
    shop_cards_bought = run_history.setdefault("shop_cards_bought_on_floor", {})
    cards_bought_this_floor = shop_cards_bought.get(floor_key, 0)
    # Dynamic card buy threshold: floor goes up with deck size, and if already bought 1 card this shop, only God-tier (>=94) is allowed!
    min_shop_card_score = (72.0 + max(0, len(deck) - 16) * 2.5 + maw_bank_hurdle) if cards_bought_this_floor == 0 else 94.0

    # 3. S-Tier Relics: Core relics (score >= 84) decoupled from card score!
    if best_relic_score >= (84 + maw_bank_hurdle * 0.5):
        best_relic = scored_relics[0][2]
        res = api_post({"action": "shop_purchase", "index": best_relic["index"]})
        rname = best_relic.get("relic_name") or best_relic.get("name", "Relic")
        if isinstance(res, dict) and res.get("status") == "ok":
            _record_heuristic_shop_buy(best_relic, rname)
        log(f"Purchased high-tier relic: {rname} (score {best_relic_score}) -> {res.get('status')}")
        if _should_sleep:
            time.sleep(1.0)
        return

    # 4. God-Tier Cards (score >= 90)
    if best_card_score >= 90 and best_card_score >= min_shop_card_score:
        sc, it, c = scored_cards[0]
        res = api_post({"action": "shop_purchase", "index": it["index"]})
        log(f"Purchased god-tier card from shop: {c['name']} (score {sc}) -> {res.get('status')}")
        if isinstance(res, dict) and res.get("status") == "ok":
            run_history["picked_cards"].append(c["name"])
            run_history["tracked_deck"].append(c)
            shop_cards_bought[floor_key] = cards_bought_this_floor + 1
            _record_heuristic_shop_buy(it, c["name"])
        if _should_sleep:
            time.sleep(1.0)
        return

    # 5. High-tier cards (score >= 80) before Strike thinning so we don't spend gold removing a Strike over a core card
    if best_card_score >= 80 and best_card_score >= min_shop_card_score:
        sc, it, c = scored_cards[0]
        res = api_post({"action": "shop_purchase", "index": it["index"]})
        log(f"Purchased high-tier card from shop: {c['name']} (score {sc}) -> {res.get('status')}")
        if isinstance(res, dict) and res.get("status") == "ok":
            run_history["picked_cards"].append(c["name"])
            run_history["tracked_deck"].append(c)
            shop_cards_bought[floor_key] = cards_bought_this_floor + 1
            _record_heuristic_shop_buy(it, c["name"])
        if _should_sleep:
            time.sleep(1.0)
        return

    # 6. Good Relics (score >= 70) before Strike thinning (permanent relic upside > 1 Strike removal)
    if scored_relics and best_relic_score >= 70:
        best_relic = scored_relics[0][2]
        res = api_post({"action": "shop_purchase", "index": best_relic["index"]})
        rname = best_relic.get("relic_name") or best_relic.get("name", "Relic")
        if isinstance(res, dict) and res.get("status") == "ok":
            _record_heuristic_shop_buy(best_relic, rname)
        log(f"Purchased relic: {rname} (score {best_relic_score}) -> {res.get('status')}")
        if _should_sleep:
            time.sleep(1.0)
        return

    # 7. Strike Thinning Before Mediocre Cards (< 80): Remove Strike if >=2 unenchanted Strikes and >=11 cards
    #    (or earlier when Risk Gate counterfactual confirms meaningful P50/P90 tail-risk reduction)
    if removal_item and (
        (len(basic_strikes) >= 2 and len(deck) >= 11)
        or (rg_recommend_early_removal and len(basic_strikes) >= 1 and len(deck) >= 10)
    ):
        res = api_post({"action": "shop_purchase", "index": removal_item["index"]})
        if isinstance(res, dict) and res.get("status") == "ok":
            _record_heuristic_shop_buy(removal_item, "Card Removal", is_removal=True)
        log(f"Purchased card removal (Strike thinning, strikes={len(basic_strikes)}, deck={len(deck)}, rg_early={rg_recommend_early_removal}) -> {res.get('status')}")
        if _should_sleep:
            time.sleep(1.0)
        return

    # 8. Regular good cards (score >= min_shop_card_score) subject to single-card limit
    if scored_cards and best_card_score >= min_shop_card_score and len(deck) <= 28:
        sc, it, c = scored_cards[0]
        res = api_post({"action": "shop_purchase", "index": it["index"]})
        log(f"Purchased good card from shop: {c['name']} (score {sc}) -> {res.get('status')}")
        if isinstance(res, dict) and res.get("status") == "ok":
            run_history["picked_cards"].append(c["name"])
            run_history["tracked_deck"].append(c)
            shop_cards_bought[floor_key] = cards_bought_this_floor + 1
            _record_heuristic_shop_buy(it, c["name"])
        if _should_sleep:
            time.sleep(1.0)
        return

    min_shop_pot_q = (88 if not run_history.get("next_node_is_boss", False) else 78) if has_delicate_frond else 65
    if not has_sozu and scored_potions and best_pot_score >= min_shop_pot_q:
        best_pot = scored_potions[0][1]
        pname = best_pot.get("potion_name") or best_pot.get("name", "Potion")
        if len(potions) < max_potions:
            res = api_post({"action": "shop_purchase", "index": best_pot["index"]})
            if isinstance(res, dict) and res.get("status") == "ok":
                _record_heuristic_shop_buy(best_pot, pname)
            log(f"Purchased quality potion from shop: {pname} (q={best_pot_score}) -> {res.get('status')}")
            if _should_sleep:
                time.sleep(1.0)
            return
        elif potions:
            worst_pot = min(potions, key=lambda p: evaluate_potion_quality(p, character))
            worst_q = evaluate_potion_quality(worst_pot, character)
            if best_pot_score >= worst_q + 20 and worst_q < 80:
                d_res = api_post({"action": "discard_potion", "slot": worst_pot.get("slot", 0)})
                if isinstance(d_res, dict) and d_res.get("status") == "error":
                    log(f"Failed to discard potion '{worst_pot.get('name')}' before shop buy: {d_res.get('error')}")
                    return
                if _should_sleep:
                    time.sleep(0.4)
                res = api_post({"action": "shop_purchase", "index": best_pot["index"]})
                if isinstance(res, dict) and res.get("status") == "ok":
                    _record_heuristic_shop_buy(best_pot, pname)
                log(f"Replaced potion '{worst_pot.get('name')}' with shop potion '{pname}' (q={best_pot_score}) -> {res.get('status')}")
                if _should_sleep:
                    time.sleep(1.0)
                return

    if removal_item and len(basic_strikes) >= 2 and len(deck) >= 12:
        res = api_post({"action": "shop_purchase", "index": removal_item["index"]})
        if isinstance(res, dict) and res.get("status") == "ok":
            _record_heuristic_shop_buy(removal_item, "Card Removal", is_removal=True)
        log(f"Purchased card removal -> {res.get('status')}")
        if _should_sleep:
            time.sleep(1.0)
        return
    flush_shop_session_summary()
    res = _leave_shop_via_proceed(api_post, should_sleep=_should_sleep)
    log(f"Proceeding/Leaving shop -> {res.get('status')}")
    if _should_sleep:
        time.sleep(1.0)


def handle_fake_merchant(state, api_post_fn=None, yield_for_agent=False, session_cache=None):
    api_post = api_post_fn or _default_api_post
    _should_sleep = api_post is _default_api_post
    fm = state.get("fake_merchant", {})
    if fm.get("started_fight"):
        _leave_shop_via_proceed(api_post, should_sleep=_should_sleep)
        log("Proceeding from defeated Fake Merchant")
        if _should_sleep:
            time.sleep(0.8)
        return

    shop_data = fm.get("shop", {})
    all_items = shop_data.get("items", []) or []
    fm_error = shop_data.get("error") or fm.get("error")
    can_proceed = bool(shop_data.get("can_proceed") if "can_proceed" in shop_data else (fm.get("can_proceed") if "can_proceed" in fm else state.get("can_proceed", False)))
    if fm_error or (not all_items and not can_proceed):
        unready_retries = int(run_history.get("_fake_merchant_unready_retries", 0)) + 1
        run_history["_fake_merchant_unready_retries"] = unready_retries
        if unready_retries <= 10:
            log(f"Fake Merchant not ready yet (error={fm_error}, items={len(all_items)}, can_proceed={can_proceed}, retry={unready_retries}/10), waiting...")
            if _should_sleep:
                time.sleep(0.5)
            return {"status": "WAIT_FOR_FAKE_MERCHANT_READY"}
        run_history["_fake_merchant_unready_retries"] = 0
        log(f"Fake Merchant unready timeout exceeded ({unready_retries} retries), falling through")
    else:
        run_history["_fake_merchant_unready_retries"] = 0

    player = state.get("player", {})
    gold = int(shop_data.get("gold") if shop_data.get("gold") is not None else player.get("gold", 0) or 0)
    hp = int(player.get("hp", 0))
    hp_pct = hp / max(1, int(player.get("max_hp", 75)))
    deck = get_current_deck(state)
    held_relics = player.get("relics", [])
    character = player.get("character", run_history.get("character", ""))
    foul_slot, _ = _find_foul_potion_slot(state)

    inj = consume_ooc_decision(state, session_cache, ("fake_merchant", "shop", "out_of_combat"), ("shop_decision", "shop_plan"))
    queue = None
    if inj is not None:
        if isinstance(inj, dict) and isinstance(inj.get("shop_plan"), list):
            queue = list(inj["shop_plan"])
        elif isinstance(inj, list):
            queue = list(inj)
        elif isinstance(inj, dict):
            queue = [dict(inj)]
        else:
            queue = [{"action": str(inj)}]
    else:
        pending_q = get_ooc_binding(session_cache, "shop_plan_queue")
        if isinstance(pending_q, list) and pending_q:
            queue = list(pending_q)

    if queue is not None:
        while queue:
            step = queue.pop(0)
            if not isinstance(step, dict):
                step = {"action": str(step)}
            act = str(step.get("action") or step.get("decision") or "").lower()
            if act in ("leave", "leave_shop", "proceed", "skip"):
                consume_ooc_binding(session_cache, "shop_plan_queue")
                _leave_shop_via_proceed(api_post, should_sleep=_should_sleep)
                return
            if act in ("use_potion", "throw_foul_potion", "foul_potion"):
                pot_slot, pot_obj = _resolve_shop_potion_step(state, step)
                if pot_slot is not None:
                    if queue:
                        set_ooc_binding(session_cache, "shop_plan_queue", queue)
                    else:
                        consume_ooc_binding(session_cache, "shop_plan_queue")
                    res = api_post({"action": "use_potion", "slot": pot_slot})
                    pname = str((pot_obj or {}).get("name") or (pot_obj or {}).get("id") or f"slot {pot_slot}")
                    log(f"Fake Merchant: Used potion '{pname}' (slot {pot_slot}) -> {res.get('status')}")
                    if _should_sleep:
                        time.sleep(1.0)
                    return
                log(f"Fake Merchant: Requested potion step unavailable: {step}")
                continue
            item_idx, matched = _resolve_shop_step_index(step, all_items, gold=gold)
            if item_idx is None:
                log(f"Fake Merchant: Skipping unavailable/unaffordable step {step}")
                continue
            if _is_fake_snecko_eye(matched):
                log(f"Fake Merchant: Blocked purchase of Fake Snecko Eye (idx {item_idx})")
                continue
            if queue:
                set_ooc_binding(session_cache, "shop_plan_queue", queue)
            else:
                consume_ooc_binding(session_cache, "shop_plan_queue")
            res = api_post({"action": "shop_purchase", "index": item_idx})
            log(f"Fake Merchant: Purchased {matched.get('relic_name') or matched.get('name')} (idx {item_idx}) -> {res.get('status')}")
            if _should_sleep:
                time.sleep(0.8)
            return
        consume_ooc_binding(session_cache, "shop_plan_queue")

    if not yield_for_agent and foul_slot is not None:
        if hp > 25 and hp_pct > 0.40:
            res = api_post({"action": "use_potion", "slot": foul_slot})
            log(f"Auto-used Foul Potion (slot {foul_slot}) at Fake Merchant to start combat (HP={hp}, HP%={hp_pct:.2f}) -> {res.get('status')}")
            if _should_sleep:
                time.sleep(1.0)
            if not isinstance(res, dict) or res.get("status") != "error":
                return
        else:
            log(f"Fake Merchant: Holding Foul Potion due to low HP safety check (HP={hp}, HP%={hp_pct:.2f})")

    items = [
        it for it in all_items
        if it.get("is_stocked", True)
        and it.get("can_afford", False)
        and not _is_fake_snecko_eye(it)
    ]
    if yield_for_agent:
        if not items and foul_slot is None:
            _leave_shop_via_proceed(api_post, should_sleep=_should_sleep)
            return
        return {
            "status": "YIELD_FOR_AGENT",
            "yield_type": "OUT_OF_COMBAT_DECISION",
            "screen_type": "fake_merchant",
            "shop_manifest": compile_shop_manifest(state),
        }
    if items:
        best = max(items, key=lambda it: evaluate_shop_relic(it, deck=deck, held_relics=held_relics, character=character))
        if evaluate_shop_relic(best, deck=deck, held_relics=held_relics, character=character) >= 70:
            res = api_post({"action": "shop_purchase", "index": best.get("index", 0)})
            log(f"Purchased relic from Fake Merchant: {best.get('relic_name')} -> {res.get('status')}")
            if _should_sleep:
                time.sleep(0.8)
            return
    _leave_shop_via_proceed(api_post, should_sleep=_should_sleep)
    log("Proceeding from Fake Merchant")
    if _should_sleep:
        time.sleep(0.8)

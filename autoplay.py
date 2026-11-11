import os
import sys
import time
from sts2_auto.config import BASE_URL, RECAP_DIR, CARD_PRIORITIES, STARTER_CARD_NAMES, STATUS_AND_CURSE_IDS
from sts2_auto.adaptive import (
    load_strategy_params,
    bootstrap_from_existing_recaps,
)
from sts2_auto.state import (
    run_history,
    log,
    api_get,
    api_post,
    get_wiki_card,
    reset_run_history,
    init_tracked_deck,
    get_current_deck,
    write_run_recap,
    write_loss_recap,
    record_victory_telemetry,
)
from sts2_auto.cards import (
    get_card_energy_cost,
    get_card_star_cost,
    is_block_card,
    applies_vulnerable,
    applies_weak_or_str_down,
    analyze_deck_archetype,
    evaluate_card,
    evaluate_card_upgrade,
    evaluate_retain_target,
)
from sts2_auto.combat import (
    get_enemy_thorns,
    estimate_card_block,
    estimate_card_damage,
    solve_lethal_knapsack,
    play_card_safely,
    handle_combat,
)
from sts2_auto.navigation import (
    handle_map,
    handle_rest_site,
    handle_shop,
    handle_fake_merchant,
)
from sts2_auto.events import (
    handle_rewards,
    handle_card_reward,
    evaluate_ancient_option,
    handle_event,
    handle_bundle_select,
    handle_card_select,
    handle_hand_select,
    handle_relic_select,
    handle_crystal_sphere,
)


def start_new_run(state=None):
    reset_run_history()
    options = [str(o).lower() for o in (state or {}).get("options", [])]
    if "continue" in options:
        res = api_post({"action": "menu_select", "option": "continue"})
        log(f"Resuming saved run from menu (continue): {res.get('status')}")
        time.sleep(1.5)
        return
    log("Initiating new run from menu...")
    api_post({"action": "menu_select", "option": "singleplayer"})
    time.sleep(0.6)
    api_post({"action": "menu_select", "option": "standard"})
    time.sleep(0.6)
    res1 = api_post({"action": "menu_select", "option": "RANDOM_CHARACTER"})
    log(f"Selected Random Character: {res1.get('status')}")
    time.sleep(0.6)
    res2 = api_post({"action": "menu_select", "option": "embark"})
    log(f"Embarked on run: {res2.get('status')}")
    time.sleep(1.5)


def main():
    target_runs = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 1
    completed_runs = 0

    params = load_strategy_params()
    if params.get("total_runs_calibrated", 0) == 0:
        params = bootstrap_from_existing_recaps()
    macro = params.get("macro_params", {})
    log(
        f"=== Slay the Spire 2 AI Autoplayer (Adaptive v4) Started (Target Runs: {target_runs}, "
        f"Calibrated Runs: {params.get('total_runs_calibrated', 0)}, "
        f"RestHP: {macro.get('rest_hp_threshold')}, SkipThresh: {macro.get('card_skip_thresholds')}) ==="
    )

    stuck_counter = 0
    last_state_type = None

    while True:
        try:
            state = api_get()
        except Exception as e:
            log(f"Waiting for game API connection: {e}")
            time.sleep(1.5)
            continue

        stype = state.get("state_type", "unknown")

        if stype == "menu":
            menu_screen = state.get("menu_screen", "")
            if menu_screen == "character_select":
                api_post({"action": "menu_select", "option": "RANDOM_CHARACTER"})
                time.sleep(0.5)
                res = api_post({"action": "menu_select", "option": "embark"})
                log(f"Embarked from character select: {res.get('status')}")
                time.sleep(2.0)
                continue
            elif menu_screen in ["main", "singleplayer", "settings"]:
                start_new_run(state)
                time.sleep(2.0)
                continue
            elif menu_screen == "compendium":
                log("At compendium menu, sending Escape to return to main menu...")
                os.system("osascript -e 'tell application \"SlayTheSpire2\" to activate' -e 'delay 0.3' -e 'tell application \"System Events\" to key code 53'")
                time.sleep(1.0)
                continue
            else:
                log(f"At menu screen: {menu_screen}. Stopping.")
                break

        run_data = state.get("run", {})
        if run_data:
            run_history["act"] = run_data.get("act", run_history["act"])
            run_history["floor"] = run_data.get("floor", run_history["floor"])

        player = state.get("player", {})
        if player and not run_history["character"]:
            char_name = player.get("character", "Random")
            run_history["character"] = char_name
            run_history["start_time"] = time.strftime("%Y-%m-%d %H:%M")
            run_history["seed"] = run_data.get("seed", "")
            init_tracked_deck(char_name)

            for r in player.get("relics", []):
                rid = r.get("id", "").upper()
                if rid in [
                    "CURSED_PEARL", "GOLDEN_PEARL", "NUTRITIOUS_OYSTER", "PRECISE_SCISSORS",
                    "ARCANE_SCROLL", "SMALL_CAPSULE", "NEOWS_TALISMAN", "LOST_COFFER",
                    "POMANDER", "BOOMING_CONCH", "FISHING_ROD", "LAVA_ROCK", "PHIAL_HOLSTER",
                    "KALEIDOSCOPE", "NEW_LEAF", "WINGED_BOOTS", "STONE_HUMIDIFIER",
                    "SILVER_CRUCIBLE", "SCROLL_BOXES", "LEAD_PAPERWEIGHT", "DOWSING_ROD"
                ]:
                    run_history["ancient_choice"] = r.get("name", rid)

            master_deck = player.get("deck") or state.get("deck") or []
            if master_deck:
                run_history["tracked_deck"] = list(master_deck)
            all_known_cards = master_deck if master_deck else (
                player.get("hand", [])
                + player.get("draw_pile", [])
                + player.get("discard_pile", [])
                + player.get("exhaust_pile", [])
            )
            TOKEN_AND_CURSE_IDS = set(STATUS_AND_CURSE_IDS) | {"SHIV", "SOVEREIGN_BLADE", "SOUL", "SWEEPING_GAZE", "ASCENDERS_BANE"}
            for c in all_known_cards:
                cname = c.get("name", "")
                cid = str(c.get("id", "")).upper().replace("CARD.", "").strip()
                ctype = c.get("type", "")
                if ctype in ("Status", "Curse") or cid in TOKEN_AND_CURSE_IDS:
                    continue
                if cname and cname not in STARTER_CARD_NAMES and not cid.startswith(("STRIKE_", "DEFEND_")) and cname not in run_history["picked_cards"]:
                    run_history["picked_cards"].append(cname)

            log(f"Run Identified: Character = {char_name}, Floor = {run_history['floor']}, Ancient = {run_history.get('ancient_choice', 'None')}, Cards = {len(run_history['picked_cards'])}")

        if stype == last_state_type:
            stuck_counter += 1
            if stuck_counter > 25:
                if stype not in ["monster", "elite", "boss"]:
                    log(f"[WARNING] Potential soft-lock in {stype}, trying fallback proceed...")
                    api_post({"action": "proceed"})
                stuck_counter = 0
                time.sleep(1)
        else:
            stuck_counter = 0
            last_state_type = stype

        if stype in ["monster", "elite", "boss"]:
            handle_combat(state)
        elif stype == "hand_select":
            handle_hand_select(state)
        elif stype == "rewards":
            handle_rewards(state)
        elif stype == "card_reward":
            handle_card_reward(state)
        elif stype == "map":
            handle_map(state)
        elif stype == "rest_site":
            handle_rest_site(state)
        elif stype == "shop":
            handle_shop(state)
        elif stype == "fake_merchant":
            handle_fake_merchant(state)
        elif stype == "crystal_sphere":
            handle_crystal_sphere(state)
        elif stype == "card_select":
            handle_card_select(state)
        elif stype == "bundle_select":
            handle_bundle_select(state)
        elif stype == "event":
            handle_event(state)
        elif stype == "treasure":
            api_post({"action": "claim_treasure_relic", "index": 0})
            time.sleep(0.5)
            api_post({"action": "proceed"})
            log("Claimed treasure relic and proceeding")
            time.sleep(0.8)
        elif stype == "relic_select":
            handle_relic_select(state)
        elif stype == "overlay":
            api_post({"action": "proceed"})
            time.sleep(0.8)
        elif stype == "game_over":
            hp = player.get("hp", 0)
            is_win = hp > 0
            completed_runs += 1
            log(f"!!! GAME OVER [{completed_runs}/{target_runs}] reached: {'VICTORY' if is_win else 'DEFEAT'} (Final HP: {hp}) !!!")
            write_run_recap(is_win=is_win)
            api_post({"action": "menu_select", "option": "main_menu"})
            reset_run_history()
            log(f"Returned to main menu ({completed_runs}/{target_runs} runs finished).")
            if completed_runs >= target_runs:
                break
            time.sleep(2.5)
        else:
            time.sleep(0.5)


if __name__ == "__main__":
    main()

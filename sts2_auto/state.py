import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from .config import BASE_URL, WIKI_URL, RECAP_DIR, LOG_DIR, STEAM_HISTORY_BASE, STARTER_CARD_IDS, is_status_or_curse_id
from .adaptive import (
    update_from_run_telemetry,
    evolve_macro_strategy_on_batch_complete,
)

# Force direct localhost connection bypassing macOS system proxy
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
urllib.request.install_opener(opener)

run_history = {
    "start_time": "",
    "character": "",
    "seed": "",
    "act": 1,
    "floor": 1,
    "picked_cards": [],
    "events": [],
    "ancient_choice": "",
    "last_enemy": "未知敌人",
    "death_cause": "",
    "tracked_deck": [],
    "tracked_relics": [],
    "skipped_card_on_floor": -1,
    "skipped_card_rewards_count": 0,
    "skipped_card_rewards_floor": -1,
    "last_claimed_card_items_count": None,
    "rerolled_pack_sigs": [],
    "sacrificed_pack_sigs": [],
    "next_node_forced_elite": False,
    "route_context": {"has_shop_ahead": False, "has_rest_ahead": False, "shop_distance": 99, "rest_distance": 99},
    "next_node_is_boss": False,
    "last_combat_state": {},
    "act_boss": "",
    "act_bosses": [],
    "act_encounter_model": None,
    "upcoming_pool_profile": None,
    "_last_seen_map_act": 0,
    "entered_card_reward_screen": False,
    "pending_enchant_type": None,
    "shop_cards_bought_on_floor": {},
    "skipped_special_card_floor": -1,
    "skipped_potion_on_floor": -1,
    "decision_journal": [],
    "combat_entry_snapshot": None,
    "shop_session_summary": None,
    "act_digests": [],
    "last_acknowledged_act": 0,
    "loss_recap_pending": False,
    "_journal_digest_cursor": 0,
    "model_version": "",
    "ascension": None,
    "_pending_map_transition": None,
    "_embark_in_flight": None,
    "combat_mode": "",
    "autonomy_mode": "",
    "game_mode": "",
    "setup_confirmed": False,
    "target_ascension": None,
    "target_game_mode": "",
    "target_character": "",
    "game_version": "",
    "last_alive_hp": None,
    "pending_combat_free_select": None,
    "last_combat_trigger_id": "",
    "last_combat_trigger_round": 0,
    "seen_architect": False,
}

import sys

WIKI_CARD_CACHE = {}

_LOG_STREAM = None
_LOG_WRITE_FILES = True
_DEFAULT_LOG_DIR = LOG_DIR
_DEFAULT_RECAP_DIR = RECAP_DIR


def set_log_options(stream=None, write_files=True):
    """Configures output stream (`None` = sys.stdout) and whether logs append to disk."""
    global _LOG_STREAM, _LOG_WRITE_FILES
    _LOG_STREAM = stream
    _LOG_WRITE_FILES = bool(write_files)


def append_decision_journal(entry, max_entries=30):
    """Appends a concise single-line high-value causal note to run_history['decision_journal']."""
    clean = re.sub(r"\s+", " ", str(entry or "")).strip()
    if not clean:
        return
    journal = run_history.setdefault("decision_journal", [])
    if journal and journal[-1] == clean:
        return
    journal.append(clean)
    overflow = len(journal) - max(1, int(max_entries))
    if overflow > 0:
        del journal[:overflow]
        cursor = int(run_history.get("_journal_digest_cursor", 0) or 0)
        run_history["_journal_digest_cursor"] = max(0, cursor - overflow)


_ACTIVE_BATCH_CACHE = None


def get_active_batch_info(recap_dir=None, force_reload=False):
    """Returns (batch_num, current_count_in_batch) based on recap_batch_*.md files (10 runs per batch)."""
    global _ACTIVE_BATCH_CACHE
    target_dir = recap_dir or RECAP_DIR
    is_prod_dir = (os.path.abspath(target_dir) == os.path.abspath(_DEFAULT_RECAP_DIR))
    if not force_reload and is_prod_dir and _ACTIVE_BATCH_CACHE is not None:
        return _ACTIVE_BATCH_CACHE

    os.makedirs(target_dir, exist_ok=True)
    existing_files = sorted(
        [f for f in os.listdir(target_dir) if f.startswith("recap_batch_") and f.endswith(".md")],
        key=lambda name: int(name.replace("recap_batch_", "").replace(".md", "")) if name.replace("recap_batch_", "").replace(".md", "").isdigit() else 1
    )
    batch_num = 1
    current_count = 0
    if existing_files:
        latest = existing_files[-1]
        num_str = latest.replace("recap_batch_", "").replace(".md", "")
        batch_num = int(num_str) if num_str.isdigit() else len(existing_files)
        with open(os.path.join(target_dir, latest), "r", encoding="utf-8") as f:
            content = f.read()
            current_count = content.count("### 对局")
        if current_count >= 10:
            batch_num += 1
            current_count = 0
    if is_prod_dir:
        _ACTIVE_BATCH_CACHE = (batch_num, current_count)
    return batch_num, current_count


def log(msg, batch_num=None):
    t = time.strftime("%H:%M:%S")
    line = f"[{t}] {msg}"
    target_stream = _LOG_STREAM if _LOG_STREAM is not None else sys.stdout
    print(line, file=target_stream, flush=True)
    if not _LOG_WRITE_FILES:
        return
    if os.environ.get("STS2_LOG_WRITE_FILES", "").strip().lower() in ("0", "false", "no"):
        return
    if LOG_DIR == _DEFAULT_LOG_DIR and (
        ("unittest" in sys.modules or "pytest" in sys.modules)
        and not os.environ.get("STS2_ALLOW_TEST_LOG_FILES")
    ):
        return
    try:
        if batch_num is None:
            batch_num, _ = get_active_batch_info()
        os.makedirs(LOG_DIR, exist_ok=True)
        log_path = os.path.join(LOG_DIR, f"log_batch_{batch_num}.log")
        with open(log_path, "a", encoding="utf-8") as fp:
            fp.write(line + "\n")
    except Exception:
        pass


class ShopStateSerializationError(RuntimeError):
    """Raised when STS2_MCP fails to serialize MerchantRoom shop inventory (HTTP 500)."""

    def __init__(self, message: str, status_code: int = 500, error_data=None):
        super().__init__(message)
        self.status_code = int(status_code or 500)
        self.error_data = error_data or {}


def is_shop_serialization_error_payload(obj) -> bool:
    """Detects STS2_MCP BuildShopState / MerchantRoom.GetLocalInventory error payloads."""
    if isinstance(obj, ShopStateSerializationError):
        return True
    if isinstance(obj, dict):
        if "state_type" in obj:
            return False
        txt = f"{obj.get('error', '')} {obj.get('exception_type', '')} {obj.get('stack_trace', '')} {obj.get('raw', '')}"
    else:
        txt = str(obj or "")
    return any(k in txt for k in ("BuildShopState", "GetLocalInventory", "MerchantRoom"))


def api_get():
    req = urllib.request.Request(BASE_URL, headers={"User-Agent": "STS2-AutoPlayer"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as he:
        raw_body = ""
        parsed = None
        try:
            raw_body = he.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw_body)
        except Exception:
            parsed = None
        err_payload = parsed if isinstance(parsed, dict) else {"raw": raw_body, "error": str(he)}
        if he.code >= 500 and is_shop_serialization_error_payload(err_payload):
            msg = str(err_payload.get("error") or raw_body or he)
            raise ShopStateSerializationError(msg, status_code=he.code, error_data=err_payload) from he
        raise

def api_post(data):
    body = json.dumps(data).encode("utf-8")
    req = urllib.request.Request(
        BASE_URL,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "STS2-AutoPlayer"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        log(f"[API ERROR] Post {data.get('action')} failed: {e}")
        return {"status": "error", "error": str(e)}


PROFILE_URL = BASE_URL.replace("/singleplayer", "/profile") if "/singleplayer" in BASE_URL else f"{BASE_URL.rstrip('/')}/profile"


def api_get_profile(profile_url=None):
    """Fetches /api/v1/profile for save-unlocked modes, characters, and max ascension. Returns dict or None."""
    url = profile_url or PROFILE_URL
    req = urllib.request.Request(url, headers={"User-Agent": "STS2-AutoPlayer"})
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def get_wiki_card(cid, cname=""):
    cid_clean = str(cid or "").strip()
    cname_clean = str(cname or "").strip()
    if not cid_clean and not cname_clean:
        return None
    key = (cid_clean or cname_clean).upper()
    if key in WIKI_CARD_CACHE:
        return WIKI_CARD_CACHE[key]
    if ("unittest" in sys.modules or "pytest" in sys.modules) and not os.environ.get("STS2_ALLOW_HTTP"):
        return None
    q = urllib.parse.quote(cname_clean or cid_clean.replace("_", " "))
    url = f"{WIKI_URL}?query={q}&item_type=card&limit=3"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "STS2-AutoPlayer"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for item in (data.get("results") or []):
            if not isinstance(item, dict):
                continue
            if (cid_clean and item.get("id", "").upper() == cid_clean.upper()) or (cname_clean and item.get("name", "").lower() == cname_clean.lower()):
                WIKI_CARD_CACHE[key] = item
                return item
        if data.get("results"):
            first_res = data["results"][0]
            if isinstance(first_res, dict) and (first_res.get("id") or first_res.get("name")):
                WIKI_CARD_CACHE[key] = first_res
                return first_res
        WIKI_CARD_CACHE[key] = None
        return None
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
        # Network / server offline error: do NOT write permanent None to cache
        return None
    except (json.JSONDecodeError, KeyError, IndexError, TypeError):
        WIKI_CARD_CACHE[key] = None
        return None


def reset_run_history(preserve_config: bool = False):
    saved_model = run_history.get("model_version", "")
    saved_autonomy = run_history.get("autonomy_mode", "")
    saved_combat_mode = run_history.get("combat_mode", "")
    saved_game_version = run_history.get("game_version", "")
    saved_setup_confirmed = run_history.get("setup_confirmed", False)
    saved_game_mode = run_history.get("game_mode", "")
    saved_target_game_mode = run_history.get("target_game_mode", "")
    saved_target_char = run_history.get("target_character", "")
    saved_target_asc = run_history.get("target_ascension", None)

    run_history.clear()
    WIKI_CARD_CACHE.clear()

    run_history.update({
        "start_time": "",
        "character": "",
        "seed": "",
        "act": 1,
        "floor": 1,
        "picked_cards": [],
        "events": [],
        "ancient_choice": "",
        "last_enemy": "未知敌人",
        "death_cause": "",
        "tracked_deck": [],
        "tracked_relics": [],
        "skipped_card_on_floor": -1,
        "skipped_card_rewards_count": 0,
        "skipped_card_rewards_floor": -1,
        "last_claimed_card_items_count": None,
        "rerolled_pack_sigs": [],
        "sacrificed_pack_sigs": [],
        "next_node_forced_elite": False,
        "route_context": {"has_shop_ahead": False, "has_rest_ahead": False, "shop_distance": 99, "rest_distance": 99},
        "next_node_is_boss": False,
        "last_combat_state": {},
        "act_boss": "",
        "act_bosses": [],
        "act_encounter_model": None,
        "upcoming_pool_profile": None,
        "_last_seen_map_act": 0,
        "entered_card_reward_screen": False,
        "pending_enchant_type": None,
        "shop_cards_bought_on_floor": {},
        "skipped_special_card_floor": -1,
        "skipped_potion_on_floor": -1,
        "decision_journal": [],
        "combat_entry_snapshot": None,
        "shop_session_summary": None,
        "act_digests": [],
        "last_acknowledged_act": 0,
        "loss_recap_pending": False,
        "_journal_digest_cursor": 0,
        "model_version": saved_model if preserve_config else "",
        "ascension": None,
        "_pending_map_transition": None,
        "_embark_in_flight": None,
        "combat_mode": saved_combat_mode if preserve_config else "",
        "seen_architect": False,
        "_empty_enemies_play_polls": 0,
        "_turn_plan_acted_round": 0,
        "autonomy_mode": saved_autonomy if preserve_config else "",
        "game_mode": saved_game_mode if preserve_config else "",
        "setup_confirmed": saved_setup_confirmed if preserve_config else False,
        "target_ascension": saved_target_asc if preserve_config else None,
        "target_game_mode": saved_target_game_mode if preserve_config else "",
        "target_character": saved_target_char if preserve_config else "",
        "game_version": saved_game_version if preserve_config else "",
        "last_alive_hp": None,
        "pending_combat_free_select": None,
        "last_combat_trigger_id": "",
        "last_combat_trigger_round": 0,
        "_fruit_juice_failed_floor": -1,
        "_frond_ooc_failed_floor": -1,
    })

def init_tracked_deck(character):
    c = character.lower()
    if "ironclad" in c:
        run_history["tracked_deck"] = [
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_IRONCLAD", "name": "Strike", "type": "Attack"},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_IRONCLAD", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "BASH", "name": "Bash", "type": "Attack", "description": "Deal 8 damage. Apply 2 Vulnerable."},
        ]
    elif "silent" in c:
        run_history["tracked_deck"] = [
            {"id": "STRIKE_SILENT", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_SILENT", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_SILENT", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_SILENT", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_SILENT", "name": "Strike", "type": "Attack"},
            {"id": "DEFEND_SILENT", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_SILENT", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_SILENT", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_SILENT", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_SILENT", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "NEUTRALIZE", "name": "Neutralize", "type": "Attack", "description": "Deal 3 damage. Apply 1 Weak."},
            {"id": "SURVIVOR", "name": "Survivor", "type": "Skill", "description": "Gain 8 block. Discard a card."},
        ]
    elif "defect" in c:
        run_history["tracked_deck"] = [
            {"id": "STRIKE_DEFECT", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_DEFECT", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_DEFECT", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_DEFECT", "name": "Strike", "type": "Attack"},
            {"id": "DEFEND_DEFECT", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_DEFECT", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_DEFECT", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_DEFECT", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "ZAP", "name": "Zap", "type": "Skill", "description": "Channel 1 Lightning."},
            {"id": "DUALCAST", "name": "Dualcast", "type": "Skill", "description": "Evoke your rightmost Orb twice."},
        ]
    elif "regent" in c:
        run_history["tracked_deck"] = [
            {"id": "STRIKE_REGENT", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_REGENT", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_REGENT", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_REGENT", "name": "Strike", "type": "Attack"},
            {"id": "DEFEND_REGENT", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_REGENT", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_REGENT", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_REGENT", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "FALLING_STAR", "name": "Falling Star", "type": "Attack", "description": "Deal 7 damage. Apply 1 Weak."},
            {"id": "VENERATE", "name": "Venerate", "type": "Skill", "description": "Gain 2 stars."},
        ]
    elif "necro" in c:
        run_history["tracked_deck"] = [
            {"id": "STRIKE_NECROBINDER", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_NECROBINDER", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_NECROBINDER", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_NECROBINDER", "name": "Strike", "type": "Attack"},
            {"id": "DEFEND_NECROBINDER", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_NECROBINDER", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_NECROBINDER", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_NECROBINDER", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "BODYGUARD", "name": "Bodyguard", "type": "Skill", "description": "Summon Osty and gain block."},
            {"id": "UNLEASH", "name": "Unleash", "type": "Attack", "description": "Deal damage."},
        ]
    elif "fool" in c:
        run_history["tracked_deck"] = [
            {"id": "STRIKE_FOOL", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_FOOL", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_FOOL", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_FOOL", "name": "Strike", "type": "Attack"},
            {"id": "STRIKE_FOOL", "name": "Strike", "type": "Attack"},
            {"id": "DEFEND_FOOL", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_FOOL", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_FOOL", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "DEFEND_FOOL", "name": "Defend", "type": "Skill", "description": "Gain 5 block."},
            {"id": "FOOLISH_SHOT", "name": "Foolish Shot", "type": "Attack", "description": "Shoot an Arrow to deal 15 damage."},
        ]


def get_current_deck(state=None):
    if state:
        player = state.get("player", {})
        if player.get("relics"):
            run_history["tracked_relics"] = player.get("relics", [])
        deck = player.get("deck", []) or state.get("deck", [])
        if deck:
            run_history["tracked_deck"] = list(deck)
            return run_history["tracked_deck"]
        draw = player.get("draw_pile", [])
        discard = player.get("discard_pile", [])
        exhaust = player.get("exhaust_pile", [])
        hand = player.get("hand", [])
        if draw or discard or hand:
            combined = list(hand) + list(draw) + list(discard) + list(exhaust)
            if combined:
                run_history["tracked_deck"] = combined
                return combined
    if run_history.get("tracked_deck"):
        return run_history["tracked_deck"]
    char = run_history.get("character", "Ironclad") or "Ironclad"
    init_tracked_deck(char)
    return run_history.get("tracked_deck", [])


def get_latest_run_data(expected_seed=None):
    if ("unittest" in sys.modules or "pytest" in sys.modules) and not os.environ.get("STS2_ALLOW_STEAM_DISK"):
        return None

    all_runs = []
    base_dirs = [STEAM_HISTORY_BASE, os.path.expanduser("~/Library/Application Support/SlayTheSpire2/steam")]
    seen_roots = set()
    for b_dir in base_dirs:
        if not b_dir or not os.path.exists(b_dir):
            continue
        rp = os.path.realpath(b_dir)
        if any(rp == sr or rp.startswith(sr + os.sep) for sr in seen_roots):
            continue
        seen_roots = {sr for sr in seen_roots if not sr.startswith(rp + os.sep)}
        seen_roots.add(rp)

    for root_dir in seen_roots:
        for root, _, files in os.walk(root_dir):
            if "history" in root:
                for f in files:
                    if f.endswith(".run"):
                        all_runs.append(os.path.join(root, f))
    if not all_runs:
        return None

    all_runs.sort(key=os.path.getmtime, reverse=True)
    target_seed = str(expected_seed or run_history.get("seed") or "").strip()

    if target_seed and target_seed != "UNKNOWN":
        for rf in all_runs[:15]:
            try:
                with open(rf, "r", encoding="utf-8") as fp:
                    data = json.load(fp)
                    if str(data.get("seed")) == target_seed:
                        return data
            except Exception:
                continue
        # If target_seed was specified and not found, never return an unrelated run file!
        return None

    latest = all_runs[0]
    if time.time() - os.path.getmtime(latest) > 180:
        log(f"Latest run file {latest} is stale (>180s); falling back to memory telemetry")
        return None

    try:
        with open(latest, "r", encoding="utf-8") as fp:
            return json.load(fp)
    except Exception as e:
        log(f"Failed to read run file {latest}: {e}")
        return None


def get_game_version(run_file_data=None, default="v0.115.0"):
    """
    Resolves the exact STS2 build_id/game_version.
    Priority:
    1. build_id from run_file_data (e.g. from Steam .run file)
    2. run_history.get('game_version')
    3. build_id from the latest Steam run file on disk
    4. Environment variable STS2_GAME_VERSION
    5. Fallback default ('v0.115.0')
    """
    if isinstance(run_file_data, dict) and run_file_data.get("build_id"):
        return str(run_file_data["build_id"]).strip()
    if run_history.get("game_version"):
        return str(run_history["game_version"]).strip()
    try:
        latest_run = get_latest_run_data()
        if isinstance(latest_run, dict) and latest_run.get("build_id"):
            ver = str(latest_run["build_id"]).strip()
            if ver:
                run_history["game_version"] = ver
                return ver
    except Exception:
        pass
    env_ver = os.environ.get("STS2_GAME_VERSION")
    if env_ver:
        return str(env_ver).strip()
    return default


def _extract_telemetry_from_run_file(run_file_data):
    char_map = {
        "CHARACTER.DEFECT": "故障机器人 (The Defect)",
        "CHARACTER.IRONCLAD": "铁甲战士 (The Ironclad)",
        "CHARACTER.SILENT": "静默猎手 (The Silent)",
        "CHARACTER.REGENT": "The Regent",
        "CHARACTER.NECROBINDER": "The Necrobinder",
        "CHARACTER.FOOL": "The Fool",
    }
    seed = run_file_data.get("seed", run_history["seed"] or "UNKNOWN")
    start_ts = run_file_data.get("start_time", 0)
    start_time_str = (
        time.strftime("%Y-%m-%d %H:%M", time.localtime(start_ts))
        if start_ts
        else (run_history["start_time"] or time.strftime("%Y-%m-%d %H:%M"))
    )
    players_list = run_file_data.get("players") or []
    first_player = players_list[0] if players_list and isinstance(players_list[0], dict) else {}
    raw_char = first_player.get("character", "")
    character = char_map.get(raw_char, run_history["character"] or "未知职业")
    all_acts = run_file_data.get("map_point_history", [[]])
    floors = [pt for act_pts in all_acts for pt in (act_pts or [])] if all_acts else []
    total_floor = len(floors) if floors else run_history["floor"]

    damage_events = []
    picked_cards = []
    event_notes = []
    structured_events = []
    floor_records = []
    ancient_relic = ""

    for idx, pt in enumerate(floors, 1):
        if not isinstance(pt, dict):
            continue
        pstats_list = pt.get("player_stats") or []
        pstats = pstats_list[0] if pstats_list and isinstance(pstats_list[0], dict) else {}
        dmg = pstats.get("damage_taken", 0) or 0
        anc = [a.get("TextKey", "") for a in (pstats.get("ancient_choice") or []) if isinstance(a, dict) and a.get("was_chosen")]
        if anc and not ancient_relic:
            ancient_relic = anc[0]
        gained_raw = [str(c.get("id", "")).replace("CARD.", "") for c in (pstats.get("cards_gained") or []) if isinstance(c, dict)]
        gained_clean = []
        for c in gained_raw:
            if c not in STARTER_CARD_IDS and not is_status_or_curse_id(c):
                cname = c.replace("_", " ").title()
                picked_cards.append(cname)
                gained_clean.append(c)
        rooms = pt.get("rooms") or []
        enc_id = rooms[0].get("model_id") if rooms and isinstance(rooms[0], dict) else pt.get("map_point_type")
        enc_name = (
            str(enc_id).replace("ENCOUNTER.", "")
            .replace("EVENT.", "")
            .replace("_NORMAL", "")
            .replace("_WEAK", "")
            .replace("_ELITE", "")
            .replace("_", " ")
            .title()
            if enc_id
            else pt.get("map_point_type", "未知")
        )
        mtype = str(pt.get("map_point_type", "")).lower()
        is_combat = mtype in ["monster", "elite", "boss"] or "ENCOUNTER." in str(enc_id or "")
        floor_records.append({
            "floor": idx,
            "is_combat": is_combat,
            "damage_taken": dmg,
            "cards_gained": gained_clean,
            "encounter": enc_name,
        })
        ev_choices = pstats.get("event_choices", []) or []
        if ev_choices and idx > 1:
            raw_title_obj = ev_choices[-1].get("title", "") if isinstance(ev_choices[-1], dict) else ""
            if isinstance(raw_title_obj, dict):
                raw_title_str = str(raw_title_obj.get("key", ""))
            else:
                raw_title_str = str(raw_title_obj or "")
            if ".options." in raw_title_str:
                ev_title = raw_title_str.split(".options.")[-1].split(".")[0].replace("_", " ").title()
            else:
                ev_title = raw_title_str.split(".")[0].replace("_", " ").title()
            event_notes.append(f"第{idx}层【{enc_name}:{ev_title}】" + (f"(-{dmg}血)" if dmg > 0 else ""))
            structured_events.append((enc_name, ev_title, dmg))
        if dmg >= 10 and idx < total_floor:
            damage_events.append((dmg, f"第{idx}层【{enc_name}】(-{dmg}血)"))

    final_pt = floors[-1] if floors and isinstance(floors[-1], dict) else {}
    final_pstats_list = final_pt.get("player_stats") or []
    final_pstats = final_pstats_list[0] if final_pstats_list and isinstance(final_pstats_list[0], dict) else {}
    final_dmg = final_pstats.get("damage_taken", 0) or 0
    final_rooms = final_pt.get("rooms") or []
    killed_event = run_file_data.get("killed_by_event")
    killed_enc = run_file_data.get("killed_by_encounter")
    if killed_event and killed_event != "NONE.NONE":
        killer_raw = killed_event
    elif killed_enc and killed_enc != "NONE.NONE":
        killer_raw = killed_enc
    else:
        killer_raw = (final_rooms[0].get("model_id") if final_rooms and isinstance(final_rooms[0], dict) else None) or run_history.get("last_enemy", "")
    killer_name = (
        str(killer_raw or "")
        .replace("ENCOUNTER.", "")
        .replace("EVENT.", "")
        .replace("_NORMAL", "")
        .replace("_WEAK", "")
        .replace("_ELITE", "")
        .replace("_", " ")
        .title()
    )
    ancient_name = ancient_relic.replace("_", " ").title() if ancient_relic else run_history.get("ancient_choice", "")
    relics_obtained = [
        str(r.get("id", "")).replace("RELIC.", "")
        for r in (first_player.get("relics") or [])
        if isinstance(r, dict) and r.get("id")
    ]
    game_version = str(run_file_data.get("build_id") or "").strip()
    if game_version and not run_history.get("game_version"):
        run_history["game_version"] = game_version
    ascension_val = run_file_data.get("ascension")
    game_mode_val = str(run_file_data.get("game_mode") or "").strip().lower()

    return {
        "seed": seed,
        "start_time_str": start_time_str,
        "character": character,
        "total_floor": total_floor,
        "damage_events": damage_events,
        "picked_cards": picked_cards,
        "event_notes": event_notes,
        "structured_events": structured_events,
        "floor_records": floor_records,
        "killer_name": killer_name,
        "final_dmg": final_dmg,
        "ancient_name": ancient_name,
        "relics_obtained": relics_obtained,
        "ascension": ascension_val,
        "game_mode": game_mode_val,
        "game_version": game_version,
    }


def write_run_recap(
    is_win=False,
    ai_reflection=None,
    model_version=None,
    recap_dir=None,
    sleep_delay=None,
    game_version=None,
    autonomy_mode=None,
    game_mode=None,
    combat_mode=None,
    ascension=None,
    allow_adaptive_save=None,
):
    """
    Writes run telemetry and recap markdown for all completed runs (both victories and defeats).
    Records game version, AI model version, run autonomy mode, in-game mode (STS2 mode + combat mode),
    and ascension level.
    """
    target_dir = recap_dir or RECAP_DIR
    is_custom_recap = (recap_dir is not None and os.path.abspath(recap_dir) != os.path.abspath(RECAP_DIR))
    if allow_adaptive_save is None:
        allow_adaptive_save = not is_custom_recap and not (("unittest" in sys.modules or "pytest" in sys.modules) and not os.environ.get("STS2_ALLOW_PARAM_MUTATION"))
    os.makedirs(target_dir, exist_ok=True)
    delay = (0.0 if not _LOG_WRITE_FILES else 1.2) if sleep_delay is None else max(0.0, float(sleep_delay))
    if delay > 0.0:
        time.sleep(delay)
    run_file_data = get_latest_run_data(expected_seed=run_history.get("seed"))

    raw_game_ver = (
        game_version
        or (run_file_data.get("build_id") if isinstance(run_file_data, dict) else None)
        or get_game_version(run_file_data=run_file_data)
    )
    clean_game_ver = re.sub(r"\s+", " ", str(raw_game_ver or "")).strip() or "v0.115.0"

    if run_file_data:
        t = _extract_telemetry_from_run_file(run_file_data)
        seed = t["seed"]
        if seed and seed != "UNKNOWN" and not run_history.get("seed"):
            run_history["seed"] = seed
        start_time_str = t["start_time_str"]
        character = t["character"]
        total_floor = t["total_floor"]
        killer_name = "" if is_win else t["killer_name"]
        final_dmg = 0 if is_win else t["final_dmg"]
        ancient_name = t["ancient_name"]
        picked_cards = t["picked_cards"]
        damage_events = t["damage_events"]
        event_notes = t["event_notes"]

        top_damage = [e[1] for e in sorted(damage_events, key=lambda x: x[0], reverse=True)[:3]]
        damage_str = "、".join(top_damage) if top_damage else "无"
        cards_str = "、".join(picked_cards) if picked_cards else ("、".join(run_history["picked_cards"]) if run_history["picked_cards"] else "无")
        events_str = "、".join(event_notes) if event_notes else "无"
        killer_str = f"【{killer_name}】(-{final_dmg}血)" if killer_name else "未知"
        ancient_str = ancient_name or "无"
        act = len(run_file_data.get("map_point_history", [])) or run_history["act"]
        floor = total_floor

        raw_dmgs = [(d, re.sub(r"第\d+层【([^】]+)】.*", r"\1", s)) for d, s in damage_events]
        update_from_run_telemetry(
            seed=seed,
            character=character,
            total_floor=total_floor,
            is_win=is_win,
            picked_cards=picked_cards,
            ancient_relic=ancient_name,
            damage_events=raw_dmgs,
            event_choices=t["structured_events"],
            killer_name=killer_name,
            killer_dmg=final_dmg,
            floor_records=t["floor_records"],
            relics_obtained=t.get("relics_obtained", []),
            allow_save=allow_adaptive_save,
        )
        if is_win:
            log(f"[Adaptive AI] Calibrated victory telemetry for seed {seed} ({character}, Floor {total_floor}).")
    else:
        start_time_str = run_history.get("start_time") or time.strftime("%Y-%m-%d %H:%M")
        seed = run_history.get("seed") or "UNKNOWN"
        character = run_history.get("character") or "未知职业"
        act = run_history.get("act", 1)
        floor = run_history.get("floor", 1)
        cards_str = "、".join(run_history.get("picked_cards", [])) if run_history.get("picked_cards") else "无"
        last_enemy = "" if is_win else run_history.get("last_enemy", "未知敌人")
        ancient_pick = run_history.get("ancient_choice", "")
        killer_str = f"【{last_enemy}】" if last_enemy else "未知"
        ancient_str = ancient_pick or "无"
        events_str = "、".join(run_history.get("events", [])) if run_history.get("events") else "无"
        journal_dmgs = [j for j in (run_history.get("decision_journal") or []) if re.search(r"-\d+\s*HP", j)]
        damage_str = "、".join(journal_dmgs[-3:]) if journal_dmgs else "无"
        update_from_run_telemetry(
            seed=seed,
            character=character,
            total_floor=floor,
            is_win=is_win,
            picked_cards=run_history.get("picked_cards", []),
            ancient_relic=ancient_pick,
            killer_name=last_enemy,
            allow_save=allow_adaptive_save,
        )

    batch_num, current_count = get_active_batch_info(recap_dir=target_dir, force_reload=True)
    filename = f"recap_batch_{batch_num}.md"
    filepath = os.path.join(target_dir, filename)

    raw_model = model_version if model_version is not None else run_history.get("model_version", "")
    clean_model = re.sub(r"\s+", " ", str(raw_model or "")).strip()
    model_str = clean_model if clean_model else "未注明"
    clean_run_mode = re.sub(r"\s+", " ", str(autonomy_mode or run_history.get("autonomy_mode") or "coach")).strip() or "coach"
    raw_gm = game_mode or (t.get("game_mode") if run_file_data else "") or run_history.get("game_mode") or run_history.get("target_game_mode") or "standard"
    clean_game_mode = re.sub(r"\s+", " ", str(raw_gm or "standard")).strip().lower() or "standard"
    if clean_run_mode == "ooc_only":
        clean_combat_mode = re.sub(r"\s+", " ", str(combat_mode or "manual (ooc_only)")).strip()
    else:
        clean_combat_mode = re.sub(r"\s+", " ", str(combat_mode or run_history.get("combat_mode") or "smart")).strip() or "smart"
    ingame_mode_str = f"{clean_game_mode} / 战斗:{clean_combat_mode}"

    raw_asc = ascension
    if raw_asc is None and run_file_data and t.get("ascension") is not None:
        raw_asc = t.get("ascension")
    if raw_asc is None:
        raw_asc = run_history.get("ascension")
    if raw_asc is None and run_history.get("target_ascension") is not None:
        ta = run_history.get("target_ascension")
        if isinstance(ta, int) or (isinstance(ta, str) and ta.lstrip("-").isdigit()):
            raw_asc = int(ta)
    if raw_asc is not None and str(raw_asc).lstrip("-").isdigit():
        asc_str = f"进阶 {int(raw_asc)}"
    elif raw_asc:
        asc_str = str(raw_asc).strip()
    else:
        asc_str = "未知"

    if is_win:
        entry = f"""### 对局 {current_count + 1}
- **开始时间**：{start_time_str}
- **游戏版本**：{clean_game_ver}
- **模型版本**：{model_str}
- **运行模式**：{clean_run_mode}
- **游戏内模式**：{ingame_mode_str}
- **进阶**：{asc_str}
- **职业**：{character}
- **种子**：`{seed}`
- **对局结果**：通关
- **开局遗物**：{ancient_str}
- **抓牌记录**：{cards_str}
- **事件选择**：{events_str}
<!-- 达成：第{act}幕 第{floor}层 -->
---
"""
    else:
        clean_reflection = ""
        if ai_reflection is not None:
            clean_reflection = re.sub(r"\s+", " ", str(ai_reflection)).strip()
            if len(clean_reflection) > 300:
                log(f"[Recap] Truncating AI reflection from {len(clean_reflection)} to 300 chars.")
                clean_reflection = clean_reflection[:299] + "…"
        reflection_line = f"- **AI 复盘结论**：{clean_reflection}\n" if clean_reflection else ""
        entry = f"""### 对局 {current_count + 1}
- **开始时间**：{start_time_str}
- **游戏版本**：{clean_game_ver}
- **模型版本**：{model_str}
- **运行模式**：{clean_run_mode}
- **游戏内模式**：{ingame_mode_str}
- **进阶**：{asc_str}
- **职业**：{character}
- **种子**：`{seed}`
- **止步层数**：第 {act} 幕 第 {floor} 层
- **战败原因**：{killer_str}
- **开局遗物**：{ancient_str}
- **抓牌记录**：{cards_str}
- **事件选择**：{events_str}
- **道中大战损**：{damage_str}
{reflection_line}---
"""
    if not os.path.exists(filepath):
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(f"# Slay the Spire 2 对局记录 (批次 {batch_num})\n\n")
    with open(filepath, "a", encoding="utf-8") as f:
        f.write(entry)
    log(f"[{clean_game_ver}] [Model: {model_str}] [RunMode: {clean_run_mode} | InGameMode: {ingame_mode_str} | Ascension: {asc_str}] {'Victory' if is_win else 'Loss'} recap written to {filepath} successfully.", batch_num=batch_num)

    if current_count + 1 >= 10:
        if allow_adaptive_save:
            _, note = evolve_macro_strategy_on_batch_complete(batch_num, filepath)
            log(f"[Adaptive AI] Batch {batch_num} (10 runs) macro evolution completed: {note}", batch_num=batch_num)
    get_active_batch_info(recap_dir=target_dir, force_reload=True)


def write_loss_recap():
    return write_run_recap(is_win=False)


def record_victory_telemetry():
    return write_run_recap(is_win=True)

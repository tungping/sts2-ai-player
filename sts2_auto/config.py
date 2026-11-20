import os

BASE_URL = "http://127.0.0.1:15526/api/v1/singleplayer"
WIKI_URL = "http://127.0.0.1:15526/api/v1/wiki"
PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(PACKAGE_DIR)
RECAP_DIR = os.path.join(PROJECT_DIR, "STS2 Recap")
LOG_DIR = os.path.join(PROJECT_DIR, "logs")
def _get_steam_history_base():
    env_path = os.environ.get("STS2_STEAM_PATH")
    if env_path and os.path.exists(env_path):
        return env_path
    mac_base = os.path.expanduser("~/Library/Application Support/SlayTheSpire2/steam")
    win_base = os.path.expandvars(r"%LOCALAPPDATA%\SlayTheSpire2\steam")
    linux_base = os.path.expanduser("~/.local/share/SlayTheSpire2/steam")
    for b in [mac_base, win_base, linux_base]:
        if os.path.exists(b):
            return b
    return mac_base

STEAM_HISTORY_BASE = _get_steam_history_base()

STARTER_CARD_IDS = {
    "STRIKE", "DEFEND", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD",
    "STRIKE_SILENT", "DEFEND_SILENT", "STRIKE_DEFECT", "DEFEND_DEFECT",
    "STRIKE_REGENT", "DEFEND_REGENT", "STRIKE_NECROBINDER", "DEFEND_NECROBINDER",
    "STRIKE_FOOL", "DEFEND_FOOL", "FOOLISH_SHOT",
    "BASH", "NEUTRALIZE", "SURVIVOR", "ZAP", "DUALCAST", "FALLING_STAR",
    "VENERATE", "BODYGUARD", "UNLEASH", "ASCENDERS_BANE", "GREED", "INJURY", "CURSE"
}

STARTER_CARD_NAMES = {
    "Strike", "Defend", "Bash", "Neutralize", "Survivor", "Zap",
    "Dualcast", "Falling Star", "Venerate", "Bodyguard", "Unleash",
    "Ascender's Bane", "Greed", "Injury"
    , "Foolish Shot"
}

STATUS_AND_CURSE_IDS = {
    "ASCENDERS_BANE", "BAD_LUCK", "CLUMSY", "CURSE_OF_THE_BELL", "DEBT", "DECAY",
    "DOUBT", "ENTHRALLED", "FOLLY", "GREED", "GUILTY", "INJURY", "NORMALITY",
    "POOR_SLEEP", "REGRET", "SHAME", "SPORE_MIND", "WRITHE",
    "BECKON", "BURN", "DAZED", "DEBRIS", "DISINTEGRATION", "FRANTIC_ESCAPE",
    "INFECTION", "MIND_ROT", "SLIMED", "SLOTH", "SOOT", "TOXIC", "VOID",
    "WASTE_AWAY", "WITHER", "WOUND"
}

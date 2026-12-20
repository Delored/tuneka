"""Application paths, environment defaults, and the theme palette."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
IS_WINDOWS = sys.platform.startswith("win")
IS_FROZEN = getattr(sys, "frozen", False)
if "TUNEKA_DATA_DIR" in os.environ:
    APP_DATA_DIR = Path(os.environ["TUNEKA_DATA_DIR"]).expanduser()
elif IS_WINDOWS and IS_FROZEN:
    local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    APP_DATA_DIR = local_app_data / "Tuneka"
else:
    APP_DATA_DIR = ROOT
RESOURCES = APP_DATA_DIR / "resources"
BIN_DIR = RESOURCES / "bin"
if "TUNEKA_DOWNLOADS" in os.environ:
    DOWNLOADS = Path(os.environ["TUNEKA_DOWNLOADS"]).expanduser()
elif IS_WINDOWS and IS_FROZEN:
    DOWNLOADS = Path.home() / "Downloads"
else:
    DOWNLOADS = ROOT / "downloads"
SETTINGS_PATH = APP_DATA_DIR / "settings.json"
APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
DOWNLOADS.mkdir(parents=True, exist_ok=True)

THEMES = {
    "olive": {
        "label": "Оливкова", "bg": "#111511", "card": "#1b211c", "ink": "#f0f4ed",
        "muted": "#9aa797", "accent": "#c4e88a", "accent_text": "#223017", "accent_hover": "#d6f4a5",
        "field": "#141a15", "border": "#343e32", "outline": "#3c4937", "heading": "#202821",
        "table_fg": "#dce3d2", "selected": "#34442c", "selected_fg": "#f2f7e9",
        "scrollbar": "#343e32", "progress_trough": "#2a3124", "disabled": "#343c2b",
        "disabled_text": "#89917d", "focus": "#8fae52", "entry_select": "#506b32",
        "secondary": "#2a3025", "secondary_hover": "#353e2d", "secondary_text": "#e8eddf",
        "secondary_disabled": "#252a21", "secondary_disabled_text": "#79806f",
    },
    "purple": {
        "label": "Фіолетова", "bg": "#111018", "card": "#1c1927", "ink": "#f4f0ff",
        "muted": "#aaa1bc", "accent": "#bfa0f5", "accent_text": "#241739", "accent_hover": "#d2b9ff",
        "field": "#15121e", "border": "#342b45", "outline": "#483959", "heading": "#211d30",
        "table_fg": "#e3d9ed", "selected": "#372b4c", "selected_fg": "#fff8ff",
        "scrollbar": "#453658", "progress_trough": "#30263f", "disabled": "#393143",
        "disabled_text": "#9589a2", "focus": "#aa7de2", "entry_select": "#624783",
        "secondary": "#2a2437", "secondary_hover": "#3c314c", "secondary_text": "#eee5f5",
        "secondary_disabled": "#292330", "secondary_disabled_text": "#8c8198",
    },
    "light": {
        "label": "Світла", "bg": "#f3f2f7", "card": "#ffffff", "ink": "#242132",
        "muted": "#686174", "accent": "#7150b8", "accent_text": "#fffefe", "accent_hover": "#60409f",
        "field": "#faf9fc", "border": "#ddd7e6", "outline": "#c6bcd5", "heading": "#f4f0f8",
        "table_fg": "#383140", "selected": "#e8ddfa", "selected_fg": "#3e2469",
        "scrollbar": "#bdb2ce", "progress_trough": "#e5dfee", "disabled": "#e6e0ed",
        "disabled_text": "#80758d", "focus": "#8664ca", "entry_select": "#d9c6f5",
        "secondary": "#eee9f5", "secondary_hover": "#e0d6ee", "secondary_text": "#443451",
        "secondary_disabled": "#f1edf5", "secondary_disabled_text": "#8b8098",
    },
}

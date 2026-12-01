"""decky-links.json: what a storage medium says about itself.

Version 1 is a single launch link — the medium *is* one game:

    {"version": 1, "uri": "steam://rungameid/400", "title": "…", "icon": "…"}

Version 2 adds the games that live on the medium (issue #10). Each is named by
what it is, not by a Steam id, so the same medium works on any Deck: the Deck
it is inserted into creates its own shortcut for each, with its own launcher.

    {"version": 2,
     "uri": "…", "title": "…", "icon": "…",            # optional, as in v1
     "games": [{"title": "Blast Corps", "system": "n64",
                "path": "roms/n64/Blast Corps (USA).z64"}]}

The rules that keep a medium from being more than data:

- ``path`` is relative to the medium's root and must stay inside it. No
  absolute paths, no ``..``, no quote characters (it is placed inside a quoted
  launch option, and a quote in it would end that quoting).
- ``system`` names an emulator family from a fixed set. The command that runs
  is chosen by the Deck (see launchers.py), never written on the medium.
- Bounded: a manifest cannot make the plugin hold or create unbounded work.
"""

import json
import os
import posixpath
import re
from typing import Any, Dict, List, Optional

PAYLOAD_FILENAME = "decky-links.json"

MAX_GAMES = 500
MAX_TITLE = 128
MAX_PATH = 1024

# Emulator families, by EmuDeck's ROM folder names — the layout people already
# have. A medium may only name one of these.
SYSTEMS = frozenset({
    "n64", "nes", "snes", "gb", "gbc", "gba", "nds", "gc", "dos",
    "genesis", "megadrive", "mastersystem", "gamegear", "psx",
})


def clean_title(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:MAX_TITLE]


# Artwork a game may name: a file on the medium, or one inside the game's zip
# ("roms/dos/bn10b.zip#BATT.GIF").
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".bmp")
ICON_EXTENSIONS = IMAGE_EXTENSIONS + (".ico",)
DOS_PROGRAMS = (".exe", ".com", ".bat")
_SEGMENT = r"[A-Za-z0-9_~$!#%&@^()\-]{1,8}(?:\.[A-Za-z0-9_~$!#%&@^()\-]{1,3})?"
# Every part 8.3: DOSBox Pure shows a longer name under a mangled short one
# (COMMAN~1), which a path written here would not match.
START_PATTERN = re.compile(rf"^{_SEGMENT}(?:\\{_SEGMENT})*$")


def valid_start(value) -> bool:
    """A DOS path to a program on drive C, as AUTOBOOT.DBP holds it."""
    if not isinstance(value, str) or not value.upper().startswith("C:\\") or len(value) > 128:
        return False
    if not value.lower().endswith(DOS_PROGRAMS):
        return False
    return bool(START_PATTERN.match(value[3:]))


def safe_relative_path(value: Any) -> Optional[str]:
    """``value`` as a normalised path inside the medium, or None if it is not one."""
    if not isinstance(value, str) or not value or len(value) > MAX_PATH:
        return None
    if '"' in value or "'" in value or "\\" in value or "\0" in value:
        return None
    if value.startswith("/"):
        return None
    normal = posixpath.normpath(value)
    if normal == "." or normal.startswith("../") or normal == "..":
        return None
    return normal


def parse_game(entry: Any) -> Optional[Dict[str, str]]:
    if not isinstance(entry, dict):
        return None
    path = safe_relative_path(entry.get("path"))
    system = entry.get("system")
    if path is None or system not in SYSTEMS:
        return None
    title = clean_title(entry.get("title")) or title_from_filename(path)
    game = {"title": title, "system": system, "path": path}
    # Optional: artwork on the medium, and for DOS the program to start.
    for key, extensions in (("image", IMAGE_EXTENSIONS), ("icon", ICON_EXTENSIONS)):
        art = safe_relative_path(entry.get(key))
        if art and art.lower().endswith(extensions):
            game[key] = art
    if system == "dos" and valid_start(entry.get("start")):
        game["start"] = entry["start"].upper()
    return game


def parse(data: Any) -> Optional[Dict[str, Any]]:
    """Normalise a decoded decky-links.json, or None if it is not a valid one.

    Always returns the same shape — uri, title, icon, games — whichever version
    was read, so callers need not care. A v2 file with neither a link nor a
    valid game is not a payload.
    """
    if not isinstance(data, dict):
        return None
    version = data.get("version")
    uri = data.get("uri") if isinstance(data.get("uri"), str) else ""
    common = {
        "uri": uri,
        "title": clean_title(data.get("title")),
        "icon": data.get("icon") if isinstance(data.get("icon"), str) else "",
    }
    if version == 1:
        if not uri:
            return None
        return {"version": 1, **common, "games": []}
    if version == 2:
        raw = data.get("games")
        games: List[Dict[str, str]] = []
        seen = set()
        if isinstance(raw, list):
            for entry in raw[:MAX_GAMES]:
                game = parse_game(entry)
                if game and game["path"] not in seen:
                    seen.add(game["path"])
                    games.append(game)
        if not uri and not games:
            return None
        return {"version": 2, **common, "games": games}
    return None


def read(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return parse(json.load(f))
    except (OSError, ValueError):
        return None


def compose(uri: str = "", title: str = "", icon: str = "",
            games: Optional[List[Dict[str, str]]] = None) -> Optional[Dict[str, Any]]:
    """The file to write, or None when there is nothing to say.

    Version 1 when there are no games, so a medium that is only a launch link
    stays readable by older versions of the plugin.
    """
    games = games or []
    if games:
        out: Dict[str, Any] = {"version": 2}
        if uri:
            out.update({"uri": uri, "title": title, "icon": icon})
        out["games"] = [
            {k: g[k] for k in ("title", "system", "path", "image", "icon", "start") if g.get(k)}
            for g in games
        ]
        return out
    if uri:
        return {"version": 1, "uri": uri, "title": title, "icon": icon}
    return None


def title_from_filename(path: str) -> str:
    """A shortcut name from a ROM file name, the way Steam ROM Manager names them.

    "roms/n64/Blast Corps (USA).z64" → "Blast Corps". Region and dump tags in
    brackets go; underscores become spaces.
    """
    stem = os.path.splitext(os.path.basename(path))[0]
    out, depth = [], 0
    for ch in stem:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        elif depth == 0:
            out.append(ch)
    title = " ".join("".join(out).replace("_", " ").split())
    return clean_title(title or stem)

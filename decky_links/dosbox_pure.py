"""Make DOSBox Pure start a game's program instead of showing its menu.

DOSBox Pure lists every program in a game's zip and asks which to run. When the
user picks one as the default (right on the d-pad in its menu), it saves that
choice as ``C:\\AUTOBOOT.DBP`` in the game's save file — a zip named after the
game, ``<game>.pure.zip``, in RetroArch's save folder. Observed on a Deck:

    saves/bn10b.pure.zip → AUTOBOOT.DBP = "C:\\BN.EXE\\r\\n-1"

Writing that file when a game is added makes its first launch go straight into
the game. Only ever written where the save file has no choice yet: a choice the
user made is theirs, and never overwritten.
"""

import os
import zipfile
from typing import Optional

AUTOBOOT = "AUTOBOOT.DBP"
CORE_DIR = "DOSBox-pure"

# Where RetroArch keeps its config, most likely first: EmuDeck installs the
# Flatpak.
CONFIG_DIRS = (
    os.path.join(".var", "app", "org.libretro.RetroArch", "config", "retroarch"),
    os.path.join(".config", "retroarch"),
)


def uses_dosbox_pure(launch: str) -> bool:
    return "dosbox_pure" in (launch or "")


def _read_cfg(path: str) -> dict:
    out = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                key, sep, value = line.partition("=")
                if sep:
                    out[key.strip()] = value.strip().strip('"')
    except OSError:
        pass
    return out


def save_path(rom_path: str, home: str) -> Optional[str]:
    """Where DOSBox Pure keeps the save file for the game at ``rom_path``."""
    for sub in CONFIG_DIRS:
        config_dir = os.path.join(home, sub)
        cfg_file = os.path.join(config_dir, "retroarch.cfg")
        if os.path.isfile(cfg_file):
            break
    else:
        return None
    cfg = _read_cfg(cfg_file)
    if cfg.get("savefiles_in_content_dir") == "true":
        base = os.path.dirname(rom_path)
    else:
        base = cfg.get("savefile_directory", "")
        if base in ("", "default"):
            base = os.path.join(config_dir, "saves")
        elif base.startswith(":"):
            base = os.path.join(config_dir, base[1:].lstrip("/\\"))
        elif base.startswith("~"):
            base = os.path.join(home, base[1:].lstrip("/"))
    if cfg.get("sort_savefiles_by_content_enable") == "true":
        base = os.path.join(base, os.path.basename(os.path.dirname(rom_path)))
    if cfg.get("sort_savefiles_enable") == "true":
        base = os.path.join(base, CORE_DIR)
    stem = os.path.splitext(os.path.basename(rom_path))[0]
    return os.path.join(base, stem + ".pure.zip")


def set_autoboot(rom_path: str, start: str, home: str, uid: int = -1, gid: int = -1) -> bool:
    """Record ``start`` as the program to run for this game, unless the user
    already chose one. True when it was written."""
    path = save_path(rom_path, home)
    if not path:
        return False
    body = f"{start}\r\n-1".encode("ascii")
    try:
        if os.path.exists(path):
            with zipfile.ZipFile(path) as z:
                if any(n.upper() == AUTOBOOT for n in z.namelist()):
                    return False
            mode = "a"
        else:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            mode = "w"
        with zipfile.ZipFile(path, mode, compression=zipfile.ZIP_STORED) as z:
            z.writestr(AUTOBOOT, body)
        if uid >= 0:
            try:
                os.chown(path, uid, gid)
            except OSError:
                pass
        return True
    except (OSError, zipfile.BadZipFile, ValueError):
        return False

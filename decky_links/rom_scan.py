"""Find games on a medium that has no manifest, by the layout people already use.

Only two places are looked at — ``roms/<system>/`` and EmuDeck's
``Emulation/roms/<system>/`` — and only files with that system's extensions,
directly inside the system folder. That is deliberately narrow. A medium with
no manifest has not said what it is, so a find is only ever offered, never
added (the user presses Add), and the narrower the search the less a data
stick that happens to hold a ROM backup gets offered.

Bounded: a card holding thousands of files must not stall the poll loop, so
the scan stops at MAX_FILES and runs off the event loop's thread.
"""

import os
from typing import Dict, List

from decky_links.manifest import title_from_filename

ROM_ROOTS = ("roms", os.path.join("Emulation", "roms"))

# Extensions per EmuDeck folder. Archives only where the emulator takes them as
# the game itself — DOSBox Pure runs a .zip; for a cartridge system a .zip is
# just as likely to be a pack of something else.
EXTENSIONS: Dict[str, frozenset] = {
    "n64": frozenset({".z64", ".n64", ".v64"}),
    "nes": frozenset({".nes"}),
    "snes": frozenset({".sfc", ".smc"}),
    "gb": frozenset({".gb"}),
    "gbc": frozenset({".gbc"}),
    "gba": frozenset({".gba"}),
    "nds": frozenset({".nds"}),
    "gc": frozenset({".rvz", ".gcz", ".iso"}),
    "dos": frozenset({".zip", ".dosz"}),
    "genesis": frozenset({".md", ".gen", ".bin"}),
    "megadrive": frozenset({".md", ".gen", ".bin"}),
    "mastersystem": frozenset({".sms"}),
    "gamegear": frozenset({".gg"}),
    "psx": frozenset({".chd", ".pbp", ".cue"}),
}

MAX_FILES = 2000


def scan(mountpoint: str) -> List[Dict[str, str]]:
    """Games found on the medium mounted at ``mountpoint``, as manifest entries."""
    found: List[Dict[str, str]] = []
    seen = set()
    for root in ROM_ROOTS:
        base = os.path.join(mountpoint, root)
        try:
            systems = sorted(os.listdir(base))
        except OSError:
            continue
        for system in systems:
            extensions = EXTENSIONS.get(system)
            if not extensions:
                continue
            folder = os.path.join(base, system)
            try:
                entries = sorted(os.scandir(folder), key=lambda e: e.name)
            except OSError:
                continue
            for entry in entries:
                if len(found) >= MAX_FILES:
                    return found
                name = entry.name
                if name.startswith(".") or '"' in name or "'" in name or "\\" in name:
                    continue
                if os.path.splitext(name)[1].lower() not in extensions:
                    continue
                try:
                    if not entry.is_file():
                        continue
                except OSError:
                    continue
                relative = f"{root}/{system}/{name}".replace(os.sep, "/")
                if relative in seen:
                    continue
                seen.add(relative)
                found.append({
                    "title": title_from_filename(name),
                    "system": system,
                    "path": relative,
                })
    return found

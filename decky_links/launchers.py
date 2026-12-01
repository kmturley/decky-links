"""How this Deck launches a game of a given system (issue #10).

A medium names a game's system — "n64" — and never the command that runs it.
The command is this Deck's to choose, in this order:

1. **Learned from an existing shortcut.** If the library already holds a
   shortcut for an N64 game, it shows exactly how this Deck launches N64
   games — launcher, start directory, arguments, whatever quirks the user's
   setup has. A new N64 game gets the same, with its own ROM path swapped in.
   This is what makes it work on a setup nobody anticipated.
2. **EmuDeck's launchers**, wherever its ``Emulation/tools/launchers`` folder
   is — on a mounted card or in the home directory — with the cores EmuDeck
   itself uses.

A system with neither cannot be added, and is reported rather than turned into
a shortcut that does not launch.
"""

import os
import re
from collections import Counter
from typing import Dict, Iterable, List, Optional, Tuple

from decky_links.rom_scan import EXTENSIONS

# Stands in for the ROM path inside a template. Not "{rom}": a shortcut's own
# arguments may contain braces.
ROM = "\x00ROM\x00"

_ROOTS = ("/run/media/", "/media/", "/mnt/", "/home/")

# EmuDeck's RetroArch cores, as its own shortcuts name them.
_RETROARCH_CORES = {
    "n64": "mupen64plus_next_libretro.so",
    "nes": "mesen_libretro.so",
    "snes": "snes9x_libretro.so",
    "gb": "gambatte_libretro.so",
    "gbc": "gambatte_libretro.so",
    "gba": "mgba_libretro.so",
    "nds": "melondsds_libretro.so",
    "dos": "dosbox_pure_libretro.so",
    "genesis": "genesis_plus_gx_libretro.so",
    "megadrive": "genesis_plus_gx_libretro.so",
    "mastersystem": "genesis_plus_gx_libretro.so",
    "gamegear": "genesis_plus_gx_libretro.so",
    "psx": "swanstation_libretro.so",
}

Template = Dict[str, str]   # {"exe", "dir", "opts"} with ROM where the path goes


def find_rom(text: str, system: str) -> Optional[Tuple[int, int]]:
    """Where a ROM path for ``system`` sits in ``text``, as (start, end), or None.

    The path may be unquoted and full of spaces — Steam ROM Manager's
    RetroArch shortcuts put launcher and ROM in one field — so it is found by
    its shape rather than by quoting: a ``/roms/<system>/`` folder, back to the
    nearest media or home root before it, forward to the system's extension.
    """
    marker = f"/roms/{system}/"
    at = text.find(marker)
    if at < 0:
        return None
    start = max(text.rfind(root, 0, at) for root in _ROOTS)
    if start < 0:
        return None
    # "/media/" also matches inside "/run/media/", later than the real start.
    if text[max(0, start - 4):start] == "/run":
        start -= 4
    extensions = "|".join(re.escape(e) for e in sorted(EXTENSIONS.get(system, ())))
    if not extensions:
        return None
    tail = re.match(
        rf"[^\"/]*?(?:{extensions})(?=[\"'\s]|$)", text[at + len(marker):], re.IGNORECASE,
    )
    if not tail:
        return None
    return start, at + len(marker) + tail.end()


def template_from_shortcut(exe: str, start_dir: str, opts: str) -> Optional[Tuple[str, Template]]:
    """The system and launch template a shortcut demonstrates, or None."""
    for system in EXTENSIONS:
        for field, text in (("exe", exe), ("opts", opts)):
            span = find_rom(text or "", system)
            if span:
                template = {"exe": exe or "", "dir": start_dir or "", "opts": opts or ""}
                template[field] = text[: span[0]] + ROM + text[span[1]:]
                return system, template
    return None


def learn(shortcuts: Iterable[Dict[str, str]]) -> Dict[str, Template]:
    """One template per system: the one most of its shortcuts share."""
    seen: Dict[str, Counter] = {}
    for sc in shortcuts:
        found = template_from_shortcut(sc.get("exe", ""), sc.get("dir", ""), sc.get("opts", ""))
        if found:
            system, template = found
            key = (template["exe"], template["dir"], template["opts"])
            seen.setdefault(system, Counter())[key] += 1
    return {
        system: dict(zip(("exe", "dir", "opts"), counts.most_common(1)[0][0]))
        for system, counts in seen.items()
    }


def emudeck_launchers(volumes: Iterable[str], home: str) -> Optional[str]:
    """EmuDeck's launcher folder on this Deck, if there is one."""
    for root in list(volumes) + [home]:
        folder = os.path.join(root, "Emulation", "tools", "launchers")
        if os.path.isfile(os.path.join(folder, "retroarch.sh")):
            return folder
    return None


def emudeck_template(system: str, launchers: str) -> Optional[Template]:
    if system == "gc":
        if not os.path.isfile(os.path.join(launchers, "dolphin-emu.sh")):
            return None
        return {
            "exe": f'"{launchers}/dolphin-emu.sh"',
            "dir": launchers,
            "opts": f'-b -e "{ROM}"',
        }
    core = _RETROARCH_CORES.get(system)
    if not core:
        return None
    return {
        "exe": f'"{launchers}/retroarch.sh"',
        "dir": launchers,
        "opts": f'-L /{core} "{ROM}"',
    }


def resolve(system: str, learned: Dict[str, Template], launchers: Optional[str]) -> Optional[Template]:
    if system in learned:
        return learned[system]
    if launchers:
        return emudeck_template(system, launchers)
    return None


def fill(template: Template, rom_path: str) -> Dict[str, str]:
    """A concrete shortcut — exe, dir, opts — for the ROM at ``rom_path``."""
    return {k: v.replace(ROM, rom_path) for k, v in template.items()}


def systems_with_launchers(learned: Dict[str, Template], launchers: Optional[str]) -> List[str]:
    return sorted(s for s in EXTENSIONS if resolve(s, learned, launchers))

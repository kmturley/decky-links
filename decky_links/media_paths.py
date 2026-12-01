"""Which removable volumes a library shortcut depends on, and whether they are here.

A non-Steam shortcut is three strings — executable, start directory, launch
options — and the paths in them are what decide whether it can run. Where a
path lands differs by tool: Steam ROM Manager's RetroArch parser puts the
launcher *and* the ROM in the executable field, unquoted, spaces and all
(``/run/media/deck/SC256/.../retroarch.sh -L core.so /run/media/deck/SC256/roms/n64/Blast Corps (USA).z64``),
while its Dolphin and melonDS parsers put the ROM in the launch options. So
rather than parse a command line, this finds every place a removable-media
root appears in any of the three strings and reduces each to the volume it
names.

A volume, not a full path, is deliberate. Recovering a full path out of an
unquoted string with spaces in it means guessing where it ends; the volume
root never has that problem, and it is what actually comes and goes. A
shortcut whose volume is mounted but whose ROM has been deleted is broken in a
way hiding would not fix anyway.

Pure functions plus two that touch the filesystem (:func:`is_present`,
:func:`mounted_volumes`), so the parsing is testable against real shortcut
strings without a Deck.
"""

import os
import pwd
from typing import Dict, Iterable, List, Optional, Set

# Where removable media are mounted. udisks uses /run/media/<user>/<label>,
# which is what SteamOS uses for SD cards and USB drives in both Game Mode and
# desktop mode. /media/<label> and /mnt/<name> are the older conventions, and
# the places a user mounting something by hand tends to reach for.
MEDIA_ROOTS = ("/run/media/", "/media/")
MNT_ROOT = "/mnt/"

# Characters that end a path component when it is not followed by "/". A
# quote closes a quoted path; whitespace ends an unquoted one. The label
# itself may contain spaces ("My Games"), which is why whitespace only ends a
# component that is not followed by a separator — see _component.
_QUOTES = "\"'"


def _is_user(name: str) -> bool:
    try:
        pwd.getpwnam(name)
        return True
    except (KeyError, TypeError):
        return False


def _component(text: str, start: int) -> Optional[str]:
    """The path component beginning at ``start``, or None if there is none.

    Ends at the next "/" when there is one before any quote; otherwise at the
    first quote or whitespace. That keeps "My Games" in
    ``/run/media/deck/My Games/roms`` whole, while ``"/run/media/deck/SC256"``
    and ``/run/media/deck/SC256 -f`` both stop at the label.
    """
    end = start
    while end < len(text) and text[end] != "/" and text[end] not in _QUOTES:
        end += 1
    if end < len(text) and text[end] == "/":
        comp = text[start:end]
    else:
        # No separator follows — the path ends here. Cut at whitespace so
        # trailing arguments are not swallowed into the name.
        comp = text[start:end].split()[0] if text[start:end].split() else ""
    return comp or None


def volumes_in(text: str, is_user=_is_user) -> Set[str]:
    """Every removable volume root named anywhere in ``text``.

    ``/run/media/deck/SC256/...`` → ``/run/media/deck/SC256``. The user
    directory is recognised by being a real account rather than by name, so a
    card labelled ``deck`` mounted at ``/run/media/deck`` (no user level, as
    some setups do) is not mistaken for one.
    """
    found: Set[str] = set()
    if not text:
        return found

    for root in MEDIA_ROOTS + (MNT_ROOT,):
        idx = text.find(root)
        while idx != -1:
            # Only at the start of a path: the start of the string, after a
            # quote, after whitespace, or after "=" (VAR=/run/media/...).
            if idx == 0 or text[idx - 1] in _QUOTES + " \t=":
                first = _component(text, idx + len(root))
                if first:
                    volume = root + first
                    if root != MNT_ROOT and is_user(first):
                        # /run/media/<user>/ — the label is one level down.
                        # A bare /run/media/deck with nothing after it names
                        # no volume at all.
                        after = idx + len(volume)
                        second = _component(text, after + 1) if text.startswith("/", after) else None
                        volume = f"{volume}/{second}" if second else None
                    if volume:
                        found.add(volume)
            idx = text.find(root, idx + 1)
    return found


def shortcut_volumes(exe: str, start_dir: str, launch_options: str, is_user=_is_user) -> List[str]:
    """The volumes a shortcut needs, sorted. Empty for one that needs none."""
    vols: Set[str] = set()
    for text in (exe, start_dir, launch_options):
        vols |= volumes_in(text or "", is_user=is_user)
    return sorted(vols)


def is_present(volume: str) -> bool:
    """Whether a volume is attached.

    A mount point, or a non-empty directory. The second clause covers /mnt/foo
    being an ordinary folder on the root filesystem, which is not a mount and
    never goes anywhere — treating it as absent would hide its games forever.
    An empty directory is the one left behind by a mount that went away
    without its mount point being cleaned up; that is absent.
    """
    try:
        if os.path.ismount(volume):
            return True
        return os.path.isdir(volume) and any(os.scandir(volume))
    except OSError:
        return False


def display_label(blkid_export: str) -> Optional[str]:
    """The name a person knows a volume by, from ``blkid -o export`` output.

    ``LABEL`` first — the name Linux mounts under. Then ``LABEL_FATBOOT``: a
    FAT stick named on a Mac carries its label only in the boot sector, which
    Linux reports separately and does not mount under, so it mounts as its
    serial number (3C25-7B32) while the user knows it as SILVER. The mount path
    is left alone — it is desktop mode's, and stable — and only what is shown
    uses this.
    """
    fields = {}
    for line in (blkid_export or "").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            fields[key.strip()] = value.strip()
    for key in ("LABEL", "LABEL_FATBOOT"):
        value = fields.get(key, "")
        if value and value.upper() != "NO NAME":
            return value
    return None


def mounted_devices(mounts_file: str = "/proc/self/mounts") -> Dict[str, str]:
    """Removable volumes mounted right now, mapped to the device behind each.

    Read from the mount table rather than by listing /run/media, so a stale
    mount point directory does not read as an inserted card. The device is
    what tells a volume's drive type — an SD card from a USB stick — which is
    what decides whether it is in scope at all.
    """
    found: Dict[str, str] = {}
    try:
        with open(mounts_file, "r") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 2:
                    continue
                # /proc/mounts escapes spaces in paths as \040.
                target = parts[1].replace("\\040", " ")
                if target.startswith(MEDIA_ROOTS) or target.startswith(MNT_ROOT):
                    found[target] = parts[0]
    except OSError:
        pass
    return found


def mounted_volumes(mounts_file: str = "/proc/self/mounts") -> List[str]:
    """Removable volumes mounted right now, sorted."""
    return sorted(mounted_devices(mounts_file))


def availability(
    shortcuts: Iterable[Dict], present=is_present, is_user=_is_user, in_scope=lambda v: True
) -> Dict[str, Dict]:
    """For each shortcut that needs a removable volume, whether all of them are here.

    Shortcuts needing no removable volume are left out: they are not this
    feature's business, and leaving them out keeps the reply small on a
    library of a thousand store shortcuts. Keyed by app id as a string, since
    that is what survives JSON.

    ``in_scope`` says whether the plugin acts on a volume at all — whether its
    drive type is switched on. A shortcut is in scope only when every volume
    it needs is: anything partly outside scope is left exactly as SteamOS has
    it.
    """
    result: Dict[str, Dict] = {}
    cache: Dict[str, bool] = {}
    for sc in shortcuts:
        vols = shortcut_volumes(
            sc.get("exe", ""), sc.get("dir", ""), sc.get("opts", ""), is_user=is_user
        )
        if not vols:
            continue
        for v in vols:
            if v not in cache:
                cache[v] = present(v)
        result[str(sc["appid"])] = {
            "volumes": vols,
            "available": all(cache[v] for v in vols),
            "in_scope": all(in_scope(v) for v in vols),
        }
    return result

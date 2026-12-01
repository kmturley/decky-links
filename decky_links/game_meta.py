"""What a medium says about its games beyond the file: name, artwork, start program.

A ROM's file name is a poor shortcut name ("bn10b"), and a shortcut with no
artwork is a blank tile. Both are usually already on the medium, in the forms
people's existing tools leave there:

- **EmulationStation's ``gamelist.xml``** in the system folder — ES-DE,
  RetroBat, Batocera and Skraper all write it — with each game's ``<name>``
  and ``<image>``/``<thumbnail>``.
- **An image beside the ROM** with the same stem — ``Keen1.png`` next to
  ``Keen1.zip`` — or in an ``images/`` or ``covers/`` folder beside it.

And for DOS, which program in the zip is the game, so DOSBox Pure can start it
rather than show its menu (see :mod:`decky_links.dosbox_pure`).

Everything here only reads the medium, is bounded, and keeps every path it
returns inside the medium.
"""

import os
import re
import zipfile
import html
from typing import Dict, List, Optional

from decky_links.manifest import DOS_PROGRAMS, title_from_filename, valid_start

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg")
IMAGE_FOLDERS = ("", "images", "covers", os.path.join("media", "covers"), os.path.join("media", "images"))
MAX_GAMELIST_BYTES = 4 * 1024 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_ZIP_ENTRIES = 5000

# Programs a DOS game ships besides itself: installers, sound setup, DOS
# extenders, archivers. Never the game.
_NOT_THE_GAME = re.compile(
    r"^(setup|install|instal|insthelp|config|setsound|sndsetup|sound|setblast|uninst|"
    r"uninstal|patch|readme|help|catalog|order|register|vesa|univbe|dos4gw|dos32a|"
    r"cwsdpmi|pmode|pkunzip|pkzip|unzip|lha|arj|deice|loadfix|mouse|ctmouse|"
    r"vendinfo|vendor|info|dosbox|go32|exe2bin|debug|edit)",
    re.IGNORECASE,
)
# What the start program is written as: a DOS path inside the zip.



def _inside(mountpoint: str, path: str) -> bool:
    real_root = os.path.realpath(mountpoint)
    real = os.path.realpath(path)
    return real == real_root or real.startswith(real_root + os.sep)


def _relative(mountpoint: str, path: str) -> str:
    return os.path.relpath(os.path.realpath(path), os.path.realpath(mountpoint)).replace(os.sep, "/")


def _usable_image(mountpoint: str, path: str) -> bool:
    if not path.lower().endswith(IMAGE_EXTENSIONS) or not _inside(mountpoint, path):
        return False
    try:
        size = os.path.getsize(path)
    except OSError:
        return False
    return 0 < size <= MAX_IMAGE_BYTES


def read_gamelist(folder: str) -> Dict[str, Dict[str, str]]:
    """``gamelist.xml`` in ``folder``, as {rom file name: {name, image}}.

    Paths in it are relative to the folder ("./Keen1.zip"); images may point
    anywhere, and are checked by the caller. A missing, oversized or malformed
    file is simply no information.
    """
    path = os.path.join(folder, "gamelist.xml")
    try:
        if os.path.getsize(path) > MAX_GAMELIST_BYTES:
            return {}
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return {}
    # Read by pattern, not an XML parser: Decky's bundled Python has no
    # xml.etree, and these files are flat — <game> blocks of plain tags.
    # Entities are only ever unescaped, never expanded or fetched.
    out: Dict[str, Dict[str, str]] = {}
    for block in _GAME.findall(text):
        rom = _tag(block, "path")
        if not rom:
            continue
        entry = {"name": _tag(block, "name")}
        for tag in ("image", "thumbnail", "marquee"):
            value = _tag(block, tag)
            if value:
                entry["image"] = value
                break
        out[os.path.normpath(rom).replace(os.sep, "/").lstrip("./") or rom] = entry
        out.setdefault(os.path.basename(rom), entry)
    return out


_GAME = re.compile(r"<game\b[^>]*>(.*?)</game>", re.DOTALL)


def _tag(block: str, name: str) -> str:
    match = re.search(rf"<{name}>(.*?)</{name}>", block, re.DOTALL)
    return html.unescape(match.group(1)).strip() if match else ""


def find_image(mountpoint: str, rom_path: str, hint: str = "") -> str:
    """Artwork for the ROM at ``rom_path``, relative to the medium, or "".

    ``hint`` is a path from gamelist.xml, relative to the ROM's folder.
    """
    folder = os.path.dirname(rom_path)
    if hint:
        candidate = os.path.normpath(os.path.join(folder, hint))
        if _usable_image(mountpoint, candidate):
            return _relative(mountpoint, candidate)
    stem = os.path.splitext(os.path.basename(rom_path))[0]
    for sub in IMAGE_FOLDERS:
        for ext in IMAGE_EXTENSIONS:
            for name in (stem + ext, stem + ext.upper()):
                candidate = os.path.join(folder, sub, name)
                if _usable_image(mountpoint, candidate):
                    return _relative(mountpoint, candidate)
    return ""


# Image files a game zip may carry, and the smallest that makes a cover: a
# title screen (320×200) does, a 32×32 icon does not.
ZIP_IMAGES = (".png", ".jpg", ".jpeg", ".gif", ".bmp")
ICON_IMAGES = (".ico",)
MIN_COVER = (160, 100)
MAX_TEXT_BYTES = 64 * 1024
# A DOS program that is really an archive: a RAR or ZIP self-extractor.
_ARCHIVE_SIGNATURES = (b"Rar!\x1a\x07", b"PK\x03\x04")
_DGA_SCRIPT = "DOS Games Archive DOSBox launch script"


def _image_size(head: bytes):
    """(width, height) from an image file's header, or None."""
    if head[:8] == b"\x89PNG\r\n\x1a\n" and len(head) >= 24:
        return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
    if head[:6] in (b"GIF87a", b"GIF89a") and len(head) >= 10:
        return int.from_bytes(head[6:8], "little"), int.from_bytes(head[8:10], "little")
    if head[:2] == b"BM" and len(head) >= 26:
        return int.from_bytes(head[18:22], "little"), abs(int.from_bytes(head[22:26], "little", signed=True))
    if head[:2] == b"\xff\xd8":
        at = 2
        while at + 9 < len(head):
            if head[at] != 0xFF:
                return None
            marker = head[at + 1]
            length = int.from_bytes(head[at + 2:at + 4], "big")
            if marker in (0xC0, 0xC1, 0xC2):
                return int.from_bytes(head[at + 7:at + 9], "big"), int.from_bytes(head[at + 5:at + 7], "big")
            at += 2 + length
    return None


def _text(z: zipfile.ZipFile, info: zipfile.ZipInfo) -> str:
    if info.file_size > MAX_TEXT_BYTES:
        return ""
    try:
        return z.read(info).decode("cp437", errors="replace")
    except Exception:
        return ""


def _clean_name(value: str) -> str:
    value = " ".join(value.replace("\x00", " ").split())
    return value.strip(" -:*=")[:128]


def _title_from_info_card(text: str) -> str:
    """DOS Games Archive's Game Info Card: "Game title : 'Ghini Run"."""
    match = re.search(r"^Game title\s*:\s*(.+)$", text, re.MULTILINE)
    return _clean_name(match.group(1)) if match else ""


def _title_from_diz(text: str) -> str:
    """FILE_ID.DIZ: the first line with words on it, minus a version."""
    for line in text.splitlines():
        line = re.sub(r"[^\x20-\x7e]", " ", line)
        line = re.sub(r"\s+v?\d+(\.\d+)+\w*\b.*$", "", line, flags=re.IGNORECASE)
        name = _clean_name(line)
        if re.search(r"[A-Za-z]{3}", name):
            return name
    return ""


def _title_from_html(text: str) -> str:
    match = re.search(r"<title>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
    if not match:
        return ""
    name = html.unescape(match.group(1))
    name = re.sub(r"\b(informations?|info|read ?me|help|manual|documentation)\b.*$", "", name, flags=re.IGNORECASE)
    return _clean_name(name)


def _title_from_pif(data: bytes) -> str:
    """A Windows .pif shortcut: its window title, 30 bytes at offset 2."""
    if len(data) < 32:
        return ""
    return _clean_name(data[2:32].decode("cp437", errors="replace"))


def inspect_zip(zip_path: str) -> Dict[str, str]:
    """What a DOS game zip says about itself: title, start, image, icon.

    Title, in order of how deliberately it names the game: a DOS Games Archive
    info card, FILE_ID.DIZ (the BBS-era standard), a DOS Games Archive launch
    script, an HTML readme's title, a Windows .pif. Image: the largest picture
    in the zip big enough to be a cover — often the title screen. Icon: a .ico.
    Each value is "" when the zip does not say.
    """
    out = {"title": "", "start": "", "image": "", "icon": ""}
    try:
        z = zipfile.ZipFile(zip_path)
    except (OSError, zipfile.BadZipFile, ValueError):
        return out
    with z:
        infos = [i for i in z.infolist()[:MAX_ZIP_ENTRIES] if not i.is_dir()]
        titles = {}
        launch_scripts = []
        best_area = 0
        for info in infos:
            name = info.filename
            base = os.path.basename(name).lower()
            if base.endswith("info-card.txt"):
                titles.setdefault("card", _title_from_info_card(_text(z, info)))
            elif base == "file_id.diz":
                titles.setdefault("diz", _title_from_diz(_text(z, info)))
            elif base.endswith((".htm", ".html")):
                if "eng" in base or "en" == base.split(".")[0][-2:] or "html" not in titles:
                    found = _title_from_html(_text(z, info))
                    if found:
                        titles["html"] = found
            elif base.endswith(".pif"):
                titles.setdefault("pif", _title_from_pif(z.read(info) if info.file_size < 4096 else b""))
            elif base.endswith(".bat"):
                text = _text(z, info)
                if _DGA_SCRIPT in text:
                    launch_scripts.append((name, text))
            elif base.endswith(ZIP_IMAGES) and 0 < info.file_size <= MAX_IMAGE_BYTES:
                try:
                    with z.open(info) as f:
                        size = _image_size(f.read(65536))
                except Exception:
                    size = None
                if size and size[0] >= MIN_COVER[0] and size[1] >= MIN_COVER[1] and size[0] * size[1] > best_area:
                    best_area = size[0] * size[1]
                    out["image"] = name
            elif base.endswith(ICON_IMAGES) and 0 < info.file_size <= 256 * 1024 and not out["icon"]:
                out["icon"] = name

        # The DOS Games Archive names its standard launch script, and its game.
        standard = [n for n, t in launch_scripts if re.search(r"Configuration:\s*standard", t)]
        script_title = ""
        for _, text in launch_scripts:
            match = re.search(r"^REM Game:\s*(.+?)\s*$", text, re.MULTILINE)
            if match:
                script_title = _clean_name(re.sub(r"\s+v?\d+(\.\d+)+\w*$", "", match.group(1)))
                break
        for key in ("card", "diz"):
            if titles.get(key):
                out["title"] = titles[key]
                break
        else:
            out["title"] = script_title or titles.get("html") or titles.get("pif") or ""

        choice = standard[0] if len(standard) == 1 else _pick_program(z, infos, zip_path)
        if choice:
            dos = "C:\\" + choice.replace("/", "\\").upper()
            out["start"] = dos if valid_start(dos) else ""
    return out


def _is_archive(z: zipfile.ZipFile, info: zipfile.ZipInfo) -> bool:
    """A self-extracting archive: an .exe that holds the game, not runs it."""
    if not info.filename.lower().endswith(".exe") or info.file_size > 16 * 1024 * 1024:
        return False
    try:
        with z.open(info) as f:
            data = f.read()
    except Exception:
        return False
    return any(sig in data[64:] for sig in _ARCHIVE_SIGNATURES)


def _pick_program(z: zipfile.ZipFile, infos, zip_path: str) -> str:
    programs = [i for i in infos if i.filename.lower().endswith(DOS_PROGRAMS)]
    games = [i for i in programs if not _NOT_THE_GAME.match(os.path.basename(i.filename))]
    games = [i for i in games if not _is_archive(z, i)]
    if not games:
        return ""
    if len(games) == 1:
        return games[0].filename
    stem = _key(os.path.splitext(os.path.basename(zip_path))[0])
    ranked = []
    for info in games:
        name = info.filename
        prog = _key(os.path.splitext(os.path.basename(name))[0])
        if not prog:
            continue
        if prog == stem:
            score = 3
        elif stem.startswith(prog) or prog.startswith(stem):
            score = 2
        else:
            continue
        ranked.append((score, -name.count("/"), name))
    ranked.sort(reverse=True)
    # Only a clear winner: two equally good guesses are a choice for the user.
    if ranked and (len(ranked) == 1 or ranked[0][:2] != ranked[1][:2]):
        return ranked[0][2]
    return ""


def dos_start(zip_path: str) -> str:
    """The program in a DOS game zip that is the game, as a DOS path, or "".

    "" when it cannot be told — DOSBox Pure then shows its own menu, which is
    the right answer when there is a real choice to make.
    """
    return inspect_zip(zip_path)["start"]


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def enrich(mountpoint: str, games: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """``games`` with a better name, artwork and DOS start program where the
    medium has them. A name or image the manifest gave is kept; a name that is
    only the file name is not, since that is what the plugin itself wrote.

    Image paths inside a zip are written "roms/dos/bn10b.zip#BATT.GIF".
    """
    lists: Dict[str, Dict[str, Dict[str, str]]] = {}
    out = []
    for game in games:
        game = dict(game)
        rom = os.path.join(mountpoint, game["path"])
        folder = os.path.dirname(rom)
        if folder not in lists:
            lists[folder] = read_gamelist(folder) if _inside(mountpoint, folder) else {}
        listed = lists[folder].get(os.path.basename(rom), {})
        unnamed = game.get("title", "") in ("", title_from_filename(game["path"]))
        if listed.get("name") and unnamed:
            game["title"] = listed["name"][:128]
            unnamed = False
        if not game.get("image"):
            image = find_image(mountpoint, rom, listed.get("image", ""))
            if image:
                game["image"] = image
        if game["system"] == "dos" and rom.lower().endswith((".zip", ".dosz")) and _inside(mountpoint, rom):
            inside = inspect_zip(rom)
            if unnamed and inside["title"]:
                game["title"] = inside["title"]
            if not game.get("image") and inside["image"]:
                game["image"] = f"{game['path']}#{inside['image']}"
            if not game.get("icon") and inside["icon"]:
                game["icon"] = f"{game['path']}#{inside['icon']}"
            if not game.get("start") and inside["start"]:
                game["start"] = inside["start"]
        out.append(game)
    return out

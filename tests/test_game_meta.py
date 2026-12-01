"""Names, artwork and DOS start programs for games added from media (issue #10),
and the stale mounts that moved a stick from SILVER to SILVER2.

The AUTOBOOT.DBP format is the one DOSBox Pure itself wrote on a Deck
(2026-11-30): saves/bn10b.pure.zip held "C:\\BN.EXE\\r\\n-1".
"""

import os
import zipfile

import pytest

from decky_links import dosbox_pure
from decky_links import game_meta as gm
from decky_links import manifest as mf


def _zip(path, names):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for name in names:
            z.writestr(name, b"x")
    return str(path)


# ── DOS start program ────────────────────────────────────────────────────────

class TestDosStart:
    @pytest.mark.parametrize("names,expected", [
        (["BN.EXE", "BN.DAT"], "C:\\BN.EXE"),                          # the only program
        (["KEEN1.EXE", "SETUP.EXE", "INSTALL.BAT"], "C:\\KEEN1.EXE"),  # installers are never the game
        (["KEEN/KEEN1.EXE", "KEEN/README.EXE"], "C:\\KEEN\\KEEN1.EXE"),
        (["keen1.exe"], "C:\\KEEN1.EXE"),                              # DOS is upper case
    ])
    def test_picks_the_game(self, tmp_path, names, expected):
        assert gm.dos_start(_zip(tmp_path / "Keen1.zip", names)) == expected

    def test_name_matching_the_zip_wins(self, tmp_path):
        assert gm.dos_start(_zip(tmp_path / "bn10b.zip", ["BN.EXE", "EDITOR.EXE"])) == "C:\\BN.EXE"

    def test_no_clear_winner_leaves_the_menu(self, tmp_path):
        # Two programs, neither named like the game: the user's choice, in DOSBox Pure's menu.
        assert gm.dos_start(_zip(tmp_path / "game.zip", ["ONE.EXE", "TWO.EXE"])) == ""

    def test_long_names_are_not_guessed(self, tmp_path):
        # DOSBox Pure shows these under mangled 8.3 names a written path would not match.
        assert gm.dos_start(_zip(tmp_path / "k.zip", ["Commander Keen/KEEN1.EXE"])) == ""

    def test_not_a_zip(self, tmp_path):
        bad = tmp_path / "bad.zip"
        bad.write_bytes(b"not a zip")
        assert gm.dos_start(str(bad)) == ""

    @pytest.mark.parametrize("value,ok", [
        ("C:\\BN.EXE", True), ("C:\\KEEN\\KEEN1.EXE", True), ("c:\\go.bat", True),
        ("D:\\BN.EXE", False), ("C:\\README.TXT", False), ("C:\\..\\X.EXE", False),
        ("C:\\A B.EXE", False), (None, False), ("C:\\" + "A\\" * 70 + "B.EXE", False),
    ])
    def test_valid_start(self, value, ok):
        assert mf.valid_start(value) is ok


# ── Names and artwork ────────────────────────────────────────────────────────

GAMELIST = """<?xml version="1.0"?>
<gameList>
  <game>
    <path>./bn10b.zip</path>
    <name>Bio Menace &amp; Co</name>
    <image>./media/bn10b-box.png</image>
  </game>
  <game>
    <path>./escape.zip</path>
    <name>Escape</name>
    <image>../../../../etc/passwd.png</image>
  </game>
</gameList>
"""


class TestEnrich:
    def _medium(self, tmp_path):
        dos = tmp_path / "roms" / "dos"
        dos.mkdir(parents=True)
        (dos / "gamelist.xml").write_text(GAMELIST)
        (dos / "media").mkdir()
        (dos / "media" / "bn10b-box.png").write_bytes(b"png")
        _zip(dos / "bn10b.zip", ["BN.EXE"])
        _zip(dos / "escape.zip", ["ONE.EXE", "TWO.EXE"])
        _zip(dos / "Keen1.zip", ["KEEN1.EXE"])
        (dos / "Keen1.jpg").write_bytes(b"jpg")
        return str(tmp_path)

    def test_gamelist_name_image_and_start(self, tmp_path):
        root = self._medium(tmp_path)
        [game] = gm.enrich(root, [{"title": "bn10b", "system": "dos", "path": "roms/dos/bn10b.zip"}])
        assert game == {
            "title": "Bio Menace & Co", "system": "dos", "path": "roms/dos/bn10b.zip",
            "image": "roms/dos/media/bn10b-box.png", "start": "C:\\BN.EXE",
        }

    def test_image_beside_the_rom(self, tmp_path):
        root = self._medium(tmp_path)
        [game] = gm.enrich(root, [{"title": "Keen1", "system": "dos", "path": "roms/dos/Keen1.zip"}])
        assert game["image"] == "roms/dos/Keen1.jpg" and game["title"] == "Keen1"

    def test_image_outside_the_medium_refused(self, tmp_path):
        root = self._medium(tmp_path)
        [game] = gm.enrich(root, [{"title": "escape", "system": "dos", "path": "roms/dos/escape.zip"}])
        assert "image" not in game and "start" not in game
        assert game["title"] == "Escape"

    def test_a_name_the_manifest_gave_is_kept(self, tmp_path):
        root = self._medium(tmp_path)
        [game] = gm.enrich(root, [{"title": "My Bio Menace", "system": "dos", "path": "roms/dos/bn10b.zip"}])
        assert game["title"] == "My Bio Menace"

    def test_malformed_gamelist_is_no_information(self, tmp_path):
        root = self._medium(tmp_path)
        (tmp_path / "roms" / "dos" / "gamelist.xml").write_text("<gameList><game>")
        [game] = gm.enrich(root, [{"title": "bn10b", "system": "dos", "path": "roms/dos/bn10b.zip"}])
        assert game["title"] == "bn10b" and game["start"] == "C:\\BN.EXE"

    def test_manifest_round_trips_image_and_start(self):
        game = {"title": "Bio Menace", "system": "dos", "path": "roms/dos/bn10b.zip",
                "image": "roms/dos/media/bn10b-box.png", "start": "C:\\BN.EXE"}
        assert mf.parse(mf.compose(games=[game]))["games"] == [game]

    def test_manifest_drops_bad_image_and_start(self):
        [game] = mf.parse({"version": 2, "games": [{
            "system": "dos", "path": "roms/dos/a.zip", "image": "../x.png", "start": "C:\\X.TXT",
        }]})["games"]
        assert "image" not in game and "start" not in game


# ── DOSBox Pure auto-start ───────────────────────────────────────────────────

class TestAutoboot:
    ROM = "/run/media/deck/SILVER/roms/dos/bn10b.zip"

    def _home(self, tmp_path, cfg=""):
        config = tmp_path / ".var/app/org.libretro.RetroArch/config/retroarch"
        config.mkdir(parents=True)
        (config / "retroarch.cfg").write_text(cfg)
        return str(tmp_path), config

    def test_written_as_dosbox_pure_writes_it(self, tmp_path):
        home, config = self._home(tmp_path)
        assert dosbox_pure.set_autoboot(self.ROM, "C:\\BN.EXE", home)
        with zipfile.ZipFile(config / "saves" / "bn10b.pure.zip") as z:
            assert z.read("AUTOBOOT.DBP") == b"C:\\BN.EXE\r\n-1"

    def test_users_choice_never_overwritten(self, tmp_path):
        home, config = self._home(tmp_path)
        _zip(config / "saves" / "bn10b.pure.zip", ["AUTOBOOT.DBP"])
        assert not dosbox_pure.set_autoboot(self.ROM, "C:\\BN.EXE", home)

    def test_existing_saves_kept(self, tmp_path):
        home, config = self._home(tmp_path)
        _zip(config / "saves" / "bn10b.pure.zip", ["SAVES/GAME1.SAV"])
        assert dosbox_pure.set_autoboot(self.ROM, "C:\\BN.EXE", home)
        with zipfile.ZipFile(config / "saves" / "bn10b.pure.zip") as z:
            assert set(z.namelist()) == {"SAVES/GAME1.SAV", "AUTOBOOT.DBP"}

    @pytest.mark.parametrize("cfg,expected", [
        ('savefile_directory = "default"', "{config}/saves/bn10b.pure.zip"),
        ('savefile_directory = "~/saves"', "{home}/saves/bn10b.pure.zip"),
        ('savefile_directory = ":/s"\nsort_savefiles_enable = "true"', "{config}/s/DOSBox-pure/bn10b.pure.zip"),
        ('sort_savefiles_by_content_enable = "true"', "{config}/saves/dos/bn10b.pure.zip"),
        ('savefiles_in_content_dir = "true"', "/run/media/deck/SILVER/roms/dos/bn10b.pure.zip"),
    ])
    def test_save_path_follows_retroarch(self, tmp_path, cfg, expected):
        home, config = self._home(tmp_path, cfg)
        assert dosbox_pure.save_path(self.ROM, home) == expected.format(config=config, home=home)

    def test_no_retroarch_no_write(self, tmp_path):
        assert not dosbox_pure.set_autoboot(self.ROM, "C:\\BN.EXE", str(tmp_path))


class TestPluginArt:
    SILVER = "/run/media/deck/SILVER"

    async def test_only_named_images_are_served(self, plugin, tmp_path):
        image = tmp_path / "a.png"
        image.write_bytes(b"\x89PNG")
        assert await plugin.get_game_art(str(image)) is None
        plugin._art_paths.add(str(image))
        art = await plugin.get_game_art(str(image))
        assert art == {"data": "iVBORw==", "mime": "image/png"}

    async def test_add_carries_art_and_sets_autoboot(self, plugin, mock_decky, monkeypatch):
        from decky_links import launchers as L
        calls = []
        monkeypatch.setattr(dosbox_pure, "set_autoboot", lambda *a: calls.append(a) or True)
        monkeypatch.setattr(plugin, "_launcher_dir", lambda: "/l")
        monkeypatch.setattr(L.os.path, "isfile", lambda p: True)
        game = {"title": "Bio Menace", "system": "dos", "path": "roms/dos/bn10b.zip",
                "image": "roms/dos/bn.png", "start": "C:\\BN.EXE"}
        shortcuts = plugin._shortcuts_for(self.SILVER, [game])
        await plugin._request_shortcuts("storage:usb", shortcuts)
        [event] = [c.args[1] for c in mock_decky.emit.call_args_list if c.args[0] == "add_shortcuts"]
        assert event["games"][0]["image"] == f"{self.SILVER}/roms/dos/bn.png"
        assert event["games"][0]["system"] == "dos"
        assert f"{self.SILVER}/roms/dos/bn.png" in plugin._art_paths
        assert calls and calls[0][:2] == (f"{self.SILVER}/roms/dos/bn10b.zip", "C:\\BN.EXE")


class TestStaleMounts:
    async def test_dead_mounts_released(self, tmp_path, monkeypatch):
        from sources import storage_source as ss
        mounts = tmp_path / "mounts"
        mounts.write_text(
            "/dev/gone1 /run/media/deck/SILVER vfat rw 0 0\n"
            "/dev/null /run/media/deck/LIVE vfat rw 0 0\n"
            "/dev/gone2 /mnt/other vfat rw 0 0\n"
        )
        monkeypatch.setattr(ss, "MOUNTS_FILE", str(mounts))
        monkeypatch.setattr(ss, "_MOUNT_USER", "deck")
        source = ss.StorageSource.__new__(ss.StorageSource)
        source._logger = None
        assert source._stale_user_mounts() == ["/run/media/deck/SILVER"]
        ran = []

        async def run(argv, timeout=0):
            ran.append(argv)
        source._run = run
        await source._sweep_stale_user_mounts()
        assert ran == [["umount", "-l", "/run/media/deck/SILVER"]]


# ── What a DOS zip says about itself ─────────────────────────────────────────
# Shapes from two real zips (2026-11-30): bn10b.zip (Battle Ship: an HTML
# readme, a .pif, a GIF title screen, an icon) and ghinirun.zip (a DOS Games
# Archive package: info card, launch scripts, a RAR self-extractor).

def _gif(w, h):
    return b"GIF89a" + w.to_bytes(2, "little") + h.to_bytes(2, "little") + b"\x00" * 20


def _png(w, h):
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + w.to_bytes(4, "big") + h.to_bytes(4, "big") + b"\x00" * 8


def _zip_with(path, files):
    with zipfile.ZipFile(path, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return str(path)


DGA_SCRIPT = (
    "@echo off\r\nREM DOS Games Archive DOSBox launch script\r\nREM\r\n"
    "REM Game: 'Ghini Run 1.2\r\nREM Configuration: {config}\r\n"
)


class TestInspectZip:
    def test_dos_games_archive_package(self, tmp_path):
        z = _zip_with(tmp_path / "ghinirun.zip", {
            "GHINI-Info-Card.txt": "Game title              : 'Ghini Run\r\nDeveloper : Piptol\r\n",
            "GHINI.BAT": DGA_SCRIPT.format(config="standard"),
            "GHINIWEB.BAT": DGA_SCRIPT.format(config="online/browser"),
            "ghinirun.exe": b"MZ" + b"\x00" * 100 + b"Rar!\x1a\x07\x00" + b"\x00" * 50,
            "unrar.exe": b"MZ",
        })
        info = gm.inspect_zip(z)
        assert info["title"] == "'Ghini Run"
        assert info["start"] == "C:\\GHINI.BAT"

    def test_self_extractor_is_never_the_game(self, tmp_path):
        z = _zip_with(tmp_path / "ghinirun.zip", {
            "ghinirun.exe": b"MZ" + b"\x00" * 100 + b"Rar!\x1a\x07\x00",
            "GHINI.BAT": "GHINI.EXE",
        })
        assert gm.inspect_zip(z)["start"] == "C:\\GHINI.BAT"

    def test_battle_ship(self, tmp_path):
        pif = b"\x00x" + b"Battaglia Navale".ljust(30) + b"\x00" * 100
        z = _zip_with(tmp_path / "bn10b.zip", {
            "BN.EXE": b"MZ", "VGIF.EXE": b"MZ", "PLAY.EXE": b"MZ",
            "BN.PIF": pif,
            "infoita.htm": "<title>Informazioni</title>",
            "infoeng.htm": "<html><title>Battle Ship Informations</title></html>",
            "BATT.GIF": _gif(320, 200),
            "SMALL.GIF": _gif(32, 32),
            "Bn.ico": b"\x00\x00\x01\x00",
        })
        info = gm.inspect_zip(z)
        assert info == {"title": "Battle Ship", "start": "C:\\BN.EXE", "image": "BATT.GIF", "icon": "Bn.ico"}

    def test_pif_title_when_nothing_better(self, tmp_path):
        z = _zip_with(tmp_path / "bn10b.zip", {"BN.EXE": b"MZ", "BN.PIF": b"\x00x" + b"Battaglia Navale".ljust(30)})
        assert gm.inspect_zip(z)["title"] == "Battaglia Navale"

    def test_file_id_diz(self, tmp_path):
        z = _zip_with(tmp_path / "k.zip", {
            "FILE_ID.DIZ": "\r\n  Commander Keen v1.31 - Marooned on Mars\r\n  Shareware\r\n",
            "KEEN1.EXE": b"MZ",
        })
        assert gm.inspect_zip(z)["title"] == "Commander Keen"

    def test_largest_cover_wins(self, tmp_path):
        z = _zip_with(tmp_path / "g.zip", {
            "TITLE.PNG": _png(640, 480), "SHOT.GIF": _gif(320, 200), "G.EXE": b"MZ",
        })
        assert gm.inspect_zip(z)["image"] == "TITLE.PNG"

    def test_enrich_uses_the_zip(self, tmp_path):
        dos = tmp_path / "roms" / "dos"
        dos.mkdir(parents=True)
        _zip_with(dos / "bn10b.zip", {
            "BN.EXE": b"MZ", "infoeng.htm": "<title>Battle Ship Informations</title>",
            "BATT.GIF": _gif(320, 200), "Bn.ico": b"\x00\x00\x01\x00",
        })
        [game] = gm.enrich(str(tmp_path), [{"title": "bn10b", "system": "dos", "path": "roms/dos/bn10b.zip"}])
        assert game == {
            "title": "Battle Ship", "system": "dos", "path": "roms/dos/bn10b.zip",
            "image": "roms/dos/bn10b.zip#BATT.GIF", "icon": "roms/dos/bn10b.zip#Bn.ico",
            "start": "C:\\BN.EXE",
        }
        assert mf.parse(mf.compose(games=[game]))["games"] == [game]

    async def test_art_served_from_inside_the_zip(self, plugin, tmp_path):
        z = _zip_with(tmp_path / "bn10b.zip", {"BATT.GIF": _gif(320, 200)})
        path = f"{z}#BATT.GIF"
        assert await plugin.get_game_art(path) is None      # not named by the plugin
        plugin._art_paths.add(path)
        art = await plugin.get_game_art(path)
        assert art["mime"] == "image/gif" and art["data"]
        plugin._art_paths.add(f"{z}#MISSING.GIF")
        assert await plugin.get_game_art(f"{z}#MISSING.GIF") is None

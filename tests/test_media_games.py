"""Adding games from media (issue #10): the manifest, the scan, the launchers,
and the decisions the plugin makes about them.

Shortcut strings are real ones, read off a Steam Deck whose EmuDeck install
lives on an SD card labelled SC256 (2026-11-29).
"""

import json
import os

import pytest

from decky_links import manifest as mf
from decky_links import rom_scan
from decky_links import launchers as L

SC256 = "/run/media/deck/SC256"
LAUNCHERS = f"{SC256}/Emulation/tools/launchers"

RETROARCH_N64 = {
    "appid": 3365950008,
    "exe": f'"{LAUNCHERS}/retroarch.sh" -L /mupen64plus_next_libretro.so '
           f'"{SC256}/Emulation/roms/n64/Blast Corps (USA).z64"',
    "dir": LAUNCHERS,
    "opts": "",
}
DOLPHIN_GC = {
    "appid": 3703532325,
    "exe": f'"{LAUNCHERS}/dolphin-emu.sh"',
    "dir": LAUNCHERS,
    "opts": f'vblank_mode=0 %command% -b -e "{SC256}/Emulation/roms/gc/1080 Avalanche (USA).rvz"',
}
UNQUOTED_N64 = {
    "appid": 1,
    "exe": f"{LAUNCHERS}/retroarch.sh -L /mupen64plus_next_libretro.so "
           f"{SC256}/Emulation/roms/n64/Banjo-Kazooie (USA).z64",
    "dir": LAUNCHERS,
    "opts": "",
}


# ── Manifest ─────────────────────────────────────────────────────────────────

class TestManifest:
    def test_v1_unchanged(self):
        parsed = mf.parse({"version": 1, "uri": "steam://run/1", "title": "X", "icon": ""})
        assert parsed["uri"] == "steam://run/1" and parsed["games"] == []

    def test_v2_games(self):
        parsed = mf.parse({"version": 2, "games": [
            {"title": "Blast Corps", "system": "n64", "path": "roms/n64/Blast Corps (USA).z64"},
        ]})
        assert parsed["games"] == [
            {"title": "Blast Corps", "system": "n64", "path": "roms/n64/Blast Corps (USA).z64"},
        ]

    @pytest.mark.parametrize("path", [
        "/etc/passwd", "../outside.z64", "roms/../../x.z64", 'roms/n64/a"b.z64',
        "roms\\n64\\x.z64", "", ".",
    ])
    def test_paths_must_stay_inside_the_medium(self, path):
        assert mf.parse({"version": 2, "games": [{"system": "n64", "path": path}]}) is None

    def test_unknown_system_refused(self):
        # A medium names an emulator family, never a command.
        assert mf.parse({"version": 2, "games": [{"system": "bash", "path": "x.sh"}]}) is None

    def test_bounded(self):
        games = [{"system": "nes", "path": f"roms/nes/{i}.nes"} for i in range(mf.MAX_GAMES + 50)]
        assert len(mf.parse({"version": 2, "games": games})["games"]) == mf.MAX_GAMES

    def test_compose_stays_v1_without_games(self):
        assert mf.compose("steam://run/1", "X")["version"] == 1

    def test_compose_keeps_link_alongside_games(self):
        doc = mf.compose("steam://run/1", "X", "", [{"title": "A", "system": "nes", "path": "roms/nes/a.nes"}])
        assert doc["version"] == 2 and doc["uri"] == "steam://run/1" and len(doc["games"]) == 1

    @pytest.mark.parametrize("name,title", [
        ("roms/n64/Blast Corps (USA).z64", "Blast Corps"),
        ("roms/snes/Donkey Kong Country (U) (V1.2) [!].smc", "Donkey Kong Country"),
        ("roms/dos/Lemmings_DOS_EN.zip", "Lemmings DOS EN"),
    ])
    def test_title_from_filename(self, name, title):
        assert mf.title_from_filename(name) == title


# ── Scan ─────────────────────────────────────────────────────────────────────

class TestScan:
    def _touch(self, root, rel):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")

    def test_finds_roms_in_both_layouts(self, tmp_path):
        self._touch(tmp_path, "roms/dos/Keen1.zip")
        self._touch(tmp_path, "Emulation/roms/n64/Blast Corps (USA).z64")
        found = rom_scan.scan(str(tmp_path))
        assert {(g["system"], g["path"]) for g in found} == {
            ("dos", "roms/dos/Keen1.zip"),
            ("n64", "Emulation/roms/n64/Blast Corps (USA).z64"),
        }

    def test_ignores_wrong_extensions_unknown_folders_and_subfolders(self, tmp_path):
        self._touch(tmp_path, "roms/n64/readme.txt")
        self._touch(tmp_path, "roms/unknown/game.bin")
        self._touch(tmp_path, "roms/n64/deeper/game.z64")
        self._touch(tmp_path, "Documents/game.z64")
        assert rom_scan.scan(str(tmp_path)) == []

    def test_bounded(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rom_scan, "MAX_FILES", 3)
        for i in range(10):
            self._touch(tmp_path, f"roms/nes/{i}.nes")
        assert len(rom_scan.scan(str(tmp_path))) == 3

    def test_missing_mount(self, tmp_path):
        assert rom_scan.scan(str(tmp_path / "gone")) == []


# ── Launchers ────────────────────────────────────────────────────────────────

class TestLaunchers:
    @pytest.mark.parametrize("sc", [RETROARCH_N64, DOLPHIN_GC, UNQUOTED_N64])
    def test_learned_template_round_trips(self, sc):
        system, template = L.template_from_shortcut(sc["exe"], sc["dir"], sc["opts"])
        field = "exe" if L.ROM in template["exe"] else "opts"
        start, end = L.find_rom(sc[field], system)
        filled = L.fill(template, sc[field][start:end])
        assert (filled["exe"], filled["opts"]) == (sc["exe"], sc["opts"])

    def test_run_media_not_cut_at_media(self):
        _system, template = L.template_from_shortcut(**{
            "exe": RETROARCH_N64["exe"], "start_dir": "", "opts": "",
        })
        assert '"\x00ROM\x00"' in template["exe"]

    def test_learn_picks_the_common_template(self):
        learned = L.learn([RETROARCH_N64, DOLPHIN_GC])
        assert set(learned) == {"n64", "gc"}
        new = L.fill(learned["n64"], "/run/media/deck/SILVER/roms/n64/Wave Race 64 (USA).z64")
        assert new["exe"].endswith('"/run/media/deck/SILVER/roms/n64/Wave Race 64 (USA).z64"')
        assert new["exe"].startswith(f'"{LAUNCHERS}/retroarch.sh"')

    def test_emudeck_fallback(self, tmp_path):
        launchers = tmp_path / "Emulation" / "tools" / "launchers"
        launchers.mkdir(parents=True)
        (launchers / "retroarch.sh").write_text("")
        found = L.emudeck_launchers([str(tmp_path)], "/nonexistent")
        assert found == str(launchers)
        template = L.resolve("dos", {}, found)
        filled = L.fill(template, "/run/media/deck/SILVER/roms/dos/Keen1.zip")
        assert filled["opts"] == '-L /dosbox_pure_libretro.so "/run/media/deck/SILVER/roms/dos/Keen1.zip"'

    def test_no_launcher_no_template(self):
        assert L.resolve("dos", {}, None) is None
        assert L.resolve("gc", {}, "/nonexistent") is None


# ── Storage source ───────────────────────────────────────────────────────────

class TestStorageManifest:
    def _src(self):
        from sources.storage_source import StorageSource
        return StorageSource({"drive_kinds": {k: True for k in ("usb", "flash")}})

    async def test_scanned_games_reported_on_a_medium_without_manifest(self, tmp_path, monkeypatch):
        (tmp_path / "roms" / "dos").mkdir(parents=True)
        (tmp_path / "roms" / "dos" / "Keen1.zip").write_bytes(b"x")
        src = self._src()
        src._drives["/dev/sda1"] = "usb"
        monkeypatch.setattr(src, "_find_mount_point", lambda d: str(tmp_path))
        event = await src._handle_device_added("/dev/sda1")
        assert event.uri == ""
        assert not event.payload.get("blank")
        assert event.payload["found_games"][0]["path"] == "roms/dos/Keen1.zip"

    async def test_manifest_games_reported_and_not_scanned(self, tmp_path, monkeypatch):
        (tmp_path / "decky-links.json").write_text(json.dumps({"version": 2, "games": [
            {"title": "Keen", "system": "dos", "path": "roms/dos/Keen1.zip"},
        ]}))
        src = self._src()
        src._drives["/dev/sda1"] = "usb"
        monkeypatch.setattr(src, "_find_mount_point", lambda d: str(tmp_path))
        monkeypatch.setattr("sources.storage_source.rom_scan.scan",
                            lambda m: pytest.fail("a manifest medium must not be scanned"))
        event = await src._handle_device_added("/dev/sda1")
        assert event.payload["games"][0]["title"] == "Keen"

    async def test_pairing_keeps_the_games_list(self, tmp_path, monkeypatch):
        path = tmp_path / "decky-links.json"
        path.write_text(json.dumps({"version": 2, "games": [
            {"title": "Keen", "system": "dos", "path": "roms/dos/Keen1.zip"},
        ]}))
        src = self._src()
        monkeypatch.setattr(src, "_find_mount_point", lambda d: str(tmp_path))
        monkeypatch.setattr(src, "_is_mounted_at", lambda d, m: True)
        ok, _ = await src.write_uri("/dev/sda1", "steam://run/1", "Portal")
        doc = json.loads(path.read_text())
        assert ok and doc["version"] == 2 and doc["uri"] == "steam://run/1" and len(doc["games"]) == 1

    async def test_erase_keeps_the_games_list(self, tmp_path, monkeypatch):
        path = tmp_path / "decky-links.json"
        path.write_text(json.dumps(mf.compose(
            "decky-links://key/abc", "", "", [{"title": "Keen", "system": "dos", "path": "roms/dos/Keen1.zip"}],
        )))
        src = self._src()
        monkeypatch.setattr(src, "_find_mount_point", lambda d: str(tmp_path))
        monkeypatch.setattr(src, "_is_mounted_at", lambda d, m: True)
        await src.erase("/dev/sda1")
        doc = json.loads(path.read_text())
        assert "uri" not in doc and len(doc["games"]) == 1

    async def test_write_games(self, tmp_path, monkeypatch):
        src = self._src()
        monkeypatch.setattr(src, "_find_mount_point", lambda d: str(tmp_path))
        monkeypatch.setattr(src, "_is_mounted_at", lambda d, m: True)
        ok, _ = await src.write_games("/dev/sda1", [{"title": "Keen", "system": "dos", "path": "roms/dos/Keen1.zip"}])
        assert ok
        assert mf.read(str(tmp_path / "decky-links.json"))["games"][0]["title"] == "Keen"


# ── Plugin decisions ─────────────────────────────────────────────────────────

class TestPluginDecisions:
    SILVER = "/run/media/deck/SILVER"
    KEEN = {"title": "Keen", "system": "dos", "path": "roms/dos/Keen1.zip"}

    def _load(self, *, games=None, found=None):
        from sources.base import MediaEvent, MediaEventKind, SourceType
        payload = {"mountpoint": self.SILVER, "drive_kind": "usb"}
        if games:
            payload["games"] = games
        if found:
            payload["found_games"] = found
        return MediaEvent(
            kind=MediaEventKind.LOAD, source_type=SourceType.STORAGE,
            source_id="storage:usb", media_id="/dev/sda1", uri="", payload=payload,
        )

    @staticmethod
    def _adds(mock_decky):
        return [c.args[1] for c in mock_decky.emit.call_args_list if c.args[0] == "add_shortcuts"]

    @pytest.fixture
    def emudeck(self, plugin, monkeypatch):
        monkeypatch.setattr(plugin, "_launcher_dir", lambda: LAUNCHERS)
        monkeypatch.setattr(L.os.path, "isfile", lambda p: True)

    async def test_declared_games_wait_for_the_library(self, plugin, mock_decky, emudeck):
        await plugin._handle_media_load(self._load(games=[self.KEEN]))
        assert self._adds(mock_decky) == []          # library not known yet
        await plugin.get_media_availability([RETROARCH_N64])
        adds = self._adds(mock_decky)
        assert len(adds) == 1 and adds[0]["games"][0]["title"] == "Keen"
        assert adds[0]["games"][0]["opts"].endswith(f'"{self.SILVER}/roms/dos/Keen1.zip"')

    async def test_declared_game_added_once(self, plugin, mock_decky, emudeck):
        await plugin._handle_media_load(self._load(games=[self.KEEN]))
        await plugin.get_media_availability([RETROARCH_N64])
        await plugin.get_media_availability([RETROARCH_N64])   # shortcut not visible yet
        assert len(self._adds(mock_decky)) == 1

    async def test_game_already_in_library_not_added(self, plugin, mock_decky, emudeck):
        existing = {**RETROARCH_N64, "exe": RETROARCH_N64["exe"].replace(
            f"{SC256}/Emulation/roms/n64/Blast Corps (USA).z64", f"{self.SILVER}/roms/dos/Keen1.zip")}
        await plugin._handle_media_load(self._load(games=[self.KEEN]))
        await plugin.get_media_availability([existing])
        assert self._adds(mock_decky) == []

    async def test_found_games_offered_not_added(self, plugin, mock_decky, emudeck):
        await plugin._handle_media_load(self._load(found=[self.KEEN]))
        await plugin.get_media_availability([RETROARCH_N64])
        assert self._adds(mock_decky) == []
        assert plugin._registry.get("storage:usb")["new_games"] == 1
        detected = [c.args[1] for c in mock_decky.emit.call_args_list if c.args[0] == "uri_detected"][-1]
        assert detected["library"] is True and detected["new_games"] == 1

    async def test_add_writes_manifest_then_adds(self, plugin, mock_decky, emudeck):
        from unittest.mock import AsyncMock, MagicMock
        storage = MagicMock()
        storage.source_id = "storage:udev"
        storage.owns = lambda s: s.startswith("storage:")
        storage.can_write.return_value = True
        storage.write_games = AsyncMock(return_value=(True, None))
        plugin.source_manager.register(storage)

        await plugin._handle_media_load(self._load(found=[self.KEEN]))
        await plugin.get_media_availability([RETROARCH_N64])
        assert await plugin.add_media_games("storage:usb") == 1
        storage.write_games.assert_awaited_once_with("/dev/sda1", [self.KEEN])
        assert len(self._adds(mock_decky)) == 1
        assert plugin._registry.get("storage:usb")["new_games"] is None

    async def test_system_without_launcher_not_offered(self, plugin, mock_decky, monkeypatch):
        monkeypatch.setattr(plugin, "_launcher_dir", lambda: None)
        await plugin._handle_media_load(self._load(found=[self.KEEN]))
        await plugin.get_media_availability([RETROARCH_N64])   # teaches n64 only
        assert not plugin._registry.get("storage:usb").get("new_games")

    async def test_add_refused_while_locked(self, plugin, mock_decky, emudeck, monkeypatch):
        """It writes to the medium, so a locked plugin refuses it — with a game
        that would otherwise be added, so the lock is what stopped it."""
        await plugin._handle_media_load(self._load(found=[self.KEEN]))
        await plugin.get_media_availability([RETROARCH_N64])
        assert plugin._registry.get("storage:usb")["new_games"] == 1

        monkeypatch.setattr(type(plugin), "locked", property(lambda self: True))
        assert await plugin.add_media_games("storage:usb") == 0
        assert self._adds(mock_decky) == []
        assert any("add_media_games refused" in str(c) for c in mock_decky.logger.warning.call_args_list)

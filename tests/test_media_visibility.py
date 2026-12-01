"""Hide-when-absent backend (issue #10): the setting, the plugin-owned list of
what it hid, and the RPCs the frontend drives them through."""

import json

import pytest

from decky_links import settings_schema
from decky_links.settings import SettingsManager


class TestSetting:
    def test_on_by_default(self, tmp_path):
        mgr = SettingsManager(str(tmp_path / "s.json"))
        assert mgr.settings["hide_absent_media_games"] is True

    def test_is_a_top_level_setting(self):
        assert settings_schema.validate("hide_absent_media_games", True) == (True, "")
        assert settings_schema.validate("hide_absent_media_games", 1)[0] is False

    def test_hidden_list_is_not_writable_through_set_setting(self):
        assert settings_schema.validate("media_visibility", {"hidden_by_plugin": []})[0] is False


class TestVolumeKinds:
    def test_round_trips_through_disk(self, tmp_path):
        path = tmp_path / "s.json"
        assert SettingsManager(str(path)).set_volume_kinds({"/run/media/deck/SC256": "flash"})
        assert SettingsManager(str(path)).get_volume_kinds() == {"/run/media/deck/SC256": "flash"}

    @pytest.mark.parametrize("bad", [
        {"/home/deck/x": "flash"}, {"/run/media/deck/A": "tape"}, ["x"], {"": "usb"},
    ])
    def test_refuses_invalid(self, tmp_path, bad):
        mgr = SettingsManager(str(tmp_path / "s.json"))
        assert mgr.set_volume_kinds(bad) is False
        assert mgr.get_volume_kinds() == {}


class TestHiddenByPlugin:
    def test_round_trips_through_disk(self, tmp_path):
        path = tmp_path / "s.json"
        mgr = SettingsManager(str(path))
        assert mgr.set_hidden_by_plugin([3365950008, 3005919017, 3365950008]) is True
        assert SettingsManager(str(path)).get_hidden_by_plugin() == [3005919017, 3365950008]

    @pytest.mark.parametrize("bad", [
        "3365950008", [True], [0], [-1], [2 ** 32], ["1"], None,
        list(range(1, settings_schema.MAX_HIDDEN_APPS + 2)),
    ])
    def test_refuses_invalid(self, tmp_path, bad):
        mgr = SettingsManager(str(tmp_path / "s.json"))
        assert mgr.set_hidden_by_plugin(bad) is False
        assert mgr.get_hidden_by_plugin() == []

    def test_invalid_list_on_disk_is_ignored(self, tmp_path):
        path = tmp_path / "s.json"
        path.write_text(json.dumps({"media_visibility": {"hidden_by_plugin": ["x"]}}))
        assert SettingsManager(str(path)).get_hidden_by_plugin() == []

    def test_older_file_without_block_reads_empty(self, tmp_path):
        path = tmp_path / "s.json"
        path.write_text(json.dumps({"auto_launch": False}))
        assert SettingsManager(str(path)).get_hidden_by_plugin() == []


class TestRpcs:
    async def test_availability_filters_malformed_entries(self, plugin, monkeypatch):
        seen = {}

        def fake(shortcuts, **_kw):
            seen["shortcuts"] = shortcuts
            return {}

        monkeypatch.setattr("main.media_paths.availability", fake)
        await (plugin.get_media_availability([
            {"appid": 1, "exe": "/run/media/deck/A/x", "dir": None, "opts": 5},
            {"appid": "2", "exe": ""},
            {"appid": True, "exe": ""},
            "nonsense",
            {"appid": 3, "exe": "x" * 9000},
        ]))
        assert seen["shortcuts"] == [{"appid": 1, "exe": "/run/media/deck/A/x", "dir": "", "opts": ""}]

    async def test_availability_rejects_non_list(self, plugin):
        assert await (plugin.get_media_availability({"appid": 1})) == {}

    @staticmethod
    def _storage(monkeypatch, plugin, kinds):
        """A storage source that classifies devices from a table."""
        import main

        class FakeStorage:
            def volume_kind(self, device):
                return kinds.get(device)

        fake = FakeStorage()
        monkeypatch.setattr(main.Plugin, "storage_source", property(lambda self: fake))

    @staticmethod
    def _volume_events(mock_decky):
        return [c.args[1] for c in mock_decky.emit.call_args_list if c.args[0] == "media_volumes"]

    async def test_volumes_announced_on_change_only(self, plugin, mock_decky, monkeypatch):
        import main
        monkeypatch.setattr(main.Plugin, "_read_display_label", staticmethod(lambda d: None))
        self._storage(monkeypatch, plugin, {"/dev/mmcblk0p1": "flash", "/dev/sda1": "usb"})
        mounted = [{"/run/media/deck/SC256": "/dev/mmcblk0p1"}]
        monkeypatch.setattr("main.media_paths.mounted_devices", lambda: mounted[0])

        await plugin._publish_volumes()
        # Already mounted at startup: announced, but not as an insertion.
        # Flash is off in the fixture, so nothing is in scope.
        assert self._volume_events(mock_decky)[-1] == {
            "volumes": ["/run/media/deck/SC256"], "in_scope": [], "labels": {},
            "added": [], "removed": [],
        }

        mock_decky.emit.reset_mock()
        await plugin._publish_volumes()
        assert not self._volume_events(mock_decky)

        mounted[0] = {"/run/media/deck/SC256": "/dev/mmcblk0p1", "/run/media/deck/USB": "/dev/sda1"}
        await plugin._publish_volumes()
        assert self._volume_events(mock_decky)[-1]["added"] == ["/run/media/deck/USB"]

        mounted[0] = {"/run/media/deck/USB": "/dev/sda1"}
        await plugin._publish_volumes()
        assert self._volume_events(mock_decky)[-1]["removed"] == ["/run/media/deck/SC256"]

    async def test_drive_type_is_remembered_after_removal(self, plugin, monkeypatch):
        self._storage(monkeypatch, plugin, {"/dev/mmcblk0p1": "flash"})
        mounted = [{"/run/media/deck/SC256": "/dev/mmcblk0p1"}]
        monkeypatch.setattr("main.media_paths.mounted_devices", lambda: mounted[0])
        await plugin._publish_volumes()
        mounted[0] = {}
        await plugin._publish_volumes()
        assert plugin.settings.get_volume_kinds() == {"/run/media/deck/SC256": "flash"}

    async def test_switching_a_drive_type_announces_scope(self, plugin, mock_decky, monkeypatch):
        """Scope moves without any volume coming or going; the frontend must hear."""
        self._storage(monkeypatch, plugin, {"/dev/mmcblk0p1": "flash"})
        monkeypatch.setattr(
            "main.media_paths.mounted_devices", lambda: {"/run/media/deck/SC256": "/dev/mmcblk0p1"}
        )
        await plugin._publish_volumes()
        mock_decky.emit.reset_mock()

        plugin.settings.get_source_settings("storage")["drive_kinds"]["flash"] = True
        await plugin._publish_volumes()
        assert self._volume_events(mock_decky)[-1]["in_scope"] == ["/run/media/deck/SC256"]

    async def test_unclassifiable_volume_is_never_in_scope(self, plugin, monkeypatch):
        # Not a removable drive (a bind mount under /mnt), so no drive type.
        self._storage(monkeypatch, plugin, {})
        monkeypatch.setattr("main.media_paths.mounted_devices", lambda: {"/mnt/games": "/dev/nvme0n1p8"})
        await plugin._publish_volumes()
        assert plugin.settings.get_volume_kinds() == {}

    async def test_availability_marks_scope_by_drive_type(self, plugin, tmp_path, monkeypatch):
        plugin.settings.set_volume_kinds({
            "/run/media/deck/SC256": "flash", "/run/media/deck/STICK": "usb",
        })
        plugin.settings.get_source_settings("storage")["drive_kinds"]["flash"] = True
        # The test container has no "deck" account; the Deck does.
        monkeypatch.setattr("decky_links.media_paths.pwd.getpwnam", lambda n: n == "deck" or (_ for _ in ()).throw(KeyError(n)))
        result = await plugin.get_media_availability([
            {"appid": 1, "exe": '"/run/media/deck/SC256/roms/a.z64"', "dir": "", "opts": ""},
            {"appid": 2, "exe": '"/run/media/deck/STICK/roms/b.z64"', "dir": "", "opts": ""},
            {"appid": 3, "exe": '"/run/media/deck/NEVERSEEN/c.z64"', "dir": "", "opts": ""},
        ])
        assert result["1"]["in_scope"] is True
        assert result["2"]["in_scope"] is False   # usb switched off
        assert result["3"]["in_scope"] is False   # drive type never seen
        assert plugin._library_volumes["/run/media/deck/SC256"] == 1

    async def test_storage_switched_off_takes_everything_out_of_scope(self, plugin):
        storage = plugin.settings.get_source_settings("storage")
        storage["drive_kinds"]["flash"] = True
        assert plugin._kind_in_scope("flash") is True
        storage["enabled"] = False
        assert plugin._kind_in_scope("flash") is False


class TestLibraryCard:
    """An in-scope card holding library games and no payload is not blank media."""

    def _event(self, mountpoint="/run/media/deck/SC256"):
        from sources.base import MediaEvent, MediaEventKind, SourceType
        return MediaEvent(
            kind=MediaEventKind.LOAD,
            source_type=SourceType.STORAGE,
            source_id="storage:udev",
            media_id="/dev/mmcblk0p1",
            uri="",
            payload={"blank": True, "mountpoint": mountpoint, "drive_kind": "flash"},
        )

    @staticmethod
    def _emits(mock_decky, name):
        return [c.args[1] for c in mock_decky.emit.call_args_list if c.args[0] == name]

    async def test_library_card_reported_by_game_count_without_error_sound(self, plugin, mock_decky):
        plugin._library_volumes = {"/run/media/deck/SC256": 84}
        await plugin._handle_media_load(self._event())

        detected = self._emits(mock_decky, "uri_detected")[-1]
        assert detected["library"] is True and detected["games"] == 84
        assert {"sound": "error"} not in self._emits(mock_decky, "play_sound")
        assert plugin._registry.get("storage:udev")["library_games"] == 84

    async def test_card_without_library_games_is_still_blank(self, plugin, mock_decky):
        plugin._library_volumes = {"/run/media/deck/OTHER": 3}
        await plugin._handle_media_load(self._event())

        detected = self._emits(mock_decky, "uri_detected")[-1]
        assert detected.get("blank") is True
        assert not detected.get("library")


    async def test_card_read_before_first_count_is_upgraded(self, plugin, mock_decky, monkeypatch):
        """A card already in the slot at boot is read before any games are
        counted. The first availability check must turn it into a library card
        without it being removed and reinserted."""
        monkeypatch.setattr(
            "decky_links.media_paths.pwd.getpwnam",
            lambda n: n == "deck" or (_ for _ in ()).throw(KeyError(n)),
        )
        await plugin._handle_media_load(self._event())
        assert self._emits(mock_decky, "uri_detected")[-1].get("blank") is True

        await plugin.get_media_availability([
            {"appid": 1, "exe": '"/run/media/deck/SC256/roms/a.z64"', "dir": "", "opts": ""},
            {"appid": 2, "exe": '"/run/media/deck/SC256/roms/b.z64"', "dir": "", "opts": ""},
        ])
        detected = self._emits(mock_decky, "uri_detected")[-1]
        assert detected["library"] is True and detected["games"] == 2
        assert detected["source_id"] == "storage:udev"
        assert plugin._registry.get("storage:udev")["library_games"] == 2

        # Announced once, not on every later check.
        mock_decky.emit.reset_mock()
        await plugin.get_media_availability([
            {"appid": 1, "exe": '"/run/media/deck/SC256/roms/a.z64"', "dir": "", "opts": ""},
            {"appid": 2, "exe": '"/run/media/deck/SC256/roms/b.z64"', "dir": "", "opts": ""},
        ])
        assert not self._emits(mock_decky, "uri_detected")


class TestStorageSlots:
    """A card in the slot and a stick in a port are held side by side."""

    def _load(self, devnode, kind, mountpoint):
        from sources.base import MediaEvent, MediaEventKind, SourceType
        return MediaEvent(
            kind=MediaEventKind.LOAD, source_type=SourceType.STORAGE,
            source_id=f"storage:{kind}", media_id=devnode, uri="",
            payload={"blank": True, "mountpoint": mountpoint, "drive_kind": kind},
        )

    def _unload(self, devnode, kind):
        from sources.base import MediaEvent, MediaEventKind, SourceType
        return MediaEvent(
            kind=MediaEventKind.UNLOAD, source_type=SourceType.STORAGE,
            source_id=f"storage:{kind}", media_id=devnode, uri="",
        )

    async def test_card_and_stick_do_not_overwrite_each_other(self, plugin):
        plugin._library_volumes = {"/run/media/deck/SC256": 84}
        await plugin._handle_media_load(self._load("/dev/mmcblk0p1", "flash", "/run/media/deck/SC256"))
        await plugin._handle_media_load(self._load("/dev/sda1", "usb", "/run/media/deck/SILVER"))
        assert sorted(plugin._registry.slots()) == ["storage:flash", "storage:usb"]
        assert plugin._registry.get("storage:flash")["library_games"] == 84

    async def test_removing_the_stick_keeps_the_card(self, plugin):
        plugin._library_volumes = {"/run/media/deck/SC256": 84}
        await plugin._handle_media_load(self._load("/dev/mmcblk0p1", "flash", "/run/media/deck/SC256"))
        await plugin._handle_media_load(self._load("/dev/sda1", "usb", "/run/media/deck/SILVER"))
        await plugin._handle_media_unload(self._unload("/dev/sda1", "usb"))
        assert plugin._registry.slots() == ["storage:flash"]

    async def test_slots_resolve_to_the_storage_source_for_pairing(self, plugin):
        from sources.storage_source import StorageSource
        storage = StorageSource({"drive_kinds": {"usb": True}})
        plugin.source_manager.register(storage)
        assert plugin._pairable_source("storage:usb") is storage
        assert plugin._pairable_source("storage:flash") is storage
        assert plugin._pairable_source("nfc:/dev/ttyUSB0") is not storage


class TestStorageSlotIds:
    def test_events_carry_the_drive_type_slot(self):
        from unittest.mock import patch
        from sources.storage_source import StorageSource, DriveKind
        src = StorageSource({"drive_kinds": {k: True for k in ("usb", "flash")}})
        src._drives["/dev/mmcblk0p1"] = DriveKind.FLASH
        src._drives["/dev/sda1"] = DriveKind.USB
        assert src._load_event("/dev/mmcblk0p1", "").source_id == "storage:flash"
        assert src._load_event("/dev/sda1", "").source_id == "storage:usb"
        assert src.owns("storage:usb") and src.owns("storage:udev")
        assert not src.owns("nfc:/dev/ttyUSB0")

    async def test_removal_reported_under_the_same_slot(self):
        from sources.storage_source import StorageSource, DriveKind
        src = StorageSource({"drive_kinds": {"usb": True}})
        src._drives["/dev/sda1"] = DriveKind.USB
        src._load_event("/dev/sda1", "")
        src._active_media["/dev/sda1"] = ""
        # The drive is forgotten before its removal is reported.
        del src._drives["/dev/sda1"]
        event = await src._handle_device_removed("/dev/sda1")
        assert event.source_id == "storage:usb"


    async def test_volume_announced_with_the_name_its_owner_knows(self, plugin, mock_decky, monkeypatch):
        import main
        monkeypatch.setattr(main.Plugin, "_read_display_label", staticmethod(lambda d: "SILVER"))
        TestRpcs._storage(monkeypatch, plugin, {"/dev/sda1": "usb"})
        monkeypatch.setattr("main.media_paths.mounted_devices", lambda: {"/run/media/deck/3C25-7B32": "/dev/sda1"})
        await plugin._publish_volumes()
        event = [c.args[1] for c in mock_decky.emit.call_args_list if c.args[0] == "media_volumes"][-1]
        assert event["labels"] == {"/run/media/deck/3C25-7B32": "SILVER"}

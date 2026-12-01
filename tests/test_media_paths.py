"""Tests for decky_links.media_paths — which volumes a shortcut needs.

The shortcut strings are real ones, read off a Steam Deck whose EmuDeck
install lives on an SD card labelled SC256 (2026-11-29). Each shape that
appears in the wild is here, because each puts its paths somewhere different.
"""

import pytest

from decky_links import media_paths as mp

SC256 = "/run/media/deck/SC256"


def is_user(name):
    return name == "deck"


def vols(exe="", d="", opts=""):
    return mp.shortcut_volumes(exe, d, opts, is_user=is_user)


class TestShortcutShapes:
    def test_retroarch_rom_in_unquoted_exe_with_spaces(self):
        exe = (f"{SC256}/Emulation/tools/launchers/retroarch.sh -L /mupen64plus_next_libretro.so "
               f"{SC256}/Emulation/roms/n64/Blast Corps (USA).z64")
        assert vols(exe, f"{SC256}/Emulation/tools/launchers") == [SC256]

    def test_dolphin_rom_in_launch_options(self):
        exe = f'"{SC256}/Emulation/tools/launchers/dolphin-emu.sh"'
        opts = f'vblank_mode=0 %command% -b -e "{SC256}/Emulation/roms/gc/1080 Avalanche (USA).rvz"'
        assert vols(exe, f"{SC256}/Emulation/tools/launchers", opts) == [SC256]

    def test_launcher_only(self):
        assert vols(f'"{SC256}/Emulation/tools/launchers/primehack.sh"') == [SC256]

    def test_local_launcher_rom_on_media(self):
        opts = f'run org.libretro.RetroArch -L core.so "{SC256}/roms/nes/Contra (U).nes"'
        assert vols("/usr/bin/flatpak", "/usr/bin", opts) == [SC256]

    def test_store_launcher_needs_no_volume(self):
        exe = '"/home/deck/homebrew/plugins/unifideck/bin/unifideck-launcher"'
        assert vols(exe, '"/home/deck/homebrew/plugins/unifideck/bin"', "epic:59aaa2432a78") == []

    def test_launcher_and_roms_on_different_volumes(self):
        exe = '"/run/media/deck/TOOLS/retroarch.sh"'
        opts = '"/run/media/deck/ROMS/n64/game.z64"'
        assert vols(exe, "", opts) == ["/run/media/deck/ROMS", "/run/media/deck/TOOLS"]


class TestVolumeRoots:
    def test_label_with_spaces(self):
        assert vols('"/run/media/deck/My Games/roms/x.z64"') == ["/run/media/deck/My Games"]

    def test_quoted_volume_root_alone(self):
        assert vols("", f'"{SC256}"') == [SC256]

    def test_unquoted_root_followed_by_arguments(self):
        assert vols(f"{SC256} -f") == [SC256]

    def test_no_user_level(self):
        # Some setups mount straight under /run/media/<label>.
        assert vols('"/run/media/SC256/roms/x.z64"') == ["/run/media/SC256"]

    def test_bare_user_directory_is_not_a_volume(self):
        assert vols('"/run/media/deck"') == []

    def test_media_and_mnt(self):
        assert vols('"/media/usb0/game.exe"', "", "/mnt/games/x.iso") == ["/media/usb0", "/mnt/games"]

    def test_env_assignment(self):
        assert vols("", "", f"ROM={SC256}/roms/x.z64 %command%") == [SC256]

    def test_run_media_not_double_counted_as_media(self):
        # "/media/" is a substring of "/run/media/"; it must not also yield
        # "/media/deck".
        assert vols(f"{SC256}/x") == [SC256]

    def test_midword_match_ignored(self):
        assert vols("/home/deck/run/media/thing") == []


class TestAvailability:
    def test_reports_only_shortcuts_with_volumes(self):
        shortcuts = [
            {"appid": 3365950008, "exe": f"{SC256}/retroarch.sh {SC256}/roms/x.z64", "dir": "", "opts": ""},
            {"appid": 3834827138, "exe": "/home/deck/launcher", "dir": "", "opts": ""},
        ]
        result = mp.availability(shortcuts, present=lambda v: True, is_user=is_user)
        assert result == {"3365950008": {"volumes": [SC256], "available": True, "in_scope": True}}

    def test_unavailable_when_any_volume_missing(self):
        shortcuts = [{"appid": 1, "exe": '"/run/media/deck/A/x"', "dir": "", "opts": '"/run/media/deck/B/y"'}]
        result = mp.availability(shortcuts, present=lambda v: v.endswith("/A"), is_user=is_user)
        assert result["1"]["available"] is False

    def test_out_of_scope_when_any_volume_is(self):
        shortcuts = [{"appid": 1, "exe": '"/run/media/deck/A/x"', "dir": "", "opts": '"/run/media/deck/B/y"'}]
        result = mp.availability(
            shortcuts, present=lambda v: True, is_user=is_user, in_scope=lambda v: v.endswith("/A"),
        )
        assert result["1"]["in_scope"] is False

    def test_each_volume_checked_once(self):
        calls = []

        def present(v):
            calls.append(v)
            return True

        shortcuts = [{"appid": i, "exe": f"{SC256}/x{i}", "dir": "", "opts": ""} for i in range(50)]
        mp.availability(shortcuts, present=present, is_user=is_user)
        assert calls == [SC256]


class TestFilesystem:
    def test_is_present_empty_dir_is_absent(self, tmp_path):
        assert mp.is_present(str(tmp_path)) is False

    def test_is_present_populated_dir(self, tmp_path):
        (tmp_path / "roms").mkdir()
        assert mp.is_present(str(tmp_path)) is True

    def test_is_present_missing(self, tmp_path):
        assert mp.is_present(str(tmp_path / "gone")) is False

    def test_mounted_volumes_reads_media_mounts(self, tmp_path):
        mounts = tmp_path / "mounts"
        mounts.write_text(
            "/dev/nvme0n1p8 / ext4 rw 0 0\n"
            "/dev/mmcblk0p1 /run/media/deck/SC256 ext4 rw 0 0\n"
            "/dev/sda1 /run/media/deck/My\\040Games vfat rw 0 0\n"
            "/dev/sdb1 /tmp/decky-links-abc vfat ro 0 0\n"
        )
        assert mp.mounted_volumes(str(mounts)) == [
            "/run/media/deck/My Games", "/run/media/deck/SC256",
        ]
        assert mp.mounted_devices(str(mounts))["/run/media/deck/SC256"] == "/dev/mmcblk0p1"

    def test_mounted_volumes_missing_file(self, tmp_path):
        assert mp.mounted_volumes(str(tmp_path / "nope")) == []


class TestDisplayLabel:
    def test_label_preferred(self):
        assert mp.display_label("LABEL=SILVER\nUUID=3C25-7B32\n") == "SILVER"

    def test_mac_named_fat_stick_falls_back_to_boot_sector(self):
        # What a FAT32 stick named in macOS reports: no LABEL at all.
        out = 'DEVNAME=/dev/sda1\nLABEL_FATBOOT=SILVER\nUUID=3C25-7B32\nTYPE=vfat\n'
        assert mp.display_label(out) == "SILVER"

    def test_no_name_placeholder_ignored(self):
        assert mp.display_label("LABEL_FATBOOT=NO NAME\nUUID=3C25-7B32\n") is None

    def test_nothing(self):
        assert mp.display_label("") is None

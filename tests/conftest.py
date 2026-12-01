"""
conftest.py — shared fixtures and hardware mocks for decky-links unit tests.

All hardware-specific modules (decky, serial, adafruit_pn532, ndef) are mocked
at the sys.modules level *before* main.py is imported, so the test suite runs
without any physical NFC reader or SteamOS environment.
"""
import sys
import os
import asyncio
import types
from unittest.mock import MagicMock, AsyncMock, patch
import pytest

# -----------------------------------------------------------------------
# Mock all external/hardware modules BEFORE importing main
# -----------------------------------------------------------------------

def _make_decky_mock():
    m = MagicMock()
    m.DECKY_PLUGIN_DIR          = "/tmp/decky_test"
    m.DECKY_PLUGIN_SETTINGS_DIR = "/tmp/decky_test/settings"
    m.logger                    = MagicMock()
    m.logger.info               = MagicMock()
    m.logger.error              = MagicMock()
    m.logger.warning            = MagicMock()
    m.emit                      = AsyncMock(return_value=None)
    return m


_mock_decky      = _make_decky_mock()
_mock_ndef_mod   = MagicMock()
# provide minimal UriRecord class and decoder for tests
class _StubUriRecord:
    def __init__(self, uri):
        self.uri = uri

_mock_ndef_mod.UriRecord = _StubUriRecord
_mock_ndef_mod.message_decoder = lambda data: []
_mock_serial_mod = types.ModuleType("serial")
_mock_serial_mod.Serial = MagicMock()
_mock_serial_tools_mod = types.ModuleType("serial.tools")
_mock_serial_list_ports_mod = types.ModuleType("serial.tools.list_ports")
_mock_serial_list_ports_mod.comports = MagicMock(return_value=[])
_mock_serial_tools_mod.list_ports = _mock_serial_list_ports_mod
_mock_serial_mod.tools = _mock_serial_tools_mod

_mock_pn532_pkg = types.ModuleType("adafruit_pn532")
_mock_pn532_uart = types.ModuleType("adafruit_pn532.uart")
_mock_pn532_uart.PN532_UART = MagicMock()
_mock_pn532_pkg.uart = _mock_pn532_uart

sys.modules.setdefault("decky",                _mock_decky)
sys.modules.setdefault("serial",               _mock_serial_mod)
sys.modules.setdefault("serial.tools",         _mock_serial_tools_mod)
sys.modules.setdefault("serial.tools.list_ports", _mock_serial_list_ports_mod)
sys.modules.setdefault("ndef",                 _mock_ndef_mod)
sys.modules.setdefault("adafruit_pn532",       _mock_pn532_pkg)
sys.modules.setdefault("adafruit_pn532.uart",  _mock_pn532_uart)


# -----------------------------------------------------------------------
# Fixtures
# -----------------------------------------------------------------------

@pytest.fixture(autouse=True)
def private_mounts_by_default(monkeypatch):
    """Storage tests exercise the private read-only mount unless they ask.

    The desktop-style mount (runuser + udisksctl, or a mount under /run/media)
    is tested on its own, in TestUserMounts; everywhere else a mocked
    subprocess.run would otherwise be read as udisks succeeding.
    """
    import sources.storage_source as ss
    monkeypatch.setattr(ss, "USER_MOUNTS", False)
    yield


@pytest.fixture(autouse=True)
def reset_decky_mocks():
    """Reset call tracking on the shared decky mock between tests."""
    _mock_decky.emit.reset_mock()
    _mock_decky.logger.info.reset_mock()
    _mock_decky.logger.error.reset_mock()
    _mock_decky.logger.warning.reset_mock()
    yield


@pytest.fixture
def mock_decky():
    return _mock_decky


@pytest.fixture
def plugin(tmp_path):
    """
    Return a Plugin instance ready for unit testing.

    Hardware dependencies (reader, uart) are MagicMock objects.
    The polling task is NOT started — individual methods are called directly.
    """
    # Import after mocks are in place
    from main import Plugin, PluginState, SettingsManager
    from nfc_core.key_manager import KeyManager

    p = Plugin()

    # Settings mock — returns sensible defaults
    _settings = {
        "auto_launch": True,
        "auto_close": False,
        # Restricted mode, unlocked and with no key registered — the shipped state.
        # Present rather than omitted because Plugin.locked reads it on every
        # guarded RPC, and a MagicMock attribute would read as locked.
        "restricted": {
            "key_hash": "",
            "key_label": "",
        },
        # Mirrors SettingsManager's real shape. Only nfc was here before, so
        # get_source_settings raised for every other source and anything
        # touching per-source settings had to work around it.
        "sources": {
            "nfc": {
                "enabled": True,
                "device_path": "/dev/ttyUSB0",
                "baudrate": 115200,
                "polling_interval": 0.5,
                "reader_type": "pn532_uart",
            },
            "storage": {
                "enabled": True,
                "drive_kinds": {
                    "floppy": True, "optical": False, "usb": False, "flash": False,
                },
            },
            "camera": {"enabled": False, "device": "/dev/video0", "poll_interval": 1.0},
            "mqtt": {
                "enabled": False,
                "broker_host": "localhost",
                "broker_port": 1883,
                "topic": "decky-links",
                "secret": "",
                "tls": False,
                "username": "",
                "password": "",
            },
            "serial": {"enabled": False, "port": "/dev/ttyUSB1", "baudrate": 9600},
            "file_watch": {"enabled": False, "watch_dir": "", "poll_interval": 2.0},
        },
    }
    mock_settings        = MagicMock(spec=SettingsManager)
    def _get_setting(key, default=None):
        if key in ("auto_launch", "auto_close"):
            return _settings.get(key, default)
        return _settings["sources"]["nfc"].get(key, default)
    # Returns True like the real SettingsManager.set: the bool is "this
    # reached disk", and callers now surface a False to the frontend rather
    # than reporting a save that never happened.
    def _set_setting(key, value):
        if key in ("auto_launch", "auto_close"):
            _settings[key] = value
        else:
            _settings["sources"]["nfc"][key] = value
        return True

    def _get_restricted(key=None):
        block = _settings["restricted"]
        return block if key is None else block.get(key)

    def _set_restricted(key, value):
        _settings["restricted"][key] = value
        return True

    mock_settings.get = _get_setting
    mock_settings.set = _set_setting
    mock_settings.get_restricted = _get_restricted
    mock_settings.set_restricted = _set_restricted
    mock_settings.save = lambda: True
    mock_settings.get_source_settings = lambda source_type: _settings["sources"][source_type]
    # Removable-volume drive types (issue #10), kept in memory like the rest.
    _volume_kinds = {}
    mock_settings.get_volume_kinds = lambda: dict(_volume_kinds)
    def _set_volume_kinds(kinds):
        _volume_kinds.clear()
        _volume_kinds.update(kinds)
        return True
    mock_settings.set_volume_kinds = _set_volume_kinds
    mock_settings.settings = _settings
    p.settings = mock_settings

    # Key manager for custom Mifare Classic keys
    p.key_manager = KeyManager()

    # Architecture components
    p._event_queue = asyncio.Queue()
    from sources.manager import SourceManager
    from sources.nfc_source import NfcSource

    p.source_manager = SourceManager(p._event_queue, logger=_mock_decky.logger)

    # Registered rather than assigned to p.nfc_source: the manager's registry
    # is the only record of what exists, and Plugin.nfc_source is a lookup
    # into it. Assigning both was how a source could be registered but not
    # remembered, or the reverse.
    nfc = NfcSource(p.settings.get_source_settings("nfc"), logger=_mock_decky.logger)
    p.source_manager.register(nfc)

    # Hardware mock reader — tests configure this to control NFC behaviour.
    # Reads return a valid NTAG215 capability container by default (magic 0xE1,
    # version, 0x3E×8 = 496 bytes of user memory), so the default tag under test
    # is a real, writable NTAG. A bare MagicMock here would read as a tag whose
    # CC cannot be parsed, which the write path now correctly refuses.
    nfc._reader = MagicMock()
    nfc._reader.read_uid = MagicMock()
    nfc._reader.ntag2xx_read_block.return_value = bytes([0xE1, 0x10, 0x3E, 0x00])

    # Registering above logs. Tests assert on what the code under test logged,
    # not on fixture setup, so start them from a clean slate.
    _mock_decky.logger.reset_mock()

    # Plugin state
    p.state           = PluginState.READY
    p.is_pairing      = False
    p.pairing_uri     = None
    p.running_game_id = None
    p.current_tag_uid = None
    p.current_tag_uri = None
    p.current_tag_meta = {}

    # Sync NfcSource with initial plugin state
    p.nfc_source.current_tag_uid = p.current_tag_uid
    p.nfc_source.current_tag_uri = p.current_tag_uri
    p.nfc_source.current_tag_meta = p.current_tag_meta

    return p


@pytest.fixture
def uid_bytes():
    """A representative 4-byte NFC UID."""
    return bytes([0xDE, 0xAD, 0xBE, 0xEF])


@pytest.fixture
def uid_hex(uid_bytes):
    return uid_bytes.hex().upper()

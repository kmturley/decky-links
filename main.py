import os
import sys

# Bootstrap sys.path before any local package imports.
#
# The decky loader appends only <plugin>/py_modules to sys.path, not the plugin
# directory itself, so local packages (sources/, nfc/) need the plugin dir added
# explicitly. It goes first so the checked-out tree always wins over anything
# that may be left in py_modules/ — py_modules is for pip dependencies only.
_plugin_dir = os.path.dirname(os.path.abspath(__file__))
_py_modules = os.path.join(_plugin_dir, "py_modules")
if _plugin_dir not in sys.path:
    sys.path.insert(0, _plugin_dir)
if _py_modules not in sys.path:
    sys.path.append(_py_modules)

import asyncio
import ipaddress
import json
import traceback
import subprocess
import re
import secrets
import base64
import zipfile
import pwd
from urllib.parse import urlparse
from typing import Optional, Dict, Any, List, Tuple

from sources import (
    SourceType,
    SourceEventKind,
    MediaEventKind,
    SourceEvent,
    MediaEvent,
    PluginEvent,
    SourceManager,
    build_all,
)

import decky

from cards import PRINT_DPI
from decky_links import settings_schema
from decky_links import uri as uri_rules
from decky_links import card_rpcs
from decky_links import nfc_rpcs
from decky_links import restricted_key
from decky_links import themes as theme_files
from decky_links import state
from decky_links import media_paths
from decky_links import launchers
from decky_links import dosbox_pure
from decky_links import game_meta

# The sounds the plugin may ask for, by logical name. The frontend resolves
# each to a file it serves out of dist/ and plays — see src/lib/sounds.ts, and
# _play_sound below for why playback is not done here.
ALLOWED_SOUNDS = frozenset({"scan", "success", "error", "lock", "unlock"})
from decky_links.media_registry import MediaRegistry
from decky_links.settings import SettingsManager
from nfc_core.key_manager import KeyManager


# -----------------------------------------------------------------------
# Constants
# -----------------------------------------------------------------------

# Re-exported for existing references; defined in decky_links.uri next to the
# rules that use them.
ALLOWED_STEAM_URI_PREFIXES = uri_rules.ALLOWED_STEAM_URI_PREFIXES
ALLOWED_URI_SCHEMES = uri_rules.ALLOWED_URI_SCHEMES
STEAM_APPID_PATTERN = uri_rules.STEAM_APPID_PATTERN

# How often the event loop wakes with no event to re-check source status.
# Drives appear and disappear without producing a media event, and the storage
# source never disconnects, so a change would otherwise never reach the panel.
# Only differences are emitted, so an idle plugin sends nothing.
STATUS_TICK_SECONDS = 2.0

# Derived from settings_schema rather than restated here. They were duplicated
# in three places and the copies had already drifted — see that module.
TOP_LEVEL_SETTING_KEYS = settings_schema.TOP_LEVEL_SETTING_KEYS
NFC_SETTING_KEYS = settings_schema.NFC_SETTING_KEYS
ALLOWED_SETTING_KEYS = TOP_LEVEL_SETTING_KEYS | NFC_SETTING_KEYS


# -----------------------------------------------------------------------
# State Machine (Spec §5)
# -----------------------------------------------------------------------

# The states and the rules for moving between them live in decky_links.state.
# The rules were ten inline conditionals across four handlers here; nothing
# showed you the machine, and one of them was wrong. Re-exported because
# `from main import PluginState` is what the rest of the codebase and the tests
# use, and that is a reasonable thing for them to keep doing.
PluginState = state.PluginState


# -----------------------------------------------------------------------
# Plugin
# -----------------------------------------------------------------------

class Plugin:

    def __init__(self):
        self.settings = None
        self.key_manager = None
        self.source_manager = None
        self.state = "IDLE"
        self.current_tag_uid = None
        self.current_tag_uri = None
        self.running_game_id = None
        self.is_pairing = False
        self.pairing_uri = None
        self.pairing_source_id = None
        self.pairing_title = ""
        # Set while a key-key registration is in flight, and consumed when
        # the write succeeds. The token is only committed to settings once it
        # is actually on the medium — recording it at the moment the button was
        # pressed would leave a device locked by a key that was never written.
        self._pending_key_token = None
        # The lock state last announced to the frontend. The lock itself is
        # derived from key presence and never stored; this exists only so a
        # change can be told from a no-op. None means "nothing announced yet",
        # so the first sync always speaks — registering a key moves the derived
        # state without going through _sync_lock, and starting this at False
        # would swallow the announcement that follows.
        self._announced_lock = None
        # What is presented where, and which medium started the running game.
        # See decky_links.media_registry for the invariants.
        self._registry = MediaRegistry()
        self._last_statuses = None
        # Removable volumes last announced to the frontend. None so the first
        # tick always speaks.
        self._last_volumes = None
        # Which volumes are in scope, as last announced. Scope changes without
        # any volume coming or going — switching a drive type on or off — and
        # the frontend has to hear about that too.
        self._last_in_scope = None
        # mount point → (device, drive type) for volumes mounted now, so udev
        # is asked once per insertion rather than on every tick.
        self._volume_devices = {}
        # mount point → the name a person knows it by. See media_paths.display_label.
        self._volume_labels = {}
        # mount point → how many library shortcuts name it, from the most
        # recent availability check. Lets a card with games on it and no
        # payload be shown as a library card rather than as blank media.
        self._library_volumes = {}
        # source_id → mount point of the storage card it holds, so a card read
        # before the first availability check can be recognised afterwards.
        self._media_mountpoints = {}
        # source_id → the games a storage medium declares (its manifest) and
        # the games found on it by scanning, from its LOAD. See
        # _evaluate_media_games.
        self._media_games = {}
        # Everything the library's shortcuts say, joined: a game is already in
        # the library when its full path appears in it. Empty until the first
        # availability check, and nothing is added before then — at boot that
        # check is what stops every declared game being added twice.
        self._shortcut_text = None
        # Launch templates learned from those shortcuts, by system.
        self._learned_launchers = {}
        # Full paths of games added this session, so a game whose shortcut has
        # not reached the next availability check yet is not added again.
        self._added_game_paths = set()
        self._art_paths = set()
        # A dropped event is invisible by nature: the tap simply does nothing,
        # which is indistinguishable from the reader never seeing it.
        self._dropped_events = 0
        self._last_drop_reason = None

    # --- Lifecycle ---

    def _log_runtime(self):
        """Report the interpreter this plugin actually runs under, and whether
        each compiled dependency loaded.

        Decky Loader is a frozen binary carrying its own Python, which is *not*
        the SteamOS `python3` that `deck:status` reports. When they differ,
        every version-tagged extension we vendor is built for the wrong one —
        and it fails at import with a message that names a missing symbol
        rather than a version, which is how `undefined symbol:
        PyObject_GetTypeData` (a Python 3.12 addition) turned out to mean "this
        interpreter is older than 3.12".

        Cheap, once, at startup, and it turns that class of bug into one line.
        """
        v = sys.version_info
        decky.logger.info(
            f"Python runtime: {v.major}.{v.minor}.{v.micro} "
            f"(build this plugin with DECK_PYTHON={v.major}.{v.minor}) "
            f"executable={sys.executable}"
        )
        # Pure-Python dependencies import under any version and prove nothing;
        # only the compiled ones can be wrong.
        # Each is the module the code actually imports, not a proxy for it:
        # cryptography.hazmat.backends loaded on 3.11 while cryptography.fernet
        # — what KeyManager uses — did not, because fernet pulls in _cffi_backend,
        # a version-tagged extension. Probing the wrong one reported healthy
        # while keys were silently being stored unencrypted.
        for module in ("cryptography.fernet", "PIL.Image", "zxingcpp"):
            try:
                __import__(module)
                decky.logger.info(f"  compiled dep OK   {module}")
            except Exception as e:
                decky.logger.warning(
                    f"  compiled dep FAIL {module}: {type(e).__name__}: {e}"
                )

    async def _main(self):
        # euid is the ground truth for the plugin.json "root" flag: it is fixed
        # when this process spawns, so a deploy without a loader restart leaves
        # it stale. Mounting storage media fails outright when this is not 0.
        decky.logger.info(
            f"Decky Links starting... (euid={os.geteuid()}, "
            f"{'root — storage mounts available' if os.geteuid() == 0 else 'unprivileged — storage mounts will fail'})"
        )
        self._log_runtime()
        self.settings = SettingsManager(
            os.path.join(decky.DECKY_PLUGIN_SETTINGS_DIR, "settings.json"),
            logger=decky.logger,
        )
        self.key_manager = KeyManager(
            os.path.join(decky.DECKY_PLUGIN_SETTINGS_DIR, "keys.json"),
            logger=decky.logger
        )
        self.state           = PluginState.IDLE
        self.is_pairing      = False
        self.pairing_uri     = None
        self.pairing_source_id = None
        self.pairing_title   = ""
        self.running_game_id = None
        self.current_tag_uid = None
        self.current_tag_uri = None
        self._registry.reset()

        # --- Source-based architecture ---
        self._event_queue: asyncio.Queue[PluginEvent] = asyncio.Queue()
        self.source_manager = SourceManager(
            event_queue=self._event_queue,
            logger=decky.logger,
        )
        # One entry per source lives in sources.source_classes(); key_manager
        # reaches only the sources whose constructor declares it.
        for source in build_all(
            self.settings.get_source_settings,
            logger=decky.logger,
            key_manager=self.key_manager,
        ):
            self.source_manager.register(source)

        await self.source_manager.start_all()
        self.polling_task = asyncio.create_task(self._event_loop())

    async def _unload(self):
        decky.logger.info("Decky Links unloading...")
        if hasattr(self, "polling_task"):
            # Awaited, not just cancelled. cancel() only *schedules* the
            # CancelledError; without awaiting, unload returns while the loop
            # is still mid-iteration and may emit or touch a source that
            # stop_all() below is concurrently tearing down.
            self.polling_task.cancel()
            try:
                await self.polling_task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                decky.logger.warning(f"Event loop raised during unload: {e}")
        if hasattr(self, "source_manager"):
            await self.source_manager.stop_all()

    # --- State Machine ---

    def _set_state(self, new_state: PluginState):
        """Transition to a new state and log the change.

        The attr may not exist in some edge cases (e.g. unit tests that bypass
        ``__init__``), so tolerate that gracefully.
        """
        if not hasattr(self, "state") or self.state != new_state:
            prev = getattr(self, "state", None)
            if prev is not None:
                decky.logger.info(f"State: {prev.value} → {new_state.value}")
            else:
                decky.logger.info(f"State: <unset> → {new_state.value}")
            self.state = new_state

    # --- Event Loop (replaces old _nfc_loop) ---

    async def _event_loop(self):
        """Consume events from the shared queue and dispatch to handlers.

        This is the main loop that replaced the old ``_nfc_loop``.
        SourceManager feeds events from all registered sources into
        ``self._event_queue``; this loop processes them sequentially.

        The wait has a timeout so statuses are re-checked even when no event
        arrives. Plugging in a floppy *drive* produces no media event — there
        is no disk in it yet — and the storage source never disconnects, so
        without this the panel's view of which drives are attached was frozen
        at whatever it was when the source first connected. That is why a
        connected drive kept reading "Not connected".
        """
        while True:
            try:
                try:
                    event = await asyncio.wait_for(
                        self._event_queue.get(), timeout=STATUS_TICK_SECONDS
                    )
                except asyncio.TimeoutError:
                    await self._publish_statuses()
                    await self._publish_volumes()
                    continue

                if isinstance(event, SourceEvent):
                    await self._handle_source_event(event)
                elif isinstance(event, MediaEvent):
                    await self._handle_media_event(event)
                await self._publish_statuses()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # The event is dropped — there is nothing sensible to retry,
                # since a handler that raised halfway has already applied part
                # of its effect. What was missing was any trace of it beyond a
                # log line nobody reads: a tap that silently does nothing looks
                # exactly like a tap the reader never saw, which sends users
                # off debugging hardware.
                self._dropped_events += 1
                self._last_drop_reason = f"{type(e).__name__}: {e}"
                decky.logger.error(
                    f"Event loop error (dropped event #{self._dropped_events}): {e}"
                )
                decky.logger.error(traceback.format_exc())
                await self._publish_health()

    async def _publish_health(self):
        """Tell the panel the loop dropped something.

        Its own event rather than a field on ``source_statuses``, which is an
        array of per-source rows — health is about the plugin, not a source, and
        widening that payload would mean every consumer of it re-deriving which
        part is which.
        """
        await decky.emit("plugin_health", self._health())

    def _kind_in_scope(self, kind: Optional[str]) -> bool:
        """Whether the plugin acts on volumes of this drive type.

        The trigger toggles decide what Decky Links acts on, and the library
        follows them: a volume of a type switched off is left exactly as
        SteamOS has it.
        """
        if not kind or not self.settings:
            return False
        storage = self.settings.get_source_settings("storage")
        if not storage.get("enabled", True):
            return False
        kinds = storage.get("drive_kinds") or {}
        return bool(kinds.get(kind, False))

    def _refresh_volume_kinds(self):
        """Record the drive type of every removable volume mounted now.

        Returns the mounted volumes and the full remembered map. The map is
        kept on disk: scope is decided by drive type, and once a card is
        removed there is no device left to ask what it was.
        """
        mounted = media_paths.mounted_devices()
        storage = self.storage_source
        for volume, device in mounted.items():
            cached = self._volume_devices.get(volume)
            if cached and cached[0] == device:
                continue
            kind = storage.volume_kind(device) if storage else None
            self._volume_devices[volume] = (device, kind)
            self._volume_labels[volume] = self._read_display_label(device)
        for volume in list(self._volume_devices):
            if volume not in mounted:
                del self._volume_devices[volume]
                self._volume_labels.pop(volume, None)

        known = self.settings.get_volume_kinds()
        updated = dict(known)
        for volume, (_device, kind) in self._volume_devices.items():
            if kind:
                updated[volume] = kind
        if updated != known:
            self.settings.set_volume_kinds(updated)
        return sorted(mounted), updated

    @staticmethod
    def _read_display_label(device: str) -> Optional[str]:
        """The volume's name as its owner knows it, or None. Once per insert."""
        try:
            result = subprocess.run(
                ["blkid", "-o", "export", device], capture_output=True, timeout=5,
            )
            return media_paths.display_label(result.stdout.decode(errors="replace"))
        except Exception:
            return None

    def _volumes_in_scope(self, kinds) -> List[str]:
        return sorted(v for v, k in kinds.items() if self._kind_in_scope(k))

    async def _publish_volumes(self):
        """Tell the frontend which removable volumes are mounted and in scope, on change.

        Read from the mount table on the status tick rather than from the
        storage source's udev events. Those concern media carrying a
        decky-links.json, and an SD card holding an EmuDeck install carries
        none — it is mounted by SteamOS, not by us, and the only thing that
        changes when it goes in is the mount table.
        """
        volumes, kinds = await asyncio.to_thread(self._refresh_volume_kinds)
        in_scope = self._volumes_in_scope(kinds)
        if volumes == self._last_volumes and in_scope == self._last_in_scope:
            return
        previous = self._last_volumes
        self._last_volumes = volumes
        self._last_in_scope = in_scope
        await decky.emit("media_volumes", {
            "volumes": volumes,
            "in_scope": in_scope,
            # What to call each one in a toast. The path's last part is the
            # fallback, and is what a volume with no label at all is called.
            "labels": {v: self._volume_labels.get(v) for v in volumes if self._volume_labels.get(v)},
            # Empty on the first announcement: volumes already mounted when the
            # plugin started were not just inserted, and must not toast.
            "added": [] if previous is None else [v for v in volumes if v not in previous],
            "removed": [] if previous is None else [v for v in previous if v not in volumes],
        })

    def _health(self):
        return {
            "dropped_events": self._dropped_events,
            "last_drop_reason": self._last_drop_reason,
        }

    async def _publish_statuses(self, force: bool = False):
        """Push source statuses to the panel, but only when they changed.

        Called after every event and on every idle tick, so it has to be
        silent when nothing moved — an unconditional emit here would be a
        message per second forever.
        """
        statuses = await self.get_source_statuses()
        if not force and statuses == self._last_statuses:
            return
        self._last_statuses = statuses
        await decky.emit("source_statuses", statuses)

    def _all_sources(self):
        """Every source this plugin owns.

        The manager's registry is the only record now. It used to be that plus
        six named attributes holding the same objects, with this method
        reconciling them — so registering a source and remembering to also
        assign it were two things that could disagree.
        """
        if not self.source_manager:
            return []
        return list(self.source_manager.sources)

    def _source_of_type(self, source_type: SourceType):
        """The registered source of a given kind, or None.

        A handful of RPCs are genuinely reader-specific — Mifare keys, sector
        locking, firmware diagnostics — and need to address the NFC source
        directly. They ask by type rather than holding a reference, so there is
        still only one record of what exists.
        """
        for source in self._all_sources():
            if source.source_type == source_type:
                return source
        return None

    @property
    def nfc_source(self):
        """The NFC reader, for the reader-specific RPCs. May be None."""
        return self._source_of_type(SourceType.NFC)

    @property
    def storage_source(self):
        """The storage source, for the drive-category rescan. May be None."""
        return self._source_of_type(SourceType.STORAGE)

    def _any_source_available(self, exclude: Optional[str] = None) -> bool:
        """True when at least one enabled source is currently usable.

        Drives the IDLE transition. IDLE means "nothing can trigger a launch",
        which is not the same as "the NFC reader is unplugged".

        ``exclude`` skips a source by id — used when handling that source's own
        DISCONNECTED event, so the answer never depends on how promptly the
        source got round to reporting itself inactive.
        """
        for source in self._all_sources():
            try:
                if source.source_id == exclude:
                    continue
                if source.is_enabled() and source.is_active():
                    return True
            except Exception:
                continue
        return False

    async def _handle_source_event(self, event: SourceEvent):
        """Handle hardware lifecycle events (connect/disconnect)."""
        is_nfc = event.source_type == SourceType.NFC

        if event.kind == SourceEventKind.CONNECTED:
            decky.logger.info(
                f"Source connected: {event.source_type.value} ({event.source_id})"
            )
            self._set_state(state.after_source_connected(self.state))
            if is_nfc:
                await decky.emit("source_connection", {
                    "connected": True,
                    "path": self.settings.get("device_path"),
                    "source_type": event.source_type.value,
                })

        elif event.kind == SourceEventKind.DISCONNECTED:
            decky.logger.info(
                f"Source disconnected: {event.source_type.value} ({event.source_id})"
            )
            # Hardware that has gone away cannot still be holding media, so its
            # registry entry goes — otherwise the medium lingers as active
            # forever.
            # Every slot the source held — the storage source reports a card
            # and a stick under separate ids, and both go with it.
            source = next(
                (s for s in self._all_sources() if s.source_id == event.source_id), None
            )
            slots = [
                slot for slot in self._registry.slots()
                if (self._source_owns(source, slot) if source else slot == event.source_id)
            ]
            had_media = False
            for slot in slots:
                had_media = self._registry.remove(slot) or had_media
                self._media_mountpoints.pop(slot, None)
                self._media_games.pop(slot, None)

            # The launch attribution, however, stays. A DISCONNECTED event does
            # not distinguish a reader the user unplugged from one that dropped
            # for a moment and came straight back, and the second is common.
            # Dropping the claim here meant a single reader glitch after launch
            # silently disabled auto-close for the rest of the session: the tag
            # returned, but a claim is only made while no game is running, so
            # nothing could ever re-establish it.
            #
            # Keeping it is safe, because quitting still requires an UNLOAD
            # naming this exact source *and* media id. A different tag on the
            # returning reader does not match, and a genuinely departed reader
            # sends no UNLOAD at all. The claim is cleared where it should be —
            # when the game exits, in set_running_game.
            if self._registry.launch_origin and self._registry.launch_origin.get("source_id") == event.source_id:
                decky.logger.info(
                    f"Source {event.source_id} launched game {self.running_game_id} "
                    f"and has disconnected; keeping its claim in case it returns."
                )

            if is_nfc:
                await decky.emit("source_connection", {
                    "connected": False,
                    "path": self.settings.get("device_path"),
                    "source_type": event.source_type.value,
                })
                # If a tag was present when the reader disconnected, clear it
                # so the frontend doesn't keep showing the old tag as active.
                if self.current_tag_uid:
                    self.current_tag_uid = None
                    self.current_tag_uri = None
                    self.current_tag_meta = None
                    had_media = True

            # Unplugging a drive with a disk in it must clear the panel the same
            # way ejecting the disk would; otherwise it keeps showing media that
            # is no longer attached to anything.
            if had_media:
                for slot in slots or [event.source_id]:
                    await decky.emit("media_removed", {
                        "source_type": event.source_type.value,
                        "source_id": slot,
                    })

            self._set_state(state.after_source_disconnected(
                self.state,
                any_source_available=self._any_source_available(exclude=event.source_id),
                any_media_present=self._registry.any_present(),
            ))

        # No publish here: the event loop publishes after dispatching every
        # event, so doing it again meant walking every source twice for each
        # connect and disconnect. The second call only ever produced a no-op
        # diff, which is why it went unnoticed.

    async def _handle_media_event(self, event: MediaEvent):
        """Handle media interaction events (tag tap, floppy insert, etc.)."""
        if event.kind == MediaEventKind.LOAD:
            await self._handle_media_load(event)
        elif event.kind == MediaEventKind.UNLOAD:
            await self._handle_media_unload(event)
        elif event.kind == MediaEventKind.LOADING:
            await self._handle_media_loading(event)

    async def _handle_media_loading(self, event: MediaEvent):
        """Announce a medium that is present but not yet readable.

        Deliberately does not touch the media registry or the plugin state: the
        medium may still turn out to be unreadable, and a half-entry would let
        the rest of the plugin treat it as pairable. It is purely something for
        the panel to show while a slow read is in progress, and is always
        superseded by a LOAD.
        """
        decky.logger.info(f"Media loading on {event.source_id}: {event.media_id}")
        await decky.emit("media_loading", {
            "source_id":   event.source_id,
            "source_type": event.source_type.value,
            "media_id":    event.media_id,
            "drive_kind":  event.payload.get("drive_kind"),
        })

    async def _handle_media_load(self, event: MediaEvent):
        """Handle a new media presentation (tag detected, disk inserted, etc.).

        For NFC sources, this replaces the old _handle_scan logic.
        """
        uid_hex = event.media_id
        uri = event.uri
        is_nfc = event.source_type == SourceType.NFC

        # A key payload is a control message, not a link. Recognised here so
        # that the token never reaches the registry, the panel or an event —
        # everything downstream sees a medium with no URI and a key flag,
        # which is all any of it needs to know.
        key_token = restricted_key.parse_token(uri)
        if key_token is not None:
            uri = None

        # Collision check (Spec §6.2) — scoped to *this* source. Comparing
        # against a single global slot meant a floppy insert looked like an NFC
        # tag collision, and vice versa. Only one medium can occupy one source.
        previous = self._registry.get(event.source_id)
        if previous and previous["media_id"] != uid_hex:
            decky.logger.info(
                f"Multiple media on {event.source_id}: "
                f"{previous['media_id']}, {uid_hex}"
            )
            await decky.emit("multiple_tags", {
                "previous": previous["media_id"],
                "current":  uid_hex,
                "source_type": event.source_type.value,
            })

        # Registry is the source of truth for which media each source holds.
        # A re-emitted LOAD for the *same* medium keeps the category we already
        # know: the panel matches a medium to its row by drive_kind, so a
        # partial payload must never downgrade it to None.
        prior_kind = (
            previous.get("drive_kind")
            if previous and previous["media_id"] == uid_hex
            else None
        )
        # A card holding library games and no payload — an SD card with an
        # EmuDeck install — is not blank media. It is what Decky Links acts on
        # for the library (issue #10), and reporting it as blank played an
        # error sound and offered to pair it on every insert.
        if event.source_type == SourceType.STORAGE:
            self._media_mountpoints[event.source_id] = event.payload.get("mountpoint")
            self._media_games[event.source_id] = {
                "manifest": list(event.payload.get("games") or []),
                "found": list(event.payload.get("found_games") or []),
            }
        library_games = (
            self._library_volumes.get(event.payload.get("mountpoint") or "", 0)
            if not uri and key_token is None and event.source_type == SourceType.STORAGE
            else 0
        )
        # Games on the medium count too, before any of them is in the library:
        # a stick of ROMs is a games medium the moment it is read, not blank.
        games_here = self._media_games.get(event.source_id) or {}
        has_games_on_medium = bool(
            not uri and key_token is None
            and (games_here.get("manifest") or games_here.get("found"))
        )
        self._registry.put(event.source_id, {
            "source_id":   event.source_id,
            "source_type": event.source_type.value,
            "media_id":    uid_hex,
            "uri":         uri,
            "drive_kind":  event.payload.get("drive_kind") or prior_kind,
            "meta":        event.payload.get("tag_meta") if is_nfc else None,
            # The panel labels the row "Key" from this, and never has
            # to be told which token it holds.
            "key":      key_token is not None,
            # Carried on the registry entry too, not just the uri_detected
            # event: get_active_media is the 5s backstop the panel re-syncs
            # from, and without this a dropped event would leave the row
            # showing "Unformatted disk" with no way to act on it.
            "formattable": bool(event.payload.get("formattable")),
            "library_games": library_games or None,
        })

        # current_tag_* remain the NFC-specific view, kept for the existing RPC
        # and UI contract. Non-NFC sources must not clobber them — that is what
        # made a QR code leaving frame clear the tag shown in the panel.
        if is_nfc:
            self.current_tag_uid = uid_hex
            self.current_tag_uri = uri
            self.current_tag_meta = event.payload.get("tag_meta")

        self._set_state(state.after_media_presented(
            self.state, game_running=bool(self.running_game_id)
        ))

        # Audio feedback (Spec §11)
        self._play_sound("scan")

        # Pairing must be handled BEFORE any URI inspection (Spec §7).
        # A blank tag — the normal case when pairing a new card — carries no URI,
        # so deferring this until after the `if not uri: return` guard below made
        # pairing impossible for exactly the tags users want to pair.
        armed_for_this_source = (
            not self.pairing_source_id or self.pairing_source_id == event.source_id
        )
        if (
            self.is_pairing
            and armed_for_this_source
            and self._pairable_source(event.source_id) is not None
        ):
            await decky.emit("media_detected", {
                "uid": uid_hex,
                "source_type": event.source_type.value,
                "source_id": event.source_id,
                "drive_kind": event.payload.get("drive_kind"),
            })
            await self._handle_pairing(uid_hex, source_id=event.source_id)
            return

        # A key, presented. Checked after pairing so that *registering*
        # one still writes — the write path sees an ordinary payload — and
        # before every URI branch below, because a key medium carries no
        # launchable URI and would otherwise be reported as a blank tag.
        if key_token is not None:
            await self._handle_key_medium(event, uid_hex, key_token)
            return

        # Emit media_detected immediately — matches old _handle_scan behavior
        # where the UID appeared in the UI as soon as the card was read.
        await decky.emit("media_detected", {
            "uid": uid_hex,
            "source_type": event.source_type.value,
            "source_id": event.source_id,
            "drive_kind": event.payload.get("drive_kind"),
        })

        # Emit NDEF records if available (NFC-specific)
        if "ndef_records" in event.payload:
            await decky.emit("ndef_detected", {"records": event.payload["ndef_records"]})

        # Emit tag metadata if available
        if event.source_type == SourceType.NFC and self.current_tag_meta:
            await decky.emit("tag_metadata", self.current_tag_meta)

        if library_games or has_games_on_medium:
            decky.logger.info(f"Library media {uid_hex}: {library_games} games")
            await decky.emit("uri_detected", {
                "uri": None,
                "uid": uid_hex,
                "source_id": event.source_id,
                "source_type": event.source_type.value,
                "library": True,
                "games": library_games,
            })
            # What is new on it, and adding what it declares, waits on the
            # library being known — done now if it already is.
            await self._evaluate_media_games()
            self._set_state(state.after_unusable_media(
                self.state, game_running=bool(self.running_game_id)
            ))
            return

        # No URI — play error sound and emit null so frontend clears any stale URI
        if not uri:
            # Distinguish "blank, ready to pair" from "we could not read this at
            # all". Both produce no URI, but only one of them is the user's
            # problem to fix, and a disk that says nothing is indistinguishable
            # from a broken plugin.
            unreadable = bool(event.payload.get("unreadable"))
            decky.logger.info(
                f"{'Unreadable media' if unreadable else 'No URI found on media'} {uid_hex}"
            )
            self._play_sound("error")
            if is_nfc:
                self.current_tag_uri = None
            await decky.emit("uri_detected", {
                "uri":   None,
                "uid":   uid_hex,
                "blank": not unreadable,
                "unreadable": unreadable,
                "error": event.payload.get("error"),
                # Only true when the source found no filesystem at all, which
                # is what the panel gates its Format button on. An unreadable
                # medium that *does* hold a filesystem has data on it.
                "formattable": bool(event.payload.get("formattable")),
            })
            self._set_state(state.after_unusable_media(
                self.state, game_running=bool(self.running_game_id)
            ))
            return

        # Allowlist check (Spec §4) — emit null URI so frontend knows it's blocked
        if not self._validate_uri(uri):
            decky.logger.warning(f"URI blocked by allowlist: {uri}")
            self._play_sound("error")
            self.current_tag_uri = None
            await decky.emit("uri_detected", {"uri": None, "uid": uid_hex, "blocked": True})
            self._set_state(state.after_unusable_media(
                self.state, game_running=bool(self.running_game_id)
            ))
            return

        decky.logger.info(f"URI found on media {uid_hex}: {uri}")

        # Decide whether this medium is about to cause a launch, and claim
        # credit for it, BEFORE emitting uri_detected.
        #
        # The frontend launches Steam URIs in response to that event and calls
        # set_running_game() as soon as RunGame returns. If the origin were
        # recorded after the emit, that call could arrive first, find no pending
        # origin, and attribute the game to nothing — after which removing the
        # tag would silently fail to quit it. Ordering is the whole fix here.
        will_launch = bool(self.settings.get("auto_launch")) and not self.running_game_id
        if will_launch:
            self._registry.claim_launch(event.source_id, uid_hex)
        else:
            # A medium presented while its game is already running. It cannot
            # claim a launch — there is nothing to launch — but if that game
            # belongs to nobody it should belong to this. Covers the tag
            # re-appearing after a reader reconnect, and a game the user
            # started by hand before presenting its tag.
            self._adopt_running_game(self.running_game_id)

        # Emit valid URI once — matches old code where uri_detected fired only with final URI
        await decky.emit("uri_detected", {"uri": uri, "uid": uid_hex})

        # (Pairing is handled at the top of this method, before URI inspection —
        # see the comment there for why it cannot live down here.)

        if not self.settings.get("auto_launch"):
            return

        # Spec §8.1: Do not launch if any game is already running
        if self.running_game_id:
            decky.logger.info(f"Launch blocked: game {self.running_game_id} already running.")
            self._set_state(state.after_launch_blocked(self.state))
            return

        if uri.startswith("steam://"):
            decky.logger.info(f"Steam URI: frontend will handle launch for: {uri}")
        else:
            decky.logger.info(f"Backend launching URI: {uri}")
            await self._launch_uri(uri)

    async def _handle_media_unload(self, event: MediaEvent):
        """Handle media removal (tag removed, disk ejected, etc.).

        Replaces the old _nfc_loop_notify_removal logic.
        """
        removed_uid = event.media_id
        removed_uri = event.uri
        is_nfc = event.source_type == SourceType.NFC

        self._registry.remove(event.source_id)
        self._media_mountpoints.pop(event.source_id, None)
        self._media_games.pop(event.source_id, None)

        # Only the medium that launched the running game may quit it. Without
        # this, ejecting a floppy or moving a QR code out of frame would quit a
        # game that was started by tapping an NFC tag.
        origin = self._registry.launch_origin
        launched_this_game = self._registry.launched_by(event.source_id, removed_uid)

        # Spec §6.3: removal during active game → notify frontend
        if (
            self.state == PluginState.GAME_RUNNING
            and not self.is_pairing
            and launched_this_game
        ):
            # The decision belongs here, next to the launch decision — the
            # backend is the only side that knows which medium started this
            # game. The frontend owns the mechanism (only it has SteamClient),
            # so it is told what to do rather than asked to work it out.
            action = "close" if self.settings.get("auto_close") else "pause"
            decky.logger.info(
                f"Media removed while game {self.running_game_id} active; "
                f"action={action}."
            )
            await decky.emit("card_removed_during_game", {
                "appid": self.running_game_id,
                "uid":   removed_uid,
                "uri":   removed_uri,
                "source_type": event.source_type.value,
                "action": action,
            })
        elif self.state == PluginState.GAME_RUNNING and not self.is_pairing:
            decky.logger.info(
                f"Media {removed_uid} removed from {event.source_id} while game "
                f"{self.running_game_id} is running, but that game was launched by "
                f"{origin} — leaving it alone."
            )
        else:
            decky.logger.info(
                f"Media removed. State={self.state.value}, Pairing={self.is_pairing}"
            )

        # Clear only the view belonging to this source — a storage eject must
        # not blank the NFC tag the panel is showing.
        if is_nfc:
            self.current_tag_uid = None
            self.current_tag_uri = None
            self.current_tag_meta = None
        await decky.emit("media_removed", {
            "source_type": event.source_type.value,
            "source_id": event.source_id,
        })

        self._set_state(state.after_media_removed(
            self.state, any_media_present=self._registry.any_present()
        ))

        # Taking the key away locks the plugin. The registry entry went with
        # the removal above, so the derived lock has already changed by the
        # time this runs — all that is left is to say so.
        await self._sync_lock("key removed")

    # ── URI Validation ─────────────────────────────────────────────────

    def _validate_uri(self, uri: str) -> bool:
        """Whether this URI may be acted on. The rules live in decky_links.uri.

        They moved because this is the plugin's trust boundary and had no
        business needing a Plugin instance — with settings, a key manager and
        six sources — to evaluate a string. This wrapper stays to log the
        reason, which is what tells a blocked card apart from a broken reader.
        """
        ok, reason = uri_rules.validate(uri)
        if not ok:
            decky.logger.warning(f"URI rejected: {reason} ({uri!r})")
        return ok

    def _validate_setting(self, key, value) -> bool:
        """Thin adapter over settings_schema.

        This was a near-verbatim copy of SettingsManager's version, carrying a
        comment that said so. Both now defer to the same table.
        """
        ok, _reason = settings_schema.validate(key, value)
        return ok

    # ── Restricted mode ───────────────────────────────────────────────────────
    #
    # The lock is the plugin's own, and it covers exactly two things: while
    # locked, nothing may write a medium or change a setting, and only a game a
    # medium vouches for may run. It is enforced at the RPC surface rather than
    # by hiding buttons, because the panel is not the only way to reach these —
    # anything with access to the plugin's RPCs is.
    #
    # It used to lean on Steam's Family View for the "which games may run"
    # half. That is gone: Family View is a legacy per-account mode Steam will
    # not let a current account switch on, so the half that depended on it
    # restricted nothing at all on the machines this runs on.

    @property
    def key_registered(self) -> bool:
        """Whether restricted mode is switched on at all.

        Registering a key arms the feature; disabling the key switches it off.
        Nothing else does, which is what keeps the two from disagreeing.
        """
        return bool(self.settings and self.settings.get_restricted("key_hash"))

    def _key_present(self) -> bool:
        """Whether the registered key is on a reader or in a drive right now."""
        return any(
            medium.get("key") and medium.get("authorized")
            for medium in self._registry.all()
        )

    @property
    def locked(self) -> bool:
        """Whether the plugin is locked, derived rather than remembered.

        The key behaves like a key left in a lock: present means unlocked,
        absent means locked. Deriving it is the point — a stored ``locked``
        flag is a second answer to a question the media registry already
        answers, and the two drift the moment anything changes while the
        plugin is not running. A Deck that boots with the key out is locked
        because the key is out, not because a flag on disk says so.
        """
        return self.key_registered and not self._key_present()

    def _refuse_when_locked(self, action: str) -> bool:
        """True when ``action`` must not proceed, having logged why."""
        if self.locked:
            decky.logger.warning(f"{action} refused: locked — present the key")
            return True
        return False

    def _switches_off_the_key(self, source_type: str, key: str, value) -> Optional[str]:
        """Why this settings change would switch off the trigger holding the key.

        A one-way door if it were allowed: switching off the trigger the key
        sits on unloads the medium, so the key reads as absent, so the plugin
        locks — and ``set_source_setting`` is one of the RPCs a locked plugin
        refuses, so the trigger can never be switched back on. The key itself
        cannot help, because the trigger that would read it is off. The only
        way out was editing settings.json in Desktop Mode.

        Refused here rather than made recoverable, because every recovery is a
        hole in the lock: anything that lets a locked plugin re-enable a source
        is something a locked plugin can be talked into doing. Deregistering
        the key releases the trigger, which is the same order the user did it
        in — register, then decide.

        Only ever consulted while unlocked, which is also when the answer is
        knowable: the key is present, so the registry says exactly which
        trigger it is on, and nothing has to be stored alongside the hash.
        """
        if not self.key_registered:
            return None
        holders = [
            medium for medium in self._registry.all()
            if medium.get("key") and medium.get("authorized")
            and medium.get("source_type") == source_type
        ]
        if not holders:
            return None
        if key == "enabled" and value is False:
            return f"{source_type} holds the key"
        if key == "drive_kinds" and isinstance(value, dict):
            for medium in holders:
                kind = medium.get("drive_kind")
                if kind and value.get(kind) is False:
                    return f"the {kind} trigger holds the key"
        return None

    def _restricted_state(self) -> Dict[str, Any]:
        """What the panel is allowed to know about the lock.

        The token hash never appears here. The panel needs to know *that* a key
        exists, to decide what to offer; it never needs its value.
        """
        if not self.settings:
            return {"locked": False, "has_key": False, "label": ""}
        return {
            "locked":   self.locked,
            "has_key":  self.key_registered,
            "label":    self.settings.get_restricted("key_label") or "",
        }

    async def _sync_lock(self, reason: str) -> None:
        """Announce the lock if presenting or removing something changed it.

        Called wherever the derived state could have moved: a medium loading
        or unloading, a key being registered or disabled. It compares against
        what was last announced rather than against a stored lock, so a
        redundant call is free and a missed one is the only way to get out of
        step.
        """
        locked = self.locked
        if locked == self._announced_lock:
            return
        self._announced_lock = locked

        # A pairing armed before the lock came down would otherwise write the
        # next medium presented, which is exactly what the lock is for.
        if locked and self.is_pairing:
            await self.cancel_pairing()

        decky.logger.info(f"Restricted mode {'locked' if locked else 'unlocked'} ({reason})")
        # Its own pair of sounds, and not success.flac, which is what a pairing
        # and a launch already say. The lock is the one event with no screen to
        # look at — the key comes out while the Deck is being handed over — so
        # the sound is the whole notification, and it has to say *which way* it
        # went. A bolt going over falls; a latch springing open rises.
        self._play_sound("lock" if locked else "unlock")

        payload = dict(self._restricted_state())
        payload["reason"] = reason
        await decky.emit("restricted_lock", payload)

    def _adopt_running_game(self, appid) -> bool:
        """Give an unowned running game to a presented medium that names it.

        Auto-close only quits a game for the medium that started it, which is
        right — ejecting a floppy must not close a game a tag launched. But
        attribution is lost by things the user never did: a reader glitch
        drops it, and a running app id that flickers to nothing and back
        clears it. Nothing re-established it, because a launch claim is only
        made while no game is running, so one hiccup after launch disabled
        auto-close until the game exited by hand.

        Run wherever attribution settles — when the frontend reports the
        running game, and when a medium is presented — so the vacancy is
        filled on the next event rather than persisting for the session.

        This also means a game started by hand is adopted by a matching
        medium presented afterwards. That is deliberate: with auto-launch off
        the plugin only opens the game's page and the user presses Play, so
        every launch that way produced no attribution at all and could never
        be closed by lifting the tag that caused it.
        """
        if appid is None or self._registry.launch_origin is not None:
            return False
        target = str(appid)
        for medium in self._registry.all():
            if uri_rules.launch_appid(medium.get("uri")) != target:
                continue
            if self._registry.adopt_launch(medium["source_id"], medium["media_id"]):
                decky.logger.info(
                    f"Game {appid} was unattributed; adopted by "
                    f"{medium['media_id']} on {medium['source_id']}."
                )
                return True
        return False

    def _medium_authorizes(self, appid) -> bool:
        """Whether a presented medium vouches for this running game.

        The kid-mode launch rule, and the reason it needs no allowlist: the
        Deck plays what you hand it. A game qualifies if a medium started it,
        or if a medium naming it is presented right now — the second clause is
        not redundant, because with auto-launch switched off the plugin only
        opens the game's page and the user presses Play themselves, which
        produces a launch with no attribution at all.

        Non-Steam shortcuts compare through ``uri.launch_appid``: the medium
        carries a gameID64 and Steam reports the running app by its app id.
        """
        if self._registry.launch_origin is not None:
            return True
        if appid is None:
            return False
        target = str(appid)
        return any(
            uri_rules.launch_appid(medium.get("uri")) == target
            for medium in self._registry.all()
        )

    async def _handle_key_medium(self, event: MediaEvent, uid_hex: str, token: str):
        """A medium carrying a key payload was presented.

        Presence, not a toggle. Presenting the key unlocks; taking it away
        locks, which is ``_handle_media_unload``'s half. A toggle could be
        knocked out of step with the thing it was toggling — a missed removal,
        a restart, a second reader — and then the panel and the device
        disagreed about whether the Deck was locked. Presence cannot: the
        answer is recomputed from what is physically here.
        """
        stored = self.settings.get_restricted("key_hash") if self.settings else ""
        recognised = restricted_key.matches(token, stored)

        # Recorded on the medium's registry entry, because two later decisions
        # turn on it: the panel labels the row, and pairing refuses to write a
        # game over the key — but only over the one this device actually knows.
        entry = self._registry.get(event.source_id)
        if entry is not None:
            entry["authorized"] = recognised

        await decky.emit("media_detected", {
            "uid": uid_hex,
            "source_type": event.source_type.value,
            "source_id": event.source_id,
            "drive_kind": event.payload.get("drive_kind"),
            "key": True,
        })

        if not recognised:
            # Someone else's key, or ours after it was replaced. Says so rather
            # than failing silently: a key that stopped working is otherwise
            # indistinguishable from a reader that stopped reading.
            decky.logger.warning(f"Unrecognised key presented on {event.source_id}")
            self._play_sound("error")
            await decky.emit("uri_detected", {
                "uri": None, "uid": uid_hex, "key": True, "authorized": False,
                "source_id": event.source_id,
                "source_type": event.source_type.value,
            })
            self._set_state(state.after_unusable_media(
                self.state, game_running=bool(self.running_game_id)
            ))
            return

        await decky.emit("uri_detected", {
            "uri": None, "uid": uid_hex, "key": True, "authorized": True,
            "source_id": event.source_id,
            "source_type": event.source_type.value,
        })
        await self._sync_lock("key presented")

        # Never a launch, and never a reason to forget a running game.
        self._set_state(state.after_unusable_media(
            self.state, game_running=bool(self.running_game_id)
        ))

    # What a registered key is called in the panel. The medium is a physical
    # object the user has to find again, so "USB drive" is worth more than a
    # device node or a UID they have no way to read off it.
    _MEDIUM_LABELS = {
        "floppy":  "floppy disk",
        "optical": "disc",
        "usb":     "USB drive",
        "flash":   "memory card",
    }

    def _drive_kind(self, source_id: Optional[str]) -> Optional[str]:
        """Which category of drive a storage medium is sitting in.

        Sent with pairing results so the panel can name the trigger the way its
        own row does — "USB Storage" rather than the device node the medium
        happens to have this time round.
        """
        entry = self._registry.get(source_id) if source_id else None
        return (entry or {}).get("drive_kind")

    def _medium_label(self, source, source_id: Optional[str]) -> str:
        if source is None:
            return "medium"
        if source.source_type == SourceType.NFC:
            return "NFC tag"
        if source.source_type == SourceType.STORAGE:
            entry = self._registry.get(source_id) if source_id else None
            kind = (entry or {}).get("drive_kind")
            return self._MEDIUM_LABELS.get(kind, "disk")
        return source.source_type.value

    async def _emit_restricted_state(self):
        await decky.emit("restricted_state", self._restricted_state())

    async def _commit_key(self, token: str, source, source_id: Optional[str]):
        """Record a token that is now physically on a medium.

        This is what switches restricted mode on: registering a key arms the
        feature, and from here on the lock follows the key. The device is not
        locked yet — the key is sitting right there, having just been written
        — so the user stays in admin mode until they take it away.
        """
        label = self._medium_label(source, source_id)
        if not self.settings.set_restricted("key_hash", restricted_key.hash_token(token)):
            decky.logger.error("Key could not be written to disk")
            return
        self.settings.set_restricted("key_label", label)
        decky.logger.info(f"Key registered on {label} ({source_id})")

        entry = self._registry.get(source_id) if source_id else None
        if entry is not None:
            # The medium holds a token, not a link. Leaving the registry
            # showing the URI it was just written would put the token in
            # get_active_media, which the panel polls every five seconds.
            entry["uri"] = None
            entry["key"] = True
            entry["authorized"] = True

        await decky.emit("uri_detected", {
            "uri": None, "uid": (entry or {}).get("media_id", ""),
            "key": True, "authorized": True, "paired": True,
            "source_id": source_id,
            "source_type": (entry or {}).get("source_type"),
        })
        await self._sync_lock("key registered")
        await self._emit_restricted_state()

    # ── Pairing Handler ────────────────────────────────────────────────

    @staticmethod
    def _source_owns(source, slot_id: str) -> bool:
        """Whether media under ``slot_id`` belong to ``source``.

        The exact id first. ``owns()`` only for sources that report media under
        ids of their own (storage, one per drive type), and compared with
        ``is True`` so that anything other than a real yes claims nothing.
        """
        if source.source_id == slot_id:
            return True
        try:
            return source.owns(slot_id) is True
        except Exception:
            return False

    def _pairable_source(self, source_id: Optional[str]):
        """Return the registered source with this id, if it can be written to.

        Pairing is no longer NFC-only: a blank floppy is written by asking its
        own source to persist the URI, exactly as a blank tag is.
        """
        if not source_id:
            return None
        for source in self._all_sources():
            if self._source_owns(source, source_id) and source.can_write():
                return source
        return None

    async def _handle_pairing(self, media_id: str, source_id: Optional[str] = None):
        """Write the pairing URI onto the presented medium (Spec §7)."""
        if not self.pairing_uri:
            decky.logger.warning("Pairing triggered but no URI set!")
            self.is_pairing = False
            self.pairing_uri = None
            self.pairing_source_id = None
            return

        # Never write a game over the key. The medium would keep
        # working as a game tag while the registered hash stayed behind,
        # leaving a device that can be locked by a key that no longer exists.
        #
        # Only the *recognised* key, though. A medium carrying a key payload
        # this device does not know — someone else's key, or ours after it was
        # replaced — is just a medium with a stale payload on it, and refusing
        # to pair that left it permanently unusable with no way back.
        entry = self._registry.get(source_id) if source_id else None
        is_our_key = (entry or {}).get("key") and (entry or {}).get("authorized")
        if self._pending_key_token is None and is_our_key:
            decky.logger.warning(f"Refusing to pair over the key on {source_id}")
            self.is_pairing = False
            self.pairing_uri = None
            self.pairing_source_id = None
            await decky.emit("pairing_result", {
                "success": False,
                "uid":     media_id,
                "error":   "This is the key — use another medium",
            })
            return

        source = self._pairable_source(source_id)
        if source is None:
            decky.logger.warning(
                f"Pairing triggered for {source_id} which cannot be written to"
            )
            self.is_pairing = False
            self.pairing_uri = None
            self.pairing_source_id = None
            await decky.emit("pairing_result", {
                "success": False,
                "uid":     media_id,
                "error":   "This trigger source cannot be paired",
            })
            return

        # Atomic state update: exit pairing mode immediately to prevent
        # new media from interfering with the write operation
        pairing_uri = self.pairing_uri
        pairing_title = getattr(self, "pairing_title", "")
        pending_key = self._pending_key_token
        self.is_pairing = False
        self.pairing_uri = None
        self.pairing_source_id = None
        self.pairing_title = ""
        self._pending_key_token = None

        decky.logger.info(f"Pairing: writing {pairing_uri} to {media_id} via {source_id}")
        try:
            success, error_msg = await source.write_uri(media_id, pairing_uri, pairing_title)
            self._play_sound("success" if success else "error")

            if success and pending_key:
                # Committed only now. Recording the hash when the button was
                # pressed would have locked the device to a key that the write
                # then failed to put on any medium.
                await self._commit_key(pending_key, source, source_id)
            elif success:
                # The medium now holds this URI, but nothing will re-read it
                # while it stays put — poll() only reports media on arrival.
                # Without this the panel shows "Url: Empty" until the user
                # lifts and replaces the card, even though pairing succeeded.
                await self._sync_uri_after_pairing(media_id, pairing_uri, source_id)

            await decky.emit("pairing_result", {
                "success": success,
                "uid":     media_id,
                "error":   error_msg,
                "source_type": source.source_type.value,
                "drive_kind": self._drive_kind(source_id),
            })
        except Exception as e:
            decky.logger.error(f"Critical error in pairing handler: {e}")
            await decky.emit("pairing_result", {
                "success": False,
                "uid":     media_id,
                "error":   str(e),
            })

    async def _sync_uri_after_pairing(self, media_id: str, uri: str, source_id: Optional[str]):
        """Reflect a freshly-written URI in plugin state and tell the frontend.

        Emits ``uri_detected`` with ``paired: True``. The flag matters: the
        frontend launches on that event, and pairing a card must not also start
        the game — it would yank the user out of whatever they were doing right
        after they pressed a button that only promised to write a tag.
        """
        source = self._pairable_source(source_id)
        is_nfc = source is not None and source.source_type == SourceType.NFC

        # Keep the registry and the source's own view consistent, so the RPC
        # poll fallback and any later reads agree with what the panel shows.
        entry = self._registry.get(source_id) if source_id else None
        if entry is None and is_nfc:
            entry = self._registry.first_of_type("nfc")
        if entry is not None:
            entry["uri"] = uri
            # It holds a game now. Leaving the flags behind kept the row
            # reading "Key" over a medium that had just been paired to
            # something else, until it was removed and presented again.
            entry["key"] = False
            entry["authorized"] = False

        # current_tag_* is the NFC-only view the write path reads back from
        # (write_tag needs the UID of the tag on the reader); pairing a floppy
        # must not overwrite what the reader is holding.
        if is_nfc:
            self.current_tag_uri = uri
            if self.nfc_source is not None:
                self.nfc_source.current_tag_uri = uri

        decky.logger.info(f"Pairing wrote {uri} to {media_id}; syncing UI state")
        # source_id/source_type let the panel address the medium directly
        # instead of guessing from media_id, which matters once more than one
        # trigger is holding media at the same time.
        await decky.emit("uri_detected", {
            "uri":    uri,
            "uid":    media_id,
            "paired": True,
            "source_id": source_id or (entry or {}).get("source_id"),
            "source_type": (entry or {}).get("source_type"),
        })

    # ── Launch ─────────────────────────────────────────────────────────

    async def _launch_uri(self, uri):
        """Launch a URI via the system handler (xdg-open)."""
        # Defensive validation: ensure URI is safe before passing to subprocess
        if not self._validate_uri(uri):
            decky.logger.error(f"Attempted to launch invalid URI: {uri}")
            return
        
        decky.logger.info(f"Launching URI via xdg-open: {uri}")
        try:
            self._spawn(["xdg-open", uri])
        except Exception as e:
            decky.logger.error(f"Launch failed: {e}")

    # --- Child processes ---

    def _spawn(self, argv, env=None):
        """Start a fire-and-forget child, reaping any that have finished.

        Nothing ever waited on these, so each one stayed a zombie in the
        process table for the life of the plugin — and _play_sound runs on
        every single scan, so it accumulated one per tap indefinitely.

        We do not want to block on them either: the point is that a sound or a
        launch happens alongside the plugin, not in front of it. So sweep the
        previous ones on the way past, which is enough because spawning is the
        only thing that creates the debt.
        """
        self._children = [p for p in getattr(self, "_children", []) if p.poll() is None]
        # start_new_session detaches the child from our process group, so a
        # signal sent to the plugin does not also kill the game the user just
        # launched.
        proc = subprocess.Popen(argv, shell=False, env=env, start_new_session=True)
        self._children.append(proc)
        return proc

    # --- Audio ---

    def _play_sound(self, name):
        """Ask the frontend to play a sound. Names only — never a path.

        Playback used to happen here, through ``paplay``. Measured on a Deck,
        that costs ~512ms of fixed overhead (process spawn plus a PulseAudio
        handshake) before a 10ms file is audible, and the figure does not move
        with file length — so the scan sound landed about half a second after
        the tag touched the reader. The same clip through an HTMLAudioElement
        in the Steam UI plays in 0.3ms once preloaded.

        So the decision stays here, where the state machine is, and only the
        speaker moves. The allowlist stays too: it is now the set of logical
        names the frontend will resolve, and an unknown one is refused at both
        ends rather than turning into a fetch for an arbitrary path.

        Fire-and-forget by design — every caller is mid-way through handling a
        medium, and none of them should wait on a chime. Desktop Mode loses
        sounds along with the rest of the UI, which Spec §13 already lists as a
        non-goal.
        """
        if name not in ALLOWED_SOUNDS:
            decky.logger.warning(f"Refusing unknown sound: {name}")
            return
        try:
            asyncio.get_running_loop().create_task(
                decky.emit("play_sound", {"sound": name})
            )
        except RuntimeError:
            # No running loop: a synchronous caller outside the event loop,
            # which today means a test. Silence is the right answer.
            decky.logger.debug(f"No event loop for sound {name}")

    # -----------------------------------------------------------
    # Callable methods (called from JS frontend)
    # -----------------------------------------------------------

    async def get_settings(self):
        return self.settings.settings

    async def set_setting(self, key, value):
        """Update a top-level or NFC setting. False means it did not stick.

        Returning True unconditionally meant a settings file that could not be
        written — no permission, disk full — still reported success, so the
        panel showed the new value and the old one came back on restart.
        """
        if self._refuse_when_locked(f"set_setting({key!r})"):
            return False
        ok, reason = settings_schema.validate(key, value)
        if not ok:
            decky.logger.warning(f"Rejected setting update: {reason} (got {value!r})")
            return False
        value = settings_schema.coerce(key, value)

        if not self.settings.set(key, value):
            decky.logger.error(f"Setting {key!r} could not be written to disk")
            return False
        if key in ("device_path", "baudrate", "reader_type") and self.nfc_source:
            self.nfc_source._reader = None  # force reconnect on next poll
        return True

    async def start_pairing(self, uri, source_id: Optional[str] = None, title: str = ""):
        """Arm pairing. With `source_id`, only that trigger may be written.

        The panel offers a Pair button per trigger, so it says which one it
        means. Without a target, any writable source wins — the game-page
        link button arms everything and lets the user choose by presenting a
        medium.

        `title` is the game's name. The frontend already has it — every Pair
        button is rendered next to the label it would write — and recording it
        on the medium means a disk says what it is without resolving an app id
        against Steam. Sources that cannot store it ignore it.
        """
        if self._refuse_when_locked("start_pairing"):
            return False
        if not self._validate_uri(uri):
            decky.logger.warning(f"Pairing URI rejected by allowlist: {uri}")
            return False
        return self._arm_pairing(uri, source_id, title)

    def _arm_pairing(self, uri, source_id: Optional[str], title: str = "") -> bool:
        """Arm the pairing state machine for ``uri``.

        Shared with key-key registration, which writes a payload the
        allowlist deliberately does not admit — a control token is not
        something a tapped card may launch, so it cannot pass the same check
        the launch path uses. The two callers differ only in what they check
        before arming; everything after that is identical.
        """
        if source_id and self._pairable_source(source_id) is None:
            decky.logger.warning(f"Pairing target {source_id!r} cannot be written to")
            return False
        decky.logger.info(
            f"UI requested pairing for URI: {uri}"
            + (f" on {source_id}" if source_id else " on any trigger")
        )
        # Every arm starts clean. A key token left over from a registration that
        # was cancelled or superseded would be committed by whichever pairing
        # succeeded next — registering a key whose token is on no medium at all,
        # which locks the device with a key that cannot exist. register_key sets
        # it immediately after this returns.
        self._pending_key_token = None
        self.is_pairing  = True
        self.pairing_uri = uri
        self.pairing_source_id = source_id
        self.pairing_title = title if isinstance(title, str) else ""
        # Re-arm every source so media already in place — a card resting on the
        # reader, a disk already in the drive — is picked up on the next poll,
        # instead of requiring the user to remove and re-present it.
        for source in self._all_sources():
            try:
                source.rearm()
            except Exception as e:
                decky.logger.warning(f"rearm failed for {source.source_id}: {e}")
        return True

    async def cancel_pairing(self):
        self.is_pairing  = False
        self.pairing_uri = None
        self.pairing_source_id = None
        self.pairing_title = ""
        # Including the pending key token, or a cancelled registration would be
        # committed by the *next* pairing to succeed — see _arm_pairing.
        self._pending_key_token = None
        return True

    async def get_reader_status(self):
        # Polled twice a second by the frontend, and reached before _main()
        # finishes (or at all, if _main raised), so it must never throw —
        # an exception here becomes a steady stream of RPC errors.
        reader = self.nfc_source.reader if self.nfc_source else None
        return {
            "connected": reader is not None,
            "path":      self.settings.get("device_path") if self.settings else None,
            "source_type": SourceType.NFC.value,
        }

    # get_tag_status is gone. It reported one global slot — whichever source
    # presented media last — which is the model E5 removed from the frontend;
    # get_active_media reports every source separately and is what the panel
    # asks for. The 100ms cache existed because the frontend polled this twice
    # a second; nothing has called it since that poll moved to the 5s tick.

    async def simulate_tag(self, uid: bytes, uri: Optional[str] = None):
        """Forge a media detection, for testing and debugging.

        Emits the same events as a real scan without touching hardware, which
        makes it a working forgery path: anything that can reach the RPC surface
        can make the panel believe a paired tag was presented. No frontend caller
        remains, so it is now gated behind DECKY_LINKS_DEBUG rather than exposed
        unconditionally in a build users install.

        Set the variable in the plugin's environment to re-enable it.
        """
        if not os.environ.get("DECKY_LINKS_DEBUG"):
            decky.logger.warning(
                "simulate_tag refused: set DECKY_LINKS_DEBUG to enable debug RPCs"
            )
            return False
        # Even with debug RPCs on. This forges a media detection, so leaving it
        # open while locked would make the lock togglable by anything that can
        # call it — including with a forged key payload.
        if self._refuse_when_locked("simulate_tag"):
            return False

        uid_hex = uid.hex().upper()
        self.current_tag_uid = uid_hex
        self.current_tag_uri = uri
        # Classification needs a live reader; without one this is still a useful
        # debug helper, just without metadata.
        if uid and self.nfc_source and self.nfc_source.reader:
            try:
                self.current_tag_meta = self.nfc_source._classify_tag(uid)
            except Exception as e:
                decky.logger.warning(f"simulate_tag: classification failed: {e}")
                self.current_tag_meta = None
        else:
            self.current_tag_meta = None
        await decky.emit("media_detected", {"uid": uid_hex})
        await decky.emit("uri_detected", {"uri": uri, "uid": uid_hex})
        return True

    async def format_media(self, media_id: str):
        """Format a disk that carries no filesystem. Destroys its contents.

        Offered only for media the storage source reported with
        ``formattable`` — meaning blkid found nothing on it, so there is
        nothing on it to lose. `StorageSource.format_media` re-checks that and
        every other guard rather than trusting this call, because the disk can
        be swapped between the panel drawing the button and the user pressing
        it.
        """
        if self._refuse_when_locked("format_media"):
            return {"success": False, "error": "Decky Links is locked"}
        source = self.storage_source
        if source is None:
            return {"success": False, "error": "storage source not available"}

        success, error = await source.format_media(media_id)
        if success:
            decky.logger.info(f"Formatted {media_id}")
        else:
            decky.logger.warning(f"Refused to format {media_id}: {error}")
        return {"success": success, "error": error}

    async def get_health(self):
        """Counters the panel shows when something went wrong internally.

        The backstop for `plugin_health`: a drop that happened before the panel
        opened has no event to have missed, so the count has to be askable.
        """
        return self._health()

    async def get_tag_metadata(self, uid: Optional[str] = None):
        """Return classification info for a tag.

        If ``uid`` is ``None`` the currently-present tag is used; otherwise the
        provided hexadecimal UID string is interpreted.  The return value is a
        dict produced by :meth:`_classify_tag`.
        """
        # convert hex string to bytes if necessary
        if uid and isinstance(uid, str):
            try:
                uid_bytes = bytes.fromhex(uid)
            except ValueError:
                return {"error": "invalid uid"}
        else:
            uid_bytes = None

        if uid_bytes is None:
            # use currently-present UID if any
            if not self.current_tag_uid:
                return {}
            uid_bytes = bytes.fromhex(self.current_tag_uid)

        try:
            return self.nfc_source._classify_tag(uid_bytes)
        except Exception as e:
            return {"error": str(e)}

    async def get_reader_diagnostics(self):
        """Return low-level diagnostics about the connected reader."""
        reader = self.nfc_source.reader if self.nfc_source else None
        info = {"connected": reader is not None}
        if reader:
            try:
                info["firmware"] = reader.firmware_version()
            except Exception as e:
                info["error"] = str(e)
        return info

    async def get_state(self):
        """Return current plugin state string (for frontend debugging / tests)."""
        return self.state.value

    # --- Mifare Classic keys and sectors ---
    #
    # Thin delegations: these need a key manager and a reader, not the state
    # machine or the media registry, so the bodies live in
    # decky_links.nfc_rpcs. The names here are the RPC surface.

    async def set_tag_key(self, uid: str, key_a: str, key_b: str):
        if self._refuse_when_locked("set_tag_key"):
            return False
        return await nfc_rpcs.set_tag_key(decky, self.key_manager, uid, key_a, key_b)

    async def get_tag_key(self, uid: str):
        return await nfc_rpcs.get_tag_key(decky, self.key_manager, uid)

    async def list_tag_keys(self):
        return await nfc_rpcs.list_tag_keys(decky, self.key_manager)

    async def get_sector_info(self, uid: Optional[str] = None):
        return await nfc_rpcs.get_sector_info(
            decky, self.key_manager, self.nfc_source, uid,
            current_uid=self.current_tag_uid,
        )

    async def lock_sector(self, uid: str, sector: int, key_a: str, key_b: str):
        if self._refuse_when_locked("lock_sector"):
            return False
        return await nfc_rpcs.lock_sector(
            decky, self.key_manager, self.nfc_source, uid, sector, key_a, key_b
        )

    async def set_running_game(self, appid):
        """
        Called by the frontend when game state changes (Spec §9).
        Frontend is the authoritative source via Router.MainRunningApp.

        On game start  : advances state to GAME_RUNNING.
        On game exit   : transitions back to READY (Spec §6.4).
                         Does NOT clear current_tag_uid here — physical removal
                         handles that — ensuring no auto-relaunch if card
                         is still present (Spec §6.5).
        """
        prev = self.running_game_id
        self.running_game_id = appid
        decky.logger.info(f"Running game updated: {prev} → {appid}")

        if appid:
            # Attribute the game to whichever medium triggered the launch, so
            # _handle_media_unload only quits it for that medium. A launch the
            # user started by hand has no pending origin and is attributed to
            # nothing, which correctly means no medium can quit it.
            #
            # Only a *new* origin, or a genuinely different game, may change the
            # attribution. The frontend reports the running game repeatedly —
            # "Running game updated: 400 → 400" a second after the launch — and
            # unconditionally taking the (now empty) pending origin wiped the
            # attribution immediately after setting it. Auto-close then refused
            # to quit anything, because every game had been "launched by None".
            self._registry.confirm_launch(appid, prev)
            # Attribution settles here, so this is where a vacancy has to be
            # filled. Without it, an app id that flickers to nothing and back
            # — an ordinary launcher or Proton prefix, seen from the
            # frontend's poll — leaves the game owned by nobody for the rest
            # of the session, and lifting the tag that started it does
            # nothing.
            self._adopt_running_game(appid)
            if self._registry.launch_origin:
                decky.logger.info(
                    f"Game {appid} attributed to {self._registry.launch_origin}"
                )
            self._set_state(PluginState.GAME_RUNNING)

            # Restricted mode's launch rule. Checked here rather than in the frontend
            # because this is where attribution is settled — and only on a
            # game *starting*, so locking the plugin mid-session never kills
            # the game already being played.
            if self.locked and prev != appid and not self._medium_authorizes(appid):
                decky.logger.info(
                    f"Restricted mode: game {appid} started without a medium — restricted."
                )
                await decky.emit("restricted_game", {"appid": appid})
        else:
            self._registry.clear_launch()
            self._set_state(state.after_game_exited(
                self.state, any_media_present=self._registry.any_present()
            ))

        return True

    # --- Printable cards ---
    #
    # Thin delegations: the rendering has nothing to do with the state
    # machine, the sources or the reader, so it lives in decky_links.card_rpcs
    # as plain functions. These stay because the names are the RPC surface the
    # frontend calls.

    def _card_output_dir(self) -> str:
        return card_rpcs.output_dir(decky)

    def _card_owner(self):
        return card_rpcs.owner(decky)

    async def get_qr_preview(self, uri: str, module_px: int = 6):
        return await card_rpcs.qr_preview(decky, uri, module_px)

    async def save_game_card(self, uri: str, title: str = "", appid: str = ""):
        return await card_rpcs.save_card(decky, PRINT_DPI, uri, title, appid)

    # --- Restricted mode ---

    async def get_restricted_state(self):
        """The lock, as much of it as the panel is allowed to see."""
        return self._restricted_state()

    async def register_key(self, source_id: Optional[str] = None):
        """Arm pairing to write a freshly minted key token onto a medium.

        Deliberately the ordinary pairing flow: the user presents the medium
        they want to use, on the trigger they want to use it on, and the write
        goes through the same source method a game pairing does. A key is
        therefore anything this plugin can already write — tag, floppy, USB
        stick — with no per-source support to add.

        Registering replaces any previous key, but only once the new one is
        physically written (see ``_commit_key``).
        """
        if self._refuse_when_locked("register_key"):
            return False
        token = restricted_key.mint_token()
        if not self._arm_pairing(
            restricted_key.uri_for(token), source_id, title="Decky Links key"
        ):
            return False
        self._pending_key_token = token
        return True

    async def disable_key(self):
        """Switch restricted mode off, and wipe the key from its medium.

        Both halves, because either alone leaves something misleading behind:
        a medium still carrying a token this device has forgotten reads as
        "Unknown key" forever, and a registered hash with no medium is a lock
        with no key. Erasing needs the medium present — which it is, since
        being unlocked is what having it present *means*.

        Refused while locked, so the way to switch the feature off runs
        through the key rather than around it.
        """
        if self._refuse_when_locked("disable_key"):
            return False
        self._pending_key_token = None

        # Wipe the medium first. If it fails the key stays registered, so the
        # user is told rather than left with a disabled feature and a stick
        # that still looks like a key.
        erased, error = await self._erase_key_medium()
        if not erased:
            decky.logger.warning(f"Key not disabled: could not erase the medium — {error}")
            return False

        ok = self.settings.set_restricted("key_hash", "")
        self.settings.set_restricted("key_label", "")
        decky.logger.info("Key disabled and erased; restricted mode off")
        await self._sync_lock("key disabled")
        await self._emit_restricted_state()
        return ok

    async def _erase_key_medium(self):
        """Remove the key payload from whichever medium is carrying it."""
        for medium in self._registry.all():
            if not (medium.get("key") and medium.get("authorized")):
                continue
            source = self._pairable_source(medium.get("source_id"))
            if source is None:
                return False, "the trigger holding the key cannot be written to"
            success, error = await source.erase(medium["media_id"])
            if not success:
                return False, error
            medium["key"] = False
            medium["authorized"] = False
            medium["uri"] = None
            await decky.emit("uri_detected", {
                "uri": None, "uid": medium["media_id"], "blank": True,
                "source_id": medium.get("source_id"),
                "source_type": medium.get("source_type"),
            })
            return True, None
        return False, "the key is not present"

    async def list_themes(self):
        """Every theme installed, for the panel's picker.

        Not refused while locked. Nothing here writes, and the contents are
        files the user put in their own Documents folder — a locked device
        gives nothing away by admitting they exist.
        """
        return theme_files.list_themes()

    async def read_theme(self, theme_id: str):
        """One theme's markup and manifest, or None if there is no such theme."""
        return theme_files.read_theme(theme_id)

    async def read_theme_asset(self, theme_id: str, name: str):
        """One file from a theme's sounds folder, base64 encoded.

        Base64 over the RPC channel because only the plugin's own dist/ is
        served over HTTP, and a theme in Documents is not in it.
        """
        return theme_files.read_asset(theme_id, name)

    async def get_active_media(self):
        """Return every medium currently presented, across all sources.

        The only view of presented media. It replaced `get_tag_status`, which
        reported a single global slot that whichever source fired last
        overwrote — a tag and a disk could not both be present.
        """
        return self._registry.all()

    # --- Removable media in the library (issue #10) ---
    #
    # None of these refuse while locked. Hiding a shortcut is presentation —
    # anyone can unhide it from Steam's Hidden collection — and the launch rule,
    # not the library, is what restricted mode enforces. A card inserted while
    # locked should still bring its games back.

    async def get_media_volumes(self):
        """Removable volumes mounted right now."""
        return await asyncio.to_thread(media_paths.mounted_volumes)

    async def get_media_availability(self, shortcuts):
        """For each shortcut that needs removable media, whether it is attached.

        ``shortcuts`` is ``[{appid, exe, dir, opts}]`` as the frontend read them
        from Steam. Shortcuts needing no removable volume are omitted from the
        reply. Bounded, because this stats paths as root on the frontend's say.
        """
        if not isinstance(shortcuts, list) or len(shortcuts) > settings_schema.MAX_HIDDEN_APPS:
            return {}
        clean = []
        for sc in shortcuts:
            if not isinstance(sc, dict):
                continue
            appid = sc.get("appid")
            if not isinstance(appid, int) or isinstance(appid, bool):
                continue
            fields = {k: sc.get(k) if isinstance(sc.get(k), str) else "" for k in ("exe", "dir", "opts")}
            if any(len(v) > 8192 for v in fields.values()):
                continue
            clean.append({"appid": appid, **fields})
        kinds = self.settings.get_volume_kinds()
        result = await asyncio.to_thread(
            media_paths.availability,
            clean,
            in_scope=lambda v: self._kind_in_scope(kinds.get(v)),
        )
        counts: Dict[str, int] = {}
        for info in result.values():
            for volume in info["volumes"]:
                counts[volume] = counts.get(volume, 0) + 1
        self._library_volumes = counts
        # What the library already holds, and how this Deck launches each
        # system — both read off the shortcuts the frontend just sent.
        self._shortcut_text = "\n".join(
            f"{sc['exe']}\n{sc['opts']}" for sc in clean
        )
        self._learned_launchers = launchers.learn(clean)
        await self._evaluate_media_games()
        return result

    def _in_library(self, full_path: str) -> bool:
        return full_path in self._added_game_paths or (
            self._shortcut_text is not None and full_path in self._shortcut_text
        )

    def _launcher_dir(self) -> Optional[str]:
        home = getattr(decky, "DECKY_USER_HOME", None) or "/home/deck"
        return launchers.emudeck_launchers(self._last_volumes or [], home)

    def _shortcuts_for(self, mountpoint: str, games) -> List[Dict[str, str]]:
        """Concrete shortcuts for games not yet in the library, where this Deck
        can launch them. A game whose system has no launcher here is left out —
        a shortcut that does not launch is worse than none."""
        launcher_dir = self._launcher_dir()
        out = []
        for game in games:
            full = os.path.join(mountpoint, game["path"])
            if self._in_library(full):
                continue
            template = launchers.resolve(game["system"], self._learned_launchers, launcher_dir)
            if template is None:
                continue
            art = {k: os.path.join(mountpoint, game[k]) if game.get(k) else "" for k in ("image", "icon")}
            out.append({
                "title": game["title"], "system": game["system"], "path": full,
                **art, "start": game.get("start", ""),
                **launchers.fill(template, full),
            })
        return out

    async def _request_shortcuts(self, source_id: str, shortcuts) -> None:
        """Ask the frontend to create these shortcuts. Only it can reach Steam."""
        if not shortcuts:
            return
        home = getattr(decky, "DECKY_USER_HOME", None) or "/home/deck"
        for sc in shortcuts:
            self._added_game_paths.add(sc["path"])
            for key in ("image", "icon"):
                if sc.get(key):
                    self._art_paths.add(sc[key])
            # DOSBox Pure straight into the game rather than its menu.
            if sc.get("start") and dosbox_pure.uses_dosbox_pure(f"{sc['exe']} {sc['opts']}"):
                uid, gid = self._user_ids()
                if await asyncio.to_thread(dosbox_pure.set_autoboot, sc["path"], sc["start"], home, uid, gid):
                    decky.logger.info(f"DOSBox Pure will start {sc['start']} for {sc['title']}")
        mountpoint = self._media_mountpoints.get(source_id) or ""
        label = self._volume_labels.get(mountpoint) or os.path.basename(mountpoint)
        decky.logger.info(f"Adding {len(shortcuts)} games from {label}")
        await decky.emit("add_shortcuts", {
            "source_id": source_id,
            "label": label,
            "games": [
                {k: sc.get(k, "") for k in ("title", "system", "exe", "dir", "opts", "image", "icon")}
                for sc in shortcuts
            ],
        })

    @staticmethod
    def _user_ids() -> Tuple[int, int]:
        """The session user's uid and gid, for files written on their behalf."""
        try:
            account = pwd.getpwnam(os.environ.get("DECKY_USER") or "deck")
            return account.pw_uid, account.pw_gid
        except KeyError:
            return -1, -1

    async def get_game_art(self, path: str):
        """The artwork for a game being added, as {data: base64, mime}, or None.

        Only images the plugin itself named in an add_shortcuts event — this
        reads files as root on the frontend's say, so it reads nothing else.
        """
        if not isinstance(path, str) or path not in self._art_paths:
            return None

        def read():
            # "…/bn10b.zip#BATT.GIF": a picture inside the game's zip.
            archive, _, member = path.rpartition("#")
            if member and archive.lower().endswith((".zip", ".dosz")) and os.path.isfile(archive):
                with zipfile.ZipFile(archive) as z:
                    info = z.getinfo(member)
                    if info.file_size > game_meta.MAX_IMAGE_BYTES:
                        return None
                    return z.read(info)
            if os.path.getsize(path) > game_meta.MAX_IMAGE_BYTES:
                return None
            with open(path, "rb") as f:
                return f.read()

        try:
            data = await asyncio.to_thread(read)
        except (OSError, KeyError, zipfile.BadZipFile):
            return None
        if not data:
            return None
        mime = {
            ".png": "image/png", ".gif": "image/gif", ".bmp": "image/bmp", ".ico": "image/x-icon",
        }.get(os.path.splitext(path)[1].lower(), "image/jpeg")
        return {"data": base64.b64encode(data).decode("ascii"), "mime": mime}

    async def _evaluate_media_games(self):
        """Bring each storage medium's games up to date with the library.

        Run after every availability check, and when a medium is read. For each
        medium: how many of its games the library holds; the games it declares
        that are not there yet, which are added; and the games found on it by
        scanning that are not there yet, which are offered (issue #10).

        Covers a card read before the library was known — at boot, the
        storage source reads it before the frontend's first check — which
        nothing would otherwise revisit until it was reinserted.
        """
        for medium in self._registry.all():
            if medium.get("source_type") != SourceType.STORAGE.value or medium.get("key"):
                continue
            slot = medium["source_id"]
            mountpoint = self._media_mountpoints.get(slot)
            if not mountpoint:
                continue
            library_games = self._library_volumes.get(mountpoint, 0)
            new_games = medium.get("new_games") or 0
            if self._shortcut_text is not None:
                games = self._media_games.get(slot) or {"manifest": [], "found": []}
                await self._request_shortcuts(slot, self._shortcuts_for(mountpoint, games["manifest"]))
                new_games = len(self._shortcuts_for(mountpoint, games["found"]))
            if medium.get("uri"):
                continue
            if (
                library_games == (medium.get("library_games") or 0)
                and new_games == (medium.get("new_games") or 0)
            ):
                continue
            self._registry.put(slot, {
                **medium, "library_games": library_games or None, "new_games": new_games or None,
            })
            decky.logger.info(
                f"Library media {medium['media_id']}: {library_games} games, {new_games} new"
            )
            await decky.emit("uri_detected", {
                "uri": None,
                "uid": medium["media_id"],
                "source_id": slot,
                "source_type": medium["source_type"],
                "library": True,
                "games": library_games,
                "new_games": new_games,
            })

    async def add_media_games(self, source_id: str):
        """Add the games found on a medium, and list them in its manifest.

        The user's answer to "N new games" (issue #10). The manifest is written
        first, so the medium describes itself from now on: in another Deck its
        games are added without being scanned or asked. A medium that cannot be
        written — optical, write-protected — still gets its games added here.
        Refused while locked: it writes to the medium.
        """
        if self._refuse_when_locked("add_media_games"):
            return 0
        medium = self._registry.get(source_id) if isinstance(source_id, str) else None
        games = self._media_games.get(source_id) if medium else None
        mountpoint = self._media_mountpoints.get(source_id)
        if not medium or not games or not mountpoint:
            return 0
        found = games["found"]
        shortcuts = self._shortcuts_for(mountpoint, found)
        if not shortcuts:
            return 0

        source = self._pairable_source(source_id)
        if source is not None and hasattr(source, "write_games"):
            ok, error = await source.write_games(medium["media_id"], found)
            if ok:
                games["manifest"], games["found"] = found, []
            else:
                decky.logger.warning(f"Could not list games on {medium['media_id']}: {error}")

        await self._request_shortcuts(source_id, shortcuts)
        await self._evaluate_media_games()
        return len(shortcuts)

    async def get_hidden_by_plugin(self):
        """App ids the plugin hid and has not yet unhidden."""
        return self.settings.get_hidden_by_plugin()

    async def set_hidden_by_plugin(self, appids):
        """Replace that list. False when the value was refused or not written."""
        return self.settings.set_hidden_by_plugin(appids)

    async def get_launch_origin(self):
        """Return the medium credited with launching the running game, if any."""
        return self._registry.launch_origin

    async def get_source_statuses(self):
        """Return status for all registered sources."""
        if not self.source_manager:
            return []
        result = []
        for source in self.source_manager.sources:
            entry = {
                "source_id": source.source_id,
                "source_type": source.source_type.value,
                # The row tracks the hardware, not the media: ejecting a floppy
                # does not unplug the drive, and greying the whole source out
                # the moment a disk comes out reads as a fault.
                "active": source.has_drive(),
                "has_media": source.has_media(),
                # Whether media on this source can be written to. The game-page
                # link button uses this to decide if pairing is possible at all,
                # instead of asking specifically about the NFC reader.
                "can_pair": source.can_write(),
                "enabled": source.is_enabled(),
                # Why the hardware is not working, when it is not. The panel
                # drew "Not connected" for every cause alike, so a reader whose
                # port was held by a stale backend was indistinguishable from
                # one that had been unplugged — and only one of those is fixed
                # by plugging it back in. None when the source is healthy.
                "error": source.last_error(),
            }
            # Storage is one source covering several kinds of drive, and the
            # panel shows a row per kind — so it needs presence per kind, not
            # just "some drive is attached". Part of the MediaSource contract:
            # this used to be a hasattr probe into the subclass, with the
            # enablement half recomputed here from the source's own settings
            # and an imported copy of its defaults.
            sub_devices = source.sub_devices()
            if sub_devices:
                entry["drive_kinds"] = sub_devices
            result.append(entry)
        return result

    async def set_source_setting(self, source_type: str, key: str, value):
        """Update a per-source setting.

        Validated by settings_schema, the same table that governs set_setting
        and the on-disk loader. This path used to check the *type* of a value
        and nothing else, which is how broker_port accepted 70000, serial
        `port` accepted any string at all — bypassing the /dev/ rule the
        equivalent NFC setting was held to — and watch_dir accepted "/",
        pointing a root process's directory scanner at the filesystem root.
        """
        if self._refuse_when_locked(f"set_source_setting({source_type}.{key})"):
            return False
        if source_type not in settings_schema.SOURCE_TYPES:
            decky.logger.warning(f"set_source_setting: unknown source_type {source_type!r}")
            return False

        ok, reason = settings_schema.validate(key, value, source_type=source_type)
        if not ok:
            decky.logger.warning(f"set_source_setting: rejected {source_type}.{key} — {reason}")
            return False
        value = settings_schema.coerce(key, value, source_type=source_type)

        conflict = self._switches_off_the_key(source_type, key, value)
        if conflict:
            decky.logger.warning(f"set_source_setting refused: {conflict}")
            return False

        sources = self.settings.settings.setdefault("sources", {})
        sources.setdefault(source_type, {})[key] = value

        # MQTT will not start without a shared secret, and the panel has no
        # field to type one into — so switching it on would silently do
        # nothing. Mint a strong one instead of asking the user to invent it,
        # and log it so it can be copied to whatever publishes to the topic.
        if source_type == "mqtt" and key == "enabled" and value:
            if not sources["mqtt"].get("secret"):
                secret = secrets.token_urlsafe(24)
                sources["mqtt"]["secret"] = secret
                decky.logger.info(
                    f"MQTT enabled with no shared secret; generated one. "
                    f"Publishers must include it as a 'secret' field in every "
                    f"message: {secret}"
                )

        if not self.settings.save():
            decky.logger.error(
                f"set_source_setting: {source_type}.{key} could not be written to disk"
            )
            return False
        decky.logger.info(f"Source setting updated: {source_type}.{key} = {value!r}")

        # Switching a category on has to pick up media that is already sitting
        # in the drive. udev fired when it went in, we declined it because the
        # category was off, and udev will not fire again.
        if source_type == "storage" and self.storage_source is not None:
            try:
                await self.storage_source.rescan()
            except Exception as e:
                decky.logger.warning(f"set_source_setting: rescan failed: {e}")

        await self._publish_statuses(force=True)
        return True

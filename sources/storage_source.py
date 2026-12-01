"""Storage media source — USB, SD card, and optical disc support.

Uses pyudev to listen for Linux kernel udev events on block devices.
When a block device is added, we look for (or create) a mount point,
read ``decky-links.json`` from the filesystem root, and emit a LOAD event.
When the device is removed we emit an UNLOAD event and clean up any
temporary mounts we created.

Gracefully degrades on non-Linux platforms (macOS, Windows) where pyudev
is not available — ``start()`` returns False and the source stays inactive.
"""

import asyncio
import errno
import json
import os
import stat
import subprocess
import pwd
import re
import tempfile
import time
import traceback
from collections import deque
from typing import Any, Dict, List, Optional, Tuple

from sources.base import (
    MediaEvent,
    MediaEventKind,
    MediaSource,
    PluginEvent,
    SourceType,
)

PAYLOAD_FILENAME = "decky-links.json"

from decky_links import manifest as manifest_format
from decky_links import game_meta, rom_scan

# The one mount failure that means "there is no filesystem here". Compared
# against, not just displayed, so it is a constant rather than a literal: it is
# what tells a blank disk apart from one holding data in a filesystem we do not
# mount, and only the former may be offered for formatting.
UNFORMATTED_ERROR = "Unformatted disk"

# What we format to. FAT is the only filesystem every machine likely to read
# one of these disks can also write, which is the entire point of putting a
# link on removable media.
_MKFS_COMMAND = "mkfs.vfat"
_FORMAT_TIMEOUT_SECONDS = 120

# A floppy drive seeks for several seconds before it admits defeat on an
# unformatted disk, so this has to be generous. Every call using it runs in a
# worker thread — blocking the event loop for this long stalls the whole plugin.
MOUNT_TIMEOUT_SECONDS = 20

# Temp mountpoints we create. Also the marker used to identify — and reap —
# mounts stranded by a previous plugin process.
_MOUNT_PREFIX = "/tmp/decky-links-"

# Filesystems we are willing to mount from removable media.
#
# `mount` with no `-t` probes every filesystem driver the kernel has, which
# means a crafted disk image chooses which parser reads it — hfsplus, ntfs3,
# squashfs, and friends are all reachable that way. In-kernel filesystem
# parsers are a well-trodden local privilege-escalation surface and this
# process runs as root (it has to, to mount at all), so the media decides what
# code runs with the highest privilege on the device.
#
# The fix is to name the filesystem ourselves and refuse anything else. This
# list is what trigger media plausibly is: FAT for floppies, sticks and cards,
# the optical pair, and Linux-native for anything formatted on the Deck.
# Deliberately excludes ntfs/hfsplus — a stick for this purpose can be FAT,
# and refusing is logged, not silent.
ALLOWED_FILESYSTEMS = frozenset({
    "vfat", "exfat",         # floppies, USB sticks, SD cards
    "iso9660", "udf",        # optical
    "ext2", "ext3", "ext4",  # formatted on a Linux box
})

# Applied to every mount and preserved across every remount.
#
# `nosuid` and `nodev` are the ones that matter for untrusted media: without
# them a hostile image can carry a setuid-root binary or a device node for a
# disk it should not reach, and mounting it hands both to the user. `noexec`
# stops the mountpoint being used to stage a binary at all. `ro` is separate
# from those three — it protects the *disk* from us, so a medium left in a
# drive is never at risk from a crash or a sudden eject.
_MOUNT_FLAGS = ("ro", "nosuid", "nodev", "noexec")

class DriveKind:
    """Categories of removable drive, as udev distinguishes them.

    Deliberately not an Enum: these values cross the RPC boundary into settings
    JSON and the frontend, where plain strings are what everything else uses.
    """
    FLOPPY = "floppy"
    OPTICAL = "optical"
    FLASH = "flash"
    USB = "usb"


# Memory card on, the rest off. Every Steam Deck has a card slot built in, and
# it is where games on removable media most often live — an EmuDeck install on
# an SD card. The others read media the user already owns for something else,
# and mounting one uninvited is both a surprise and a delay. A floppy drive is
# attached on purpose, but a fresh install still has no business claiming it
# before being asked — and a drive that is plugged in shows up in the panel as
# present-but-off, which is one toggle from working.
DEFAULT_DRIVE_KINDS = {
    DriveKind.FLOPPY: False,
    DriveKind.OPTICAL: False,
    DriveKind.USB: False,
    DriveKind.FLASH: True,
}

# Mount media the way desktop mode does: read-write, at /run/media/<user>/<label>,
# owned by the user, programs allowed to run. A medium is the user's storage
# first and a trigger second — a stick of games, a card of ROMs — and anything
# on it that a shortcut names needs the same path it has in desktop mode. What
# this plugin adds is only that it reads decky-links.json if there is one.
#
# The read-only mount under /tmp is the fallback when that is not possible.
# A module switch so the test suite, which exercises the fallback, can turn it
# off; see tests/conftest.py.
USER_MOUNTS = True
# Who desktop mode would mount for. Decky passes the session user to plugins.
_MOUNT_USER = os.environ.get("DECKY_USER") or "deck"
# Read for stale desktop-style mounts; a variable so tests can point it elsewhere.
MOUNTS_FILE = "/proc/mounts"
# What desktop mode leaves off, and so do we: setuid binaries and device nodes
# from untrusted media are the two things that would hand it root.
_USER_MOUNT_BASE = ("rw", "nosuid", "nodev", "relatime")
_USER_MOUNT_FS_OPTIONS = {
    # FAT has no owners or permissions of its own; the mount supplies them.
    "vfat": "uid={uid},gid={gid},fmask=0022,dmask=0022,shortname=mixed,utf8=1,flush",
    "exfat": "uid={uid},gid={gid},fmask=0022,dmask=0022,iocharset=utf8,errors=remount-ro",
    "ext2": "errors=remount-ro",
    "ext3": "errors=remount-ro",
    "ext4": "errors=remount-ro",
    # Optical media cannot be written, whatever is asked.
    "iso9660": "ro,uid={uid},gid={gid}",
    "udf": "ro,uid={uid},gid={gid}",
}

# Media events carry one id per drive type rather than the source's own id.
# The registry holds one medium per id, and a Deck routinely has two storage
# media at once — the card in its slot and a stick in a port — which used to
# overwrite each other. One per drive type matches the panel, which has one row
# per drive type. The frontend builds the same ids; see slotIdFor there.
SLOT_PREFIX = "storage:"


def slot_id_for(kind: Optional[str]) -> str:
    return f"{SLOT_PREFIX}{kind or 'unknown'}"


# Drive types SteamOS mounts itself, and that this plugin must therefore never
# mount. The Deck's card slot is automounted at /run/media/<user>/<label>, and
# everything on the card — an EmuDeck install's shortcuts, a Steam library
# folder — names that path. A read-only mount of ours under /tmp, made because
# the plugin happened to start first, could stop SteamOS mounting it at all and
# break every one of those. So a card is waited for, not mounted.
SYSTEM_MOUNTED_KINDS = frozenset({"flash"})
# How long to wait for that mount before reporting the card as unreadable.
SYSTEM_MOUNT_WAIT_SECONDS = 30.0

# Where the kernel lists block devices. A module constant so tests can point
# it at a fake sysfs tree.
SYS_CLASS_BLOCK = "/sys/class/block"

# Device node prefixes we consider mountable storage
_DEVICE_PREFIXES = (
    "/dev/fd",       # floppy
    "/dev/sd",       # SATA / USB mass storage
    "/dev/sr",       # optical
    "/dev/mmcblk",   # SD / eMMC
    "/dev/nvme",     # NVMe
)


class StorageSource(MediaSource):
    """Block device media source.

    Monitors udev events for block device arrivals/departures and
    exposes ``decky-links.json`` payloads as MediaEvents.
    """

    source_type = SourceType.STORAGE

    def __init__(self, settings: dict, logger=None):
        self._settings = settings
        self._logger = logger
        self._monitor = None           # pyudev.Monitor, set on successful start()
        self._context = None           # pyudev.Context
        self._pending: deque = deque() # buffered events (startup scan)
        self._our_mounts: Dict[str, str] = {}  # devnode → tmpdir we created
        self._active_media: Dict[str, str] = {}  # devnode → URI (needed for UNLOAD)
        self._drives: Dict[str, str] = {}  # devnode → DriveKind, disk or no disk
        self._unmountable: set = set()   # media that already failed to mount
        self._deferred_mounts: deque = deque()  # announced loading, not yet mounted
        self._loading: set = set()       # devnodes currently being mounted
        # Why the last mount was refused, short enough for a panel row. Carried
        # on the instance rather than returned so _mount_device keeps its
        # mountpoint-or-None contract.
        self._last_mount_error: Optional[str] = None
        # Memory cards waiting for SteamOS to mount them: devnode → when first
        # seen. See SYSTEM_MOUNTED_KINDS.
        self._awaiting_system_mount: Dict[str, float] = {}
        # devnode → the per-drive-type id its media events carry. See _slot.
        self._media_slots: Dict[str, str] = {}
        # devnode → (mount point, made by udisks). Desktop-style mounts: not
        # ours to remount or to unmount on stop — a game may be running off
        # the medium, and reloading the plugin must not pull it away.
        self._user_mounts: Dict[str, Tuple[str, bool]] = {}
        self._last_system_mount_check = 0.0

    @property
    def source_id(self) -> str:
        return "storage:udev"

    def owns(self, slot_id: str) -> bool:
        """This source's own id, and the per-drive-type ids its media carry."""
        return slot_id == self.source_id or slot_id.startswith(SLOT_PREFIX)

    def _slot(self, devnode: str) -> str:
        """The id a medium in this device is reported under.

        Remembered at the first event for the device, so its removal is
        reported under the same id even once udev can no longer classify a
        device that has gone.
        """
        slot = self._media_slots.get(devnode)
        if slot is None:
            slot = slot_id_for(self._drives.get(devnode) or self.classify_drive(devnode))
            self._media_slots[devnode] = slot
        return slot

    @property
    def poll_interval(self) -> float:
        return 1.0

    # ── Lifecycle ──────────────────────────────────────────────────────

    async def start(self) -> bool:
        """Start udev monitoring for block devices."""
        try:
            import pyudev
        except ImportError:
            if self._logger:
                self._logger.warning(
                    "StorageSource: pyudev not available — storage source disabled"
                )
            return False

        try:
            self._context = pyudev.Context()
            monitor = pyudev.Monitor.from_netlink(self._context)
            monitor.filter_by(subsystem="block")
            monitor.start()
            self._monitor = monitor
            if self._logger:
                self._logger.info("StorageSource: udev monitor started")
            await self._reap_stale_mounts()
            await self._scan_existing_devices()
            return True
        except Exception as e:
            if self._logger:
                self._logger.error(f"StorageSource: failed to start: {e}")
                self._logger.error(traceback.format_exc())
            self._monitor = None
            self._context = None
            return False

    async def stop(self) -> None:
        """Stop monitoring and clean up any temporary mounts."""
        self._monitor = None
        self._context = None
        for _devnode, mountpoint in list(self._our_mounts.items()):
            await self._unmount_device(mountpoint)
        self._our_mounts.clear()
        self._active_media.clear()
        self._drives.clear()
        self._unmountable.clear()
        self._pending.clear()
        self._deferred_mounts.clear()
        self._loading.clear()

    def is_active(self) -> bool:
        return self._monitor is not None

    def has_media(self) -> bool:
        return len(self._active_media) > 0

    def drive_kinds_present(self) -> Dict[str, bool]:
        """Which categories of drive are currently attached.

        Reported for every category, enabled or not: a user who has switched
        USB storage off should still be able to see that a stick is plugged in,
        or the toggle is undiscoverable.
        """
        present = {kind: False for kind in DEFAULT_DRIVE_KINDS}
        for kind in self._drives.values():
            present[kind] = True
        return present

    def sub_devices(self) -> Dict[str, Dict[str, bool]]:
        """Presence and enablement per drive category — see MediaSource.

        Both halves come from here now. The plugin used to combine
        ``drive_kinds_present()`` with its own reading of this source's
        settings dict and an imported copy of ``DEFAULT_DRIVE_KINDS``, which
        meant the default for an unset category was written down twice.
        """
        return {
            kind: {"present": present, "enabled": self._drive_kind_enabled(kind)}
            for kind, present in self.drive_kinds_present().items()
        }

    def has_drive(self) -> bool:
        """True when a storage drive is connected, disk or no disk.

        The panel's source row tracks this rather than has_media: ejecting a
        floppy does not unplug the drive, and showing the whole source as
        inactive the moment a disk comes out reads as a fault.
        """
        return len(self._drives) > 0

    # ── Poll ───────────────────────────────────────────────────────────

    async def poll(self) -> Optional[PluginEvent]:
        """Drain one pending event, then check for new udev events."""
        if self._pending:
            return self._pending.popleft()

        # A disk announced as loading on the previous poll. Mounting it here
        # rather than in the poll that noticed it is what lets the panel show a
        # loading state instead of "No disk" for the length of the mount.
        if self._deferred_mounts:
            devnode = self._deferred_mounts.popleft()
            try:
                return await self._handle_device_added(devnode)
            finally:
                self._loading.discard(devnode)

        event = await self._check_system_mounts()
        if event is not None:
            return event

        if not self._monitor:
            return None

        try:
            device = self._monitor.poll(timeout=0)
        except Exception as e:
            if self._logger:
                self._logger.error(f"StorageSource: poll error: {e}")
            self._monitor = None
            return None

        if device is None:
            return None

        devnode = device.device_node
        if not devnode or not self._is_relevant_device(devnode):
            return None

        action = device.action
        has_media = self._has_media(devnode)
        if self._logger:
            self._logger.info(
                f"StorageSource: udev event action={action} devnode={devnode} "
                f"media={has_media}"
            )

        # Media that has already failed to mount must not be retried on every
        # subsequent event. An unformatted floppy takes ~20s to fail, so
        # retrying turns the drive into a permanent stall. The disk is only
        # reconsidered once it has physically left the drive.
        if not has_media:
            self._unmountable.discard(devnode)
        elif devnode in self._unmountable:
            return None

        if action == "add":
            self._note_drive(devnode)
            # A drive can appear with no disk in it (USB floppy, card reader).
            # Mounting that just fails noisily; wait for the media-change event.
            if not has_media:
                if self._logger:
                    self._logger.info(
                        f"StorageSource: {devnode} added without media — "
                        f"waiting for a disk"
                    )
                return None
            return await self._begin_load(devnode)

        if action == "remove":
            self._drives.pop(devnode, None)
            self._unmountable.discard(devnode)
            self._loading.discard(devnode)
            return await self._handle_device_removed(devnode)

        if action == "change":
            # Inserting or ejecting a disk in an already-connected drive emits
            # 'change', not 'add'/'remove'. Without this branch a floppy drive
            # left plugged in never reports anything at all.
            self._note_drive(devnode)
            if has_media and devnode not in self._active_media:
                return await self._begin_load(devnode)
            if not has_media and devnode in self._active_media:
                self._loading.discard(devnode)
                return await self._handle_device_removed(devnode)
            return None

        return None

    async def rescan(self) -> None:
        """Reconsider drives we have already seen but never read.

        Switching a category on has to pick up the disk that is already in the
        drive. udev fired when it was inserted, we declined to mount it because
        the category was off, and udev will not fire again — so without this the
        row stayed empty until the user physically removed and reinserted the
        media, which is exactly what was reported for a USB stick.
        """
        for devnode, kind in list(self._drives.items()):
            if devnode in self._active_media or devnode in self._unmountable:
                continue
            if not self._drive_kind_enabled(kind):
                continue
            if not self._has_media(devnode):
                continue
            event = await self._begin_load(devnode)
            if event is not None:
                self._pending.append(event)

    async def _begin_load(self, devnode: str) -> Optional[PluginEvent]:
        """Report a disk as loading, then mount it on the following poll.

        Mounting a floppy takes anywhere up to the timeout — a minute is normal
        for a tired drive and a dusty disk. Doing it inside the same poll that
        noticed the disk means nothing reaches the panel until it finishes, so
        the row reads "No disk" for the whole wait and looks broken.

        Splitting it costs one poll interval before the mount starts, which is
        nothing against the mount itself, and needs no background task: the
        deferred devnode is picked up at the top of the next poll.
        """
        if devnode in self._loading:
            return None
        if self._find_mount_point(devnode):
            # Already mounted by the system — reading the payload is a file
            # read, far too quick to be worth announcing.
            return await self._handle_device_added(devnode)

        # Only announce work we are actually going to do. A drive we would
        # refuse to mount must not be left saying "Loading" forever.
        if not self._is_removable(devnode):
            return None
        if not self._drive_kind_enabled(self.classify_drive(devnode)):
            return None

        self._loading.add(devnode)
        self._deferred_mounts.append(devnode)
        if self._logger:
            self._logger.info(f"StorageSource: {devnode} has media — mounting")
        return MediaEvent(
            kind=MediaEventKind.LOADING,
            source_type=SourceType.STORAGE,
            source_id=self._slot(devnode),
            media_id=devnode,
            uri="",
            payload={
                "drive_kind": self._drives.get(devnode) or self.classify_drive(devnode),
            },
        )

    def _note_drive(self, devnode: str) -> None:
        """Record a connected drive and its category.

        Gated on removability so the Deck's internal NVMe partitions — which
        emit `change` events of their own — never appear as attached drives.
        """
        if devnode in self._drives:
            return
        if not self._is_removable(devnode):
            return
        self._drives[devnode] = self.classify_drive(devnode)

    def _has_media(self, devnode: str) -> bool:
        """True when the drive actually holds media.

        Reads the block device's size in 512-byte sectors from sysfs; an empty
        drive reports 0. This is how a floppy or card reader with no disk is
        distinguished from one with a disk in it.
        """
        name = os.path.basename(devnode)
        try:
            with open(f"/sys/class/block/{name}/size", "r") as f:
                return int(f.read().strip()) > 0
        except (OSError, ValueError):
            # Unknown — assume media is present and let the mount decide.
            return True

    def _udev_properties(self, devnode: str) -> Dict[str, str]:
        """udev properties for a block device, or {} if unavailable."""
        if not self._context:
            return {}
        try:
            import pyudev
            device = pyudev.Devices.from_device_file(self._context, devnode)
            return dict(device.properties)
        except Exception:
            return {}

    def classify_drive(self, devnode: str) -> str:
        """Which kind of drive this is, as a DriveKind value.

        A floppy drive and a USB thumb drive are the same thing to
        ``removable=1``, but they are not the same thing to a user: one holds
        collectible media they want to trigger games with, the other usually
        holds their own data and should be left alone. udev already knows the
        difference — a USB floppy reports ``ID_TYPE=floppy`` and
        ``ID_DRIVE_FLOPPY=1``.

        Anything unrecognised falls back to USB storage, which is off by
        default, so a misclassification errs towards leaving the disk alone.
        """
        props = self._udev_properties(devnode)

        if props.get("ID_DRIVE_FLOPPY") == "1" or props.get("ID_TYPE") == "floppy":
            return DriveKind.FLOPPY
        if props.get("ID_CDROM") == "1" or props.get("ID_TYPE") == "cd":
            return DriveKind.OPTICAL
        if any(k.startswith("ID_DRIVE_FLASH") or k.startswith("ID_DRIVE_MEDIA_FLASH")
               for k in props):
            return DriveKind.FLASH
        return DriveKind.USB

    def volume_kind(self, devnode: str) -> Optional[str]:
        """The drive type behind a mounted volume, or None when it is not one.

        For deciding which library volumes the plugin acts on (issue #10).
        None for anything that is not a removable drive — a bind mount of the
        internal disk under /mnt is not a medium — and None when udev is not
        available, rather than classify_drive's fall-back of USB: a guess
        here would be remembered for that volume.
        """
        if not self._context or not self._is_removable(devnode):
            return None
        return self.classify_drive(devnode)

    def _drive_kind_enabled(self, kind: str) -> bool:
        """Whether the user has switched this category of drive on."""
        kinds = self._settings.get("drive_kinds")
        if not isinstance(kinds, dict):
            kinds = DEFAULT_DRIVE_KINDS
        return bool(kinds.get(kind, DEFAULT_DRIVE_KINDS.get(kind, False)))

    def _is_removable(self, devnode: str) -> bool:
        """True when devnode belongs to a removable drive.

        Guards every mount we perform ourselves. A Steam Deck's internal NVMe
        carries several unmounted system partitions (rootfs B, var B, the EFI
        partitions); without this the startup scan would mount each of them in
        turn looking for a payload. Unknown devices are treated as fixed.
        """
        name = os.path.basename(devnode)
        try:
            syspath = os.path.realpath(os.path.join(SYS_CLASS_BLOCK, name))
            # A partition has no `removable` of its own — it inherits the disk's.
            if os.path.exists(os.path.join(syspath, "partition")):
                syspath = os.path.dirname(syspath)
            with open(os.path.join(syspath, "removable"), "r") as f:
                if f.read().strip() == "1":
                    return True
        except OSError:
            return False
        # An SD card behind an MMC host reports removable=0: the *slot* is
        # what is removable, and the kernel does not say so on the card. That
        # is the Steam Deck's card slot, which therefore never registered as
        # a drive — the Memory Card row read "Not connected" with a card in.
        # The MMC device's own type tells the two apart: "SD" for a card,
        # "MMC" for soldered eMMC, which is the 64 GB Deck's internal disk and
        # must stay fixed.
        try:
            with open(os.path.join(syspath, "device", "type"), "r") as f:
                return f.read().strip() == "SD"
        except OSError:
            return False

    # ── Device handling ────────────────────────────────────────────────

    def _has_partitions(self, devnode: str) -> bool:
        """True when this whole-disk device is carved into partitions.

        sysfs nests a partition inside its parent: /sys/class/block/sda/sda1.
        """
        name = os.path.basename(devnode)
        try:
            return any(
                entry.startswith(name) and entry != name
                for entry in os.listdir(f"/sys/class/block/{name}")
            )
        except OSError:
            return False

    def _is_relevant_device(self, devnode: str) -> bool:
        """Is this a device we should try to read media from?

        A partitioned USB stick presents both /dev/sda and /dev/sda1, and taking
        both meant two devnodes fighting over one registry slot — the log filled
        with "Multiple media on storage:udev: /dev/sda, /dev/sda1" and pairing
        wrote to whichever was recorded last. That was /dev/sda, the whole disk,
        which is not the thing that is mounted: hence "/dev/sda is not mounted".

        So a whole disk that has partitions is ignored in favour of them. A
        floppy has no partition table, so /dev/sda is itself the filesystem and
        is still handled.
        """
        if not any(devnode.startswith(p) for p in _DEVICE_PREFIXES):
            return False
        return not self._has_partitions(devnode)

    def _load_event(self, devnode: str, uri: str, **payload) -> MediaEvent:
        """Build a LOAD event for a disk.

        Every LOAD goes through here so the fields the panel depends on cannot
        be omitted by one call site. `rearm()` used to build its own event and
        left out `drive_kind`; the panel matches a medium to its row by drive
        category, so a freshly paired disk was orphaned from its own row until
        it was ejected and reinserted. The startup scan had the same gap.
        """
        return MediaEvent(
            kind=MediaEventKind.LOAD,
            source_type=SourceType.STORAGE,
            source_id=self._slot(devnode),
            media_id=devnode,
            uri=uri,
            payload={
                **payload,
                "drive_kind": self._drives.get(devnode) or self.classify_drive(devnode),
            },
        )

    async def _handle_device_added(self, devnode: str) -> Optional[MediaEvent]:
        """Find or create a mount, read payload, return LOAD event or None."""
        # Before anything else, including a mount SteamOS already made. This
        # check used to sit only on the path where *we* mount, so an SD card
        # automounted by the system was read regardless of its category
        # switch — and an EmuDeck card, carrying no payload, was reported as
        # blank media with a sound on every insert while "flash" was off.
        kind = self._drives.get(devnode) or self.classify_drive(devnode)
        if not self._drive_kind_enabled(kind):
            if self._logger:
                self._logger.info(
                    f"StorageSource: ignoring {devnode} — {kind} drives are switched off"
                )
            return None

        mountpoint = self._find_mount_point(devnode)

        if not mountpoint and kind in SYSTEM_MOUNTED_KINDS:
            if devnode not in self._awaiting_system_mount:
                self._awaiting_system_mount[devnode] = time.monotonic()
                if self._logger:
                    self._logger.info(
                        f"StorageSource: {devnode} is a {kind} card — waiting for "
                        f"SteamOS to mount it"
                    )
            return None
        self._awaiting_system_mount.pop(devnode, None)

        if mountpoint:
            # One of ours from a previous run counts as ours again — otherwise
            # it is never remounted for a pair and never unmounted on stop.
            self._adopt_mount(devnode, mountpoint)

        if not mountpoint:
            if not self._is_removable(devnode):
                if self._logger:
                    self._logger.warning(
                        f"StorageSource: refusing to mount {devnode} — not a "
                        f"removable drive"
                    )
                return None
            kind = self.classify_drive(devnode)
            if not self._drive_kind_enabled(kind):
                if self._logger:
                    self._logger.info(
                        f"StorageSource: ignoring {devnode} — {kind} drives are "
                        f"switched off"
                    )
                return None
            mountpoint = await self._mount_device(devnode)
            # Only the private read-only mount is ours to remount and unmount.
            # A desktop-style mount belongs to the user, like one desktop mode
            # made — see _user_mounts.
            if mountpoint and devnode not in self._user_mounts:
                self._our_mounts[devnode] = mountpoint

        if not mountpoint:
            self._unmountable.add(devnode)
            if self._logger:
                self._logger.warning(
                    f"StorageSource: {devnode} has media but could not be mounted. "
                    f"The most likely cause is an unformatted disk — format it with "
                    f"a FAT filesystem (mkfs.vfat). Not retrying until it is ejected."
                )
            # Still report it. A disk that is physically in the drive but says
            # nothing at all is indistinguishable from a broken plugin; the
            # panel needs to be able to say *why* nothing happened.
            self._active_media[devnode] = ""
            return self._load_event(
                devnode,
                "",
                unreadable=True,
                # Shown verbatim in a panel row, so it has to fit one. The full
                # diagnosis is in the log line above, where there is room.
                # A disk we declined to mount because of its filesystem is not
                # unformatted, and saying so would send the user off to reformat
                # media that is fine.
                error=self._last_mount_error or "Unformatted disk",
                # Whether offering to format this disk would destroy anything.
                # True only when blkid found no filesystem at all — an
                # unsupported one (ntfs, hfsplus) means there *is* data here,
                # and the panel must not offer to erase it. The distinction has
                # to be a flag: the frontend string-matching on the error text
                # would put one careless message between a user and their data.
                formattable=(self._last_mount_error == UNFORMATTED_ERROR),
            )

        payload_path = os.path.join(mountpoint, PAYLOAD_FILENAME)
        payload = self._read_payload(payload_path)
        # Games the medium declares, or — when it declares none — games found in
        # the usual ROM folders. The second are only ever offered, never added
        # unasked; the plugin decides that (issue #10). Off this thread: a card
        # can hold thousands of files.
        found = []
        if not (payload and payload.get("games")):
            found = await asyncio.to_thread(rom_scan.scan, mountpoint)
        # Names, artwork and DOS start programs the medium already holds.
        found = await asyncio.to_thread(game_meta.enrich, mountpoint, found)
        if payload and payload.get("games"):
            payload = {
                **payload,
                "games": await asyncio.to_thread(game_meta.enrich, mountpoint, payload["games"]),
            }
        if payload is None and found:
            if self._logger:
                self._logger.info(
                    f"StorageSource: {devnode} mounted at {mountpoint} — no "
                    f"{PAYLOAD_FILENAME}, {len(found)} games found"
                )
            self._active_media[devnode] = ""
            return self._load_event(devnode, "", mountpoint=mountpoint, found_games=found)
        if payload is None:
            # A disk with no payload is still a pairable medium — the floppy
            # equivalent of a blank NFC tag. Report it as present-but-blank so
            # the panel can offer to write one, and keep the mount so pairing
            # has somewhere to write to.
            if self._logger:
                self._logger.info(
                    f"StorageSource: {devnode} mounted at {mountpoint} with no valid "
                    f"{PAYLOAD_FILENAME} — reporting as blank media, ready to pair"
                )
            self._active_media[devnode] = ""
            return self._load_event(devnode, "", blank=True, mountpoint=mountpoint)

        uri = payload.get("uri", "")
        self._active_media[devnode] = uri
        if self._logger:
            self._logger.info(f"StorageSource: loaded {devnode} uri={uri}")

        return self._load_event(
            devnode, uri, mountpoint=mountpoint, found_games=found,
            **{k: v for k, v in payload.items() if k != "uri"},
        )

    async def _check_system_mounts(self) -> Optional[MediaEvent]:
        """Pick up a memory card once SteamOS has mounted it.

        At most once a second: it reads /proc/mounts, and poll() runs far more
        often than a mount can appear. A card SteamOS never mounts — no
        filesystem it recognises — is reported as unreadable after
        SYSTEM_MOUNT_WAIT_SECONDS, rather than reading "Reading card…" forever.
        """
        if not self._awaiting_system_mount:
            return None
        now = time.monotonic()
        if now - self._last_system_mount_check < 1.0:
            return None
        self._last_system_mount_check = now

        for devnode, since in list(self._awaiting_system_mount.items()):
            if self._find_mount_point(devnode):
                self._loading.discard(devnode)
                return await self._handle_device_added(devnode)
            if now - since >= SYSTEM_MOUNT_WAIT_SECONDS:
                del self._awaiting_system_mount[devnode]
                self._loading.discard(devnode)
                if self._logger:
                    self._logger.warning(
                        f"StorageSource: {devnode} was not mounted by SteamOS within "
                        f"{SYSTEM_MOUNT_WAIT_SECONDS:.0f}s — reporting as unreadable"
                    )
                self._active_media[devnode] = ""
                return self._load_event(
                    devnode, "", unreadable=True, error="Card not mounted by SteamOS",
                )
        return None

    async def _handle_device_removed(self, devnode: str) -> Optional[MediaEvent]:
        """Emit UNLOAD event and clean up any mount we created."""
        self._awaiting_system_mount.pop(devnode, None)
        uri = self._active_media.pop(devnode, None)

        # Release the mount before deciding whether there is an event to emit.
        # Returning early on "no active media" used to strand the mount: eject
        # the disk (which clears _active_media), then unplug the drive, and the
        # filesystem stayed mounted forever. The kernel will not reuse a device
        # node that is still busy, so the next drive plugged in comes up as
        # /dev/sdb, then /dev/sdc, drifting further each time.
        mountpoint = self._our_mounts.pop(devnode, None)
        if mountpoint:
            await self._unmount_device(mountpoint)
        await self._release_user_mount(devnode)
        await self._sweep_stale_user_mounts()

        if uri is None:
            return None  # Never saw a LOAD for this device — nothing to report

        if self._logger:
            self._logger.info(f"StorageSource: removed {devnode}")

        return MediaEvent(
            kind=MediaEventKind.UNLOAD,
            source_type=SourceType.STORAGE,
            source_id=self._media_slots.pop(devnode, None) or self._slot(devnode),
            media_id=devnode,
            uri=uri,
        )

    # ── Pairing ────────────────────────────────────────────────────────

    def can_write(self) -> bool:
        return True

    def rearm(self) -> None:
        """Re-queue a LOAD for every disk currently in a drive.

        udev fires once, on insertion. Without this, pressing "Pair" with a
        disk already in the drive would wait for an event that never comes —
        the user would have to eject and reinsert to pair.

        The payload must carry ``drive_kind`` like every other LOAD: the panel
        matches a medium to its row by drive category, so a rearm that omitted
        it left the freshly-paired disk unable to find its own row. It showed
        "No disk" until the disk was ejected and reinserted.
        """
        for devnode, uri in list(self._active_media.items()):
            self._pending.append(
                self._load_event(devnode, uri, blank=not uri, rearmed=True)
            )

    async def write_uri(self, media_id: str, uri: str, title: str = "", icon: str = ""):
        """Write ``decky-links.json`` to the disk's filesystem root.

        Disks are mounted read-only so that a disk sitting in a drive is never
        at risk from a crash or a sudden eject; pairing briefly remounts
        read-write and puts it back afterwards regardless of outcome.
        """
        devnode = media_id
        mountpoint = self._our_mounts.get(devnode) or self._find_mount_point(devnode)
        if not mountpoint:
            return False, f"{devnode} is not mounted"
        ours = self._adopt_mount(devnode, mountpoint)

        # Nothing is written unless this really is a mount of this device. The
        # payload belongs on the medium, and the path it goes to is inside a
        # mount point under /tmp — so a mount that has gone away turns the same
        # write into a file on the Deck's own filesystem. See _is_mounted_at.
        if not self._is_mounted_at(devnode, mountpoint):
            if self._logger:
                self._logger.error(
                    f"StorageSource: refusing to write — {mountpoint} is not a "
                    f"mount of {devnode}"
                )
            return False, f"{devnode} is not mounted at {mountpoint}"

        # Only remount a mount we made. A system mount (udisks in desktop mode,
        # say) is already writable and belongs to whoever created it — flipping
        # it to rw and then forcing it back to ro afterwards would leave the
        # user's own mount read-only with no indication why.
        remounted = False
        if ours:
            if not await self._remount(mountpoint, "rw"):
                return False, f"could not remount {mountpoint} read-write"
            remounted = True

        try:
            path = os.path.join(mountpoint, PAYLOAD_FILENAME)
            # Pairing sets the launch link and keeps any games the medium
            # lists: writing a v1 file over a v2 one would quietly turn a games
            # card back into a one-game card.
            existing = manifest_format.read(path)
            document = manifest_format.compose(
                uri, title, icon, existing["games"] if existing else None,
            ) or {"version": 1, "uri": uri, "title": title, "icon": icon}
            with open(path, "w", encoding="utf-8") as f:
                json.dump(document, f, indent=2)
                f.flush()
                # Floppies are slow and users eject the moment the UI says done.
                os.fsync(f.fileno())
        except OSError as e:
            if self._logger:
                self._logger.error(f"StorageSource: failed writing {devnode}: {e}")
            # `[Errno 30] Read-only file system: '/tmp/decky-links-…/…'` is what
            # the user saw when this went wrong, and it reads as though the
            # plugin were writing somewhere it should not be. Every remaining
            # way to reach it is the medium's own doing — a write-protect tab,
            # or a mount somebody else made read-only — so the message says so.
            if e.errno == errno.EROFS:
                return False, "the disk is read-only — check its write-protect tab"
            return False, str(e)
        finally:
            if remounted:
                await self._remount(mountpoint, "ro")

        self._active_media[devnode] = uri
        if self._logger:
            self._logger.info(f"StorageSource: wrote uri={uri} to {devnode}")
        return True, None

    async def write_games(self, media_id: str, games) -> Tuple[bool, Optional[str]]:
        """List ``games`` in the medium's decky-links.json, keeping its link.

        Written when the user adds the games found on a medium, so that the
        medium describes itself from then on — inserted into another Deck, its
        games are added without anything being scanned or asked (issue #10).
        """
        devnode = media_id
        mountpoint = self._our_mounts.get(devnode) or self._find_mount_point(devnode)
        if not mountpoint:
            return False, f"{devnode} is not mounted"
        ours = self._adopt_mount(devnode, mountpoint)
        if not self._is_mounted_at(devnode, mountpoint):
            return False, f"{devnode} is not mounted at {mountpoint}"
        remounted = False
        if ours:
            if not await self._remount(mountpoint, "rw"):
                return False, f"could not remount {mountpoint} read-write"
            remounted = True
        try:
            path = os.path.join(mountpoint, PAYLOAD_FILENAME)
            existing = manifest_format.read(path) or {"uri": "", "title": "", "icon": ""}
            document = manifest_format.compose(
                existing["uri"], existing["title"], existing["icon"], games,
            )
            with open(path, "w", encoding="utf-8") as f:
                json.dump(document, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            return True, None
        except OSError as e:
            if e.errno == errno.EROFS:
                return False, "the medium is read-only"
            return False, str(e)
        finally:
            if remounted:
                await self._remount(mountpoint, "ro")

    async def erase(self, media_id: str) -> Tuple[bool, Optional[str]]:
        """Delete ``decky-links.json`` from the disk.

        Deleted rather than blanked, because on a filesystem the payload's
        absence is expressible: a disk with no file on it is a disk this
        plugin has never touched, which is exactly what disabling a key should
        leave behind. Writing `{"uri": ""}` would leave litter on the user's
        own USB stick.

        Nothing else on the disk is touched — this removes one file it wrote
        itself, and a missing file counts as success.
        """
        devnode = media_id
        mountpoint = self._our_mounts.get(devnode) or self._find_mount_point(devnode)
        if not mountpoint:
            return False, f"{devnode} is not mounted"
        ours = self._adopt_mount(devnode, mountpoint)

        # Same guard as write_uri, for the same reason and one more: with the
        # mount gone this would delete a file from /tmp, and report the medium
        # as wiped while it still carries the key.
        if not self._is_mounted_at(devnode, mountpoint):
            if self._logger:
                self._logger.error(
                    f"StorageSource: refusing to erase — {mountpoint} is not a "
                    f"mount of {devnode}"
                )
            return False, f"{devnode} is not mounted at {mountpoint}"

        remounted = False
        if ours:
            if not await self._remount(mountpoint, "rw"):
                return False, f"could not remount {mountpoint} read-write"
            remounted = True

        try:
            path = os.path.join(mountpoint, PAYLOAD_FILENAME)
            existing = manifest_format.read(path)
            if existing and existing["games"]:
                # The games list is the medium's own description of itself,
                # not part of the key or the link; only those go.
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(manifest_format.compose(games=existing["games"]), f, indent=2)
            else:
                os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as e:
            if self._logger:
                self._logger.error(f"StorageSource: failed erasing {devnode}: {e}")
            return False, str(e)
        finally:
            if remounted:
                await self._remount(mountpoint, "ro")

        self._active_media[devnode] = ""
        if self._logger:
            self._logger.info(f"StorageSource: erased {PAYLOAD_FILENAME} from {devnode}")
        return True, None

    # ── Formatting ─────────────────────────────────────────────────────

    # _is_removable already exists above, and guards every mount we perform.
    # The same check guards formatting: a device the kernel does not call
    # removable is the internal drive, and that is the one mistake here that
    # cannot be undone.

    def _has_any_mounted_partition(self, devnode: str) -> Optional[str]:
        """The first mountpoint belonging to this device or a partition of it.

        ``/proc/mounts`` is checked by prefix, so a request to format
        ``/dev/sda`` is refused while ``/dev/sda1`` is mounted. Formatting the
        whole device out from under a live filesystem is how you corrupt
        something that was not the target.
        """
        try:
            with open("/proc/mounts", "r") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 2 and parts[0].startswith(devnode):
                        return parts[1]
        except OSError:
            pass
        return None

    async def format_media(self, devnode: str) -> Tuple[bool, Optional[str]]:
        """Write a fresh FAT filesystem to ``devnode``. Destroys its contents.

        Every guard here exists because this runs as root and takes a device
        path from an RPC. In order:

        * the device must be one we track, so an arbitrary path cannot be passed
        * it must be a block device, not a regular file or a symlink to one
        * the kernel must call it removable — this is what stands between a bug
          and the internal drive
        * nothing on it, or on any of its partitions, may be mounted
        * ``blkid`` must find no filesystem

        That last one is the substantive policy, not a safety belt: it means
        this can only ever run on a disk with nothing on it to lose. The panel
        offers the button on exactly that state, and this re-checks rather than
        trusting it, because the disk can be swapped between the two.
        """
        if devnode not in self._drives:
            return False, "unknown device"

        if not os.path.exists(devnode):
            return False, f"{devnode} does not exist"

        try:
            if not stat.S_ISBLK(os.stat(devnode).st_mode):
                return False, f"{devnode} is not a block device"
        except OSError as e:
            return False, str(e)

        if not self._is_removable(devnode):
            return False, f"{devnode} is not a removable drive"

        mounted_at = self._has_any_mounted_partition(devnode)
        if mounted_at:
            return False, f"{devnode} is in use (mounted at {mounted_at})"

        fstype = await self._probe_filesystem(devnode)
        if fstype is not None:
            # The one refusal a user might argue with, and the one worth
            # keeping: a disk with a filesystem has something on it, even if we
            # cannot read that filesystem. Reformatting it is a decision to
            # destroy data, which belongs at a terminal, not behind a button in
            # a side menu.
            return False, f"{devnode} already holds a {fstype} filesystem"

        if self._logger:
            self._logger.warning(
                f"StorageSource: formatting {devnode} as FAT — this erases it"
            )

        try:
            result = await asyncio.to_thread(
                subprocess.run,
                [_MKFS_COMMAND, "-I", devnode],
                capture_output=True,
                timeout=_FORMAT_TIMEOUT_SECONDS,
            )
        except FileNotFoundError:
            return False, f"{_MKFS_COMMAND} is not installed"
        except subprocess.TimeoutExpired:
            return False, "formatting timed out"
        except Exception as e:
            return False, str(e)

        if result.returncode != 0:
            err = result.stderr.decode(errors="replace").strip()
            if self._logger:
                self._logger.error(f"StorageSource: {_MKFS_COMMAND} failed: {err}")
            return False, err or "format failed"

        # The disk is a different disk now. Drop the "we tried and failed"
        # marker so the next poll mounts it instead of skipping it as known-bad,
        # and forget the empty media entry so the fresh filesystem is reported
        # as a new arrival rather than an unchanged one.
        self._unmountable.discard(devnode)
        self._active_media.pop(devnode, None)

        if self._logger:
            self._logger.info(f"StorageSource: formatted {devnode} as FAT")
        return True, None

    async def _reap_stale_mounts(self) -> None:
        """Unmount temp mounts left behind by a previous plugin process.

        A restart (or a crash, or `systemctl restart plugin_loader`) never runs
        ``stop()``, so every mount we held stays in the kernel's table with
        nothing tracking it. They pin their device nodes, which is how a floppy
        drive that was /dev/sda comes back as /dev/sdb. Only paths matching our
        own tempdir prefix are touched.
        """
        stale = []
        try:
            with open("/proc/mounts", "r") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].startswith(_MOUNT_PREFIX):
                        stale.append((parts[0], parts[1]))
        except OSError:
            return

        for devnode, mountpoint in stale:
            if self._logger:
                self._logger.info(
                    f"StorageSource: reaping stale mount {devnode} at {mountpoint} "
                    f"left by a previous run"
                )
            await self._unmount_device(mountpoint)

    async def _remount(self, mountpoint: str, mode: str) -> bool:
        """Remount an existing mountpoint ``rw`` or ``ro`` in place.

        The hardening flags are repeated on every remount because a remount
        does not inherit them — `mount -o remount,rw` alone would quietly clear
        nosuid/nodev/noexec and leave the medium mounted more permissively than
        when it arrived. Pairing goes through here, so that would have been the
        one moment a hostile disk was writable *and* unguarded.
        """
        flags = [mode] + [f for f in _MOUNT_FLAGS if f not in ("ro", "rw")]
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                ["mount", "-o", "remount," + ",".join(flags), mountpoint],
                capture_output=True,
                timeout=MOUNT_TIMEOUT_SECONDS,
            )
            if result.returncode == 0:
                return True
            if self._logger:
                self._logger.warning(
                    f"StorageSource: remount,{mode} failed for {mountpoint}: "
                    f"{result.stderr.decode(errors='replace').strip()}"
                )
        except Exception as e:
            if self._logger:
                self._logger.error(
                    f"StorageSource: remount,{mode} error for {mountpoint}: {e}"
                )
        return False

    # ── Mount helpers ──────────────────────────────────────────────────

    def _adopt_mount(self, devnode: str, mountpoint: str) -> bool:
        """Is this mount ours to remount and to clean up?

        True for one we made, and for any mount under our own tempdir prefix —
        nothing else on the system mounts there, so a `/tmp/decky-links-*` that
        is missing from ``_our_mounts`` is one a previous run of this plugin
        left behind. An unclean reload leaves the mount in the kernel's table
        and takes the bookkeeping with it, and ``_reap_stale_mounts`` cannot
        always clear it: an unmount of a busy mount fails, and the mount stays.

        Adopting it is what stops pairing failing with "read-only file system".
        Media is mounted read-only, and pairing remounts read-write only for a
        mount it owns — so before this, an unadopted mount was treated as
        somebody else's, never remounted, and the write hit a read-only
        filesystem. Reported on a USB stick after a plugin reload.

        It also puts the mount back under ``stop()``'s cleanup, which is where
        the leaked mount that pins a device node comes from.
        """
        if devnode in self._our_mounts:
            return True
        if not mountpoint.startswith(_MOUNT_PREFIX):
            return False
        self._our_mounts[devnode] = mountpoint
        if self._logger:
            self._logger.info(
                f"StorageSource: adopting {mountpoint} for {devnode} — our own "
                f"mount left by a previous run"
            )
        return True

    def _is_mounted_at(self, devnode: str, mountpoint: str) -> bool:
        """Is ``mountpoint`` right now a mount of ``devnode``?

        The guard on every write. Everything this plugin writes goes inside a
        mount point, and its own mounts live under ``/tmp`` — so if the mount
        has gone, the identical write lands on the Deck's own filesystem
        instead of on the medium. That leaves a stray file in ``/tmp`` and,
        worse, reports a pairing that paired nothing: the disk goes away
        carrying no payload while the panel says it has one.

        Unverifiable is not a refusal. ``/proc/mounts`` exists on every system
        this runs on, and refusing to pair because it could not be read would
        fail more often, and more confusingly, than the case being guarded
        against.
        """
        try:
            with open("/proc/mounts", "r") as f:
                lines = f.readlines()
        except OSError:
            return True
        for line in lines:
            parts = line.split()
            if len(parts) >= 2 and parts[0] == devnode and parts[1] == mountpoint:
                return True
        return False

    def _find_mount_point(self, devnode: str) -> Optional[str]:
        """Return the existing mount point for devnode from /proc/mounts, or None."""
        try:
            with open("/proc/mounts", "r") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 2 and parts[0] == devnode:
                        return parts[1]
        except OSError:
            pass
        return None

    async def _probe_filesystem(self, devnode: str) -> Optional[str]:
        """The filesystem on ``devnode`` per blkid, or None if it has none.

        Reading the superblock with blkid is a far smaller thing to expose to a
        hostile image than letting the kernel mount it, and it lets us name the
        type on the `mount` command line instead of leaving the medium to pick.

        It is also faster to fail: an unformatted floppy has no superblock, so
        this returns None in milliseconds where the mount it replaces seeks for
        the full 20s timeout before giving up.
        """
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                ["blkid", "-o", "value", "-s", "TYPE", devnode],
                capture_output=True,
                timeout=MOUNT_TIMEOUT_SECONDS,
            )
        except Exception as e:
            if self._logger:
                self._logger.warning(
                    f"StorageSource: could not probe filesystem on {devnode}: {e}"
                )
            return None

        if result.returncode != 0:
            return None
        fstype = result.stdout.decode(errors="replace").strip().lower()
        return fstype or None

    async def _mount_device(self, devnode: str) -> Optional[str]:
        """Mount devnode read-only to a temp directory. Returns mountpoint or None.

        The filesystem is probed and checked against :data:`ALLOWED_FILESYSTEMS`
        first, so the type is always stated explicitly — see that constant for
        why letting `mount` guess is the thing being avoided.
        """
        self._last_mount_error = None

        fstype = await self._probe_filesystem(devnode)
        if fstype is None:
            self._last_mount_error = UNFORMATTED_ERROR
            if self._logger:
                self._logger.warning(
                    f"StorageSource: {devnode} carries no recognisable filesystem "
                    f"— not mounting. An unformatted disk looks like this; format "
                    f"it with FAT (mkfs.vfat) to use it as trigger media."
                )
            return None

        if fstype not in ALLOWED_FILESYSTEMS:
            self._last_mount_error = f"{fstype} not supported"
            if self._logger:
                self._logger.warning(
                    f"StorageSource: refusing to mount {devnode} — filesystem "
                    f"{fstype!r} is not in the allowlist "
                    f"({', '.join(sorted(ALLOWED_FILESYSTEMS))}). Mounting "
                    f"untrusted media means running that filesystem's kernel "
                    f"driver as root, so the set is kept deliberately small."
                )
            return None

        if USER_MOUNTS:
            user_mount = await self._mount_for_user(devnode, fstype)
            if user_mount:
                return user_mount

        tmpdir = tempfile.mkdtemp(prefix=os.path.basename(_MOUNT_PREFIX),
                                  dir=os.path.dirname(_MOUNT_PREFIX))
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                ["mount", "-t", fstype, "-o", ",".join(_MOUNT_FLAGS), devnode, tmpdir],
                capture_output=True,
                timeout=MOUNT_TIMEOUT_SECONDS,
            )
            if result.returncode == 0:
                if self._logger:
                    self._logger.info(
                        f"StorageSource: mounted {devnode} ({fstype}) at {tmpdir}"
                    )
                return tmpdir
            if self._logger:
                self._logger.warning(
                    f"StorageSource: mount failed for {devnode} ({fstype}): "
                    f"{result.stderr.decode(errors='replace').strip()}"
                )
        except Exception as e:
            if self._logger:
                self._logger.error(f"StorageSource: mount error for {devnode}: {e}")
        try:
            os.rmdir(tmpdir)
        except Exception:
            pass
        return None

    async def _run(self, argv, timeout: float = MOUNT_TIMEOUT_SECONDS):
        return await asyncio.to_thread(
            subprocess.run, argv, capture_output=True, timeout=timeout,
        )

    async def _mount_for_user(self, devnode: str, fstype: str) -> Optional[str]:
        """Mount as desktop mode would. Returns the mount point, or None.

        udisks first, as the session user — the same call desktop mode makes,
        so the path and the options are exactly desktop mode's. It can refuse:
        the plugin is not inside the user's login session, and udisks may want
        that before it mounts for them. Then the same thing by hand, as root,
        at the same path with the same kind of options.
        """
        try:
            account = pwd.getpwnam(_MOUNT_USER)
        except KeyError:
            return None

        # Before choosing a path: a dead mount still holding "SILVER" would push
        # this one to "SILVER1", and every shortcut to its games with it.
        await self._sweep_stale_user_mounts()

        try:
            result = await self._run([
                "runuser", "-u", _MOUNT_USER, "--",
                "udisksctl", "mount", "-b", devnode, "--no-user-interaction",
            ])
            out = (result.stdout or b"").decode(errors="replace")
            err = (result.stderr or b"").decode(errors="replace")
            match = re.search(r"Mounted \S+ at (.+?)\.?\s*$", out.strip())
            if result.returncode == 0 and match:
                path = match.group(1)
                self._user_mounts[devnode] = (path, True)
                if self._logger:
                    self._logger.info(f"StorageSource: mounted {devnode} at {path} via udisks")
                return path
            already = self._find_mount_point(devnode)
            if already:
                return already
            if self._logger:
                self._logger.info(
                    f"StorageSource: udisks did not mount {devnode} "
                    f"({(err or out).strip() or result.returncode}) — mounting it directly"
                )
        except Exception as e:
            if self._logger:
                self._logger.info(f"StorageSource: udisks unavailable ({e}) — mounting directly")

        label = await self._volume_label(devnode)
        base = os.path.join("/run/media", _MOUNT_USER)
        path = os.path.join(base, label)
        # A second medium with the same label gets a number, as udisks does.
        n = 1
        while os.path.exists(path) and (os.path.ismount(path) or os.listdir(path)):
            path = os.path.join(base, f"{label}{n}")
            n += 1
        options = ",".join(_USER_MOUNT_BASE) + "," + _USER_MOUNT_FS_OPTIONS.get(fstype, "").format(
            uid=account.pw_uid, gid=account.pw_gid,
        )
        try:
            os.makedirs(path, exist_ok=True)
            result = await self._run(["mount", "-t", fstype, "-o", options.rstrip(","), devnode, path])
            if result.returncode == 0:
                self._user_mounts[devnode] = (path, False)
                if self._logger:
                    self._logger.info(f"StorageSource: mounted {devnode} ({fstype}) at {path}")
                return path
            if self._logger:
                self._logger.warning(
                    f"StorageSource: mount at {path} failed for {devnode}: "
                    f"{(result.stderr or b'').decode(errors='replace').strip()}"
                )
        except Exception as e:
            if self._logger:
                self._logger.warning(f"StorageSource: mount at {path} failed for {devnode}: {e}")
        try:
            os.rmdir(path)
        except OSError:
            pass
        return None

    async def _volume_label(self, devnode: str) -> str:
        """The name desktop mode would mount this under: its label, else its UUID."""
        for tag in ("LABEL", "UUID"):
            try:
                result = await self._run(["blkid", "-o", "value", "-s", tag, devnode], timeout=10)
                value = (result.stdout or b"").decode(errors="replace").strip()
            except Exception:
                value = ""
            value = value.replace("/", "_").strip(". ")
            if value:
                return value
        return os.path.basename(devnode)

    async def _release_user_mount(self, devnode: str) -> None:
        """Clean up after a desktop-style mount whose medium has gone.

        udisks tidies its own. One we made by hand is lazily unmounted — the
        device is already gone — and its directory removed.
        """
        entry = self._user_mounts.pop(devnode, None)
        if not entry:
            return
        path, by_udisks = entry
        if by_udisks:
            return
        try:
            await self._run(["umount", "-l", path])
        except Exception:
            pass
        try:
            os.rmdir(path)
        except OSError:
            pass

    def _stale_user_mounts(self) -> List[str]:
        """Mount points under /run/media/<user> whose device has gone.

        A medium pulled out while mounted leaves its mount behind, holding the
        name. Desktop-style mounts the plugin made in an earlier run — before a
        restart or an update — are not in ``_user_mounts``, so nothing else
        would ever release them, and each reinsert would come up one name
        further along: SILVER, SILVER1, SILVER2.
        """
        base = os.path.join("/run/media", _MOUNT_USER) + "/"
        stale = []
        try:
            with open(MOUNTS_FILE, "r") as f:
                lines = f.readlines()
        except OSError:
            return stale
        for line in lines:
            parts = line.split()
            if len(parts) < 2:
                continue
            device = parts[0].replace("\\040", " ")
            target = parts[1].replace("\\040", " ")
            if target.startswith(base) and device.startswith("/dev/") and not os.path.exists(device):
                stale.append(target)
        return stale

    async def _sweep_stale_user_mounts(self) -> None:
        """Lazily unmount every desktop-style mount whose device has gone.

        Safe whoever made the mount: with its device gone there is nothing left
        to read or write through it.
        """
        for path in self._stale_user_mounts():
            if self._logger:
                self._logger.info(f"StorageSource: releasing stale mount {path}")
            try:
                await self._run(["umount", "-l", path])
            except Exception:
                pass
            try:
                os.rmdir(path)
            except OSError:
                pass

    async def _unmount_device(self, mountpoint: str) -> None:
        """Unmount mountpoint and remove the temp directory."""
        try:
            await asyncio.to_thread(
                subprocess.run, ["umount", mountpoint],
                capture_output=True, timeout=MOUNT_TIMEOUT_SECONDS,
            )
        except Exception:
            pass
        try:
            os.rmdir(mountpoint)
        except Exception:
            pass

    # ── Payload ────────────────────────────────────────────────────────

    def _read_payload(self, path: str) -> Optional[Dict[str, Any]]:
        """Read and validate decky-links.json. Returns normalised dict or None.

        Version 1 (a launch link) and version 2 (a link and/or the games on the
        medium) — see decky_links/manifest.py. ``games`` appears only when
        there are some, so a v1 payload reads exactly as it always has.
        """
        parsed = manifest_format.read(path)
        if parsed is None:
            return None
        out = {
            "version": parsed["version"],
            "uri": parsed["uri"],
            "title": parsed["title"],
            "icon": parsed["icon"],
        }
        if parsed["games"]:
            out["games"] = parsed["games"]
        return out

    # ── Startup scan ───────────────────────────────────────────────────

    async def _scan_existing_devices(self) -> None:
        """Buffer LOAD events for media already present when the plugin starts.

        Covers two cases: filesystems the system has already mounted, and — the
        common one in SteamOS game mode, which auto-mounts nothing — a disk
        sitting in a drive that we have to mount ourselves.
        """
        seen = set()

        # 1. Already-mounted filesystems.
        try:
            with open("/proc/mounts", "r") as f:
                mounts = f.readlines()
        except OSError:
            mounts = []

        for line in mounts:
            parts = line.split()
            if len(parts) < 2:
                continue
            devnode, mountpoint = parts[0], parts[1]
            if not self._is_relevant_device(devnode):
                continue
            seen.add(devnode)
            # A mount under our own prefix that survived a reload _reap_stale_mounts
            # could not clear — usually because it was busy. Taking it back means
            # pairing can remount it, and stop() will unmount it.
            self._adopt_mount(devnode, mountpoint)

            # A removable card the system already mounted is handled exactly as
            # an insert would be: the drive is recorded, its category switch is
            # honoured, and it is reported even with no payload. This branch
            # used to skip any mounted card without a payload, so an SD card in
            # the slot at boot — an EmuDeck card, which carries none — was
            # invisible until it was removed and reinserted: no drive in the
            # panel, no library card, no game count.
            if self._is_removable(devnode):
                self._note_drive(devnode)
                event = await self._handle_device_added(devnode)
                if event is not None:
                    if self._logger:
                        self._logger.info(
                            f"StorageSource: media already mounted in {devnode}"
                        )
                    self._pending.append(event)
                continue

            payload = self._read_payload(os.path.join(mountpoint, PAYLOAD_FILENAME))
            if payload is None:
                continue

            uri = payload.get("uri", "")
            self._active_media[devnode] = uri
            self._note_drive(devnode)
            if self._logger:
                self._logger.info(
                    f"StorageSource: found existing media {devnode} uri={uri}"
                )
            self._pending.append(self._load_event(
                devnode, uri, **{k: v for k, v in payload.items() if k != "uri"}
            ))

        # 2. Unmounted drives that currently hold media. Without this, a disk
        # already in the drive at startup stays invisible until it is ejected
        # and reinserted, because no udev event will ever fire for it.
        if not self._context:
            return
        try:
            for device in self._context.list_devices(subsystem="block"):
                devnode = device.device_node
                if not devnode or devnode in seen:
                    continue
                if not self._is_relevant_device(devnode):
                    continue
                # Record the drive itself before considering its media, so a
                # drive that starts up empty still shows the source as active.
                # `_drives` became a devnode→category dict when drive
                # categories landed and this call site kept using `.add()`,
                # which raised straight into the broad handler below — the
                # whole scan died at the first removable drive, so a drive
                # plugged in before the plugin started never appeared at all.
                self._note_drive(devnode)
                # Filter here as well as in _handle_device_added so the Deck's
                # internal partitions don't each log a refusal on every start.
                if not self._is_removable(devnode):
                    continue
                if not self._has_media(devnode):
                    continue
                event = await self._handle_device_added(devnode)
                if event is not None:
                    if self._logger:
                        self._logger.info(
                            f"StorageSource: media already inserted in {devnode}"
                        )
                    self._pending.append(event)
        except Exception as e:
            if self._logger:
                self._logger.warning(
                    f"StorageSource: startup device scan failed: {e}"
                )

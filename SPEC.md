# 🎴 Decky Links – Specification v1

> [!IMPORTANT]
> **Scope.** This spec was written when NFC was the only trigger, and the code
> still cites it by section (`Spec §6.4`, `Spec §7` …) — those references are
> live, and the state machine, launch rules, pairing flow, audio feedback and
> error handling below are all still what the plugin does.
>
> **Read "card" as "medium" throughout.** A disk in a drive or a QR code in
> frame is governed by the same rules as a tag on a reader. Where the two
> genuinely differ, the section says so. Sections superseded since v1 are marked
> inline. For the trigger list and architecture see [the README](README.md).

## 1. Overview

Decky Links enables launching games and other URIs on SteamOS by presenting
physical media — tapping an NFC tag, inserting a disk, showing a QR code. Each
medium carries a portable URI payload. When presented, the system launches the
associated URI if no game is currently running.

The system is designed to:

* Be portable across devices
* Avoid indexing Steam libraries
* Avoid dependence on private Steam APIs
* Use SteamOS-native behaviors for quitting games
* Provide predictable, deterministic behavior
* Be installable as a self-contained extension
* Support both native Steam games and non-Steam games

---

## 2. Core Principles

1. **URI-Based Launching**

   * Media store a `uri` string — in an NDEF record on a tag, in
     `decky-links.json` on a disk, encoded directly in a QR code.
   * The system validates URI protocol against an allowlist.
   * `steam://` URIs are launched through Steam client APIs.
   * `https://` URIs are launched through system URI handling (`xdg-open`).

2. **One Active Medium Per Source** *(superseded: was "Single Active Card")*

   * Each source holds at most one medium. A tag on the reader and a disk in the
     drive are both active at once, each with its own state.
   * A second medium on the *same* source is reported as a collision and ignored.
   * Only the medium that launched the running game may quit it.

3. **No Game Stacking**

   * If any game is running, no new URI is launched.
   * Prevents save corruption or lost progress.

4. **No Auto-Relaunch**

   * If a user manually exits a game, it does not relaunch.
   * Relaunch requires card removal and reinsertion.

5. **Steam-Native Quit Behavior**

   * On card removal during gameplay:

     * Default: Open Steam menu (Steam button)
     * Optional: Force quit (Steam button + B button hold for several seconds)

6. **Portable Media**

   * Media are writable and never permanently locked.
   * All required launch data is stored on the medium itself, so it works on any
     Deck running the plugin — there is no database to carry with it.

---

## 3. Media Payload Formats

The NFC format is specified in full because it is the most constrained.
Other media are covered in §3.5.

Decky Links is written to communicate with **ISO14443‑A** type tags.  Two
families are explicitly supported:

* **Mifare Classic 1K/4K** – the small white cards that ship with many PN532
  kits.  These require authentication with one of the well‑known default
  keys and provide 16‑byte blocks starting at block 4.  This is the original
  hardware supported by the plugin.
* **NTAG21x** (NTAG213, NTAG215, etc.) – the black game‑copy cards many users
  purchase online.  These tags do **not** implement Classic authentication and
  instead expose 4‑byte pages; the code automatically falls back to the
  NTAG read/write commands when a Classic auth attempt fails.

These two formats are functionally equivalent from the user's perspective –
both can encode a single NDEF URI record – but the plugin handles them
slightly differently under the hood.  Choosing either family will work as
long as the card has sufficient capacity for the URI (see §3.3 below).

### 3.1 Storage Format

NFC tags store a URI payload in a single **NDEF URI record** (NDEF Record Type Name `U`).

> **Implementation decision**: NDEF URI records are used instead of JSON inside a text record.
> This was a deliberate choice to maximise compatibility with standard NFC hardware, readers,
> mobile apps, and operating systems that natively understand NDEF URI records without
> requiring any custom parsing layer.

### 3.2 Format

The tag contains a single NDEF message consisting of one URI record.

Example URI stored on tag:

```
steam://rungameid/400
```

Non-Steam shortcuts use:

```
steam://rungameid/<gameID64>
```

where `<gameID64>` is Steam's 64-bit game identifier for the shortcut.

The URI is written/read using an NDEF TLV wrapper (Type `0x03` / Length / Value / `0xFE` terminator),
as is standard for Type 2 and Mifare Classic NFC tags.

### 3.3 Capacity

* `uri` (string): approved URI (see §4 allowlist)
* Must be UTF-8 encoded
* Capacity is **read from the tag**, not assumed: page 3 of an NTAG21x holds a
  capability container whose third byte is the usable size divided by 8 (144
  bytes on an NTAG213, 496 on a 215, 872 on a 216)
* A payload that does not fit is refused **before the first page write**, so a
  failed pair leaves the tag's previous value intact
* For Mifare Classic tags, writes must avoid sector trailer blocks (key/access-bit blocks)

### 3.4 Compatibility

Because the format is standard NDEF, tags written by this plugin can be read by:

* Any standard NFC reader app on Android or iOS
* Any PC/SC compatible reader with NDEF support
* Other Decky Links installations

The system must gracefully ignore tags that contain NDEF records of unexpected types.

### 3.5 Other media

Added after v1. All carry the same URI and obey the same allowlist.

| Medium | Format |
| --- | --- |
| Storage (floppy, optical, memory card, USB) | `decky-links.json` at the filesystem root: `{"version": 1, "uri": "…", "title": "…", "icon": "…"}`, or version 2, which can also list the games on the medium (§17.5). Mounted as desktop mode mounts it (udisks, `/run/media/<user>/<label>`, read-write, `nosuid,nodev`); memory cards are left for SteamOS to mount. A private read-only mount is the fallback. |
| QR code | The URI encoded directly, at error-correction level Q. Generated by the plugin rather than written to — see [the README](README.md#features). |
| MQTT / serial / file watch | The URI as a message or file, opt-in and off by default. |

---

## 4. Supported URI Types

Protocol allowlist. Only allow specific URI targets in v1:

* `steam://run/<appid>`
* `steam://rungameid/<gameID64>`
* `https://...`

Examples:

* `steam://run/400`
* `steam://rungameid/400`
* `https://example.com`

`steam://run/*` and `steam://rungameid/*` launch handling is performed by the frontend/Steam client integration.
`https://` launch handling is performed by backend system URI execution.

---

## 5. System States

### 5.1 State Definitions

#### IDLE

* No NFC reader detected.

#### READY

* NFC reader connected.
* No active card.
* No game running.

#### CARD_PRESENT

* First UID detected.
* URI parsed.
* Awaiting launch decision.

#### GAME_RUNNING

* A game is currently running.
* Active UID locked.

---

## 6. State Transitions

### 6.1 NFC Reader Connected

`IDLE → READY`

### 6.2 Card Inserted (No Game Running)

`READY → GAME_RUNNING`

Actions:

* Play scan audio
* Parse NDEF URI payload
* Launch URI
* Mark UID as active

### 6.3 Card Removed (Game Running)

Trigger:

* Default: Simulate Steam button press
* Optional: Simulate Steam + B hold

Remain in `GAME_RUNNING` until process exits.

### 6.4 Game Exits

`GAME_RUNNING → READY`

Actions:

* Clear active UID
* Do not relaunch if card still present

### 6.5 Manual Game Exit (Card Still Present)

Remain in `READY`

* No automatic relaunch

### 6.6 Card Removed While in READY

No action.

---

## 7. Pairing Mode

### 7.1 Trigger

User selects "Pair Card" while viewing a game.

### 7.2 Behavior

1. Enter pairing mode.
2. Wait for NFC tag.
3. Retrieve URI of current game.
   * Steam title: `steam://run/<appid>`
   * Non-Steam shortcut: `steam://rungameid/<gameID64>`
4. Overwrite tag payload with a new NDEF URI record.
5. Play confirmation sound.
6. Exit pairing mode.
7. Do NOT launch the game.

### 7.3 Requirements

* Writing must overwrite previous payload.
* Tag must not be permanently locked.
* Pairing mode must disable auto-launch logic temporarily.

---

## 8. Launch Rules

1. If any game is running → do not launch.
2. Only launch if:

   * No game running
   * A card is newly detected
   * No active UID already recorded
3. Only first detected UID is considered active.
4. Subsequent tag reads are ignored until:

   * Card removed AND
   * Game exited

### 8.1 Auto-Launch Setting (`auto_launch`)

* **Enabled**: tapping a valid tag launches the linked game/URI (subject to no-game-running rule).
* **Disabled**: no game launch is performed; for Steam-linked tags, the game details page is opened instead (`steam://open/games/details/<appid>`).

### 8.2 Auto-Close Setting (`auto_close`)

When a paired tag is removed while its game is running:

* **Enabled**: Decky Links requests Steam to terminate the running game.
  * For non-Steam shortcuts, termination uses the paired `rungameid`/gameID64 target.
* **Disabled**: Decky Links does not terminate the game; it opens Steam side menu flow (pause behavior).

Both `auto_launch` and `auto_close` are on by default.

---

## 9. Game Detection Requirements

The system must detect whether a game is currently running.

Acceptable strategies (implementation-defined):

* Monitor active Steam game process
* Track process spawned by URI launch
* Query Steam state if available
* Detect fullscreen game window process

The detection method must:

* Prevent multiple concurrent launches
* Detect when game has fully exited

---

## 10. NFC Reader Requirements

* Must support PC/SC compatible readers
* Must detect:

  * Tag present
  * Tag removed
* Must debounce brief removal events
* Must only consider first detected UID

---

## 11. Audio Feedback

Audio feedback should be provided for:

* Card detected — `scan.flac`
* Pairing success — `success.flac`, failure `error.flac`
* Restricted mode locking and unlocking — `lock.flac` / `unlock.flac` (§16.2.2)
* Optional: Launch initiated

Audio must be lightweight and non-intrusive.

`_play_sound` takes a filename from a fixed allowlist, never a path, and a
missing file is a logged no-op rather than an error — so a name added here
without its audio is a silent event, not a crash.

---

## 12. Error Handling

### Invalid Tag Data

If NDEF URI parsing fails:

* Play error sound
* Do not attempt launch

### Missing URI Field

* Play error sound
* Ignore tag

### Reader Disconnected During Game

* No action

---

## 13. Non-Goals (v1)

* Desktop Mode support
* Cross-platform support
* Custom UI overlays for quitting
* Tag locking

Since shipped, and no longer non-goals:

* **Multiple simultaneous media** — one per source, tracked independently.
* **Metadata storage** — storage payloads carry optional `title` and `icon`.
* **Parental restrictions** — see §16. Listed here as a non-goal in v1 on the
  grounds that a launcher should not also be a parental control. What shipped
  is narrower than that: a physical key, and one rule about which games may
  run. It is not integrated with Steam's parental controls and does not try to
  be one — see §16.4.

---

## 16. Restricted Mode

### 16.1 The key

A key is a medium carrying `decky-links://key/<token>`, where the token is 128
random bits, written through the ordinary pairing path. The device stores only
its SHA-256. Any medium the plugin can write can be a key.

Registering one is *targeted at a trigger*, for the same reason pairing a game
is (§7): with a tag on the reader and a stick in a drive, an untargeted write
goes to whichever source the backend reads first and the user cannot say which.
The panel arms the Triggers list into a key-registration state — its header
becomes "Register a key", its rows offer Register, and the Restricted Mode
button becomes Cancel — and the row pressed is the target: `register_key` takes
that `source_id`. Cancelling is local, since nothing is armed on the backend
until a trigger is chosen. A medium that
already holds a game is confirmed with a second press, since registering over
it destroys that pairing; the medium that is *already* the registered key
offers no button at all, since writing a second token over the first changes
nothing. A key wears a key glyph in the list rather than its medium's, because
it is otherwise indistinguishable from an ordinary disk or tag.

The token is committed only once the write succeeds, and any pending token is
dropped when a pairing is cancelled or re-armed — otherwise a cancelled
registration would be committed by whichever pairing succeeded next, registering
a key whose token is on no medium at all.

The scheme is deliberately outside the §4 allowlist: a control payload is not
something a tapped card may launch, so a copy reaching any other code path is
rejected as an unknown scheme. It is recognised before the allowlist is
consulted, and its token never reaches the frontend, the media registry, or any
emitted event.

### 16.2 States

Two facts, and only one of them is stored:

* **Restricted mode is on** when a key is registered (`restricted.key_hash` is
  non-empty). Registering a key switches it on; "Deregister" switches it off.
  Those are the only two moves, and they are one button: a "replace" that keeps
  restricted mode on across the swap is deregistering and registering again,
  with an intermediate state neither the user nor the backend has a use for.
* **The plugin is locked** when restricted mode is on and the key is *not*
  presented on any source. This is derived from the media registry on every
  read and never persisted.

Deriving the lock is the design. A stored `locked` flag is a second answer to a
question the registry already answers, and the two disagree the moment anything
changes while the plugin is not running — which is exactly how a user ends up
with a key that says one thing and a panel that says another. A Deck that boots
with the key out is locked because the key is out.

There is therefore no RPC that locks or unlocks, and no lock control in the
panel.

Presenting a key payload that is *not* the registered one changes nothing and is
reported to the user; it remains an ordinary medium, and may be paired to a
game like any other.

While locked, the backend refuses: pairing, `set_setting`, `set_source_setting`,
`format_media`, `set_tag_key`, `lock_sector`, `simulate_tag`, and every restricted
RPC other than reading the state.

### 16.2.1 Disabling the key

`disable_key` clears the stored hash *and* erases the payload from the medium —
`MediaSource.erase`, which storage implements by deleting `decky-links.json` and
the default implements by writing an empty URI. Both halves or neither: a medium
still carrying a token the device has forgotten reads as an unknown key forever,
and a registered hash with no medium is a lock with no key. If the erase fails
the hash is kept, so the user is told rather than left with the two out of step.

It requires the key to be present, which being unlocked already guarantees.

### 16.2.2 The trigger holding the key

While a key is registered and present, `set_source_setting` refuses any change
that would switch off the trigger it is on — the source's `enabled`, or its
`drive_kind` for storage. The panel disables that toggle to match.

Otherwise it is a one-way door: the medium unloads, the key reads as absent,
the plugin locks, and `set_source_setting` is one of the RPCs a locked plugin
refuses — so the trigger can never be switched back on, and the key cannot help
because the trigger that would read it is off. Recovery meant editing
settings.json in Desktop Mode.

Refused rather than made recoverable, because every recovery is a hole in the
lock: anything that lets a locked plugin re-enable a source is something a
locked plugin can be talked into doing. Deregistering releases the trigger.

Nothing extra is stored to know which trigger that is. The check only runs
while unlocked, which is exactly when the key is present and the registry can
say.

The key's own row carries a Deregister button as well as the Restricted Mode
section, since that row is where the user is looking when they decide the key
is in the wrong place — and it is the row whose toggle is pinned.

Locking and unlocking play `lock.flac` and `unlock.flac`, not the `success.flac`
a pairing and a launch play. The key usually comes out while the Deck is being
handed over and nobody is watching the screen, so the sound is the whole
notification and has to say which way it went.

### 16.3 The launch rule

While locked, a game may run only if a medium vouches for it:

1. a medium launched it (`MediaRegistry.launch_origin` is set), or
2. a medium naming it is presented right now.

The second clause is not redundant: with `auto_launch` disabled the plugin only
opens the game's page and the user presses Play, producing a launch with no
attribution. Comparison goes through `uri.launch_appid`, because a medium
carries a gameID64 for a non-Steam shortcut while Steam reports the app id.

Anything else is reported as `restricted_game` and terminated by the frontend,
which owns the mechanism. Evaluated only when a game *starts*: locking
mid-session never terminates the game being played.

This is a deterrent, not a boundary — the game visibly starts before it closes.

### 16.4 Why Steam's parental controls are not used

Recorded so it is not re-derived. Restricted mode once drove **Family View**,
Steam's older per-account PIN mode and the only Valve control that restricts
the account holding the library: locking called
`SteamClient.Parental.LockParentalLock`, unlocking called
`UnlockParentalLock(pin)` with a PIN stored in `settings.json`, and Family
View's allowlist decided which games could run.

All of it is gone. The client offers Family View setup only to accounts where
`wasEverEnabled` is true, so on any account that never had it — which is any
account made since — the integration restricted precisely nothing while
presenting a panel row that said otherwise. Its replacement, Steam Families,
binds *child* accounts, and a shared Deck is signed into the parent's.

What went with it: the `set_family_view_pin` RPC, the `family_view_pin`
setting (erased from disk on load, since a PIN nobody reads is still a PIN on
disk), `has_pin` in the restricted state, the `pin` field on the unlock event,
and the frontend's `familyView` module. §16.3 is the whole of "which games may
run", and no secret leaves the backend at all.

### 16.5 Non-goals within restricted mode

* Blocking Steam's own menus — the Store, Settings and Desktop Mode stay
  reachable. Steam's internal restricted mode could do it, but it is undocumented,
  frontend-only, resets on a client restart and carries a hardcoded escape PIN.
* Replacing the Steam Home view with a restricted overlay.
* Hiding other Decky Loader plugins — another plugin's UI is not this one's to
  hide, and Decky Loader has no lock of its own.
* Intercepting the STEAM button inside a running game. Not exposed to plugins.

---

## 14. Implementation Considerations (Technology-Agnostic)

The system requires:

1. NFC polling loop
2. NDEF URI read/write support
3. System URI launching capability
4. Process or game-running detection
5. Input simulation (Steam button / Steam + B)
6. Lightweight state machine controller

Key technical unknowns to validate early:

* NFC reader access in SteamOS Game Mode
* Reliable detection of running game
* Ability to simulate Steam button inputs
* Reliable removal detection without excessive polling

---

## 15. Design Constraints

* Must behave deterministically.
* Must never auto-launch over an active game.
* Must not relaunch unless card is reinserted.
* Must require no manual background service installation (v1 goal).
* Must remain minimal and stable.

---

## 17. Removable Media in the Library

Added for issue #10, step 1 of the plan recorded there. Non-Steam shortcuts
whose games live on removable media (an SD card holding an EmuDeck install, a
USB stick of ROMs) stay in the library when the media is out and fail when
launched. This hides them while their media is absent and shows them again
when it returns. On by default (`hide_absent_media_games`, shown as
**Auto-Hide**), acting only on drive types switched on — out of the box, the
Memory Card slot, which every Deck has.

### 17.0 Scope

The drive-type switches on the storage trigger (Memory Card, USB Storage, Floppy,
Optical) decide what Decky Links acts on, and the library follows them.

* A volume is **in scope** when the storage trigger is on and the switch for
  its drive type is on. Its drive type is read from udev when it is mounted and
  remembered by mount point, since a removed card has no device left to ask.
  A volume never seen mounted, or not a removable drive at all (a bind mount
  under `/mnt`), is never in scope.
* A shortcut is in scope only when every volume it needs is.
* Out of scope means **no change to SteamOS**: nothing is hidden, and anything
  the plugin hid on that volume is shown again when its drive type is switched
  off.
* `hide_absent_media_games` is a separate choice made inside that scope: with
  it off, an in-scope card is still recognised (§17.4), but nothing is hidden.

### 17.1 Availability

* A shortcut **needs** every removable volume named anywhere in its executable,
  start directory or launch options. Removable roots are `/run/media/<user>/<label>`,
  `/run/media/<label>`, `/media/<label>` and `/mnt/<name>`.
* Volumes, not full paths: shortcut strings put paths in different fields and
  often unquoted with spaces, so recovering where a path ends is guesswork,
  while the volume root is unambiguous and is what actually comes and goes.
* A shortcut is **available** when every volume it needs is present: a mount
  point, or a non-empty directory (so a plain folder under `/mnt` is never
  treated as absent, and an empty mount point left behind is).
* Shortcuts needing no removable volume are never touched.

### 17.2 Hiding

* Uses the library's Hidden collection (`collectionStore.SetAppsAsHidden`).
  Steam's interface is not patched: a shown game reappears where Steam puts it,
  in the Non-Steam tab.
* The plugin records every id it hid, and **only ever unhides ids on that
  record**. A game the user hid themselves stays hidden. An id is recorded
  only after Steam confirms it hidden.
* The record is persisted by the backend, so a crash or reboot with media out
  cannot strand games hidden. It is replayed on every pass: switching the
  setting off unhides everything on it.
* A game still running when its media goes is not hidden until it exits.
* Hidden state syncs to the Steam account. Ids another machine does not know
  are ignored there.
* Hiding is presentation, not restriction — anyone can unhide from the Hidden
  collection — so none of this refuses while restricted mode is locked, and
  restricted mode's launch rule (§16.3) is unaffected.

### 17.3 Detection

* The backend reads the mount table on the status tick and emits
  `media_volumes {volumes, added, removed}` on change. Not the storage
  source's udev events: those concern media carrying `decky-links.json`, and
  an SD card mounted by SteamOS carries none.
* Volumes already mounted when the plugin starts are not reported as added.
* A card already in the slot at startup is read like an insert: recorded as a
  present drive, held to its drive-type switch, and reported even with no
  payload. Its game count is applied after the first availability check.
* Memory cards are **never mounted by the plugin**. SteamOS mounts the slot at
  `/run/media/<user>/<label>`, which every shortcut on the card names; a mount
  of ours could prevent that. An unmounted card is waited for, and reported as
  unreadable if SteamOS has not mounted it within 30 seconds.
* Inserting a volume that makes games available shows a toast naming the
  volume and how many games it brought back.
* If Steam's hide API is missing in a future client, the feature does nothing
  and logs once.
* `media_volumes` also carries `in_scope`, and is emitted when scope changes
  without any volume moving (a drive type switched on or off).

### 17.5 Adding games from media

* **Version 2 of `decky-links.json`** lists the games on a medium, by what they
  are rather than by Steam id, so one medium works on any Deck:
  `{"version": 2, "games": [{"title", "system", "path"}]}`, optionally with the
  v1 `uri`/`title`/`icon` alongside. `path` is relative to the medium and must
  stay inside it (no absolute paths, `..` or quotes); `system` is one of a
  fixed set of emulator families. The medium never names a command.
* **Declared games are added automatically** when an in-scope medium is read —
  but only once the library is known (after the first availability check), so
  nothing is added twice, including at boot. A game is in the library when any
  shortcut names its full path, or it was added this session.
* **Media without a manifest are scanned** — `roms/<system>/` and
  `Emulation/roms/<system>/` only, by extension, bounded — and what is found is
  **offered, never added**: the row reads "N new games" with **Add**. Add lists
  the games in the medium's `decky-links.json` (so it adds itself on any other
  Deck from then on) and adds them. Refused while restricted mode is locked: it
  writes to the medium.
* **The command is the Deck's.** Per system: a template learned from an
  existing shortcut for that system (the ROM path swapped out), else EmuDeck's
  launcher scripts. A game with neither is not offered.
* Shortcuts are created by the frontend: `AddShortcut` from the bare launcher
  path, then every field set explicitly — `AddShortcut` ignores name, start
  directory and options and quotes the exe; `SetShortcutExe` stores verbatim.
* **Names and artwork** come from the medium (`decky_links/game_meta.py`):
  EmulationStation `gamelist.xml` (`<name>`, `<image>`), an image with the
  ROM's stem beside it or in `images/`/`covers/`, and for DOS zips their
  contents — a DOS Games Archive info card, `FILE_ID.DIZ`, a DOS Games Archive
  launch script, an HTML readme's `<title>`, a `.pif` title, in that order; the
  largest picture ≥160×100 as the cover (`"roms/dos/x.zip#TITLE.GIF"`) and a
  `.ico` as an icon. A manifest title other than the file-derived one is kept.
  Read without an XML parser — Decky's bundled Python has no `xml.etree`.
  Images are only served to the frontend (`get_game_art`) when the plugin
  named them in an `add_shortcuts` event. The frontend draws a portrait and a
  landscape capsule on a canvas (the image, or a card with the name) and sets
  them with `SetCustomArtworkForApp` (types 0 and 3).
* **DOSBox Pure start program.** v2 games may carry `"start": "C:\\GAME.EXE"`
  (8.3 parts only). When absent, the zip decides: a DOS Games Archive
  `Configuration: standard` script, else the one program left after dropping
  installers, tools and self-extracting archives, else one clearly named like
  the zip — or nothing, leaving DOSBox Pure's menu. On add it is written as
  `AUTOBOOT.DBP` (`"C:\\GAME.EXE\r\n-1"`, the format the core writes) into the
  game's `<stem>.pure.zip` in RetroArch's save folder, honouring
  `savefile_directory` and its sort options — never over a choice already
  there.
* Pairing a medium keeps its games list; erasing a key from it removes only the
  link. Shortcuts are never deleted — when the medium is out, Auto-Hide hides
  them.

### 17.6 Desktop-style mounts

* USB media are mounted where desktop mode would — `/run/media/<user>/<label>`,
  owned by the user. A mount whose device has gone (pulled out, or made by an
  earlier run of the plugin) is lazily unmounted on every removal and before
  every mount, so a label keeps its path and shortcuts to its games keep
  working.

### 17.4 Library cards

* An in-scope card with no `decky-links.json` whose volume is named by library
  shortcuts is a **library card**, not blank media: the row shows its game
  count, no error sound plays, and nothing launches.
* The panel row's button is **Show**, which opens the library on the
  Non-Steam tab, where these games always live (`/library/tab/DesktopApps`;
  `unifideck-nonsteam` when the Unifideck plugin has replaced the tab list).
  Not Pair: one game's link written onto a card holding dozens would launch
  that one game on every insert. The game-page pairing modal still offers
  Pair, where doing so is the explicit request.
* The count comes from the most recent availability check, which the frontend
  runs whenever any volume is in scope, whether or not hiding is on.

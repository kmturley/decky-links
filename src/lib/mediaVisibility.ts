// Hide library shortcuts whose removable media is not attached (issue #10).
//
// The Steam side, verified on a Deck (2026-11-29):
//
// - `collectionStore.SetAppsAsHidden(ids, bool)` / `BIsHidden(id)` move an app
//   in and out of the library's Hidden collection. Immediate, no restart, and
//   it works on non-Steam shortcuts. It is an internal store, not SteamClient,
//   so every use is feature-tested: if a Steam update removes it, this module
//   does nothing and nothing else is affected.
// - A hidden shortcut still launches by rungameid and still closes with
//   TerminateApp, so the launch path needs no change for hidden games.
// - Hidden state is cloud-synced to the account. Ids another machine does not
//   know are ignored there.
//
// What decides "absent" is the backend (decky_links/media_paths.py): it reads
// which removable volumes each shortcut's paths name, and whether they are
// mounted. Steam's own UI is not patched at all — an unhidden game simply
// reappears in the Non-Steam tab where Steam put it.
//
// The one rule that must not break: only ever unhide what this module hid.
// The list of those ids is kept by the backend so a crash or a reboot with a
// card out cannot strand games hidden.

import { applyGameArt } from "./gameArt";
import {
  addEventListener,
  removeEventListener,
  toaster,
  settingsRef,
  activeAppIdRef,
  subscribeToState,
  getMediaAvailability,
  getHiddenByPlugin,
  setHiddenByPlugin,
  type ShortcutPaths,
  type MediaAvailability,
} from "../shared";

declare const appStore: any;
declare const collectionStore: any;

/** `app_type` of a non-Steam shortcut. */
const SHORTCUT_APP_TYPE = 0x40000000;
/** How long one shortcut's details may take before it is skipped. Reading all
 *  1156 shortcuts on a Deck in parallel took 1.4 s. */
const DETAILS_TIMEOUT_MS = 5000;

const u32 = (id: number | string) => Number(id) >>> 0;

interface HideApi {
  setHidden(ids: number[], hidden: boolean): void;
  isHidden(id: number): boolean;
}

function hideApi(): HideApi | null {
  try {
    const store = (window as any).collectionStore ?? collectionStore;
    if (typeof store?.SetAppsAsHidden !== "function" || typeof store?.BIsHidden !== "function") {
      return null;
    }
    return {
      setHidden: (ids, hidden) => store.SetAppsAsHidden(ids, hidden),
      isHidden: (id) => !!store.BIsHidden(id),
    };
  } catch {
    return null;
  }
}

function shortcutIds(): number[] {
  try {
    const apps: any[] = appStore?.allApps ?? [];
    return apps.filter((a) => a?.app_type === SHORTCUT_APP_TYPE).map((a) => u32(a.appid));
  } catch {
    return [];
  }
}

function readShortcutPaths(appid: number): Promise<ShortcutPaths | null> {
  return new Promise((resolve) => {
    let done = false;
    let handle: any = null;
    const finish = (value: ShortcutPaths | null) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      // Deferred: the callback can fire synchronously inside Register…, before
      // `handle` has been assigned.
      setTimeout(() => handle?.unregister?.(), 0);
      resolve(value);
    };
    const timer = setTimeout(() => finish(null), DETAILS_TIMEOUT_MS);
    try {
      handle = (window as any).SteamClient.Apps.RegisterForAppDetails(appid, (d: any) => {
        finish({
          appid,
          exe: d?.strShortcutExe ?? "",
          dir: d?.strShortcutStartDir ?? "",
          opts: d?.strShortcutLaunchOptions ?? "",
        });
      });
    } catch {
      finish(null);
    }
  });
}

/** The launcher a shortcut's exe field starts with, unquoted. */
function launcherPath(exe: string): string {
  const trimmed = exe.trim();
  if (trimmed.startsWith('"')) {
    const end = trimmed.indexOf('"', 1);
    return end > 0 ? trimmed.slice(1, end) : trimmed.slice(1);
  }
  return trimmed.split(/\s+/)[0] ?? trimmed;
}

/** Create one non-Steam shortcut, exactly as described. Returns its app id.
 *
 * Verified on a Deck (2026-11-29/30): AddShortcut ignores the name, start
 * directory and launch options it is given, and wraps the exe in quotes —
 * which would mangle an exe field that carries arguments, as a learned
 * RetroArch shortcut's does. So it is created from the bare launcher path and
 * every field is then set explicitly; SetShortcutExe stores its string
 * verbatim. */
async function createShortcut(game: { title: string; exe: string; dir: string; opts: string }) {
  const apps = (window as any).SteamClient.Apps;
  const appid: number = await apps.AddShortcut(game.title, launcherPath(game.exe), game.dir, game.opts);
  apps.SetShortcutName(appid, game.title);
  apps.SetShortcutExe(appid, game.exe);
  apps.SetShortcutStartDir(appid, game.dir);
  apps.SetShortcutLaunchOptions(appid, game.opts);
  return appid;
}

function volumeLabel(volume: string): string {
  return volume.split("/").filter(Boolean).pop() ?? volume;
}

export function startMediaVisibility() {
  let active = true;
  let running = false;
  let rerun = false;
  /** Volumes inserted since the last pass that has not yet announced them. */
  let pendingAdded: string[] = [];
  /** A running game's media went away; hide it once it exits. */
  let deferredForRunningGame = false;
  let warnedUnavailable = false;
  let lastEnabled: boolean | null = null;
  /** Volumes whose drive type is switched on, as the backend last announced. */
  let inScopeVolumes: string[] = [];
  /** Display names by volume: the label a person knows, which can differ from
   *  the mount path (a Mac-named FAT stick mounts as its serial number). */
  let volumeLabels: Record<string, string> = {};

  const reconcile = async (added: string[] = []) => {
    pendingAdded.push(...added);
    if (running) {
      rerun = true;
      return;
    }
    running = true;
    try {
      do {
        rerun = false;
        const announce = pendingAdded;
        pendingAdded = [];
        await pass(announce);
      } while (rerun && active);
    } catch (e) {
      console.error("[ Decky Links ] Media visibility pass failed:", e);
    } finally {
      running = false;
    }
  };

  const pass = async (announce: string[]) => {
    if (!active) return;
    const api = hideApi();
    if (!api) {
      if (!warnedUnavailable) {
        warnedUnavailable = true;
        console.warn("[ Decky Links ] collectionStore hide API not found; hide-when-absent is inactive");
      }
      return;
    }

    const enabled = !!settingsRef.current?.hide_absent_media_games;
    const stored = (await getHiddenByPlugin()) ?? [];
    const managed = new Set(stored.map(u32));
    const ids = shortcutIds();
    const known = new Set(ids);

    // Early in startup appStore can still be empty. Pruning against an empty
    // library would forget every game this module hid, stranding them hidden
    // for good — so a pass with no shortcuts at all decides nothing.
    if (ids.length === 0) return;

    // A shortcut removed from the library takes its entry with it.
    for (const id of [...managed]) if (!known.has(id)) managed.delete(id);

    // Nothing to hide, nothing to undo, and no volume in scope to recognise
    // as a library card: no need to read a thousand shortcuts.
    if (!enabled && managed.size === 0 && inScopeVolumes.length === 0) {
      if (stored.length) await setHiddenByPlugin([]);
      return;
    }

    let availability: MediaAvailability = {};
    /** Shortcuts whose paths were actually read this pass. One that timed out
     *  is absent from `availability` for want of data, not because it no
     *  longer needs media, and must not be unhidden on that basis. */
    const read = new Set<number>();
    // Run even with hiding off: the backend keeps the per-volume game count
    // from this, which is how an in-scope card with games on it is shown as
    // a library card rather than as blank media.
    {
      const paths = (await Promise.all(ids.map(readShortcutPaths))).filter(
        (p): p is ShortcutPaths => !!p,
      );
      if (!active) return;
      for (const p of paths) read.add(p.appid);
      availability = (await getMediaAvailability(paths)) ?? {};
    }
    if (!active) return;

    const runningId = activeAppIdRef.current ? u32(activeAppIdRef.current) : null;
    deferredForRunningGame = false;

    const toHide: number[] = [];
    if (enabled) {
      for (const [key, info] of Object.entries(availability)) {
        const id = u32(key);
        // Out of scope — its drive type is switched off — is left as SteamOS
        // has it.
        if (!info.in_scope || info.available || api.isHidden(id)) continue;
        // Not from under a game that is still running. It is re-checked when
        // the game exits.
        if (id === runningId) {
          deferredForRunningGame = true;
          continue;
        }
        toHide.push(id);
      }
    }

    // Everything this module hid comes back when its media is here, when it
    // no longer names removable media at all, or when the feature is off.
    const toShow = [...managed].filter((id) => {
      if (!enabled) return true;
      const info = availability[String(id)];
      // Back when its media is here, and when its drive type is switched
      // off: out of scope means no change to SteamOS at all.
      if (info) return info.available || !info.in_scope;
      // Not in the reply: either it no longer names removable media (show
      // it), or its details never arrived (leave it until next pass).
      return read.has(id);
    });

    if (toHide.length) {
      api.setHidden(toHide, true);
      // Recorded only once Steam confirms it: SetAppsAsHidden silently drops
      // ids it has no overview for, and an id recorded but never hidden would
      // later be "unhidden" — which, if the user had hidden it themselves in
      // between, is exactly what must never happen.
      for (const id of toHide) if (api.isHidden(id)) managed.add(id);
    }
    if (toShow.length) {
      api.setHidden(toShow, false);
      for (const id of toShow) if (!api.isHidden(id)) managed.delete(id);
    }

    const next = [...managed].sort((a, b) => a - b);
    const prev = stored.map(u32).sort((a, b) => a - b);
    if (next.length !== prev.length || next.some((v, i) => v !== prev[i])) {
      await setHiddenByPlugin(next);
    }

    if (toHide.length || toShow.length) {
      console.info(
        `[ Decky Links ] Media visibility: hid ${toHide.length}, showed ${toShow.length}, managing ${next.length}`,
      );
    }

    if (enabled) {
      for (const volume of announce) {
        const count = Object.values(availability).filter(
          (info) => info.available && info.in_scope && info.volumes.includes(volume),
        ).length;
        if (count > 0) {
          toaster.toast({
            title: `${volumeLabels[volume] ?? volumeLabel(volume)} connected`,
            body: `${count} ${count === 1 ? "game" : "games"} available`,
          });
        }
      }
    }
  };

  const volumesListener = addEventListener<[
    data: {
      volumes: string[]; in_scope?: string[]; added?: string[]; labels?: Record<string, string>;
    },
  ]>(
    "media_volumes",
    (data) => {
      inScopeVolumes = data?.in_scope ?? [];
      volumeLabels = data?.labels ?? {};
      void reconcile(data?.added ?? []);
    },
  );

  // The toggle lives in settings, which arrive asynchronously at startup and
  // change from the panel. React to the switch itself, not to every update.
  const unsubscribe = subscribeToState(() => {
    const enabled = !!settingsRef.current?.hide_absent_media_games;
    if (settingsRef.current && enabled !== lastEnabled) {
      lastEnabled = enabled;
      void reconcile();
    }
  });

  // The backend decides what to add — games a medium declares, on insert, or
  // the games found on it, when the user presses Add — and only this end can
  // reach Steam to create them.
  const addListener = addEventListener<[
    data: {
      label?: string;
      games: { title: string; system?: string; exe: string; dir: string; opts: string; image?: string; icon?: string }[];
    },
  ]>("add_shortcuts", async (data) => {
    const games = data?.games ?? [];
    let added = 0;
    for (const game of games) {
      try {
        const appid = await createShortcut(game);
        added++;
        await applyGameArt(appid, game);
      } catch (e) {
        console.error(`[ Decky Links ] Could not add ${game.title}:`, e);
      }
    }
    if (added) {
      toaster.toast({
        title: `Added ${added} ${added === 1 ? "game" : "games"}`,
        body: data?.label ? `From ${data.label}` : "To your Non-Steam games",
      });
      // Let Steam settle, then re-read the library: the counts on the row and
      // what is hidden both follow from it.
      setTimeout(() => void reconcile(), 1500);
    }
  });

  return {
    stop() {
      active = false;
      unsubscribe();
      removeEventListener("media_volumes", volumesListener);
      removeEventListener("add_shortcuts", addListener);
    },
    /** Called on every change of running game. Only does anything when a
     *  pass held back from hiding the game that was running. */
    onGameChanged() {
      if (deferredForRunningGame) void reconcile();
    },
  };
}

export type MediaVisibilityHandle = ReturnType<typeof startMediaVisibility>;

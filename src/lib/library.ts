// Opening Steam's library on the Non-Steam tab (issue #10).
//
// The tab is addressed by route, `/library/tab/<id>` — Steam's own route
// builder (GamepadUI.Library.Tab), not a patch of its interface. The id is the
// part that varies, verified on a Deck (2026-11-29):
//
// - Stock Steam: the Non-Steam tab is `{ id: "DesktopApps", title:
//   "#LibraryTab_NonSteam" }`.
// - With the Unifideck plugin installed, Unifideck replaces the whole tab list
//   with its own, and its Non-Steam tab is `unifideck-nonsteam`. "DesktopApps"
//   is then not in the list at all, and the route silently falls back to the
//   first tab.
//
// An unknown id costs nothing worse than landing on the library's first tab.

import { Navigation } from "@decky/ui";

const STEAM_NON_STEAM_TAB = "DesktopApps";
const UNIFIDECK_NON_STEAM_TAB = "unifideck-nonsteam";

function unifideckLoaded(): boolean {
  try {
    const plugins: any[] = (window as any).DeckyPluginLoader?.plugins ?? [];
    return plugins.some((p) => p?.name === "Unifideck");
  } catch {
    return false;
  }
}

export function nonSteamTabId(): string {
  return unifideckLoaded() ? UNIFIDECK_NON_STEAM_TAB : STEAM_NON_STEAM_TAB;
}

/** Show the library's Non-Steam tab, closing the Quick Access menu over it. */
export function openNonSteamTab(): void {
  Navigation.Navigate(`/library/tab/${nonSteamTabId()}`);
  Navigation.CloseSideMenus();
}

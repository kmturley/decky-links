// Artwork for shortcuts Decky Links adds from a medium (issue #10).
//
// A non-Steam shortcut has no artwork of its own, and shows as a blank tile.
// Each one added gets a portrait capsule (the library grid) and a landscape
// one (recent games): the medium's own image when it has one — from
// gamelist.xml or an image beside the ROM — fitted onto a card, otherwise a
// card drawn from the game's name and system.
//
// Verified on a Deck (2026-11-30): SteamClient.Apps.SetCustomArtworkForApp
// (appid, base64, "png", type) writes userdata/<id>/config/grid/<appid>p.png
// for type 0 (portrait) and <appid>.png for type 3 (landscape), at once and
// with no restart. Drawn in the browser so no image library is needed.

import { getGameArt } from "../shared";

const PORTRAIT = { w: 600, h: 900, type: 0 };
const LANDSCAPE = { w: 920, h: 430, type: 3 };

const SYSTEM_NAMES: Record<string, string> = {
  dos: "MS-DOS",
  n64: "Nintendo 64",
  nes: "NES",
  snes: "Super Nintendo",
  gb: "Game Boy",
  gbc: "Game Boy Color",
  gba: "Game Boy Advance",
  nds: "Nintendo DS",
  gc: "GameCube",
  genesis: "Genesis",
  megadrive: "Mega Drive",
  mastersystem: "Master System",
  gamegear: "Game Gear",
  psx: "PlayStation",
};

// One hue per system, so a library of generated cards is not all one colour.
function hue(system: string): number {
  let h = 0;
  for (const ch of system) h = (h * 31 + ch.charCodeAt(0)) % 360;
  return h;
}

function loadImage(src: string): Promise<HTMLImageElement | null> {
  return new Promise((resolve) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => resolve(null);
    img.src = src;
  });
}

/** Wrap ``text`` into at most ``maxLines`` lines of ``width`` pixels. */
function wrap(ctx: CanvasRenderingContext2D, text: string, width: number, maxLines: number): string[] {
  const lines: string[] = [];
  let line = "";
  for (const word of text.split(/\s+/).filter(Boolean)) {
    const next = line ? `${line} ${word}` : word;
    if (ctx.measureText(next).width <= width || !line) {
      line = next;
    } else {
      lines.push(line);
      line = word;
    }
  }
  if (line) lines.push(line);
  if (lines.length > maxLines) {
    lines.length = maxLines;
    lines[maxLines - 1] = `${lines[maxLines - 1].replace(/\s*\S*$/, "")}…`;
  }
  return lines;
}

function fit(image: HTMLImageElement, w: number, h: number, cover: boolean) {
  const scale = cover
    ? Math.max(w / image.width, h / image.height)
    : Math.min(w / image.width, h / image.height);
  return { w: image.width * scale, h: image.height * scale, scale };
}

/** Draw ``image`` into a box; pixel art scaled up stays sharp. */
function place(ctx: CanvasRenderingContext2D, image: HTMLImageElement, x: number, y: number, w: number, h: number) {
  const f = fit(image, w, h, false);
  ctx.imageSmoothingEnabled = f.scale < 2;
  ctx.drawImage(image, x + (w - f.w) / 2, y + (h - f.h) / 2, f.w, f.h);
  ctx.imageSmoothingEnabled = true;
  return { x: x + (w - f.w) / 2, y: y + (h - f.h) / 2, w: f.w, h: f.h };
}

function drawTitle(
  ctx: CanvasRenderingContext2D,
  title: string,
  x: number,
  y: number,
  w: number,
  h: number,
  fontSize: number,
) {
  ctx.fillStyle = "#ffffff";
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.shadowColor = "rgba(0, 0, 0, 0.6)";
  ctx.shadowBlur = fontSize * 0.25;
  ctx.font = `bold ${fontSize}px "Motiva Sans", Arial, sans-serif`;
  const lines = wrap(ctx, title, w, 3);
  const lineHeight = fontSize * 1.15;
  const top = y + h / 2 - ((lines.length - 1) * lineHeight) / 2;
  lines.forEach((line, i) => ctx.fillText(line, x + w / 2, top + i * lineHeight));
  ctx.shadowBlur = 0;
}

function draw(
  size: { w: number; h: number },
  title: string,
  system: string,
  image: HTMLImageElement | null,
  icon: HTMLImageElement | null,
): string {
  const canvas = document.createElement("canvas");
  canvas.width = size.w;
  canvas.height = size.h;
  const ctx = canvas.getContext("2d")!;
  const portrait = size.h > size.w;
  const h = hue(system);
  const pad = Math.round(size.w * 0.07);
  const fontSize = Math.round(Math.min(size.w, size.h) * (portrait ? 0.1 : 0.11));

  // Box art already shaped like the tile fills it, as Steam's own does.
  if (image && portrait && image.height >= image.width * 1.2) {
    const f = fit(image, size.w, size.h, true);
    ctx.drawImage(image, (size.w - f.w) / 2, (size.h - f.h) / 2, f.w, f.h);
    return canvas.toDataURL("image/png").split(",")[1];
  }

  const bg = ctx.createLinearGradient(0, 0, size.w, size.h);
  bg.addColorStop(0, `hsl(${h}, 35%, 26%)`);
  bg.addColorStop(1, `hsl(${(h + 40) % 360}, 40%, 9%)`);
  ctx.fillStyle = bg;
  ctx.fillRect(0, 0, size.w, size.h);

  if (image) {
    // A title screen or screenshot: over a blurred, darkened copy of itself,
    // with the name below it on the portrait tile.
    const f = fit(image, size.w, size.h, true);
    ctx.filter = "blur(24px) brightness(0.45)";
    ctx.drawImage(image, (size.w - f.w) / 2, (size.h - f.h) / 2, f.w, f.h);
    ctx.filter = "none";
    if (portrait) {
      const box = place(ctx, image, pad, pad * 2, size.w - pad * 2, size.h * 0.5);
      drawTitle(ctx, title, pad, box.y + box.h + pad, size.w - pad * 2, size.h - (box.y + box.h) - pad * 3, fontSize);
    } else {
      place(ctx, image, 0, 0, size.w, size.h);
    }
  } else if (icon) {
    if (portrait) {
      const side = size.w * 0.4;
      const box = place(ctx, icon, (size.w - side) / 2, size.h * 0.16, side, side);
      drawTitle(ctx, title, pad, box.y + box.h + pad, size.w - pad * 2, size.h * 0.4, fontSize);
    } else {
      const side = size.h * 0.55;
      place(ctx, icon, pad, (size.h - side) / 2, side, side);
      drawTitle(ctx, title, pad * 2 + side, 0, size.w - side - pad * 3, size.h, fontSize);
    }
  } else {
    drawTitle(ctx, title, pad, 0, size.w - pad * 2, size.h, Math.round(fontSize * 1.2));
  }

  ctx.fillStyle = `hsl(${h}, 45%, 75%)`;
  ctx.textAlign = "center";
  ctx.font = `${Math.round(fontSize * 0.45)}px "Motiva Sans", Arial, sans-serif`;
  if (portrait) ctx.fillText(SYSTEM_NAMES[system] ?? system.toUpperCase(), size.w / 2, size.h - pad);
  return canvas.toDataURL("image/png").split(",")[1];
}

async function fetchImage(path?: string): Promise<HTMLImageElement | null> {
  if (!path) return null;
  const art = await getGameArt(path);
  return art ? loadImage(`data:${art.mime};base64,${art.data}`) : null;
}

/** Give a newly added shortcut its artwork. Never throws: a shortcut without
 *  artwork still works. */
export async function applyGameArt(
  appid: number,
  game: { title: string; system?: string; image?: string; icon?: string },
) {
  try {
    const apps = (window as any).SteamClient?.Apps;
    if (!apps?.SetCustomArtworkForApp) return;
    const image = await fetchImage(game.image);
    const icon = image ? null : await fetchImage(game.icon);
    for (const size of [PORTRAIT, LANDSCAPE]) {
      const png = draw(size, game.title, game.system ?? "", image, icon);
      await apps.SetCustomArtworkForApp(appid, png, "png", size.type);
    }
  } catch (e) {
    console.error(`[ Decky Links ] Could not set artwork for ${game.title}:`, e);
  }
}

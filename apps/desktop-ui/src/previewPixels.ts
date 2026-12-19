import type { Rect } from "./coordinates";

/** Display-only buffers. All edits are sent as points, never masks. */
export function pixelCanvas(width: number, height: number) {
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext("2d", { willReadFrequently: true });
  if (!ctx) throw new Error("Preview unavailable");
  return ctx;
}

export function readMask(image: HTMLImageElement) {
  const { naturalWidth: width, naturalHeight: height } = image;
  const ctx = pixelCanvas(width, height);
  ctx.drawImage(image, 0, 0);
  const { data } = ctx.getImageData(0, 0, width, height);
  const pixels = new Uint8Array(width * height);
  for (let i = 0; i < pixels.length; i++) pixels[i] = data[i * 4] === 255 && data[i * 4 + 3] > 0 ? 1 : 0;
  return pixels;
}

export function fullMask(
  mask: HTMLImageElement,
  width: number,
  height: number,
  crop: Rect | null,
  foreground: HTMLImageElement | null,
  background: HTMLImageElement | null,
) {
  const full = (m: HTMLImageElement) => m.naturalWidth === width && m.naturalHeight === height;
  if ((foreground && !full(foreground)) || (background && !full(background)))
    throw new Error("Invalid lock size");
  const source = readMask(mask);
  const pixels = full(mask) ? source : new Uint8Array(width * height);
  if (!full(mask)) {
    if (
      !crop ||
      crop[0] < 0 ||
      crop[1] < 0 ||
      crop[2] > width ||
      crop[3] > height ||
      crop[2] - crop[0] !== mask.naturalWidth ||
      crop[3] - crop[1] !== mask.naturalHeight
    ) {
      throw new Error("Invalid crop size");
    }
    for (let y = 0; y < mask.naturalHeight; y++) {
      pixels.set(
        source.subarray(y * mask.naturalWidth, (y + 1) * mask.naturalWidth),
        (y + crop[1]) * width + crop[0],
      );
    }
  }
  for (const lock of [foreground, background]) {
    if (!lock) continue;
    const layer = readMask(lock);
    for (let i = 0; i < pixels.length; i++) if (layer[i]) pixels[i] = lock === background ? 0 : 1;
  }
  return pixels;
}

export function extent(pixels: Uint8Array, width: number, value = 1) {
  let left = width,
    top = pixels.length,
    right = 0,
    bottom = 0,
    count = 0;
  for (let i = 0; i < pixels.length; i++) {
    if (pixels[i] !== value) continue;
    const x = i % width,
      y = Math.floor(i / width);
    if (!count) top = y;
    left = Math.min(left, x);
    right = Math.max(right, x + 1);
    bottom = y + 1;
    count++;
  }
  const bounds: Rect | null = count ? [left, top, right, bottom] : null;
  return { count, bounds };
}

export function compareMasks(current: Uint8Array, reference: Uint8Array, width: number, height: number) {
  if (current.length !== width * height || reference.length !== current.length)
    throw new Error("Mismatched mask sizes");
  const pixels = new Uint8Array(current.length);
  for (let i = 0; i < pixels.length; i++) {
    if (current[i] !== reference[i]) pixels[i] = reference[i] ? 1 : 2;
  }
  return { pixels, add: extent(pixels, width), remove: extent(pixels, width, 2) };
}

export function paintPixels(
  pixels: Uint8Array,
  width: number,
  height: number,
  colors: readonly (readonly number[])[],
  contour = false,
) {
  const ctx = pixelCanvas(width, height);
  const frame = ctx.createImageData(width, height);
  for (let i = 0; i < pixels.length; i++) {
    if (!pixels[i]) continue;
    if (
      contour &&
      i % width &&
      (i + 1) % width &&
      pixels[i - 1] &&
      pixels[i + 1] &&
      pixels[i - width] &&
      pixels[i + width]
    )
      continue;
    frame.data.set(colors[pixels[i] - 1], i * 4);
  }
  ctx.putImageData(frame, 0, 0);
  return ctx.canvas;
}

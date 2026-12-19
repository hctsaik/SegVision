import type { Rect } from "./coordinates";
import { pixelCanvas, readMask } from "./previewPixels";

export function luminance(r: number, g: number, b: number) {
  return (77 * r + 150 * g + 29 * b + 128) >> 8;
}

/** Scan in y,x order so equality retains the deterministic first coordinate. */
export function snapToEdge(
  gray: Uint8Array,
  width: number,
  x: number,
  y: number,
  limit?: Rect,
  locks: readonly Uint8Array[] = [],
): [number, number] {
  const height = gray.length / width;
  const [left, top, right, bottom] = limit ?? [0, 0, width, height];
  if (x < left || x >= right || y < top || y >= bottom) return [x, y];
  if (locks.some((lock) => lock[y * width + x])) return [x, y];
  let result: [number, number] = [x, y],
    bestDistance = 17,
    bestStrength = 0;
  for (
    let j = Math.max(0, top, y - 4);
    j < Math.min(height, bottom, y + 5);
    j++
  ) {
    for (
      let i = Math.max(0, left, x - 4);
      i < Math.min(width, right, x + 5);
      i++
    ) {
      const distance = (i - x) ** 2 + (j - y) ** 2;
      if (distance > 16 || distance > bestDistance) continue;
      const k = j * width + i;
      if (locks.some((lock) => lock[k])) continue;
      const strength =
        Math.abs(
          gray[i === width - 1 ? k : k + 1] - gray[i === 0 ? k : k - 1],
        ) +
        Math.abs(
          gray[j === height - 1 ? k : k + width] -
            gray[j === 0 ? k : k - width],
        );
      if (
        strength < 32 ||
        (distance === bestDistance && strength <= bestStrength)
      )
        continue;
      bestDistance = distance;
      bestStrength = strength;
      result = [i, j];
    }
  }
  return result;
}

const lockCache = new WeakMap<HTMLImageElement, Uint8Array>();
export function lockedPixels(layers: (HTMLImageElement | null)[]) {
  return layers.flatMap((layer) => {
    if (!layer) return [];
    let pixels = lockCache.get(layer);
    if (!pixels) {
      pixels = readMask(layer);
      lockCache.set(layer, pixels);
    }
    return [pixels];
  });
}

const cache = new WeakMap<HTMLImageElement, Uint8Array>();
export function brushPoint(
  image: HTMLImageElement,
  x: number,
  y: number,
  limits: (Rect | null)[],
  locks: (HTMLImageElement | null)[],
): [number, number] {
  const { naturalWidth: width, naturalHeight: height } = image;
  let pixels = cache.get(image);
  if (!pixels) {
    const ctx = pixelCanvas(width, height);
    ctx.drawImage(image, 0, 0);
    const { data } = ctx.getImageData(0, 0, width, height);
    pixels = new Uint8Array(width * height);
    for (let i = 0; i < pixels.length; i++)
      pixels[i] = luminance(data[i * 4], data[i * 4 + 1], data[i * 4 + 2]);
    cache.set(image, pixels);
  }
  const bounds: Rect = [0, 0, width, height];
  for (const clip of limits) {
    if (!clip) continue;
    bounds[0] = Math.max(bounds[0], clip[0]);
    bounds[1] = Math.max(bounds[1], clip[1]);
    bounds[2] = Math.min(bounds[2], clip[2]);
    bounds[3] = Math.min(bounds[3], clip[3]);
  }
  return snapToEdge(pixels, width, x, y, bounds, lockedPixels(locks));
}

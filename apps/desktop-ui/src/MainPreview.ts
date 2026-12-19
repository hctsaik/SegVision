import type { Rect } from "./coordinates";
import { fullMask, paintPixels } from "./previewPixels";

export type CanvasMode = "overlay" | "original" | "cutout" | "compare";

// Build once per asset change, never during pan, zoom or divider movement.
export function cutoutLayer(
  image: HTMLImageElement, mask: HTMLImageElement, crop: Rect | null,
  foreground: HTMLImageElement | null, background: HTMLImageElement | null,
) {
  const { naturalWidth: width, naturalHeight: height } = image;
  const pixels = fullMask(mask, width, height, crop, foreground, background);
  const layer = paintPixels(pixels, width, height, [[255, 255, 255, 255]]);
  const ctx = layer.getContext("2d")!;
  ctx.globalCompositeOperation = "source-in";
  ctx.drawImage(image, 0, 0);
  return layer;
}

export function drawCutout(
  ctx: CanvasRenderingContext2D, layer: HTMLCanvasElement,
  x: number, y: number, zoom: number, split: number,
) {
  ctx.save();
  const width = layer.width * zoom;
  const height = layer.height * zoom;
  // Clear just the cutout side to reveal the stage's transparency grid.
  ctx.beginPath();
  ctx.rect(split, 0, ctx.canvas.width, ctx.canvas.height);
  ctx.clip();
  ctx.clearRect(x, y, width, height);
  ctx.drawImage(layer, x, y, width, height);
  ctx.restore();
}

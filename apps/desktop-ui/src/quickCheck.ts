import type { Rect } from "./coordinates";

// Disposable binary buffer owned by the worker. Count 4-connected components
// and enclosed holes without creating a second full-image label array.
export function quickCheck(pixels: Uint8Array, width: number, crop: Rect | null) {
  const height = pixels.length / width;
  let fragments = 0, holes = 0;
  const [left, top, right, bottom] = crop ?? [0, 0, width, height];
  const touches = new Set<string>();
  const stack: number[] = [];
  for (let i = 0; i < pixels.length; ++i) {
    const value = pixels[i];
    if (value === 2) continue;
    let area = 0, border = false;
    function visit(index: number) {
      if (pixels[index] === value) {
        pixels[index] = 2;
        stack.push(index);
      }
    }
    visit(i);
    while (stack.length) {
      const pos = stack.pop()!;
      const x = pos % width, y = Math.floor(pos / width);
      ++area;
      if (x === 0 || y === 0 || x === width - 1 || y === height - 1) border = true;
      if (value && x >= left && x < right && y >= top && y < bottom) {
        if (x === left) touches.add("left");
        if (x === right - 1) touches.add("right");
        if (y === top) touches.add("top");
        if (y === bottom - 1) touches.add("bottom");
      }
      if (x) visit(pos - 1);
      if (x + 1 < width) visit(pos + 1);
      if (y) visit(pos - width);
      if (y + 1 < height) visit(pos + width);
    }
    if (value && area < 4) ++fragments;
    if (!value && !border) ++holes;
  }
  return { fragments, holes, edges: touches.size };
}

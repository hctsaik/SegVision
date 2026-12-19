import { describe, expect, it } from "vitest";
import { snapToEdge, luminance } from "./edgeSnap";

describe("deterministic brush snapping", () => {
  it("keeps the cursor of a flat image unchanged, also at the image boundary", () => {
    expect(luminance(255, 0, 0)).toBe(77);
    expect(luminance(0, 255, 0)).toBe(149);
    const flat = new Uint8Array(120).fill(255);
    expect(snapToEdge(flat, 12, 0, 0)).toEqual([0, 0]);
  });
  it("never pulls the brush onto or away from protected pixels", () => {
    const pixels = Uint8Array.from({ length: 120 }, (_, i) =>
      i % 12 >= 6 ? 255 : 0,
    );
    const protectedPixels = new Uint8Array(120);
    for (let y = 0; y < 10; y++) protectedPixels[y * 12 + 5] = 1;
    expect(snapToEdge(pixels, 12, 4, 4, undefined, [protectedPixels])).toEqual([
      6, 4,
    ]);
    protectedPixels[4 * 12 + 4] = 1;
    expect(snapToEdge(pixels, 12, 4, 4, undefined, [protectedPixels])).toEqual([
      4, 4,
    ]);
  });
  it("uses distance, strength, y then x within four original pixels", () => {
    const pixels = Uint8Array.from({ length: 120 }, (_, i) =>
      i % 12 >= 6 ? 255 : 0,
    );
    expect(snapToEdge(pixels, 12, 1, 4)).toEqual([5, 4]);
    expect(snapToEdge(pixels, 12, 0, 4)).toEqual([0, 4]);
    expect(snapToEdge(pixels, 12, 9, 4)).toEqual([6, 4]);
    expect(snapToEdge(pixels, 12, 9, 4, [8, 0, 12, 10])).toEqual([9, 4]);
    const pair = new Uint8Array(11 * 11);
    pair[5 * 11 + 3] = pair[5 * 11 + 7] = 150;
    expect(snapToEdge(pair, 11, 5, 5)).toEqual([4, 5]);
    pair[5 * 11 + 7] = 210;
    expect(snapToEdge(pair, 11, 5, 5)).toEqual([6, 5]);
    pair.fill(0);
    pair[3 * 11 + 5] = pair[7 * 11 + 5] = 32;
    expect(snapToEdge(pair, 11, 5, 5)).toEqual([5, 4]);
    pair[3 * 11 + 5] = pair[7 * 11 + 5] = 31;
    expect(snapToEdge(pair, 11, 5, 5)).toEqual([5, 5]);
  });
});

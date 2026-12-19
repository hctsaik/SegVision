import { expect, it } from "vitest";
import { quickCheck } from "./quickCheck";

it("counts isolated foreground, holes and crop contacts without treating a diagonal as connected", () => {
  const pixels = Uint8Array.from([
    1,0,0,0,0,0,
    0,1,1,1,0,0,
    0,1,0,1,0,0,
    0,1,1,1,0,0,
    0,0,0,0,0,0,
  ]);
  expect(quickCheck(pixels, 6, [1,1,5,5])).toEqual({ fragments:1, holes:1, edges:2 });
});
it("keeps border-connected background and four-pixel objects", () => {
  expect(quickCheck(Uint8Array.from([0,0,0,0,0,0,1,1,0,0,0,1,1,0,0,0,0,0,0,0]), 5, null))
    .toEqual({ fragments:0, holes:0, edges:0 });
});

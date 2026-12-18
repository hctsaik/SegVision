import { expect, it } from "vitest";
import { findActions, extensionPlan } from "./editActions";
const crop = [20, 10, 70, 60] as const;
const size = { width: 100, height: 80 };
it("only filters existing names and never parses commands", () => {
  expect(findActions("延伸")).toHaveLength(4);
  for (const query of ["只留下紅衣服", "save", "儲存", "延伸 20px", "向下延伸;填洞"])
    expect(findActions(query)).toEqual([]);
});
it.each(["", "0", "-1", "1.2", "abc", "1e3", "9007199254740992"])(
  "rejects invalid parameters %s",
  (value) => {
    expect(extensionPlan("bottom", value, crop, size)).toHaveProperty("reason");
  },
);
it("clips only one side and disallows exhausted boundaries", () => {
  expect(extensionPlan("bottom", "8", crop, size)).toEqual({
    delta: 8,
    coordinate: 68,
    rect: [20, 10, 70, 68],
  });
  expect(extensionPlan("left", "100", crop, size)).toEqual({
    delta: 20,
    coordinate: 0,
    rect: [0, 10, 70, 60],
  });
  expect(extensionPlan("top", "100", crop, size)).toMatchObject({ delta: 10, coordinate: 0 });
  expect(extensionPlan("right", "100", crop, size)).toMatchObject({ delta: 30, coordinate: 100 });
  expect(extensionPlan("top", "15", [0, 0, 5, 5], size)).toHaveProperty("reason");
});

import { expect, it } from "vitest";
import { matchesItem, nextItem } from "./reviewNavigation";
import type { DatasetItemSummary } from "./host";

const items = ["draft", "accepted", "needs-review", "needs-review", "unstarted"].map((status, i) => ({
  item_id: String(i),
  image_id: String(i),
  display_name: i === 2 ? "tree" : "Ski-" + i,
  class_id: "class-" + i,
  status,
})) as DatasetItemSummary[];

it("does not restart or fall back to the full list when filtered", () => {
  expect(nextItem(items, "1", "none", "all", "unfinished")).toBeUndefined();
  expect(nextItem(items, "1", " ski ", "draft", "unfinished")).toBeUndefined();
  expect(nextItem(items, "1", "ski", "all", "unfinished")?.class_id).toBe("class-4");
  expect(nextItem(items, "1", "ski", "needs-review", "review")?.item_id).toBe("3");
  expect(nextItem(items, "3", "", "all", "review")).toBeUndefined();
  expect(matchesItem(items[2], "tree", "accepted")).toBe(false);
});

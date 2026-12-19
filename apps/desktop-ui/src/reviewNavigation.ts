import type { DatasetItemSummary } from "./host";

export type Queue = "unfinished" | "review";

export function matchesItem(item: DatasetItemSummary, search: string, status: string) {
  return (
    (status === "all" || (item.status ?? "unstarted") === status) &&
    (item.display_name + " " + item.image_id).toLowerCase().includes(search.trim().toLowerCase())
  );
}

export function nextItem(
  items: DatasetItemSummary[],
  current: string | null,
  search: string,
  status: string,
  queue: Queue,
) {
  // Locate the cursor before filtering. The item may have just left the queue.
  const start = items.findIndex((item) => item.item_id === current) + 1;
  return items.find(
    (item, index) =>
      index >= start &&
      matchesItem(item, search, status) &&
      (queue === "review"
        ? item.status === "needs-review"
        : item.status !== "accepted" && item.status !== "needs-review"),
  );
}

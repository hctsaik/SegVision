import {
  cleanup,
  render,
  screen,
  fireEvent,
  waitFor,
} from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { DatasetExplorer } from "./DatasetExplorer";
import type { HostClient, WorkspaceBody } from "./host";
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
it("keeps frozen exclusions across pages and sends nothing until preflight", async () => {
  const ws = vi.fn(async (_d: string, b: WorkspaceBody) => {
    if (b.op === "thumbnail") return { token: "t" };
    if (b.op === "plan")
      return {
        plan_id: "p",
        job_id: "p",
        state: "planned",
        counts: { pending: 4998 },
        items: [],
        total: 4998,
        offset: 0,
      };
    const i = Number(b.offset ?? 0) + 1;
    return {
      query_id: "q",
      source: "accepted",
      total: 5000,
      matched: 5000,
      offset: i - 1,
      counts: { accepted: 2 },
      scanned: 5,
      items: [
        {
          item_id: "i" + i,
          display_name: i + ".png",
          status: "unstarted",
          issues: [],
          problems: ["unknown"],
        },
      ],
    };
  });
  const host = {
    workspace: ws,
    loadAsset: async () => ({ url: "blob:sample", revoke: false }),
  } as unknown as HostClient;
  render(
    <DatasetExplorer
      client={host}
      datasetId="ds"
      visible
      onClose={vi.fn()}
      onOpen={vi.fn()}
      onBusy={vi.fn()}
      snapshot={null}
      currentItemId={null}
    />,
  );
  await screen.findByText("1.png");
  fireEvent.click(screen.getByText("全選符合項目"));
  fireEvent.click(screen.getByLabelText("選取 1.png"));
  fireEvent.click(screen.getByText("下一頁"));
  await screen.findByText("65.png");
  fireEvent.click(screen.getByLabelText("選取 65.png"));
  fireEvent.click(screen.getByText("預檢批次"));
  await waitFor(() =>
    expect(ws.mock.calls.find(([, b]) => b.op === "plan")?.[1]).toMatchObject({
      query_id: "q",
      operation: "scan",
      exclude_ids: ["i1", "i65"],
    }),
  );
  expect(ws.mock.calls.some(([, b]) => b.op === "start")).toBe(false);
  expect(await screen.findByText("確認開始")).toBeTruthy();
});
it("ignores stale searches and revokes thumbnails even when a late asset arrives after closing", async () => {
  let old!: (x: unknown) => void, late!: (x: unknown) => void;
  const release = vi.fn();
  vi.stubGlobal("URL", { revokeObjectURL: release });
  try {
    const row = {
      item_id: "last-id",
      display_name: "5000.png",
      status: "unstarted",
      issues: [],
      problems: ["unknown"],
    };
    const page = {
      query_id: "q2",
      total: 5000,
      matched: 1,
      scanned: 0,
      counts: { accepted: 0 },
      items: [row],
    };
    const ws = vi.fn(async (_d: string, b: WorkspaceBody) => {
      if (b.op === "thumbnail") return { token: "t" };
      if (!b.search) return new Promise((r) => (old = r));
      return page;
    });
    const load = vi.fn(() => new Promise((r) => (late = r)));
    const host = { workspace: ws, loadAsset: load } as unknown as HostClient;
    const props = {
      client: host,
      datasetId: "ds",
      onClose: vi.fn(),
      onOpen: vi.fn(),
      onBusy: vi.fn(),
      snapshot: null,
      currentItemId: null,
    };
    const view = render(<DatasetExplorer {...props} visible />);
    await waitFor(() => expect(ws).toHaveBeenCalledTimes(1));
    fireEvent.change(screen.getByLabelText("搜尋全部影像"), {
      target: { value: "5000" },
    });
    await screen.findByText("5000.png");
    old({ ...page, items: [{ ...row, display_name: "stale.png" }] });
    await waitFor(() => expect(load).toHaveBeenCalled());
    fireEvent.click(screen.getByText("全選符合項目"));
    vi.spyOn(window, "confirm").mockReturnValue(false);
    fireEvent.change(screen.getByLabelText("搜尋全部影像"), {
      target: { value: "new search" },
    });
    expect(screen.getByLabelText("搜尋全部影像")).toHaveProperty(
      "value",
      "5000",
    );
    expect(screen.queryByText("stale.png")).toBeNull();
    view.rerender(<DatasetExplorer {...props} visible={false} />);
    late({ url: "blob:late", revoke: true });
    await waitFor(() => expect(release).toHaveBeenCalledWith("blob:late"));
  } finally {
    vi.unstubAllGlobals();
  }
});

import { afterEach, expect, it, vi } from "vitest";
import {
  cleanup,
  render,
  screen,
  fireEvent,
  waitFor,
} from "@testing-library/react";
import { BatchPanel } from "./BatchPanel";
import type { HostClient, WorkspaceBody } from "./host";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
function setup() {
  const workspace = vi.fn(async (_id: string, body: WorkspaceBody) => {
    const state = (
      {
        plan: "planned",
        start: "running",
        pause: "paused",
        resume: "running",
        cancel: "cancelled",
        retry: "completed",
        progress: "completed",
      } as Record<string, string>
    )[body.op];
    const failed = body.op === "progress" ? 1 : 0;
    const pending = state === "planned" ? 2 : 0;
    const running = ["paused", "running"].includes(state) ? 2 : 0;
    const cancelled = state === "cancelled" ? 2 : 0;
    return {
      state,
      counts: {
        pending,
        running,
        failed,
        cancelled,
        succeeded: 2 - pending - running - failed - cancelled,
      },
      total: 2,
      offset: 0,
      items: [],
      plan_id: "plan",
      job_id: "job",
    };
  });
  const pickExportFolder = vi.fn(async () => ({
    grant_id: "separate",
    display_name: "export name",
  }));
  const client = { workspace, pickExportFolder } as unknown as HostClient;
  const props = {
    client,
    selection: { query_id: "query", item_ids: ["id1", "id2"] },
    source: "draft",
    datasetId: "ds",
    currentItemId: "a",
    snapshot: null,
    count: 2,
    onError: vi.fn(),
    onRefresh: vi.fn(),
    onBusy: vi.fn(),
  };
  const view = render(<BatchPanel {...props} />);
  return { workspace, props, view };
}
async function click(s: string) {
  const button = await screen.findByRole("button", { name: s });
  await waitFor(() => expect(button).not.toHaveProperty("disabled", true));
  fireEvent.click(button);
}
it("submits only frozen plan and job ids after confirmation, and cancels after pause and resume", async () => {
  const { workspace, props, view } = setup();
  await click("預檢批次");
  expect(workspace).toHaveBeenCalledTimes(1);
  view.rerender(
    <BatchPanel
      {...props}
      selection={{ query_id: "changed", item_ids: [] }}
      count={0}
    />,
  );
  await click("確認開始");
  await click("暫停");
  await click("繼續");
  await click("取消批次");
  expect(await screen.findByText("已取消 · 2 張")).toBeTruthy();
  expect(workspace.mock.calls.map(([, b]) => b.op)).toEqual([
    "plan",
    "start",
    "pause",
    "resume",
    "cancel",
  ]);
  expect(workspace.mock.calls[1][1]).toEqual({
    op: "start",
    plan_id: "plan",
    offset: 0,
  });
  expect(workspace.mock.calls[4][1]).toMatchObject({ job_id: "job" });
  expect(props.onRefresh).toHaveBeenCalled();
  expect(props.onBusy).toHaveBeenLastCalledWith(false);
});
it("requires separate grant and resubmits only the failed job, never replacing the single-item output", async () => {
  const { workspace } = setup();
  fireEvent.change(screen.getByLabelText("批次操作"), {
    target: { value: "export" },
  });
  expect(screen.getByText("預檢批次")).toHaveProperty("disabled", true);
  await click("另選匯出資料夾");
  await click("預檢批次");
  await click("確認開始");
  await click("重試失敗項");
  expect(await screen.findByText("成功 2")).toBeTruthy();
  expect(workspace.mock.calls[0][1]).toMatchObject({
    operation: "export",
    source: "accepted",
    destination_grant_id: "separate",
  });
  expect(workspace.mock.calls.at(-1)?.[1]).toEqual({
    op: "retry",
    job_id: "job",
    offset: 0,
    destination_grant_id: "separate",
  });
});
it("does not apply the result of an old dataset to a newly mounted job", async () => {
  const { workspace, props, view } = setup();
  let complete!: () => void;
  const slow = workspace.getMockImplementation()!;
  workspace.mockImplementationOnce(async (...args) => {
    await new Promise<void>((r) => (complete = r));
    return slow(...args);
  });
  await click("預檢批次");
  view.rerender(<BatchPanel key="other" {...props} datasetId="new" />);
  complete();
  await click("預檢批次");
  expect(workspace.mock.calls[1][0]).toBe("new");
  expect(await screen.findByText("確認開始")).toBeTruthy();
  expect(props.onRefresh).not.toHaveBeenCalled();
});

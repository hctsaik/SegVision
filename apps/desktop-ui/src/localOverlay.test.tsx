import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { LocalEditor, polygonPoint } from "./LocalEditor";
import type { HostClient, Snapshot } from "./host";
afterEach(cleanup);
it("transforms zoomed coordinates and rejects letterbox hits", () => {
  expect(
    polygonPoint(50, 40, [20, 10, 120, 90], { width: 200, height: 160 }),
  ).toEqual([45, 30]);
  expect(
    polygonPoint(-1, 1, [0, 0, 10, 10], { width: 200, height: 160 }),
  ).toBeNull();
});
it("lets the user preview a typed operation but never apply it on Enter", async () => {
  const call = vi.fn(async () => ({
    choices: [{ index: 0, bbox: [1, 2, 3, 4], pixels: 4 }],
  }));
  const close = vi.fn();
  render(
    <LocalEditor
      client={{ localEdits: call } as unknown as HostClient}
      snapshot={
        {
          protocol_session_id: "s",
          revision: 1,
          selected_candidate_id: "c",
          controls: { local_edit: true },
          crop_rect_full: [0, 0, 20, 20],
        } as unknown as Snapshot
      }
      imageUrl={null}
      maskUrl={null}
      size={{ width: 20, height: 20 }}
      clip={null}
      commandMode
      onClose={close}
      onApply={vi.fn()}
      onRun={vi.fn()}
    />,
  );
  const input = screen.getByLabelText("輸入指令");
  fireEvent.change(input, { target: { value: "只保留最大區塊" } });
  fireEvent.compositionStart(input);
  fireEvent.keyDown(input, { key: "Enter" });
  expect(call).not.toHaveBeenCalled();
  fireEvent.compositionEnd(input);
  fireEvent.keyDown(input, { key: "Enter" });
  await waitFor(() => expect(call).toHaveBeenCalledTimes(1));
  expect(call.mock.calls[0]).toMatchObject([
    "s",
    1,
    expect.objectContaining({
      op: "preview",
      action: "keep_largest",
      scope: "full",
    }),
  ]);
  expect(JSON.stringify(call.mock.calls)).not.toContain("只保留");
  await screen.findByText(/保留區塊 1/);
  fireEvent.change(input, { target: { value: "只保留紅色" } });
  expect(screen.queryByText(/保留區塊 1/)).toBeNull();
  expect(screen.queryByText("確認套用")).toBeNull();
});

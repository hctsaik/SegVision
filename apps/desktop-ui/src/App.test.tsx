import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App, editRegionToCrop, operatorMessage, strokePointsToCrop } from "./App";
import type { HostClient, Snapshot } from "./host";
import { useViewStore } from "./store";

function snap(over: Partial<Snapshot> = {}): Snapshot {
  return {
    protocol_session_id: "s1",
    workflow_state: "PROPOSAL_READY",
    revision: 1,
    class_id: "part",
    candidates: [
      {
        candidate_id: "c1",
        source: "sam_box",
        capabilities: { can_refine: true, can_local_edit: true, can_commit: true },
        mask_token: "m1",
      },
    ],
    warnings: [],
    job: { job_id: null, kind: null, status: null },
    assets: { source_image: null, thumbnail: null, mask: null },
    persist: {},
    controls: { next: false, fusion: false },
    selected_candidate_id: "c1",
    ...over,
  };
}

function host(snapshot: Snapshot): HostClient {
  return {
    engineHealth: vi.fn(async () => ({
      ready: true,
      setup_state: "ready",
      backend: { name: "fake", approved: true },
    })),
    pickerOpenFolder: vi.fn(async (kind) => ({
      grant_id: kind === "output" ? "out" : "g",
      display_name: kind === "output" ? "output" : "ds",
    })),
    datasetsOpen: vi.fn(async () => ({ dataset_id: "d", class_id: "part", item_count: 1 })),
    datasetsListItems: vi.fn(async () => ({
      items: [{ item_id: "i1", image_id: "part", display_name: "part.png", class_id: "part" }],
      next_cursor: null,
    })),
    sessionsCreate: vi.fn(async () => snapshot),
    sessionsGet: vi.fn(async () => snapshot),
    sessionsLockRoi: vi.fn(async () => snapshot),
    sessionsPropose: vi.fn(async () => snapshot),
    sessionsSelect: vi.fn(async () => snapshot),
    sessionsClearSelection: vi.fn(async () => snapshot),
    sessionsRefine: vi.fn(async () => snapshot),
    sessionsDeletePrompt: vi.fn(async () => snapshot),
    sessionsLockRegion: vi.fn(async () => snapshot),
    sessionsUnlockRegion: vi.fn(async () => snapshot),
    sessionsStartNextRegion: vi.fn(async () => snapshot),
    sessionsEdit: vi.fn(async () => snapshot),
    sessionsUndo: vi.fn(async () => snapshot),
    sessionsManualEmpty: vi.fn(async () => snapshot),
    sessionsExpandRoi: vi.fn(async () => snapshot),
    sessionsAccept: vi.fn(async () => snapshot),
    sessionsNeedsReview: vi.fn(async () => snapshot),
    sessionsClose: vi.fn(async () => snapshot),
    jobsCancel: vi.fn(async () => ({})),
    loadAsset: async (token: string) => ({ url: `asset://${token}`, revoke: false }),
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

describe("App", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("restores an existing draft before exposing an editable session", async () => {
    useViewStore.setState({ snapshot: null, grantId: null, datasetId: null, items: [], currentItemId: null, uiError: null });
    const pending = snap({ workflow_state: "IMAGE_OPEN", candidates: [], draft: { state: "available", resumable: true, dirty: false } });
    const restored = snap({ workflow_state: "LOCAL_EDITING", draft: { state: "saved", resumable: true, dirty: false } });
    const client = host(pending);
    const response = deferred<Record<string, unknown>>();
    client.draftsLoad = vi.fn(() => response.promise);
    render(<App host={client} />);
    await userEvent.click(screen.getByTestId("open-dataset"));
    await userEvent.click(screen.getByText("part.png"));
    await waitFor(() => expect(client.draftsLoad).toHaveBeenCalledWith("d", "i1", undefined, "s1"));
    expect(useViewStore.getState().snapshot).toBeNull();
    await act(async () => response.resolve({ snapshot: restored, draft: { checkpoint: { version: 4 } } }));
    await waitFor(() => expect(useViewStore.getState().snapshot?.workflow_state).toBe("LOCAL_EDITING"));
    expect(screen.getByText("已恢復先前儲存的草稿。")).toBeVisible();
  });

  it("leaves a failed draft restore non-editable and reports the error", async () => {
    useViewStore.setState({ snapshot: null, grantId: null, datasetId: null, items: [], currentItemId: null, uiError: null });
    const pending = snap({ workflow_state: "IMAGE_OPEN", candidates: [], draft: { state: "available", resumable: true, dirty: false } });
    const client = host(pending);
    client.draftsLoad = vi.fn(async () => { throw new Error("草稿來源已變更，請先備份並檢查。"); });
    render(<App host={client} />);
    await userEvent.click(screen.getByTestId("open-dataset"));
    await userEvent.click(screen.getByText("part.png"));
    expect(await screen.findByTestId("operation-error")).toHaveTextContent("草稿來源已變更");
    expect(useViewStore.getState().snapshot).toBeNull();
    expect(client.sessionsClose).not.toHaveBeenCalled();
  });

  it("rejects a mask-only response from an older sidecar even if its session omits draft state", async () => {
    useViewStore.setState({ snapshot: null, grantId: null, datasetId: null, items: [], currentItemId: null, uiError: null });
    const client = host(snap({ workflow_state: "IMAGE_OPEN", candidates: [] }));
    client.datasetsListItems = vi.fn(async () => ({ items: [{ item_id: "i1", image_id: "part", display_name: "part.png", class_id: "part", status: "draft" as const }], next_cursor: null }));
    client.draftsLoad = vi.fn(async () => ({ snapshot: snap({ workflow_state: "LOCAL_EDITING" }), draft: {} }));
    render(<App host={client} />);
    await userEvent.click(screen.getByTestId("open-dataset"));
    expect(await screen.findByTestId("operation-error")).toHaveTextContent("草稿恢復失敗");
    expect(useViewStore.getState().snapshot).toBeNull();
  });

  it("shows an explicit timing-unavailable state after a clock discontinuity", async () => {
    useViewStore.setState({ snapshot: null, grantId: null, datasetId: null, items: [], currentItemId: null, uiError: null });
    const client = host(snap({ first_roi_locked_at: 999, timing_measurement_status: "not_comparable_clock_discontinuity", annotation_elapsed_seconds: null }));
    render(<App host={client} />);
    await userEvent.click(screen.getByTestId("open-dataset"));
    expect(await screen.findByTestId("roi-timing-unavailable")).toHaveTextContent("計時不可比較");
    expect(screen.queryByTestId("roi-timer")).toBeNull();
  });

  it("flushes a dirty draft before replying to the NativeApp close request", async () => {
    const originalDescriptors = new Map<PropertyKey, PropertyDescriptor | undefined>([
      ["parent", Object.getOwnPropertyDescriptor(window, "parent")],
      ["cimHost", Object.getOwnPropertyDescriptor(window, "cimHost")],
      ["confirm", Object.getOwnPropertyDescriptor(window, "confirm")],
    ]);
    const parent = { postMessage: vi.fn() };
    const confirm = vi.fn(() => true);
    Object.defineProperty(window, "parent", { configurable: true, value: parent });
    Object.defineProperty(window, "cimHost", { configurable: true, value: { chooseFile: vi.fn() } });
    Object.defineProperty(window, "confirm", { configurable: true, value: confirm });
    const restoreWindow = () => {
      for (const [key, descriptor] of originalDescriptors) {
        if (descriptor) Object.defineProperty(window, key, descriptor);
        else Reflect.deleteProperty(window, key);
      }
    };

    useViewStore.setState({
      snapshot: snap({ draft: { state: "dirty", dirty: true } }),
      grantId: null,
      datasetId: null,
      items: [],
      currentItemId: null,
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    const client = host(snap());
    client.draftsFlush = vi.fn(async () => snap({
      revision: 2,
      draft: { state: "saved", dirty: false },
    }));

    const view = render(<App host={client} />);
    try {
      await waitFor(() => {
        expect(parent.postMessage).toHaveBeenCalledWith(
          { type: "NATIVEAPP_READY", capabilities: ["close_prompt"] },
          "*",
        );
      });
      const request = new MessageEvent("message", {
        source: parent as unknown as MessageEventSource,
        origin: "file://",
        data: { type: "NATIVEAPP_CLOSE_REQUEST", request_id: "close-dirty" },
      });
      await act(async () => window.dispatchEvent(request));

      await waitFor(() => {
        expect(parent.postMessage).toHaveBeenCalledWith(
          { type: "NATIVEAPP_CLOSE_RESULT", request_id: "close-dirty", allow: true },
          "*",
        );
      });
      expect(confirm).toHaveBeenCalledWith(expect.stringContaining("尚未保存"));
      expect(client.draftsFlush).toHaveBeenCalledWith("s1", 1);
    } finally {
      view.unmount();
      restoreWindow();
    }
  });

  it("converts full-image brush samples into crop coordinates", () => {
    expect(
      strokePointsToCrop(
        [
          [17, 13],
          [8, 5],
          [99, 99],
        ],
        [8, 5, 40, 25],
      ),
    ).toEqual([
      [9, 8],
      [0, 0],
    ]);
  });

  it("converts a two-point full-image work area into crop coordinates", () => {
    expect(editRegionToCrop([14, 18, 30, 42], [10, 12, 50, 60])).toEqual([4, 6, 20, 30]);
    expect(editRegionToCrop([0, 0, 100, 100], [10, 12, 50, 60])).toEqual([0, 0, 40, 48]);
  });

  it("turns rejected MobileSAM point output into a recoverable Chinese message", () => {
    const error = JSON.stringify({
      code: "validation_failed",
      message: "refinement rejected: POINT_CONSTRAINT_VIOLATION",
    });
    expect(operatorMessage(error)).toContain("已保留上一個遮罩");
    expect(operatorMessage(error)).toContain("換個位置再點一次");
    expect(operatorMessage(error)).not.toContain("POINT_CONSTRAINT_VIOLATION");
  });

  it("opens a dataset without putting raw paths in the store", async () => {
    useViewStore.setState({
      snapshot: null,
      grantId: null,
      datasetId: null,
      items: [],
      currentItemId: null,
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    const client = host(snap({ workflow_state: "IMAGE_OPEN", revision: 0, candidates: [] }));
    render(<App host={client} />);
    await userEvent.click(screen.getByTestId("open-dataset"));
    expect(useViewStore.getState().grantId).toBe("g");
    expect(JSON.stringify(useViewStore.getState())).not.toMatch(/C:\\|\/home\//);
    expect(screen.getByText("part.png")).toBeInTheDocument();
    expect(screen.getByTestId("region-empty")).toHaveTextContent(/點兩個角建立黃框/);
  });

  it("refreshes visible work status after selecting the output folder", async () => {
    useViewStore.setState({
      snapshot: null,
      grantId: null,
      datasetId: null,
      items: [],
      currentItemId: null,
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    const client = host(snap({ workflow_state: "IMAGE_OPEN", revision: 0, candidates: [] }));
    client.datasetsWorkStatus = vi.fn(async () => ({
      dataset_id: "d",
      items: [{ item_id: "i1", status: "accepted" as const }],
      counts: { accepted: 1, draft: 0, "needs-review": 0, unstarted: 0 },
      total: 1,
    }));
    render(<App host={client} />);

    await userEvent.click(screen.getByTestId("open-dataset"));
    expect(await screen.findByTestId("item-status-i1")).toHaveTextContent("未開始");
    await userEvent.click(screen.getByTestId("choose-output"));

    await waitFor(() => expect(screen.getByTestId("item-status-i1")).toHaveTextContent("已接受"));
    expect(client.datasetsWorkStatus).toHaveBeenCalledWith("d");
    expect(screen.getByTestId("work-progress")).toHaveTextContent("已接受 1");
  });

  it("shows corrupt work separately and displays the recovery error on open", async () => {
    useViewStore.setState({ snapshot: null, grantId: null, datasetId: null, items: [], currentItemId: null, uiError: null, outputGrantId: null, outputDisplayName: null });
    const client = host(snap({ workflow_state: "IMAGE_OPEN", revision: 0, candidates: [] }));
    client.datasetsOpen = vi.fn(async () => ({ dataset_id: "d", class_id: "part", item_count: 2 }));
    client.datasetsListItems = vi.fn(async () => ({ items: [
      { item_id: "i1", image_id: "safe", display_name: "safe.png", class_id: "part" },
      { item_id: "i2", image_id: "broken", display_name: "broken.png", class_id: "part" },
    ], next_cursor: null }));
    client.datasetsWorkStatus = vi.fn(async () => ({ dataset_id: "d", items: [
      { item_id: "i1", status: "unstarted" as const },
      { item_id: "i2", status: "conflict-or-corrupt" as const },
    ], counts: { unstarted: 1, "conflict-or-corrupt": 1 }, total: 2 }));
    client.sessionsCreate = vi.fn(async (_dataset, item) => {
      if (item === "i2") throw new Error("既有標註資料損壞或衝突；請先備份並修復後重試。");
      return snap({ workflow_state: "IMAGE_OPEN", revision: 0, candidates: [] });
    });
    render(<App host={client} />);
    await userEvent.click(screen.getByTestId("open-dataset"));
    await userEvent.click(screen.getByTestId("choose-output"));
    await waitFor(() => expect(screen.getByTestId("item-status-i2")).toHaveTextContent("衝突或損壞"));
    expect(screen.getByTestId("item-status-i1")).toHaveTextContent("未開始");
    expect(screen.getByTestId("work-progress")).toHaveTextContent("未解決 1");
    await userEvent.click(screen.getByText("broken.png"));
    expect(await screen.findByTestId("operation-error")).toHaveTextContent("請先備份並修復");
  });

  it("loads additional dataset pages and reports loaded versus total items", async () => {
    useViewStore.setState({
      snapshot: null,
      grantId: null,
      datasetId: null,
      items: [],
      currentItemId: null,
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    const client = host(snap({ workflow_state: "IMAGE_OPEN", revision: 0, candidates: [] }));
    client.datasetsOpen = vi.fn(async () => ({ dataset_id: "d", class_id: "part", item_count: 3 }));
    client.datasetsListItems = vi.fn()
      .mockResolvedValueOnce({
        items: [
          { item_id: "i1", image_id: "first", display_name: "first.png", class_id: "part" },
          { item_id: "i2", image_id: "second", display_name: "second.png", class_id: "part" },
        ],
        next_cursor: "2",
      })
      .mockResolvedValueOnce({
        items: [{ item_id: "i3", image_id: "third", display_name: "third.png", class_id: "part" }],
        next_cursor: null,
      });
    render(<App host={client} />);

    await userEvent.click(screen.getByTestId("open-dataset"));
    await waitFor(() => expect(screen.getByTestId("dataset-page-status")).toHaveTextContent("已載入 2 / 3"));
    expect(screen.queryByText("third.png")).toBeNull();
    expect(screen.queryByTestId("load-all-filtered-items")).toBeNull();

    await userEvent.click(screen.getByTestId("load-more-items"));

    expect(await screen.findByText("third.png")).toBeInTheDocument();
    expect(screen.getByTestId("dataset-page-status")).toHaveTextContent("已載入 3 / 3");
    expect(screen.queryByTestId("load-more-items")).toBeNull();
    expect(client.datasetsListItems).toHaveBeenNthCalledWith(2, "d", "2");
  });

  it("loads remaining item summaries on demand to search the whole dataset", async () => {
    useViewStore.setState({
      snapshot: null,
      grantId: null,
      datasetId: null,
      items: [],
      currentItemId: null,
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    const client = host(snap({ workflow_state: "IMAGE_OPEN", revision: 0, candidates: [] }));
    client.datasetsOpen = vi.fn(async () => ({ dataset_id: "d", class_id: "part", item_count: 3 }));
    client.datasetsListItems = vi.fn()
      .mockResolvedValueOnce({
        items: [
          { item_id: "i1", image_id: "first", display_name: "first.png", class_id: "part", status: "draft" },
          { item_id: "i2", image_id: "second", display_name: "second.png", class_id: "part", status: "draft" },
        ],
        next_cursor: "2",
      })
      .mockRejectedValueOnce(new Error("temporary page failure"))
      .mockResolvedValueOnce({
        items: [{ item_id: "i3", image_id: "third", display_name: "third.png", class_id: "part", status: "accepted" }],
        next_cursor: null,
      });
    render(<App host={client} />);

    await userEvent.click(screen.getByTestId("open-dataset"));
    await waitFor(() => expect(screen.getByTestId("dataset-page-status")).toHaveTextContent("已載入 2 / 3"));
    await userEvent.type(screen.getByTestId("item-search"), "third");
    await userEvent.selectOptions(screen.getByTestId("status-filter"), "accepted");
    expect(screen.getByText("目前已載入的影像沒有符合條件的項目。")).toBeInTheDocument();
    expect(screen.getByTestId("load-all-filtered-items")).toBeInTheDocument();

    await userEvent.click(screen.getByTestId("load-all-filtered-items"));
    await waitFor(() => expect(screen.getByTestId("load-all-filtered-items")).toBeEnabled());
    expect(screen.getByTestId("dataset-page-status")).toHaveTextContent("已載入 2 / 3");
    expect(screen.getByTestId("dataset-page-error")).toHaveTextContent("temporary page failure");

    await userEvent.click(screen.getByTestId("load-all-filtered-items"));

    await waitFor(() => expect(screen.getByTestId("dataset-page-status")).toHaveTextContent("已載入 3 / 3"));
    expect(useViewStore.getState().items).toContainEqual(expect.objectContaining({ item_id: "i3", status: "accepted" }));
    expect(screen.getByTestId("item-list")).toHaveTextContent("third.png");
    expect(screen.getByTestId("item-status-i3")).toHaveTextContent("已接受");
    expect(screen.queryByTestId("dataset-page-error")).toBeNull();
    expect(screen.queryByTestId("load-all-filtered-items")).toBeNull();
    expect(client.sessionsCreate).toHaveBeenCalledTimes(1);
    expect(client.datasetsListItems).toHaveBeenNthCalledWith(3, "d", "2");
  });

  it("continues Next across a dataset page boundary", async () => {
    useViewStore.setState({
      snapshot: null,
      grantId: null,
      datasetId: null,
      items: [],
      currentItemId: null,
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    const client = host(snap());
    client.datasetsOpen = vi.fn(async () => ({ dataset_id: "d", class_id: "part", item_count: 2 }));
    client.datasetsListItems = vi.fn()
      .mockResolvedValueOnce({
        items: [{ item_id: "i1", image_id: "first", display_name: "first.png", class_id: "part" }],
        next_cursor: "1",
      })
      .mockResolvedValueOnce({
        items: [{ item_id: "i2", image_id: "second", display_name: "second.png", class_id: "part" }],
        next_cursor: null,
      });
    client.sessionsCreate = vi.fn()
      .mockResolvedValueOnce(snap({ protocol_session_id: "s1", controls: { next: true } }))
      .mockResolvedValueOnce(snap({ protocol_session_id: "s2", controls: { next: true } }));
    render(<App host={client} />);

    await userEvent.click(screen.getByTestId("open-dataset"));
    await waitFor(() => expect(useViewStore.getState().currentItemId).toBe("i1"));
    await waitFor(() => expect(client.sessionsCreate).toHaveBeenCalledTimes(1));
    await userEvent.click(screen.getByTestId("next-image"));

    await waitFor(() => expect(useViewStore.getState().currentItemId).toBe("i2"));
    expect(client.datasetsListItems).toHaveBeenNthCalledWith(2, "d", "1");
    expect(client.sessionsCreate).toHaveBeenLastCalledWith("d", "i2", false);
  });

  it("keeps paging past completed items until Next finds unfinished work", async () => {
    useViewStore.setState({
      snapshot: null,
      grantId: null,
      datasetId: null,
      items: [],
      currentItemId: null,
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    const client = host(snap());
    client.datasetsOpen = vi.fn(async () => ({ dataset_id: "d", class_id: "part", item_count: 3 }));
    client.datasetsListItems = vi.fn()
      .mockResolvedValueOnce({
        items: [{ item_id: "i1", image_id: "first", display_name: "first.png", class_id: "part", status: "accepted" }],
        next_cursor: "1",
      })
      .mockResolvedValueOnce({
        items: [{ item_id: "i2", image_id: "second", display_name: "second.png", class_id: "part", status: "accepted" }],
        next_cursor: "2",
      })
      .mockResolvedValueOnce({
        items: [{ item_id: "i3", image_id: "third", display_name: "third.png", class_id: "part" }],
        next_cursor: null,
      });
    client.sessionsCreate = vi.fn()
      .mockResolvedValueOnce(snap({ protocol_session_id: "s1", controls: { next: true } }))
      .mockResolvedValueOnce(snap({ protocol_session_id: "s3", controls: { next: true } }));
    render(<App host={client} />);

    await userEvent.click(screen.getByTestId("open-dataset"));
    await waitFor(() => expect(useViewStore.getState().currentItemId).toBe("i1"));
    await waitFor(() => expect(client.sessionsCreate).toHaveBeenCalledTimes(1));
    await userEvent.click(screen.getByTestId("next-image"));

    await waitFor(() => expect(useViewStore.getState().currentItemId).toBe("i3"));
    expect(client.datasetsListItems).toHaveBeenCalledTimes(3);
    expect(client.sessionsCreate).toHaveBeenLastCalledWith("d", "i3", false);
  });

  it("shows sidecar job status from the Tauri snapshot", () => {
    useViewStore.setState({
      snapshot: snap({ job: { job_id: "j1", kind: "propose", status: "running" } }),
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    const client = host(snap());
    render(<App host={client} />);
    expect(screen.getByTestId("job-state")).toHaveAttribute("data-kind", "propose");
    expect(screen.getByTestId("job-state")).toHaveAttribute("data-status", "running");
    expect(screen.getByTestId("job-state")).toHaveTextContent("計算遮罩 進行中");
  });

  it("renders only real candidate cards", () => {
    useViewStore.setState({ snapshot: snap(), uiError: null, outputGrantId: null, outputDisplayName: null });
    render(<App host={host(snap())} />);
    expect(screen.getByTestId("annotation-canvas")).toHaveAttribute("data-user-roi", "");
    expect(screen.getByTestId("viewer-fit")).toBeInTheDocument();
    expect(screen.getByTestId("viewer-frame-roi")).toBeDisabled();
    expect(screen.getByTestId("tool-pan")).toBeInTheDocument();
    expect(screen.getByTestId("toggle-rail")).toBeInTheDocument();
    expect(screen.getByTestId("edit-grow")).toBeDisabled();
    expect(screen.getByTestId("candidate-1")).toHaveTextContent(/選項 1/);
    expect(screen.getByTestId("region-status")).toHaveTextContent(/粉紅/);
    expect(screen.queryByTestId("candidate-2")).toBeNull();
    expect(screen.queryByTestId("candidate-3")).toBeNull();
  });

  it("offers explicit foreground and background MobileSAM point tools", async () => {
    useViewStore.setState({
      snapshot: snap({ controls: { refine: true, local_edit: true, accept: true } }),
      tool: "point",
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    render(<App host={host(snap())} />);

    expect(screen.getByTestId("tool-point")).toHaveTextContent("補選");
    expect(screen.getByTestId("tool-point-remove")).toHaveTextContent("排除");
    await userEvent.click(screen.getByTestId("tool-point-remove"));
    expect(useViewStore.getState().tool).toBe("point-remove");
    expect(screen.getByTestId("tool-point-remove")).toHaveAttribute("aria-pressed", "true");
  });

  it("offers expansion on the canvas only after a search box exists", async () => {
    const opened = snap({
      workflow_state: "IMAGE_OPEN",
      candidates: [],
      selected_candidate_id: null,
      controls: { roi: true },
    });
    const locked = snap({ revision: 2, user_roi_full: [10, 10, 30, 30], controls: { roi: true } });
    const client = host(locked);
    useViewStore.setState({ snapshot: opened, inspectorCollapsed: true });
    render(<App host={client} />);
    await waitFor(() => expect(useViewStore.getState().engine).toBe("ready"));
    const canvas = screen.getByTestId("annotation-canvas");
    const expand = screen.getByTestId("expand-roi");
    expect(expand).toBeDisabled();
    expect(screen.getByTestId("inspector-expand-roi")).toBeDisabled();
    fireEvent.keyDown(canvas, { key: "x" });
    expect(client.sessionsExpandRoi).not.toHaveBeenCalled();

    act(() => useViewStore.getState().applySnapshot(locked));
    await userEvent.click(expand);
    await waitFor(() => expect(client.sessionsExpandRoi).toHaveBeenCalledWith("s1", 2));
    fireEvent.keyDown(canvas, { key: "x" });
    await waitFor(() => expect(client.sessionsExpandRoi).toHaveBeenCalledTimes(2));
    await userEvent.click(screen.getByTestId("toggle-inspector"));
    await userEvent.click(screen.getByTestId("inspector-expand-roi"));
    await waitFor(() => expect(client.sessionsExpandRoi).toHaveBeenCalledTimes(3));
  });

  it("exposes the SAM two-point box and separate edit-area tool before local editing", async () => {
    const state = snap({
      workflow_state: "IMAGE_OPEN",
      candidates: [],
      selected_candidate_id: null,
      controls: { roi: true, local_edit: false },
    });
    useViewStore.setState({
      snapshot: state,
      tool: "roi",
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    render(<App host={host(state)} />);

    const samButton = screen.getByTestId("tool-roi");
    expect(samButton).toHaveTextContent("框選");
    expect(samButton).not.toBeDisabled();
    const editButton = screen.getByTestId("tool-edit-region");
    expect(editButton).toHaveTextContent("編輯範圍");
    expect(editButton).not.toBeDisabled();
    await userEvent.click(editButton);
    expect(useViewStore.getState().tool).toBe("edit-region");
    expect(screen.getByTestId("two-point-box-instruction")).toHaveTextContent("請點第一個角");
  });

  it("edits inside a local work area without locking or proposing a SAM ROI", async () => {
    class TestImage extends EventTarget {
      naturalWidth = 32;
      naturalHeight = 24;
      complete = true;
      src = "";
    }
    vi.stubGlobal("Image", TestImage);

    const opened = snap({
      workflow_state: "IMAGE_OPEN",
      revision: 0,
      candidates: [],
      selected_candidate_id: null,
      assets: { source_image: "source", thumbnail: null, mask: null },
      controls: { roi: true, local_edit: false },
    });
    const manual = snap({
      ...opened,
      workflow_state: "MANUAL_EMPTY",
      user_roi_full: [4, 5, 19, 16],
      crop_rect_full: [0, 0, 32, 24],
      candidates: [
        {
          candidate_id: "manual-empty",
          source: "manual_empty",
          capabilities: { can_refine: false, can_local_edit: true, can_commit: false },
          mask_token: "manual-empty-mask",
        },
      ],
      selected_candidate_id: "manual-empty",
      controls: { roi: true, local_edit: true },
    });
    const edited = snap({
      ...manual,
      workflow_state: "LOCAL_EDITING",
      revision: 1,
      candidates: [
        {
          candidate_id: "manual-edited",
          source: "manual_edit",
          capabilities: { can_refine: false, can_local_edit: true, can_commit: true },
          mask_token: "manual-edited-mask",
        },
      ],
      selected_candidate_id: "manual-edited",
    });
    const client = host(opened);
    client.sessionsManualEmpty = vi.fn(async () => manual);
    client.sessionsEdit = vi.fn(async () => edited);
    useViewStore.setState({
      snapshot: opened,
      tool: "roi",
      engine: "ready",
      uiError: null,
      items: [],
      currentItemId: null,
      grantId: null,
      datasetId: null,
      outputGrantId: null,
      outputDisplayName: null,
      viewport: { zoom: 1, panX: 0, panY: 0, dpr: 1 },
    });

    render(<App host={client} />);
    const canvas = screen.getByTestId("annotation-canvas");
    await waitFor(() => expect(canvas).toHaveAttribute("data-image-width", "32"));
    act(() => useViewStore.getState().setViewport({ zoom: 1, panX: 0, panY: 0, dpr: 1 }));
    vi.spyOn(canvas, "getBoundingClientRect").mockReturnValue({
      left: 0,
      top: 0,
      width: 32,
      height: 24,
      right: 32,
      bottom: 24,
      x: 0,
      y: 0,
      toJSON: () => ({}),
    });
    const pointer = (type: string, x: number, y: number) => {
      const event = new MouseEvent(type, { bubbles: true, clientX: x, clientY: y, button: 0 });
      Object.defineProperties(event, { pointerId: { value: 7 } });
      fireEvent(canvas, event);
    };

    await userEvent.click(screen.getByTestId("tool-edit-region"));
    await act(async () => {
      pointer("pointerdown", 4, 5);
      pointer("pointerup", 4, 5);
    });
    expect(screen.getByTestId("two-point-corner-1")).toBeInTheDocument();
    await act(async () => {
      pointer("pointerdown", 18, 15);
      pointer("pointerup", 18, 15);
    });
    expect(screen.getByTestId("edit-region-overlay")).toBeInTheDocument();
    expect(client.sessionsLockRoi).not.toHaveBeenCalled();
    expect(client.sessionsPropose).not.toHaveBeenCalled();
    expect(client.sessionsManualEmpty).not.toHaveBeenCalled();

    await userEvent.click(screen.getByTestId("tool-brush"));
    await userEvent.click(screen.getByTestId("brush-radius-2"));
    await act(async () => {
      pointer("pointerdown", 3, 6);
      pointer("pointerup", 3, 6);
    });

    await waitFor(() => expect(client.sessionsEdit).toHaveBeenCalledTimes(1));
    expect(client.sessionsManualEmpty).toHaveBeenCalledWith("s1", 0, [4, 5, 19, 16]);
    expect(client.sessionsEdit).toHaveBeenCalledWith(
      "s1",
      0,
      "brush",
      [[3, 6]],
      2,
      [4, 5, 19, 16],
    );
    expect(client.sessionsLockRoi).not.toHaveBeenCalled();
    expect(client.sessionsPropose).not.toHaveBeenCalled();

    // A later SAM crop can be disjoint from this UI-only work area. `null`
    // would mean an unrestricted edit to the sidecar, so that stroke must be
    // dropped rather than sent without its clip.
    act(() =>
      useViewStore.getState().applySnapshot(
        snap({
          ...edited,
          revision: 2,
          crop_rect_full: [20, 0, 32, 24],
        }),
      ),
    );
    await act(async () => {
      pointer("pointerdown", 22, 6);
      pointer("pointerup", 22, 6);
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(client.sessionsEdit).toHaveBeenCalledTimes(1);
  });

  it("keeps SAM point tools visible with a Chinese reason after manual editing", async () => {
    const state = snap({
      workflow_state: "LOCAL_EDITING",
      controls: { refine: false, local_edit: true },
      candidates: [
        {
          candidate_id: "manual-1",
          source: "manual_edit",
          capabilities: { can_refine: false, can_local_edit: true, can_commit: true },
          mask_token: "manual-mask",
        },
      ],
      selected_candidate_id: "manual-1",
    });
    useViewStore.setState({
      snapshot: state,
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    const client = host(state);
    render(<App host={client} />);

    expect(screen.getByTestId("tool-point")).toBeDisabled();
    expect(screen.getByTestId("tool-point-remove")).toBeDisabled();
    expect(screen.getByTestId("sam-tool-reason")).toHaveTextContent("SAM 點選已暫停");
    expect(screen.getByTestId("sam-tool-reason")).toHaveTextContent("復原");
    await userEvent.click(screen.getByTestId("return-to-sam"));
    await waitFor(() => expect(client.sessionsUndo).toHaveBeenCalledWith("s1", 1));
  });

  it("undoes all consecutive manual strokes before re-enabling SAM", async () => {
    const manual = snap({
      workflow_state: "LOCAL_EDITING",
      controls: { refine: false, local_edit: true },
      candidates: [
        {
          candidate_id: "manual-2",
          source: "manual_edit",
          capabilities: { can_refine: false, can_local_edit: true, can_commit: true },
          mask_token: "manual-mask-2",
        },
      ],
      selected_candidate_id: "manual-2",
    });
    const previous = { ...manual, candidates: [{ ...manual.candidates[0], candidate_id: "manual-1" }], selected_candidate_id: "manual-1" };
    const sam = snap({ controls: { refine: true, local_edit: true } });
    useViewStore.setState({ snapshot: manual, uiError: null, outputGrantId: null, outputDisplayName: null });
    const client = host(manual);
    client.sessionsUndo = vi.fn()
      .mockResolvedValueOnce(previous)
      .mockResolvedValueOnce(sam);
    render(<App host={client} />);

    await userEvent.click(screen.getByTestId("return-to-sam"));
    await waitFor(() => expect(client.sessionsUndo).toHaveBeenCalledTimes(2));
    expect(useViewStore.getState().tool).toBe("point");
  });

  it("offers a true one-pixel pencil option for local repair", async () => {
    useViewStore.setState({
      snapshot: snap({ controls: { refine: true, local_edit: true } }),
      tool: "brush",
      brushRadius: 2,
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    render(<App host={host(snap())} />);

    const pencil = screen.getByTestId("brush-radius-0");
    expect(screen.getByTestId("brush-radius-1")).toHaveTextContent("3px");
    expect(screen.getByTestId("brush-radius-2")).toHaveTextContent("5px");
    expect(pencil).toHaveTextContent("1px 鉛筆");
    await userEvent.click(pencil);
    expect(useViewStore.getState().brushRadius).toBe(0);
  });

  it("selects and deletes a prompt by its authoritative point id", async () => {
    const state = snap({
      controls: { refine: true, local_edit: true, delete_prompt: true },
      prompt_points: [{ point_id: "p-1", x: 31, y: 42, label: 1 }],
    });
    useViewStore.setState({
      snapshot: state,
      selectedPromptId: null,
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    const client = host(state);
    client.sessionsDeletePrompt = vi.fn(async () => ({ ...state, prompt_points: [] }));
    render(<App host={client} />);

    await userEvent.click(screen.getByTestId("prompt-chip-0"));
    expect(useViewStore.getState().selectedPromptId).toBe("p-1");
    await userEvent.click(screen.getByTestId("delete-prompt"));
    await waitFor(() =>
      expect(client.sessionsDeletePrompt).toHaveBeenCalledWith("s1", 1, "p-1"),
    );
  });

  it.each(["selection", "tool", "session", "valid"])(
    "handles a pending prompt move after %s",
    async (change) => {
      class TestImage extends EventTarget { naturalWidth = 100; naturalHeight = 100; complete = true; src = ""; }
      vi.stubGlobal("Image", TestImage);
      const state = snap({
        assets: { source_image: "source", thumbnail: null, mask: null },
        controls: { refine: true, delete_prompt: true },
        prompt_points: [
          { point_id: "p-1", x: 10, y: 10, label: 1 },
          { point_id: "p-2", x: 70, y: 70, label: 0 },
        ],
      });
      const client = host(state);
      client.sessionsUpdatePrompt = vi.fn(async () => state);
      useViewStore.setState({ snapshot: state, selectedPromptId: null, tool: "point", engine: "ready", uiError: null, items: [], currentItemId: null, outputGrantId: null, outputDisplayName: null });
      render(<App host={client} />);
      const canvas = screen.getByTestId("annotation-canvas");
      await waitFor(() => expect(canvas).toHaveAttribute("data-image-width", "100"));
      act(() => useViewStore.getState().setViewport({ zoom: 1, panX: 0, panY: 0, dpr: 1 }));
      vi.spyOn(canvas, "getBoundingClientRect").mockReturnValue({ left: 0, top: 0, width: 100, height: 100, right: 100, bottom: 100, x: 0, y: 0, toJSON: () => ({}) });
      await userEvent.click(screen.getByTestId("prompt-chip-0"));
      await userEvent.click(screen.getByTestId("move-prompt"));
      if (change === "selection") {
        await userEvent.click(screen.getByTestId("prompt-chip-1"));
      } else if (change === "tool") {
        await userEvent.click(screen.getByTestId("tool-point"));
        await userEvent.click(screen.getByTestId("prompt-chip-0"));
      } else if (change === "session") {
        await act(async () => useViewStore.setState({ snapshot: { ...state, protocol_session_id: "s2" }, selectedPromptId: "p-1" }));
      }
      const event = new MouseEvent("pointerdown", { bubbles: true, clientX: 40, clientY: 50, button: 0 });
      Object.defineProperty(event, "pointerId", { value: 7 });
      await act(async () => fireEvent(canvas, event));
      if (change === "valid") {
        await waitFor(() => expect(client.sessionsUpdatePrompt).toHaveBeenCalledWith("s1", 1, "p-1", 40, 50));
      } else {
        expect(client.sessionsUpdatePrompt).not.toHaveBeenCalled();
      }
    },
  );

  it.each(["success", "failure"])("relabels a prompt with stable identity and preserves state on %s", async (outcome) => {
    const state = snap({ controls: { refine: true }, prompt_points: [{ point_id: "p-1", x: 10, y: 11, label: 0 }] });
    const client = host(state);
    client.sessionsUpdatePrompt = vi.fn(async () => {
      if (outcome === "failure") throw new Error("replay failed");
      return { ...state, revision: 2, prompt_points: [{ point_id: "p-1", x: 10, y: 11, label: 1 as const }] };
    });
    useViewStore.setState({ snapshot: state, selectedPromptId: null, tool: "point", engine: "ready", uiError: null, items: [], currentItemId: null, outputGrantId: null, outputDisplayName: null });
    render(<App host={client} />);
    await userEvent.click(screen.getByTestId("prompt-chip-0"));
    await userEvent.click(screen.getByTestId("relabel-prompt-foreground"));
    await waitFor(() => expect(client.sessionsUpdatePrompt).toHaveBeenCalledWith("s1", 1, "p-1", undefined, undefined, 1));
    if (outcome === "success") {
      await waitFor(() => expect(useViewStore.getState().snapshot?.revision).toBe(2));
      expect(useViewStore.getState().snapshot?.prompt_points?.[0].label).toBe(1);
    } else {
      expect(await screen.findByTestId("operation-error")).toHaveTextContent("replay failed");
      expect(useViewStore.getState().snapshot).toEqual(state);
    }
    expect(useViewStore.getState().selectedPromptId).toBe("p-1");
  });

  it("wires frozen-region controls to the host", async () => {
    const state = snap({
      controls: { lock_region: true, unlock_region: true, next_region: true, merge_regions: true },
      frozen_regions: [{ region_id: "r-1", label: 1, pixel_count: 25 }],
      pass_index: 2,
    });
    useViewStore.setState({
      snapshot: state,
      tool: "point",
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    const client = host(state);
    client.sessionsLockRegion = vi.fn(async () => state);
    client.sessionsUnlockRegion = vi.fn(async () => ({ ...state, frozen_regions: [] }));
    client.sessionsStartNextRegion = vi.fn(async () => ({ ...state, pass_index: 3 }));
    client.sessionsEdit = vi.fn(async () => state);
    render(<App host={client} />);

    expect(screen.getByTestId("region-work-panel")).toHaveTextContent("已鎖定 1 個區塊");
    expect(screen.getByTestId("region-work-panel")).toHaveTextContent("第 2 輪");
    await userEvent.click(screen.getByTestId("lock-region"));
    expect(useViewStore.getState().tool).toBe("lock-region");
    await userEvent.click(screen.getByTestId("unlock-region"));
    await waitFor(() =>
      expect(client.sessionsUnlockRegion).toHaveBeenCalledWith("s1", 1, "r-1"),
    );
    await userEvent.click(screen.getByTestId("next-region"));
    await waitFor(() => expect(client.sessionsStartNextRegion).toHaveBeenCalled());
    await userEvent.click(screen.getByTestId("merge-regions"));
    await waitFor(() =>
      expect(client.sessionsEdit).toHaveBeenCalledWith("s1", 1, "merge"),
    );
  });

  it("unlocks the Frozen region selected in the Dropbox", async () => {
    const state = snap({
      controls: { lock_region: true, unlock_region: true, next_region: true },
      frozen_regions: [
        { region_id: "r-1", label: 1, pixel_count: 25 },
        { region_id: "r-2", label: 0, pixel_count: 11 },
      ],
    });
    useViewStore.setState({ snapshot: state, uiError: null, outputGrantId: null, outputDisplayName: null });
    const client = host(state);
    client.sessionsUnlockRegion = vi.fn(async () => ({ ...state, frozen_regions: [state.frozen_regions![0]!] }));
    render(<App host={client} />);

    const select = screen.getByTestId("frozen-region-select");
    expect(select).toHaveValue("r-2");
    await userEvent.selectOptions(select, "r-1");
    await userEvent.click(screen.getByTestId("unlock-region"));
    await waitFor(() =>
      expect(client.sessionsUnlockRegion).toHaveBeenCalledWith("s1", 1, "r-1"),
    );
  });

  it("shows repeated crop-edge warnings once in Chinese", () => {
    const warning = {
      code: "TOUCHES_WORK_CROP_EDGE",
      message: "foreground touches the padded work-crop boundary",
    };
    useViewStore.setState({
      snapshot: snap({ warnings: [warning, warning, warning] }),
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    render(<App host={host(snap())} />);

    const list = screen.getByTestId("session-warnings");
    expect(list.children).toHaveLength(1);
    expect(list).toHaveTextContent("遮罩碰到工作區邊界");
    expect(list).not.toHaveTextContent("foreground touches");
  });

  it("requires separate warning confirmation for the selected mask and current revision", async () => {
    const warning = { code: "TOUCHES_WORK_CROP_EDGE", message: "crop edge" };
    const base = snap();
    const initial = snap({
      ...base,
      warnings: [warning],
      candidates: [{ ...base.candidates[0], warnings: [warning] }],
      controls: { accept: true, needs_review: true },
    });
    const client = host(initial);
    useViewStore.setState({
      snapshot: initial, outputGrantId: "out", inspectorCollapsed: true, uiError: null,
    });
    render(<App host={client} />);
    const checkbox = screen.getByRole("checkbox", { name: "已檢查邊緣" });
    expect(checkbox).toHaveAccessibleDescription(/藍線.*檢查.*漏切/);
    const save = screen.getByTestId("save-bar-accept");
    expect(save).toBeDisabled();
    expect(screen.getByTestId("save-and-next")).toBeDisabled();
    expect(screen.getByTestId("save-bar-review")).toBeEnabled();
    fireEvent.keyDown(screen.getByTestId("annotation-canvas"), { key: " " });
    expect(screen.getByTestId("operation-error")).toHaveTextContent("請檢查目前的遮罩");
    expect(client.sessionsAccept).not.toHaveBeenCalled();
    expect(client.pickerOpenFolder).not.toHaveBeenCalled();

    await userEvent.click(checkbox);
    expect(save).toBeEnabled();
    act(() => useViewStore.getState().applySnapshot({ ...initial, revision: 2 }));
    expect(checkbox).not.toBeChecked();
    expect(save).toBeDisabled();
    await userEvent.click(checkbox);
    await userEvent.click(save);
    await waitFor(() =>
      expect(client.sessionsAccept).toHaveBeenCalledWith("s1", 2, [warning.code], "out", false),
    );
  });

  it("does not require edge confirmation when only an unselected candidate touches the edge", async () => {
    const warning = { code: "TOUCHES_WORK_CROP_EDGE", message: "crop edge" };
    const candidate = snap().candidates[0];
    const snapshot = snap({
      warnings: [warning],
      candidates: [
        { ...candidate, warnings: [] },
        { ...candidate, candidate_id: "c2", warnings: [warning] },
      ],
      controls: { accept: true },
    });
    const client = host(snapshot);
    useViewStore.setState({ snapshot, outputGrantId: "out" });
    render(<App host={client} />);
    expect(screen.queryByTestId("confirm-mask-warnings")).not.toBeInTheDocument();
    await userEvent.click(screen.getByTestId("save-bar-accept"));
    await waitFor(() => expect(client.sessionsAccept).toHaveBeenCalledWith("s1", 1, [], "out", false));
  });

  it("switches candidates and can clear the authoritative selection", async () => {
    const secondCandidate = {
      candidate_id: "c2",
      source: "sam_box",
      capabilities: { can_refine: true, can_local_edit: true, can_commit: true },
      mask_token: "m2",
    };
    const initial = snap({ candidates: [...snap().candidates, secondCandidate] });
    useViewStore.setState({
      snapshot: initial,
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    const client = host(initial);
    client.sessionsSelect = vi.fn(async (_session, _revision, candidateId) =>
      snap({ candidates: initial.candidates, selected_candidate_id: candidateId }),
    );
    client.sessionsClearSelection = vi.fn(async () =>
      snap({
        candidates: initial.candidates,
        selected_candidate_id: null,
        controls: { accept: false, refine: false, local_edit: false },
      }),
    );
    render(<App host={client} />);

    await userEvent.click(screen.getByTestId("candidate-2"));
    await waitFor(() =>
      expect(useViewStore.getState().snapshot?.selected_candidate_id).toBe("c2"),
    );
    expect(client.sessionsSelect).toHaveBeenCalledWith("s1", 1, "c2");

    await userEvent.click(screen.getByTestId("cancel-candidate-selection"));
    await waitFor(() =>
      expect(useViewStore.getState().snapshot?.selected_candidate_id).toBeNull(),
    );
    expect(client.sessionsClearSelection).toHaveBeenCalledWith("s1", 1);
    expect(screen.queryByTestId("cancel-candidate-selection")).toBeNull();
  });

  it("disables next until durable outcome", () => {
    useViewStore.setState({
      snapshot: snap({ controls: { next: false } }),
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    render(<App host={host(snap())} />);
    expect(screen.getByTestId("next-image")).toBeDisabled();
  });

  it("treats cancelling the dataset chooser as informational", async () => {
    useViewStore.setState({
      snapshot: null,
      uiError: null,
      items: [],
      currentItemId: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    const client = host(snap());
    client.pickerOpenFolder = vi.fn(async () => {
      throw JSON.stringify({ code: "grant_invalid", message: "folder access was cancelled" });
    });
    render(<App host={client} />);
    await userEvent.click(screen.getByTestId("open-dataset"));
    expect(await screen.findByText("已取消選夾，保留目前的工作。")).toHaveAttribute("role", "status");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("preserves a dirty draft when the operator elects to discard but cancels the new folder picker", async () => {
    const current = snap({ draft: { state: "pending", dirty: true, draft_id: "draft-1" } });
    useViewStore.setState({
      snapshot: current, datasetId: "d", currentItemId: "i1", items: [], uiError: null,
      outputGrantId: "out", outputDisplayName: "output",
    });
    const client = host(current);
    client.pickerOpenFolder = vi.fn(async () => { throw new Error("folder access was cancelled"); });
    client.draftsDiscard = vi.fn(async () => ({ discarded: true }));
    render(<App host={client} />);
    await userEvent.click(screen.getByTestId("open-dataset"));
    expect(screen.getByRole("dialog")).toBeVisible();
    expect(client.pickerOpenFolder).not.toHaveBeenCalled();
    await userEvent.click(screen.getByTestId("dirty-discard"));
    expect(await screen.findByText("已取消選夾，保留目前的工作。")).toBeVisible();
    expect(client.draftsDiscard).not.toHaveBeenCalled();
    expect(client.sessionsClose).not.toHaveBeenCalled();
    expect(useViewStore.getState().snapshot?.draft?.dirty).toBe(true);
  });

  it("opens the folder picker from Accept when no grant is set", async () => {
    useViewStore.setState({
      snapshot: snap({ controls: { accept: true, needs_review: true, next: false } }),
      outputGrantId: null,
      outputDisplayName: null,
      uiError: null,
    });
    const client = host(snap());
    client.sessionsAccept = vi.fn(async () => snap({ workflow_state: "ACCEPTED" }));
    render(<App host={client} />);

    const save = screen.getByTestId("save-bar-accept");
    expect(save).toBeEnabled();
    expect(save).toHaveAccessibleName("選擇資料夾並儲存");
    await userEvent.click(save);

    await waitFor(() => expect(client.pickerOpenFolder).toHaveBeenCalledWith("output"));
    await waitFor(() =>
      expect(client.sessionsAccept).toHaveBeenCalledWith("s1", 1, [], "out", false),
    );
  });

  it("does not Accept when the folder picker is cancelled", async () => {
    useViewStore.setState({
      snapshot: snap({ controls: { accept: true, needs_review: true, next: false } }),
      outputGrantId: null,
      outputDisplayName: null,
      uiError: null,
    });
    const client = host(snap());
    client.pickerOpenFolder = vi.fn(async () => {
      throw JSON.stringify({ code: "grant_invalid", message: "folder access was cancelled" });
    });
    client.sessionsAccept = vi.fn(async () => snap({ workflow_state: "ACCEPTED" }));
    render(<App host={client} />);
    await userEvent.click(screen.getByTestId("save-bar-accept"));
    expect(await screen.findByText("已取消選夾，保留原有的儲存設定。")).toHaveAttribute("role", "status");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(client.sessionsAccept).not.toHaveBeenCalled();
  });

  it("shows the durable non-training Needs Review outcome and allows the next image", async () => {
    const before = snap({ controls: { accept: true, needs_review: true, next: false } });
    const reviewed = snap({
      workflow_state: "NEEDS_REVIEW",
      revision: 2,
      persist: { kind: "needs_review", training_eligible: false },
      controls: { accept: false, needs_review: false, next: true },
    });
    useViewStore.setState({
      snapshot: before,
      outputGrantId: "out",
      outputDisplayName: "review-output",
      uiError: null,
      items: [],
    });
    const client = host(before);
    client.sessionsNeedsReview = vi.fn(async () => reviewed);
    render(<App host={client} />);

    await userEvent.click(screen.getByTestId("needs-review"));

    expect(await screen.findByTestId("review-saved-bar")).toHaveTextContent(/已送交複核/);
    expect(screen.getByTestId("review-saved-bar")).toHaveTextContent(/未納入訓練/);
    expect(screen.getByTestId("next-after-review")).toBeEnabled();
    expect(client.sessionsNeedsReview).toHaveBeenCalledWith("s1", 1, "needs review", "out");
  });

  it("does not show a saved outcome when Accept persistence fails", async () => {
    const before = snap({ controls: { accept: true, needs_review: true, next: false } });
    useViewStore.setState({
      snapshot: before,
      outputGrantId: "out",
      outputDisplayName: "output",
      uiError: null,
      items: [],
    });
    const client = host(before);
    client.sessionsAccept = vi.fn(async () => {
      throw new Error("disk full");
    });
    render(<App host={client} />);

    await userEvent.click(screen.getByTestId("accept"));

    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByTestId("saved-bar")).not.toBeInTheDocument();
    expect(screen.queryByText("已儲存遮罩。")).not.toBeInTheDocument();
  });

  it("removes host-private persistence paths before storing a snapshot", () => {
    const privatePath = "C:\\private-output\\part.json";
    useViewStore.getState().applySnapshot({
      ...snap(),
      persist: {
        kind: "accepted",
        training_eligible: true,
        path: privatePath,
      } as unknown as Snapshot["persist"],
    });

    expect(JSON.stringify(useViewStore.getState())).not.toContain(privatePath);
  });

  it("discards an older image-open response after a faster item switch", async () => {
    useViewStore.setState({
      snapshot: null,
      grantId: null,
      datasetId: null,
      items: [],
      currentItemId: null,
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    const first = deferred<Snapshot>();
    const second = deferred<Snapshot>();
    const client = host(snap());
    client.datasetsListItems = vi.fn(async () => ({
      items: [
        { item_id: "i1", image_id: "first", display_name: "first.png", class_id: "part" },
        { item_id: "i2", image_id: "second", display_name: "second.png", class_id: "part" },
      ],
      next_cursor: null,
    }));
    client.sessionsCreate = vi.fn((_datasetId, itemId) =>
      itemId === "i1" ? first.promise : second.promise,
    );
    render(<App host={client} />);

    await userEvent.click(screen.getByTestId("open-dataset"));
    await userEvent.click(screen.getByText("first.png"));
    await userEvent.click(screen.getByText("second.png"));

    await act(async () => second.resolve(snap({ protocol_session_id: "s2", revision: 0 })));
    await waitFor(() => expect(useViewStore.getState().snapshot?.protocol_session_id).toBe("s2"));
    await act(async () => first.resolve(snap({ protocol_session_id: "s1", revision: 0 })));

    await waitFor(() => {
      expect(useViewStore.getState().currentItemId).toBe("i2");
      expect(useViewStore.getState().snapshot?.protocol_session_id).toBe("s2");
    });
  });

  it("discards a mutation response when the user switches to another image", async () => {
    const mutation = deferred<Snapshot>();
    const second = deferred<Snapshot>();
    useViewStore.setState({
      snapshot: snap({ protocol_session_id: "s1", revision: 1 }),
      grantId: "g",
      datasetId: "d",
      items: [
        { item_id: "i1", image_id: "first", display_name: "first.png", class_id: "part" },
        { item_id: "i2", image_id: "second", display_name: "second.png", class_id: "part" },
      ],
      currentItemId: "i1",
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    const client = host(snap());
    client.sessionsSelect = vi.fn(() => mutation.promise);
    client.sessionsCreate = vi.fn(() => second.promise);
    render(<App host={client} />);

    await userEvent.click(screen.getByTestId("candidate-1"));
    await userEvent.click(screen.getByText("second.png"));
    await act(async () => second.resolve(snap({ protocol_session_id: "s2", revision: 0 })));
    await waitFor(() => expect(useViewStore.getState().snapshot?.protocol_session_id).toBe("s2"));
    await act(async () => mutation.resolve(snap({ protocol_session_id: "s1", revision: 2 })));

    await waitFor(() => expect(useViewStore.getState().snapshot?.protocol_session_id).toBe("s2"));
  });

  it("serializes mutations so each request uses the newest authoritative revision", async () => {
    const first = deferred<Snapshot>();
    const second = deferred<Snapshot>();
    useViewStore.setState({
      snapshot: snap({ protocol_session_id: "s1", revision: 1 }),
      grantId: "g",
      datasetId: "d",
      items: [],
      currentItemId: "i1",
      uiError: null,
      outputGrantId: null,
      outputDisplayName: null,
    });
    const client = host(snap());
    client.sessionsSelect = vi
      .fn()
      .mockImplementationOnce(() => first.promise)
      .mockImplementationOnce(() => second.promise);
    render(<App host={client} />);

    await userEvent.click(screen.getByTestId("candidate-1"));
    await userEvent.click(screen.getByTestId("candidate-1"));
    await waitFor(() => expect(client.sessionsSelect).toHaveBeenCalledTimes(1));
    expect(client.sessionsSelect).toHaveBeenLastCalledWith("s1", 1, "c1");

    await act(async () => first.resolve(snap({ protocol_session_id: "s1", revision: 2 })));
    await waitFor(() => expect(client.sessionsSelect).toHaveBeenCalledTimes(2));
    expect(client.sessionsSelect).toHaveBeenLastCalledWith("s1", 2, "c1");
    await act(async () => second.resolve(snap({ protocol_session_id: "s1", revision: 3 })));

    await waitFor(() => expect(useViewStore.getState().snapshot?.revision).toBe(3));
  });

  it("closes the previous authoritative session before opening the next image", async () => {
    useViewStore.setState({
      snapshot: snap({ controls: { next: true }, user_roi_full: [10, 10, 40, 40] }),
      grantId: "g",
      datasetId: "d",
      items: [
        { item_id: "i1", image_id: "first", display_name: "first.png", class_id: "part" },
        { item_id: "i2", image_id: "second", display_name: "second.png", class_id: "part" },
      ],
      currentItemId: "i1",
      outputGrantId: null,
      outputDisplayName: null,
      uiError: null,
      reuseLastRoi: false,
    });
    const client = host(snap());
    client.sessionsClose = vi.fn(async () => snap({ candidates: [] }));
    client.sessionsCreate = vi.fn(async () => snap({ protocol_session_id: "s2", revision: 0 }));
    render(<App host={client} />);

    await userEvent.click(screen.getByTestId("next-image"));

    await waitFor(() => {
      expect(client.sessionsClose).toHaveBeenCalledWith("s1", 1);
      expect(client.sessionsCreate).toHaveBeenCalledWith("d", "i2", false);
      expect(useViewStore.getState().snapshot?.protocol_session_id).toBe("s2");
    });
    expect(client.sessionsLockRoi).not.toHaveBeenCalled();
  });

  it("keeps reuse-last-ROI off on a cold launch", () => {
    useViewStore.setState({
      snapshot: null,
      grantId: null,
      datasetId: null,
      items: [],
      currentItemId: null,
      uiError: null,
      reuseLastRoi: false,
    });
    render(<App host={host(snap())} />);
    expect(screen.getByTestId("reuse-last-roi")).not.toBeChecked();
  });

  it("locks the carried ROI after Next when reuse is enabled", async () => {
    useViewStore.setState({
      snapshot: snap({
        controls: { next: true },
        user_roi_full: [10, 20, 110, 90],
        class_id: "part",
      }),
      grantId: "g",
      datasetId: "d",
      items: [
        { item_id: "i1", image_id: "first", display_name: "first.png", class_id: "part" },
        { item_id: "i2", image_id: "second", display_name: "second.png", class_id: "part" },
      ],
      currentItemId: "i1",
      outputGrantId: "out",
      outputDisplayName: "output",
      uiError: null,
      reuseLastRoi: true,
    });
    const created = snap({
      protocol_session_id: "s2",
      revision: 0,
      workflow_state: "IMAGE_OPEN",
      candidates: [],
      user_roi_full: null,
    });
    const locked = snap({
      protocol_session_id: "s2",
      revision: 1,
      workflow_state: "PROPOSAL_READY",
      user_roi_full: [10, 20, 110, 90],
    });
    const client = host(created);
    client.sessionsClose = vi.fn(async () => snap({ candidates: [] }));
    client.sessionsCreate = vi.fn(async () => created);
    client.sessionsLockRoi = vi.fn(async () => locked);
    render(<App host={client} />);

    await userEvent.click(screen.getByTestId("next-image"));

    await waitFor(() => {
      expect(client.sessionsClose).toHaveBeenCalledWith("s1", 1);
      expect(client.sessionsCreate).toHaveBeenCalledWith("d", "i2", false);
      expect(client.sessionsLockRoi).toHaveBeenCalledWith(
        "s2",
        0,
        "part",
        [10, 20, 110, 90],
        "out",
      );
      expect(useViewStore.getState().snapshot?.protocol_session_id).toBe("s2");
      expect(useViewStore.getState().snapshot?.user_roi_full).toEqual([10, 20, 110, 90]);
      expect(screen.getByTestId("roi-reuse-status")).toHaveTextContent("已沿用上一張的框");
    });
  });

  it("does not lock a carried ROI when opening from the item list", async () => {
    useViewStore.setState({
      snapshot: snap({
        controls: { next: true },
        user_roi_full: [10, 20, 110, 90],
        class_id: "part",
      }),
      grantId: "g",
      datasetId: "d",
      items: [
        { item_id: "i1", image_id: "first", display_name: "first.png", class_id: "part" },
        { item_id: "i2", image_id: "second", display_name: "second.png", class_id: "part" },
      ],
      currentItemId: "i1",
      outputGrantId: "out",
      outputDisplayName: "output",
      uiError: null,
      reuseLastRoi: true,
    });
    const client = host(snap({ protocol_session_id: "s2", revision: 0, workflow_state: "IMAGE_OPEN", candidates: [] }));
    client.sessionsClose = vi.fn(async () => snap({ candidates: [] }));
    client.sessionsCreate = vi.fn(async () =>
      snap({ protocol_session_id: "s2", revision: 0, workflow_state: "IMAGE_OPEN", candidates: [] }),
    );
    render(<App host={client} />);

    await userEvent.click(screen.getByText("second.png"));

    await waitFor(() => expect(client.sessionsCreate).toHaveBeenCalledWith("d", "i2", false));
    expect(client.sessionsLockRoi).not.toHaveBeenCalled();
  });

  it("keeps the new IMAGE_OPEN session when carried lock_roi fails", async () => {
    useViewStore.setState({
      snapshot: snap({
        controls: { next: true },
        user_roi_full: [10, 20, 110, 90],
        class_id: "part",
      }),
      grantId: "g",
      datasetId: "d",
      items: [
        { item_id: "i1", image_id: "first", display_name: "first.png", class_id: "part" },
        { item_id: "i2", image_id: "second", display_name: "second.png", class_id: "part" },
      ],
      currentItemId: "i1",
      outputGrantId: "out",
      outputDisplayName: "output",
      uiError: null,
      reuseLastRoi: true,
    });
    const created = snap({
      protocol_session_id: "s2",
      revision: 0,
      workflow_state: "IMAGE_OPEN",
      candidates: [],
      user_roi_full: null,
    });
    const client = host(created);
    client.sessionsClose = vi.fn(async () => snap({ candidates: [] }));
    client.sessionsCreate = vi.fn(async () => created);
    client.sessionsLockRoi = vi.fn(async () => {
      throw new Error(JSON.stringify({ code: "validation_failed", message: "ROI is outside the image" }));
    });
    render(<App host={client} />);

    await userEvent.click(screen.getByTestId("next-image"));

    await waitFor(() => {
      expect(useViewStore.getState().snapshot?.protocol_session_id).toBe("s2");
      expect(useViewStore.getState().snapshot?.workflow_state).toBe("IMAGE_OPEN");
      expect(screen.getByTestId("operation-error")).toHaveTextContent("ROI is outside the image");
    });
    expect(client.sessionsLockRoi).toHaveBeenCalledTimes(1);
  });
});

import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { imageToCss, previewPoint, previewViewport, type Rect } from "./coordinates";
import { EditCropHandles } from "./EditCropHandles";
import { lockComponent } from "./region";
import { compareMasks } from "./previewPixels";
import { CutoutPreview } from "./CutoutPreview";
import { AnnotationCanvas } from "./canvas";
import { App } from "./App";
import type { HostClient, Snapshot } from "./host";
import { useViewStore } from "./store";

const originalContext = Object.getOwnPropertyDescriptor(HTMLCanvasElement.prototype, "getContext")!;
const originalShowModal = Object.getOwnPropertyDescriptor(HTMLDialogElement.prototype, "showModal");
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  Object.defineProperty(HTMLCanvasElement.prototype, "getContext", originalContext);
  if (originalShowModal) Object.defineProperty(HTMLDialogElement.prototype, "showModal", originalShowModal);
  else Reflect.deleteProperty(HTMLDialogElement.prototype, "showModal");
  useViewStore.setState({ snapshot: null, tool: "roi" });
});

describe("shared preview view", () => {
  it("aligns two panes with a non-zero source origin, zoom, pan and letterboxing", () => {
    const frame: Rect = [30, 14, 40, 19];
    const size = { width: 400, height: 350 };
    const view = previewViewport(frame, size);
    expect(previewPoint(200, 1, view, frame)).toBeNull();
    expect(previewPoint(200, 349, view, frame)).toBeNull();
    for (const scale of [1, 7.9, 32]) {
      const manual = { ...view, zoom: scale, panX: -118.5, panY: 23 };
      const css = imageToCss(32.5, 15.5, manual);
      expect(previewPoint(css.x, css.y, manual, frame)).toEqual([32, 15]);
      expect(previewPoint(css.x, css.y, manual, [33, 14, 40, 19])).toBeNull();
    }
  });
  it("separates increase and decrease with independently focusable bounds", () => {
    const current = new Uint8Array(120);
    current[31] = 1;
    const reference = new Uint8Array(120);
    for (const i of [33, 75, 76, 87, 88]) reference[i] = 1;
    const result = compareMasks(current, reference, 12, 10);
    expect(result.add).toEqual({ count: 5, bounds: [3, 2, 10, 8] });
    expect(result.remove).toEqual({ count: 1, bounds: [7, 2, 8, 3] });
    expect(compareMasks(current, current, 12, 10).add.bounds).toBeNull();
    expect(() => compareMasks(current, reference.subarray(1), 12, 10)).toThrow();
    expect(current.reduce((n, v) => n + v, 0)).toEqual(1);
  });
});

describe("lock preview", () => {
  it("uses 8-connectivity, prevents row wrapping, and rejects background or outside points", () => {
    const mask = new Uint8Array(120);
    for (const index of [11, 12, 13, 26, 70]) mask[index] = 1;
    const segment = lockComponent(mask, 12, 10, 1, 1);
    expect(segment?.area).toBe(3);
    expect(segment?.pixels).toEqual(Uint8Array.from(mask, (_, i) => ([12, 13, 26].includes(i) ? 1 : 0)));
    expect(lockComponent(mask, 12, 10, 11, 0)?.area).toEqual(1);
    expect(lockComponent(mask, 12, 10, 2, 1)).toBeNull();
    expect(lockComponent(mask, 12, 10, -1, 1)).toBeNull();
  });
});

describe("four-edge extension", () => {
  it.each([
    ["left", -45, 0, 0],
    ["top", 0, -45, 0],
    ["right", 80, 0, 100],
    ["bottom", 0, 16, 68],
  ] as const)(
    "previews the clipped %s edge, cancels on Escape, submits on release only",
    async (edge, dx, dy, end) => {
      const onApply = vi.fn().mockResolvedValue(undefined);
      const cancel = vi.fn();
      render(
        <EditCropHandles
          crop={[20, 10, 70, 60]}
          imageSize={{ width: 100, height: 80 }}
          viewSize={{ width: 200, height: 160 }}
          viewport={{ zoom: 2, panX: 0, panY: 0, dpr: 1 }}
          onApply={onApply}
          onCancel={cancel}
        />,
      );
      const handle = screen.getByTestId("extend-edit-edge-" + edge);
      handle.setPointerCapture = vi.fn();
      const pointer = (kind: string, x = 0, y = 0) => {
        const event = new MouseEvent("pointer" + kind, { bubbles: true, clientX: 50 + x, clientY: 50 + y });
        Object.defineProperty(event, "pointerId", { value: 1 });
        fireEvent(handle, event);
      };
      pointer("down");
      pointer("move", dx, dy);
      expect(handle).toHaveAttribute("aria-valuenow", String(end));
      expect(onApply).not.toHaveBeenCalled();
      fireEvent.keyDown(window, { key: "Escape" });
      expect(cancel).toHaveBeenCalledOnce();
      pointer("up", dx, dy);
      expect(onApply).not.toHaveBeenCalled();
      pointer("down");
      pointer("move", dx, dy);
      pointer("cancel");
      pointer("up", dx, dy);
      expect(onApply).not.toHaveBeenCalled();
      pointer("down");
      pointer("move", -dx, -dy);
      pointer("up", -dx, -dy);
      expect(onApply).not.toHaveBeenCalled();
      pointer("down");
      pointer("move", dx, dy);
      await act(async () => {
        pointer("up", dx, dy);
      });
      expect(onApply).toHaveBeenCalledExactlyOnceWith(edge, end);
    },
  );
});

function showPreview(readOnly = false) {
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
    configurable: true,
    value: function (this: HTMLDialogElement) {
      this.open = true;
    },
  });
  const onSelectCandidate = vi.fn().mockResolvedValue(false);
  const onStroke = vi.fn();
  const onCompareReference = vi.fn();
  const onClose = vi.fn();
  const onUndoStep = vi.fn(),
    onRedoStep = vi.fn();
  const client = { loadAsset: vi.fn().mockRejectedValue(new Error("unavailable")) } as unknown as HostClient;
  render(
    <CutoutPreview
      title="去背預覽 · 選項 1"
      image={null}
      mask={null}
      crop={[20, 10, 40, 30]}
      revision={2}
      candidates={[
        { candidate_id: "one", mask_token: "m1" },
        { candidate_id: "two", mask_token: "m2" },
      ]}
      selectedCandidateId="one"
      lockedBackground={null}
      lockedForeground={null}
      readOnly={readOnly}
      client={client}
      onCompareReference={onCompareReference}
      onSelectCandidate={onSelectCandidate}
      onStroke={onStroke}
      onClose={onClose}
      onUndoStep={onUndoStep}
      onRedoStep={onRedoStep}
    />,
  );
  return { onSelectCandidate, onStroke, onCompareReference, onClose, onUndoStep, onRedoStep, client };
}

describe("preview dialog", () => {
  it("keeps real selection and last successful result on switch failure", async () => {
    const { onSelectCandidate, onClose } = showPreview();
    const dialog = screen.getByRole("dialog");
    fireEvent.keyDown(dialog, { key: "3" });
    fireEvent.keyDown(dialog, { key: "2", isComposing: true });
    expect(onSelectCandidate).not.toHaveBeenCalled();
    await act(async () => {
      fireEvent.keyDown(dialog, { key: "2" });
    });
    expect(onSelectCandidate).toHaveBeenCalledExactlyOnceWith("two");
    expect(screen.getByRole("alert")).toHaveTextContent("無法切換");
    expect(screen.getByTestId("cutout-candidate-1")).toHaveAttribute("aria-pressed", "true");
    expect(onClose).not.toHaveBeenCalled();
  });
  it("compares against a real token without changing selection and cancels before closing", async () => {
    const { onCompareReference, onSelectCandidate, onClose, client } = showPreview();
    const dialog = screen.getByRole("dialog");
    await act(async () => {
      fireEvent.click(screen.getByTestId("cutout-compare"));
    });
    expect(onCompareReference).toHaveBeenCalledWith("two");
    expect(client.loadAsset).toHaveBeenCalledExactlyOnceWith("m2");
    fireEvent.keyDown(dialog, { key: "2" });
    expect(screen.queryByTestId("cutout-brush")).toBeNull();
    fireEvent.keyDown(dialog, { key: "Escape" });
    expect(onCompareReference).toHaveBeenLastCalledWith(null);
    expect(onSelectCandidate).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });
  it("prevents writes to a read-only preview", async () => {
    const { onSelectCandidate } = showPreview(true);
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "2" });
    expect(screen.queryByTestId("cutout-brush")).toBeNull();
    expect(screen.queryByTestId("cutout-undo")).toBeNull();
    expect(onSelectCandidate).not.toHaveBeenCalled();
  });
});

function stubCanvas() {
  const imageData = (w: number, h: number) => ({ data: new Uint8ClampedArray(w * h * 4).fill(255) });
  Object.defineProperty(HTMLCanvasElement.prototype, "getContext", {
    configurable: true,
    value: function (this: HTMLCanvasElement) {
      return {
        canvas: this,
        clearRect: vi.fn(),
        drawImage: vi.fn(),
        putImageData: vi.fn(),
        setTransform: vi.fn(),
        strokeRect: vi.fn(),
        beginPath: vi.fn(),
        rect: vi.fn(),
        fill: vi.fn(),
        fillRect: vi.fn(),
        save: vi.fn(),
        restore: vi.fn(),
        setLineDash: vi.fn(),
        createImageData: imageData,
        getImageData: (_x: number, _y: number, w: number, h: number) => imageData(w, h),
      };
    },
  });
}

function dispatchPointer(target: Element, kind: string, x: number, y: number) {
  const event = new MouseEvent("pointer" + kind, { bubbles: true, clientX: x, clientY: y, button: 0 });
  Object.defineProperty(event, "pointerId", { value: 23 });
  fireEvent(target, event);
}

it("preserves a manual canvas view when undo refreshes image tokens without changing geometry", () => {
  stubCanvas();
  vi.stubGlobal("Image", class extends EventTarget {
    complete = true;
    naturalWidth = 160;
    naturalHeight = 120;
    src = "";
  });
  const initial: Snapshot = {
    protocol_session_id: "same-image", image_id: "ski", revision: 1,
    workflow_state: "REFINED_READY", candidates: [], controls: { refine: true },
    crop_rect_full: [23, 19, 129, 108], user_roi_full: [37, 30, 115, 94],
    warnings: [], job: { job_id: null, kind: null, status: null },
    assets: { source_image: "first", thumbnail: null, mask: null },
  };
  useViewStore.setState({ snapshot: initial, tool: "point" });
  const onPoint = vi.fn();
  const editor = (url: string) => <AnnotationCanvas imageUrl={url} maskUrl={null}
    onPoint={onPoint} onRoi={vi.fn()} onStroke={vi.fn()} />;
  const { rerender } = render(editor("first"));
  const view = { zoom: 4, panX: 17, panY: 25, dpr: 1 };
  act(() => useViewStore.getState().setViewport(view));
  rerender(editor(""));
  act(() => useViewStore.getState().applySnapshot({
    ...initial, assets: { ...initial.assets, source_image: "refreshed" },
  }));
  rerender(editor("refreshed"));
  expect(useViewStore.getState().viewport).toMatchObject(view);
  dispatchPointer(screen.getByTestId("annotation-canvas"), "down", 279, 219);
  expect(onPoint).toHaveBeenCalledExactlyOnceWith(65, 48, 1);
  act(() => useViewStore.getState().applySnapshot({ ...initial, protocol_session_id: "another" }));
  rerender(editor("another-image"));
  expect(useViewStore.getState().viewIntent).toBe("roi");
});

it("invalidates the prepared lock when the candidate changes at the same revision", () => {
  stubCanvas();
  class TestImage extends EventTarget {
    complete = true;
    naturalWidth = 12;
    naturalHeight = 10;
    src = "";
  }
  vi.stubGlobal("Image", TestImage);
  const snapshot: Snapshot = {
    protocol_session_id: "lock",
    revision: 2,
    workflow_state: "LOCAL_EDITING",
    candidates: [],
    selected_candidate_id: "a",
    crop_rect_full: [0, 0, 12, 10],
    controls: { lock_region: true },
    warnings: [],
    job: { kind: null, status: null, job_id: null },
    assets: { source_image: "s", thumbnail: null, mask: "m" },
  };
  useViewStore.setState({ snapshot, tool: "lock-region" });
  const onLockRegion = vi.fn();
  render(
    <AnnotationCanvas
      imageUrl="image"
      maskUrl="mask"
      onPoint={vi.fn()}
      onStroke={vi.fn()}
      onRoi={vi.fn()}
      onLockRegion={onLockRegion}
    />,
  );
  act(() => useViewStore.getState().setViewport({ zoom: 1, panX: 0, panY: 0, dpr: 1 }));
  dispatchPointer(screen.getByTestId("annotation-canvas"), "down", 4, 4);
  expect(screen.getByTestId("confirm-lock-region")).toBeInTheDocument();
  expect(screen.getByTestId("lock-preview")).toHaveTextContent("120 像素");
  act(() => useViewStore.getState().applySnapshot({ ...snapshot, selected_candidate_id: "b" }));
  expect(screen.queryByTestId("confirm-lock-region")).toBeNull();
  expect(onLockRegion).not.toHaveBeenCalled();
});

it("never locks a different component when a queued candidate change finishes first", async () => {
  stubCanvas();
  vi.stubGlobal("Image", class extends EventTarget {
    complete = true;
    naturalWidth = 12;
    naturalHeight = 10;
    src = "";
  });
  const snapshot: Snapshot = {
    protocol_session_id: "lock-queue",
    revision: 1,
    workflow_state: "PROPOSAL_READY",
    candidates: ["a", "b"].map((candidate_id) => ({
      candidate_id, source: "sam_box", mask_token: candidate_id,
      capabilities: { can_refine: true, can_local_edit: true, can_commit: true },
    })),
    selected_candidate_id: "a",
    crop_rect_full: [0, 0, 12, 10],
    controls: { lock_region: true },
    warnings: [],
    job: { kind: null, status: null, job_id: null },
    assets: { source_image: "s", thumbnail: null, mask: "a" },
  };
  let resolve!: (s: Snapshot) => void;
  const pending = new Promise<Snapshot>((done) => { resolve = done; });
  const client = {
    engineHealth: vi.fn().mockResolvedValue({ ready: true, backend: { name: "fake" } }),
    loadAsset: async (token: string) => ({ url: "asset://" + token, revoke: false }),
    sessionsSelect: vi.fn(() => pending),
    sessionsLockRegion: vi.fn().mockResolvedValue(snapshot),
  } as unknown as HostClient;
  useViewStore.setState({ snapshot, tool: "lock-region", engine: "ready", inspectorCollapsed: false });
  await act(async () => { render(<App host={client} />); });
  await act(async () => { fireEvent.click(screen.getByTestId("candidate-2")); });
  expect(client.sessionsSelect).toHaveBeenCalledOnce();
  act(() => {
    useViewStore.getState().setTool("lock-region");
    useViewStore.getState().setViewport({ zoom: 1, panX: 0, panY: 0, dpr: 1 });
  });
  dispatchPointer(screen.getByTestId("annotation-canvas"), "down", 4, 4);
  fireEvent.click(screen.getByTestId("confirm-lock-region"));
  await act(async () => {
    resolve({ ...snapshot, selected_candidate_id: "b", assets: { ...snapshot.assets, mask: "b" } });
  });
  expect(client.sessionsLockRegion).not.toHaveBeenCalled();
  expect(useViewStore.getState().snapshot?.selected_candidate_id).toBe("b");
});

it("maps a high zoom preview stroke once, ignores margins, and discards cancelled and stale gestures", () => {
  stubCanvas();
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
    configurable: true,
    value: function (this: HTMLDialogElement) {
      this.open = true;
    },
  });
  const onStroke = vi.fn();
  const image = { naturalWidth: 100, naturalHeight: 60 } as HTMLImageElement;
  const mask = { naturalWidth: 20, naturalHeight: 10 } as HTMLImageElement;
  const clip: Rect = [23, 12, 28, 17];
  const preview = (revision: number) => (
    <CutoutPreview
      image={image}
      mask={mask}
      revision={revision}
      title="Preview"
      crop={[20, 10, 40, 20]}
      editRegion={clip}
      candidates={[]}
      selectedCandidateId="one"
      lockedBackground={null}
      lockedForeground={null}
      onClose={vi.fn()}
      onStroke={onStroke}
      onSelectCandidate={vi.fn()}
    />
  );
  const { rerender } = render(preview(2));
  const pane = screen.getByTestId("cutout-cutout-pane");
  pane.setPointerCapture = vi.fn();
  fireEvent.click(screen.getByTestId("cutout-brush"));
  // The padded [18,8,42,22) area fits at 20x in a 480x400 viewport.
  dispatchPointer(pane, "down", 130, 10);
  dispatchPointer(pane, "up", 130, 10);
  dispatchPointer(pane, "down", 130, 170);
  dispatchPointer(pane, "cancel", 130, 170);
  dispatchPointer(pane, "up", 130, 170);
  dispatchPointer(pane, "down", 130, 170);
  rerender(preview(3));
  dispatchPointer(pane, "up", 130, 170);
  dispatchPointer(pane, "down", 230, 170);
  dispatchPointer(pane, "up", 230, 170);
  expect(onStroke).not.toHaveBeenCalled();
  dispatchPointer(pane, "down", 130, 170);
  dispatchPointer(pane, "up", 130, 170);
  expect(onStroke).toHaveBeenCalledExactlyOnceWith([[24, 13]], false, clip);
  fireEvent.click(screen.getByTestId("cutout-erase"));
  dispatchPointer(pane, "down", 130, 170);
  dispatchPointer(pane, "up", 130, 170);
  expect(onStroke).toHaveBeenLastCalledWith([[24, 13]], true, clip);
});

it("centres a QA problem and returns both panes to the full image on review completion", () => {
  stubCanvas();
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
    configurable: true,
    value: function (this: HTMLDialogElement) {
      this.open = true;
    },
  });
  const image = { naturalWidth: 100, naturalHeight: 60 } as HTMLImageElement;
  const preview = (focusRect: Rect | null) => (
    <CutoutPreview
      image={image}
      mask={image}
      revision={2}
      title="Preview"
      crop={null}
      focusRect={focusRect}
      candidates={[]}
      selectedCandidateId="a"
      lockedBackground={null}
      lockedForeground={null}
      onClose={vi.fn()}
      onSelectCandidate={vi.fn()}
    />
  );
  const { rerender } = render(preview([20, 20, 24, 24]));
  const canvas = screen.getByTestId("cutout-preview-canvas");
  expect(canvas.dataset.zoom).toEqual(screen.getByTestId("cutout-source-canvas").dataset.zoom);
  expect(Number(canvas.dataset.zoom)).toBeGreaterThan(20);
  rerender(preview(null));
  expect(screen.getByTestId("cutout-full-view")).toHaveAttribute("aria-pressed", "true");
  expect(Number(canvas.dataset.zoom)).toBeCloseTo(4.8);
});

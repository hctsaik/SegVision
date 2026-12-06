import { useEffect, useId, useLayoutEffect, useRef, useState, type CSSProperties } from "react";
import type { Rect } from "./coordinates";

function drawBinaryMask(
  context: CanvasRenderingContext2D,
  mask: HTMLImageElement,
  x = 0,
  y = 0,
) {
  const layer = document.createElement("canvas");
  layer.width = mask.naturalWidth;
  layer.height = mask.naturalHeight;
  const pixelsContext = layer.getContext("2d");
  if (!pixelsContext) throw new Error("Mask canvas unavailable");
  pixelsContext.drawImage(mask, 0, 0);
  const pixels = pixelsContext.getImageData(0, 0, layer.width, layer.height);
  for (let i = 0; i < pixels.data.length; i += 4) {
    // Protocol masks store foreground in the grayscale channel of an opaque PNG.
    pixels.data[i + 3] = pixels.data[i] === 255 ? pixels.data[i + 3] : 0;
  }
  pixelsContext.putImageData(pixels, 0, 0);
  context.drawImage(layer, x, y);
}

function drawCutout(
  canvas: HTMLCanvasElement,
  source: HTMLImageElement,
  mask: HTMLImageElement,
  crop: Rect | null,
  lockedForeground: HTMLImageElement | null,
  lockedBackground: HTMLImageElement | null,
) {
  const width = source.naturalWidth;
  const height = source.naturalHeight;
  const isFullImage = (layer: HTMLImageElement) => layer.naturalWidth === width && layer.naturalHeight === height;
  if ((lockedForeground && !isFullImage(lockedForeground)) || (lockedBackground && !isFullImage(lockedBackground))) {
    throw new Error("Invalid locked mask size");
  }
  const fullMask = isFullImage(mask);
  if (!fullMask && (!crop || crop[0] < 0 || crop[1] < 0 || crop[2] > width || crop[3] > height ||
    crop[2] - crop[0] !== mask.naturalWidth || crop[3] - crop[1] !== mask.naturalHeight)) {
    throw new Error("Invalid work crop size");
  }

  canvas.width = width;
  canvas.height = height;
  const context = canvas.getContext("2d");
  if (!context) throw new Error("Preview canvas unavailable");
  drawBinaryMask(context, mask, fullMask ? 0 : crop?.[0], fullMask ? 0 : crop?.[1]);
  if (lockedForeground) drawBinaryMask(context, lockedForeground);
  if (lockedBackground) {
    context.globalCompositeOperation = "destination-out";
    drawBinaryMask(context, lockedBackground);
  }
  context.globalCompositeOperation = "source-in";
  context.drawImage(source, 0, 0);
  context.globalCompositeOperation = "source-over";
  return context;
}

function focusCutout(context: CanvasRenderingContext2D): Rect | null {
  const canvas = context.canvas;
  const { width, height } = canvas;
  const { data } = context.getImageData(0, 0, width, height);
  let left = width;
  let top = height;
  let right = 0;
  let bottom = 0;
  for (let y = 0; y < height; y += 1) {
    for (let x = 0; x < width; x += 1) {
      if (data[(y * width + x) * 4 + 3] === 0) continue;
      left = Math.min(left, x);
      top = Math.min(top, y);
      right = Math.max(right, x + 1);
      bottom = y + 1;
    }
  }
  if (right === 0) return null;

  const padding = Math.max(2, Math.ceil(0.1 * Math.max(right - left, bottom - top)));
  const x0 = Math.max(0, left - padding);
  const y0 = Math.max(0, top - padding);
  const x1 = Math.min(width, right + padding);
  const y1 = Math.min(height, bottom + padding);
  if (x1 - x0 !== width || y1 - y0 !== height) {
    const focused = document.createElement("canvas");
    focused.width = x1 - x0;
    focused.height = y1 - y0;
    const focusedContext = focused.getContext("2d");
    if (!focusedContext) throw new Error("Focus canvas unavailable");
    focusedContext.drawImage(canvas, x0, y0, focused.width, focused.height, 0, 0, focused.width, focused.height);
    canvas.width = focused.width;
    canvas.height = focused.height;
    context.drawImage(focused, 0, 0);
  }
  return [x0, y0, x1, y1];
}

export function CutoutPreview({
  title, image, mask, crop, lockedForeground, lockedBackground,
  candidates, selectedCandidateId, onSelectCandidate, onClose,
}: {
  title: string;
  image: HTMLImageElement | null;
  mask: HTMLImageElement | null;
  crop: Rect | null;
  lockedForeground: HTMLImageElement | null;
  lockedBackground: HTMLImageElement | null;
  candidates: readonly { candidate_id: string }[];
  selectedCandidateId: string | null;
  onSelectCandidate: (candidateId: string) => Promise<boolean>;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const canvas = useRef<HTMLCanvasElement>(null);
  const titleId = useId();
  const [focused, setFocused] = useState(true);
  const [result, setResult] = useState<{
    image: HTMLImageElement;
    mask: HTMLImageElement;
    focused: boolean;
    bounds: Rect | null;
    status: "drawn" | "failed";
  } | null>(null);
  const [pendingCandidate, setPendingCandidate] = useState<string | null>(null);
  const [selectionFailed, setSelectionFailed] = useState(false);
  const status = !pendingCandidate && image && mask && result?.image === image && result.mask === mask && result.focused === focused
    ? result.status
    : "loading";
  const bounds = focused ? result?.bounds : null;
  const focusStyle = bounds ? { "--cutout-ratio": (bounds[2] - bounds[0]) / (bounds[3] - bounds[1]) } as CSSProperties : undefined;

  useEffect(() => {
    const element = dialog.current;
    if (element && !element.open) element.showModal();
  }, []);

  useLayoutEffect(() => {
    const element = canvas.current;
    if (!element || !image || !mask) return;
    try {
      const context = drawCutout(element, image, mask, crop, lockedForeground, lockedBackground);
      const bounds = focused ? focusCutout(context) : null;
      setResult({ image, mask, focused, bounds, status: "drawn" });
    } catch {
      setResult({ image, mask, focused, bounds: null, status: "failed" });
    }
  }, [image, mask, crop, lockedForeground, lockedBackground, focused]);

  async function choose(candidateId: string) {
    if (pendingCandidate || candidateId === selectedCandidateId) return;
    setSelectionFailed(false);
    setPendingCandidate(candidateId);
    try {
      setSelectionFailed(!(await onSelectCandidate(candidateId)));
    } finally {
      setPendingCandidate(null);
    }
  }

  return (
    <dialog
      ref={dialog}
      className="cutout-dialog"
      data-focus={focused}
      aria-labelledby={titleId}
      data-testid="cutout-preview-dialog"
      onClose={onClose}
      onKeyDown={(event) => {
        event.stopPropagation();
        if (event.nativeEvent.isComposing || event.altKey || event.ctrlKey || event.metaKey || !/^[123]$/.test(event.key)) return;
        const candidate = candidates[Number(event.key) - 1];
        if (!candidate) return;
        event.preventDefault();
        if (!event.repeat) void choose(candidate.candidate_id);
      }}
    >
      <header className="cutout-dialog-header">
        <h2 id={titleId}>{title}</h2>
        <button type="button" className="btn" data-testid="close-cutout-preview" onClick={() => dialog.current?.close()}>
          關閉預覽
        </button>
      </header>
      <div className="cutout-toolbar">
        {candidates.length > 1 ? (
          <div className="cutout-options" role="group" aria-label="切換預覽候選">
            {candidates.map((candidate, index) => (
              <button
                key={candidate.candidate_id}
                type="button"
                className="btn"
                data-testid={`cutout-candidate-${index + 1}`}
                aria-keyshortcuts={String(index + 1)}
                aria-pressed={candidate.candidate_id === selectedCandidateId}
                aria-disabled={pendingCandidate !== null}
                onClick={() => void choose(candidate.candidate_id)}
              >
                選項 {index + 1}
              </button>
            ))}
          </div>
        ) : null}
        <div className="cutout-options cutout-view" role="group" aria-label="預覽範圍">
          <button type="button" className="btn" data-testid="cutout-full-view" aria-pressed={!focused} onClick={() => setFocused(false)}>
            全圖
          </button>
          <button type="button" className="btn" data-testid="cutout-focus" aria-pressed={focused} onClick={() => setFocused(true)}>
            聚焦物件
          </button>
        </div>
      </div>
      {selectionFailed ? <p role="alert">無法切換選項，請再試一次。</p> : null}
      <div className="cutout-stage">
        {status !== "drawn" ? (
          <p role="status">{status === "loading" ? "正在載入預覽…" : "無法顯示去背預覽。"}</p>
        ) : focused && !bounds ? <p role="status">目前遮罩沒有前景。</p> : null}
        <canvas
          ref={canvas}
          aria-hidden={status !== "drawn"}
          data-offset-x={bounds?.[0] ?? 0}
          data-offset-y={bounds?.[1] ?? 0}
          data-focused={Boolean(bounds)}
          style={focusStyle}
          role="img"
          aria-label="保留原色的透明背景切割結果"
          data-testid="cutout-preview-canvas"
        />
      </div>
    </dialog>
  );
}

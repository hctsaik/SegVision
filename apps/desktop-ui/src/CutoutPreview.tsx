import { cleanKey } from "./shortcuts";
import { BrushAids, BrushLoupe } from "./BrushLoupe";
import { brushPoint } from "./edgeSnap";
import {
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type PointerEvent,
  type ReactNode,
} from "react";
import {
  imageToCss,
  panViewport,
  preserveViewCenter,
  previewPoint,
  previewViewport,
  type Rect,
  type Viewport,
  type ViewSize,
} from "./coordinates";
import type { HostClient } from "./host";
import { compareMasks, extent, fullMask, paintPixels, readMask } from "./previewPixels";
import { BRUSH_RADII, useViewStore } from "./store";

export type CutoutOptions = {
  title: string;
  onClose: () => void;
  onSelectCandidate: (candidateId: string) => Promise<boolean>;
  client?: HostClient;
  readOnly?: boolean;
  focusRect?: Rect | null;
  maskUrl?: string | null;
  differenceUrl?: string | null;
  onCompareReference?: (id: string | null) => void;
  onLasso?:()=>void;
  comparePanel?: ReactNode;
  onCancelRepair?: () => void;
};

type PreviewProps = CutoutOptions & {
  image: HTMLImageElement | null;
  mask: HTMLImageElement | null;
  crop: Rect | null;
  lockedForeground: HTMLImageElement | null;
  lockedBackground: HTMLImageElement | null;
  difference?: HTMLImageElement | null;
  revision: number;
  candidates: readonly { candidate_id: string; mask_token: string }[];
  selectedCandidateId: string | null;
  onStroke?: (points: number[][], erase: boolean, region?: Rect | null) => void;
  onUndoStep?: () => void;
  onRedoStep?: () => void;
  editRegion?: Rect | null;
};

type ViewMode = "focus" | "full" | "manual";
type Tool = "pan" | "brush" | "erase";
type Gesture = {
  pointer: number;
  startX: number;
  startY: number;
  view: Viewport;
  tool: Tool;
  points: number[][];
  mask: HTMLImageElement;
  revision: number;
  editRegion?: Rect | null;
};

function useReference(client?: HostClient, token?: string) {
  const [result, setResult] = useState<{ token: string; image: HTMLImageElement | null } | null>(null);
  useEffect(() => {
    setResult(null);
    if (!client || !token) return;
    let active = true;
    let ownedUrl: string | null = null;
    const failed = () => {
      if (active) setResult({ token, image: null });
    };
    void client
      .loadAsset(token)
      .then((asset) => {
        if (!active) {
          if (asset.revoke) URL.revokeObjectURL(asset.url);
          return;
        }
        if (asset.revoke) ownedUrl = asset.url;
        const image = new Image();
        if (asset.url.startsWith("http")) image.crossOrigin = "anonymous";
        image.onload = () => {
          if (active) setResult({ token, image });
        };
        image.onerror = failed;
        image.src = asset.url;
      })
      .catch(failed);
    return () => {
      active = false;
      if (ownedUrl) URL.revokeObjectURL(ownedUrl);
    };
  }, [client, token]);
  return result?.token === token ? result?.image : undefined;
}

function padded(frame: Rect, width: number, height: number, padding = 0.1): Rect {
  const gap = Math.max(2, Math.ceil(padding * Math.max(frame[2] - frame[0], frame[3] - frame[1])));
  return [
    Math.max(0, frame[0] - gap),
    Math.max(0, frame[1] - gap),
    Math.min(width, frame[2] + gap),
    Math.min(height, frame[3] + gap),
  ];
}

function boxStyle(frame: Rect, view: Viewport): CSSProperties {
  const origin = imageToCss(frame[0], frame[1], view);
  return {
    left: origin.x,
    top: origin.y,
    width: (frame[2] - frame[0]) * view.zoom,
    height: (frame[3] - frame[1]) * view.zoom,
    imageRendering: view.zoom >= 1.5 ? "pixelated" : "auto",
  };
}

/** Native-pixel canvases remain inspectable. Zoom and pan only change their CSS transform. */
function Raster({
  layers,
  frame,
  view,
  id,
  label,
  cutout,
}: {
  layers: CanvasImageSource[];
  frame: Rect;
  view: Viewport;
  id?: string;
  label?: string;
  cutout?: boolean;
}) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const [left, top, right, bottom] = frame;
  const [base, overlay] = layers;
  useLayoutEffect(() => {
    const element = canvas.current;
    if (!element || !base) return;
    const ctx = element.getContext("2d");
    if (!ctx) return;
    const w = right - left,
      h = bottom - top;
    ctx.clearRect(0, 0, w, h);
    ctx.drawImage(base, left, top, w, h, 0, 0, w, h);
    if (overlay) {
      ctx.globalCompositeOperation = cutout ? "destination-in" : "source-over";
      ctx.drawImage(overlay, left, top, w, h, 0, 0, w, h);
      ctx.globalCompositeOperation = "source-over";
    }
  }, [left, top, right, bottom, base, overlay, cutout]);
  return (
    <canvas
      ref={canvas}
      width={right - left}
      height={bottom - top}
      style={boxStyle(frame, view)}
      data-offset-x={left}
      data-offset-y={top}
      data-zoom={view.zoom}
      data-testid={id}
      aria-label={label}
      aria-hidden={!label}
      role={label ? "img" : undefined}
    />
  );
}

export function CutoutPreview(props: PreviewProps) {
  const {
    image,
    mask,
    crop,
    lockedForeground,
    lockedBackground,
    candidates,
    selectedCandidateId,
    onSelectCandidate,
    readOnly,
    editRegion,
    revision,
    focusRect,
    onCancelRepair,
    difference,
  } = props;
  const dialog = useRef<HTMLDialogElement>(null);
  const workspace = useRef<HTMLDivElement>(null);
  const gesture = useRef<Gesture | null>(null);
  const titleId = useId();
  const [pending, setPending] = useState(false);
  const [selectionFailed, setSelectionFailed] = useState(false);
  const [mode, setMode] = useState<ViewMode>("focus");
  const [mobilePane, setMobilePane] = useState<"source" | "cutout">("cutout");
  const [manual, setManual] = useState<Viewport | null>(null);
  const [size, setSize] = useState<ViewSize>({ width: 480, height: 400 });
  const [tool, setTool] = useState<Tool>("pan");
  const [trail, setTrail] = useState<number[][]>([]);
  const [referenceId, setReferenceId] = useState<string | null>(null);
  const [hover, setHover] = useState<[number,number] | null>(null);
  const snapEdges = useViewStore(s => s.edgeSnap);
  const brushRadius = useViewStore((s) => s.brushRadius);
  const setRadius = useViewStore((s) => s.setBrushRadius);
  const width = image?.naturalWidth ?? 1,
    height = image?.naturalHeight ?? 1;
  const full: Rect = [0, 0, width, height];
  const sourceFrame = crop ?? full;
  const reference = candidates.find(
    (c) => c.candidate_id === referenceId && c.candidate_id !== selectedCandidateId,
  );
  const referenceImage = useReference(props.client, reference?.mask_token);
  const comparing = Boolean(reference);
  const canChoose = !readOnly && !comparing && !pending && !onCancelRepair;
  const editable = canChoose && Boolean(props.onStroke);
  const canCompare = Boolean(
    props.client &&
      selectedCandidateId &&
      candidates.some((c) => c.candidate_id !== selectedCandidateId && c.mask_token),
  );
  const layers = useMemo(() => {
    if (!image || !mask) return null;
    try {
      const pixels = fullMask(mask, width, height, crop, lockedForeground, lockedBackground);
      return {
        pixels,
        bounds: extent(pixels, width).bounds,
        alpha: paintPixels(pixels, width, height, [[255, 255, 255, 255]]),
        contour: paintPixels(pixels, width, height, [[255, 22, 142, 255]], true),
      };
    } catch {
      return "failed";
    }
  }, [image, mask, width, height, crop, lockedForeground, lockedBackground]);
  const comparison = useMemo(() => {
    if (!layers || layers === "failed" || !referenceImage) return null;
    try {
      const other = fullMask(referenceImage, width, height, crop, lockedForeground, lockedBackground);
      const changes = compareMasks(layers.pixels, other, width, height);
      return {
        ...changes,
        overlay: paintPixels(changes.pixels, width, height, [
          [0, 184, 132, 220],
          [244, 90, 24, 230],
        ]),
      };
    } catch {
      return "failed";
    }
  }, [layers, referenceImage, width, height, crop, lockedForeground, lockedBackground]);
  const marked = useMemo(() => {
    if (!difference || difference.naturalWidth !== width || difference.naturalHeight !== height) return null;
    try {
      return paintPixels(readMask(difference), width, height, [[139, 36, 224, 215]]);
    } catch {
      return null;
    }
  }, [difference, width, height]);
  const ready = layers && layers !== "failed" && image && !pending;
  const bounds = layers && layers !== "failed" ? layers.bounds : null;
  const frame = mode === "focus" && bounds ? padded(bounds, width, height) : full;
  const view = mode === "manual" && manual ? manual : previewViewport(frame, size);

  useLayoutEffect(() => {
    const element = dialog.current;
    if (element && !element.open) element.showModal();
    const workspaceElement = workspace.current;
    if (!workspaceElement || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      const pane = Array.from(workspaceElement.querySelectorAll<HTMLElement>(".preview-pane")).find(
        (el) => el.clientWidth,
      );
      if (!pane || !pane.clientHeight) return;
      const next = { width: pane.clientWidth, height: pane.clientHeight };
      setSize(next);
    });
    observer.observe(workspaceElement);
    return () => observer.disconnect();
  }, []);
  const oldSize = useRef(size);
  useLayoutEffect(() => {
    const previous = oldSize.current;
    oldSize.current = size;
    setManual((current) => (current ? preserveViewCenter(current, previous, size) : null));
  }, [size]);

  function move(next: Viewport) {
    setManual(next);
    setMode("manual");
  }

  function locate(rect: Rect | null | undefined) {
    if (!rect || rect[2] <= rect[0] || rect[3] <= rect[1]) return;
    move(previewViewport(padded(rect, width, height, 0.5), size));
  }

  const focusKey = focusRect?.join(",");
  const lastIssue = useRef<{ revision: number; candidate: string | null } | null>(null);
  useLayoutEffect(() => {
    if (focusRect && image) {
      locate(focusRect);
      lastIssue.current = { revision, candidate: selectedCandidateId };
    } else if (!focusRect && lastIssue.current) {
      // “全圖確認” clears the selected issue. A candidate switch can clear it too,
      // but must not discard the user's manually chosen view.
      if (lastIssue.current.revision === revision && lastIssue.current.candidate === selectedCandidateId)
        setMode("full");
      lastIssue.current = null;
    }
  }, [focusKey, width, height]);

  function zoom(factor: number, x = size.width / 2, y = size.height / 2) {
    if (gesture.current) return;
    const z = Math.max(Math.min(0.05, view.zoom), Math.min(Math.max(128, view.zoom), view.zoom * factor));
    move({
      zoom: z,
      panX: x - ((x - view.panX) * z) / view.zoom,
      panY: y - ((y - view.panY) * z) / view.zoom,
      dpr: 1,
    });
  }

  useEffect(() => {
    const element = workspace.current;
    if (!element) return;
    const onWheel = (event: WheelEvent) => {
      const pane = (event.target as Element).closest(".preview-pane");
      if (!pane) return;
      event.preventDefault();
      const rect = pane.getBoundingClientRect();
      zoom(
        Math.exp(-Math.max(-1, Math.min(1, event.deltaY / 180))),
        event.clientX - rect.left,
        event.clientY - rect.top,
      );
    };
    element.addEventListener("wheel", onWheel, { passive: false });
    return () => element.removeEventListener("wheel", onWheel);
  });

  function cancelGesture() {
    gesture.current = null;
    setTrail([]);
  }

  useEffect(cancelGesture, [mask, revision, editRegion, comparing, readOnly, tool, selectedCandidateId]);
  function compare(id: string | null) {
    setTool("pan");
    setSelectionFailed(false);
    setReferenceId(id);
    props.onCompareReference?.(id);
  }

  useEffect(() => {
    if (referenceId && !reference) compare(null);
  }, [referenceId, reference]);

  async function choose(candidateId: string) {
    if (!canChoose || candidateId === selectedCandidateId) return;
    setSelectionFailed(false);
    setPending(true);
    try {
      setSelectionFailed(!(await onSelectCandidate(candidateId)));
    } catch {
      setSelectionFailed(true);
    } finally {
      setPending(false);
    }
  }

  function cancelLayer() {
    if (gesture.current) cancelGesture();
    else if (onCancelRepair) onCancelRepair();
    else if (comparing) compare(null);
    else return false;
    return true;
  }

  function point(event: PointerEvent<HTMLDivElement>) {
    const rect = event.currentTarget.getBoundingClientRect();
    const p=previewPoint(event.clientX - rect.left, event.clientY - rect.top, view, frame);
    return p && image && snapEdges && tool !== "pan"
      ? brushPoint(image,p[0],p[1],[frame,sourceFrame,editRegion ?? null],[lockedForeground,lockedBackground]) : p;
  }

  function begin(event: PointerEvent<HTMLDivElement>, pane: "source" | "cutout") {
    if (!ready || !mask || gesture.current || event.button > 1) return;
    event.preventDefault();
    const currentTool = pane === "source" || event.altKey || event.button === 1 || !editable ? "pan" : tool;
    const sample = point(event);
    if (currentTool !== "pan" && !sample) return;
    const points = sample && currentTool !== "pan" ? [sample] : [];
    gesture.current = {
      pointer: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      view,
      tool: currentTool,
      points,
      mask,
      revision,
      editRegion,
    };
    event.currentTarget.setPointerCapture(event.pointerId);
    setTrail(points);
  }

  function drag(event: PointerEvent<HTMLDivElement>) {
    const active = gesture.current;
    if (!active || active.pointer !== event.pointerId) return;
    if (active.tool === "pan") {
      move(panViewport(active.view, event.clientX - active.startX, event.clientY - active.startY));
    } else {
      const sample = point(event);
      const last = active.points.at(-1);
      if (!sample || (last?.[0] === sample[0] && last[1] === sample[1])) return;
      active.points.push(sample);
      setTrail([...active.points]);
    }
  }

  function finish(event: PointerEvent<HTMLDivElement>) {
    const active = gesture.current;
    if (!active || active.pointer !== event.pointerId) return;
    cancelGesture();
    if (
      active.tool === "pan" ||
      !editable ||
      active.mask !== mask ||
      active.revision !== revision ||
      active.editRegion !== editRegion
    )
      return;
    const inRect = ([x, y]: number[], r: Rect) => x >= r[0] && y >= r[1] && x < r[2] && y < r[3];
    const points = active.points.filter((p) => inRect(p, sourceFrame));
    // Keep full-image coordinates until the same App.onStroke path as the main
    // editor. The core clips the entire brush radius and protects locked pixels.
    if (points.length && (!editRegion || points.some((p) => inRect(p, editRegion)))) {
      props.onStroke?.(points, active.tool === "erase", editRegion);
    }
  }

  return (
    <dialog
      ref={dialog}
      className="cutout-dialog synced-preview"
      data-focus={mode === "focus"}
      aria-labelledby={titleId}
      data-testid="cutout-preview-dialog"
      onClose={() => {
        if (comparing) compare(null);
        props.onClose();
      }}
      onCancel={(event) => {
        if (cancelLayer()) event.preventDefault();
      }}
      onKeyDown={(event) => {
        event.stopPropagation();
        if (!cleanKey(event.nativeEvent)) return;
        if (event.key === "Escape" && cancelLayer()) {
          event.preventDefault();
          return;
        }
        if (
          !/^[123]$/.test(event.key) ||
          (event.target as Element).closest("input,textarea,select,[contenteditable=true]")
        )
          return;
        const candidate = candidates[Number(event.key) - 1];
        if (!candidate || !canChoose) return;
        event.preventDefault();
        if (!event.repeat) void choose(candidate.candidate_id);
      }}
    >
      <header className="cutout-dialog-header">
        <h2 id={titleId}>{props.title}</h2>
        <button
          type="button"
          className="btn"
          data-testid="close-cutout-preview"
          onClick={() => dialog.current?.close()}
        >
          關閉預覽
        </button>
      </header>
      <div className="cutout-toolbar">
        {props.onLasso && canChoose && <button data-testid="open-preview-lasso" className="btn" onClick={props.onLasso}>套索修補</button>}
        {candidates.length > 1 && !readOnly && !comparing && (
          <div className="cutout-options" role="group" aria-label="切換預覽候選">
            {candidates.map((candidate, index) => (
              <button
                key={candidate.candidate_id}
                type="button"
                className="btn"
                data-testid={`cutout-candidate-${index + 1}`}
                aria-keyshortcuts={String(index + 1)}
                aria-pressed={candidate.candidate_id === selectedCandidateId}
                aria-disabled={!canChoose}
                onClick={() => void choose(candidate.candidate_id)}
              >
                選項 {index + 1}
              </button>
            ))}
          </div>
        )}
        {canCompare && (
          <button
            type="button"
            className="btn"
            data-testid="cutout-compare"
            aria-pressed={comparing}
            disabled={pending || Boolean(onCancelRepair)}
            onClick={() =>
              compare(
                comparing
                  ? null
                  : candidates.find((c) => c.candidate_id !== selectedCandidateId && c.mask_token)!
                      .candidate_id,
              )
            }
          >
            {comparing ? "結束比較" : "局部比較"}
          </button>
        )}
        <div className="cutout-options cutout-view" role="group" aria-label="預覽範圍">
          <button
            type="button"
            className="btn"
            data-testid="cutout-full-view"
            aria-pressed={mode === "full"}
            onClick={() => setMode("full")}
          >
            全圖
          </button>
          <button
            type="button"
            className="btn"
            data-testid="cutout-focus"
            aria-pressed={mode === "focus"}
            onClick={() => setMode("focus")}
          >
            聚焦物件
          </button>
          {focusRect && (
            <button type="button" className="btn" onClick={() => locate(focusRect)}>
              定位問題
            </button>
          )}
          <button
            type="button"
            className="btn"
            data-testid="cutout-zoom-out"
            aria-label="縮小預覽"
            onClick={() => zoom(0.8)}
          >
            −
          </button>
          <output>{Math.round(view.zoom * 100)}%</output>
          <button
            type="button"
            className="btn"
            data-testid="cutout-zoom-in"
            aria-label="放大預覽"
            onClick={() => zoom(1.25)}
          >
            ＋
          </button>
        </div>
      </div>
      {comparing && (
        <div className="cutout-options preview-compare" role="group" aria-label="唯讀局部比較">
          {candidates.map(
            (candidate, index) =>
              candidate.candidate_id !== selectedCandidateId &&
              candidate.mask_token && (
                <button
                  className="btn"
                  type="button"
                  key={candidate.candidate_id}
                  data-testid={`cutout-reference-${index + 1}`}
                  disabled={Boolean(onCancelRepair)}
                  aria-pressed={candidate === reference}
                  onClick={() => compare(candidate.candidate_id)}
                >
                  參照選項 {index + 1}
                </button>
              ),
          )}
          {referenceImage === null || comparison === "failed" ? (
            <span role="alert">無法讀取參照遮罩，請重新選擇。</span>
          ) : comparison ? (
            <>
              <button
                className="btn add-pixels"
                type="button"
                disabled={!comparison.add.count}
                onClick={() => locate(comparison.add.bounds)}
              >
                綠色 · 參照多出 {comparison.add.count} px
              </button>
              <button
                className="btn remove-pixels"
                type="button"
                disabled={!comparison.remove.count}
                onClick={() => locate(comparison.remove.bounds)}
              >
                橙色 · 參照少了 {comparison.remove.count} px
              </button>
            </>
          ) : (
            <span role="status">載入參照中…</span>
          )}
        </div>
      )}
      {props.comparePanel}
      {editable && (
        <div className="cutout-options preview-edit" role="group" aria-label="去背手修">
          {(["pan", "brush", "erase"] as const).map((id, i) => (
            <button
              key={id}
              type="button"
              className="btn"
              data-testid={`cutout-${id}`}
              aria-pressed={tool === id}
              onClick={() => {
                setTool(id);
                if (id !== "pan") setMobilePane("cutout");
              }}
            >
              {["平移", "畫筆", "擦除"][i]}
            </button>
          ))}
          {tool !== "pan" && <BrushAids prefix="cutout" />}
          {tool !== "pan" &&
            BRUSH_RADII.map((radius) => (
              <button
                type="button"
                className="btn"
                key={radius}
                data-testid={`cutout-radius-${radius}`}
                aria-pressed={radius === brushRadius}
                onClick={() => setRadius(radius)}
              >
                {2 * radius + 1} px
              </button>
            ))}
          <button
            type="button"
            className="btn"
            data-testid="cutout-undo"
            disabled={!props.onUndoStep}
            onClick={props.onUndoStep}
          >
            復原
          </button>
          <button
            type="button"
            className="btn"
            data-testid="cutout-redo"
            disabled={!props.onRedoStep}
            onClick={props.onRedoStep}
          >
            重做
          </button>
          <span>{tool === "pan" ? "拖曳平移 · 滾輪縮放" : "在去背圖修邊 · Alt 拖曳平移"}</span>
        </div>
      )}
      <div className="cutout-options preview-pane-switch">
        <button
          type="button"
          className="btn"
          aria-pressed={mobilePane === "source"}
          onClick={() => setMobilePane("source")}
        >
          原圖輪廓
        </button>
        <button
          type="button"
          className="btn"
          aria-pressed={mobilePane === "cutout"}
          onClick={() => setMobilePane("cutout")}
        >
          去背結果
        </button>
      </div>
      {selectionFailed && <p role="alert">無法切換選項，請再試一次。</p>}
      {props.differenceUrl && (
        <p role="status">{marked ? "紫色標示變更像素" : difference ? "差異圖尺寸不符" : "正在載入差異…"}</p>
      )}
      {!ready ? (
        <p role="status">{layers === "failed" ? "無法顯示去背預覽。" : "正在載入預覽…"}</p>
      ) : (
        !bounds && <p role="status">目前遮罩沒有前景。</p>
      )}
      <div ref={workspace} className="preview-panes" data-active={mobilePane}>
        {(["source", "cutout"] as const).map((pane) => (
          <section key={pane} className={`preview-column preview-${pane}`}>
            <h3>{pane === "source" ? "原圖輪廓" : "去背結果"}</h3>
            <div
              className="preview-pane"
              data-testid={`cutout-${pane}-pane`}
              style={{ cursor: pane === "cutout" && editable && tool !== "pan" ? "crosshair" : "grab" }}
              onPointerDown={(event) => begin(event, pane)}
              onPointerMove={event => {
                if (pane==="cutout" && editable && tool!=="pan") setHover(point(event));
                drag(event);
              }}
              onPointerLeave={() => setHover(null)}
              onPointerUp={finish}
              onPointerCancel={cancelGesture}
              onLostPointerCapture={cancelGesture}
            >
              {ready && (
                <>
                  <Raster
                    layers={[image, pane === "source" ? layers.contour : layers.alpha]}
                    view={view}
                    frame={frame}
                    id={pane === "source" ? "cutout-source-canvas" : "cutout-preview-canvas"}
                    cutout={pane === "cutout"}
                    label={pane === "source" ? "原圖與遮罩輪廓" : "保留原色的透明背景切割結果"}
                  />
                  {comparison && comparison !== "failed" && (
                    <Raster layers={[comparison.overlay]} view={view} frame={frame} />
                  )}
                  {marked && <Raster layers={[marked]} view={view} frame={frame} />}
                  {editable && tool !== "pan" && (
                    <div className="preview-boundary" style={boxStyle(editRegion ?? sourceFrame, view)} />
                  )}
                  {pane === "cutout" && editable && tool !== "pan" && hover &&
                    <BrushLoupe image={image} x={hover[0]} y={hover[1]} view={view} size={size}
                      radius={brushRadius} crop={crop} lockedForeground={lockedForeground} lockedBackground={lockedBackground} region={editRegion} erase={tool==="erase"}/>}
                  {trail.length > 0 && (
                    <svg className="preview-trail" aria-hidden="true">
                      <polyline
                        fill="none"
                        stroke={tool === "erase" ? "#de4316" : "#1887ff"}
                        strokeWidth={(2 * brushRadius + 1) * view.zoom}
                        strokeLinecap="round"
                        strokeLinejoin="round"
                        points={[trail[0], ...trail]
                          .map(([x, y]) => {
                            const css = imageToCss(x + 0.5, y + 0.5, view);
                            return `${css.x},${css.y}`;
                          })
                          .join(" ")}
                      />
                    </svg>
                  )}
                </>
              )}
            </div>
          </section>
        ))}
      </div>
    </dialog>
  );
}

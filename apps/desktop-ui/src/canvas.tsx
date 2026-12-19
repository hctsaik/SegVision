import { cutoutLayer, drawCutout, type CanvasMode } from "./MainPreview";
import { BrushAids, BrushLoupe } from "./BrushLoupe";
import { brushPoint } from "./edgeSnap";
import { FloatingTools } from "./FloatingTools";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { CutoutPreview, type CutoutOptions } from "./CutoutPreview";
import { EditCropHandles } from "./EditCropHandles";
import {
  cssToImage,
  editCropStrip,
  imageToCss,
  panViewport,
  preserveViewCenter,
  zoomViewportAt,
  ZOOM_STEP,
  type EditCropEdge,
  type Rect,
  type Viewport,
} from "./coordinates";
import { allowsShortcut, cleanKey, viewCommand } from "./shortcuts";
import { ShortcutGuide } from "./ShortcutGuide";
import { extent, fullMask, paintPixels, readMask } from "./previewPixels";
import { lockComponent, regionBadge, type ComputePhase } from "./region";
import { BRUSH_RADII, reviewIdentity, useViewStore, type Tool } from "./store";
import "./canvas-interaction.css";

const OVERLAY_FILL = "rgba(255, 32, 160, 0.22)";
const OVERLAY_RGB: readonly [number, number, number] = [255, 32, 160];
const OVERLAY_FILL_A = 18;
const OVERLAY_EDGE_A = 235;
const DISAGREEMENT_RGB = [250, 193, 62] as const;
const CROP_RISK_RGB = [226, 89, 31] as const;
const tintCache = new WeakMap<HTMLImageElement, { style: string; canvas: HTMLCanvasElement }>();
const MIN_STAGE = 32;
const BOX_DRAG_DISTANCE = 4;
const CORNER_HIT_RADIUS = 12;
const MIN_BOX_PIXELS = 4;
const PAN_KEY_DISTANCE = 40;
const WHEEL_ZOOM_DISTANCE = 100;

type ImageSize = { width: number; height: number };
export type ImagePoint = { x: number; y: number };
export type TwoPointCorner = "first" | "opposite";
type BoxTool = "roi" | "edit-region";
type BoxGesture = {
  tool: BoxTool;
  start: ImagePoint;
  anchor: ImagePoint;
  corner: TwoPointCorner | null;
  dragged: boolean;
};

/** Build a half-open XYXY rectangle from two opposite image pixels. */
export function rectFromCorners(first: ImagePoint, opposite: ImagePoint): Rect {
  return [
    Math.min(first.x, opposite.x),
    Math.min(first.y, opposite.y),
    Math.max(first.x, opposite.x) + 1,
    Math.max(first.y, opposite.y) + 1,
  ];
}

/** Return the closer corner that a completed two-point box should update. */
export function nearestTwoPointCorner(
  point: ImagePoint,
  first: ImagePoint,
  opposite: ImagePoint,
): TwoPointCorner {
  const firstDistance = Math.hypot(point.x - first.x, point.y - first.y);
  const oppositeDistance = Math.hypot(point.x - opposite.x, point.y - opposite.y);
  return firstDistance <= oppositeDistance ? "first" : "opposite";
}

export function pointLabelForInput(tool: Tool, button: number): 0 | 1 {
  return tool === "point-remove" || button === 2 ? 0 : 1;
}

function drawMaskOverlay(
  ctx: CanvasRenderingContext2D,
  mask: HTMLImageElement,
  x: number,
  y: number,
  width: number,
  height: number,
  rgb: readonly [number, number, number] = OVERLAY_RGB,
  fillAlpha = OVERLAY_FILL_A,
  edgeAlpha = OVERLAY_EDGE_A,
) {
  const style = `${rgb.join(",")}:${fillAlpha}:${edgeAlpha}`;
  const cached = tintCache.get(mask);
  if (cached?.style === style) {
    ctx.drawImage(cached.canvas, x, y, width, height);
    return;
  }
  const layer = document.createElement("canvas");
  layer.width = mask.naturalWidth;
  layer.height = mask.naturalHeight;
  const layerCtx = layer.getContext("2d", { willReadFrequently: true });
  if (!layerCtx) return;
  layerCtx.drawImage(mask, 0, 0);
  const pixels = layerCtx.getImageData(0, 0, layer.width, layer.height);
  const { data } = pixels;
  const w = layer.width;
  const h = layer.height;
  const covered = new Uint8Array(w * h);
  for (let p = 0, offset = 0; offset < data.length; p += 1, offset += 4) {
    covered[p] = data[offset] > 24 && data[offset + 3] > 24 ? 1 : 0;
  }
  for (let yPix = 0; yPix < h; yPix += 1) {
    for (let xPix = 0; xPix < w; xPix += 1) {
      const p = yPix * w + xPix;
      const offset = p * 4;
      if (!covered[p]) {
        data[offset + 3] = 0;
        continue;
      }
      const edge =
        xPix === 0 ||
        yPix === 0 ||
        xPix === w - 1 ||
        yPix === h - 1 ||
        !covered[p - 1] ||
        !covered[p + 1] ||
        !covered[p - w] ||
        !covered[p + w];
      data[offset] = rgb[0];
      data[offset + 1] = rgb[1];
      data[offset + 2] = rgb[2];
      data[offset + 3] = edge ? edgeAlpha : fillAlpha;
    }
  }
  layerCtx.putImageData(pixels, 0, 0);
  tintCache.set(mask, { style, canvas: layer });
  ctx.drawImage(layer, x, y, width, height);
}

function useMaskImage(
  url: string | null | undefined,
  onError: ((message: string) => void) | undefined,
  errorMessage: string,
) {
  const [loaded, setLoaded] = useState<{ url: string; image: HTMLImageElement } | null>(null);
  useEffect(() => {
    if (!url) {
      setLoaded(null);
      return;
    }
    const image = new Image();
    if (url.startsWith("http")) image.crossOrigin = "anonymous";
    const onLoad = () => {
      if (image.naturalWidth > 0 && image.naturalHeight > 0) setLoaded({ url, image });
    };
    const onFailure = () => onError?.(errorMessage);
    image.addEventListener("load", onLoad);
    image.addEventListener("error", onFailure);
    image.src = url;
    if (image.complete) onLoad();
    return () => {
      image.removeEventListener("load", onLoad);
      image.removeEventListener("error", onFailure);
    };
  }, [url, onError, errorMessage]);
  return loaded && loaded.url === url ? loaded.image : null;
}

function drawStrokePreview(
  ctx: CanvasRenderingContext2D,
  points: number[][],
  viewport: Viewport,
  radius: number,
  color: string,
) {
  if (points.length === 0) return;
  ctx.save();
  ctx.strokeStyle = color;
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  ctx.lineWidth = Math.max(2, (radius * 2 + 1) * viewport.zoom);
  ctx.beginPath();
  points.forEach((point, index) => {
    if (!point) return;
    const css = imageToCss(point[0] ?? 0, point[1] ?? 0, viewport);
    const x = css.x + 0.5 * viewport.zoom;
    const y = css.y + 0.5 * viewport.zoom;
    if (index === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.stroke();
  ctx.restore();
}

function drawPromptPoint(
  ctx: CanvasRenderingContext2D,
  point: { x: number; y: number; label: 0 | 1 },
  viewport: Viewport,
  selected = false,
) {
  const css = imageToCss(point.x, point.y, viewport);
  const x = css.x + 0.5 * viewport.zoom;
  const y = css.y + 0.5 * viewport.zoom;
  const radius = 7;
  ctx.save();
  if (selected) {
    ctx.beginPath();
    ctx.arc(x, y, radius + 4, 0, Math.PI * 2);
    ctx.strokeStyle = "#ffd43b";
    ctx.lineWidth = 3;
    ctx.stroke();
  }
  ctx.beginPath();
  ctx.arc(x, y, radius, 0, Math.PI * 2);
  ctx.fillStyle = point.label === 1 ? "#20a05a" : "#d83b3b";
  ctx.fill();
  ctx.strokeStyle = "#ffffff";
  ctx.lineWidth = 2;
  ctx.stroke();
  ctx.beginPath();
  ctx.moveTo(x - 3.5, y);
  ctx.lineTo(x + 3.5, y);
  if (point.label === 1) {
    ctx.moveTo(x, y - 3.5);
    ctx.lineTo(x, y + 3.5);
  }
  ctx.stroke();
  ctx.restore();
}

function strokeRect(
  ctx: CanvasRenderingContext2D,
  rect: Rect,
  viewport: { zoom: number; panX: number; panY: number },
  color: string,
  dashed = false,
) {
  ctx.save();
  if (dashed) ctx.setLineDash([5, 4]);
  ctx.strokeStyle = color;
  ctx.lineWidth = 2;
  ctx.strokeRect(
    rect[0] * viewport.zoom + viewport.panX,
    rect[1] * viewport.zoom + viewport.panY,
    (rect[2] - rect[0]) * viewport.zoom,
    (rect[3] - rect[1]) * viewport.zoom,
  );
  ctx.restore();
}

function drawBoxDraft(ctx: CanvasRenderingContext2D, rect: Rect, viewport: Viewport, tool: BoxTool) {
  const start = imageToCss(rect[0], rect[1], viewport);
  ctx.save();
  ctx.fillStyle = tool === "roi" ? "rgba(255, 208, 56, 0.18)" : "rgba(20, 148, 71, 0.15)";
  ctx.fillRect(start.x, start.y, (rect[2] - rect[0]) * viewport.zoom, (rect[3] - rect[1]) * viewport.zoom);
  ctx.restore();
  strokeRect(ctx, rect, viewport, tool === "roi" ? "#e6b800" : "#149447", true);
}

function dimOutsideRegion(
  ctx: CanvasRenderingContext2D,
  rect: Rect,
  viewport: Viewport,
  viewW: number,
  viewH: number,
) {
  const x = rect[0] * viewport.zoom + viewport.panX;
  const y = rect[1] * viewport.zoom + viewport.panY;
  const width = (rect[2] - rect[0]) * viewport.zoom;
  const height = (rect[3] - rect[1]) * viewport.zoom;
  ctx.save();
  ctx.fillStyle = "rgba(28, 36, 48, 0.22)";
  ctx.beginPath();
  ctx.rect(0, 0, viewW, viewH);
  ctx.rect(x, y, Math.max(1, width), Math.max(1, height));
  ctx.fill("evenodd");
  ctx.restore();
}

export function AnnotationCanvas(props: {
  imageUrl?: string | null;
  maskUrl?: string | null;
  lockedForegroundUrl?: string | null;
  lockedBackgroundUrl?: string | null;
  disagreementUrl?: string | null;
  cropEdgeRiskUrl?: string | null;
  computePhase?: ComputePhase;
  statusText?: string;
  handoff?: boolean;
  issueRect?: Rect | null;
  onQuickCheck?: (result: {key: string; count: number}) => void;
  handoffImportState?: "untouched" | "edited";
  pendingRoi?: Rect;
  onCancelPendingRoi?: () => void;
  onRoi: (rect: [number, number, number, number]) => void;
  onExpandRoi?: () => void;
  onExtendEditEdge?: (edge: EditCropEdge, coordinate: number) => Promise<Rect | null>;
  onPoint: (x: number, y: number, label: number) => void;
  onStroke: (points: number[][], erase: boolean, editRegion?: Rect | null) => void;
  onLockRegion?: (x: number, y: number) => void;
  readOnly?: boolean;
  onUndoStep?: () => void;
  onRedoStep?: () => void;
  onEditRegionChange?: (rect: Rect | null) => void;
  onImageSizeChange?: (size: ImageSize | null) => void;
  extensionRef?: React.MutableRefObject<((edge: EditCropEdge, coordinate: number) => Promise<void>) | null>;
  promptMoveMode?: boolean;
  onPromptMove?: (pointId: string, x: number, y: number) => void;
  onPromptMoveDone?: () => void;
  onAssetError?: (message: string) => void;
  cutoutPreview?: CutoutOptions;
}) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const overlayRef = useRef<HTMLCanvasElement | null>(null);
  const stageRef = useRef<HTMLDivElement | null>(null);
  const minimapRef = useRef<HTMLCanvasElement | null>(null);
  const navigationHintId = useId();
  const drag = useRef<{ x: number; y: number } | null>(null);
  const pan = useRef<{ x: number; y: number } | null>(null);
  const boxGesture = useRef<BoxGesture | null>(null);
  const previousPanTool = useRef<Tool>("roi");
  const stroke = useRef<number[][]>([]);
  const activePointerId = useRef<number | null>(null);
  const imageSizeRef = useRef<ImageSize | null>(null);
  const loadedGeometry = useRef<{
    sessionId: string | undefined; imageId: string | undefined; crop: string; roi: string; size: ImageSize;
  } | null>(null);
  const [image, setImage] = useState<HTMLImageElement | null>(null);
  const overrideMask = useMaskImage(props.cutoutPreview?.maskUrl, props.onAssetError, "無法載入比較遮罩。");
  const difference = useMaskImage(props.cutoutPreview?.differenceUrl, props.onAssetError, "無法載入差異像素。");
  const mask = useMaskImage(props.maskUrl, props.onAssetError, "無法載入遮罩。");
  const lockedForeground = useMaskImage(props.lockedForegroundUrl, props.onAssetError, "無法載入鎖定區塊。");
  const lockedBackground = useMaskImage(props.lockedBackgroundUrl, props.onAssetError, "無法載入鎖定背景區塊。");
  const disagreement = useMaskImage(props.disagreementUrl, props.onAssetError, "無法載入候選差異。");
  const cropEdgeRisk = useMaskImage(props.cropEdgeRiskUrl, props.onAssetError, "無法載入工作區貼邊提示。");
  const [imageSize, setImageSize] = useState<ImageSize | null>(null);
  const [panning, setPanning] = useState(false);
  const [altHeld, setAltHeld] = useState(false);
  const [hover, setHover] = useState<{ x: number; y: number } | null>(null);
  const [twoPointFirst, setTwoPointFirst] = useState<ImagePoint | null>(null);
  const [twoPointOpposite, setTwoPointOpposite] = useState<ImagePoint | null>(null);
  const [editRegion, setEditRegion] = useState<Rect | null>(null);
  const [boxDraft, setBoxDraft] = useState<Rect | null>(null);
  const [draftStroke, setDraftStroke] = useState<number[][]>([]);
  const [peeking, setPeeking] = useState(false);
  const [legendHidden, setLegendHidden] = useState(false);
  const [guide, setGuide] = useState(false);
  const [focusHint, setFocusHint] = useState("");
  const concentration = useViewStore((s) => Boolean(s.concentration));
  const focused = useViewStore((s) => Boolean(s.objectBookmark));
  const [mode, setMode] = useState<CanvasMode>("overlay");
  const [divider, setDivider] = useState(50);
  const maskVisible = mode === "overlay";
  const inspecting = mode !== "overlay";

  const [boxTip, setBoxTip] = useState<string | null>(null);
  const [lockHint, setLockHint] = useState<string | null>(null);
  const [lockPreview, setPendingLock] = useState<{
    x: number; y: number; area: number; overlay: HTMLCanvasElement; key: string;
  } | null>(null);
  const snapshot = useViewStore((s) => s.snapshot);
  const viewport = useViewStore((s) => s.viewport);
  const viewSize = useViewStore((s) => s.viewSize);
  const tool = useViewStore((s) => s.tool);
  const setTool = useViewStore((s) => s.setTool);
  const snapEdges = useViewStore(s => s.edgeSnap);
  const brushRadius = useViewStore((s) => s.brushRadius);
  const selectedPromptId = useViewStore((s) => s.selectedPromptId);
  const setSelectedPromptId = useViewStore((s) => s.setSelectedPromptId);
  const setBrushRadius = useViewStore((s) => s.setBrushRadius);
  const setViewport = useViewStore((s) => s.setViewport);
  const fitImage = useViewStore((s) => s.fitImage);
  const frameRoi = useViewStore((s) => s.frameRoi);
  const actualSize = useViewStore((s) => s.actualSize);
  const userRoi = props.pendingRoi ?? snapshot?.user_roi_full;
  const workCrop = snapshot?.crop_rect_full;
  const editableCrop = workCrop?.length === 4 ? workCrop as Rect : null;
  const identity = useViewStore(reviewIdentity);
  const split = mode === "compare" ? viewSize.width * divider / 100 : 0;
  const cropKey = editableCrop?.join(",");
  useEffect(() => {
    if (!props.onQuickCheck || !snapshot?.selected_candidate_id || !imageSize || !mask ||
        (snapshot.assets.locked_foreground && !lockedForeground) ||
        (snapshot.assets.locked_background && !lockedBackground) || typeof Worker === "undefined") return;
    let worker: Worker | undefined;
    const timer = window.setTimeout(() => {
      try {
        const pixels = fullMask(mask, imageSize.width, imageSize.height, editableCrop, lockedForeground, lockedBackground);
        worker = new Worker(new URL("./quickCheck.worker.ts", import.meta.url), {type: "module"});
        worker.onmessage = ({data}) => {
          if (reviewIdentity(useViewStore.getState()) === identity) {
            props.onQuickCheck?.({key: identity, count: data.fragments + data.holes + data.edges});
          }
          worker?.terminate();
        };
        worker.postMessage({pixels, width: imageSize.width, crop: editableCrop}, [pixels.buffer]);
      } catch {
        // A blocked worker or unreadable asset leaves explicit host QA available.
        worker?.terminate();
      }
    }, 320);
    return () => { window.clearTimeout(timer); worker?.terminate(); };
  }, [identity, imageSize, mask, cropKey, lockedForeground, lockedBackground, props.onQuickCheck]);
  const layer = useMemo(() => {
    if ((mode !== "cutout" && mode !== "compare") || !image || !mask ||
        (snapshot?.assets.locked_foreground && !lockedForeground) ||
        (snapshot?.assets.locked_background && !lockedBackground)) return null;
    try {
      return cutoutLayer(image, mask, editableCrop, lockedForeground, lockedBackground);
    } catch {
      return null;
    }
  }, [mode, image, mask, cropKey, lockedForeground, lockedBackground,
      snapshot?.assets.locked_foreground, snapshot?.assets.locked_background]);
  useEffect(() => {
    setMode("overlay");
    setDivider(50);
  }, [snapshot?.protocol_session_id]);
  useEffect(() => {
    if (!snapshot?.assets.mask && !props.maskUrl) setMode("overlay");
  }, [snapshot?.assets.mask, props.maskUrl]);
  function showMode(next: CanvasMode) {
    if (activePointerId.current !== null) return;
    if (next !== "overlay" && tool === "extend-edit-edge") setTool("pan");
    setMode(next);
    setPendingLock(null);
    canvasRef.current?.focus({ preventScroll: true });
  }
  const canExtendCrop = Boolean(!props.readOnly && props.onExtendEditEdge && snapshot?.controls.extend_edit_edge && editableCrop && imageSize && (
    editableCrop[0] > 0 || editableCrop[1] > 0 || editableCrop[2] < imageSize.width || editableCrop[3] < imageSize.height
  ));
  const hasPaddedCrop = Boolean(
    userRoi?.length === 4 && workCrop?.length === 4 &&
    workCrop.some((coordinate, index) => coordinate !== userRoi[index]),
  );
  imageSizeRef.current = imageSize;

  useEffect(() => {
    if (tool !== "pan") setMode("overlay");
    if (boxGesture.current && boxGesture.current.tool !== tool) {
      boxGesture.current = null;
      setBoxDraft(null);
    }
  }, [tool]);

  const lockKey = JSON.stringify([snapshot?.protocol_session_id, snapshot?.revision, snapshot?.selected_candidate_id,
    snapshot?.assets.mask, snapshot?.assets.locked_foreground, snapshot?.assets.locked_background, workCrop, props.readOnly]);
  const pendingLock = lockPreview?.key === lockKey && snapshot?.controls.lock_region ? lockPreview : null;
  useEffect(() => {
    setPendingLock(null);
    setLockHint(null);
  }, [lockKey, tool]);
  useEffect(() => props.onEditRegionChange?.(editRegion), [editRegion, props.onEditRegionChange]);
  useEffect(() => props.onImageSizeChange?.(imageSize), [imageSize, props.onImageSizeChange]);

  function previewLock(point: ImagePoint) {
    setPendingLock(null);
    setLockHint(null);
    if (!mask || !editableCrop || !snapshot?.controls.lock_region) {
      setLockHint("請等目前遮罩載入後再點選。");
      return;
    }
    const [x0, y0, x1, y1] = editableCrop;
    try {
      if (mask.naturalWidth !== x1-x0 || mask.naturalHeight !== y1-y0) throw new Error("Invalid crop");
      const region = lockComponent(readMask(mask), x1-x0, y1-y0, point.x-x0, point.y-y0);
      if (!region) {
        setLockHint("請點選遮罩內要保護的區塊");
        return;
      }
      const overlay = paintPixels(region.pixels, x1-x0, y1-y0, [[0, 181, 161, 173]]);
      setPendingLock({...point, key: lockKey, area: region.area, overlay});
    } catch {
      setLockHint("無法預覽區塊，請重新載入遮罩。");
    }
  }

  useEffect(() => {
    setPeeking(false);
    setFocusHint("");
    setHover(null);
    // A pending corner belongs to one image/session and must never leak into
    // the next dataset item.
    setTwoPointFirst(null);
    setTwoPointOpposite(null);
    setEditRegion(null);
    boxGesture.current = null;
    setBoxDraft(null);
    setBoxTip(null);
  }, [snapshot?.protocol_session_id, snapshot?.image_id]);

  function fitFullImage(size?: ImageSize | null) {
    const next = size ?? imageSizeRef.current;
    if (!next || next.width <= 0 || next.height <= 0) return;
    fitImage(next.width, next.height);
  }

  function frameCurrentRoi() {
    const roi = useViewStore.getState().snapshot?.user_roi_full;
    if (!roi || roi.length !== 4) return;
    frameRoi([roi[0], roi[1], roi[2], roi[3]]);
  }

  function viewportAfterImageLoad(size: ImageSize) {
    const current = useViewStore.getState().snapshot;
    const roi = current?.user_roi_full;
    const crop = current?.crop_rect_full;
    const geometry = {
      sessionId: current?.protocol_session_id, imageId: current?.image_id,
      crop: crop?.join(",") ?? "", roi: roi?.join(",") ?? "", size,
    };
    const previous = loadedGeometry.current;
    loadedGeometry.current = geometry;
    // Snapshots mint new source URLs even when only the mask changed. A late
    // source load must not reframe an operator's zoom or pan between clicks.
    if (previous && previous.sessionId === geometry.sessionId && previous.imageId === geometry.imageId &&
        previous.crop === geometry.crop && previous.roi === geometry.roi &&
        previous.size.width === size.width && previous.size.height === size.height) return;
    const manualExtension = current?.history?.operations.some(({ kind, status }) =>
      status === "current" && (kind === "extend_edit_edge" || kind === "extend_edit_bottom"),
    );
    if (manualExtension && crop?.length === 4) {
      if (!previous || previous.sessionId !== geometry.sessionId) fitFullImage(size);
      else if (previous.crop !== geometry.crop) fitWorkCropIfClipped(crop as Rect, size);
      return;
    }
    if (roi && roi.length === 4) {
      frameRoi([roi[0], roi[1], roi[2], roi[3]]);
      return;
    }
    fitFullImage(size);
  }

  function zoomAtCenter(factor: number) {
    const size = useViewStore.getState().viewSize;
    setViewport(zoomViewportAt(useViewStore.getState().viewport, size.width / 2, size.height / 2, factor));
  }

  useEffect(() => {
    setImage(null);
    setImageSize(null);
    if (!props.imageUrl) {
      return;
    }
    let active = true;
    const next = new Image();
    if (props.imageUrl.startsWith("http")) next.crossOrigin = "anonymous";
    const loaded = () => {
      if (!active || next.naturalWidth <= 0 || next.naturalHeight <= 0) return;
      const size = { width: next.naturalWidth, height: next.naturalHeight };
      setImage(next);
      setImageSize(size);
      viewportAfterImageLoad(size);
      props.onAssetError?.("");
    };
    const failed = () => {
      if (!active) return;
      setImage(null);
      setImageSize(null);
      props.onAssetError?.("無法載入影像。");
    };
    next.addEventListener("load", loaded);
    next.addEventListener("error", failed);
    next.src = props.imageUrl;
    if (next.complete) loaded();
    return () => {
      active = false;
      next.removeEventListener("load", loaded);
      next.removeEventListener("error", failed);
    };
  }, [props.imageUrl, props.onAssetError]);

  useEffect(() => {
    const stage = stageRef.current;
    const canvas = canvasRef.current;
    if (!stage || !canvas) return;

    const applyStageSize = (width: number, height: number) => {
      const cssW = Math.max(1, Math.round(width));
      const cssH = Math.max(1, Math.round(height));
      if (cssW < MIN_STAGE || cssH < MIN_STAGE) return;
      const dpr = Math.min(typeof window !== "undefined" ? window.devicePixelRatio || 1 : 1, 2);
      const state = useViewStore.getState();
      const prev = state.viewSize;
      const bufferW = Math.max(1, Math.round(cssW * dpr));
      const bufferH = Math.max(1, Math.round(cssH * dpr));
      if (canvas.width !== bufferW) canvas.width = bufferW;
      if (canvas.height !== bufferH) canvas.height = bufferH;
      const sizeChanged = prev.width !== cssW || prev.height !== cssH;
      state.setViewMetrics({ width: cssW, height: cssH }, dpr);
      if (!sizeChanged) return;
      const loaded = loadedGeometry.current;
      const img = imageSizeRef.current ??
        (loaded && loaded.sessionId === state.snapshot?.protocol_session_id ? loaded.size : null);
      if (!img) return;
      if (state.viewIntent === "fit") {
        state.fitImage(img.width, img.height);
      } else if (state.viewIntent === "roi") {
        const roi = state.snapshot?.user_roi_full;
        if (roi && roi.length === 4) state.frameRoi([roi[0], roi[1], roi[2], roi[3]]);
        else {
          state.setViewport(preserveViewCenter(state.viewport, prev, { width: cssW, height: cssH }));
        }
      } else {
        state.setViewport(preserveViewCenter(state.viewport, prev, { width: cssW, height: cssH }));
      }
    };

    applyStageSize(stage.clientWidth, stage.clientHeight);
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver((entries) => {
      const entry = entries[0];
      if (!entry) return;
      applyStageSize(entry.contentRect.width, entry.contentRect.height);
    });
    observer.observe(stage);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    const dpr = viewport.dpr || 1;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.fillStyle = "#d8dee6";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.fillStyle = "#e7ecf1";
    ctx.fillRect(0, 0, viewSize.width, viewSize.height);
    ctx.imageSmoothingEnabled = viewport.zoom < 1.5;
    ctx.imageSmoothingQuality = viewport.zoom < 1.5 ? "high" : "low";
    if (image && imageSize) {
      ctx.drawImage(
        image,
        viewport.panX,
        viewport.panY,
        imageSize.width * viewport.zoom,
        imageSize.height * viewport.zoom,
      );
    }
    if (peeking || mode === "original") return;
    if (mode === "cutout" || mode === "compare") {
      if (layer) drawCutout(ctx, layer, viewport.panX, viewport.panY, viewport.zoom, split);
      return;
    }
    if (mask && imageSize && maskVisible) {
      const crop = snapshot?.crop_rect_full;
      const isCropMask =
        crop && (mask.naturalWidth !== imageSize.width || mask.naturalHeight !== imageSize.height);
      const maskX = isCropMask ? crop[0] : 0;
      const maskY = isCropMask ? crop[1] : 0;
      const maskWidth = isCropMask ? crop[2] - crop[0] : imageSize.width;
      const maskHeight = isCropMask ? crop[3] - crop[1] : imageSize.height;
      try {
        drawMaskOverlay(
          ctx,
          mask,
          maskX * viewport.zoom + viewport.panX,
          maskY * viewport.zoom + viewport.panY,
          maskWidth * viewport.zoom,
          maskHeight * viewport.zoom,
        );
      } catch {
        props.onAssetError?.("無法合成遮罩圖層。");
      }
    }
    if (lockedForeground && imageSize && maskVisible) {
      try {
        drawMaskOverlay(
          ctx,
          lockedForeground,
          viewport.panX,
          viewport.panY,
          imageSize.width * viewport.zoom,
          imageSize.height * viewport.zoom,
          [22, 150, 116],
          42,
          245,
        );
      } catch {
        props.onAssetError?.("無法顯示鎖定區塊。");
      }
    }
    if (lockedBackground && imageSize && maskVisible) {
      try {
        drawMaskOverlay(
          ctx,
          lockedBackground,
          viewport.panX,
          viewport.panY,
          imageSize.width * viewport.zoom,
          imageSize.height * viewport.zoom,
          [82, 96, 112],
          18,
          210,
        );
      } catch {
        props.onAssetError?.("無法顯示鎖定背景區塊。");
      }
    }
    if ((hasPaddedCrop || tool === "extend-edit-edge" || (canExtendCrop && tool === "roi")) && workCrop) {
      strokeRect(ctx, [workCrop[0], workCrop[1], workCrop[2], workCrop[3]], viewport, "#3aa0d8", true);
    }
    if (maskVisible && workCrop?.length === 4) {
      const [x0, y0, x1, y1] = workCrop;
      const cropWidth = x1 - x0;
      const cropHeight = y1 - y0;
      const position = imageToCss(x0, y0, viewport);
      const overlays = [
        { image: disagreement, color: DISAGREEMENT_RGB, alpha: 115 },
        { image: cropEdgeRisk, color: CROP_RISK_RGB, alpha: 235 },
      ];
      for (const overlay of overlays) {
        if (!overlay.image || overlay.image.naturalWidth !== cropWidth || overlay.image.naturalHeight !== cropHeight) continue;
        try {
          drawMaskOverlay(ctx, overlay.image, position.x, position.y,
            cropWidth * viewport.zoom, cropHeight * viewport.zoom, overlay.color, overlay.alpha, overlay.alpha);
        } catch {
          props.onAssetError?.("無法顯示遮罩比對提示。");
        }
      }
    }
  }, [peeking, mode, layer, split, canExtendCrop, cropEdgeRisk, disagreement, hasPaddedCrop, image, imageSize, lockedBackground, lockedForeground,
    mask, maskVisible, props.onAssetError, snapshot, tool, viewport, viewSize, workCrop]);

  useEffect(() => {
    const overlay = overlayRef.current;
    if (!overlay) return;
    const ctx = overlay.getContext("2d");
    if (!ctx) return;
    const dpr = viewport.dpr || 1;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, overlay.width, overlay.height);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const focus = userRoi;
    if (focus && focus.length === 4) {
      const crop = hasPaddedCrop && workCrop ? workCrop : focus;
      dimOutsideRegion(ctx, [crop[0], crop[1], crop[2], crop[3]], viewport, viewSize.width, viewSize.height);
      strokeRect(
        ctx,
        [focus[0], focus[1], focus[2], focus[3]],
        viewport,
        snapshot?.prototype?.matched ? "#7c3aed" : "#e6b800",
        false,
      );
    }
    if (tool === "lock-region" && pendingLock && workCrop) {
      const origin = imageToCss(workCrop[0], workCrop[1], viewport);
      ctx.imageSmoothingEnabled = false;
      ctx.drawImage(pendingLock.overlay, origin.x, origin.y,
        pendingLock.overlay.width * viewport.zoom, pendingLock.overlay.height * viewport.zoom);
    }
    if (editRegion && !(tool === "edit-region" && boxDraft)) {
      strokeRect(ctx, editRegion, viewport, "#149447", true);
    }
    if (boxDraft && (tool === "roi" || tool === "edit-region")) drawBoxDraft(ctx, boxDraft, viewport, tool);
    const selected = snapshot?.candidates.find(
      (candidate) => candidate.candidate_id === snapshot.selected_candidate_id,
    );
    const promptPoints = snapshot?.prompt_points ?? selected?.prompt_points ?? [];
    promptPoints.forEach((point, index) => {
      drawPromptPoint(
        ctx,
        point,
        viewport,
        selectedPromptId === (point.point_id ?? `prompt-${index}`),
      );
    });
    if (draftStroke.length > 0) {
      drawStrokePreview(
        ctx,
        draftStroke,
        viewport,
        brushRadius,
        tool === "erase" ? "rgba(198, 40, 40, 0.7)" : "rgba(47, 111, 237, 0.7)",
      );
    }
  }, [pendingLock, boxDraft, brushRadius, draftStroke, editRegion, hasPaddedCrop, selectedPromptId, snapshot, tool, userRoi, viewport, viewSize, workCrop]);

  useEffect(() => {
    const mini = minimapRef.current;
    if (!mini || !image || !imageSize) return;
    const maxW = 168;
    const maxH = 120;
    const scale = Math.min(maxW / imageSize.width, maxH / imageSize.height);
    const w = Math.max(1, Math.round(imageSize.width * scale));
    const h = Math.max(1, Math.round(imageSize.height * scale));
    if (mini.width !== w) mini.width = w;
    if (mini.height !== h) mini.height = h;
    const ctx = mini.getContext("2d");
    if (!ctx) return;
    ctx.imageSmoothingEnabled = true;
    ctx.fillStyle = "#cfd6de";
    ctx.fillRect(0, 0, w, h);
    ctx.drawImage(image, 0, 0, w, h);
    const visX = -viewport.panX / viewport.zoom;
    const visY = -viewport.panY / viewport.zoom;
    const visW = viewSize.width / viewport.zoom;
    const visH = viewSize.height / viewport.zoom;
    ctx.strokeStyle = "#2f6fed";
    ctx.lineWidth = 1.5;
    ctx.strokeRect(visX * scale, visY * scale, visW * scale, visH * scale);
  }, [image, imageSize, viewport, viewSize]);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const onWheel = (event: WheelEvent) => {
      if (!imageSizeRef.current || event.deltaY === 0) return;
      event.preventDefault();
      const rect = canvas.getBoundingClientRect();
      const unit = event.deltaMode === WheelEvent.DOM_DELTA_LINE ? 16
        : event.deltaMode === WheelEvent.DOM_DELTA_PAGE ? rect.height : 1;
      const steps = Math.min(4, Math.max(-4, -event.deltaY * unit / WHEEL_ZOOM_DISTANCE));
      setViewport(
        zoomViewportAt(
          useViewStore.getState().viewport,
          event.clientX - rect.left,
          event.clientY - rect.top,
          Math.pow(ZOOM_STEP, steps),
        ),
      );
    };
    canvas.addEventListener("wheel", onWheel, { passive: false });
    return () => canvas.removeEventListener("wheel", onWheel);
  }, [setViewport]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (document.querySelector('dialog[open], [role="dialog"][aria-modal="true"]')) return;
      if (event.key === "Alt") setAltHeld(true);
      if (event.key === "Escape" && cleanKey(event) &&
          !(event.target instanceof Element && event.target.closest('input,textarea,select,[contenteditable=true]'))) {
        if (activePointerId.current !== null) cancelPointerGesture();
        else if (inspecting) setMode("overlay");
        else if (props.onCancelPendingRoi) props.onCancelPendingRoi();
        else if (pendingLock) setPendingLock(null);
        else if (focused) useViewStore.getState().toggleObjectFocus(null);
        else if (concentration) useViewStore.getState().toggleConcentration();
        else return;
        event.preventDefault();
        return;
      }
      const command = viewCommand(event);
      if (command && imageSize && activePointerId.current === null) {
        event.preventDefault();
        if (command === "help") setGuide(true);
        if (command === "original") setPeeking(true);
        if (command === "object") focusObject();
        if (command === "concentrate") useViewStore.getState().toggleConcentration();
        return;
      }
      if (!allowsShortcut(event, event.key === "+" || event.key === "_")) return;
      if (event.key === "0") {
        event.preventDefault();
        fitFullImage();
        return;
      }
      if (event.key === "9") {
        event.preventDefault();
        frameCurrentRoi();
        return;
      }
      if (event.key.toLowerCase() === "o") {
        event.preventDefault();
        if (mask) showMode(maskVisible ? "original" : "overlay");
        return;
      }
      if (event.key.toLowerCase() === "h") {
        event.preventDefault();
        if (!event.repeat) togglePanTool();
        return;
      }
      if (event.key === "+" || event.key === "=") {
        event.preventDefault();
        zoomAtCenter(ZOOM_STEP);
        return;
      }
      if (event.key === "-" || event.key === "_") {
        event.preventDefault();
        zoomAtCenter(1 / ZOOM_STEP);
      }
    };
    const onKeyUp = (event: KeyboardEvent) => {
      if (event.key === "Alt") setAltHeld(false);
      if (event.key.toLowerCase() === "v" || event.code === "KeyV") setPeeking(false);
    };
    const onBlur = () => { setAltHeld(false); setPeeking(false); };
    window.addEventListener("keydown", onKey);
    window.addEventListener("keyup", onKeyUp);
    window.addEventListener("blur", onBlur);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("keyup", onKeyUp);
      window.removeEventListener("blur", onBlur);
    };
  }, [actualSize, fitImage, frameRoi, props.readOnly, setTool, setViewport, focused, concentration,
    mode, mask, imageSize, lockedForeground, lockedBackground, editableCrop, pendingLock, lockKey, props.onCancelPendingRoi]);

  function focusObject() {
    const state = useViewStore.getState();
    setFocusHint("");
    if (state.objectBookmark) return state.toggleObjectFocus(null);
    if (!mask || !imageSize) return setFocusHint("請先選擇遮罩。");
    if ((props.lockedForegroundUrl && !lockedForeground) || (props.lockedBackgroundUrl && !lockedBackground))
      return setFocusHint("鎖定區塊載入中，請稍後重試。");
    try {
      const pixels = fullMask(mask, imageSize.width, imageSize.height, editableCrop, lockedForeground, lockedBackground);
      const { bounds } = extent(pixels, imageSize.width);
      if (bounds) state.toggleObjectFocus(bounds);
      else setFocusHint("目前遮罩沒有前景。");
    } catch {
      setFocusHint("無法載入完整前景，請重新選擇遮罩。");
    }
  }

  function togglePanTool() {
    const current = useViewStore.getState().tool;
    if (current === "pan") {
      setTool(previousPanTool.current);
    } else {
      previousPanTool.current = current;
      setTool("pan");
    }
  }

  function pointForEvent(e: React.PointerEvent<HTMLCanvasElement>) {
    if (!imageSize) return null;
    const rect = e.currentTarget.getBoundingClientRect();
    const {viewport:view,viewSize:size}=useViewStore.getState();
    const brush = tool === "brush" || tool === "erase";
    const cssX = e.clientX - rect.left;
    const cssY = e.clientY - rect.top;
    const point = cssToImage(cssX,cssY,view,imageSize.width,imageSize.height);
    if (!image || !brush) return point;
    const cx=cssX-view.panX, cy=cssY-view.panY;
    // Do not clamp the loupe to a border while the cursor is in letterboxing.
    // During a pending resize, retain the old pointer mapping until measurement.
    if (Math.abs(size.width - rect.width) < 1 && Math.abs(size.height - rect.height) < 1 &&
        (cx < 0 || cy < 0 || cx >= imageSize.width*view.zoom || cy >= imageSize.height*view.zoom)) return null;
    if (!snapEdges) return point;
    const [x,y] = brushPoint(image, point.x, point.y, [editableCrop,editRegion], [lockedForeground,lockedBackground]);
    return {x,y};
  }

  function isPanGesture(e: React.PointerEvent<HTMLCanvasElement>) {
    return e.button === 1 || (e.button === 0 && (e.altKey || inspecting || tool === "pan"));
  }

  function startBox(e: React.PointerEvent<HTMLCanvasElement>, boxTool: BoxTool, img: ImagePoint) {
    const rect = e.currentTarget.getBoundingClientRect();
    const clickX = e.clientX - rect.left;
    const clickY = e.clientY - rect.top;
    const view = useViewStore.getState().viewport;
    props.onCancelPendingRoi?.();
    let anchor = img;
    let corner: TwoPointCorner | null = null;
    if (boxTool === "edit-region" && twoPointFirst && twoPointOpposite) {
      const distance = (point: ImagePoint) => {
        const css = imageToCss(point.x + 0.5, point.y + 0.5, view);
        return Math.hypot(css.x - clickX, css.y - clickY);
      };
      const firstDistance = distance(twoPointFirst);
      const oppositeDistance = distance(twoPointOpposite);
      if (Math.min(firstDistance, oppositeDistance) <= CORNER_HIT_RADIUS) {
        corner = firstDistance <= oppositeDistance ? "first" : "opposite";
        anchor = corner === "first" ? twoPointOpposite : twoPointFirst;
      }
    }
    boxGesture.current = { tool: boxTool, start: { x: e.clientX, y: e.clientY }, anchor, corner, dragged: false };
    setBoxTip(null);
    capturePointer(e);
  }

  function boxIsDragged(gesture: BoxGesture, e: React.PointerEvent<HTMLCanvasElement>) {
    return gesture.dragged || Math.hypot(e.clientX - gesture.start.x, e.clientY - gesture.start.y) >= BOX_DRAG_DISTANCE;
  }

  function commitBox(boxTool: BoxTool, first: ImagePoint, opposite: ImagePoint) {
    const rect = rectFromCorners(first, opposite);
    if (rect[2] - rect[0] < MIN_BOX_PIXELS || rect[3] - rect[1] < MIN_BOX_PIXELS) {
      setBoxTip("框選至少要有 4 × 4 像素，請拉大一點。");
      return;
    }
    setBoxTip(null);
    if (boxTool === "roi") {
      setTwoPointFirst(null);
      setTwoPointOpposite(null);
      setEditRegion(null);
      props.onRoi(rect);
    } else {
      setTwoPointFirst(first);
      setTwoPointOpposite(opposite);
      setEditRegion(rect);
    }
  }

  function finishBox(e: React.PointerEvent<HTMLCanvasElement>, gesture: BoxGesture) {
    const point = pointForEvent(e);
    boxGesture.current = null;
    setBoxDraft(null);
    releasePointerCapture(e);
    if (!point || e.button !== 0 || tool !== gesture.tool) return;
    e.preventDefault();
    if (boxIsDragged(gesture, e)) {
      if (gesture.corner === "first") commitBox(gesture.tool, point, gesture.anchor);
      else commitBox(gesture.tool, gesture.anchor, point);
    } else if (!twoPointFirst) {
      setTwoPointFirst(point);
    } else if (gesture.tool === "edit-region" && twoPointOpposite) {
      // Keep the existing two-click workflow whose subsequent clicks adjust the nearer corner.
      const corner = nearestTwoPointCorner(point, twoPointFirst, twoPointOpposite);
      if (corner === "first") commitBox(gesture.tool, point, twoPointOpposite);
      else commitBox(gesture.tool, twoPointFirst, point);
    } else {
      commitBox(gesture.tool, twoPointFirst, point);
    }
  }

  function cancelPointerGesture() {
    activePointerId.current = null;
    boxGesture.current = null;
    pan.current = null;
    drag.current = null;
    stroke.current = [];
    setBoxDraft(null);
    setPanning(false);
    setDraftStroke([]);
  }

  function releasePointerCapture(e: React.PointerEvent<HTMLCanvasElement>) {
    activePointerId.current = null;
    if (
      typeof e.currentTarget.hasPointerCapture === "function" &&
      e.currentTarget.hasPointerCapture(e.pointerId) &&
      typeof e.currentTarget.releasePointerCapture === "function"
    ) {
      e.currentTarget.releasePointerCapture(e.pointerId);
    }
  }

  function capturePointer(e: React.PointerEvent<HTMLCanvasElement>) {
    if (typeof e.currentTarget.setPointerCapture === "function") {
      e.currentTarget.setPointerCapture(e.pointerId);
    }
    activePointerId.current = e.pointerId;
  }

  const imageFits =
    !!imageSize &&
    imageSize.width * viewport.zoom <= viewSize.width + 1 &&
    imageSize.height * viewport.zoom <= viewSize.height + 1;
  const showMinimap = Boolean(image && imageSize && !imageFits);
  const hasRoi = Boolean(snapshot?.user_roi_full && snapshot.user_roi_full.length === 4);
  const selectedCandidate = snapshot?.candidates.find(
    (candidate) => candidate.candidate_id === snapshot.selected_candidate_id,
  );
  const promptPoints = snapshot?.prompt_points ?? selectedCandidate?.prompt_points ?? [];
  const manual = selectedCandidate?.source === "manual_edit" || selectedCandidate?.source === "manual_empty";
  const canRefine = !props.readOnly && Boolean(snapshot?.controls.refine && selectedCandidate?.capabilities.can_refine);
  const samToolReason = props.readOnly || canRefine
    ? null
    : props.handoffImportState === "untouched"
      ? "請先框選要交給 SAM 處理的範圍，再使用補選或排除。"
    : props.handoffImportState === "edited"
      ? "目前遮罩已有手動修改；請先儲存並返回，不能用 SAM 覆蓋手動編輯。"
    : manual
      ? "這個遮罩沒有可用的 SAM 狀態，無法補選或排除。可用畫筆或擦除繼續修補。"
      : selectedCandidate
        ? "目前選項不支援 SAM 加點；可改選 SAM 選項，或使用畫筆修補。"
        : "請先選擇一個 SAM 選項，才能使用補選或排除。";
  const cursor =
    panning || altHeld || inspecting || tool === "pan"
      ? panning
        ? "grabbing"
        : "grab"
      : tool === "point" || tool === "point-remove"
        ? "cell"
        : tool === "brush" || tool === "erase"
          ? "none"
          : tool === "prompt-select" || tool === "lock-region"
            ? "pointer"
          : "crosshair";

  const overlayTools: Array<{
    id: Tool;
    label: string;
    testid: string;
    enabled: boolean;
    title?: string;
  }> = [
    {
      id: "roi",
      label: "框選",
      testid: "tool-roi",
      enabled: Boolean(snapshot?.controls.roi),
      title: "拖曳拉框，或點兩個對角，建立 SAM 搜尋範圍",
    },
    {
      id: "edit-region",
      label: "編輯範圍",
      testid: "tool-edit-region",
      // Work-area selection is independent from candidate/local-edit
      // availability.  It can be prepared as soon as the current session is
      // still editable; brush/erase remains gated by its own capability.
      enabled: Boolean(snapshot?.controls.roi),
      title: "拖曳拉框，或點兩個對角，限制畫筆與擦除範圍",
    },
    {
      id: "point",
      label: "＋ 補選",
      testid: "tool-point",
      enabled: canRefine,
      title: samToolReason ?? "點選要加入前景的位置",
    },
    {
      id: "point-remove",
      label: "－ 排除",
      testid: "tool-point-remove",
      enabled: canRefine,
      title: samToolReason ?? "點選要排除的背景位置",
    },
    {
      id: "prompt-select",
      label: "管理點位",
      testid: "tool-prompt-select",
      enabled: promptPoints.length > 0,
      title: "點選畫布上的綠色或紅色提示點，再到右側刪除",
    },
    {
      id: "brush",
      label: "畫筆",
      testid: "tool-brush",
      enabled: Boolean(snapshot?.controls.local_edit || editRegion),
      title: editRegion ? "在編輯範圍內畫入前景" : "畫入前景",
    },
    {
      id: "erase",
      label: "擦除",
      testid: "tool-erase",
      enabled: Boolean(snapshot?.controls.local_edit || editRegion),
      title: editRegion ? "在編輯範圍內擦除前景" : "擦除前景",
    },
    {
      id: "lock-region",
      label: "鎖定區塊",
      testid: "tool-lock-region",
      enabled: Boolean(snapshot?.controls.lock_region && props.onLockRegion),
      title: "點一下已完成的粉紅區塊，保護它並繼續處理其他區域",
    },
    {
      id: "pan",
      label: "平移",
      testid: "tool-pan",
      enabled: Boolean(imageSize),
      title: "按 H 切換平移，或按住 Option / Alt 拖曳",
    },
  ];
  const focusRect = userRoi ?? null;
  const focusCss = focusRect ? imageToCss(focusRect[0], focusRect[1], viewport) : null;
  const computing = Boolean(props.computePhase && props.computePhase !== "idle");
  const badge = focusRect
    ? regionBadge({
        computePhase: props.computePhase ?? "idle",
        dinoMatched: Boolean(snapshot?.prototype?.matched),
        drafting: false,
      })
    : null;
  const pendingLockCss = pendingLock
    ? imageToCss(pendingLock.x, pendingLock.y, viewport)
    : null;

  function fitWorkCropIfClipped(crop: Rect, size?: ImageSize) {
    const view = useViewStore.getState();
    const start = imageToCss(crop[0], crop[1], view.viewport);
    const end = imageToCss(crop[2], crop[3], view.viewport);
    if (start.x < 24 || start.y < 24 || end.x > view.viewSize.width - 36 || end.y > view.viewSize.height - 36) fitFullImage(size);
  }

  function beginCropExtension() {
    if (!editableCrop || !canExtendCrop) return;
    if (tool === "extend-edit-edge") {
      setTool("brush");
      return;
    }
    setMode("overlay");
    fitWorkCropIfClipped(editableCrop);
    setTool("extend-edit-edge");
  }

  async function applyCropExtension(edge: EditCropEdge, coordinate: number) {
    if (!canExtendCrop || !editableCrop || !props.onExtendEditEdge) return;
    const expanded = await props.onExtendEditEdge(edge, coordinate);
    if (!expanded) return;
    // Clip the brush to the newly exposed strip to protect the old mask at the seam.
    const strip = editCropStrip(editableCrop, edge, coordinate);
    setEditRegion(strip);
    setTwoPointFirst({ x: strip[0], y: strip[1] });
    setTwoPointOpposite({ x: strip[2] - 1, y: strip[3] - 1 });
    fitWorkCropIfClipped(expanded);
    setTool("brush");
  }

  useEffect(() => {
    const ref = props.extensionRef;
    if (!ref) return;
    ref.current = canExtendCrop ? applyCropExtension : null;
    return () => { ref.current = null; };
  });

  return (
    <div className="viewer" data-peeking={peeking} data-mode={mode}>
      {guide && <ShortcutGuide handoff={props.handoff} close={() => setGuide(false)} />}
      <div className="viewer-chrome">
        <div className="viewer-actions">
          <div className="view-modes" role="group" aria-label="畫布檢視">
            <button type="button" data-testid="view-original" disabled={!imageSize}
              title="看原圖，也可按住 V 暫看" aria-pressed={peeking || mode === "original"}
              onClick={() => showMode("original")}>原圖</button>
            <button type="button" data-testid="toggle-mask" disabled={!mask && !inspecting}
              title="顯示或隱藏切割結果（O）" aria-pressed={!peeking && maskVisible}
              onClick={() => showMode(maskVisible ? "original" : "overlay")}>遮罩</button>
            <button type="button" data-testid="view-cutout" disabled={!mask}
              aria-pressed={!peeking && mode === "cutout"} onClick={() => showMode("cutout")}>去背</button>
            <button type="button" data-testid="view-compare" disabled={!mask}
              aria-pressed={!peeking && mode === "compare"} onClick={() => showMode("compare")}>對照</button>
          </div>
          <button className="btn viewer-fit" type="button" data-testid="concentrate" disabled={!imageSize}
            aria-pressed={concentration} aria-keyshortcuts="Shift+Z" title="工作區全螢幕（Shift + Z）"
            onClick={() => useViewStore.getState().toggleConcentration()}>{concentration ? "退出專注" : "專注"}</button>
          <button className="btn viewer-fit" type="button" data-testid="focus-object" aria-keyshortcuts="Shift+9"
            disabled={!imageSize} aria-pressed={focused} onClick={focusObject}>{focused ? "回復視角" : "聚焦物件"}</button>
          <button className="btn viewer-fit" type="button" title="快捷鍵說明（?）" aria-label="快捷鍵說明"
            onClick={() => setGuide(true)}>?</button>
          <div className="viewer-zoom-group" role="group" aria-label="畫布縮放">
            <button
              type="button"
              className="btn viewer-fit"
              data-testid="viewer-zoom-out"
              aria-label="縮小"
              title="縮小（−）"
              onClick={() => zoomAtCenter(1 / ZOOM_STEP)}
              disabled={!imageSize}
            >
              −
            </button>
            <button
              type="button"
              className="btn viewer-fit viewer-zoom"
              data-testid="viewer-zoom"
              aria-label={`目前縮放 ${Math.round(viewport.zoom * 100)}%，切換至原尺寸`}
              title="回到原尺寸（100%）"
              onClick={() => {
                if (!imageSize) return;
                actualSize(imageSize.width, imageSize.height);
              }}
              disabled={!imageSize}
            >
              {Math.round(viewport.zoom * 100)}%
              <span className="viewer-zoom-original">原尺寸</span>
            </button>
            <button
              type="button"
              className="btn viewer-fit"
              data-testid="viewer-zoom-in"
              aria-label="放大"
              title="放大（+）"
              onClick={() => zoomAtCenter(ZOOM_STEP)}
              disabled={!imageSize}
            >
              +
            </button>
          </div>
          <button
            type="button"
            className="btn viewer-fit"
            data-testid="viewer-fit"
            title="讓整張圖符合視窗（0）"
            onClick={() => fitFullImage()}
            disabled={!imageSize}
          >
            適合視窗
          </button>
          <button
            type="button"
            className="btn viewer-fit"
            data-testid="viewer-frame-roi"
            title={hasRoi ? "把畫面縮放到黃框（9）" : "先建立黃框才能縮放"}
            onClick={frameCurrentRoi}
            disabled={!hasRoi}
          >
            縮放至黃框
          </button>
          {props.onExpandRoi && !inspecting && (
            <button
              type="button"
              className="btn viewer-fit"
              data-testid="expand-roi"
              aria-keyshortcuts="X"
              title="擴大搜尋範圍並重新產生遮罩（X）"
              onClick={props.onExpandRoi}
              disabled={!hasRoi || !snapshot?.controls.roi}
            >
              擴大框<span aria-hidden="true"> · 重算</span>
            </button>
          )}
          {props.onExtendEditEdge && !inspecting && (
            <button
              type="button"
              className={tool === "extend-edit-edge" ? "btn viewer-fit active" : "btn viewer-fit"}
              aria-label="延伸工作框"
              data-testid="extend-edit-edge"
              aria-pressed={tool === "extend-edit-edge"}
              title="向外拖曳藍框任一邊，保留目前遮罩並增加筆刷範圍"
              onClick={beginCropExtension}
              disabled={!canExtendCrop}
            >
              延伸<span aria-hidden="true"> · 保留</span>
            </button>
          )}
        </div>
      </div>
      <div className="viewer-stage" ref={stageRef}>
        {mode === "compare" && layer && <div className="compare-divider" style={{left: split}}>
          <input type="range" aria-label="原圖與去背分界" min="0" max="100" value={divider}
            style={{width: viewSize.width, left: -split}}
            onChange={e => setDivider(Number(e.target.value))}
            onKeyDown={e => {
              if (e.key === "Escape") {e.preventDefault(); showMode("overlay");}
            }}/>
        </div>}
        {inspecting && mode !== "original" && !layer &&
          <span className="compute-banner" role="status">{image && mask ? "無法合成去背影像，請檢查遮罩與鎖定圖層。" : "載入去背影像…"}</span>}
        <FloatingTools>
          {overlayTools.map((item) => (
            <button
              key={item.id}
              type="button"
              data-testid={item.testid}
              className={!inspecting && tool === item.id ? "tool-chip active" : "tool-chip"}
              disabled={!item.enabled || (props.readOnly && item.id !== "pan")}
              title={item.title}
              aria-pressed={!inspecting && tool === item.id}
              aria-keyshortcuts={item.id === "pan" ? "H" : undefined}
              onClick={() => {
                if (item.id !== "pan") setMode("overlay");
                if (item.id === "pan") {
                  togglePanTool();
                  return;
                }
                if ((item.id === "roi" || item.id === "edit-region") &&
                    !(tool === "pan" && previousPanTool.current === item.id)) {
                  props.onCancelPendingRoi?.();
                  // Clicking the mode button again starts a fresh pair of
                  // corners, which is also the escape hatch after a bad box.
                  setTwoPointFirst(null);
                  setTwoPointOpposite(null);
                  setEditRegion(null);
                  boxGesture.current = null;
                  setBoxDraft(null);
                  setBoxTip(null);
                }
                setTool(item.id);
              }}
            >
              {item.label}
            </button>
          ))}
        </FloatingTools>
        {samToolReason && snapshot?.candidates.length && tool !== "lock-region" && tool !== "extend-edit-edge" ? (
          <div className="viewer-tool-note" data-testid="sam-tool-reason">
            <span>{samToolReason}</span>
            {!props.handoffImportState && manual && props.onUndoStep ? (
              <button
                type="button"
                className="btn"
                data-testid="undo-manual-step"
                onClick={props.onUndoStep}
              >
                復原上一步
              </button>
            ) : null}
          </div>
        ) : null}
        {(tool === "roi" || tool === "edit-region") ? (
          <div className="two-point-box-note" data-testid="two-point-box-instruction">
            {boxDraft
              ? `${boxDraft[2] - boxDraft[0]} × ${boxDraft[3] - boxDraft[1]} px · 放開完成`
              : tool === "roi"
              ? twoPointFirst
                ? "第一個角已選，縮放或平移後可再點對角；Esc 取消"
                : props.pendingRoi ? (props.onCancelPendingRoi
                  ? <>黃框已保留，請在上方選擇類別。<button type="button" className="cancel-pending-roi"
                      onClick={props.onCancelPendingRoi}>取消框選 (Esc)</button></>
                  : "正在載入選取的類別…")
                : canExtendCrop && mask ? "拖藍色箭頭保留遮罩，延伸後只能手修。"
                : "拖曳建立搜尋範圍。也可先點第一個角，再點對角"
              : twoPointOpposite
                ? "編輯範圍已建立，可拖曳角點調整，再選畫筆或擦除"
                : twoPointFirst
                  ? "第一個角已選，請再點對角完成編輯範圍；Esc 取消"
                  : "拖曳設定編輯範圍；用點選時，請點第一個角，再點對角"}
          </div>
        ) : null}
        {tool === "pan" ? <div className="two-point-box-note">拖曳平移，按 H 回到原工具</div> : null}
        {editRegion && (tool === "brush" || tool === "erase") ? (
          <div className="edit-region-note" data-testid="edit-region-note">
            編輯範圍：畫筆／擦除只修改框內
            <button
              type="button"
              className="btn"
              data-testid="clear-edit-region"
              onClick={() => {
                setEditRegion(null);
                setTwoPointFirst(null);
                setTwoPointOpposite(null);
              }}
            >
              清除範圍
            </button>
          </div>
        ) : null}
        {tool === "lock-region" ? (
          <div
            className="lock-preview"
            data-testid="lock-preview"
          >
            <span role="status">{pendingLock ? `青綠色區塊共 ${pendingLock.area} 像素，確認鎖定？` :
              lockHint ?? "點要保護的粉紅區塊，再按「確認鎖定」。"}</span>
            {pendingLock ? (
              <>
                <button
                  type="button"
                  className="btn accept"
                  data-testid="confirm-lock-region"
                  onClick={() => {
                    if (!props.readOnly && snapshot === useViewStore.getState().snapshot) {
                      props.onLockRegion?.(pendingLock.x, pendingLock.y);
                    }
                    setPendingLock(null);
                  }}
                >
                  確認鎖定
                </button>
                <button
                  type="button"
                  className="btn"
                  data-testid="cancel-lock-region"
                  onClick={() => setPendingLock(null)}
                >
                  取消
                </button>
              </>
            ) : null}
          </div>
        ) : null}
        {pendingLockCss && tool === "lock-region" ? (
          <span aria-hidden="true" className="lock-target" style={{
            left: pendingLockCss.x + 0.5 * viewport.zoom, top: pendingLockCss.y + 0.5 * viewport.zoom,
          }} />
        ) : null}
        {!inspecting && (tool === "extend-edit-edge" || (tool === "roi" && !boxDraft && !twoPointFirst && !!mask)) &&
         canExtendCrop && editableCrop && imageSize ? (
          <>
            <EditCropHandles
              key={`${snapshot?.protocol_session_id}:${snapshot?.revision}`}
              inline={tool !== "extend-edit-edge"}
              crop={editableCrop}
              imageSize={imageSize}
              viewport={viewport}
              viewSize={viewSize}
              onApply={applyCropExtension}
              onCancel={() => { if (tool === "extend-edit-edge") setTool("brush"); }}
            />
          </>
        ) : null}
        <canvas
          ref={canvasRef}
          data-testid="annotation-canvas"
          data-image-width={imageSize?.width}
          data-image-height={imageSize?.height}
          data-session-id={snapshot?.protocol_session_id ?? ""}
          data-user-roi={snapshot?.user_roi_full?.join(",") ?? ""}
          data-zoom={viewport.zoom.toFixed(4)}
          data-pan-x={viewport.panX.toFixed(2)}
          data-pan-y={viewport.panY.toFixed(2)}
          data-view-width={viewSize.width}
          data-view-height={viewSize.height}
          width={Math.max(1, Math.round(viewSize.width * (viewport.dpr || 1)))}
          height={Math.max(1, Math.round(viewSize.height * (viewport.dpr || 1)))}
          tabIndex={imageSize ? 0 : -1}
          aria-label="影像標註畫布"
          aria-describedby={navigationHintId}
          style={{ touchAction: "none", cursor }}
          onKeyDown={(e) => {
            if (!imageSize || !cleanKey(e.nativeEvent)) return;
            if (e.key === "Escape" && (boxGesture.current || (twoPointFirst && !twoPointOpposite))) {
              const pointerId = activePointerId.current;
              cancelPointerGesture();
              if (pointerId !== null && e.currentTarget.hasPointerCapture?.(pointerId)) {
                e.currentTarget.releasePointerCapture(pointerId);
              }
              if (!twoPointOpposite) setTwoPointFirst(null);
              setBoxTip(null);
              e.preventDefault();
              return;
            }
            if (activePointerId.current !== null || e.altKey || e.metaKey || e.ctrlKey) return;
            const dx = e.key === "ArrowLeft" ? PAN_KEY_DISTANCE : e.key === "ArrowRight" ? -PAN_KEY_DISTANCE : 0;
            const dy = e.key === "ArrowUp" ? PAN_KEY_DISTANCE : e.key === "ArrowDown" ? -PAN_KEY_DISTANCE : 0;
            if (!dx && !dy) return;
            e.preventDefault();
            setViewport(panViewport(useViewStore.getState().viewport, dx, dy));
          }}
          onPointerDown={(e) => {
            if (peeking || !imageSize || activePointerId.current !== null) return;
            e.currentTarget.focus({ preventScroll: true });
            if (isPanGesture(e)) {
              e.preventDefault();
              capturePointer(e);
              pan.current = { x: e.clientX, y: e.clientY };
              setPanning(true);
              return;
            }
            if (props.readOnly || tool === "extend-edit-edge") return;
            const img = pointForEvent(e);
            if (!img) return;
            if (tool === "roi" || tool === "edit-region") {
              if (e.button === 0 && (tool === "edit-region" || snapshot?.controls.roi)) {
                e.preventDefault();
                startBox(e, tool, img);
              }
              return;
            }
            // Prevent the WebView's native drag/text-selection handling from
            // swallowing a brush stroke before pointer-up reaches React.
            e.preventDefault();
            if (tool === "point" || tool === "point-remove") {
              props.onPoint(img.x, img.y, pointLabelForInput(tool, e.button));
              return;
            }
            if (tool === "prompt-select") {
              if (props.promptMoveMode && selectedPromptId) {
                props.onPromptMove?.(selectedPromptId, img.x, img.y);
                props.onPromptMoveDone?.();
                return;
              }
              const rect = e.currentTarget.getBoundingClientRect();
              const clickX = e.clientX - rect.left;
              const clickY = e.clientY - rect.top;
              const closest = promptPoints
                .map((point, index) => {
                  const css = imageToCss(point.x, point.y, viewport);
                  return {
                    id: point.point_id ?? `prompt-${index}`,
                    distance: Math.hypot(clickX - css.x, clickY - css.y),
                  };
                })
                .filter((point) => point.distance <= 14)
                .sort((a, b) => a.distance - b.distance)[0];
              setSelectedPromptId(closest?.id ?? null);
              return;
            }
            if (tool === "lock-region") {
              previewLock(img);
              return;
            }
            capturePointer(e);
            drag.current = { x: img.x, y: img.y };
            stroke.current = [[img.x, img.y]];
            if (tool === "brush" || tool === "erase") setDraftStroke([[img.x, img.y]]);
          }}
          onPointerMove={(e) => {
            if (activePointerId.current !== null && e.pointerId !== activePointerId.current) return;
            const img = pointForEvent(e);
            setHover(img);
            if (pan.current) {
              setViewport(
                panViewport(
                  useViewStore.getState().viewport,
                  e.clientX - pan.current.x,
                  e.clientY - pan.current.y,
                ),
              );
              pan.current = { x: e.clientX, y: e.clientY };
              return;
            }
            const gesture = boxGesture.current;
            if (gesture && img && boxIsDragged(gesture, e)) {
              gesture.dragged = true;
              setBoxDraft(rectFromCorners(gesture.anchor, img));
              return;
            }
            if (!drag.current) return;
            if (img) {
              stroke.current.push([img.x, img.y]);
              if (tool === "brush" || tool === "erase") {
                setDraftStroke(stroke.current.slice());
              }
            }
          }}
          onPointerLeave={() => setHover(null)}
          onPointerUp={(e) => {
            if (activePointerId.current !== null && e.pointerId !== activePointerId.current) return;
            if (pan.current) {
              pan.current = null;
              setPanning(false);
              releasePointerCapture(e);
              return;
            }
            if (boxGesture.current) {
              finishBox(e, boxGesture.current);
              return;
            }
            if (!drag.current) {
              if (activePointerId.current === e.pointerId) releasePointerCapture(e);
              return;
            }
            e.preventDefault();
            drag.current = null;
            setDraftStroke([]);
            if (tool === "brush" || tool === "erase") {
              props.onStroke(stroke.current, tool === "erase", editRegion);
            }
            releasePointerCapture(e);
            stroke.current = [];
          }}
          onPointerCancel={(e) => {
            if (activePointerId.current !== e.pointerId) return;
            releasePointerCapture(e);
            cancelPointerGesture();
          }}
          onLostPointerCapture={(e) => {
            if (activePointerId.current === e.pointerId) cancelPointerGesture();
          }}
          onDoubleClick={(e) => {
            e.preventDefault();
            fitFullImage();
          }}
          onAuxClick={(e) => e.preventDefault()}
          onContextMenu={(e) => e.preventDefault()}
        />
        <canvas
          ref={overlayRef}
          className="viewer-overlay"
          aria-hidden="true"
          width={Math.max(1, Math.round(viewSize.width * (viewport.dpr || 1)))}
          height={Math.max(1, Math.round(viewSize.height * (viewport.dpr || 1)))}
        />
        {editRegion && !(tool === "edit-region" && boxDraft) ? (
          <div
            className="edit-region-label"
            data-testid="edit-region-overlay"
            style={{
              left: Math.max(4, editRegion[0] * viewport.zoom + viewport.panX),
              top: Math.max(4, editRegion[1] * viewport.zoom + viewport.panY - 20),
            }}
          >
            編輯範圍
          </div>
        ) : null}
        {twoPointFirst && !boxDraft ? (() => {
          const css = imageToCss(twoPointFirst.x, twoPointFirst.y, viewport);
          return (
            <div
              className="two-point-corner"
              data-testid="two-point-corner-1"
              data-image-x={twoPointFirst.x}
              data-image-y={twoPointFirst.y}
              style={{ left: css.x + 0.5 * viewport.zoom, top: css.y + 0.5 * viewport.zoom }}
              aria-label="第一個角"
            >1</div>
          );
        })() : null}
        {twoPointOpposite && !boxDraft ? (() => {
          const css = imageToCss(twoPointOpposite.x, twoPointOpposite.y, viewport);
          return (
            <div
              className="two-point-corner"
              data-testid="two-point-corner-2"
              data-image-x={twoPointOpposite.x}
              data-image-y={twoPointOpposite.y}
              style={{ left: css.x + 0.5 * viewport.zoom, top: css.y + 0.5 * viewport.zoom }}
              aria-label="第二個角"
            >2</div>
          );
        })() : null}
        {!inspecting && hover && image && !panning && (tool === "brush" || tool === "erase") &&
          <BrushLoupe image={image} x={hover.x} y={hover.y} view={viewport} size={viewSize}
            radius={brushRadius} crop={editableCrop} lockedForeground={lockedForeground} lockedBackground={lockedBackground} region={editRegion} erase={tool==="erase"}/>}
        {props.issueRect && <div className="issue-marker" data-testid="issue-marker" aria-hidden="true"
          style={{
            left: props.issueRect[0] * viewport.zoom + viewport.panX - 5,
            top: props.issueRect[1] * viewport.zoom + viewport.panY - 5,
            width: (props.issueRect[2] - props.issueRect[0]) * viewport.zoom + 10,
            height: (props.issueRect[3] - props.issueRect[1]) * viewport.zoom + 10,
          }}/>}
        {focusRect && focusCss ? (
          <div
            className={snapshot?.prototype?.matched ? "region-badge dino" : "region-badge"}
            data-testid="region-badge"
            style={{ left: Math.max(8, focusCss.x), top: Math.max(8,
              canExtendCrop && editableCrop ? editableCrop[1] * viewport.zoom + viewport.panY - 32 : focusCss.y - 22) }}
          >
            {props.pendingRoi ? "待選類別" : canExtendCrop && mask ? "搜尋範圍" : badge}
            {` · ${Math.max(0, focusRect[2] - focusRect[0])}×${Math.max(0, focusRect[3] - focusRect[1])}`}
          </div>
        ) : null}
        {focusHint && !boxTip && <button type="button" className="box-tip focus-hint" onClick={() => setFocusHint("")}>{focusHint} ×</button>}
        {boxTip ? (
          <div className="box-tip" data-testid="box-too-small" role="alert">
            {boxTip}
          </div>
        ) : null}
        {hasRoi || mask ? (
          <div className="overlay-legend" data-testid="overlay-legend" data-compact={legendHidden}>
            <button type="button" data-testid="legend-toggle" aria-expanded={!legendHidden}
              onClick={() => setLegendHidden(!legendHidden)}>{legendHidden ? "圖例 ＋" : "收合圖例 −"}</button>
            <span>
              <i className="swatch mask" /> 粉紅＝切割結果（遮罩）
            </span>
            <span>
              <i className="swatch box" /> 黃框＝搜尋範圍，不是遮罩
            </span>
            {hasPaddedCrop || tool === "extend-edit-edge" ? (
              <span><i className="swatch crop" /> 藍色虛線＝可補選的工作範圍</span>
            ) : null}
            {maskVisible && disagreement ? (
              <span><i className="swatch disagreement" /> 淺黃＝候選不同的像素</span>
            ) : null}
            {maskVisible && cropEdgeRisk ? (
              <span><i className="swatch crop-edge-risk" /> 橘紅＝碰到工作範圍邊界</span>
            ) : null}
          </div>
        ) : null}
        {computing ? (
          <div className="compute-banner" data-testid="compute-banner">
            {props.statusText}
          </div>
        ) : null}
        {showMinimap ? (
          <button
            type="button"
            className="viewer-minimap"
            data-testid="viewer-minimap"
            title="點一下可平移"
            onClick={(event) => {
              if (!imageSize) return;
              const mini = minimapRef.current;
              if (!mini) return;
              const rect = mini.getBoundingClientRect();
              const scaleX = imageSize.width / rect.width;
              const scaleY = imageSize.height / rect.height;
              const imgX = (event.clientX - rect.left) * scaleX;
              const imgY = (event.clientY - rect.top) * scaleY;
              const size = useViewStore.getState().viewSize;
              const vp = useViewStore.getState().viewport;
              setViewport({
                ...vp,
                panX: size.width / 2 - imgX * vp.zoom,
                panY: size.height / 2 - imgY * vp.zoom,
              });
            }}
          >
            <canvas ref={minimapRef} />
          </button>
        ) : null}
      </div>
      <div id={navigationHintId} className="viewer-navigation-hint" data-testid="region-status">
          {!inspecting && (tool === "brush" || tool === "erase") && <BrushAids prefix="main"/>}
          {!inspecting && (tool === "brush" || tool === "erase")
            ? BRUSH_RADII.map((radius) => (
                <button
                  key={radius}
                  type="button"
                  className={brushRadius === radius ? "btn viewer-fit active" : "btn viewer-fit"}
                  data-testid={`brush-radius-${radius}`}
                  onClick={() => setBrushRadius(radius)}
                  title={radius === 0 ? "單一像素鉛筆" : `筆刷半徑 ${radius}px`}
                >
                  {radius === 0 ? "1px 鉛筆" : `${radius * 2 + 1}px`}
                </button>
              ))
            : null}

          <span data-testid="viewer-hover" className="viewer-hover">
            {hover ? `${hover.x}, ${hover.y}` : imageSize ? `${imageSize.width}×${imageSize.height}` : "–"}
          </span>
        <span className="mode-guidance">{inspecting ? (mode === "compare" ? "左側原圖，右側去背。拖曳分界比較，按 Esc 返回編輯。" : "拖曳平移，滾輪縮放。選工具或按 Esc 返回編輯。")
          : props.statusText ?? "拖曳框選物件。按住 Option / Alt 拖曳平移。"}</span>
      </div>
      {props.cutoutPreview ? (
        <CutoutPreview
          {...props.cutoutPreview}
          candidates={props.cutoutPreview.maskUrl !== undefined ? [] : snapshot?.candidates ?? []}
          revision={snapshot?.revision ?? 0}
          difference={difference}
          readOnly={props.readOnly || props.cutoutPreview.readOnly || props.cutoutPreview.maskUrl !== undefined}
          onStroke={snapshot?.controls.local_edit && selectedCandidate?.capabilities.can_local_edit ? props.onStroke : undefined}
          editRegion={editRegion}
          onUndoStep={props.onUndoStep}
          onRedoStep={props.onRedoStep}
          selectedCandidateId={snapshot?.selected_candidate_id ?? null}
          image={image}
          mask={props.cutoutPreview.maskUrl !== undefined ? overrideMask : (snapshot?.assets.locked_foreground && !lockedForeground) ||
            (snapshot?.assets.locked_background && !lockedBackground) ? null : mask}
          crop={workCrop?.length === 4 ? workCrop as Rect : null}
          lockedForeground={props.cutoutPreview.maskUrl !== undefined ? null : lockedForeground}
          lockedBackground={props.cutoutPreview.maskUrl !== undefined ? null : lockedBackground}
        />
      ) : null}
    </div>
  );
}

export const overlayFill = OVERLAY_FILL;

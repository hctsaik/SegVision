import { useEffect, useRef, useState } from "react";
import { EDIT_CROP_EDGES, editCropStrip, imageToCss, type EditCropEdge, type Rect, type Viewport, type ViewSize } from "./coordinates";

const LABELS: Record<EditCropEdge, string> = { left: "左", top: "上", right: "右", bottom: "下" };
const ARROWS: Record<EditCropEdge, string> = { left: "←", top: "↑", right: "→", bottom: "↓" };

type EdgePosition = { edge: EditCropEdge; coordinate: number };
type EdgeDrag = EdgePosition & { pointerId: number; startPosition: number };

export function EditCropHandles({ crop, imageSize, viewport, viewSize, onApply, onCancel, inline = false }: {
  inline?: boolean;
  crop: Rect;
  imageSize: { width: number; height: number };
  viewport: Viewport;
  viewSize: ViewSize;
  onApply: (edge: EditCropEdge, coordinate: number) => Promise<void>;
  onCancel: () => void;
}) {
  const drag = useRef<EdgeDrag | null>(null);
  const [draft, setDraft] = useState<EdgePosition | null>(null);
  const submitting = useRef(false);
  const [applying, setApplying] = useState(false);
  const centerX = (crop[0] + crop[2]) / 2;
  const centerY = (crop[1] + crop[3]) / 2;
  const bounds = [0, 0, imageSize.width, imageSize.height];
  const preview = draft && draft.coordinate !== crop[EDIT_CROP_EDGES.indexOf(draft.edge)]
    ? editCropStrip(crop, draft.edge, draft.coordinate)
    : null;

  useEffect(() => {
    // Pointer capture does not move keyboard focus. Escape must work even if the
    // toolbar or canvas still has focus when a drag is in progress.
    const cancel = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.isComposing || submitting.current || document.querySelector('dialog[open], [role="dialog"][aria-modal="true"]')) return;
      if (inline && !drag.current && !draft) return;
      event.preventDefault();
      event.stopPropagation();
      drag.current = null;
      setDraft(null);
      onCancel();
    };
    window.addEventListener("keydown", cancel, true);
    return () => window.removeEventListener("keydown", cancel, true);
  }, [onCancel, inline, draft]);

  async function apply(edge: EditCropEdge, coordinate: number, original: number) {
    if (submitting.current || coordinate === original) return;
    submitting.current = true;
    setApplying(true);
    try {
      await onApply(edge, coordinate);
    } finally {
      submitting.current = false;
      setApplying(false);
      setDraft(null);
    }
  }

  return (
    <>
      {(!inline || draft) && <div className="two-point-box-note" role="status">
        {draft ? `向${LABELS[draft.edge]}增加 ${Math.abs(draft.coordinate - crop[EDIT_CROP_EDGES.indexOf(draft.edge)])} px，邊界 ${draft.coordinate}。` : "向外拖曳藍框任一邊。"}
        放開保留遮罩，改用畫筆補新增範圍，SAM 加點將停用。Esc 取消。
      </div>}
      {preview ? (
        <div className="edit-crop-preview" data-edge={draft?.edge} aria-hidden="true" style={{
          left: imageToCss(preview[0], preview[1], viewport).x,
          top: imageToCss(preview[0], preview[1], viewport).y,
          width: (preview[2] - preview[0]) * viewport.zoom,
          height: (preview[3] - preview[1]) * viewport.zoom,
        }} />
      ) : null}
      {EDIT_CROP_EDGES.map((edge, index) => {
        const original = crop[index];
        const limit = bounds[index];
        if (original === limit) return null;
        const current = draft?.edge === edge ? draft.coordinate : original;
        const horizontal = edge === "left" || edge === "right";
        const position = horizontal ? imageToCss(current, centerY, viewport) : imageToCss(centerX, current, viewport);
        if (inline && !draft && (position.x < 0 || position.x > viewSize.width ||
            position.y < 0 || position.y > viewSize.height)) return null;
        const min = Math.min(original, limit);
        const max = Math.max(original, limit);
        const clamp = (value: number) => Math.max(min, Math.min(max, value));
        const coordinateAt = (event: React.PointerEvent<HTMLDivElement>, active: EdgeDrag) => {
          const delta = (horizontal ? event.clientX : event.clientY) - active.startPosition;
          return clamp(active.coordinate + Math.round(delta / viewport.zoom));
        };
        return (
          <div
            key={edge}
            role="slider"
            tabIndex={0}
            className="edit-crop-handle"
            data-inline={inline && !draft}
            data-testid={`extend-edit-edge-${edge}`}
            aria-label={`向${LABELS[edge]}延伸工作區`}
            aria-orientation={horizontal ? "horizontal" : "vertical"}
            aria-valuemin={min}
            aria-valuemax={max}
            aria-valuenow={current}
            aria-valuetext={`延伸 ${Math.abs(current - original)} 像素`}
            aria-disabled={applying}
            title={`向${LABELS[edge]}拖曳藍框保留遮罩，延伸後只能手修。可用方向鍵調整，再按 Enter。`}
            style={{
              left: Math.max(24, Math.min(viewSize.width - 24, position.x)),
              top: Math.max(12, Math.min(viewSize.height - 12, position.y)),
            }}
            onPointerDown={(event) => {
              if (event.button !== 0 || submitting.current || drag.current) return;
              event.preventDefault();
              setDraft({ edge, coordinate: current });
              drag.current = { edge, coordinate: current, pointerId: event.pointerId,
                startPosition: horizontal ? event.clientX : event.clientY };
              event.currentTarget.setPointerCapture(event.pointerId);
            }}
            onPointerMove={(event) => {
              const active = drag.current;
              if (active?.pointerId !== event.pointerId || active.edge !== edge) return;
              setDraft({ edge, coordinate: coordinateAt(event, active) });
            }}
            onPointerUp={(event) => {
              const active = drag.current;
              if (active?.pointerId !== event.pointerId || active.edge !== edge) return;
              drag.current = null;
              const coordinate = coordinateAt(event, active);
              setDraft(coordinate === original ? null : { edge, coordinate });
              void apply(edge, coordinate, original);
            }}
            onPointerCancel={(event) => {
              if (drag.current?.pointerId !== event.pointerId) return;
              drag.current = null;
              setDraft(null);
            }}
            onLostPointerCapture={() => {
              if (drag.current?.edge !== edge) return;
              drag.current = null;
              setDraft(null);
            }}
            onKeyDown={(event) => {
              const previous = horizontal ? "ArrowLeft" : "ArrowUp";
              const next = horizontal ? "ArrowRight" : "ArrowDown";
              if (![previous, next, "Enter", "Escape"].includes(event.key)) return;
              event.preventDefault();
              event.stopPropagation();
              if (submitting.current || drag.current) return;
              if (event.key === "Escape") onCancel();
              else if (event.key === "Enter") void apply(edge, current, original);
              else setDraft({ edge, coordinate: clamp(current + (event.key === next ? 1 : -1) * (event.shiftKey ? 10 : 1)) });
            }}
          >
            {draft?.edge === edge && applying ? "套用中" : current !== original ? `＋${Math.abs(current - original)} px` : ARROWS[edge]}
          </div>
        );
      })}
    </>
  );
}

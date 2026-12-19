import { useEffect, useRef, useState, type ReactNode } from "react";
import { useViewStore } from "./store";

type Position = { x: number; y: number };
export function FloatingTools({ children }: { children: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null);
  const drag = useRef<{
    id: number;
    dx: number;
    dy: number;
    prev: Position;
  } | null>(null);
  const moved = useRef(false);
  const size = useViewStore((s) => s.viewSize);
  const [position, move] = useState({ x: 8, y: 8 });
  const [compact, setCompact] = useState(false);
  const [menu, setMenu] = useState(false);
  const dock = (right: boolean) => {
    move({ x: right ? size.width : 8, y: 8 });
    setMenu(false);
  };
  const stop = () => {
    if (drag.current) move(drag.current.prev);
    drag.current = null;
  };
  useEffect(() => {
    window.addEventListener("blur", stop);
    return () => window.removeEventListener("blur", stop);
  }, []);
  const left = Math.max(0, Math.min(size.width - 80, position.x));
  const top = Math.max(0, Math.min(size.height - 44, position.y));
  return (
    <div
      ref={ref}
      className="viewer-tools floating-tools"
      data-near-right={left > size.width - 240}
      role="group"
      aria-label="標註工具"
      style={{ left, top, maxHeight: Math.max(32, size.height - top - 4) }}
    >
      <div className="dock-controls">
        <button
          className="dock-handle"
          type="button"
          data-testid="tool-drag"
          title="拖曳工具列 · ← 靠左 → 靠右 · Home 重置"
          aria-label="移動工具列"
          aria-expanded={menu}
          aria-keyshortcuts="ArrowLeft ArrowRight Home"
          onKeyDown={(e) => {
            if (e.key === "Escape" && (drag.current || menu)) {
              stop();
              setMenu(false);
              e.preventDefault();
            }
            if (["ArrowLeft", "ArrowRight", "Home"].includes(e.key)) {
              dock(e.key === "ArrowRight");
              if (e.key === "Home") setCompact(false);
              e.preventDefault();
            }
          }}
          onPointerDown={(e) => {
            if (e.button !== 0 || drag.current) return;
            moved.current = false;
            const rect = ref.current!.getBoundingClientRect();
            drag.current = {
              id: e.pointerId,
              dx: e.clientX - rect.left,
              dy: e.clientY - rect.top,
              prev: position,
            };
            e.currentTarget.setPointerCapture(e.pointerId);
          }}
          onPointerMove={(e) => {
            const anchor = drag.current;
            const parent = ref.current?.parentElement;
            if (!anchor || !parent || e.pointerId !== anchor.id) return;
            const rect = parent.getBoundingClientRect();
            const x = e.clientX - rect.left - anchor.dx,
              y = e.clientY - rect.top - anchor.dy;
            if (!moved.current && Math.hypot(x - left, y - top) < 3) return;
            moved.current = true;
            setMenu(false);
            move({ x, y });
          }}
          onPointerUp={(e) => {
            if (drag.current?.id === e.pointerId) drag.current = null;
          }}
          onPointerCancel={stop}
          onLostPointerCapture={stop}
          onClick={(e) => {
            if (e.detail === 0 || !moved.current) setMenu(!menu);
          }}
        >
          ⠿
        </button>
        <button
          type="button"
          data-testid="tool-collapse"
          aria-label={compact ? "展開標註工具" : "收合標註工具"}
          aria-expanded={!compact}
          onClick={() => {
            setMenu(false);
            setCompact(!compact);
          }}
        >
          {compact ? "+" : "−"}
        </button>
      </div>
      {menu && (
        <div className="dock-options">
          <button type="button" onClick={() => dock(false)}>
            靠左
          </button>
          <button type="button" onClick={() => dock(true)}>
            靠右
          </button>
          <button
            type="button"
            onClick={() => {
              dock(false);
              setCompact(false);
            }}
          >
            重置
          </button>
        </div>
      )}
      {!compact && children}
    </div>
  );
}

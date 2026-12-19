import { useViewStore, BRUSH_RADII, type Tool } from "./store";

export type WorkPanel = "candidates" | "edit" | "check";

export function panelForTool(tool: Tool): WorkPanel | null {
  if (tool === "pan") return null;
  return tool === "roi" ? "candidates" : "edit";
}

export function InspectorOptions(props: {
  pinned: boolean;
  all: boolean;
  togglePinned: () => void;
  toggleAll: () => void;
}) {
  return (
    <div className="panel-options">
      <button
        className="btn"
        type="button"
        data-testid="panel-pin"
        aria-pressed={props.pinned}
        title="保持目前面板，切換工具時不自動跳轉"
        onClick={props.togglePinned}
      >
        {props.pinned ? "取消釘選" : "釘選面板"}
      </button>
      <button
        className="btn"
        type="button"
        data-testid="panel-all"
        aria-pressed={props.all}
        onClick={props.toggleAll}
      >
        {props.all ? "跟隨工具" : "展開全部"}
      </button>
    </div>
  );
}

export function BrushSettings() {
  const tool = useViewStore((s) => s.tool);
  const brushRadius = useViewStore((s) => s.brushRadius);
  if (tool !== "brush" && tool !== "erase") return null;
  return (
    <div className="panel-brush">
      <div className="section-label">
        {tool === "brush" ? "畫筆" : "擦除"} · 直徑 {2 * brushRadius + 1} px
      </div>
      <div role="group" className="panel-options" aria-label="筆尖直徑">
        {BRUSH_RADII.map((radius) => (
          <button
            type="button"
            key={radius}
            className="btn"
            aria-pressed={brushRadius === radius}
            onClick={() => useViewStore.getState().setBrushRadius(radius)}
          >
            {2 * radius + 1} px
          </button>
        ))}
      </div>
    </div>
  );
}

import { useEffect, useRef, useState } from "react";
import { actionNames, extensionPlan, findActions, isEdge, type Action } from "./editActions";
import type { ViewSize } from "./coordinates";

export function EditActions({
  crop,
  size,
  onCommand,
  reasonFor,
  onRun,
  onClose,
}: {
  crop?: number[] | null;
  size: ViewSize | null;
  onCommand?:()=>void;
  reasonFor: (id: Action) => string | undefined;
  onRun: (id: Action, coordinate?: number) => void;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [search, setSearch] = useState("");
  const [selected, setSelected] = useState<Action | null>(null);
  const [raw, setRaw] = useState("");
  const [composing, setComposing] = useState(false);
  const actions = findActions(search);
  const plan = selected && isEdge(selected) ? extensionPlan(selected, raw, crop, size) : null;
  const reason = selected && (reasonFor(selected) || plan?.reason);
  useEffect(() => {
    const target = document.activeElement;
    const node = dialog.current!;
    if (node.showModal) node.showModal();
    else node.open = true;
    node.querySelector("input")?.focus();
    return () => {
      node.close?.();
      if (target instanceof HTMLElement) target.focus({ preventScroll: true });
    };
  }, []);
  return (
    <dialog
      ref={dialog}
      className="actions-dialog"
      aria-label="本機動作"
      data-testid="actions-dialog"
      onCancel={(e) => {
        e.preventDefault();
        if (!composing) onClose();
      }}
      onKeyDown={(e) => {
        e.stopPropagation();
        if (e.nativeEvent.isComposing || composing) return;
        if (e.key === "Escape") {
          e.preventDefault();
          onClose();
        }
        if (e.key === "Enter" && e.target instanceof HTMLInputElement) {
          e.preventDefault();
          if (!selected && actions.length === 1) setSelected(actions[0]);
        }
      }}
    >
      <div className="candidate-heading">
        <strong>本機動作</strong>
        {onCommand && <button className="btn" type="button" onClick={onCommand}>指令預覽</button>}
        <button className="btn" onClick={onClose}>
          取消
        </button>
      </div>
      <input
        className="item-search"
        aria-label="搜尋本機動作"
        placeholder="搜尋工具，例如「延伸」"
        onCompositionStart={() => setComposing(true)}
        onCompositionEnd={() => setComposing(false)}
        value={search}
        onChange={(e) => {
          setSearch(e.currentTarget.value);
          setSelected(null);
          setRaw("");
        }}
      />
      <div className="action-grid">
        {actions.map((id) => (
          <button
            type="button"
            key={id}
            disabled={composing}
            className={id === selected ? "btn active" : "btn"}
            aria-pressed={id === selected}
            onClick={() => setSelected(id)}
          >
            {actionNames[id]}
          </button>
        ))}
      </div>
      {!actions.length && <p>找不到動作。請搜尋「延伸」或「鎖定」，也可回到畫布框選、補選或排除。</p>}
      {plan && (
        <label>
          延伸像素{" "}
          <input
            aria-label="延伸像素"
            inputMode="numeric"
            value={raw}
            onChange={(e) => setRaw(e.target.value)}
          />
        </label>
      )}
      {reason ? (
        <p role="status">{reason}</p>
      ) : plan?.rect && selected ? (
        <p>
          {actionNames[selected]} {plan.delta} px · 新邊界 [{plan.rect.join(", ")}
          ]。保留遮罩，延伸後只能手修，不能使用 SAM 補選或排除。
        </p>
      ) : null}
      {selected && (
        <button
          className="btn accept"
          disabled={!!reason || composing}
          onClick={() => {
            if (!reason && !composing) onRun(selected, plan?.coordinate);
          }}
        >
          確認{actionNames[selected]}
        </button>
      )}
    </dialog>
  );
}

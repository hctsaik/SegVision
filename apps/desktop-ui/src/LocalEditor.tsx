import { useEffect, useRef, useState } from "react";
import type { HostClient, Snapshot, WorkspaceBody } from "./host";
import { LassoOverlay, useToken } from "./LassoOverlay";
import { parseCommand, templates, type Command } from "./localCommand";
import {
  EDIT_CROP_EDGES,
  type EditCropEdge,
  type Rect,
  type ViewSize,
} from "./coordinates";
import { extensionPlan } from "./editActions";
import "./workbench.css";
export { polygonPoint } from "./LassoOverlay";

type Change = { bbox: Rect; pixels: number; index: number };
type Preview = {
  preview_id: string;
  add_token?: string;
  remove_token?: string;
  added: number;
  removed: number;
  old_crop: Rect;
  new_crop: Rect;
  can_refine: boolean;
  changes: Change[];
};
type Suggestion = { suggestion_id: string; token: string };
type Job = {
  job_id: string;
  status: string;
  suggestions?: Suggestion[];
  message?: string;
};
type Props = {
  client: HostClient;
  snapshot: Snapshot;
  imageUrl: string | null;
  maskUrl: string | null;
  foreground?: string | null;
  background?: string | null;
  size: ViewSize;
  clip: Rect | null;
  commandMode: boolean;
  onClose: () => void;
  onApply: (previewId: string) => Promise<boolean>;
  onRun: (action: EditCropEdge | "inspect", coordinate?: number) => void;
};
function SuggestionButton({
  client,
  item,
  index,
  selected,
  onClick,
}: {
  client: HostClient;
  item: Suggestion;
  index: number;
  selected: boolean;
  onClick: () => void;
}) {
  const url = useToken(client, item.token);
  return (
    <button className="btn" aria-pressed={selected} onClick={onClick}>
      {url && <img src={url} width={60} alt="" />}建議 {index + 1}
    </button>
  );
}

export function LocalEditor({
  client,
  snapshot,
  imageUrl,
  maskUrl,
  foreground,
  background,
  size,
  clip,
  commandMode,
  onClose,
  onApply,
  onRun,
}: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const suggestionJob = useRef<WorkspaceBody | null>(null);
  const seq = useRef(0),
    reserved = useRef<WorkspaceBody | null>(null);
  const [points, setPoints] = useState<[number, number][]>([]);
  const [raw, setRaw] = useState("");
  const [scope, setScope] = useState(commandMode ? "crop" : "lasso");
  const [form, setForm] = useState<Command["action"]>("bottom"),
    [amount, setAmount] = useState("20");
  const [composing, setComposing] = useState(false);
  const [error, setError] = useState(""),
    [busy, setBusy] = useState(false),
    [ready, setReady] = useState(false);
  const [choices, setChoices] = useState<Change[]>([]),
    [preview, setPreview] = useState<Preview | null>(null);
  const [suggestions, setSuggestions] = useState<Suggestion[]>([]),
    [selected, setSelected] = useState("");
  const [applying, setApplying] = useState(false);
  const command = composing ? null : parseCommand(raw);
  const crop = snapshot.crop_rect_full as Rect;
  const edge = command && EDIT_CROP_EDGES.find((e) => e === command.action);
  const extension =
    edge && command
      ? extensionPlan(edge, String(command.amount), crop, size)
      : null;
  const actualScope = command?.action === "keep_largest" ? "full" : scope;
  const send = <T,>(payload: WorkspaceBody) =>
    client.localEdits!<T>(
      snapshot.protocol_session_id,
      snapshot.revision,
      payload,
    );
  const cancel = (data: WorkspaceBody | null) => {
    if (data) void send(data).catch(() => {});
  };
  function reset(clearSAM = true) {
    ++seq.current;
    cancel(reserved.current);
    reserved.current = null;
    setPreview(null);
    setChoices([]);
    setBusy(false);
    setError("");
    setReady(false);
    if (clearSAM) {
      cancel(suggestionJob.current);
      suggestionJob.current = null;
      setSelected("");
      setSuggestions([]);
    }
  }
  useEffect(() => {
    const d = dialog.current!;
    const prior = document.activeElement;
    if (d.showModal) d.showModal();
    else d.open = true;
    return () => {
      ++seq.current;
      cancel(reserved.current);
      reserved.current = null;
      cancel(suggestionJob.current);
      suggestionJob.current = null;
      d.close?.();
      if (prior instanceof HTMLElement) prior.focus({ preventScroll: true });
    };
  }, []);
  async function propose() {
    reset();
    const id = seq.current;
    setBusy(true);
    try {
      let job = await send<Job>({
        op: "propose",
        candidate_id: snapshot.selected_candidate_id,
        points,
      });
      const stop = { op: "cancel", job_id: job.job_id };
      if (id !== seq.current) {
        cancel(stop);
        return;
      }
      reserved.current = stop;
      while (job.status === "running") {
        await new Promise((resolve) => setTimeout(resolve, 200));
        if (id !== seq.current) return;
        job = await send<Job>({ op: "poll", job_id: job.job_id });
      }
      if (id !== seq.current) return;
      reserved.current = null;
      if (job.status !== "ready" || !job.suggestions?.length)
        throw Error(job.message || "沒有可用建議，可直接手修。");
      suggestionJob.current = stop;
      setSuggestions(job.suggestions);
      setSelected(job.suggestions[0].suggestion_id);
    } catch (e) {
      if (seq.current === id) setError(String(e));
    } finally {
      if (seq.current === id) setBusy(false);
    }
  }
  async function plan(action: string, keep?: number) {
    reset(false);
    const id = seq.current;
    setBusy(true);
    try {
      const response = await send<Preview | { choices: Change[] }>({
        op: "preview",
        candidate_id: snapshot.selected_candidate_id,
        action,
        scope: actualScope,
        points: actualScope === "lasso" ? points : undefined,
        clip_rect: clip ?? undefined,
        amount: command?.amount,
        keep_index: keep,
        suggestion_id: selected || undefined,
      });
      if ("choices" in response) {
        if (seq.current === id) setChoices(response.choices);
        return;
      }
      const stop = { op: "cancel", preview_id: response.preview_id };
      if (seq.current !== id) {
        cancel(stop);
        return;
      }
      reserved.current = stop;
      setPreview(response);
    } catch (e) {
      if (id === seq.current) setError(String(e));
    } finally {
      if (seq.current === id) setBusy(false);
    }
  }
  const readonly =
    !snapshot.controls.local_edit || !snapshot.selected_candidate_id;
  const needsPoints = actualScope === "lasso" && points.length < 3;
  function changeText(s: string) {
    reset();
    setRaw(s);
  }
  const commit = async () => {
    if (!preview || applying || !ready) return;
    setApplying(true);
    reserved.current = null;
    try {
      if (await onApply(preview.preview_id)) onClose();
      else {
        reset();
        setError("版本或權限有變動，請重新預覽。");
      }
    } catch (e) {
      setError(String(e));
    } finally {
      setApplying(false);
    }
  };
  function cancelLayer() {
    if (applying) return;
    if (busy || preview || choices.length) {
      reset(false);
      return;
    }
    onClose();
  }
  const runPreview = () => {
    if (
      command &&
      !edge &&
      command.action !== "inspect" &&
      !busy &&
      !needsPoints &&
      !readonly &&
      !composing
    )
      void plan(command.action);
  };
  return (
    <dialog
      ref={dialog}
      className="p12-modal local-editor"
      aria-label={commandMode ? "指令預覽" : "套索修補"}
      onKeyDown={(e) => {
        e.stopPropagation();
        if (e.nativeEvent.isComposing || composing) return;
        if (e.key === "Escape") {
          e.preventDefault();
          if (!e.repeat) cancelLayer();
        }
      }}
      onCancel={(e) => {
        e.preventDefault();
        if (!composing) cancelLayer();
      }}
    >
      <header>
        <strong>{commandMode ? "指令預覽" : "套索修補"}</strong>
        <button className="btn" disabled={applying} onClick={onClose}>
          關閉
        </button>
      </header>
      <div className="local-layout">
        <LassoOverlay
          foreground={foreground}
          background={background}
          initialFull={actualScope === "full"}
          client={client}
          size={size}
          crop={crop}
          clip={clip}
          imageUrl={imageUrl}
          maskUrl={maskUrl}
          points={points}
          draw={!applying && !busy && actualScope === "lasso"}
          onReady={setReady}
          onError={setError}
          add={preview?.add_token}
          remove={preview?.remove_token}
          onDraw={(p) => {
            reset();
            setPoints(p);
          }}
        />
        <aside>
          <fieldset disabled={applying}>
            {commandMode ? (
              <>
                <label>
                  本機指令
                  <input
                    aria-label="輸入指令"
                    placeholder="向下延伸 20px"
                    value={raw}
                    onCompositionStart={() => {
                      setComposing(true);
                      reset();
                    }}
                    onCompositionEnd={() => setComposing(false)}
                    onKeyDown={(e) => {
                      if (
                        e.key === "Enter" &&
                        !e.repeat &&
                        !e.nativeEvent.isComposing &&
                        !composing
                      ) {
                        e.preventDefault();
                        runPreview();
                      }
                    }}
                    onChange={(e) => changeText(e.target.value)}
                  />
                </label>
                <details>
                  <summary>從工具與參數填入</summary>
                  <select
                    aria-label="指令工具"
                    value={form}
                    onChange={(e) => {
                      setForm(e.target.value as Command["action"]);
                      changeText("");
                    }}
                  >
                    {Object.entries(templates).map(([k, v]) => (
                      <option key={k} value={k}>
                        {v}
                      </option>
                    ))}
                  </select>
                  {templates[form].includes("Npx") && (
                    <input
                      aria-label="數值"
                      inputMode="numeric"
                      value={amount}
                      onChange={(e) => {
                        setAmount(e.target.value);
                        changeText("");
                      }}
                    />
                  )}
                  <button
                    className="btn"
                    onClick={() =>
                      changeText(templates[form].replace("Npx", amount + "px"))
                    }
                  >
                    填入指令
                  </button>
                </details>
                {!command && !composing && (
                  <small>
                    輸入一項完整指令，例如「移除小於 30px
                    的碎片」。不支援辨識衣物或人物。
                  </small>
                )}
                {command && (
                  <strong>
                    {templates[command.action].replace(
                      "Npx",
                      command.amount + "px",
                    )}
                  </strong>
                )}
                {command?.action === "inspect" ? (
                  <button
                    className="btn primary"
                    onClick={() => onRun("inspect")}
                  >
                    只檢查，不修改
                  </button>
                ) : edge && extension ? (
                  <>
                    {extension.reason || !snapshot.controls.extend_edit_edge ? (
                      <p>{extension.reason || "目前無法延伸工作框。"}</p>
                    ) : (
                      <>
                        <p>
                          實際增加 {extension.delta} px，邊界 [
                          {extension.rect?.join(", ")}
                          ]。保留遮罩，延伸後只能手修。
                        </p>
                        <button
                          className="btn primary"
                          onClick={() => onRun(edge, extension.coordinate)}
                        >
                          確認延伸
                        </button>
                      </>
                    )}
                  </>
                ) : (
                  command && (
                    <>
                      <label>
                        作用範圍
                        <select
                          disabled={command.action === "keep_largest"}
                          value={actualScope}
                          onChange={(e) => {
                            reset();
                            setScope(e.target.value);
                          }}
                        >
                          <option value="crop">工作框</option>
                          <option value="full">全圖</option>
                          <option value="lasso">套索</option>
                        </select>
                      </label>
                      <button
                        className="btn primary"
                        disabled={busy || needsPoints || readonly}
                        onClick={runPreview}
                      >
                        預覽差異
                      </button>
                    </>
                  )
                )}
              </>
            ) : (
              <>
                <p>在原圖拖曳圈出要修的部分。放開後選擇補回或移除。</p>
                <button
                  className="btn"
                  disabled={!points.length}
                  onClick={() => {
                    reset();
                    setPoints([]);
                  }}
                >
                  清除套索
                </button>
                <button
                  className="btn"
                  disabled={needsPoints || busy || readonly}
                  onClick={propose}
                >
                  局部重新分割 · SAM
                </button>
                {suggestions.map((s, i) => (
                  <SuggestionButton
                    client={client}
                    key={s.suggestion_id}
                    item={s}
                    index={i}
                    selected={selected === s.suggestion_id}
                    onClick={() => {
                      reset(false);
                      setSelected(s.suggestion_id);
                    }}
                  />
                ))}
                {suggestions.length > 0 && (
                  <button className="btn" onClick={() => reset()}>
                    改用手修
                  </button>
                )}
                {(["add", "remove", "smooth"] as const).map((id, i) => (
                  <button
                    key={id}
                    className="btn"
                    disabled={
                      readonly ||
                      busy ||
                      needsPoints ||
                      (!!selected && id === "smooth")
                    }
                    onClick={() => plan(id)}
                  >
                    {["補回這一區", "移除這一區", "局部平滑"][i]}
                  </button>
                ))}
              </>
            )}
            {busy && (
              <button className="btn" onClick={() => reset()}>
                取消計算
              </button>
            )}
            {choices.map((c, i) => (
              <button
                className="btn"
                key={i}
                onClick={() => plan("keep_largest", c.index)}
              >
                保留區塊 {i + 1} · {c.pixels} px [{c.bbox.join(", ")}]
              </button>
            ))}
            {preview && (
              <section className="plan-review">
                <strong>
                  補回 {preview.added} px · 移除 {preview.removed} px
                </strong>
                <p>
                  {["左", "上", "右", "下"]
                    .map(
                      (k, i) =>
                        k +
                        " +" +
                        Math.abs(preview.new_crop[i] - preview.old_crop[i]),
                    )
                    .join("　")}
                </p>
                <p>{preview.can_refine ? "保留 SAM 精修" : "套用後僅能手修"}</p>
                <details>
                  <summary>查看變更位置</summary>
                  {preview.changes.map((c, i) => (
                    <small key={i}>
                      {c.pixels} px · [{c.bbox.join(", ")}]
                    </small>
                  ))}
                </details>
                <button
                  className="btn accept"
                  disabled={!ready || busy || !!error}
                  onClick={commit}
                >
                  確認套用
                </button>
                <button className="btn" onClick={() => reset(false)}>
                  取消預覽
                </button>
              </section>
            )}
            {readonly && <small>目前無可編輯的遮罩。</small>}
            {error && <p role="alert">{error}</p>}
          </fieldset>
        </aside>
      </div>
    </dialog>
  );
}

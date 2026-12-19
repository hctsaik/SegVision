import { useEffect, useRef, useState } from "react";
import type { HostClient, Snapshot, WorkspaceBody } from "./host";

type Operation = "scan" | "propose" | "export";
type Task = {
  plan_id?: string;
  job_id: string;
  state: string;
  items: {
    item_id: string;
    display_name: string;
    status: string;
    reason: string;
    attempt?: number;
  }[];
  offset: number;
  counts: Record<string, number>;
  total: number;
  receipt?: {
    folder: string;
    exported: number;
    excluded: number;
    manifest: string;
  };
  recipe_hash?: string;
};
type Props = {
  client: HostClient;
  datasetId: string;
  selection: Record<string, unknown>;
  count: number;
  currentItemId: string | null;
  snapshot: Snapshot | null;
  onBusy: (active: boolean) => void;
  onTemporary?: (available: boolean) => void;
  onRefresh: () => void;
  onError: (s: string) => void;
  source: string;
};
const names: Record<string, string> = {
  pending: "可執行",
  running: "進行中",
  succeeded: "成功",
  skipped: "跳過",
  conflict: "衝突",
  failed: "失敗",
  cancelled: "已取消",
  completed: "已結束",
  cancelling: "取消中",
  paused: "已暫停",
  planned: "預檢",
};
const labels = {
  scan: "品質檢查",
  propose: "預先計算候選",
  export: "匯出已接受遮罩",
};
const sources: Record<string, string> = {
  accepted: "已接受",
  draft: "草稿",
  review: "待複核",
  suggestion: "暫存建議",
};
export function BatchPanel({
  client,
  datasetId,
  selection,
  count,
  currentItemId,
  snapshot,
  onBusy,
  onTemporary,
  onRefresh,
  onError,
  source,
}: Props) {
  const [operation, setOperation] = useState<Operation>("scan");
  const [carry, setCarry] = useState(false),
    [fixed, setFixed] = useState(false);
  const [recipe, setRecipe] = useState<unknown>(null);
  const [dest, setDest] = useState<{
    grant_id: string;
    display_name: string;
  }>();
  const [task, setTask] = useState<Task>(),
    [waiting, setWaiting] = useState(false);
  const [frozen, setFrozen] = useState("");
  const [pollError, setPollError] = useState("");
  const [recipeName, setRecipeName] = useState("");
  const serial = useRef(0);
  const roi = snapshot?.user_roi_full;
  const planned = task?.state === "planned";
  const active =
    !!task && ["running", "paused", "cancelling"].includes(task.state);
  const visible = !!task;
  const canPlan =
    count > 0 &&
    (operation !== "propose" ||
      (carry && roi?.length === 4 && (!fixed || !!recipe))) &&
    (operation !== "export" || !!dest);
  useEffect(() => {
    onBusy(active || waiting);
  }, [active, waiting, onBusy]);
  useEffect(
    () => () => {
      serial.current++;
    },
    [],
  );
  const refresh = useRef(onRefresh);
  refresh.current = onRefresh;
  function receive(next: Task) {
    setTask(next);
    if (operation === "propose" && next.counts.succeeded > 0)
      onTemporary?.(true);
    if (
      ["completed", "cancelled", "paused"].includes(next.state) &&
      task?.state !== next.state
    )
      refresh.current();
  }
  async function send(op: string, offset = 0, auto = false) {
    const id = ++serial.current;
    if (!auto) {
      setWaiting(true);
      onError("");
      setPollError("");
    }
    const payload: WorkspaceBody = { op, offset };
    if (op === "plan" && !planned) {
      Object.assign(payload, selection, {
        operation,
        source: operation === "export" ? "accepted" : source,
      });
      if (operation === "propose")
        Object.assign(payload, {
          source_item_id: currentItemId,
          roi,
          recipe: fixed ? recipe : undefined,
        });
      setFrozen(
        [
          labels[operation],
          operation === "propose"
            ? "黃框 " +
              roi?.join(", ") +
              " · " +
              (fixed ? recipeName : "無配方")
            : operation === "export"
              ? dest?.display_name
              : sources[source],
        ].join(" · "),
      );
    } else if (op === "start" || op === "plan") payload.plan_id = task?.plan_id;
    else payload.job_id = task?.job_id;
    if (operation === "export" && ["plan", "start", "retry"].includes(op))
      payload.destination_grant_id = dest?.grant_id;
    try {
      const result = await client.workspace!<Task>(datasetId, payload);
      if (id === serial.current) receive(result);
    } catch (err) {
      if (id === serial.current) {
        if (auto) setPollError(String(err));
        else onError(String(err));
      }
    } finally {
      if (id === serial.current) setWaiting(false);
    }
  }
  useEffect(() => {
    if (!active || waiting || pollError || task?.state === "paused") return;
    const t = window.setTimeout(
      () => void send("progress", task?.offset, true),
      500,
    );
    return () => window.clearTimeout(t);
  }, [task, waiting, pollError, active]);
  return (
    <aside className="batch-panel" aria-label="批次作業">
      <strong>批次作業</strong>
      {!visible ? (
        <>
          <p>已選 {count} 張</p>
          <label>
            操作
            <select
              aria-label="批次操作"
              disabled={waiting}
              value={operation}
              onChange={(e) => {
                setOperation(e.target.value as Operation);
                onError("");
              }}
            >
              {Object.entries(labels).map(([k, v]) => (
                <option key={k} value={k}>
                  {v}
                </option>
              ))}
            </select>
          </label>
          {operation === "scan" && (
            <small>
              只讀取「{sources[source]}」和可用的本機配對，不執行推論。
            </small>
          )}
          {operation === "propose" && (
            <>
              <label>
                <input
                  type="checkbox"
                  checked={carry}
                  onChange={(e) => setCarry(e.target.checked)}
                />
                沿用目前黃框
              </label>
              <small>
                {roi?.length
                  ? "原圖座標 " + roi.join(", ")
                  : "請回標註畫面先框選一張來源圖。"}
              </small>
              <label>
                <input
                  type="checkbox"
                  checked={fixed}
                  onChange={(e) => setFixed(e.target.checked)}
                />
                使用類別固定配方
              </label>
              {fixed && (
                <input
                  type="file"
                  accept="application/json,.json"
                  onChange={async (e) => {
                    const file = e.target.files?.[0];
                    setRecipe(null);
                    if (!file) return;
                    try {
                      if (file.size > 65536) throw Error();
                      const data = JSON.parse(await file.text());
                      if (
                        !data ||
                        typeof data !== "object" ||
                        Array.isArray(data)
                      )
                        throw Error();
                      setRecipe(data);
                      setRecipeName(file.name);
                      onError("");
                    } catch {
                      onError("請選擇 64 KiB 內的固定配方 JSON。");
                    }
                  }}
                />
              )}
              <small>
                略過尺寸、類別不符及已有成果的圖。暫存候選上限 128
                MiB，關閉前請逐張採用或丟棄。採用後為手修草稿。
              </small>
            </>
          )}
          {operation === "export" && (
            <>
              <button
                className="btn"
                disabled={!client.pickExportFolder || waiting}
                onClick={async () => {
                  try {
                    setDest(await client.pickExportFolder!());
                    onError("");
                  } catch (e) {
                    onError(String(e));
                  }
                }}
              >
                另選匯出資料夾
              </button>
              <small>
                {!client.pickExportFolder
                  ? "目前主機不支援獨立匯出授權。"
                  : dest?.display_name ||
                    "請選擇獨立空資料夾。僅匯出可訓練的 PNG 與 sidecar。"}
              </small>
            </>
          )}
          <button
            className="btn primary"
            disabled={!canPlan || waiting}
            onClick={() => send("plan")}
          >
            預檢批次
          </button>
        </>
      ) : (
        <>
          <p>{frozen}</p>
          <strong role="status">
            {names[task.state]} · {task.total} 張
          </strong>
          {task.state === "paused" &&
            task.items.some((item) => item.reason?.includes("暫存已滿")) && (
              <p role="alert">暫存已滿，請先採用或丟棄候選，再按繼續。</p>
            )}
          {task.recipe_hash && (
            <small>配方 {task.recipe_hash.slice(0, 12)}</small>
          )}
          <div className="batch-counts">
            {Object.entries(task.counts).map(([k, v]) => (
              <span key={k}>
                {names[k]} {v}
              </span>
            ))}
          </div>
          {planned && (
            <button
              className="btn primary"
              disabled={waiting || !task.counts.pending}
              onClick={() => send("start")}
            >
              確認開始
            </button>
          )}
          {active && (
            <>
              <button
                className="btn"
                disabled={waiting || task.state === "cancelling"}
                onClick={() =>
                  send(task.state === "paused" ? "resume" : "pause")
                }
              >
                {task.state === "paused" ? "繼續" : "暫停"}
              </button>
              <button
                className="btn"
                disabled={waiting || task.state === "cancelling"}
                onClick={() => send("cancel")}
              >
                取消批次
              </button>
            </>
          )}
          {pollError && (
            <p role="alert">
              {pollError}
              <button className="btn" onClick={() => send("progress")}>
                重新查詢
              </button>
            </p>
          )}
          {task.state === "completed" && task.counts.failed > 0 && (
            <button
              className="btn"
              disabled={waiting}
              onClick={() => send("retry")}
            >
              重試失敗項
            </button>
          )}
          {!active && (
            <button
              className="btn"
              disabled={waiting}
              onClick={() => {
                setTask(undefined);
                setDest(undefined);
                onError("");
              }}
            >
              {planned ? "取消預檢" : "新批次"}
            </button>
          )}
          {task.receipt && (
            <p role="status">
              已匯出 {task.receipt.exported} 對 · 排除 {task.receipt.excluded}{" "}
              張<br />
              {task.receipt.folder} / {task.receipt.manifest}
            </p>
          )}
          <div className="p12-row">
            {[-64, 64].map((d) => (
              <button
                key={d}
                className="btn"
                disabled={
                  waiting ||
                  task.offset + d < 0 ||
                  task.offset + d >= task.total
                }
                onClick={() =>
                  send(planned ? "plan" : "progress", task.offset + d)
                }
              >
                {d < 0 ? "上頁明細" : "下頁明細"}
              </button>
            ))}
          </div>
          {task.items.map((item) => (
            <div key={item.item_id} className="batch-detail">
              {item.display_name}
              <small>
                {names[item.status]}{" "}
                {item.attempt ? "第 " + item.attempt + " 次" : ""} {item.reason}
              </small>
            </div>
          ))}
        </>
      )}
    </aside>
  );
}

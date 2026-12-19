import { useEffect, useRef, useState } from "react";
import type { HostClient, MaskComparison, Snapshot } from "./host";
import { reviewIdentity, useViewStore } from "./store";
import type { Rect } from "./coordinates";

export type ExternalView = { key: string; mask: string; title: string; box: Rect | null; diff?: string };
export function MaskComparisonPanel({
  client,
  snapshot,
  open,
  fork,
  message,
  busy,
}: {
  client: HostClient;
  snapshot: Snapshot;
  open: (view: ExternalView) => void;
  fork: (id?: string) => Promise<void>;
  message: (error: unknown) => string;
  busy: boolean;
}) {
  const key = useViewStore(reviewIdentity);
  const [result, setResult] = useState<MaskComparison | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [confirm, setConfirm] = useState<"saved" | "prediction" | null>(null);
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  const canCompare = snapshot.controls.mask_comparison && !!client.sessionsCompareMasks;
  const canFork = snapshot.controls.revision_draft && !!client.sessionsRevisionDraft;
  const conflict = !!(
    snapshot.revision > 0 ||
    snapshot.draft?.resumable ||
    snapshot.draft?.dirty ||
    snapshot.selected_candidate_id
  );
  const metrics = result?.metrics;
  async function load() {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setError("");
    setLoading(true);
    setConfirm(null);
    setResult(null);
    const valid = () => !controller.signal.aborted && key === reviewIdentity(useViewStore.getState());
    try {
      const response = await client.sessionsCompareMasks!(
        snapshot.protocol_session_id,
        snapshot.revision,
        controller.signal,
      );
      if (!valid()) return;
      // IMAGE_OPEN can precede class selection. Bind that response to the
      // dataset entry rather than accepting any class for the same image.
      const state = useViewStore.getState();
      const item = state.items.find((entry) => entry.item_id === state.currentItemId);
      if (
        response.image_id !== (snapshot.image_id ?? item?.image_id) ||
        response.class_id !== (snapshot.class_id ?? item?.class_id)
      )
        throw new Error("配對影像或類別不一致。");
      setResult(response);
    } catch (e) {
      if (valid()) setError(message(e));
    } finally {
      if (valid()) setLoading(false);
    }
  }
  function locate(kind: "fp" | "fn") {
    if (!result || !metrics) return;
    open({
      key,
      mask: result.prediction.mask_token,
      title: kind === "fp" ? "多選 FP" : "漏選 FN",
      box: metrics[`${kind}_bbox`] as Rect | null,
      diff: metrics[`${kind}_token`],
    });
  }
  return (
    <div className="mask-comparison">
      {snapshot.persist?.kind && (
        <div className="muted-line">
          {snapshot.review_reason ? "複核原因　" + snapshot.review_reason : "已儲存記錄 · 唯讀"}
        </div>
      )}
      {canFork && (
        <button
          className="btn"
          data-testid="revision-draft"
          disabled={busy || conflict}
          onClick={() => setConfirm("saved")}
        >
          建立修訂草稿
        </button>
      )}
      {canCompare && (
        <>
          <div className="section-label">本機遮罩比較</div>
          <div className="muted-line">從圖片資料夾的 mask-pairs.json 讀取配對，僅供檢視。</div>
          {loading ? (
            <button
              className="btn"
              onClick={() => {
                request.current?.abort();
                setLoading(false);
              }}
            >
              取消載入
            </button>
          ) : (
            <button className="btn" data-testid="compare-masks" disabled={busy} onClick={() => void load()}>
              載入預測與參考
            </button>
          )}
          {error && <p role="alert">{error}</p>}
          {result && (
            <div data-testid="comparison-result">
              <p className="muted-line" title={result.source_sha256}>
                {result.image_id} · {result.class_id} · {result.source_sha256.slice(0, 10)}
              </p>
              {(["prediction", "reference"] as const).map((role) => {
                const source = result[role];
                if (!source) return null;
                const title = role === "prediction" ? "預測" : "參考";
                return (
                  <button
                    key={role}
                    className="btn"
                    title={source.sha256}
                    onClick={() => open({ key, mask: source.mask_token, box: null, title })}
                  >
                    {title} · {source.version} · {source.sha256.slice(0, 8)}
                  </button>
                );
              })}
              {metrics ? (
                <>
                  <div className="action-grid">
                    {(["fp", "fn"] as const).map((k) => (
                      <button
                        className="btn"
                        key={k}
                        disabled={!metrics[k] || !metrics[`${k}_bbox`]}
                        onClick={() => locate(k)}
                      >
                        {k === "fp" ? "多選 FP" : "漏選 FN"} {metrics[k]}
                      </button>
                    ))}
                  </div>
                  <p>
                    IoU {metrics.iou.toFixed(4)} · Dice {metrics.dice.toFixed(4)}
                    <br />
                    Boundary F1 {metrics.boundary_f1.toFixed(4)}（容差 {metrics.tolerance_px.toFixed(2)} px）
                  </p>
                </>
              ) : (
                <p>無參考遮罩</p>
              )}
              {client.sessionsRevisionDraft && (
                <button className="btn" disabled={busy || conflict} onClick={() => setConfirm("prediction")}>
                  從預測建立修訂草稿
                </button>
              )}
            </div>
          )}
        </>
      )}
      {conflict && (canFork || result) && (
        <p className="muted-line">請先處理目前的草稿或選取內容，再建立修訂草稿。</p>
      )}
      {confirm && (
        <div role="group" aria-label="確認建立修訂草稿" className="repair-result">
          <p>複製{confirm === "saved" ? "已儲存的遮罩" : "預測遮罩"}供手修。保留原始版本，草稿不納入訓練。</p>
          <button
            className="btn accept"
            disabled={busy || conflict}
            onClick={() => {
              setConfirm(null);
              void fork(confirm === "prediction" ? result!.comparison_id : undefined);
            }}
          >
            確認建立
          </button>
          <button className="btn" onClick={() => setConfirm(null)}>
            取消
          </button>
        </div>
      )}
    </div>
  );
}

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { HostClient, QaIssue, QaResult, RepairPreview, Snapshot } from "./host";
import { reviewIdentity, useViewStore } from "./store";
import type { Rect } from "./coordinates";

type Query = { key: string; result?: QaResult; error?: string };
type Repair = { key: string; preview?: RepairPreview; error?: string; busy?: boolean };
function issueId(issue: QaIssue) {
  return issue.issue_id ?? [issue.code, issue.reference_id, ...(issue.bbox ?? [])].join("-");
}
function sortIssues(a: QaIssue, b: QaIssue) {
  const rank = (s: string) => (s === "blocking" ? 0 : s === "warning" ? 1 : 2);
  return (
    rank(a.severity) - rank(b.severity) ||
    (a.bbox?.[1] ?? 0) - (b.bbox?.[1] ?? 0) ||
    (a.bbox?.[0] ?? 0) - (b.bbox?.[0] ?? 0) ||
    issueId(a).localeCompare(issueId(b))
  );
}
export function useQualityReview(
  client: HostClient,
  active: boolean,
  reference: string | null,
  clip: Rect | null,
  focus: (box: Rect | null) => void,
  mutate: (work: (snap: Snapshot) => Promise<Snapshot>) => Promise<void>,
  message: (error: unknown) => string,
) {
  const key = useViewStore(reviewIdentity);
  const snapshot = useViewStore((s) => s.snapshot);
  const session = snapshot?.protocol_session_id;
  const [query, setQuery] = useState<Query | null>(null);
  const [selection, setSelection] = useState<string | null>(null);
  const [kept, setKept] = useState<string[]>([]);
  const [repair, setRepair] = useState<Repair | null>(null);
  const sequence = useRef(0);
  const previewSeq = useRef(0);
  const applying = useRef(false);
  const [attempt, retry] = useState(0);
  const enabled = active || !!reference;
  const refresh = useCallback(() => {
    ++sequence.current;
    setQuery(null);
    retry((n) => n + 1);
  }, []);
  const cancel = useCallback(() => {
    ++previewSeq.current;
    setRepair(null);
  }, []);
  useEffect(() => {
    setSelection(null);
    setKept([]);
    cancel();
    const request = ++sequence.current;
    if (!enabled || !session || !client.sessionsQa) return;
    setQuery({ key });
    const valid = () => sequence.current === request && reviewIdentity(useViewStore.getState()) === key;
    const timer = window.setTimeout(() => {
      void client.sessionsQa!(session)
        .then((result) => {
          if (valid()) setQuery({ key, result });
        })
        .catch((error) => {
          if (valid()) setQuery({ key, error: message(error) });
        });
    }, 120);
    return () => {
      window.clearTimeout(timer);
      ++sequence.current;
    };
  }, [client, key, enabled, session, attempt, cancel, message]);
  const clipKey = JSON.stringify(clip);
  useEffect(() => {
    cancel();
    setSelection(null);
  }, [clipKey, reference, cancel]);
  const result = query?.key === key ? query.result : undefined;
  const issues = useMemo(
    () => (result?.issues ?? []).filter((i) => !reference || i.reference_id === reference).sort(sortIssues),
    [result, reference],
  );
  const current = issues.find((i) => issueId(i) === selection);
  const change = repair?.key === key ? repair : null;
  const canRepair = Boolean(
    snapshot?.controls.local_repair && client.sessionsRepairPreview && client.sessionsRepairApply,
  );
  function select(issue?: QaIssue) {
    cancel();
    setSelection(issue ? issueId(issue) : null);
    focus(issue?.bbox?.length === 4 ? ([...issue.bbox] as Rect) : null);
  }
  function advance(keep = false, direction: 1 | -1 = 1) {
    const skip = keep && current && !kept.includes(issueId(current)) ? [...kept, issueId(current)] : kept;
    setKept(skip);
    const ordered = direction === 1 ? issues : [...issues].reverse();
    const start = current ? ordered.indexOf(current) + 1 : 0;
    select([...ordered.slice(start), ...ordered.slice(0, start)]
      .find((issue) => !skip.includes(issueId(issue))));
  }
  async function preview() {
    if (
      !canRepair ||
      !current?.issue_id ||
      !current.action ||
      !snapshot?.selected_candidate_id ||
      !session ||
      key !== reviewIdentity(useViewStore.getState())
    )
      return;
    const request = ++previewSeq.current;
    const valid = () => request === previewSeq.current && key === reviewIdentity(useViewStore.getState());
    setRepair({ key, busy: true });
    try {
      const response = await client.sessionsRepairPreview!(session, snapshot.revision, {
        candidate_id: snapshot.selected_candidate_id,
        issue_id: current.issue_id,
        action: current.action,
        ...(current.reference_id ? { reference_id: current.reference_id } : {}),
        clip_rect: clip,
      });
      if (!valid()) return;
      if (
        response.base_revision !== snapshot.revision ||
        response.issue_id !== current.issue_id ||
        response.action !== current.action ||
        !response.preview_id ||
        !response.difference_preview ||
        response.pixels < 1
      )
        throw new Error("預覽已失效，請重新檢查。");
      setRepair({ key, preview: response });
      focus([...response.bbox] as Rect);
    } catch (error) {
      if (valid()) setRepair({ key, error: message(error) });
    }
  }
  async function apply() {
    const token = change?.preview;
    if (!token || applying.current || !canRepair || reviewIdentity(useViewStore.getState()) !== key) return;
    applying.current = true;
    setRepair({ key, preview: token, busy: true });
    const seq = previewSeq.current;
    try {
      await mutate(async (snap) => {
        if (reviewIdentity(useViewStore.getState()) !== key || seq !== previewSeq.current) return snap;
        return client.sessionsRepairApply!(snap.protocol_session_id, token.base_revision, token.preview_id);
      });
      if (seq === previewSeq.current && key === reviewIdentity(useViewStore.getState())) {
        setRepair({ key, error: "未套用變更，請重新檢查並預覽。" });
      }
    } finally {
      applying.current = false;
    }
  }
  return {
    issues,
    current,
    kept,
    change,
    canRepair,
    select,
    advance,
    refresh,
    cancel,
    preview,
    apply,
    result,
    error: query?.key === key ? query.error : undefined,
    enabled,
    supported: !!client.sessionsQa && !!session,
  };
}
export type Review = ReturnType<typeof useQualityReview>;

export function QualityPanel({
  qa,
  url,
  open,
  enlarge,
  compact = false,
}: {
  enlarge?: () => void;
  qa: Review;
  url: string | null;
  open: () => void;
  compact?: boolean;
}) {
  const { result, error, current, change, issues } = qa;
  const labels: Record<string, string> = {
    remove_fragment: "移除這個碎片",
    fill_hole: "填補這個孔洞",
    use_reference: "採用這一處差異",
  };
  const [limit, setLimit] = useState(40);
  return (
    <div className="qa-panel">
      {!compact && (
        <button data-testid="run-qa" className="btn edit-btn" disabled={!qa.supported} onClick={open}>
          執行品質檢查
        </button>
      )}
      {qa.enabled && qa.supported && (
        <>
          <div role="status" className="muted-line">
            {error
              ? "檢查失敗，請重試。"
              : !result
                ? "檢查中…"
                : result.has_mask === false
                  ? "無遮罩可檢查"
                  : !issues.length
                    ? "未發現問題"
                    : `共 ${issues.length} 處 · 已保留 ${qa.kept.length} 處`}
          </div>
          {error && (
            <div role="alert">
              {error}
              <button className="btn" onClick={qa.refresh}>
                重試
              </button>
            </div>
          )}
          {issues.length > 0 && (
            <>
              <div className="action-grid">
                <button className="btn" disabled={!current || change?.busy} onClick={() => qa.advance(true)}>
                  保留原樣
                </button>
                <button className="btn" disabled={change?.busy} onClick={() => qa.advance(false, -1)}>
                  上一處
                </button>
                <button className="btn" disabled={change?.busy} onClick={() => qa.advance()}>
                  下一處
                </button>
                <button className="btn" disabled={change?.busy} onClick={() => qa.select()}>
                  全圖確認
                </button>
              </div>
              {current && <div className="issue-position" role="status">
                第 {issues.indexOf(current) + 1} / {issues.length} 處 · {current.message}
              </div>}
              <ul data-testid={compact ? "compare-issues" : "qa-issues"} className="warning-list">
                {issues.slice(0, limit).map((issue) => (
                  <li key={issueId(issue)}>
                    <button
                      type="button"
                      className="qa-issue-link"
                      disabled={change?.busy}
                      aria-pressed={current === issue}
                      onClick={() => qa.select(issue)}
                    >
                      {qa.kept.includes(issueId(issue)) ? "已保留 · " : ""}
                      {issue.message} {issue.bbox?.slice(0, 2).join(", ")}
                    </button>
                  </li>
                ))}
              </ul>
              {issues.length > limit && (
                <button className="btn" onClick={() => setLimit((n) => n + 40)}>
                  更多問題
                </button>
              )}
            </>
          )}

          {current?.action && current.issue_id && qa.canRepair && !change?.preview ? (
            <button
              data-testid="preview-repair"
              className="btn"
              disabled={change?.busy}
              onClick={() => void qa.preview()}
            >
              預覽{labels[current.action]}
            </button>
          ) : (
            current &&
            !change?.preview && <p className="muted-line">可定位檢查。請在可編輯的遮罩上用畫筆或擦除修正。</p>
          )}
          {change?.error && <p role="alert">{change.error}</p>}
          {change?.preview && (
            <div className="repair-result" data-testid="repair-result">
              <strong>
                {labels[change.preview.action]} · {change.preview.pixels} 像素
              </strong>
              {url && <img src={url} alt="本次變更的精確像素" />}
              {enlarge && (
                <button className="btn" onClick={enlarge}>
                  放大檢視變更
                </button>
              )}
              <button
                className="btn accept"
                data-testid="apply-repair"
                disabled={!url || change.busy}
                onClick={() => void qa.apply()}
              >
                套用這一處
              </button>
              <button className="btn" disabled={change.busy} onClick={qa.cancel}>
                取消修補
              </button>
            </div>
          )}
        </>
      )}
    </div>
  );
}

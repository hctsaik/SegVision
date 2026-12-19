import { useEffect, useRef, useState } from "react";
import type { HostClient, Snapshot, DatasetItemSummary, QaIssue } from "./host";
import { BatchPanel } from "./BatchPanel";
import { useToken } from "./LassoOverlay";
import "./workbench.css";

export type ExplorerRow = DatasetItemSummary & {
  duplicate_group?: string;
  has_candidates?: boolean;
  has_crop?: boolean;
  accepted?: boolean;
  draft?: boolean;
  needs_review?: boolean;
  scanned: boolean;
  area: number | null;
  fragments: number | null;
  iou: number | null;
  issues: QaIssue[];
  problems: string[];
  error?: string;
  comparison_error?: string;
  suggestion?: boolean;
};
type Result = {
  query_id: string;
  source: string;
  total: number;
  training_eligible?: number;
  matched: number;
  offset: number;
  counts: Record<string, number>;
  scanned: number;
  items: ExplorerRow[];
};
type Suggestions = {
  results: { result_id: string; token: string }[];
  roi: number[];
  model: string;
  recipe_hash: string;
};
type Props = {
  client: HostClient;
  datasetId: string;
  visible: boolean;
  onClose: () => void;
  onOpen: (item: ExplorerRow, issue?: QaIssue, resultId?: string) => void;
  onBusy: (active: boolean) => void;
  onTemporary?: (available: boolean) => void;
  currentItemId: string | null;
  snapshot: Snapshot | null;
};
const statuses: Record<string, string> = {
  unstarted: "未開始",
  draft: "草稿",
  accepted: "已接受",
  "needs-review": "待複核",
  "conflict-or-corrupt": "衝突或損壞",
  "save-failed": "儲存失敗",
};
const problems: Record<string, string> = {
  missing: "無遮罩",
  empty: "空遮罩",
  fragments: "碎片",
  holes: "孔洞",
  boundary: "貼邊",
  disagreement: "候選分歧",
  duplicate: "重複影像",
  inconsistent: "標註不一致",
  "low-iou": "低 IoU",
  error: "讀取失敗",
  unknown: "尚未檢查",
};
const initial = {
  search: "",
  source: "accepted",
  status: "all",
  sort: "name",
  descending: false,
  problems: [] as string[],
  min: "",
  max: "",
};
const pageSize = 64;

function useThumbnails(
  client: HostClient,
  datasetId: string,
  page: Result | null,
  denied: (value: string) => void,
) {
  const [thumbs, setThumbs] = useState<Record<string, string>>({});
  useEffect(() => {
    setThumbs({});
    if (!page) return;
    let index = 0;
    const toRelease: string[] = [];
    const stop = new AbortController();
    async function worker(rows: ExplorerRow[]) {
      while (index < rows.length && !stop.signal.aborted) {
        const item_id = rows[index++].item_id;
        let url = "";
        try {
          const { token } = await client.workspace!<{ token: string }>(
            datasetId,
            { op: "thumbnail", item_id },
            stop.signal,
          );
          if (stop.signal.aborted) return;
          const asset = await client.loadAsset(token);
          if (asset.revoke) {
            if (stop.signal.aborted) {
              URL.revokeObjectURL(asset.url);
              return;
            }
            toRelease.push(asset.url);
          }
          url = asset.url;
        } catch (e) {
          if (
            !stop.signal.aborted &&
            /unauthorized|grant_invalid|forbidden|http_40[13]|授權/.test(
              String(e),
            )
          ) {
            stop.abort();
            denied("資料夾授權已失效，請重新選取。");
            return;
          }
        }
        if (!stop.signal.aborted)
          setThumbs((old) => ({ ...old, [item_id]: url }));
      }
    }
    void worker(page.items);
    void worker(page.items);
    return () => {
      stop.abort();
      toRelease.forEach((url) => URL.revokeObjectURL(url));
    };
  }, [client, datasetId, page]);
  return thumbs;
}

function Suggestion({
  client,
  token,
  label,
  choose,
}: {
  client: HostClient;
  token: string;
  label: string;
  choose: () => void;
}) {
  const url = useToken(client, token);
  return (
    <button className="btn" aria-label={label} disabled={!url} onClick={choose}>
      {url ? (
        <img width="110" src={url} alt="" />
      ) : url === "" ? (
        "建議已過期，請重新檢視"
      ) : (
        "載入中"
      )}
      <br />
      {label}
    </button>
  );
}

export function DatasetExplorer({
  client,
  datasetId,
  visible,
  onOpen,
  onClose,
  onBusy,
  onTemporary,
  currentItemId,
  snapshot,
}: Props) {
  const dialog = useRef<HTMLDialogElement>(null),
    list = useRef<HTMLDivElement>(null),
    bookmark = useRef({ id: "", top: 0, index: 0 });
  const [page, setPage] = useState<Result | null>(null),
    [error, setError] = useState(""),
    [loading, setLoading] = useState(false);
  const [filters, setFilters] = useState(initial),
    [offset, setOffset] = useState(0),
    [refresh, setRefresh] = useState(0);
  const [grid, setGrid] = useState(true);
  const [all, setAll] = useState(false),
    [ids, setIds] = useState<string[]>([]);
  const [detail, setDetail] = useState<{
    row: ExplorerRow;
    data: Suggestions;
  } | null>(null);
  const generation = useRef(0),
    detailsRequest = useRef(0);
  const query = useRef("");
  const cancelSearch = useRef<() => void>(() => {});
  const selectedCount = all
    ? Math.max(0, (page?.matched ?? 0) - ids.length)
    : ids.length;
  const selected = (id: string) => all !== ids.includes(id);
  const thumbs = useThumbnails(
    client,
    datasetId,
    visible && grid && !loading ? page : null,
    (message) => {
      setPage(null);
      setError(message);
    },
  );
  const reload = () => {
    if (!all && !ids.length) query.current = "";
    setRefresh((v) => v + 1);
  };
  const clear = () => {
    setAll(false);
    setIds([]);
  };
  function filter(changes: Partial<typeof filters>) {
    if (
      (all || ids.length > 0) &&
      !window.confirm(
        "變更篩選會清除目前選取。已預檢的批次仍使用原清單。要繼續嗎？",
      )
    )
      return;
    clear();
    query.current = "";
    setOffset(0);
    setDetail(null);
    setFilters({ ...filters, ...changes });
    bookmark.current = { id: "", top: 0, index: 0 };
  }
  useEffect(() => {
    const d = dialog.current!;
    if (visible) {
      if (!all && !ids.length) query.current = "";
      if (d.showModal) d.showModal();
      else d.open = true;
    } else {
      d.close?.();
      setDetail(null);
    }
    return () => d.close?.();
  }, [visible]);
  useEffect(() => {
    if (!visible) return;
    const controller = new AbortController();
    const signal = controller.signal;
    const id = ++generation.current;
    setLoading(true);
    setError("");
    setDetail(null);
    cancelSearch.current = () => {
      controller.abort();
      clearTimeout(timer);
      setLoading(false);
      setPage(null);
      setError("已取消查詢，按重新整理重試。");
    };
    const { min, max, ...where } = filters;
    const timer = window.setTimeout(() => {
      client.workspace!<Result>(
        datasetId,
        {
          op: "query",
          ...where,
          offset,
          query_id: query.current || undefined,
          min_area: min ? Number(min) / 100 : undefined,
          max_area: max ? Number(max) / 100 : undefined,
        },
        signal,
      )
        .then((result) => {
          if (signal.aborted || id !== generation.current) return;
          if (offset >= result.matched && offset > 0) {
            setOffset(Math.max(0, offset - pageSize));
            return;
          }
          query.current = result.query_id;
          setPage(result);
          setLoading(false);
          const last = bookmark.current;
          if (last.id)
            requestAnimationFrame(() => {
              if (signal.aborted || !list.current) return;
              const buttons = Array.from(
                list.current.querySelectorAll<HTMLButtonElement>("[data-item]"),
              );
              const same = buttons.find((b) => b.dataset.item === last.id);
              const target =
                same || buttons[Math.min(last.index, buttons.length - 1)];
              if (!same) setError("原項目已離開清單，已定位鄰近項目。");
              target?.focus({ preventScroll: true });
              list.current.scrollTop = last.top;
            });
        })
        .catch((e) => {
          if (!signal.aborted) {
            setError(String(e));
            setPage(null);
            setLoading(false);
          }
        });
    }, 100);
    return () => {
      clearTimeout(timer);
      controller.abort();
      ++generation.current;
    };
  }, [visible, filters, offset, refresh, client, datasetId]);
  function open(row: ExplorerRow, issue?: QaIssue, resultId?: string) {
    bookmark.current = {
      id: row.item_id,
      top: list.current?.scrollTop ?? 0,
      index: page?.items.indexOf(row) ?? 0,
    };
    onOpen(row, issue, resultId);
  }
  async function show(row: ExplorerRow) {
    const key = generation.current,
      seq = ++detailsRequest.current;
    setDetail(null);
    try {
      const data = await client.workspace!<Suggestions>(datasetId, {
        op: "suggestions",
        item_id: row.item_id,
      });
      if (key === generation.current && seq === detailsRequest.current)
        setDetail({ row, data });
    } catch (e) {
      if (key === generation.current && seq === detailsRequest.current)
        setError(String(e));
    }
  }
  const rows = page?.items ?? [];
  const selection = {
    query_id: page?.query_id,
    ...(all ? { exclude_ids: ids } : { item_ids: ids }),
  };
  function changePage(n: number) {
    bookmark.current = { id: "", top: 0, index: 0 };
    setOffset(n);
    if (list.current) list.current.scrollTop = 0;
  }
  return (
    <dialog
      className="p12-modal explorer"
      data-testid="explorer"
      ref={dialog}
      aria-label="資料集瀏覽器"
      onCancel={(e) => {
        e.preventDefault();
        if (detail) setDetail(null);
        else onClose();
      }}
      onKeyDown={(e) => e.stopPropagation()}
    >
      <header>
        <strong>資料集瀏覽器</strong>
        <div className="p12-row">
          <button className="btn" onClick={() => setGrid(!grid)}>
            {grid ? "清單" : "縮圖"}
          </button>
          {loading ? (
            <button className="btn" onClick={() => cancelSearch.current()}>
              取消查詢
            </button>
          ) : (
            <button className="btn" onClick={reload}>
              重新整理
            </button>
          )}
          <button className="btn" onClick={onClose}>
            返回標註
          </button>
        </div>
      </header>
      <div className="explorer-layout">
        <section className="explorer-main">
          <div className="p12-row">
            <input
              aria-label="搜尋全部影像"
              placeholder="搜尋全部影像"
              value={filters.search}
              onChange={(e) => filter({ search: e.target.value })}
            />
            <select
              aria-label="篩選狀態"
              value={filters.status}
              onChange={(e) => filter({ status: e.target.value })}
            >
              <option value="all">所有狀態</option>
              {Object.entries(statuses).map(([k, v]) => (
                <option key={k} value={k}>
                  {v}
                </option>
              ))}
            </select>
            <label>
              檢查來源{" "}
              <select
                aria-label="檢查來源"
                value={filters.source}
                onChange={(e) => filter({ source: e.target.value })}
              >
                <option value="accepted">已接受</option>
                <option value="draft">草稿</option>
                <option value="review">待複核</option>
                <option value="suggestion">暫存建議</option>
              </select>
            </label>
            <select
              aria-label="排序欄位"
              value={filters.sort}
              onChange={(e) => filter({ sort: e.target.value })}
            >
              <option value="name">檔名</option>
              <option value="area">前景比例</option>
              <option value="fragments">碎片數</option>
              <option value="iou">IoU</option>
              <option value="issues">問題數</option>
            </select>
            <button
              className="btn"
              onClick={() => filter({ descending: !filters.descending })}
            >
              {filters.descending ? "由高至低" : "由低至高"}
            </button>
          </div>
          <details>
            <summary>品質篩選 · {filters.problems.length} 項</summary>
            <div className="p12-row">
              {Object.entries(problems).map(([k, v]) => (
                <label key={k}>
                  <input
                    type="checkbox"
                    checked={filters.problems.includes(k)}
                    onChange={(e) =>
                      filter({
                        problems: e.target.checked
                          ? [...filters.problems, k]
                          : filters.problems.filter((s) => s !== k),
                      })
                    }
                  />
                  {v}
                </label>
              ))}
              <label>
                前景 %{" "}
                <input
                  aria-label="最低前景百分比"
                  type="number"
                  min="0"
                  max="100"
                  value={filters.min}
                  onChange={(e) => filter({ min: e.target.value })}
                />{" "}
                至{" "}
                <input
                  aria-label="最高前景百分比"
                  type="number"
                  min="0"
                  max="100"
                  value={filters.max}
                  onChange={(e) => filter({ max: e.target.value })}
                />
              </label>
            </div>
          </details>
          {error && <p role="alert">{error}</p>}
          {page && (
            <div className="dataset-counts">
              <b>全資料集 {page.total}</b>
              <span>已檢查 {page.scanned}</span>
              <span>尚未檢查 {page.total - page.scanned}</span>
              {Object.entries(page.counts).map(([k, v]) => (
                <span key={k}>
                  {statuses[k]} {v}
                </span>
              ))}
              <strong>可供訓練 {page.training_eligible ?? page.counts.accepted ?? 0}</strong>
            </div>
          )}
          <div className="p12-row">
            <button
              className="btn"
              disabled={!rows.length || loading}
              onClick={() => {
                const pageIds = rows.map((r) => r.item_id);
                setIds(
                  all
                    ? ids.filter((i) => !pageIds.includes(i))
                    : [...new Set([...ids, ...pageIds])],
                );
              }}
            >
              勾選本頁
            </button>
            <button
              className="btn"
              disabled={!page?.matched || loading}
              onClick={() => {
                setAll(true);
                setIds([]);
              }}
            >
              全選符合項目
            </button>
            <button className="btn" onClick={clear}>
              取消選取
            </button>
            <span>
              已選 {selectedCount} / 符合 {page?.matched ?? 0}
            </span>
            {selectedCount > 0 && (
              <small>
                {all ? "全部符合，已排除 " + ids.length + " 張" : "跨頁勾選"} ·
                保留原清單
              </small>
            )}
          </div>
          {detail && (
            <div className="proposal-strip">
              <strong>
                {detail.row.display_name} · {detail.data.model} · 配方{" "}
                {detail.data.recipe_hash.slice(0, 12)} · 黃框 [
                {detail.data.roi.join(", ")}]
              </strong>
              <div className="p12-row">
                {detail.data.results.map((r, i) => (
                  <Suggestion
                    key={r.result_id}
                    client={client}
                    token={r.token}
                    label={"採用 " + (i + 1) + " 為手修草稿"}
                    choose={() => open(detail.row, undefined, r.result_id)}
                  />
                ))}
                <button className="btn" onClick={() => setDetail(null)}>
                  收合建議
                </button>
                <button
                  className="btn"
                  onClick={async () => {
                    if (!window.confirm("丟棄這張圖的預算候選？")) return;
                    try {
                      await client.workspace!(datasetId, {
                        op: "discard",
                        item_id: detail.row.item_id,
                      });
                      setDetail(null);
                      reload();
                    } catch (e) {
                      setError(String(e));
                    }
                  }}
                >
                  丟棄這組建議
                </button>
              </div>
            </div>
          )}
          <div
            ref={list}
            className={grid ? "explorer-list grid" : "explorer-list"}
            aria-busy={loading}
          >
            {loading
              ? "正在查詢資料集…"
              : !rows.length
                ? "沒有符合項目"
                : rows.map((row) => (
                    <article
                      key={row.item_id}
                      data-selected={selected(row.item_id)}
                    >
                      <input
                        aria-label={"選取 " + row.display_name}
                        type="checkbox"
                        checked={selected(row.item_id)}
                        onChange={() =>
                          setIds(
                            ids.includes(row.item_id)
                              ? ids.filter((s) => s !== row.item_id)
                              : [...ids, row.item_id],
                          )
                        }
                      />
                      <button
                        data-item={row.item_id}
                        className="thumb"
                        onClick={() => open(row)}
                      >
                        {grid &&
                          (thumbs[row.item_id] ? (
                            <img
                              src={thumbs[row.item_id]}
                              loading="lazy"
                              alt=""
                            />
                          ) : (
                            <span>
                              {thumbs[row.item_id] === "" ? "無法載入" : "…"}
                            </span>
                          ))}
                        <b>{row.display_name}</b>
                      </button>
                      <div>
                        <small>
                          {statuses[row.status ?? "unstarted"]} ·{" "}
                          {row.scanned ? "已檢查" : "尚未檢查"}
                        </small>
                        {(row.draft || row.needs_review || row.accepted) && (
                          <small>
                            來源{" "}
                            {[
                              row.draft && "草稿",
                              row.needs_review && "待複核",
                              row.accepted && "已接受",
                            ]
                              .filter(Boolean)
                              .join("、")}
                          </small>
                        )}
                        {row.scanned && (
                          <small>
                            前景{" "}
                            {row.area == null
                              ? "—"
                              : (100 * row.area).toFixed(1) + "%"}{" "}
                            · 碎片 {row.fragments ?? "—"} · IoU{" "}
                            {row.iou?.toFixed(3) ?? "—"}
                          </small>
                        )}
                        <small>
                          {row.error ||
                            row.comparison_error ||
                            row.problems
                              .filter((k) => k !== "unknown")
                              .map((k) => problems[k])
                              .join("、")}
                        </small>
                        {row.duplicate_group && (
                          <small>重複組 {row.duplicate_group}</small>
                        )}
                        {row.scanned && row.area != null && (
                          <small>
                            {!row.problems.length && "未發現問題　"}
                            {!row.has_candidates && "無候選可比對　"}
                            {!row.has_crop && "無工作框"}
                          </small>
                        )}
                        {row.suggestion && (
                          <button className="btn" onClick={() => show(row)}>
                            檢視預算候選
                          </button>
                        )}
                        {row.issues.length > 0 && (
                          <details>
                            <summary>{row.issues.length} 處問題</summary>
                            {row.issues.map((issue, i) => (
                              <button
                                key={i}
                                className="btn"
                                onClick={() => open(row, issue)}
                              >
                                {issue.message || issue.code}
                              </button>
                            ))}
                          </details>
                        )}
                      </div>
                    </article>
                  ))}
          </div>
          <div className="p12-row">
            <button
              className="btn"
              disabled={offset === 0 || loading}
              onClick={() => changePage(offset - pageSize)}
            >
              上一頁
            </button>
            {page && (
              <span>
                顯示 {rows.length ? offset + 1 : 0}–{offset + rows.length} /{" "}
                {page.matched}　已載入 {rows.length} 張
              </span>
            )}
            <button
              className="btn"
              disabled={
                !page || offset + rows.length >= page.matched || loading
              }
              onClick={() => changePage(offset + pageSize)}
            >
              下一頁
            </button>
          </div>
        </section>
        <BatchPanel
          client={client}
          datasetId={datasetId}
          selection={selection}
          count={loading || !page ? 0 : selectedCount}
          source={filters.source}
          currentItemId={currentItemId}
          snapshot={snapshot}
          onTemporary={onTemporary}
          onRefresh={reload}
          onError={setError}
          onBusy={onBusy}
        />
      </div>
    </dialog>
  );
}

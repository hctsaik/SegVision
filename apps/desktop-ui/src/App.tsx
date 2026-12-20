import {useDatasetCenter, useDatasetPosition, type DatasetOpen} from "./nativeDataset";
import { DatasetExplorer, type ExplorerRow } from "./DatasetExplorer";
import type { QaIssue } from "./host";
import { allowsShortcut } from "./shortcuts";
import { CandidateThumbnail, type CandidateView } from "./CandidateThumbnail";
import { BrushSettings, InspectorOptions, panelForTool } from "./Inspector";
import { QualityPanel, useQualityReview } from "./QualityReview";
import { MaskComparisonPanel, type ExternalView } from "./MaskComparisonPanel";
import { reviewIdentity } from "./store";
import {matchesItem, nextItem, type Queue} from "./reviewNavigation";
import {LocalEditor} from "./LocalEditor";
import {EditActions} from "./EditActionsDialog";
import {isEdge, type Action} from "./editActions";
import type {ViewSize} from "./coordinates";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AnnotationCanvas } from "./canvas";
import { EDIT_CROP_EDGES, type EditCropEdge, type Rect } from "./coordinates";
import {
  resolveHost,
  type AnnotationHandoffTask,
  type DatasetItemSummary,
  type DatasetWorkStatus,
  type HostClient,
  type Snapshot,
} from "./host";
import {
  backendLabel,
  candidateSourceLabel,
  computePhaseFromJob,
  engineLabel,
  jobLabel,
  regionStatus,
  workflowLabel,
  type ComputePhase,
} from "./region";
import { DEFAULT_CLASS_ID, useViewStore } from "./store";
import { uniqueWarnings, warningMessageZh } from "./warnings";
import { installNativeAppClosePrompt, isNativeAppJobActive } from "./nativeAppClose";
import { handoffPrompt, annotationHandoffTask, hasNativeAppParent, isNativeAppParent } from "./annotationHandoff";

const itemStatusLabel: Record<NonNullable<DatasetItemSummary["status"]>, string> = {
  unstarted: "未開始",
  draft: "草稿",
  accepted: "已接受",
  "needs-review": "待複核",
  "save-failed": "儲存失敗",
  "conflict-or-corrupt": "衝突或損壞",
};

export function operatorMessage(error: unknown): string {
  const raw =
    error instanceof Error && error.message
      ? error.message
      : typeof error === "string"
        ? error
        : "";
  let code = "";
  let message = raw;
  if (raw.startsWith("{")) {
    try {
      const parsed = JSON.parse(raw) as { code?: unknown; message?: unknown };
      if (typeof parsed.code === "string") code = parsed.code;
      if (typeof parsed.message === "string") message = parsed.message;
    } catch {
      message = raw;
    }
  } else {
    const split = raw.match(/^([a-z_]+): ([\s\S]+)$/);
    if (split) {
      code = split[1] ?? "";
      message = split[2] ?? raw;
    }
  }
  if (/POINT_CONSTRAINT_CONFLICT/i.test(message)) {
    return "同一像素已有相反的提示點，已保留上一個遮罩。請使用「管理點位」刪除或移動該點，或換個位置再點一次。";
  }
  if (/POINT_CONSTRAINT_VIOLATION/i.test(message)) {
    return "MobileSAM 無法同時滿足這次點選與既有提示點，已保留上一個遮罩。請使用「管理點位」檢查並刪除或移動附近的相反點，或換個位置再點一次，也可使用畫筆修補。";
  }
  if (/point is not inside the requested component/i.test(message)) {
    return "請點在粉紅遮罩的內側，再確認鎖定。";
  }
  if (/EMPTY_MASK/i.test(message)) {
    return "MobileSAM 這次產生了空遮罩，已保留上一個結果。請換個位置再點一次。";
  }
  if (/NEAR_FULL_MASK/i.test(message)) {
    return "MobileSAM 這次選取範圍過大，已保留上一個結果。請加入排除點後再試。";
  }
  if (code === "validation_failed" && message) return message;
  if (code === "grant_invalid" || /folder access was cancelled/i.test(message)) {
    return "沒有選擇資料夾。請再按「開啟圖片資料夾」或「儲存遮罩」並選一個資料夾。";
  }
  if (code === "engine_unreachable" || /Failed to fetch/i.test(raw)) {
    return "連不上標註引擎。請重新啟動引擎，再試一次。";
  }
  if (code === "revision_conflict") {
    return "影像在你操作時已變更。請再畫一次框。";
  }
  if (message) return message;
  return "這一步無法完成。請再試一次。";
}

/** Convert canvas full-image stroke samples to the active crop coordinate space. */
export function strokePointsToCrop(
  points: number[][],
  cropRect: number[] | null | undefined,
): number[][] {
  if (!cropRect || cropRect.length !== 4) return points;
  const [x0, y0, x1, y1] = cropRect;
  if (![x0, y0, x1, y1].every((value) => Number.isFinite(value))) return [];
  return points
    .map(([x, y]) => [Math.round(x - x0), Math.round(y - y0)])
    .filter(([x, y]) => x >= 0 && y >= 0 && x < x1 - x0 && y < y1 - y0);
}

/** Convert a full-image edit work area to the active crop coordinate space. */
export function editRegionToCrop(
  rect: number[] | null | undefined,
  cropRect: number[] | null | undefined,
): number[] | null {
  if (!rect || rect.length !== 4 || !cropRect || cropRect.length !== 4) return null;
  if (![...rect, ...cropRect].every((value) => Number.isFinite(value))) return null;
  const [cx0, cy0, cx1, cy1] = cropRect;
  const x0 = Math.max(0, Math.min(cx1 - cx0, Math.round(rect[0] - cx0)));
  const y0 = Math.max(0, Math.min(cy1 - cy0, Math.round(rect[1] - cy0)));
  const x1 = Math.max(0, Math.min(cx1 - cx0, Math.round(rect[2] - cx0)));
  const y1 = Math.max(0, Math.min(cy1 - cy0, Math.round(rect[3] - cy0)));
  return x1 > x0 && y1 > y0 ? [x0, y0, x1, y1] : null;
}

function isFinalized(snapshot: Snapshot | null) {
  return snapshot?.workflow_state === "ACCEPTED" || snapshot?.workflow_state === "NEEDS_REVIEW";
}

function canStepHistory(snapshot: Snapshot | null, direction: "can_undo" | "can_redo") {
  return Boolean(snapshot?.history?.[direction] && !isFinalized(snapshot) &&
    !isNativeAppJobActive(snapshot.job?.status));
}

function selectedWarnings(snapshot: Snapshot | null) {
  if (!snapshot) return [];
  const candidate = snapshot.candidates.find(
    (item) => item.candidate_id === snapshot.selected_candidate_id,
  );
  return uniqueWarnings(candidate?.warnings ?? snapshot.warnings ?? []);
}

function warningReviewKey(snapshot: Snapshot | null, warnings: Snapshot["warnings"]) {
  if (!snapshot?.selected_candidate_id || warnings.length === 0) return null;
  return JSON.stringify([
    snapshot.protocol_session_id, snapshot.revision, snapshot.selected_candidate_id,
    warnings.map(({ code }) => code).sort(),
  ]);
}

function useAssetUrl(
  client: HostClient,
  token: string | null | undefined,
  onFailure: (message: string) => void,
): string | null {
  const [assetUrl, setAssetUrl] = useState<{ token: string; url: string } | null>(null);

  useEffect(() => {
    let active = true;
    let ownedUrl: string | null = null;
    if (!token) {
      setAssetUrl(null);
      return;
    }
    void client
      .loadAsset(token)
      .then((asset) => {
        if (!active) {
          if (asset.revoke) URL.revokeObjectURL(asset.url);
          return;
        }
        if (asset.revoke) ownedUrl = asset.url;
        setAssetUrl({ token, url: asset.url });
      })
      .catch(() => {
        if (active) onFailure("無法載入標註圖層。");
      });
    return () => {
      active = false;
      if (ownedUrl) URL.revokeObjectURL(ownedUrl);
    };
  }, [client, onFailure, token]);

  return assetUrl && assetUrl.token === token ? assetUrl.url : null;
}

function CandidateCard(props: {
  view: CandidateView;
  client: HostClient;
  index: number;
  candidate: Snapshot["candidates"][number];
  selected: boolean;
  onSelect: (fromPointer: boolean) => void;
}) {
  const ignore = useCallback(() => undefined, []);
  const url = useAssetUrl(props.client, props.candidate.mask_token, ignore);
  return (
    <button
      type="button"
      data-testid={`candidate-${props.index}`}
      aria-pressed={props.selected}
      aria-label={`選項 ${props.index}：${candidateSourceLabel(props.candidate.source)}`}
      className={props.selected ? "candidate selected" : "candidate"}
      onClick={(event) => props.onSelect(event.detail > 0)}
    >
      <span className="candidate-index">{props.index}</span>
      {url ? <CandidateThumbnail key={JSON.stringify([url,props.view])} mask={url} view={props.view} /> : <span className="candidate-thumb placeholder" />}
      <span className="candidate-copy">
        <strong>選項 {props.index}</strong>
        <span className="candidate-source">{candidateSourceLabel(props.candidate.source)}</span>
        {props.selected ? <span className="candidate-cta">已選取</span> : <span className="candidate-cta">點選切換</span>}
      </span>
    </button>
  );
}

export function App({ host }: { host?: HostClient }) {
  const resolved = useMemo(() => {
    if (host) return { client: host };
    try {
      return { client: resolveHost() };
    } catch {
      return { client: null };
    }
  }, [host]);

  if (!resolved.client) return <HostUnavailable />;
  return <Workspace client={resolved.client} />;
}

function HostUnavailable() {
  return (
    <main className="host-unavailable" role="alert">
      <section className="host-unavailable-card">
        <span className="host-unavailable-label">本機服務未連線</span>
        <h1>無法開啟 SegVision</h1>
        <p>
          SegVision Web 需要 NativeApp 提供本機標註服務和資料夾授權。請從 NativeApp
          開啟這個 App；如果你剛完成接入或啟動，請重新載入頁面。
        </p>
        <button className="btn host-unavailable-retry" type="button" onClick={() => window.location.reload()}>
          重新載入
        </button>
      </section>
    </main>
  );
}

function Workspace({ client }: { client: HostClient }) {
  const snapshot = useViewStore((s) => s.snapshot);
  const engine = useViewStore((s) => s.engine);
  const items = useViewStore((s) => s.items);
  const datasetItemCount = useViewStore((s) => s.datasetItemCount);
  const outputGrantId = useViewStore((s) => s.outputGrantId);
  const outputDisplayName = useViewStore((s) => s.outputDisplayName);
  const currentItemId = useViewStore((s) => s.currentItemId);
  const uiError = useViewStore((s) => s.uiError);
  const applySnapshot = useViewStore((s) => s.applySnapshot);
  const setDataset = useViewStore((s) => s.setDataset);
  const setOutputGrant = useViewStore((s) => s.setOutputGrant);
  const beginItem = useViewStore((s) => s.beginItem);
  const setEngine = useViewStore((s) => s.setEngine);
  const setTool = useViewStore((s) => s.setTool);
  const tool = useViewStore((s) => s.tool);
  const selectedPromptId = useViewStore((s) => s.selectedPromptId);
  const setSelectedPromptId = useViewStore((s) => s.setSelectedPromptId);
  const setUiError = useViewStore((s) => s.setUiError);
  const visibleWarnings = selectedWarnings(snapshot);
  const reviewKey = warningReviewKey(snapshot, visibleWarnings);
  const [confirmedWarnings, setConfirmedWarnings] = useState<string | null>(null);
  const warningConfirmationRequired = reviewKey !== null && confirmedWarnings !== reviewKey;
  const reuseLastRoi = useViewStore((s) => s.reuseLastRoi);
  const setReuseLastRoi = useViewStore((s) => s.setReuseLastRoi);
  const dinoPrototype = useViewStore((s) => s.dinoPrototype);
  const setDinoPrototype = useViewStore((s) => s.setDinoPrototype);
  const frameRoi = useViewStore((s) => s.frameRoi);
  const concentration = useViewStore((s) => Boolean(s.concentration));
  const railCollapsed = useViewStore((s) => s.railCollapsed);
  const inspectorCollapsed = useViewStore((s) => s.inspectorCollapsed);
  const setRailCollapsed = useViewStore((s) => s.setRailCollapsed);
  const setInspectorCollapsed = useViewStore((s) => s.setInspectorCollapsed);
  const [roiNote, setRoiNote] = useState<string | null>(null);
  const [saveNote, setSaveNote] = useState<string | null>(null);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [statusFilter, setStatusFilter] = useState<string>("all");
  const [itemSearch, setItemSearch] = useState("");
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [datasetWorkCounts, setDatasetWorkCounts] = useState<DatasetWorkStatus["counts"] | null>(null);
  const [loadingItems, setLoadingItems] = useState(false);
  const [datasetPageError, setDatasetPageError] = useState<string | null>(null);
  const [folderAction, setFolderAction] = useState<"dataset" | "output" | null>(null);
  const [datasetDisplayName, setDatasetDisplayName] = useState<string | null>(null);
  const [folderNotice, setFolderNotice] = useState<string | null>(null);
  const [savingMask, setSavingMask] = useState(false);
  const [resolvingNavigation, setResolvingNavigation] = useState(false);
  const openingDataset = folderAction === "dataset";
  const [advancingItem, setAdvancingItem] = useState(false);
  // Frozen regions are intentionally kept in a small, explicit picker (a
  // "Dropbox") so unlocking never silently targets the last region.
  const [selectedFrozenRegionId, setSelectedFrozenRegionId] = useState<string | null>(null);
  const identity=useViewStore(reviewIdentity);
  const labelSequence=useRef(0);
  const [panel,setPanel]=useState<"candidates"|"edit"|"check">("candidates");
  const [reference,setReference]=useState<string|null>(null);
  const [quick, setQuick] = useState<{key: string; count: number} | null>(null);
  const checkRequested = useRef<string | null>(null);
  const [focusRect,setFocusRect]=useState<Rect|null>(null);
  const [external,setExternal]=useState<ExternalView|null>(null);
  const comparison=external?.key===identity?external:null;
  const [forking,setForking]=useState(false);
  const forkingRef=useRef(false);
  const inspectorBody=useRef<HTMLDivElement>(null);
  const [pinned, setPinned] = useState(false);
  const [allTools, setAllTools] = useState(false);
  const [binary, setBinary] = useState(false);
  // Creating a revision from the review panel activates the brush implicitly.
  // Keep the operator on the issues they are reviewing until they pick a tool.
  const preserveReview = useRef(false);
  useEffect(() => {
    if (preserveReview.current) {
      preserveReview.current=false;
      if (tool==="brush") return;
    }
    if (pinned || allTools) return;
    const next = panelForTool(tool);
    if (next) {
      setPanel(next);
      if (inspectorBody.current) inspectorBody.current.scrollTop = 0;
    }
  }, [tool, pinned, allTools]);
  function jump(to:typeof panel) {
    setPanel(to);setInspectorCollapsed(false);
    const body=inspectorBody.current;
    const target=body?.querySelector<HTMLElement>('[data-panel="'+to+'"]');
    if(body && target) {
      if (allTools) body.scrollTop+=target.getBoundingClientRect().top-body.getBoundingClientRect().top-10;
      else body.scrollTop=0;
      target.focus({preventScroll:true});
    }
  }
  const [labelChoice, setLabelChoice] = useState<{ sessionId: string; document: Record<string, unknown> | null; choices: string[];
    pendingRoi?: Rect; importing?: boolean;
  } | null>(null);
  const [labelmePreview, setLabelmePreview] = useState<Record<string, unknown> | null>(null);
  const [labelmeCleanupAcknowledged, setLabelmeCleanupAcknowledged] = useState(false);
  const [labelmePreviewCandidate, setLabelmePreviewCandidate] = useState<string | null>(null);
  const [labelmeReplaceDraft, setLabelmeReplaceDraft] = useState(false);
  const [cutoutSessionId, setCutoutSessionId] = useState<string | null>(null);
  const [promptMove, setPromptMove] = useState<{ sessionId: string; pointId: string } | null>(null);
  const [dirtyNavigation, setDirtyNavigation] = useState<
    | { kind: "dataset" }
    | { kind: "item"; itemId: string; explorer?: { issue?: QaIssue; resultId?: string }; carriedRoi?: { roi: number[]; classId: string } }
    | null
  >(null);
  const [computePhase, setComputePhase] = useState<ComputePhase>("idle");
  const [backendName, setBackendName] = useState<string | null>(null);
  const [elapsed, setElapsed] = useState<number | null>(null);
  const viewerShell = useRef<HTMLDivElement>(null);
  const timerOrigin = useRef<{ session: string; wall: number; base: number } | null>(null);
  const currentItem = items.find((item) => item.item_id === currentItemId) ?? null;
  const navigationEpoch = useRef(0);
  const datasetEpoch = useRef(0);
  const pageCursor = useRef<string | null>(null);
  const statusByItem = useRef(new Map<string, DatasetItemSummary["status"]>());
  const statusSequence = useRef(0);
  const pageRequest = useRef<Promise<DatasetItemSummary[]> | null>(null);
  const advancingItemRef = useRef(false);
  const mutationQueue = useRef<Promise<void>>(Promise.resolve());
  const folderActionRef = useRef<"dataset" | "output" | null>(null);
  const savingMaskRef = useRef(false);
  const resolvingNavigationRef = useRef(false);
  const nativeAppCloseStatus = useRef({ busy: true, draftDirty: true, batchBusy: false, temporary: false });
  const annotationHandoff = useRef<{ taskId: string; sessionId: string; originalCandidate: string | null; samStarted: boolean; viewer: boolean; boxPrompt: boolean; prompt: number[] | null; restore(): void } | null>(null);
  const [activeAnnotation, setActiveAnnotation] = useState(false);
  const returnTimer = useRef<number | null>(null);
  const returningAnnotation = useRef(false);
  const [returningMask, setReturningMask] = useState(false);
  const annotationMessages = useRef<(event: MessageEvent) => void>(() => undefined);
  const selectedCandidate = snapshot?.candidates.find(
    (candidate) => candidate.candidate_id === snapshot.selected_candidate_id,
  );
  const promptPoints = snapshot?.prompt_points ?? selectedCandidate?.prompt_points ?? [];
  const selectedPrompt = promptPoints.find(
    (point, index) => (point.point_id ?? `prompt-${index}`) === selectedPromptId,
  );
  const frozenRegions = snapshot?.frozen_regions ?? [];
  const filterEpoch = useRef(0);
  const [reviewReason,setReviewReason] = useState("");
  const [endNotice,setEndNotice] = useState("");
  const [imageSize,setImageSize] = useState<ViewSize|null>(null);
  const [workbench,setWorkbench]=useState<string[]>([]);
  const [localEditor,setLocalEditor]=useState<"lasso"|"command"|null>(null);
  const activeDatasetId=useViewStore(s=>s.datasetId);
  const [exploring,setExploring]=useState(false);
  const [batchBusy,setBatchBusy]=useState(false);
  const [temporary,setTemporary]=useState(false);
  const workspaceUsed=useRef(false);
  const supportsDataset=workbench.includes("workspace") && !!client.workspace;
  const [locate,setLocate]=useState<{session:string;issue:QaIssue}|null>(null);
  const supportsLocal=workbench.includes("local_edits") && !!client.localEdits;
  useEffect(()=>setLocalEditor(null),[identity]);
  const [actionsOpen,setActionsOpen] = useState(false);
  const [expandReview, setExpandReview] = useState<string | null>(null);
  const expandDialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    if (!expandReview) return;
    const dialog = expandDialog.current;
    if (!dialog || expandReview !== identity) {
      setExpandReview(null);
      return;
    }
    const trigger = document.activeElement;
    if (dialog.showModal) dialog.showModal();
    else dialog.open = true;
    dialog.querySelector("button")?.focus();
    return () => {
      dialog.close?.();
      if (trigger instanceof HTMLElement) trigger.focus({ preventScroll: true });
    };
  }, [expandReview, identity]);
  const [editRegion,setEditRegion] = useState<Rect|null>(null);
  const extensionRef = useRef<((edge:EditCropEdge,coordinate:number)=>Promise<void>)|null>(null);
  useEffect(()=>{ setReviewReason(""); setActionsOpen(false); setEndNotice(""); },[snapshot?.protocol_session_id]);
  const upcoming = useMemo(() => nextItem(items, currentItemId, itemSearch, statusFilter, "unfinished"),
    [items, currentItemId, itemSearch, statusFilter]);
  const filteredItems = useMemo(() => items.filter(item=>matchesItem(item,itemSearch,statusFilter)),
    [items, itemSearch, statusFilter]);
  const progress = useMemo(() => {
    if (datasetWorkCounts) {
      return {
        accepted: datasetWorkCounts.accepted ?? 0,
        draft: datasetWorkCounts.draft ?? 0,
        review: datasetWorkCounts["needs-review"] ?? 0,
        failure:
          (datasetWorkCounts["save-failed"] ?? 0) +
          (datasetWorkCounts["conflict-or-corrupt"] ?? 0),
      };
    }
    const counts = { accepted: 0, draft: 0, review: 0, failure: 0 };
    for (const item of items) {
      if (item.status === "accepted") counts.accepted += 1;
      if (item.status === "draft") counts.draft += 1;
      if (item.status === "needs-review") counts.review += 1;
      if (item.status === "save-failed" || item.status === "conflict-or-corrupt") counts.failure += 1;
    }
    return counts;
  }, [datasetWorkCounts, items]);
  const frozenRegionKey = `${snapshot?.protocol_session_id ?? ""}:${frozenRegions
    .map((region) => region.region_id)
    .join("|")}`;

  useEffect(() => {
    const ids = frozenRegions.map((region) => region.region_id);
    setSelectedFrozenRegionId((current) => {
      if (current && ids.includes(current)) return current;
      return ids[ids.length - 1] ?? null;
    });
  }, [frozenRegionKey]);

  const showAssetError = useCallback(
    (message: string) => setUiError(message ? message : null),
    [setUiError],
  );
  const imageUrl = useAssetUrl(client, snapshot?.assets.source_image, showAssetError);
  const reopenedMask = snapshot?.workflow_state === "IMAGE_OPEN"
    ? snapshot.persist?.kind
    : null;
  const reopenedMaskStatus = reopenedMask === "accepted"
    ? "已載入儲存的遮罩。可檢查結果，或重新框選標註。"
    : reopenedMask === "needs_review"
      ? snapshot?.assets.mask ? "已載入待複核的遮罩。可檢查結果，或重新框選標註。" : "這筆待複核記錄沒有遮罩。"
      : null;
  const viewerMaskToken = snapshot?.assets.mask ??
    (snapshot?.workflow_state === "IMAGE_OPEN" && !reopenedMask ? currentItem?.gold_mask_token ?? null : null);
  const cutoutPreviewOpen = Boolean((viewerMaskToken || comparison) && snapshot?.protocol_session_id === cutoutSessionId);
  function focusIssue(rect:Rect|null){
    setFocusRect(rect);
    if(rect)frameRoi(rect);
    else if(imageSize)useViewStore.getState().fitImage(imageSize.width,imageSize.height);
  }
  const qa=useQualityReview(client,panel==="check" && !inspectorCollapsed,reference,editRegion,focusIssue,withSnap,operatorMessage);
  useEffect(()=>{
    if(!locate)return;
    if(snapshot?.protocol_session_id!==locate.session){setLocate(null);return}
    if(!qa.result || !imageSize)return;
    setLocate(null);
    const same=qa.result.issues.find(i=>i.code===locate.issue.code && JSON.stringify(i.bbox)===JSON.stringify(locate.issue.bbox));
    if(same?.bbox?.length===4)qa.select(same);
    else setRoiNote("此處問題已變更或無法定位，請查看目前影像的檢查結果。");
  },[locate,qa.result,imageSize,snapshot?.protocol_session_id]);
  const issueCount = qa.result ? qa.issues.length : quick?.key === identity ? quick.count : 0;
  useEffect(() => {
    if (!checkRequested.current) return;
    if (panel !== "check" || checkRequested.current !== identity || qa.error) {
      checkRequested.current = null;
    } else if (qa.result) {
      checkRequested.current = null;
      if (!qa.current && qa.issues.length) qa.advance();
    }
  }, [identity, panel, qa.result, qa.error]);
  const blockers = qa.result?.issues.filter((issue) => issue.severity === "blocking") ?? [];
  const cleanupRequired = Number(labelmePreview?.area_delta_fraction ?? 0) > 0.02;
  const labelmeBlocked = (cleanupRequired && !labelmeCleanupAcknowledged) ||
    Boolean(qa.result?.blocking && (!blockers.length || !labelmeCleanupAcknowledged ||
      blockers.some((issue) => issue.code !== "LABELME_AREA_DELTA")));
  const externalUrl=useAssetUrl(client,comparison?.mask,showAssetError);
  const differenceUrl=useAssetUrl(client,comparison?.diff ?? qa.change?.preview?.difference_preview,showAssetError);
  const cleanupAssets=labelmePreview?.assets as Record<string,string>|undefined;
  const original=useAssetUrl(client,cleanupAssets?.original_preview,showAssetError);
  const cleaned=useAssetUrl(client,cleanupAssets?.polygon_preview,showAssetError);
  const deltaUrl=useAssetUrl(client,cleanupAssets?.difference_preview,showAssetError);
  useEffect(()=>{
    ++labelSequence.current;
    setLabelmePreview(null);setLabelmeCleanupAcknowledged(false);setLabelmePreviewCandidate(null);
    setLabelmeReplaceDraft(false);setReference(null);setFocusRect(null);setExternal(null);setActionsOpen(false);
    setConfirmedWarnings(null);
  },[identity]);
  useEffect(()=>{setCutoutSessionId(null);},[snapshot?.protocol_session_id]);
  function closeCutout(){
    setCutoutSessionId(null);setFocusRect(null);setReference(null);setExternal(null);qa.cancel();
  }
  function openExternal(view:ExternalView){
    setExternal(view);setReference(null);setFocusRect(view.box);setCutoutSessionId(snapshot?.protocol_session_id??null);
  }
  async function forkDraft(comparisonId?:string){
    if(forkingRef.current || !client.sessionsRevisionDraft || !snapshot || activeAnnotation || !historyReady)return;
    forkingRef.current=true;setForking(true);
    try{
      await withSnap(async current=>{
        if(identity!==reviewIdentity(useViewStore.getState()) || current.draft?.dirty || current.draft?.resumable || current.selected_candidate_id)return current;
        const draft=await client.sessionsRevisionDraft!(current.protocol_session_id,current.revision,comparisonId);
        if(draft.protocol_session_id===current.protocol_session_id && draft.controls.local_edit){
          preserveReview.current=panel==="check" && useViewStore.getState().tool!=="brush";
          setTool("brush");setRoiNote("已建立修訂草稿，可用畫筆和擦除手修。請選擇其他輸出資料夾另存。");
        }
        return draft;
      });
    }finally{forkingRef.current=false;setForking(false);}
  }
  function actionReason(id:Action) {
    if(!historyReady || !snapshot)return "請等待影像就緒。";
    if(isEdge(id) && (!snapshot.controls.extend_edit_edge || !client.sessionsExtendEditEdge || !extensionRef.current))return "請先選取可延伸的遮罩。";
    if(id==="lock" && !snapshot.controls.lock_region)return "請先選取可鎖定的遮罩。";
    if((id==="remove_fragment" || id==="fill_hole") && qa.current && (qa.current.action!==id || !qa.canRepair))return "目前問題不支援這項修補。";
    if(!isEdge(id) && id!=="lock" && !qa.supported)return "主機不支援品質檢查。";
  }
  function runAction(id:Action,coordinate?:number){
    if(actionReason(id))return;
    setActionsOpen(false);
    if(isEdge(id)){
      if(coordinate!==undefined)void extensionRef.current?.(id,coordinate);
    }else if(id==="lock")setTool("lock-region");
    else{
      jump("check");
      if(!qa.current)return;
      if(id==="focus")qa.select(qa.current);
      else if(qa.current.action===id)void qa.preview();
    }
  }
  const cutoutCandidateNumber = selectedCandidate && snapshot ? snapshot.candidates.indexOf(selectedCandidate) + 1 : null;
  const maskUrl = useAssetUrl(client, viewerMaskToken, showAssetError);
  const lockedForegroundUrl = useAssetUrl(
    client,
    snapshot?.assets.locked_foreground,
    showAssetError,
  );
  const lockedBackgroundUrl = useAssetUrl(
    client,
    snapshot?.assets.locked_background,
    showAssetError,
  );
  const disagreementUrl = useAssetUrl(client, snapshot?.assets.disagreement_mask, showAssetError);
  const cropEdgeRiskUrl = useAssetUrl(client, snapshot?.assets.crop_edge_risk_mask, showAssetError);

  useEffect(() => {
    let active = true;
    void client
      .engineHealth()
      .then((health) => {
        if (!active) return;
        setEngine(health.ready ? "ready" : "engine_unavailable");
        setBackendName(health.backend?.name ?? null); setWorkbench(health.workbench??[]);
        if (!health.ready) setUiError(`標註引擎尚未就緒：${health.setup_state}`);
      })
      .catch(() => {
        if (!active) return;
        setEngine("engine_unavailable");
        setUiError("無法連上標註引擎。");
      });
    return () => {
      active = false;
    };
  }, [client, setEngine, setUiError]);

  useEffect(() => {
    const sessionId = snapshot?.protocol_session_id;
    const job = snapshot?.job;
    if (!sessionId || job?.status !== "running" || !job.job_id) return;
    let cancelled = false;
    const tick = () => {
      void client.sessionsGet(sessionId).then((snap) => {
        if (cancelled) return;
        const latest = useViewStore.getState().snapshot;
        if (!latest || latest.protocol_session_id !== sessionId) return;
        if (snap.revision < latest.revision) return;
        applySnapshot(snap);
      });
    };
    const id = window.setInterval(tick, 250);
    return () => {
      cancelled = true;
      window.clearInterval(id);
    };
  }, [applySnapshot, client, snapshot?.job?.job_id, snapshot?.job?.status, snapshot?.protocol_session_id]);

  // A pending move is an explicit action on one prompt in one session.  Do
  // not let a later selection, tool change, or image inherit that action.
  useEffect(() => {
    if (promptMove && (
      tool !== "prompt-select" ||
      selectedPromptId !== promptMove.pointId ||
      snapshot?.protocol_session_id !== promptMove.sessionId
    )) setPromptMove(null);
  }, [promptMove, selectedPromptId, snapshot?.protocol_session_id, tool]);

  function withSnap(work: (current: Snapshot) => Promise<Snapshot>, restoreCheckpoint = false) {
    const requested = useViewStore.getState().snapshot;
    if (engine !== "ready" || !requested || folderActionRef.current === "dataset" || resolvingNavigationRef.current || returningAnnotation.current) return Promise.resolve();
    const epoch = navigationEpoch.current;
    const sessionId = requested.protocol_session_id;
    const run = async () => {
      const current = useViewStore.getState().snapshot;
      if (
        epoch !== navigationEpoch.current ||
        current?.protocol_session_id !== sessionId
      ) {
        return;
      }
      try {
        setUiError(null);
        const snap = await work(current);
        const latest = useViewStore.getState().snapshot;
        if (
          epoch !== navigationEpoch.current ||
          latest?.protocol_session_id !== sessionId ||
          snap.protocol_session_id !== sessionId ||
          (snap.revision < latest.revision && !(restoreCheckpoint && latest.revision === current.revision))
        ) {
          return;
        }
        applySnapshot(snap);
        if (snap.prototype?.note) setRoiNote(snap.prototype.note);
        setUiError(snap.last_error ? operatorMessage(snap.last_error) : null);
      } catch (error) {
        if (epoch === navigationEpoch.current) setUiError(operatorMessage(error));
      }
    };
    const queued = mutationQueue.current.then(run, run);
    mutationQueue.current = queued.catch(() => undefined);
    return queued;
  }

  function stepHistory(direction: "can_undo" | "can_redo") {
    if (savingMaskRef.current || !canStepHistory(useViewStore.getState().snapshot, direction)) return;
    void withSnap((current) => {
      // Earlier queued edits can exhaust the history before this request runs.
      if (!canStepHistory(current, direction)) return Promise.resolve(current);
      const { protocol_session_id: id, revision } = current;
      return direction === "can_undo"
        ? client.sessionsUndo(id, revision)
        : client.sessionsRedo?.(id, revision) ?? Promise.resolve(current);
    }, true);
  }

  async function loadNextDatasetPage(): Promise<DatasetItemSummary[]> {
    if (pageRequest.current) return pageRequest.current;
    const state = useViewStore.getState();
    const datasetId = state.datasetId;
    const cursor = pageCursor.current;
    if (!datasetId || !cursor) return [];

    const requestEpoch = datasetEpoch.current;
    setDatasetPageError(null);
    setLoadingItems(true);
    const request = (async () => {
      try {
        const page = await client.datasetsListItems(datasetId, cursor);
        const latest = useViewStore.getState();
        if (requestEpoch !== datasetEpoch.current || latest.datasetId !== datasetId) return [];
        if (page.next_cursor === cursor) throw new Error("dataset cursor did not advance");
        pageCursor.current = page.next_cursor;
        setNextCursor(page.next_cursor);
        latest.appendDatasetItems(page.items.map(item=>({
          ...item, status:statusByItem.current.get(item.item_id) ?? item.status,
        })));
        return page.items;
      } catch (error) {
        if (requestEpoch === datasetEpoch.current) setDatasetPageError(operatorMessage(error));
        return [];
      } finally {
        if (requestEpoch === datasetEpoch.current) setLoadingItems(false);
      }
    })();
    pageRequest.current = request;
    const result = await request;
    if (pageRequest.current === request) pageRequest.current = null;
    return result;
  }

  async function loadAllDatasetPages(): Promise<void> {
    const requestEpoch = datasetEpoch.current;
    const seen = new Set<string>();
    while (pageCursor.current && requestEpoch === datasetEpoch.current) {
      if (seen.has(pageCursor.current)) { setDatasetPageError("資料游標重複，請重新載入資料夾。"); return; }
      seen.add(pageCursor.current);
      const cursorBefore = pageCursor.current;
      await loadNextDatasetPage();
      if (pageCursor.current === cursorBefore) return;
    }
  }

  async function refreshDatasetWorkStatus(
    datasetId: string | null,
    requestEpoch = datasetEpoch.current,
  ): Promise<void> {
    if (!datasetId || !client.datasetsWorkStatus) return;
    const sequence=++statusSequence.current;
    try {
      const status = await client.datasetsWorkStatus(datasetId);
      const latest = useViewStore.getState();
      if (requestEpoch !== datasetEpoch.current || latest.datasetId !== datasetId) return;
      if(sequence!==statusSequence.current || status.dataset_id!==datasetId)return;
      statusByItem.current=new Map(status.items.map(item=>[item.item_id,item.status]));
      latest.refreshDatasetItemStatuses(status.items);
      setDatasetWorkCounts(status.counts);
      setDatasetPageError(null);
    } catch (error) {
      if (
        requestEpoch === datasetEpoch.current &&
        useViewStore.getState().datasetId === datasetId
      ) {
        setDatasetPageError(operatorMessage(error));
      }
    }
  }

  function openDataset() {
    if (folderActionRef.current || savingMaskRef.current || resolvingNavigationRef.current || annotationHandoff.current) return;
    const current = useViewStore.getState().snapshot;
    if (isNativeAppJobActive(current?.job?.status)) return;
    if (current?.draft?.dirty) {
      setDirtyNavigation({ kind: "dataset" });
      return;
    }
    void selectDataset(false);
  }

  function beginFolderAction(kind: "dataset" | "output"): boolean {
    if (folderActionRef.current) return false;
    folderActionRef.current = kind;
    setFolderAction(kind);
    setFolderNotice(null);
    setUiError(null);
    return true;
  }

  function finishFolderAction() {
    folderActionRef.current = null;
    setFolderAction(null);
  }

  function handleFolderError(error: unknown, kind: "dataset" | "output") {
    const message = error instanceof Error ? error.message : String(error);
    if (
      /folder (?:access|selection) (?:was )?cancel(?:led|ed)|no folder (?:was )?selected|沒有選擇資料夾/i.test(message) ||
      /(?:"code"\s*:\s*"cancel(?:led|ed)"|^cancel(?:led|ed)(?:\s*:|$))/i.test(message)
    ) {
      setFolderNotice(kind === "dataset" ? "已取消選夾，保留目前的工作。" : "已取消選夾，保留原有的儲存設定。");
    } else {
      setUiError(operatorMessage(error));
    }
  }

  function runSamBox(roi: number[]) {
    const current = useViewStore.getState().snapshot;
    if (!current?.controls.roi) return;
    if (labelChoice?.sessionId === current.protocol_session_id) {
      if (annotationHandoff.current?.sessionId === current.protocol_session_id) {
        if (!labelChoice.importing) {
          setUiError(null);
          setLabelChoice({ ...labelChoice, pendingRoi: [roi[0], roi[1], roi[2], roi[3]] });
        }
      } else {
        setUiError("請先選擇要編輯的標註類別，再使用 SAM 框選。");
      }
      return;
    }
    const classId = current.class_id || useViewStore.getState().items.find(
      (item) => item.item_id === useViewStore.getState().currentItemId,
    )?.class_id || DEFAULT_CLASS_ID;
    setComputePhase("locking-sam");
    void withSnap((current) =>
      client.sessionsLockRoi(
        current.protocol_session_id,
        current.revision,
        classId,
        roi,
        useViewStore.getState().outputGrantId,
      ),
    )
      .then(() => {
        const latest = useViewStore.getState();
        const locked = latest.snapshot;
        if (!locked || locked.protocol_session_id !== current.protocol_session_id || locked.revision <= current.revision) return;
        if (latest.viewIntent !== "free") frameLockedRoi(locked.user_roi_full);
        if (annotationHandoff.current && locked.controls.refine) {
          annotationHandoff.current.samStarted = true;
          setTool("point");
        }
        setRoiNote(null);
        if (
          locked &&
          (locked.candidates?.length ?? 0) === 0 &&
          locked.workflow_state !== "MANUAL_EMPTY" &&
          locked.job?.status !== "failed"
        ) {
          return withSnap((current) =>
            client.sessionsPropose(current.protocol_session_id, current.revision),
          );
        }
        return undefined;
      })
      .finally(() => setComputePhase("idle"));
  }

  const returnButton = useRef<HTMLButtonElement>(null);
  const fromViewer = annotationHandoff.current?.viewer === true;
  const singleImageTools = !activeAnnotation || fromViewer;
  const fromBox = annotationHandoff.current?.boxPrompt === true;
  const returnTarget = fromViewer ? "CV Image Viewer" : "Annotation";
  useEffect(() => {
    const task = annotationHandoff.current;
    if (!task?.prompt || !activeAnnotation || engine !== "ready" || folderAction || labelChoice ||
        snapshot?.protocol_session_id !== task.sessionId || !snapshot.controls.roi ||
        isNativeAppJobActive(snapshot.job?.status)) return;
    const roi = task.prompt;
    task.prompt = null;
    // Never re-prompt after edits, job polling, re-renders or an engine restart.
    if (snapshot.selected_candidate_id === task.originalCandidate) runSamBox(roi);
  }, [activeAnnotation, engine, folderAction, labelChoice, snapshot]);

  async function openFromAnnotation(task: AnnotationHandoffTask) {
    const reply = (ok: boolean, error?: string) => window.parent.postMessage({
      type: "NATIVEAPP_SEGMENTATION_TASK_READY", taskId: task.taskId, ok, ...(error ? { error } : {}),
    }, "*");
    if (
      !client.openAnnotationHandoff || annotationHandoff.current || nativeAppCloseStatus.current.busy
      || nativeAppCloseStatus.current.draftDirty || !beginFolderAction("dataset")
    ) {
      reply(false, "請先保存目前的 Segmentation 工作，再重新送出影像。");
      return;
    }
    try {
      await mutationQueue.current;
      const previous = useViewStore.getState();
      if (previous.snapshot?.draft?.dirty || isNativeAppJobActive(previous.snapshot?.job?.status)) {
        throw new Error("請先保存目前的 Segmentation 工作，再重新送出影像。");
      }
      const opened = await client.openAnnotationHandoff(task);
      const restore = () => {
        if (task.originApp === "cv-image-viewer") {
          setAllTools(allTools);
          setPinned(pinned);
          setInspectorCollapsed(inspectorCollapsed);
        }
        ++navigationEpoch.current;
        ++datasetEpoch.current;
        pageRequest.current = null;
        pageCursor.current = nextCursor;
        setNextCursor(nextCursor);
        setDatasetDisplayName(datasetDisplayName);
        setDatasetWorkCounts(datasetWorkCounts);
        setDatasetPageError(datasetPageError);
        setItemSearch(itemSearch);
        setStatusFilter(statusFilter);
        setRoiNote(roiNote);
        setLabelChoice(null);
        setLabelmePreview(labelmePreview);
        setLabelmeCleanupAcknowledged(labelmeCleanupAcknowledged);
        setLabelmePreviewCandidate(labelmePreviewCandidate);
        useViewStore.setState({
          snapshot: previous.snapshot, grantId: previous.grantId, datasetId: previous.datasetId,
          datasetItemCount: previous.datasetItemCount, items: previous.items, currentItemId: previous.currentItemId,
          selectedPromptId: previous.selectedPromptId, engine: previous.engine, viewport: previous.viewport,
          viewIntent: previous.viewIntent, tool: previous.tool,
        });
      };
      const prompt = handoffPrompt(task);
      annotationHandoff.current = {
        taskId: task.taskId, sessionId: opened.snapshot.protocol_session_id,
        originalCandidate: opened.snapshot.selected_candidate_id ?? null, samStarted: false, restore,
        viewer: task.originApp === "cv-image-viewer", prompt, boxPrompt: !!prompt,
      };
      ++navigationEpoch.current;
      ++datasetEpoch.current;
      pageRequest.current = null;
      pageCursor.current = null;
      setNextCursor(null);
      setDataset(null, opened.dataset_id, [opened.item], 1);
      beginItem(opened.item.item_id);
      applySnapshot(opened.snapshot);
      setDatasetDisplayName(annotationHandoff.current.viewer ? "CV Image Viewer" : "Annotation 交接");
      setDatasetWorkCounts(null);
      setDatasetPageError(null);
      setLoadingItems(false);
      setItemSearch("");
      setStatusFilter("all");
      setRoiNote(null);
      setSaveNote(null);
      setLabelmePreview(null);
      setLabelmeCleanupAcknowledged(false);
      setLabelmePreviewCandidate(null);
      setLabelChoice(opened.choose_label.length ? {
        sessionId: opened.snapshot.protocol_session_id, document: null, choices: opened.choose_label,
      } : null);
      setTool("roi");
      if (task.originApp === "cv-image-viewer") {
        setInspectorCollapsed(false);
        setPinned(false);
        setAllTools(true);
      }
      setActiveAnnotation(true);
      reply(true);
    } catch (error) {
      const message = operatorMessage(error);
      setUiError(message);
      reply(false, message);
    } finally {
      finishFolderAction();
    }
  }

  function clearReturnWait() {
    if (returnTimer.current !== null) window.clearTimeout(returnTimer.current);
    returnTimer.current = null;
    returningAnnotation.current = false;
    setReturningMask(false);
  }

  async function finishAnnotationHandoff(cancelled: boolean) {
    const task = annotationHandoff.current;
    const current = useViewStore.getState().snapshot;
    if (!task || current?.protocol_session_id !== task.sessionId) return;
    try {
      await client.sessionsClose(current.protocol_session_id, current.revision);
      if (cancelled) window.parent.postMessage({ type: "NATIVEAPP_SEGMENTATION_CANCEL", taskId: task.taskId }, "*");
      annotationHandoff.current = null;
      task.restore();
      setActiveAnnotation(false);
      setSaveNote(cancelled ? "已取消交接。" : "已將遮罩帶回 " + returnTarget + "。");
    } catch (error) {
      setUiError(operatorMessage(error));
    } finally {
      clearReturnWait();
    }
  }

  async function returnToAnnotation() {
    const task = annotationHandoff.current;
    if (!task || !client.annotationHandoffResult || returningAnnotation.current) return;
    returningAnnotation.current = true;
    setReturningMask(true);
    setUiError(null);
    try {
      await mutationQueue.current;
      const current = useViewStore.getState().snapshot;
      if (current?.protocol_session_id !== task.sessionId || !current.assets.mask || !current.selected_candidate_id) {
        throw new Error("請先編修影像遮罩。");
      }
      const result = await client.annotationHandoffResult(task.taskId, task.sessionId, current.revision, current.selected_candidate_id,
        labelmeCleanupAcknowledged && labelmePreviewCandidate === current.selected_candidate_id);
      returnTimer.current = window.setTimeout(() => {
        clearReturnWait();
        setUiError("等候 " + returnTarget + " 回覆逾時。遮罩保留在目前畫面，可以重試。");
      }, 15000);
      window.parent.postMessage({ type: "NATIVEAPP_SEGMENTATION_RETURN", taskId: task.taskId, ...result }, "*");
    } catch (error) {
      const message = operatorMessage(error);
      if (message.includes("清理")) {
        setShowAdvanced(true);
        previewLabelMe();
      }
      setUiError(message);
      clearReturnWait();
    }
  }

  function cancelAnnotationHandoff() {
    const task = annotationHandoff.current;
    const current = useViewStore.getState().snapshot;
    if (!task || returningAnnotation.current || !current || isNativeAppJobActive(current.job.status)) return;
    if ((current.selected_candidate_id ?? null) !== task.originalCandidate && !window.confirm("取消會捨棄這次編修的交接遮罩。要取消嗎？")) return;
    returningAnnotation.current = true;
    setReturningMask(true);
    void finishAnnotationHandoff(true);
  }

  useEffect(() => {
    annotationMessages.current = (event) => {
      if (!isNativeAppParent(event) || !event.data || typeof event.data !== "object") return;
      if (event.data.type === "NATIVEAPP_SEGMENTATION_TASK") {
        const task = annotationHandoffTask(event.data);
        if (task) void openFromAnnotation(task);
        else if (typeof event.data.taskId === "string") window.parent.postMessage({
          type: "NATIVEAPP_SEGMENTATION_TASK_READY", taskId: event.data.taskId, ok: false, error: "無法讀取交接影像。",
        }, "*");
      } else if (
        event.data.type === "NATIVEAPP_SEGMENTATION_RETURN_RESULT"
        && returningAnnotation.current && returnTimer.current !== null && event.data.taskId === annotationHandoff.current?.taskId
      ) {
        window.clearTimeout(returnTimer.current);
        returnTimer.current = null;
        if (event.data.ok === true) void finishAnnotationHandoff(false);
        else {
          clearReturnWait();
          setUiError(typeof event.data.error === "string" ? event.data.error : returnTarget + " 尚未接收遮罩，可以重試。");
        }
      }
    };
  });

  useEffect(() => {
    if (!client.openAnnotationHandoff || !hasNativeAppParent()) return;
    const listen = (event: MessageEvent) => annotationMessages.current(event);
    window.addEventListener("message", listen);
    window.parent.postMessage({ type: "NATIVEAPP_SEGMENTATION_READY" }, "*");
    return () => {
      window.removeEventListener("message", listen);
      if (returnTimer.current !== null) window.clearTimeout(returnTimer.current);
    };
  }, [client]);

  function confirmWorkspaceChange(){
    return !(batchBusy || temporary) || window.confirm("更換資料夾會停止批次並清除未採用的建議。要繼續嗎？");
  }
  async function releaseWorkspace(){
    if(workspaceUsed.current && activeDatasetId && client.workspace){
      await client.workspace(activeDatasetId,{op:"close"});
    }
    workspaceUsed.current=false;
    setTemporary(false);
    setBatchBusy(false);
    setExploring(false);
  }

  const sourceGrant = useViewStore(s => s.grantId);
  const datasetView = useViewStore(s => s.viewport);
  const bookmarkIndex = items.findIndex(item => item.item_id === currentItemId);
  useDatasetPosition(hasNativeAppParent() && !annotationHandoff.current ? sourceGrant : null,
    bookmarkIndex >= 0 && snapshot ? {
      item: currentItemId!, name: items[bookmarkIndex].display_name, index: bookmarkIndex + 1,
      total: datasetItemCount ?? items.length, done: progress.accepted + progress.review,
      tool, view: {zoom:datasetView.zoom, panX:datasetView.panX, panY:datasetView.panY},
    } : null);
  useDatasetCenter(hasNativeAppParent() && window.location.hash !== "#cv-review" && !activeAnnotation, value => {
    if (annotationHandoff.current || savingMaskRef.current || resolvingNavigationRef.current ||
        snapshot?.draft?.dirty || isNativeAppJobActive(snapshot?.job?.status)) {
      setUiError("請先完成交接、儲存草稿或等目前工作結束，再從資料集中心開啟。");
      return;
    }
    if (!value.automatic || !useViewStore.getState().datasetId) void selectDataset(false, value);
  });

  async function selectDataset(discardCurrent: boolean, source?: DatasetOpen) {
    if (!confirmWorkspaceChange()) return;
    if (!beginFolderAction("dataset")) return;
    try {
      const grant = source?.grant ?? await client.pickerOpenFolder("dataset");
      await releaseWorkspace();
      const opened = await client.datasetsOpen(grant.grant_id);
      const listed = await client.datasetsListItems(opened.dataset_id);
      const wanted = source?.position.item;
      while (wanted && listed.next_cursor && !listed.items.some(i => i.item_id === wanted)) {
        const page = await client.datasetsListItems(opened.dataset_id, listed.next_cursor);
        if (page.next_cursor === listed.next_cursor) break;
        listed.items.push(...page.items);
        listed.next_cursor = page.next_cursor;
      }
      await mutationQueue.current;
      const state = useViewStore.getState();
      const current = state.snapshot;
      if (current && discardCurrent) await discardDraft();
      if (current) await client.sessionsClose(current.protocol_session_id, current.revision);
      ++navigationEpoch.current;
      ++datasetEpoch.current;
      pageRequest.current = null;
      pageCursor.current = listed.next_cursor;
      setNextCursor(listed.next_cursor);
      setLoadingItems(false);
      setDatasetPageError(null);
      statusByItem.current.clear();
      setDataset(grant.grant_id, opened.dataset_id, listed.items, opened.item_count);
      setDatasetDisplayName(grant.display_name);
      setDatasetWorkCounts(null);
      setItemSearch("");
      setStatusFilter("all");
      setSaveNote(null);
      setRoiNote(null);
      const first = listed.items.find(item=>item.thumbnail_token!==null) ?? listed.items[0];
      if (state.outputGrantId) await refreshDatasetWorkStatus(opened.dataset_id);
      const target = listed.items.find(i=>i.item_id===wanted) ?? first;
      if (target && useViewStore.getState().datasetId === opened.dataset_id) {
        const openedItem = openItem(target.item_id, undefined, true);
        if (!source) return;
        await openedItem;
        if (source && target.item_id === wanted && useViewStore.getState().currentItemId === wanted) {
          const {view,tool:previous} = source.position;
          if (view && [view.zoom,view.panX,view.panY].every(Number.isFinite) && view.zoom>0) {
            useViewStore.getState().setViewport({zoom:view.zoom,panX:view.panX,panY:view.panY,dpr:1});
          }
          if (previous && ["roi","edit-region","point","point-remove","prompt-select","brush","erase","lock-region","pan"].includes(previous))
            setTool(previous as typeof tool);
        } else if (wanted) setRoiNote("上次的影像已移除，已開啟第一張。");
      }
    } catch (error) {
      handleFolderError(error, "dataset");
    } finally {
      finishFolderAction();
    }
  }

  async function chooseOutputFolder(): Promise<boolean> {
    if (annotationHandoff.current || !confirmWorkspaceChange() || !beginFolderAction("output")) return false;
    try {
      const grant = await client.pickerOpenFolder("output");
      await releaseWorkspace();
      ++filterEpoch.current;
      statusByItem.current.clear();
      setOutputGrant(grant.grant_id, grant.display_name);
      setDatasetWorkCounts(null);
      const before = useViewStore.getState();
      await refreshDatasetWorkStatus(before.datasetId);
      const current = useViewStore.getState();
      const status = current.items.find((item) => item.item_id === current.currentItemId)?.status;
      if (
        !savingMaskRef.current && current.currentItemId &&
        current.snapshot?.workflow_state === "IMAGE_OPEN" &&
        current.snapshot.protocol_session_id === before.snapshot?.protocol_session_id &&
        !current.snapshot.draft?.dirty &&
        (status === "accepted" || status === "needs-review" || current.snapshot.assets.mask)
      ) await openItem(current.currentItemId, undefined, true);
      return true;
    } catch (error) {
      handleFolderError(error, "output");
      return false;
    } finally {
      finishFolderAction();
    }
  }

  async function ensureOutputGrant(): Promise<string | null> {
    const existing = useViewStore.getState().outputGrantId;
    if (existing) return existing;
    const picked = await chooseOutputFolder();
    if (!picked) return null;
    return useViewStore.getState().outputGrantId;
  }

  function frameLockedRoi(roi: number[] | null | undefined) {
    if (!roi || roi.length !== 4) return;
    frameRoi([roi[0], roi[1], roi[2], roi[3]]);
  }

  async function openFromExplorer(row:ExplorerRow,issue?:QaIssue,resultId?:string){
    await mutationQueue.current;
    const state=useViewStore.getState();
    if(state.datasetId!==activeDatasetId || savingMaskRef.current || folderActionRef.current || resolvingNavigationRef.current)return;
    state.appendDatasetItems([row]);
    if(row.status)state.refreshDatasetItemStatuses([{item_id:row.item_id,status:row.status}]);
    setExploring(false);
    if(state.currentItemId!==row.item_id || !state.snapshot){
      if(state.snapshot?.draft?.dirty){
        setDirtyNavigation({kind:"item",itemId:row.item_id,explorer:{issue,resultId}});
        return;
      }
      await openItem(row.item_id);
    }
    await finishExplorerOpen(row.item_id,{issue,resultId});
  }

  async function finishExplorerOpen(itemId:string,action:{issue?:QaIssue;resultId?:string}){
    const {snapshot:current,datasetId,currentItemId:opened}=useViewStore.getState();
    if(!current || !datasetId || datasetId!==activeDatasetId || opened!==itemId)return;
    if(action.resultId){
      if(current.workflow_state!=="IMAGE_OPEN" || current.draft?.dirty || current.assets.mask || current.draft?.resumable){
        setUiError("已有標註或草稿，無法帶入候選。請先檢查目前成果。");
        return;
      }
      await withSnap(async snap=>{
        const next=await client.workspace!<Snapshot>(datasetId,{op:"adopt",item_id:itemId,result_id:action.resultId,
          session_id:snap.protocol_session_id,base_revision:snap.revision});
        if(useViewStore.getState().snapshot?.protocol_session_id===snap.protocol_session_id){
          setTool("brush");
          setRoiNote("已另存為手修草稿，尚未接受。需要 SAM 時請重新框選。");
        }
        return next;
      });
    }else if(action.issue){
      setLocate({session:current.protocol_session_id,issue:action.issue});
      jump("check");
      qa.refresh();
    }
  }

  async function openItem(
    itemId: string,
    carriedRoi?: { roi: number[]; classId: string },
    bypassDirtyGuard = false,
  ) {
    if (annotationHandoff.current) return;
    const ds = useViewStore.getState().datasetId;
    if (!ds || (!bypassDirtyGuard && (folderActionRef.current || savingMaskRef.current || resolvingNavigationRef.current))) return;
    const current = useViewStore.getState().snapshot;
    if (!bypassDirtyGuard && current?.draft?.dirty) {
      setDirtyNavigation({ kind: "item", itemId, carriedRoi });
      return;
    }
    const epoch = ++navigationEpoch.current;
    mutationQueue.current = Promise.resolve();
    beginItem(itemId);
    setSaveNote(null);
    setRoiNote(null);
    try {
      setUiError(null);
      if (current) {
        await client.sessionsClose(current.protocol_session_id, current.revision);
        if (epoch !== navigationEpoch.current) return;
      }
      const listedAsDraft = useViewStore.getState().items.find((item) => item.item_id === itemId)?.status === "draft";
      const listedStatus = useViewStore.getState().items.find(item=>item.item_id===itemId)?.status;
      const useDino = useViewStore.getState().dinoPrototype && !listedAsDraft &&
        listedStatus !== "needs-review" && listedStatus !== "accepted";
      if (useDino) setComputePhase("matching-dino");
      let snap = await client.sessionsCreate(ds, itemId, useDino);
      if (epoch !== navigationEpoch.current) return;
      if ((snap.draft?.resumable && snap.draft.state === "available") || listedAsDraft) {
        try {
          if (!client.draftsLoad) throw new Error("無法恢復草稿；請先備份並檢查資料後重試。");
          const restored = await client.draftsLoad(ds, itemId, undefined, snap.protocol_session_id);
          const restoredSnapshot = restored.snapshot as Snapshot | undefined;
          const restoredDraft = restored.draft as { checkpoint?: { version?: unknown } } | undefined;
          if (!restoredSnapshot || restoredSnapshot.protocol_session_id !== snap.protocol_session_id || restoredDraft?.checkpoint?.version !== 4) {
            throw new Error("草稿恢復失敗；請先備份並檢查資料後重試。");
          }
          if (epoch !== navigationEpoch.current) return;
          snap = restoredSnapshot;
          setRoiNote("已恢復先前儲存的草稿。");
        } catch (error) {
          // Do not expose a blank editable session when a checkpoint could
          // not be verified and restored. Closing may autosave a partially
          // restored session, so leave it isolated until the host stops.
          throw new Error(`無法恢復草稿。請先備份草稿並檢查原始影像後重試。${operatorMessage(error)}`);
        }
      }
      applySnapshot(snap);
      setUiError(snap.last_error ? operatorMessage(snap.last_error) : null);
      if (snap.prototype?.note) setRoiNote(snap.prototype.note);
      if (snap.prototype?.matched && snap.user_roi_full) {
        frameLockedRoi(snap.user_roi_full);
        setComputePhase("idle");
        return;
      }
      setComputePhase("idle");
      if (snap.draft?.resumable && snap.draft.state === "saved") return;
      if (useDino || !carriedRoi || snap.persist?.kind) return;
      const outputGrant = useViewStore.getState().outputGrantId;
      try {
        setComputePhase("locking-sam");
        const locked = await client.sessionsLockRoi(
          snap.protocol_session_id,
          snap.revision,
          carriedRoi.classId,
          carriedRoi.roi,
          outputGrant,
        );
        if (epoch !== navigationEpoch.current) return;
        if (locked.protocol_session_id !== snap.protocol_session_id) return;
        applySnapshot(locked);
        frameLockedRoi(locked.user_roi_full);
        setRoiNote("已沿用上一張的框。");
        setUiError(locked.last_error ? operatorMessage(locked.last_error) : null);
      } catch (error) {
        if (epoch === navigationEpoch.current) {
          setRoiNote(null);
          setUiError(operatorMessage(error));
        }
      }
    } catch (error) {
      if (epoch === navigationEpoch.current) setUiError(operatorMessage(error));
    } finally {
      if (epoch === navigationEpoch.current) setComputePhase("idle");
    }
  }

  async function openNextItem(queue:Queue = "unfinished") {
    if (advancingItemRef.current || annotationHandoff.current || dirtyNavigation || folderActionRef.current) return;
    advancingItemRef.current = true;
    const epoch = navigationEpoch.current;
    const filter = filterEpoch.current;
    const seen = new Set<string>();
    setEndNotice("");
    setAdvancingItem(true);
    try {
      while (epoch === navigationEpoch.current && filter === filterEpoch.current) {
        // A just-finished stroke may still be queued. Only its reply tells us
        // whether the dirty-draft prompt is needed or which ROI can be reused.
        const pending = mutationQueue.current;
        await pending;
        if (pending !== mutationQueue.current) continue;
        if (epoch !== navigationEpoch.current || filter !== filterEpoch.current) return;
        const state = useViewStore.getState();
        const next = nextItem(state.items,state.currentItemId,itemSearch,statusFilter,queue);
        if (next) {
          const roi = state.snapshot?.user_roi_full;
          const carried = queue === "unfinished" && !state.dinoPrototype && state.reuseLastRoi &&
            roi?.length === 4 && roi.every(Number.isInteger)
              ? {roi:[...roi],classId:state.snapshot?.class_id || next.class_id || currentItem?.class_id || DEFAULT_CLASS_ID}
              : undefined;
          await openItem(next.item_id, carried);
          return;
        }
        const cursor = pageCursor.current;
        if (!cursor) {
          setEndNotice(queue === "review" ? "已到末尾，沒有符合篩選的待複核影像。" : "已到末尾，沒有符合篩選的未完成影像。");
          return;
        }
        if (seen.has(cursor)) {setDatasetPageError("資料游標重複，請重新載入資料夾。");return;}
        seen.add(cursor);
        await loadNextDatasetPage();
        if (pageCursor.current === cursor) return;
      }
    } finally {
      advancingItemRef.current = false;
      setAdvancingItem(false);
    }
  }

  async function discardDraft() {
    const { datasetId, currentItemId, snapshot: current } = useViewStore.getState();
    if (!client.draftsDiscard || !datasetId || !currentItemId) {
      throw new Error("無法捨棄草稿，請保留目前工作並再試一次。");
    }
    await client.draftsDiscard(datasetId, currentItemId, current?.draft?.draft_id);
  }

  async function resolveDirtyNavigation(action: "save" | "discard" | "cancel") {
    const pending = dirtyNavigation;
    if (!pending || resolvingNavigationRef.current) return;
    if (action === "cancel") {
      setDirtyNavigation(null);
      return;
    }
    resolvingNavigationRef.current = true;
    setResolvingNavigation(true);
    try {
      await mutationQueue.current;
      setUiError(null);
      if (action === "save") {
        const current = useViewStore.getState().snapshot;
        if (!current || !client.draftsFlush) throw new Error("無法儲存草稿，請保留目前工作並再試一次。");
        const flushed = await client.draftsFlush(current.protocol_session_id, current.revision);
        if (flushed.draft?.state !== "saved" || flushed.draft.dirty) {
          throw new Error("草稿尚未儲存，請再試一次。");
        }
        applySnapshot(flushed);
      }
      if (pending.kind === "dataset") {
        setDirtyNavigation(null);
        await selectDataset(action === "discard");
      } else {
        if (action === "discard") await discardDraft();
        setDirtyNavigation(null);
        await openItem(pending.itemId, pending.carriedRoi, true);
        if(pending.explorer){
          resolvingNavigationRef.current=false;
          await finishExplorerOpen(pending.itemId,pending.explorer);
        }
      }
    } catch (error) {
      setUiError(operatorMessage(error));
    } finally {
      resolvingNavigationRef.current = false;
      setResolvingNavigation(false);
    }
  }

  function persistCurrent(action: "accept" | "review", advance = false) {
    if (annotationHandoff.current) return;
    const ready = useViewStore.getState().snapshot;
    const control = action === "accept" ? "accept" : "needs_review";
    if (!ready?.controls[control] || savingMaskRef.current || folderActionRef.current || resolvingNavigationRef.current) return;
    if (action === "accept") {
      if(qa.result?.blocking){setUiError("目前遮罩有阻擋儲存的問題，請先檢查。");return;}
      const key = warningReviewKey(ready, selectedWarnings(ready));
      if (key !== null && confirmedWarnings !== key) {
        setUiError("請檢查目前的遮罩並確認提醒，或按「擴大框」重新產生遮罩。");
        return;
      }
    }
    savingMaskRef.current = true;
    setSavingMask(true);
    const run = async () => {
      try {
        const grant = await ensureOutputGrant();
        if (!grant) return false;
        const current = useViewStore.getState().snapshot;
        if (!current?.controls[control] || current.protocol_session_id !== ready.protocol_session_id) return false;
        const fit = action === "accept" && useViewStore.getState().dinoPrototype;
        if (fit) setComputePhase("fitting-dino");
        await withSnap((session) => {
          if (action === "review") {
            return client.sessionsNeedsReview(session.protocol_session_id, session.revision, reviewReason.trim() || "needs review", grant);
          }
          if (session.revision !== ready.revision || session.selected_candidate_id !== ready.selected_candidate_id) {
            throw new Error("目前的遮罩已變更，請檢查後再儲存。");
          }
          const warnings = selectedWarnings(session);
          const key = warningReviewKey(session, warnings);
          if (key !== null && confirmedWarnings !== key) {
            throw new Error("請檢查目前的遮罩並確認提醒，或按「擴大框」重新產生遮罩。");
          }
          return client.sessionsAccept(session.protocol_session_id, session.revision, warnings.map(({ code }) => code), grant, fit);
        });
        const saved = useViewStore.getState().snapshot;
        const accepted = action === "accept";
        if (
          saved?.protocol_session_id !== current.protocol_session_id ||
          saved.workflow_state !== (accepted ? "ACCEPTED" : "NEEDS_REVIEW") ||
          saved.persist?.kind !== (accepted ? "accepted" : "needs_review") ||
          saved.persist.training_eligible !== accepted
        ) return false;
        await refreshDatasetWorkStatus(useViewStore.getState().datasetId);
        const folder = useViewStore.getState().outputDisplayName;
        setSaveNote(accepted
          ? folder ? `已儲存到 ${folder}` : "已儲存遮罩。"
          : "待複核資料已儲存，未納入訓練。");
        return true;
      } finally {
        savingMaskRef.current = false;
        setSavingMask(false);
        setComputePhase("idle");
      }
    };
    void run().then((saved) => {
      if (saved && advance) void openNextItem();
    }).catch((error) => setUiError(operatorMessage(error)));
  }

  function acceptCurrent(advance = false) {
    persistCurrent("accept", advance);
  }

  function needsReviewCurrent() {
    persistCurrent("review");
  }

  function previewLabelMe() {
    const current = useViewStore.getState().snapshot;
    if (!current || !client.labelmePreview) return;
    const request=++labelSequence.current;
    const valid=()=>labelSequence.current===request && identity===reviewIdentity(useViewStore.getState());
    setLabelmeCleanupAcknowledged(false);setLabelmePreview(null);
    void client.labelmePreview(current.protocol_session_id)
      .then((preview) => {
        if(!valid())return;
        setLabelmePreview(preview);
        setLabelmeCleanupAcknowledged(false);
        setLabelmePreviewCandidate(current.selected_candidate_id ?? null);
      })
      .catch((error) => {if(valid())setUiError(operatorMessage(error));});
  }

  async function exportLabelMe(reviewPackage = false) {
    const current = useViewStore.getState().snapshot;
    if (!singleImageTools || !current || !client.labelmeExport || labelmeBlocked || returningAnnotation.current) return;
    const sequence=labelSequence.current;
    let grant: string | null;
    if (fromViewer) {
      // Pick a one-off destination. Never reuse or replace an open project's output.
      if (!client.pickExportFolder || !beginFolderAction("output")) return;
      try { grant = (await client.pickExportFolder()).grant_id; }
      catch (error) { handleFolderError(error, "output"); return; }
      finally { finishFolderAction(); }
      if (annotationHandoff.current?.sessionId !== current.protocol_session_id) return;
    } else grant = await ensureOutputGrant();
    if (!grant) return;
    if(sequence!==labelSequence.current || identity!==reviewIdentity(useViewStore.getState())){
      const latest=useViewStore.getState().snapshot;
      if(labelmeCleanupAcknowledged || latest?.protocol_session_id!==current.protocol_session_id ||
        latest.revision!==current.revision || latest.selected_candidate_id!==current.selected_candidate_id){
        setUiError("影像或授權已變更，請重新預覽清理差異。");return;
      }
    }
    setUiError(null);
    setSaveNote(null);
    try {
      const result = await client.labelmeExport(current.protocol_session_id, grant, labelmeCleanupAcknowledged, reviewPackage);
      setSaveNote(reviewPackage ? `已匯出資料夾「${String(result.package)}」。可在 Annotation 或 CV Image Viewer 開啟。` : `LabelMe JSON 已輸出：${String(result.path ?? "完成")}`);
    } catch (error) {
      setUiError(operatorMessage(error));
    }
  }

  async function importLabelMe(document: Record<string, unknown> | null, selectedLabel?: string) {
    const current = useViewStore.getState().snapshot;
    if (!current || !client.labelmeImport || returningAnnotation.current) return;
    const previousChoice = labelChoice?.sessionId === current.protocol_session_id ? labelChoice : null;
    if (previousChoice?.importing) return;
    if (previousChoice) setLabelChoice({ ...previousChoice, importing: true });
    setUiError(null);
    try {
      const result = await client.labelmeImport(
        current.protocol_session_id,
        document,
        undefined,
        labelmeReplaceDraft ? "replace" : undefined,
        true, selectedLabel,
      );
      if (useViewStore.getState().snapshot?.protocol_session_id !== current.protocol_session_id) return;
      if (Array.isArray(result.choose_label)) {
        setLabelChoice({ sessionId: current.protocol_session_id, document, choices: result.choose_label.map(String),
          pendingRoi: previousChoice?.pendingRoi });
        return;
      }
      const imported = result.snapshot as Snapshot | undefined;
      if (!imported || imported.protocol_session_id !== current.protocol_session_id) {
        throw new Error("無法套用標註，請重新選擇類別。");
      }
      const task = annotationHandoff.current;
      if (task?.sessionId === current.protocol_session_id) {
        task.originalCandidate = imported.selected_candidate_id ?? null;
        // Reuse the one-shot handoff prompt only after the chosen class is bound.
        if (previousChoice?.pendingRoi) task.prompt = previousChoice.pendingRoi;
        setTool("roi");
      }
      applySnapshot(imported);
      setLabelChoice(null);
      setSaveNote("LabelMe 標註已匯入為可編輯草稿。");
      setLabelmeReplaceDraft(false);
    } catch (error) {
      if (previousChoice && useViewStore.getState().snapshot?.protocol_session_id === current.protocol_session_id) {
        setLabelChoice(previousChoice);
      }
      setUiError(operatorMessage(error));
    }
  }

  async function importLabelMeFile(file: File | undefined) {
    if (!file) return;
    const session = useViewStore.getState().snapshot?.protocol_session_id;
    try {
      const parsed = JSON.parse(await file.text()) as Record<string, unknown>;
      if (session === useViewStore.getState().snapshot?.protocol_session_id) await importLabelMe(parsed);
    } catch {
      setUiError("無法讀取這份 LabelMe JSON。");
    }
  }

  function expandCurrentRoi(confirmedIdentity?: string) {
    const state = useViewStore.getState();
    const before = state.snapshot;
    if (!before?.controls.roi || before.user_roi_full?.length !== 4) return;
    const key = reviewIdentity(state);
    if (confirmedIdentity && confirmedIdentity !== key) return;
    if (!confirmedIdentity && (before.workflow_state === "LOCAL_EDITING" ||
        before.workflow_state === "REFINED_READY" || before.frozen_regions?.length)) {
      setExpandReview(key);
      return;
    }
    return withSnap(async (current) => {
      if (key !== reviewIdentity(useViewStore.getState()) || !current.controls.roi) {
        throw new Error("遮罩已變更，請重新確認是否要擴大黃框。");
      }
      return client.sessionsExpandRoi(current.protocol_session_id, current.revision);
    });
  }

  async function extendEditEdge(edge: EditCropEdge, coordinate: number): Promise<Rect | null> {
    const before = useViewStore.getState().snapshot;
    const extend = client.sessionsExtendEditEdge;
    if (!before?.controls.extend_edit_edge || !extend) return null;
    await withSnap((current) =>
      current.controls.extend_edit_edge && current.revision === before.revision && current.selected_candidate_id === before.selected_candidate_id
        ? extend(current.protocol_session_id, current.revision, edge, coordinate)
        : Promise.resolve(current),
    );
    const after = useViewStore.getState();
    const current = after.snapshot;
    if (!current || current.protocol_session_id !== before.protocol_session_id || current.revision <= before.revision ||
      current.crop_rect_full?.length !== 4 || current.crop_rect_full[EDIT_CROP_EDGES.indexOf(edge)] !== coordinate) {
      return null;
    }
    setRoiNote("已保留遮罩，請用畫筆補新區域。");
    if (after.tool === "extend-edit-edge") setTool("brush");
    return current.crop_rect_full as Rect;
  }

  function selectCandidate(candidateId: string) {
    return withSnap((current) =>
      client.sessionsSelect(current.protocol_session_id, current.revision, candidateId),
    );
  }

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (annotationHandoff.current?.viewer && (e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") {
        if (e.defaultPrevented || e.isComposing || e.altKey || e.shiftKey) return;
        e.preventDefault();
        if (e.repeat || actionsOpen || cutoutPreviewOpen || localEditor || dirtyNavigation ||
            document.querySelector('dialog[open], [role="dialog"][aria-modal="true"]') ||
            (e.target instanceof Element && e.target.closest("input,textarea,select,[contenteditable=true]"))) return;
        returnButton.current?.click();
        return;
      }
      if (!allowsShortcut(e, false, true) || actionsOpen || cutoutPreviewOpen || expandDialog.current?.open ||
          exploring || localEditor || dirtyNavigation || folderActionRef.current || savingMaskRef.current) return;
      const snap = useViewStore.getState().snapshot;
      if (!snap) return;
      if(e.ctrlKey || e.metaKey){
        if(e.key.toLowerCase()==="k"){e.preventDefault();setActionsOpen(true);}
        return;
      }
      if (isFinalized(snap) && e.key.toLowerCase() !== "n" && e.key !== "Enter") return;
      if (e.key === "1" || e.key === "2" || e.key === "3") {
        const card = Number(e.key) - 1;
        const id = snap.candidates[card]?.candidate_id;
        if (id) void selectCandidate(id);
      } else if (e.key.toLowerCase() === "b" && snap.controls.local_edit) {
        setTool("brush");
      } else if (e.key.toLowerCase() === "e" && snap.controls.local_edit) {
        setTool("erase");
      } else if (e.key === "[" && snap.controls.local_edit) {
        void withSnap((current) =>
          client.sessionsEdit(current.protocol_session_id, current.revision, "shrink"),
        );
      } else if (e.key === "]" && snap.controls.local_edit) {
        void withSnap((current) =>
          client.sessionsEdit(current.protocol_session_id, current.revision, "grow"),
        );
      } else if (e.key.toLowerCase() === "f" && snap.controls.local_edit) {
        void withSnap((current) =>
          client.sessionsEdit(current.protocol_session_id, current.revision, "fill_holes"),
        );
      } else if (e.key.toLowerCase() === "x" && snap.controls.roi && snap.user_roi_full?.length === 4) {
        void expandCurrentRoi();
      } else if (e.key.toLowerCase() === "z" && !e.repeat) {
        stepHistory("can_undo");
      }
      else if (e.key === " ") {
        e.preventDefault();
        if (snap.controls.accept) acceptCurrent(false);
      } else if (e.key === "Enter") {
        e.preventDefault();
        if (snap.controls.accept) acceptCurrent(true);
        else if (snap.controls.next || reopenedMaskStatus) void openNextItem();
      } else if (e.key.toLowerCase() === "n") {
        if (snap.controls.next || reopenedMaskStatus) void openNextItem();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [exploring,localEditor,client, engine, items, filteredItems, currentItemId, outputGrantId, statusFilter, itemSearch, setTool, dirtyNavigation, reopenedMaskStatus, actionsOpen, cutoutPreviewOpen, confirmedWarnings, reviewReason, qa.result?.blocking]);

  const handoffChoice = activeAnnotation && labelChoice && labelChoice.sessionId === snapshot?.protocol_session_id
    ? labelChoice : null;
  const displayedError = uiError ?? (snapshot?.last_error ? operatorMessage(snapshot.last_error) : null);
  const workflow = snapshot?.workflow_state ?? "NONE";
  const displayedCompute = computePhaseFromJob(computePhase, snapshot?.job);
  const historyReady = engine === "ready" && !savingMask && !returningMask && !resolvingNavigation &&
    !folderAction && displayedCompute === "idle";
  const canUndo = historyReady && canStepHistory(snapshot, "can_undo");
  const canRedo = historyReady && canStepHistory(snapshot, "can_redo") && Boolean(client.sessionsRedo);
  nativeAppCloseStatus.current = {
    batchBusy, temporary,
    busy:
      Boolean(folderAction) ||
      savingMask ||
      returningMask ||
      resolvingNavigation ||
      advancingItem ||
      displayedCompute !== "idle" ||
      isNativeAppJobActive(snapshot?.job?.status),
    draftDirty: snapshot?.draft?.dirty === true,
  };

  useEffect(
    () =>
      installNativeAppClosePrompt(
        () => nativeAppCloseStatus.current,
        async () => {
          const current = useViewStore.getState().snapshot;
          if (!current || !client.draftsFlush) return false;
          const flushed = await client.draftsFlush(current.protocol_session_id, current.revision);
          useViewStore.getState().applySnapshot(flushed);
          return flushed.draft?.state === "saved" && flushed.draft.dirty !== true;
        },
      ),
    [client],
  );

  useEffect(() => {
    const session = snapshot?.protocol_session_id ?? null;
    const locked = snapshot?.first_roi_locked_at;
    const base = snapshot?.annotation_elapsed_seconds;
    if (!session || locked == null || snapshot?.timing_measurement_status !== "comparable" || typeof base !== "number" || !Number.isFinite(base)) {
      timerOrigin.current = null;
      setElapsed(null);
      return;
    }
    if (timerOrigin.current?.session !== session) {
      timerOrigin.current = { session, wall: Date.now(), base };
    }
    const tick = () => {
      const origin = timerOrigin.current;
      if (!origin) return;
      setElapsed(origin.base + (Date.now() - origin.wall) / 1000);
    };
    tick();
    const id = window.setInterval(tick, 250);
    return () => window.clearInterval(id);
  }, [snapshot?.protocol_session_id, snapshot?.first_roi_locked_at, snapshot?.timing_measurement_status, snapshot?.annotation_elapsed_seconds]);

  function itemLabel(item: { display_name?: string; image_id?: string; item_id: string }): string {
    if (item.display_name) return item.display_name;
    const id = item.image_id || "";
    const slash = Math.max(id.lastIndexOf("/"), id.lastIndexOf("\\"));
    return (slash >= 0 ? id.slice(slash + 1) : id) || item.item_id;
  }

  return (
    <div
      className="app"
      data-concentrate={concentration}
      data-rail-collapsed={railCollapsed ? "true" : "false"}
      data-inspector-collapsed={inspectorCollapsed ? "true" : "false"}
    >
      <header className="workspace-header">
        <div className="workspace-title">
          <h1>SegVision</h1>
          {import.meta.env.SEGVISION_BUILD_VERSION && (
            <span data-testid="build-version" className="pill">
              版本 {import.meta.env.SEGVISION_BUILD_VERSION}
            </span>
          )}
        <span data-testid="engine-state" data-state={engine} className="pill">
          {engineLabel(engine)}
        </span>
        <span
          data-testid="backend-name"
          data-backend={backendName ?? ""}
          className={backendName === "fake" ? "pill timer-hot" : "pill"}
        >
          {backendLabel(backendName)}
        </span>
        <span data-testid="workflow-state" data-state={workflow} className="pill">
          {reopenedMask === "accepted" ? "已儲存" : reopenedMask === "needs_review" ? "待複核" :
            selectedCandidate && ["PROPOSAL_READY", "REFINED_READY", "LOCAL_EDITING"].includes(workflow)
              ? workflow === "LOCAL_EDITING" ? "修邊中" : "已選遮罩"
              : workflowLabel(workflow)}
        </span>
        <span data-testid="revision" className="pill pill-muted">
          版次 {snapshot?.revision ?? 0}
        </span>
        {snapshot?.job?.job_id ? (
          <span
            data-testid="job-state"
            data-kind={snapshot.job.kind ?? ""}
            data-status={snapshot.job.status ?? ""}
            className={snapshot.job.status === "running" ? "pill timer-hot" : "pill pill-muted"}
          >
            {jobLabel(snapshot.job.kind, snapshot.job.status)}
          </span>
        ) : null}
        {elapsed != null ? (
          <span
            data-testid="roi-timer"
            className={elapsed >= 30 ? "pill timer-hot" : "pill"}
          >
            {elapsed.toFixed(1)}s
          </span>
        ) : null}
        {snapshot?.timing_measurement_status === "not_comparable_clock_discontinuity" ? (
          <span data-testid="roi-timing-unavailable" className="pill timer-hot">計時不可比較</span>
        ) : null}
        <div className="header-right">
          {roiNote ? (
            <span data-testid="roi-reuse-status" className="note-chip">
              {roiNote}
            </span>
          ) : null}
          {saveNote && !displayedError ? (
            <span data-testid="save-note" className="note-chip ok">
              {saveNote}
            </span>
          ) : null}
          {snapshot?.draft?.state ? (
            <span data-testid="draft-status" className={snapshot.draft.dirty ? "note-chip warn" : "note-chip ok"}>
              草稿：{snapshot.draft.state === "saved" ? "已自動儲存" : snapshot.draft.state}
            </span>
          ) : null}
          {engine !== "ready" ? (
            <span className="note-chip" data-testid="engine-banner">
              標註引擎尚未就緒
            </span>
          ) : null}
          <button
            type="button"
            className="btn"
            data-testid="restart-engine"
            disabled={!client.engineRestart || engine === "recovering"}
            onClick={() => {
              if (!client.engineRestart) return;
              setEngine("recovering");
              void client.engineRestart()
                .then(() => client.engineHealth())
                .then((health) => {
                  setEngine(health.ready ? "ready" : "engine_unavailable");
                  setBackendName(health.backend?.name ?? null); setWorkbench(health.workbench??[]);
                  setUiError(
                    health.ready ? null : `標註引擎尚未就緒：${health.setup_state}`,
                  );
                })
                .catch((error) => {
                  setEngine("engine_unavailable");
                  setUiError(operatorMessage(error));
                });
            }}
          >
            重新啟動 MobileSAM 引擎
          </button>
        </div>
        </div>
        <div className="workspace-folders" data-handoff={activeAnnotation} role="group" aria-label={activeAnnotation ? "標註交接" : "工作資料夾"}>
          <div className="workspace-folder">
            <span className="workspace-folder-label">圖片來源</span>
            {datasetDisplayName ? <strong title={datasetDisplayName} data-testid="dataset-folder">{datasetDisplayName}</strong> : null}
            {!activeAnnotation && <button
              type="button"
              className={datasetDisplayName ? "btn header-btn" : "btn header-btn folder-primary"}
              data-testid="open-dataset"
              disabled={Boolean(folderAction) || savingMask || resolvingNavigation || isNativeAppJobActive(snapshot?.job?.status)}
              onClick={openDataset}
            >
              {openingDataset ? "選取圖片資料夾…" : datasetDisplayName ? "更換圖片資料夾" : "開啟圖片資料夾"}
            </button>}
          </div>
          {!activeAnnotation && activeDatasetId && <button type="button" className="btn header-btn" data-testid="open-explorer"
            disabled={!supportsDataset || !!folderAction || savingMask || resolvingNavigation || isNativeAppJobActive(snapshot?.job?.status)}
            title={supportsDataset?"全資料集篩選與批次作業":"目前主機未支援資料集瀏覽器"}
            onClick={()=>{workspaceUsed.current=true;setExploring(true)}}>資料集瀏覽器{batchBusy?" · 批次中":""}</button>}
          {!activeAnnotation && <div className="workspace-folder">
            <span className="workspace-folder-label">遮罩輸出</span>
            {outputDisplayName ? (
              <strong title={outputDisplayName} data-testid="output-grant">{outputDisplayName}</strong>
            ) : (
              <span data-testid="output-missing" className="workspace-folder-placeholder">儲存時再選資料夾</span>
            )}
            <button
              type="button"
              className="btn header-btn"
              data-testid="choose-output"
              disabled={Boolean(folderAction) || savingMask || resolvingNavigation}
              onClick={() => void chooseOutputFolder()}
            >
              {folderAction === "output" ? "選取儲存資料夾…" : outputGrantId ? "更改儲存資料夾" : "設定儲存資料夾"}
            </button>
          </div>}
            {singleImageTools && (!fromViewer || client.pickExportFolder) && snapshot?.assets.mask && <button type="button" className="btn header-btn" data-testid="labelme-review-package"
              disabled={labelmeBlocked || !client.labelmeExport}
              title="匯出原圖、目前類別的 LabelMe 多邊形，以及 CV Image Viewer 使用的 YOLO 外接框。"
              onClick={() => void exportLabelMe(true)}>匯出給 Annotation / CV Image Viewer</button>}
            {!activeAnnotation && snapshot?.persist?.has_labelme_sidecar && <button type="button" className="btn header-btn"
              data-testid="labelme-import-sidecar" onClick={() => void importLabelMe(null)}>匯入同名 LabelMe</button>}
            {activeAnnotation && <>
              <button type="button" className="btn header-btn accept" data-testid="return-annotation"
                ref={returnButton}
                aria-keyshortcuts={fromViewer ? "Meta+S Control+S" : undefined}
                title={fromViewer ? "⌘S / Ctrl+S 儲存並返回，回到 Viewer 再決定是否接受" : "以目前遮罩取代選取的物件"}
                disabled={!snapshot?.assets.mask || returningMask || !!folderAction || !!localEditor || !!labelChoice || displayedCompute !== "idle" || ((fromViewer || fromBox) && snapshot.selected_candidate_id === annotationHandoff.current?.originalCandidate) || isNativeAppJobActive(snapshot?.job?.status)}
                onClick={() => void returnToAnnotation()}>
                {returningMask ? "正在帶回 " + returnTarget + "…" : "儲存並返回 " + returnTarget}
                {fromViewer && !returningMask && <kbd>⌘S</kbd>}
              </button>
              <button type="button" className="btn header-btn" data-testid="cancel-annotation"
                title="取消交接並保留原標註"
                disabled={returningMask || !!folderAction || !!localEditor || handoffChoice?.importing || displayedCompute !== "idle" || isNativeAppJobActive(snapshot?.job?.status)}
                onClick={cancelAnnotationHandoff}>取消交接</button>
              {snapshot?.selected_candidate_id && snapshot.selected_candidate_id === annotationHandoff.current?.originalCandidate &&
                <span className="muted-line handoff-hint" data-testid="handoff-sam-hint">{fromBox && !fromViewer ? (displayedCompute !== "idle" ? "正在用 Annotation 選取框產生遮罩…" : "可重新框選或用畫筆修正，確認後再儲存並返回。") : fromViewer ? (displayedCompute !== "idle" ? "正在依選取框產生遮罩…" : "可重新框選或用畫筆修正，返回後再決定是否接受。") : "儲存會取代選取的物件，取消會保留原標註。"}</span>}
            </>}
            {labelChoice && labelChoice.sessionId === snapshot?.protocol_session_id && <label className="label-choice" data-pending={!!handoffChoice?.pendingRoi}>
              {handoffChoice?.pendingRoi ? "已保留黃框，選類別產生遮罩" : "選擇要編輯與匯出的類別"}
              <select aria-label="選擇要編輯與匯出的類別" disabled={labelChoice.importing || returningMask} value="" onChange={event => {
                if (event.target.value) void importLabelMe(labelChoice.document, event.target.value);
              }}><option value="">{labelChoice.importing ? "載入中…" : "選擇類別"}</option>{labelChoice.choices.map(name => <option key={name} value={name}>{name}</option>)}</select>
            </label>}
          {folderNotice ? <span className="workspace-notice" role="status">{folderNotice}</span> : null}
        </div>
        {displayedError ? (
          <output data-testid="operation-error" role="alert" className="workspace-error">{displayedError}</output>
        ) : null}
      </header>
      {expandReview && expandReview === identity && (
        <dialog ref={expandDialog} className="actions-dialog" aria-labelledby="expand-review-title"
          onCancel={(event) => { event.preventDefault(); setExpandReview(null); }}
          onKeyDown={(event) => {
            event.stopPropagation();
            if (event.key === "Escape" && !event.nativeEvent.isComposing) {
              event.preventDefault();
              setExpandReview(null);
            }
          }}>
          <strong id="expand-review-title">重新產生遮罩？</strong>
          <p>擴大黃框會重新產生候選。若只想多補一小段，請取消並選「延伸工作框 · 保留」。</p>
          <div className="edit-row">
            <button type="button" className="btn" onClick={() => setExpandReview(null)}>取消</button>
            <button type="button" className="btn accept" onClick={() => {
              setExpandReview(null);
              void expandCurrentRoi(expandReview);
            }}>確認重算</button>
          </div>
        </dialog>
      )}
      {dirtyNavigation ? (
        <div className="modal-backdrop" data-testid="dirty-navigation-dialog" role="dialog" aria-modal="true" aria-labelledby="dirty-navigation-title"
          onKeyDown={(event) => {
            if (event.key === "Escape") void resolveDirtyNavigation("cancel");
          }}>
          <div className="modal-card">
            <strong id="dirty-navigation-title">目前有尚未完成的草稿</strong>
            <p>{dirtyNavigation.kind === "dataset" ? "更換圖片資料夾前，請先處理目前的草稿。" : "切換圖片前，請先處理目前的草稿。"}</p>
            <div className="edit-row">
              <button type="button" className="btn accept" data-testid="dirty-save" disabled={resolvingNavigation} onClick={() => void resolveDirtyNavigation("save")}>先儲存草稿</button>
              <button type="button" className="btn review" data-testid="dirty-discard" disabled={resolvingNavigation} onClick={() => void resolveDirtyNavigation("discard")}>捨棄</button>
              <button type="button" className="btn" data-testid="dirty-cancel" disabled={resolvingNavigation} autoFocus onClick={() => void resolveDirtyNavigation("cancel")}>取消</button>
            </div>
          </div>
        </div>
      ) : null}
      <aside className="rail">
        <button
          type="button"
          className="collapse-strip"
          data-testid="toggle-rail"
          aria-label={railCollapsed ? "展開影像清單" : "收合影像清單"}
          aria-expanded={!railCollapsed}
          onClick={() => setRailCollapsed(!railCollapsed)}
        >
          {railCollapsed ? "影像" : "收合"}
        </button>
        <div className="rail-body">
        <div className="rail-list">
          <div className="section-label">影像</div>
          <input
            data-testid="item-search"
            className="item-search"
            value={itemSearch}
            aria-label="搜尋已載入影像"
            placeholder="搜尋已載入影像"
            onChange={(event) => {++filterEpoch.current;setEndNotice('');setItemSearch(event.target.value);}}
          />
          <select data-testid="status-filter" aria-label="依標註狀態篩選" value={statusFilter} onChange={(event) => {++filterEpoch.current;setEndNotice('');setStatusFilter(event.target.value);}}>
            <option value="all">全部</option>
            <option value="unstarted">未開始</option>
            <option value="draft">草稿</option>
            <option value="accepted">已接受</option>
            <option value="needs-review">待複核</option>
            <option value="save-failed">儲存失敗</option>
            <option value="conflict-or-corrupt">衝突/損壞</option>
          </select>
          <div data-testid="dataset-page-status" className="muted-line">
            {`已載入 ${items.length} / ${datasetItemCount ?? items.length} 張`}
          </div>
          {datasetPageError ? (
            <div data-testid="dataset-page-error" className="muted-line" role="alert">{datasetPageError}</div>
          ) : null}
          <div data-testid="work-progress">
            <div className="muted-line">{`已處理 ${progress.accepted + progress.review} / ${datasetWorkCounts ? datasetItemCount ?? items.length : items.length}（${datasetWorkCounts ? "全資料集" : "已載入項目"}）`}</div>
            <div className="muted-line">{`已接受 ${progress.accepted}（可供訓練）· 草稿 ${progress.draft}`}</div>
            <div className="muted-line">{`待複核 ${progress.review} · 未解決 ${progress.failure}`}</div>
          </div>
          <button type="button" className="btn" data-testid="next-review" disabled={!items.length || advancingItem || savingMask || !!dirtyNavigation || activeAnnotation || !!folderAction}
            onClick={()=>void openNextItem("review")}>下一張待複核</button>
          {endNotice && <div role="status" className="muted-line">{endNotice}</div>}
          <ul data-testid="item-list">
            {filteredItems.map((item) => (
              <li key={item.item_id}>
                <button
                  className={item.item_id === currentItemId ? "item-row current" : "item-row"}
                  title={itemLabel(item)}
                  onClick={() => void openItem(item.item_id)}
                >
                  <span>{itemLabel(item)}</span>
                  <span data-testid={`item-status-${item.item_id}`} data-status={item.status ?? "unstarted"} className="item-status">
                    {itemStatusLabel[item.status ?? "unstarted"]}
                  </span>
                </button>
              </li>
            ))}
            {items.length > 0 && filteredItems.length === 0 ? (
              <li className="muted-line" role="status">目前已載入的影像沒有符合條件的項目。</li>
            ) : null}
          </ul>
          {nextCursor ? (
            <button
              type="button"
              className="btn load-more-items"
              data-testid="load-more-items"
              disabled={loadingItems || openingDataset || advancingItem}
              onClick={() => void loadNextDatasetPage()}
            >
              {loadingItems ? "載入中…" : "載入更多影像"}
            </button>
          ) : null}
          {nextCursor && (itemSearch.trim() || statusFilter !== "all") ? (
            <button
              type="button"
              className="btn load-more-items"
              data-testid="load-all-filtered-items"
              disabled={loadingItems || openingDataset || advancingItem}
              onClick={() => void loadAllDatasetPages()}
            >
              載入完整清單後套用篩選
            </button>
          ) : null}
        </div>
        <div className="rail-session">
          <div className="section-label">工作階段</div>
          <label>
            <input
              type="checkbox"
              data-testid="reuse-last-roi"
              checked={reuseLastRoi}
              onChange={(event) => setReuseLastRoi(event.target.checked)}
            />
            下一張沿用上一個框
          </label>
          <button
            type="button"
            className="advanced-toggle"
            data-testid="toggle-advanced"
            onClick={() => setShowAdvanced((value) => !value)}
          >
            {showAdvanced ? "收合進階" : "進階"}
          </button>
          {showAdvanced ? (
            <label title="儲存後記住這個遮罩。下一張會依外觀尋找，而不是複製這個框。">
              <input
                type="checkbox"
                data-testid="dino-prototype"
                checked={dinoPrototype}
                onChange={(event) => setDinoPrototype(event.target.checked)}
              />
              下一張依外觀尋找相似區域
            </label>
          ) : null}
        </div>
        </div>
      </aside>
      <main className="workspace-main">
        <div className="viewer-shell" ref={viewerShell}>
        <AnnotationCanvas
          onQuickCheck={client.sessionsQa ? setQuick : undefined}
          issueRect={qa.current && panel === "check" ? focusRect : null}
          handoff={activeAnnotation}
          readOnly={isFinalized(snapshot) || !!handoffChoice?.importing}
          pendingRoi={handoffChoice?.pendingRoi}
          onCancelPendingRoi={handoffChoice?.pendingRoi && !handoffChoice.importing
            ? () => setLabelChoice({ ...handoffChoice, pendingRoi: undefined }) : undefined}
          handoffImportState={activeAnnotation && annotationHandoff.current?.originalCandidate && !annotationHandoff.current.samStarted
            ? snapshot?.selected_candidate_id === annotationHandoff.current.originalCandidate ? "untouched" : "edited"
            : undefined}
          imageUrl={imageUrl}
          maskUrl={maskUrl}
          lockedForegroundUrl={lockedForegroundUrl}
          lockedBackgroundUrl={lockedBackgroundUrl}
          disagreementUrl={disagreementUrl}
          cropEdgeRiskUrl={cropEdgeRiskUrl}
          cutoutPreview={cutoutPreviewOpen ? {
            client,focusRect,differenceUrl,
            onLasso: supportsLocal && !comparison && !reference && singleImageTools && snapshot?.controls.local_edit ? ()=>setLocalEditor("lasso"):undefined,
            ...(comparison ? {maskUrl:externalUrl,readOnly:true}:{}),
            onCompareReference:setReference,
            onCancelRepair:qa.change ? qa.cancel : undefined,
            comparePanel:!comparison && (reference || qa.change) ?
              <QualityPanel qa={qa} url={differenceUrl} compact open={qa.refresh}/> : undefined,
            title: comparison ? comparison.title+" · 唯讀" : cutoutCandidateNumber ? `去背預覽 · 選項 ${cutoutCandidateNumber}` : "去背預覽",
            onClose: closeCutout,
            onSelectCandidate: async (candidateId) => {
              await selectCandidate(candidateId);
              const current = useViewStore.getState().snapshot;
              return current?.protocol_session_id === cutoutSessionId && current.selected_candidate_id === candidateId;
            },
          } : undefined}
          onAssetError={showAssetError}
          computePhase={displayedCompute}
          statusText={handoffChoice ? (handoffChoice.importing ? "正在載入選取的類別…"
            : handoffChoice.pendingRoi ? "已保留黃框。請在上方選擇類別，SAM 會依照黃框產生遮罩。"
            : "可先點兩個對角框選，再選擇要編輯的類別。") : (displayedCompute === "idle" ? reopenedMaskStatus : null) ?? regionStatus({
            hasImage: Boolean(imageUrl),
            workflow,
            dinoOn: dinoPrototype,
            computePhase: displayedCompute,
            hasRoi: Boolean(snapshot?.user_roi_full),
            candidateCount: snapshot?.candidates.length ?? 0,
            handoff: activeAnnotation,
            prototype: snapshot?.prototype,
          })}
          onRoi={runSamBox}
          onPoint={(x, y, label) => {
            // Read capabilities at pointer time.  Candidate selection and
            // sidecar job completion can land between the render that
            // enabled the point tool and the actual canvas click; using the
            // render closure here silently drops that click.
            const current = useViewStore.getState().snapshot;
            if (!current?.controls.refine) {
              setUiError("目前無法使用 SAM 補選或排除，請確認選取的遮罩是否支援點選。");
              return;
            }
            void withSnap((current) =>
              client.sessionsRefine(current.protocol_session_id, current.revision, x, y, label),
            );
          }}
          onExpandRoi={() => void expandCurrentRoi()}
          onExtendEditEdge={client.sessionsExtendEditEdge ? extendEditEdge : undefined}
          onStroke={(points, erase, editRegion) => {
            // Read the store at pointer-up time.  A SAM response can arrive
            // between pointer-down and pointer-up; the render closure may
            // otherwise still carry the previous (disabled) capability.
            const current = useViewStore.getState().snapshot;
            if (!current || points.length === 0 || (!current.controls.local_edit && !editRegion)) return;
            if (labelChoice?.sessionId === current.protocol_session_id) {
              setUiError("請先選擇要編輯的標註類別，再開始編輯。");
              return;
            }
            const radius = useViewStore.getState().brushRadius;
            void withSnap(async (current) => {
              let active = current;
              if (!active.controls.local_edit) {
                if (!editRegion) return active;
                active = await client.sessionsManualEmpty(
                  active.protocol_session_id,
                  active.revision,
                  editRegion,
                );
              }
              const cropPoints = strokePointsToCrop(points, active.crop_rect_full);
              if (cropPoints.length === 0) return active;
              const clipRect = editRegionToCrop(editRegion, active.crop_rect_full);
              // `null` means an unrestricted edit to the sidecar. If a user
              // explicitly drew a work area, a missing crop intersection
              // must fail closed instead of accidentally removing the clip.
              if (editRegion && !clipRect) return active;
              return client.sessionsEdit(
                active.protocol_session_id,
                active.revision,
                erase ? "erase" : "brush",
                cropPoints,
                radius,
                clipRect,
              );
            });
          }}
          onLockRegion={(x, y) => {
            if (!snapshot?.controls.lock_region) return;
            void withSnap(async (current) => {
              if (!current.controls.lock_region || identity !== reviewIdentity(useViewStore.getState())) {
                throw new Error("遮罩已變更，請重新點選並確認要鎖定的區塊。");
              }
              return client.sessionsLockRegion(
                current.protocol_session_id,
                current.revision,
                x,
                y,
                true,
              );
            });
          }}
          onImageSizeChange={setImageSize}
          onEditRegionChange={setEditRegion}
          extensionRef={extensionRef}
          onRedoStep={canRedo ? () => stepHistory("can_redo") : undefined}
          onUndoStep={canUndo ? () => stepHistory("can_undo") : undefined}
          promptMoveMode={Boolean(promptMove && tool === "prompt-select" && selectedPromptId === promptMove.pointId && snapshot?.protocol_session_id === promptMove.sessionId)}
          onPromptMove={(pointId, x, y) => {
            if (!client.sessionsUpdatePrompt) return;
            void withSnap((current) =>
              client.sessionsUpdatePrompt!(current.protocol_session_id, current.revision, pointId, x, y),
            );
          }}
          onPromptMoveDone={() => setPromptMove(null)}
        />
        {!imageUrl && !snapshot?.assets.source_image ? (
          <div className="empty-canvas" data-testid="empty-canvas">
            {items.length === 0 ? (
              <>
                <p>開啟圖片資料夾開始標註</p>
                <p className="empty-sub">{datasetDisplayName ? "這個資料夾沒有可標註的圖片，請更換資料夾。" : "選好圖片資料夾後，拖曳圈住缺陷。可先放大影像再畫框。"}</p>
                <button type="button" className="btn accept save-bar-accept" disabled={Boolean(folderAction)} onClick={openDataset}>
                  {datasetDisplayName ? "更換圖片資料夾" : "開啟圖片資料夾"}
                </button>
              </>
            ) : (
              <p>請點左側影像</p>
            )}
          </div>
        ) : null}
        </div>
        {!activeAnnotation && snapshot?.controls.accept && engine === "ready" ? (
          <div className="save-bar save-bar-editing" data-testid="save-bar" aria-busy={savingMask}>
            <div className="save-bar-copy">
              {savingMask ? <p role="status">正在儲存遮罩…</p> : reviewKey !== null ? (
                <div className="save-warning">
                  <p id="save-warning-text">{visibleWarnings.map((warning) => warning.code === "TOUCHES_WORK_CROP_EDGE"
                    ? "遮罩貼到藍線，請檢查邊緣有沒有漏切。"
                    : warningMessageZh(warning)).join(" ")}</p>
                  <label>
                    <input
                      type="checkbox"
                      aria-describedby="save-warning-text"
                      data-testid="confirm-mask-warnings"
                      checked={!warningConfirmationRequired}
                      disabled={savingMask}
                      onChange={(event) => {
                        setConfirmedWarnings(event.target.checked ? reviewKey : null);
                        if (event.target.checked) setUiError(null);
                      }}
                    />
                    已檢查邊緣
                  </label>
                </div>
              ) : outputDisplayName ? <p>輸出至 {outputDisplayName}</p> : null}
            </div>
            <button
              type="button"
              data-testid="save-bar-accept"
              disabled={savingMask || Boolean(folderAction) || warningConfirmationRequired || qa.result?.blocking}
              className="btn accept save-bar-accept"
              onClick={() => acceptCurrent(false)}
            >
              <span data-testid="accept">{outputGrantId ? "儲存遮罩" : "選擇資料夾並儲存"}</span>
            </button>
            <button
              type="button"
              data-testid="save-and-next"
              title={upcoming ? "儲存後開啟 " + upcoming.display_name + "（Enter）" : "儲存後尋找下一張未完成影像（Enter）"}
              disabled={savingMask || Boolean(folderAction) || warningConfirmationRequired || qa.result?.blocking}
              className="btn header-btn"
              onClick={() => acceptCurrent(true)}
            >
              儲存並下一張
            </button>
            <button
              type="button"
              data-testid="save-bar-review"
              className="btn review"
              title="遮罩不確定時用，不會當成已完成標註"
              disabled={!snapshot.controls.needs_review || savingMask || Boolean(folderAction)}
              onClick={needsReviewCurrent}
            >
              <span data-testid="needs-review">待覆核</span>
            </button>
          </div>
        ) : null}
        {snapshot?.workflow_state === "ACCEPTED" && engine === "ready" ? (
          <div className="save-bar saved" data-testid="saved-bar">
            <div className="save-bar-copy">
              <strong>已儲存</strong>
              <p>{saveNote || "遮罩 PNG 已寫入資料夾。"}</p>
            </div>
            <button
              type="button"
              className="btn accept save-bar-accept"
              disabled={!snapshot.controls.next}
              onClick={()=>void openNextItem()}
            >
              下一張
            </button>
          </div>
        ) : null}
        {snapshot?.workflow_state === "NEEDS_REVIEW" && engine === "ready" ? (
          <div className="save-bar saved review-saved" data-testid="review-saved-bar">
            <div className="save-bar-copy">
              <strong>已送交複核</strong>
              <p>{saveNote || "待複核資料已儲存，未標記為訓練資料。"}</p>
            </div>
            <button
              type="button"
              className="btn review"
              data-testid="next-after-review"
              disabled={!snapshot.controls.next || advancingItem}
              onClick={()=>void openNextItem()}
            >
              下一張
            </button>
          </div>
        ) : null}
      </main>
      <section className="inspector">
        <button
          type="button"
          className="collapse-strip"
          data-testid="toggle-inspector"
          aria-label={inspectorCollapsed ? "展開遮罩檢查" : "收合遮罩檢查"}
          aria-expanded={!inspectorCollapsed}
          onClick={() => setInspectorCollapsed(!inspectorCollapsed)}
        >
          {inspectorCollapsed ? "檢查" : "收合"}
        </button>
        {!inspectorCollapsed && <nav className="panel-switch" aria-label="工作面板">
          {(["candidates","edit","check"] as const).map((name,i)=><button key={name} className="btn" data-testid={"panel-"+name}
            aria-pressed={panel===name} onClick={()=>{
              jump(name);
              if (name === "check" && !qa.current) {
                if (!qa.result) checkRequested.current = identity;
                else if (qa.issues.length) qa.advance();
              }
            }}>{["候選","修邊","檢查"][i]}
            {name === "check" && issueCount > 0 &&
              <span className="qa-count" data-testid="issue-count" title={qa.result ? "完整檢查結果" : "初步檢出碎片、孔洞或貼邊，點此逐處確認"} aria-label={issueCount + " 處待檢查"}>{issueCount}</span>}
          </button>)}
          <button className="btn" title="本機動作（⌘ / Ctrl + K）" aria-haspopup="dialog" data-testid="open-actions"
            onClick={()=>setActionsOpen(true)}>動作</button>
        </nav>}
        {!inspectorCollapsed && <InspectorOptions pinned={pinned} all={allTools}
          togglePinned={() => { setAllTools(false); setPinned(!pinned); }}
          toggleAll={() => { setPinned(false); setAllTools(!allTools); }} />}
        <div className="inspector-body" data-priority={allTools ? "all" : panel} ref={inspectorBody}>
        {supportsLocal && singleImageTools && <button className="btn open-lasso" data-testid="open-lasso"
           disabled={!snapshot?.controls.local_edit || !imageSize || displayedCompute!=="idle" || !historyReady}
           onClick={()=>setLocalEditor("lasso")}>套索修補</button>}
        <div tabIndex={-1} data-panel="candidates">
          <div className="candidate-heading">
            <div className="section-label">這個框裡的選項</div>
            <button
              type="button"
              className="btn header-btn"
              data-testid="open-cutout-preview"
              aria-haspopup="dialog"
              title={viewerMaskToken ? "以原色查看選取範圍" : "先選擇一個遮罩"}
              disabled={!viewerMaskToken || displayedCompute !== "idle"}
              onClick={() => setCutoutSessionId(snapshot?.protocol_session_id ?? null)}
            >
              去背預覽
            </button>
          </div>
          {Boolean(snapshot?.candidates.length) && <button type="button" className="btn thumbnail-toggle"
            data-testid="thumbnail-binary" aria-pressed={binary} onClick={()=>setBinary(!binary)}>
            {binary ? "二值縮圖 · 看原色" : "原色縮圖 · 看二值"}
          </button>}
          <div data-testid="candidate-cards" className="candidate-stack">
            {displayedCompute !== "idle" ? (
              <p className="candidate-message" role="status">正在計算遮罩，請稍候。</p>
            ) : (snapshot?.candidates ?? []).length === 0 ? (
              reopenedMaskStatus ? <p className="candidate-message" role="status">{reopenedMaskStatus}</p> : (
                <ol className="workflow-steps" data-testid="region-empty">
                  <li>在缺陷周圍拖曳或點兩個角建立黃框</li>
                  <li>這裡最多出現 3 個遮罩選項</li>
                  <li>點最貼合的一個，再儲存遮罩</li>
                </ol>
              )
            ) : null}
            {(snapshot?.candidates ?? []).map((c, i) => (
              <CandidateCard
                key={c.candidate_id}
                client={client}
                index={i + 1}
                candidate={c}
                selected={c.candidate_id === snapshot?.selected_candidate_id}
                view={{ binary, source:imageUrl, crop:snapshot?.crop_rect_full as Rect | null,
                  foreground:lockedForegroundUrl, background:lockedBackgroundUrl }}
                onSelect={(fromPointer) => {
                  if (!snapshot) return;
                  if (fromPointer) viewerShell.current?.querySelector<HTMLCanvasElement>("[data-testid='annotation-canvas']")?.focus({ preventScroll: true });
                  void selectCandidate(c.candidate_id);
                }}
              />
            ))}
            {snapshot?.selected_candidate_id &&
            ["PROPOSAL_READY", "REFINED_READY"].includes(snapshot.workflow_state) ? (
              <button
                type="button"
                data-testid="cancel-candidate-selection"
                className="btn"
                onClick={() =>
                  void withSnap((current) =>
                    client.sessionsClearSelection(
                      current.protocol_session_id,
                      current.revision,
                    ),
                  )
                }
              >
                取消選擇
              </button>
            ) : null}
          </div>
        </div>
        <div tabIndex={-1} className="panel-section" data-panel="edit">
        <BrushSettings />
        {promptPoints.length > 0 ? (
          <div className="prompt-panel" data-testid="prompt-panel">
            <div className="section-label">SAM 提示點（{promptPoints.length}）</div>
            <div className="prompt-chips">
              {promptPoints.map((point, index) => {
                const id = point.point_id ?? `prompt-${index}`;
                return (
                  <button
                    key={id}
                    type="button"
                    className={selectedPromptId === id ? "prompt-chip selected" : "prompt-chip"}
                    data-testid={`prompt-chip-${index}`}
                    aria-pressed={selectedPromptId === id}
                    onClick={() => {
                      setSelectedPromptId(id);
                      setTool("prompt-select");
                    }}
                  >
                    {point.label === 1 ? "＋" : "－"} {point.x}, {point.y}
                  </button>
                );
              })}
            </div>
            <button
              type="button"
              className="btn edit-btn prompt-delete"
              data-testid="delete-prompt"
              disabled={!selectedPrompt?.point_id || !snapshot?.controls.delete_prompt}
              title={
                selectedPrompt?.point_id
                  ? "刪除後 MobileSAM 會使用其餘提示點重算"
                  : "請先選一個提示點"
              }
              onClick={() => {
                if (!selectedPrompt?.point_id) return;
                const promptId = selectedPrompt.point_id;
                void withSnap((current) =>
                  client.sessionsDeletePrompt(current.protocol_session_id, current.revision, promptId),
                );
              }}
            >
              刪除選取點
            </button>
          </div>
        ) : null}
            <button
              type="button"
              className="btn edit-btn"
              data-testid="move-prompt"
              disabled={!selectedPrompt?.point_id || !snapshot?.controls.refine || !client.sessionsUpdatePrompt}
              onClick={() => {
                if (!selectedPrompt?.point_id || !snapshot) return;
                setTool("prompt-select");
                setPromptMove({ sessionId: snapshot.protocol_session_id, pointId: selectedPrompt.point_id });
              }}
            >
              移動提示點
            </button>
            <button
              type="button"
              className="btn edit-btn"
              data-testid="relabel-prompt-foreground"
              disabled={!selectedPrompt?.point_id || !client.sessionsUpdatePrompt}
              onClick={() => {
                if (!selectedPrompt?.point_id || !client.sessionsUpdatePrompt) return;
                void withSnap((current) =>
                  client.sessionsUpdatePrompt!(current.protocol_session_id, current.revision, selectedPrompt.point_id!, undefined, undefined, 1),
                );
              }}
            >
              設為前景
            </button>
            <button
              type="button"
              className="btn edit-btn"
              data-testid="relabel-prompt-background"
              disabled={!selectedPrompt?.point_id || !client.sessionsUpdatePrompt}
              onClick={() => {
                if (!selectedPrompt?.point_id || !client.sessionsUpdatePrompt) return;
                void withSnap((current) =>
                  client.sessionsUpdatePrompt!(current.protocol_session_id, current.revision, selectedPrompt.point_id!, undefined, undefined, 0),
                );
              }}
            >
              設為背景
            </button>
        <div className="region-work-panel" data-testid="region-work-panel">
          <div className="section-label">區塊工作</div>
          <p className="tool-explanation">
            已鎖定 {frozenRegions.length} 個區塊
            {snapshot?.pass_index ? ` · 第 ${snapshot.pass_index} 輪` : ""}
          </p>
          {frozenRegions.length > 0 ? (
            <p className="tool-explanation" data-testid="region-repair-hint">
              中間有小缺陷時，先用「補選」點一下缺口，或用 1px／3px 筆刷補上；要移除多選區則用「排除」或擦除。完成多個區塊後按「合併區塊」，就能當成一層繼續編輯。
            </p>
          ) : null}
          {frozenRegions.length > 0 ? (
            <div className="frozen-region-dropbox" data-testid="frozen-region-dropbox">
              <label htmlFor="frozen-region-select">已鎖定區塊（可選取解鎖）</label>
              <select
                id="frozen-region-select"
                data-testid="frozen-region-select"
                value={selectedFrozenRegionId ?? ""}
                onChange={(event) => setSelectedFrozenRegionId(event.target.value || null)}
                disabled={!snapshot?.controls.unlock_region}
              >
                {frozenRegions.map((region, index) => {
                  const pixels = region.area ?? region.pixel_count;
                  const label = region.label === 0 ? "排除" : "前景";
                  return (
                    <option key={region.region_id} value={region.region_id}>
                      {`區塊 ${index + 1} · ${label}${pixels != null ? ` · ${pixels}px` : ""}`}
                    </option>
                  );
                })}
              </select>
              <span className="muted-line">選取後按「解除選取區塊」，只會解鎖該區塊。</span>
            </div>
          ) : null}
          <div className="edit-row region-work-actions">
            <button
              type="button"
              className="btn edit-btn"
              data-testid="lock-region"
              disabled={!snapshot?.controls.lock_region}
              aria-pressed={tool === "lock-region"}
              title="點要保護的粉紅區塊，再按確認鎖定"
              onClick={() => setTool("lock-region")}
            >
              鎖定區塊
            </button>
            <button
              type="button"
              className="btn edit-btn"
              data-testid="unlock-region"
              disabled={!snapshot?.controls.unlock_region || !selectedFrozenRegionId}
              onClick={() => {
                const regionId = selectedFrozenRegionId;
                if (!regionId) return;
                void withSnap((current) =>
                  client.sessionsUnlockRegion(current.protocol_session_id, current.revision, regionId),
                );
              }}
            >
              解除選取區塊
            </button>
            <button
              type="button"
              className="btn edit-btn merge-regions"
              data-testid="merge-regions"
              disabled={!snapshot?.controls.merge_regions}
              title="將所有已鎖定的前景區塊合併成目前可編輯遮罩；排除區塊仍會保留鎖定"
              onClick={() => {
                void withSnap((current) =>
                  client.sessionsEdit(current.protocol_session_id, current.revision, "merge"),
                );
              }}
            >
              合併區塊
            </button>
            <button
              type="button"
              className="btn edit-btn"
              data-testid="next-region"
              disabled={!snapshot?.controls.next_region}
              onClick={() => {
                void withSnap((current) =>
                  client.sessionsStartNextRegion(current.protocol_session_id, current.revision),
                ).then(() => setTool("roi"));
              }}
            >
              新增下一區
            </button>
          </div>
        </div>
        {visibleWarnings.length > 0 ? (
          <div>
            <div className="section-label">提醒</div>
            <ul data-testid="session-warnings" className="warning-list">
              {visibleWarnings.map((warning) => (
                <li key={warning.code} className="warn-chip">
                  {warningMessageZh(warning)}
                </li>
              ))}
            </ul>
          </div>
        ) : null}
        <div>
          <div className="section-label">微調</div>
          <div className="edit-row">
            <button
              data-testid="edit-shrink"
              className="btn edit-btn"
              disabled={!snapshot?.controls.local_edit}
              onClick={() =>
                void withSnap((current) =>
                  client.sessionsEdit(current.protocol_session_id, current.revision, "shrink"),
                )
              }
            >
              收縮
            </button>
            <button
              data-testid="edit-grow"
              className="btn edit-btn"
              disabled={!snapshot?.controls.local_edit}
              onClick={() =>
                void withSnap((current) =>
                  client.sessionsEdit(current.protocol_session_id, current.revision, "grow"),
                )
              }
            >
              擴張
            </button>
            <button
              data-testid="edit-fill"
              className="btn edit-btn"
              disabled={!snapshot?.controls.local_edit}
              onClick={() =>
                void withSnap((current) =>
                  client.sessionsEdit(current.protocol_session_id, current.revision, "fill_holes"),
                )
              }
            >
              填洞
            </button>
            <button
              type="button"
              data-testid="inspector-expand-roi"
              className="btn edit-btn"
              disabled={!snapshot?.controls.roi || snapshot.user_roi_full?.length !== 4}
              onClick={() => void expandCurrentRoi()}
            >
              擴大框（重算候選）
            </button>
            <button
              data-testid="undo"
              className="btn edit-btn"
              disabled={!canUndo}
              onClick={() => stepHistory("can_undo")}
            >
              復原
            </button>
            <button
              data-testid="redo"
              className="btn edit-btn"
              disabled={!canRedo}
              onClick={() => stepHistory("can_redo")}
            >
              重做
            </button>
            <details data-testid="operation-history" className="operation-history">
              <summary>操作記錄（{snapshot?.history?.operations.length ?? 0}）</summary>
              <ol>
                {(snapshot?.history?.operations ?? []).slice(-12).map((operation, index) => {
                  const parameters = operation.parameters ?? {};
                  const affected = parameters.point_id
                    ? `提示點 ${String(parameters.point_id)}`
                    : parameters.region_id
                      ? `區塊 ${String(parameters.region_id)}`
                      : parameters.region_ids
                        ? `區塊 ${String((parameters.region_ids as unknown[]).length)} 個`
                        : "整體遮罩";
                  const stateLabel = operation.status === "undone" ? "已復原" : operation.status === "unavailable" ? "不可用" : "目前";
                  return (
                    <li key={`${operation.sequence ?? index}-${operation.kind ?? "operation"}`}>
                      <span>{operation.kind ?? "operation"}</span>
                      <span className="muted-line"> · {affected} · 修訂 {operation.revision ?? snapshot?.revision ?? 0} · {stateLabel}</span>
                    </li>
                  );
                })}
              </ol>
            </details>
          </div>
        </div>
        </div>
        <div tabIndex={-1} className="panel-section" data-panel="check">
          <div className="section-label">逐處檢查</div>
          <QualityPanel qa={qa} url={differenceUrl} open={()=>{jump("check");qa.refresh();}}
            enlarge={viewerMaskToken ? ()=>setCutoutSessionId(snapshot?.protocol_session_id ?? null) : undefined}/>
          {!activeAnnotation && snapshot && <MaskComparisonPanel key={identity} client={client} snapshot={snapshot}
            open={openExternal} fork={forkDraft} message={operatorMessage} busy={!historyReady || forking}/>}
          <div className="section-label">LabelMe 清理與輸出</div>
          <div className="edit-row">
            <button
              data-testid="labelme-preview"
              className="btn edit-btn"
              disabled={!snapshot || !client.labelmePreview}
              onClick={previewLabelMe}
            >
              LabelMe 預覽
            </button>
            {singleImageTools && (!fromViewer || client.pickExportFolder) && <button
              data-testid="labelme-export"
              className="btn edit-btn"
              disabled={!snapshot || !client.labelmeExport || labelmeBlocked}
              onClick={() => void exportLabelMe()}
            >
              匯出 LabelMe
            </button>}
            {singleImageTools && <label className="btn" data-testid="labelme-import">
              匯入 LabelMe
              <input
                type="file"
                accept="application/json,.json"
                hidden
                data-testid="labelme-import-input"
                disabled={!snapshot || !client.labelmeImport}
                onChange={(event) => {
                  void importLabelMeFile(event.currentTarget.files?.[0]);
                  event.currentTarget.value = "";
                }}
              />
            </label>}
            {snapshot?.draft?.dirty ? (
              <label className="muted-line">
                <input
                  type="checkbox"
                  data-testid="labelme-replace-draft"
                  checked={labelmeReplaceDraft}
                  onChange={(event) => setLabelmeReplaceDraft(event.target.checked)}
                />
                匯入時取代未儲存草稿
              </label>
            ) : null}
            {labelmePreview ? (
              <output data-testid="labelme-preview-result" className="muted-line">
                {`label=${String(labelmePreview.label ?? "Defect")} · components=${String(labelmePreview.component_count ?? 0)} · polygons=${String(labelmePreview.polygon_count ?? 0)}`}
              </output>
            ) : null}
            {labelmePreview && cleanupAssets && <div className="cleanup-images" data-testid="cleanup-images">
              {[[original,"原遮罩"],[cleaned,"清理後"],[deltaUrl,"差異"]].map(([src,title])=>
                <figure key={title}>{src && <img src={src} alt={title!}/>}<figcaption>{title}</figcaption></figure>)}
              <p>差異 {String(labelmePreview.changed_pixels??"未知")} 像素 · 面積淨變化 {Number(labelmePreview.cleaned_area??0)-Number(labelmePreview.mask_area??0)} px
                （{(Number(labelmePreview.area_delta_fraction??0)*100).toFixed(2)}%）</p>
              <small>清理識別碼 {String(labelmePreview.cleanup_id??labelmePreview.cleanup_identity??"未提供")}</small>
            </div>}
            {labelmeBlocked && <p className="muted-line" role="status">
              {blockers.some((issue) => issue.code !== "LABELME_AREA_DELTA") || !cleanupRequired
                ? "請先檢查並處理阻擋輸出的問題。"
                : "請先確認清理差異，再匯出 LabelMe。"}
            </p>}
            {cleanupRequired ? (
              <button
                type="button"
                className={labelmeCleanupAcknowledged ? "btn active" : "btn review"}
                data-testid="labelme-ack-cleanup"
                onClick={() => setLabelmeCleanupAcknowledged((value) => !value)}
              >
                {labelmeCleanupAcknowledged ? "已確認清理差異" : "確認清理差異後輸出"}
              </button>
            ) : null}
          </div>
        </div>
        {!activeAnnotation && <div className="commit-block">
          <div className="section-label">儲存</div>
          <p className="commit-hint" data-testid="save-hint">
            {!snapshot?.controls.accept
              ? "先畫框，再選擇遮罩。儲存按鈕會出現在畫布下方。"
              : outputDisplayName
                ? `儲存會把 PNG 寫入 ${outputDisplayName}。`
                : "點儲存後會跳出資料夾視窗，PNG 寫進那個資料夾。"}
          </p>
          {!snapshot?.controls.accept ? (
            <p className="commit-hint" data-testid="accept-blocked-reason">
              還沒選遮罩選項，不能儲存。
            </p>
          ) : null}
          {snapshot?.controls.needs_review && <>
            <label className="muted-line">複核原因（選填）
              <input value={reviewReason} className="item-search" maxLength={200} list="review-suggestions"
                placeholder="例如邊界不清" onChange={e=>setReviewReason(e.currentTarget.value)}/>
            </label>
            <datalist id="review-suggestions"><option value="邊界不清"/><option value="物件被遮擋"/><option value="類別不確定"/></datalist>
            {!snapshot.controls.accept && <button data-testid="needs-review" className="btn review"
              disabled={engine!=="ready" || savingMask} onClick={needsReviewCurrent}>待覆核</button>}
          </>}
          {snapshot?.review_reason && <p className="commit-hint">複核原因　{snapshot.review_reason}</p>}
          <button
            data-testid="next-image"
            className="btn"
            disabled={(!snapshot?.controls.next && !reopenedMaskStatus) || advancingItem}
            title={!snapshot?.controls.next && !reopenedMaskStatus ? "先儲存或待覆核" : undefined}
            onClick={()=>void openNextItem()}
          >
            下一張
          </button>
          {!snapshot?.controls.next && !reopenedMaskStatus && snapshot ? (
            <p className="commit-hint" data-testid="next-blocked-reason">
              儲存或待覆核之後才能下一張。
            </p>
          ) : null}
          <p className="kbd-legend" data-testid="kbd-legend">
            畫布快捷鍵　1–3 比較遮罩 · 空白鍵儲存 · Enter 儲存並下一張 · Z 復原 · O 隱藏切割 · N 下一張
          </p>
        </div>}
        </div>
      </section>
      {!activeAnnotation && activeDatasetId && supportsDataset && <DatasetExplorer
        key={JSON.stringify([activeDatasetId,outputGrantId])} datasetId={activeDatasetId} client={client} visible={exploring}
        onClose={()=>setExploring(false)} onOpen={openFromExplorer} onBusy={setBatchBusy} onTemporary={setTemporary}
        currentItemId={currentItemId} snapshot={snapshot}/>}
      {localEditor && supportsLocal && snapshot && imageSize && snapshot.crop_rect_full && <LocalEditor
        key={identity} commandMode={localEditor==="command"} snapshot={snapshot} client={client} clip={editRegion} size={imageSize}
        foreground={lockedForegroundUrl} background={lockedBackgroundUrl}
        imageUrl={imageUrl} maskUrl={maskUrl} onClose={()=>setLocalEditor(null)}
        onRun={(action,coordinate)=>{setLocalEditor(null);if(action==="inspect"){jump("check");qa.refresh()}else if(coordinate!==undefined)void extendEditEdge(action,coordinate)}}
        onApply={async preview_id=>{
          let applied=false;
          await withSnap(async current=>{
            if(identity!==reviewIdentity(useViewStore.getState()))return current;
            const result=await client.localEdits!<Snapshot>(current.protocol_session_id,current.revision,{op:"apply",preview_id});
            applied=result.revision>current.revision;
            return result;
          });
          return applied;
        }}/>}
      {actionsOpen && <EditActions onCommand={supportsLocal && snapshot?.crop_rect_full && imageSize && singleImageTools ? ()=>{setActionsOpen(false);setLocalEditor("command")}:undefined} crop={snapshot?.crop_rect_full} size={imageSize} reasonFor={actionReason} onRun={runAction} onClose={()=>setActionsOpen(false)}/>}
    </div>
  );
}

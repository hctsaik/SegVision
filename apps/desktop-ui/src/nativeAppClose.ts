export type NativeAppCloseStatus = {
  busy: boolean;
  draftDirty: boolean;
  batchBusy?: boolean;
  temporary?: boolean;
};

type ClosePromptWindow = Window & {
  cimHost?: { chooseFile?: unknown };
};

export function isNativeAppJobActive(status: string | null | undefined): boolean {
  return status === "queued" || status === "running" || status === "cancelling";
}

export function installNativeAppClosePrompt(
  getStatus: () => NativeAppCloseStatus,
  flushDraft: (() => Promise<boolean>) | undefined,
  targetWindow: ClosePromptWindow = window as ClosePromptWindow,
): () => void {
  if (
    !targetWindow ||
    targetWindow.parent === targetWindow ||
    typeof targetWindow.cimHost?.chooseFile !== "function"
  ) {
    return () => undefined;
  }

  const parent = targetWindow.parent;
  let requestInFlight = false;
  const onMessage = (event: MessageEvent) => {
    if (event.source !== parent) return;
    const request = event.data as { type?: unknown; request_id?: unknown } | null;
    if (
      !request ||
      request.type !== "NATIVEAPP_CLOSE_REQUEST" ||
      typeof request.request_id !== "string" ||
      request.request_id.trim() === ""
    ) {
      return;
    }

    const requestId = request.request_id;
    if (requestInFlight) {
      reply(parent, requestId, false, event.origin);
      return;
    }
    requestInFlight = true;
    void (async () => {
      let allow = false;
      try {
        const status = getStatus();
        const message = status.busy
          ? status.draftDirty
            ? "SegVision 仍有模型、影像切換或保存工作進行中，標註草稿也尚未確認保存。若關閉，NativeApp 會停止這些工作，最後一次變更可能遺失。取消會讓工作繼續。\n\n仍要停止並關閉 SegVision 嗎？"
            : "SegVision 仍有模型、影像切換或保存工作進行中。若關閉，NativeApp 會停止這些工作。取消會讓工作繼續。\n\n仍要停止並關閉 SegVision 嗎？"
          : status.draftDirty
            ? "目前的 SegVision 標註草稿尚未保存。按「確定」會先保存草稿再關閉；若保存失敗，App 會保持開啟。\n\n要保存並關閉嗎？"
            : "請確認 SegVision 的標註與覆核內容已保存。取消會讓 App 繼續執行。\n\n仍要關閉 SegVision 嗎？";

        const warning = status.batchBusy || status.temporary
          ? "關閉將停止批次並清除未採用的暫存建議。\n\n" : "";
        if (targetWindow.confirm(warning + message) === true) {
          if (status.draftDirty && !status.busy) {
            allow = flushDraft ? await flushDraft() : false;
            if (!allow) {
              try {
                targetWindow.alert("草稿保存失敗，SegVision 會保持開啟。請先確認磁碟空間與資料夾授權，再重試保存。");
              } catch {
                // The negative close result still keeps the App running.
              }
            }
          } else {
            allow = true;
          }
        }
      } catch {
        // Unknown state, confirmation failure, or save failure must keep the App open.
        allow = false;
      } finally {
        try {
          reply(parent, requestId, allow, event.origin);
        } catch {
          // The Host will time out and keep the managed App open if messaging fails.
        } finally {
          requestInFlight = false;
        }
      }
    })();
  };

  targetWindow.addEventListener("message", onMessage);
  parent.postMessage(
    { type: "NATIVEAPP_READY", capabilities: ["close_prompt"] },
    "*",
  );
  return () => targetWindow.removeEventListener("message", onMessage);
}

function reply(parent: Window, requestId: string, allow: boolean, origin: string): void {
  parent.postMessage(
    { type: "NATIVEAPP_CLOSE_RESULT", request_id: requestId, allow },
    origin === "null" || origin.startsWith("file:") ? "*" : origin,
  );
}

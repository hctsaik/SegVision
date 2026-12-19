import { describe, expect, it, vi } from "vitest";
import { installNativeAppClosePrompt, isNativeAppJobActive } from "./nativeAppClose";

function createWindow(options: { embedded?: boolean; picker?: boolean; decision?: boolean } = {}) {
  const listeners = new Map<string, EventListener>();
  const parentMessages: Array<{ message: unknown; origin: string }> = [];
  const replies: Array<{ message: unknown; origin: string }> = [];
  const parent = {
    postMessage(message: unknown, origin: string) {
      if ((message as { type?: string }).type === "NATIVEAPP_READY") {
        parentMessages.push({ message, origin });
      } else {
        replies.push({ message, origin });
      }
    },
  };
  const confirm = vi.fn(() => options.decision ?? true);
  const current: { parent: unknown; cimHost?: { chooseFile: ReturnType<typeof vi.fn> }; confirm: typeof confirm; alert: ReturnType<typeof vi.fn>; addEventListener: ReturnType<typeof vi.fn>; removeEventListener: ReturnType<typeof vi.fn> } = {
    parent: options.embedded === false ? undefined : parent,
    cimHost: options.picker === false ? undefined : { chooseFile: vi.fn() },
    confirm,
    alert: vi.fn(),
    addEventListener: vi.fn((type: string, listener: EventListener) => listeners.set(type, listener)),
    removeEventListener: vi.fn((type: string, listener: EventListener) => {
      if (listeners.get(type) === listener) listeners.delete(type);
    }),
  };
  if (options.embedded === false) current.parent = current;
  return {
    current: current as unknown as Window & { cimHost?: { chooseFile?: unknown } },
    confirm,
    parent,
    parentMessages,
    replies,
    listeners,
  };
}

async function sendClose(
  harness: ReturnType<typeof createWindow>,
  origin = "file://",
  requestId = "request-1",
) {
  const listener = harness.listeners.get("message");
  if (!listener) throw new Error("close listener was not installed");
  listener({
    source: harness.parent as unknown as MessageEventSource,
    origin,
    data: { type: "NATIVEAPP_CLOSE_REQUEST", request_id: requestId },
  } as MessageEvent);
  await vi.waitFor(() => expect(harness.replies.some((item) => (item.message as { request_id?: string }).request_id === requestId)).toBe(true));
  return harness.replies.find((item) => (item.message as { request_id?: string }).request_id === requestId)!;
}

describe("NativeApp close prompt", () => {
  it("announces close_prompt only in a managed iframe with the Host picker", () => {
    const managed = createWindow();
    const stop = installNativeAppClosePrompt(() => ({ busy: false, draftDirty: false }), undefined, managed.current);
    expect(managed.parentMessages).toEqual([{
      message: { type: "NATIVEAPP_READY", capabilities: ["close_prompt"] },
      origin: "*",
    }]);
    stop();
    expect(managed.listeners.has("message")).toBe(false);

    const standalone = createWindow({ embedded: false });
    installNativeAppClosePrompt(() => ({ busy: false, draftDirty: false }), undefined, standalone.current);
    expect(standalone.parentMessages).toHaveLength(0);

    const withoutHostPicker = createWindow({ picker: false });
    installNativeAppClosePrompt(() => ({ busy: false, draftDirty: false }), undefined, withoutHostPicker.current);
    expect(withoutHostPicker.parentMessages).toHaveLength(0);
  });

  it("ignores requests that do not come from the direct parent", () => {
    const host = createWindow();
    installNativeAppClosePrompt(() => ({ busy: false, draftDirty: false }), undefined, host.current);
    host.listeners.get("message")?.({
      source: {} as MessageEventSource,
      origin: "file://",
      data: { type: "NATIVEAPP_CLOSE_REQUEST", request_id: "forged" },
    } as MessageEvent);
    expect(host.current.confirm).not.toHaveBeenCalled();
    expect(host.replies).toHaveLength(0);
  });

  it("keeps the app open when the user cancels", async () => {
    const host = createWindow({ decision: false });
    const flushDraft = vi.fn(async () => true);
    installNativeAppClosePrompt(() => ({ busy: false, draftDirty: true }), flushDraft, host.current);

    const reply = await sendClose(host);
    expect(host.current.confirm).toHaveBeenCalledWith(expect.stringContaining("尚未保存"));
    expect(flushDraft).not.toHaveBeenCalled();
    expect(reply).toEqual({
      message: { type: "NATIVEAPP_CLOSE_RESULT", request_id: "request-1", allow: false },
      origin: "*",
    });
  });

  it("flushes a dirty draft before approving close", async () => {
    const host = createWindow();
    const flushDraft = vi.fn(async () => true);
    installNativeAppClosePrompt(() => ({ busy: false, draftDirty: true }), flushDraft, host.current);

    const reply = await sendClose(host);
    expect(flushDraft).toHaveBeenCalledOnce();
    expect(reply.message).toMatchObject({ type: "NATIVEAPP_CLOSE_RESULT", allow: true });
  });

  it("denies close and explains when dirty-draft save fails", async () => {
    const host = createWindow();
    const flushDraft = vi.fn(async () => false);
    installNativeAppClosePrompt(() => ({ busy: false, draftDirty: true }), flushDraft, host.current);

    const reply = await sendClose(host);
    expect(host.current.alert).toHaveBeenCalledWith(expect.stringContaining("保存失敗"));
    expect(reply.message).toMatchObject({ type: "NATIVEAPP_CLOSE_RESULT", allow: false });
  });

  it("warns about active work and does not race a draft flush", async () => {
    const host = createWindow();
    const flushDraft = vi.fn(async () => true);
    installNativeAppClosePrompt(() => ({ busy: true, draftDirty: true }), flushDraft, host.current);

    const reply = await sendClose(host, "null");
    expect(host.current.confirm).toHaveBeenCalledWith(expect.stringContaining("仍有模型、影像切換或保存工作"));
    expect(flushDraft).not.toHaveBeenCalled();
    expect(reply).toMatchObject({ origin: "*", message: { allow: true } });
  });

  it("uses the HTTP parent origin and fails closed if confirmation throws", async () => {
    const host = createWindow();
    host.confirm.mockImplementation(() => { throw new Error("dialog unavailable"); });
    installNativeAppClosePrompt(() => ({ busy: false, draftDirty: false }), undefined, host.current);

    const reply = await sendClose(host, "http://127.0.0.1:3000");
    expect(reply).toMatchObject({
      origin: "http://127.0.0.1:3000",
      message: { type: "NATIVEAPP_CLOSE_RESULT", allow: false },
    });
  });

  it("recognizes active and settled NativeApp-managed jobs", () => {
    expect(isNativeAppJobActive("queued")).toBe(true);
    expect(isNativeAppJobActive("running")).toBe(true);
    expect(isNativeAppJobActive("cancelling")).toBe(true);
    expect(isNativeAppJobActive("completed")).toBe(false);
    expect(isNativeAppJobActive(null)).toBe(false);
  });
});
it("warns before abandoning a batch and temporary suggestions, respecting cancellation",async()=>{
 const harness=createWindow({decision:false});
 const off=installNativeAppClosePrompt(()=>({busy:false,draftDirty:false,batchBusy:true,temporary:true}),undefined,harness.current);
 await sendClose(harness);
 expect(harness.confirm).toHaveBeenCalledWith(expect.stringContaining("未採用的暫存建議"));
 expect(harness.replies[0].message).toMatchObject({allow:false});
 off();
});

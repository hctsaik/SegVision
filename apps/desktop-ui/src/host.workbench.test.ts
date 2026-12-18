import { afterEach, expect, it, vi } from "vitest";
import { createE2EHost, createTauriHost } from "./host";

const repair = { candidate_id: "c", issue_id: "i", action: "fill_hole", clip_rect: [1, 2, 5, 6] };
afterEach(() => vi.unstubAllGlobals());

it("forwards opaque workbench identifiers and cancellation to the HTTP host", async () => {
  const http = vi.fn(async (_url: string, _init: RequestInit) => new Response("{}"));
  vi.stubGlobal("fetch", http);
  const host = createE2EHost("http://localhost", "secret", "/dataset", "/output");
  const signal = new AbortController().signal;
  await host.sessionsRepairPreview!("s", 2, repair);
  await host.sessionsRepairApply!("s", 2, "p");
  await host.sessionsCompareMasks!("s", 2, signal);
  await host.sessionsRevisionDraft!("s", 2, "comparison");
  expect(http.mock.calls.map(([url]) => url.split("/s/")[1])).toEqual([
    "repair-preview",
    "repair-apply",
    "compare-masks",
    "revision-draft",
  ]);
  expect(http.mock.calls[2][1].signal).toBe(signal);
  const bodies = http.mock.calls.map(([, init]) => JSON.parse(String(init.body)));
  expect(bodies[0]).toMatchObject(repair);
  expect(bodies[1]).toMatchObject({ preview_id: "p" });
  expect(bodies[3]).toMatchObject({ comparison_id: "comparison" });
  expect(new Set(bodies.map((body) => body.request_id)).size).toBe(4);
  for (const body of bodies) {
    expect(body.base_revision).toBe(2);
    expect(JSON.stringify(body)).not.toContain("/dataset");
  }
});

it("routes workbench operations through the Tauri command allowlist", async () => {
  const invoke = vi.fn(async (_cmd: string, _params: object) => ({}));
  vi.stubGlobal("__TAURI_INTERNALS__", { invoke });
  const host = createTauriHost();
  await host.sessionsRepairPreview!("s", 4, repair);
  await host.sessionsRepairApply!("s", 4, "p");
  await host.sessionsCompareMasks!("s", 4);
  await host.sessionsRevisionDraft!("s", 4);
  expect(invoke.mock.calls.map(([cmd]) => cmd)).toEqual([
    "sessions_repair_preview",
    "sessions_repair_apply",
    "sessions_compare_masks",
    "sessions_revision_draft",
  ]);
  expect(invoke.mock.calls[0][1]).toMatchObject({
    candidateId: "c",
    issueId: "i",
    baseRevision: 4,
    clipRect: repair.clip_rect,
  });
});

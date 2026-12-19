import { afterEach, expect, it, vi } from "vitest";
import { createNativeAppHost, createTauriHost } from "./host";
afterEach(() => vi.unstubAllGlobals());
it("revalidates grants and never replaces the annotation output for an export", async () => {
  const bodies: Record<string, unknown>[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_u: string, init: RequestInit) => {
      const b = JSON.parse(String(init.body));
      bodies.push(b);
      return new Response(
        JSON.stringify(
          b.op === "destination" ? { ticket: "single" } : { dataset_id: "ds" },
        ),
      );
    }),
  );
  const chooseFile = vi
    .fn()
    .mockResolvedValueOnce({ grant_id: "out" })
    .mockResolvedValueOnce({ grant_id: "dest" });
  vi.stubGlobal("cimHost", { chooseFile });
  const client = createNativeAppHost("test");
  await client.datasetsOpen("source");
  await client.pickerOpenFolder("output");
  const dest = await client.pickExportFolder!();
  await client.workspace!("ds", {
    op: "plan",
    operation: "export",
    destination_grant_id: dest.grant_id,
  });
  expect(bodies.at(-2)).toMatchObject({
    op: "destination",
    output_grant_id: "dest",
  });
  expect(bodies.at(-1)).toMatchObject({
    op: "plan",
    output_grant_id: "out",
    ticket: "single",
    grant_id: "source",
  });
  await client.localEdits!("sid", 1, { op: "cancel", preview_id: "p" });
  expect(bodies.at(-2)).toMatchObject({
    validate_only: true,
    grant_id: "source",
  });
  expect(bodies.at(-1)).toMatchObject({
    op: "cancel",
    base_revision: 1,
    grant_id: "source",
  });
});
it("keeps nested payload keys in the Rust bridge", async () => {
  const invoke = vi.fn(async () => ({}));
  vi.stubGlobal("__TAURI_INTERNALS__", { invoke });
  const client = createTauriHost();
  await client.datasetsOpen("source");
  await client.localEdits!("s", 4, { op: "apply", preview_id: "p" });
  expect(invoke).toHaveBeenLastCalledWith("sessions_local_edits", {
    sessionId: "s",
    payload: expect.objectContaining({
      base_revision: 4,
      grant_id: "source",
      preview_id: "p",
    }),
  });
});

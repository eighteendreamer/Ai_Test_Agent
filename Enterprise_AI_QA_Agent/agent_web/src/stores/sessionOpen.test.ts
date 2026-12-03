// @vitest-environment jsdom
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../services/api";
import type { SessionDetail } from "../types";
import { useSessionStore } from "./session";

function detail(id: string): SessionDetail {
  return { id, title: id, status: "interrupted", mode_key: "api_testing", messages: [
    { id: `${id}-message`, role: "user", content: id, created_at: "2026-12-03T00:00:00Z", metadata: {} },
  ], pending_approvals: [], framework_approval_progress: [], metadata: {} } as unknown as SessionDetail;
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.spyOn(api, "listAgents").mockResolvedValue([]);
  vi.spyOn(api, "listTools").mockResolvedValue([]);
  vi.spyOn(api, "listModes").mockResolvedValue([]);
});
afterEach(() => vi.restoreAllMocks());

function setup() {
  const store = useSessionStore();
  vi.spyOn(store, "refreshToolingData").mockResolvedValue();
  vi.spyOn(store, "connectEvents").mockImplementation(() => {});
  return store;
}

it("boots the exact persisted session without creating or mutating a Turn", async () => {
  const store = setup();
  const get = vi.spyOn(api, "getSession").mockResolvedValue(detail("original-failed"));
  const create = vi.spyOn(api, "createSession");
  await store.bootstrap("original-failed");
  expect(get).toHaveBeenCalledWith("original-failed");
  expect(create).not.toHaveBeenCalled();
  expect(store.session?.id).toBe("original-failed");
  expect(store.messages.map(item => item.id)).toEqual(["original-failed-message"]);
  expect(store.connectEvents).toHaveBeenCalledOnce();
});

it("does not substitute a new session when the requested history is unavailable", async () => {
  const store = setup();
  vi.spyOn(api, "getSession").mockRejectedValue(new Error("Session not found"));
  const create = vi.spyOn(api, "createSession");
  await store.bootstrap("missing-session");
  expect(create).not.toHaveBeenCalled();
  expect(store.session).toBeNull();
  expect(store.error).toBe("Session not found");
});

it("clears the previous adjudication scope and ignores an older navigation response", async () => {
  const store = setup();
  store.applySession(detail("old-session"));
  let finishOld!: (value: SessionDetail) => void;
  vi.spyOn(api, "getSession").mockImplementation(async (id) => id === "slow-session"
    ? new Promise<SessionDetail>(resolve => { finishOld = resolve; }) : detail(id));
  const first = store.openSession("slow-session");
  expect(store.session).toBeNull();
  expect(store.messages).toEqual([]);
  await store.openSession("selected-session");
  finishOld(detail("slow-session")); await first;
  expect(store.session?.id).toBe("selected-session");
  expect(store.messages.map(item => item.id)).toEqual(["selected-session-message"]);
  expect(store.connectEvents).toHaveBeenCalledOnce();
});

it.each([false, true])("keeps a late send receipt/error in its original session (failure=%s)", async (failure) => {
  const store = setup();
  store.applySession(detail("old-session"));
  vi.spyOn(store, "ensureEventStreamConnected").mockImplementation(() => {});
  let finish!: (value: never) => void;
  let reject!: (error: Error) => void;
  vi.spyOn(api, "sendMessage").mockImplementation(() => new Promise<never>((resolve, fail) => { finish = resolve; reject = fail; }));
  vi.spyOn(api, "getSession").mockResolvedValue(detail("selected-session"));
  const sending = store.sendMessage("original input");
  await store.openSession("selected-session");
  if (failure) reject(new Error("original session error"));
  else finish({ session: detail("old-session"), task: { id: "old-task" }, events: [] } as never);
  await sending;
  expect(store.session?.id).toBe("selected-session");
  expect(store.messages.map(item => item.id)).toEqual(["selected-session-message"]);
  expect(store.error).toBe("");
});

it.each(["preferences", "interrupt", "pause", "resume", "replay"] as const)(
  "ignores a late %s response after navigating to another session", async (operation) => {
    const store = setup();
    const original = { ...detail("old-session"), status: "running", is_resumable: true } as SessionDetail;
    store.applySession(original);
    const method = { preferences: "updateSession", interrupt: "interruptSession", pause: "pauseSession",
      resume: "resumeSession", replay: "replaySession" }[operation] as
      "updateSession" | "interruptSession" | "pauseSession" | "resumeSession" | "replaySession";
    let finish!: (value: never) => void;
    vi.spyOn(api, method).mockImplementation(() => new Promise<never>(resolve => { finish = resolve; }));
    vi.spyOn(api, "getSession").mockResolvedValue(detail("selected-session"));
    const request = operation === "preferences" ? store.persistSessionPreferences({ mode_key: "default" })
      : operation === "interrupt" ? store.interruptCurrentTurn() : operation === "pause" ? store.pauseCurrentTurn()
        : operation === "resume" ? store.resumeCurrentSession() : store.loadReplayTimeline();
    await store.openSession("selected-session");
    finish((operation === "resume" ? { session: original, events: [] }
      : operation === "replay" ? { events: [{ id: "old-event" }] } : original) as never);
    await request;
    expect(store.session?.id).toBe("selected-session");
    expect(store.replayTimeline).toEqual([]);
    expect(store.activity).toEqual([]);
  });

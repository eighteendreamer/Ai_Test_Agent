// @vitest-environment jsdom
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "../services/api";
import * as notifications from "../services/desktopNotifications";
import type { SessionDetail } from "../types";
import { useGeneralSettingsStore } from "./generalSettings";
import { useSessionStore } from "./session";

class FakeEventSource {
  static instances: FakeEventSource[] = [];

  onmessage: ((event: MessageEvent<string>) => void) | null = null;
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  readyState = 1;

  constructor(readonly url: string) {
    FakeEventSource.instances.push(this);
  }

  close() {
    this.readyState = 2;
  }

  emit(type: string, payload: Record<string, unknown> = {}, id = `event-${type}`) {
    const event = {
      id,
      type,
      session_id: "session-1",
      timestamp: "2026-09-27T00:00:00Z",
      payload,
    };
    this.onmessage?.({ data: JSON.stringify(event), lastEventId: event.id } as MessageEvent<string>);
  }
}

describe("session SSE refresh after durable state changes", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    FakeEventSource.instances = [];
    vi.stubGlobal("EventSource", FakeEventSource);
    vi.useFakeTimers();
  });

  afterEach(() => {
    notifications.clearNotificationHistory();
    useSessionStore().stopWatcher();
    useSessionStore().disconnectEvents();
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it.each([
    ["approval.decision_queued", true],
    ["approval.decision_delivered", true],
    ["approval.decision_applied", true],
    ["runtime.turn_completed", true],
    ["runtime.turn_failed", true],
    ["runtime.turn_interrupted", true],
    ["turn.paused", true],
    ["runtime.resume_queued", true],
    ["runtime.resumable_snapshot_saved", true],
    ["worker.interrupted", false],
    ["session.post_commit_effect_failed", false],
  ])("refreshes the session for %s", async (type, includeTooling) => {
    const store = useSessionStore();
    const oldSession = {
      id: "session-1",
      title: "SSE test",
      status: "waiting_approval",
      messages: [],
      pending_approvals: [{ id: "approval-1", status: "pending" }],
      metadata: {},
    } as unknown as SessionDetail;
    store.session = oldSession;
    const refreshedSession = {
      ...oldSession,
      status: "completed",
      pending_approvals: [],
    } as SessionDetail;
    const getSession = vi.spyOn(api, "getSession").mockResolvedValue(refreshedSession);
    const refreshTooling = vi.spyOn(store, "refreshToolingData").mockResolvedValue();

    store.connectEvents();
    expect(FakeEventSource.instances[0].url).toContain("/api/v1/sessions/session-1/events");
    FakeEventSource.instances[0].emit(type);
    await vi.advanceTimersByTimeAsync(220);

    expect(getSession).toHaveBeenCalledWith("session-1");
    expect(store.session?.status).toBe("completed");
    expect(store.pendingApprovals).toEqual([]);
    expect(refreshTooling).toHaveBeenCalledWith(includeTooling);
  });

  it("refreshes both approval waits without sending an early completion notification", async () => {
    vi.useRealTimers();
    const store = useSessionStore();
    store.session = {
      id: "session-1", title: "Approval", status: "waiting_approval", messages: [], pending_approvals: [], metadata: {},
    } as unknown as SessionDetail;
    const refresh = vi.spyOn(store, "scheduleRefresh").mockImplementation(() => {});
    const notify = vi.spyOn(notifications, "notifySessionComplete").mockImplementation(() => {});
    store.connectEvents();
    const source = FakeEventSource.instances[0];
    for (const count of [2, 1, 0]) {
      source.emit("turn.completed", {
        turn_id: "pair", session_status: count ? "waiting_approval" : "completed", approval_count: count,
      }, `pair-${count}`);
      await vi.dynamicImportSettled();
      expect(refresh).toHaveBeenLastCalledWith(true);
      expect(refresh).toHaveBeenCalledTimes(3 - count);
      expect(notify).toHaveBeenCalledTimes(count ? 0 : 1);
    }
    expect(notify).toHaveBeenCalledWith("session-1", expect.objectContaining({ title: "Approval" }));
  });

  it("notifies each settled Turn once across waits, duplicate receipts and later Turns", async () => {
    vi.useRealTimers();
    const notify = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("qaAgentDesktop", { isDesktop: true, notify });
    useGeneralSettingsStore().$patch({
      notificationPermissionStatus: "granted", notifySessionCompleteWhenAway: true, notificationsAwayOnly: false,
    });
    const store = useSessionStore();
    store.session = {
      id: "session-1", title: "Two turns", status: "running", pending_approvals: [], messages: [], metadata: {},
    } as unknown as SessionDetail;
    vi.spyOn(store, "scheduleRefresh").mockImplementation(() => {});
    store.connectEvents();
    const source = FakeEventSource.instances[0];
    source.emit("turn.paused", { turn_id: "first" }, "pause");
    source.emit("turn.completed", { turn_id: "first", session_status: "waiting_approval" }, "wait");
    await vi.dynamicImportSettled();
    expect(notify).not.toHaveBeenCalled();
    source.emit("turn.completed", { turn_id: "first", session_status: "completed" }, "done");
    source.emit("turn.completed", { turn_id: "first", session_status: "completed" }, "done-again");
    await vi.dynamicImportSettled();
    expect(notify).toHaveBeenCalledTimes(1);
    source.emit("turn.failed", { turn_id: "second" }, "failed");
    source.emit("turn.completed", { turn_id: "first" }, "replay");
    await vi.dynamicImportSettled();
    expect(notify).toHaveBeenCalledTimes(2);
    expect(notify.mock.calls[1][0].body).toContain("执行失败");
    expect(notify.mock.calls[1][0].tag).not.toBe(notify.mock.calls[0][0].tag);
  });

  it("keeps the notification preview bound to the original session and turn during a switch", async () => {
    vi.useRealTimers();
    const store = useSessionStore();
    store.session = {
      id: "session-1", title: "First session", status: "running", messages: [], pending_approvals: [], metadata: {},
    } as unknown as SessionDetail;
    store.messages = ["first", "second"].map((turn_id) => ({
      id: turn_id, role: "assistant", content: `Answer ${turn_id}`, metadata: { turn_id },
      created_at: "2026-09-27T00:00:00Z",
    }));
    vi.spyOn(store, "scheduleRefresh").mockImplementation(() => {});
    const notify = vi.spyOn(notifications, "notifySessionComplete").mockImplementation(() => {});
    store.connectEvents();
    FakeEventSource.instances[0].emit("turn.completed", { turn_id: "first", session_status: "completed" });
    store.session = { ...store.session, id: "session-2", title: "Different session" };
    store.messages = [];
    await vi.dynamicImportSettled();
    expect(notify).toHaveBeenCalledWith("session-1", {
      title: "First session", body: "已完成 · Answer first", turnId: "first",
    });
  });

  it("does not merge the previous Session's queued resume into the active Session", () => {
    const store = useSessionStore();
    store.session = { id: "session-1", pending_approvals: [], messages: [], metadata: {} } as unknown as SessionDetail;
    store.connectEvents();
    const previous = FakeEventSource.instances[0];
    store.applySession({ ...store.session, id: "session-2" });
    store.connectEvents();
    const refresh = vi.spyOn(store, "scheduleRefresh").mockImplementation(() => {});
    previous.emit("runtime.resume_queued");
    expect(store.activity).toEqual([]);
    expect(refresh).not.toHaveBeenCalled();
  });

  it("stops periodic refresh after repeated missing-session failures", async () => {
    const store = useSessionStore();
    store.session = {
      id: "session-1", title: "Deleted session", status: "running",
      messages: [], pending_approvals: [], metadata: {},
    } as unknown as SessionDetail;
    const getSession = vi.spyOn(api, "getSession").mockRejectedValue(new Error("Session not found"));

    store.startWatcher();
    await vi.advanceTimersByTimeAsync(55000);
    expect(store.watcherFailures).toBe(10);
    const callsAtLimit = getSession.mock.calls.length;
    await vi.advanceTimersByTimeAsync(15000);
    expect(getSession).toHaveBeenCalledTimes(callsAtLimit);
  });

  it("retains the completed answer while showing a post-commit effect failure", () => {
    const store = useSessionStore();
    const answer = { id: "answer", role: "assistant", content: "Committed answer" };
    store.session = {
      id: "session-1", title: "Committed session", status: "completed",
      messages: [answer], pending_approvals: [], metadata: {},
    } as unknown as SessionDetail;
    const refresh = vi.spyOn(store, "scheduleRefresh").mockImplementation(() => {});
    store.connectEvents();
    FakeEventSource.instances[0].emit("session.post_commit_effect_failed");
    expect(store.activity[0].type).toBe("session.post_commit_effect_failed");
    expect(store.session?.status).toBe("completed");
    expect(store.watcherPhase).toBe("completed");
    expect(store.session?.messages).toEqual([answer]);
    expect(store.error).toBe("");
    expect(refresh).toHaveBeenCalledWith(false);
  });

  it("clears the exhausted SSE error after an explicit connection succeeds", () => {
    const store = useSessionStore();
    store.session = {
      id: "session-1", title: "Recovered session", status: "running",
      messages: [], pending_approvals: [], metadata: {},
    } as unknown as SessionDetail;
    store.error = "事件流连续断开，已停止自动重连。请手动重试或刷新页面。";

    store.connectEvents(true);
    FakeEventSource.instances[0].onopen?.();

    expect(store.error).toBe("");
  });

  it("refreshes durable facts on SSE reconnect even when no event was replayed", () => {
    const store = useSessionStore();
    store.session = { id: "session-1", pending_approvals: [], messages: [], metadata: {} } as unknown as SessionDetail;
    const refresh = vi.spyOn(store, "scheduleRefresh").mockImplementation(() => {});
    store.connectEvents(true);
    FakeEventSource.instances[0].onopen?.();
    expect(refresh).toHaveBeenCalledWith(true);
  });
});

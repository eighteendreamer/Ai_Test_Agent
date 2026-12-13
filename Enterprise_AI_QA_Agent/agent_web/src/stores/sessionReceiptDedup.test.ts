// @vitest-environment jsdom
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "../services/api";
import type { AgentTaskAccepted, ExecutionEvent, SessionDetail } from "../types";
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

  close() { this.readyState = 2; }

  emit(event: ExecutionEvent) {
    this.onmessage?.({ data: JSON.stringify(event), lastEventId: event.id } as MessageEvent<string>);
  }
}

function acceptedReceipt(event: ExecutionEvent): AgentTaskAccepted {
  const createdAt = "2026-09-29T00:00:00Z";
  const session = {
    id: "session-1", title: "Receipt test", status: "idle", messages: [],
    pending_approvals: [], metadata: {},
  } as unknown as SessionDetail;
  return {
    session,
    events: [event],
    output: {
      id: "receipt_task-1", role: "system", content: "任务已接收，执行状态请查看编排轨迹。",
      created_at: createdAt, metadata: { persist_transcript: false },
    },
    task: {
      id: "task-1", operation: "message", session_id: "session-1", turn_id: "turn-1",
      request_id: "req-1", trace_id: "trace-1", status: "queued", priority: 50,
      attempt_no: 0, created_at: createdAt, updated_at: createdAt,
    },
  };
}

function queuedResume() {
  const receipt = acceptedReceipt({
    id: "resume-event", type: "runtime.resume_queued", session_id: "session-1",
    timestamp: "2026-09-29T00:00:00Z", payload: { task_id: "task-1", snapshot_id: "snapshot-1" },
  });
  receipt.task.operation = "manual_resume";
  receipt.session = { ...receipt.session, status: "paused", control_state: "queued",
    event_count: 11, snapshot_count: 1, is_resumable: false };
  const paused = { ...receipt.session, control_state: "paused", event_count: 10, is_resumable: true };
  return { paused, receipt };
}

describe("HTTP receipt and SSE event deduplication", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    FakeEventSource.instances = [];
    vi.stubGlobal("EventSource", FakeEventSource);
  });

  afterEach(() => {
    useSessionStore().stopWatcher();
    useSessionStore().disconnectEvents();
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it.each(["receipt-first", "sse-first"])("shows one durable event when %s", async (order) => {
    const store = useSessionStore();
    const event: ExecutionEvent = {
      id: `session-created-${order}`, type: "session.created", session_id: "session-1",
      timestamp: "2026-09-29T00:00:00Z", payload: {},
    };
    const receipt = acceptedReceipt(event);
    store.session = receipt.session;
    store.connectEvents();
    let resolveReceipt: (value: AgentTaskAccepted) => void = () => {};
    vi.spyOn(api, "sendMessage").mockImplementation(() => new Promise((resolve) => {
      resolveReceipt = resolve;
    }));

    const submitted = store.sendMessage("run a check");
    const source = FakeEventSource.instances[0];
    expect(source.url).toContain("/api/v1/sessions/session-1/events");
    expect(source.onmessage).toBeTypeOf("function");
    if (order === "receipt-first") {
      resolveReceipt(receipt);
      await submitted;
      expect(store.activity.filter((item) => item.id === event.id)).toHaveLength(1);
      source.emit(event);
    } else {
      source.emit(event);
      expect(store.activity.filter((item) => item.id === event.id)).toHaveLength(1);
      resolveReceipt(receipt);
      await submitted;
    }

    expect(store.activity.filter((item) => item.id === event.id)).toHaveLength(1);
  });

  it("admits one resume per pending click and releases the action after an error", async () => {
    const { paused, receipt } = queuedResume();
    const store = useSessionStore();
    store.applySession(paused);
    let reject!: (error: Error) => void;
    const resume = vi.spyOn(api, "resumeSession")
      .mockReturnValueOnce(new Promise((_, fail) => { reject = fail; })).mockResolvedValue(receipt);
    const first = store.resumeCurrentSession();
    await store.resumeCurrentSession();
    reject(new Error("resume unavailable"));
    await first;
    expect(resume).toHaveBeenCalledOnce();
    expect(store.error).toBe("resume unavailable");
    await store.resumeCurrentSession();
    expect(resume).toHaveBeenCalledTimes(2);
    expect(store.session?.is_resumable).toBe(false);
  });

  it("does not reopen a queued resume when an earlier GET returns", async () => {
    vi.useFakeTimers();
    const { paused, receipt } = queuedResume();
    const store = useSessionStore();
    store.applySession(paused);
    let release!: (value: SessionDetail) => void;
    vi.spyOn(api, "getSession").mockReturnValueOnce(new Promise(resolve => { release = resolve; }))
      .mockResolvedValue({ ...receipt.session, status: "waiting_approval", event_count: 14, snapshot_count: 2 });
    vi.spyOn(store, "refreshToolingData").mockResolvedValue();
    const resume = vi.spyOn(api, "resumeSession").mockResolvedValue(receipt);
    const stale = store.refreshSession();
    await store.resumeCurrentSession();
    release(paused);
    await stale;
    expect(store.session?.is_resumable).toBe(false);
    await store.resumeCurrentSession();
    expect(resume).toHaveBeenCalledOnce();
    await vi.advanceTimersByTimeAsync(220);
    expect(store.session?.status).toBe("waiting_approval");
  });

  it("keeps a later worker projection when the 202 receipt is delayed", async () => {
    const { paused, receipt } = queuedResume();
    const store = useSessionStore();
    store.applySession(paused);
    let release!: (value: AgentTaskAccepted) => void;
    vi.spyOn(api, "resumeSession").mockReturnValueOnce(new Promise(resolve => { release = resolve; }));
    const pending = store.resumeCurrentSession();
    store.applySession({ ...receipt.session, status: "waiting_approval", event_count: 14, snapshot_count: 2 });
    release(receipt);
    await pending;
    expect(store.session?.status).toBe("waiting_approval");
    expect(store.activity.map(item => item.id)).toEqual(["resume-event"]);
  });

  it.each(["pause", "interrupt"] as const)("keeps %s intent when a pre-control GET arrives late", async (operation) => {
    const store = useSessionStore();
    const { paused } = queuedResume();
    const running = { ...paused, status: "running" as const, control_state: "running", is_resumable: false };
    store.applySession(running);
    let release!: (value: SessionDetail) => void;
    vi.spyOn(api, "getSession").mockReturnValueOnce(new Promise(resolve => { release = resolve; }));
    vi.spyOn(store, "refreshToolingData").mockResolvedValue();
    const control = operation === "pause" ? "pause_requested" : "interrupt_requested";
    vi.spyOn(api, operation === "pause" ? "pauseSession" : "interruptSession")
      .mockResolvedValue({ ...running, control_state: control, event_count: 11 });
    const stale = store.refreshSession();
    if (operation === "pause") await store.pauseCurrentTurn();
    else await store.interruptCurrentTurn();
    release(running);
    await stale;
    expect(store.session?.control_state).toBe(control);
  });

  it("deduplicates events in a manual resume receipt", async () => {
    const store = useSessionStore();
    const event: ExecutionEvent = {
      id: "session-created-before-resume", type: "session.created", session_id: "session-1",
      timestamp: "2026-09-29T00:00:00Z", payload: {},
    };
    const receipt = acceptedReceipt(event);
    store.session = { ...receipt.session, is_resumable: true };
    store.connectEvents();
    vi.spyOn(api, "resumeSession").mockResolvedValue(receipt);

    await store.resumeCurrentSession();
    FakeEventSource.instances[0].emit(event);

    expect(store.activity.filter((item) => item.id === event.id)).toHaveLength(1);
  });

  it("submits a separate cooperative pause request for a running session", async () => {
    const store = useSessionStore();
    const receipt = acceptedReceipt({
      id: "pause-request-event", type: "runtime.pause_requested", session_id: "session-1",
      timestamp: "2026-09-29T00:00:00Z", payload: {},
    });
    store.session = { ...receipt.session, status: "running" };
    const pauseReceipt = { ...store.session, control_state: "pause_requested" };
    const pause = vi.spyOn(api, "pauseSession").mockResolvedValue(pauseReceipt);

    await store.pauseCurrentTurn();

    expect(pause).toHaveBeenCalledExactlyOnceWith("session-1", "用户请求在当前安全检查点暂停。");
    expect(store.session?.control_state).toBe("pause_requested");
    expect(store.session?.is_interrupted).not.toBe(true);
  });
});

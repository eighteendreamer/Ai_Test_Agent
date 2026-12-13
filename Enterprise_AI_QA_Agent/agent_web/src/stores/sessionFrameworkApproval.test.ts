// @vitest-environment jsdom
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "../services/api";
import type { AgentTaskAccepted, SessionDetail } from "../types";
import { useSessionStore } from "./session";

function detail(phase = "awaiting_decision"): SessionDetail {
  return {
    id: "session-1", title: "Native approval", status: "waiting_approval", messages: [], metadata: {},
    pending_approvals: (phase === "awaiting_decision" ? ["A", "B"] : ["A"]).map((id) => ({
      id, session_id: "session-1", tool_key: "inspect", tool_name: id, status: "pending",
      reason: "Inspect value", created_at: "2026-10-26T00:00:00Z", metadata: {},
    })),
    framework_approval_progress: [{ approval_id: "B", turn_id: "turn-1", tool_key: "inspect", tool_name: "B",
      phase, decision: phase === "awaiting_decision" ? "pending" : "approved", tool_status: "waiting_approval" }],
  } as unknown as SessionDetail;
}

describe("durable framework approval progress", () => {
  beforeEach(() => { setActivePinia(createPinia()); vi.useFakeTimers(); });
  afterEach(() => {
    useSessionStore().stopWatcher(); useSessionStore().disconnectEvents();
    vi.useRealTimers(); vi.restoreAllMocks();
  });

  it.each(["approved", "denied"] as const)("does not submit %s for a paused native sibling", async (decision) => {
    const store = useSessionStore();
    const paused = detail();
    paused.status = "paused";
    paused.pending_approvals = paused.pending_approvals.filter(item => item.id === "B");
    paused.pending_approvals[0].metadata.framework_binding_id = "binding-1";
    store.applySession(paused);
    const submit = vi.spyOn(api, "resolveApproval").mockRejectedValue(new Error("unexpected decision"));
    await store.resolveApproval("B", decision);
    expect(submit).not.toHaveBeenCalled();
    expect(store.pendingApprovals.map(item => item.id)).toEqual(["B"]);
    expect(store.isResolvingApproval("B")).toBe(false);
  });

  it.each(["approved", "denied"] as const)("shows an accepted %s decision without claiming execution", async (decision) => {
    const store = useSessionStore();
    store.applySession(detail());
    store.applyStreamingEvent({ id: "blocked", type: "tool.execution_blocked", session_id: "session-1",
      timestamp: "2026-10-26T00:00:00Z", payload: { approval_id: "B", tool_key: "inspect" } });
    const accepted = detail("decision_submitted");
    accepted.framework_approval_progress![0].decision = decision;
    vi.spyOn(api, "resolveApproval").mockResolvedValue({ session: accepted, events: [],
      task: { id: "task-B", status: "queued" } } as unknown as Awaited<ReturnType<typeof api.resolveApproval>>);
    await store.resolveApproval("B", decision);
    expect(store.session?.framework_approval_progress?.[0].phase).toBe("decision_submitted");
    expect(store.pendingApprovals.map((item) => item.id)).toEqual(["A"]);
    expect(JSON.parse(store.messages[0].content).status).toBe("decision_submitted");
    expect(store.messages[0].metadata.tool_progress_finalized).toBe("false");
  });

  it("discards a GET started before decision admission, then reads the latest durable phase", async () => {
    const store = useSessionStore();
    store.applySession(detail());
    let release!: (value: SessionDetail) => void;
    vi.spyOn(api, "getSession").mockReturnValueOnce(new Promise((resolve) => { release = resolve; }))
      .mockResolvedValue(detail("executing"));
    vi.spyOn(store, "refreshToolingData").mockResolvedValue();
    vi.spyOn(api, "resolveApproval").mockResolvedValue({ session: detail("decision_submitted"), events: [],
      task: { id: "task-B", status: "queued" } } as unknown as Awaited<ReturnType<typeof api.resolveApproval>>);
    const stale = store.refreshSession();
    await store.resolveApproval("B", "approved");
    release(detail()); await stale;
    expect(store.session?.framework_approval_progress?.[0].phase).toBe("decision_submitted");
    await vi.advanceTimersByTimeAsync(120);
    expect(store.session?.framework_approval_progress?.[0].phase).toBe("executing");
  });

  it.each(["executing", "applying_result", "applied", "recovery_required"])("reconstructs %s from GET after reload", async (phase) => {
    const store = useSessionStore();
    store.applySession(detail());
    vi.spyOn(api, "getSession").mockResolvedValue(detail(phase));
    vi.spyOn(store, "refreshToolingData").mockResolvedValue();
    await store.refreshSession();
    expect(store.session?.framework_approval_progress?.[0].phase).toBe(phase);
    expect(store.pendingApprovals.map((item) => item.id)).toEqual(["A"]);
  });

  it("records the persisted observer reference without resolving the unknown approval", async () => {
    const store = useSessionStore();
    const current = detail("recovery_required");
    current.framework_approval_progress![0].tool_key = "api-test-runner";
    current.framework_approval_progress![0].effect_observations = [];
    store.applySession(current);
    const observation = {
      observer_tool_job_id: "observer-job", observed_at: "2026-11-23T08:00:00Z", authoritative: false,
    } as const;
    const record = vi.spyOn(api, "recordFrameworkApprovalTargetObservation")
      .mockResolvedValue(observation as Awaited<ReturnType<typeof api.recordFrameworkApprovalTargetObservation>>);
    const refresh = vi.spyOn(store, "scheduleRefresh").mockImplementation(() => {});
    let releaseStaleRead!: (value: SessionDetail) => void;
    vi.spyOn(api, "getSession").mockReturnValueOnce(new Promise((resolve) => { releaseStaleRead = resolve; }));
    const staleRead = store.refreshSession();

    await expect(store.recordFrameworkApprovalTargetObservation("B", " observer-job ")).resolves.toBe(true);
    releaseStaleRead(current);
    await staleRead;

    expect(record).toHaveBeenCalledExactlyOnceWith("session-1", "B", "observer-job");
    expect(store.session?.framework_approval_progress?.[0].phase).toBe("recovery_required");
    expect(store.session?.framework_approval_progress?.[0].effect_observations).toEqual([observation]);
    expect(refresh).toHaveBeenCalledExactlyOnceWith(false, 120);
    expect(store.error).toBe("");
  });

  it("keeps observation registration failures visible and does not add evidence", async () => {
    const store = useSessionStore();
    const current = detail("recovery_required");
    current.framework_approval_progress![0].effect_observations = [];
    store.applySession(current);
    vi.spyOn(api, "recordFrameworkApprovalTargetObservation").mockRejectedValue(new Error("Observer ToolJob is incomplete"));

    await expect(store.recordFrameworkApprovalTargetObservation("B", "observer-job")).resolves.toBe(false);

    expect(store.error).toBe("Observer ToolJob is incomplete");
    expect(store.session?.framework_approval_progress?.[0].effect_observations).toEqual([]);
  });

  it("invalidates a read between two overlapping decision responses", async () => {
    const store = useSessionStore(); store.applySession(detail());
    type Receipt = Awaited<ReturnType<typeof api.resolveApproval>>;
    let finishA!: (value: Receipt) => void;
    let finishB!: (value: Receipt) => void;
    vi.spyOn(api, "resolveApproval").mockReturnValueOnce(new Promise((resolve) => { finishA = resolve; }))
      .mockReturnValueOnce(new Promise((resolve) => { finishB = resolve; }));
    const a = store.resolveApproval("A", "approved");
    const b = store.resolveApproval("B", "approved");
    const acceptedA = detail();
    acceptedA.framework_approval_progress = [{ ...detail("decision_submitted").framework_approval_progress![0], approval_id: "A" }];
    finishA({ session: acceptedA, events: [], task: { id: "task-A" } } as unknown as Receipt); await a;
    let release!: (value: SessionDetail) => void;
    vi.spyOn(api, "getSession").mockReturnValue(new Promise((resolve) => { release = resolve; }));
    vi.spyOn(store, "refreshToolingData").mockResolvedValue();
    const stale = store.refreshSession();
    finishB({ session: detail("decision_submitted"), events: [], task: { id: "task-B" } } as unknown as Receipt); await b;
    release(detail()); await stale;
    expect(store.session?.framework_approval_progress?.map((item) => item.phase)).toEqual(["decision_submitted", "decision_submitted"]);
    expect(store.pendingApprovals).toEqual([]);
  });

  it("does not restart refresh after watcher stop during a decision request", async () => {
    const store = useSessionStore(); store.applySession(detail());
    let release!: (value: Awaited<ReturnType<typeof api.resolveApproval>>) => void;
    vi.spyOn(api, "resolveApproval").mockReturnValue(new Promise((resolve) => { release = resolve; }));
    const get = vi.spyOn(api, "getSession");
    const pending = store.resolveApproval("B", "approved"); store.stopWatcher();
    release({ session: detail("decision_submitted"), events: [], task: { id: "task-B" } } as unknown as Awaited<ReturnType<typeof api.resolveApproval>>);
    await pending; await vi.advanceTimersByTimeAsync(200);
    expect(get).not.toHaveBeenCalled();
  });

  it("keeps a newer durable result when an earlier POST receipt arrives late", async () => {
    const store = useSessionStore(); store.applySession(detail());
    let release!: (value: Awaited<ReturnType<typeof api.resolveApproval>>) => void;
    vi.spyOn(api, "resolveApproval").mockReturnValue(new Promise((resolve) => { release = resolve; }));
    const pending = store.resolveApproval("B", "approved");
    const newer = detail("applied");
    Object.assign(newer.framework_approval_progress![0], { observed_at: "2026-10-26T00:00:02Z" });
    store.applySession(newer);
    const older = detail("decision_submitted");
    Object.assign(older.framework_approval_progress![0], { observed_at: "2026-10-26T00:00:01Z" });
    release({ session: older, events: [], task: { id: "task-B" } } as unknown as Awaited<ReturnType<typeof api.resolveApproval>>);
    await pending;
    expect(store.session?.framework_approval_progress?.[0].phase).toBe("applied");
  });
});

function formalDetail(phase = "awaiting_decision", source = "test_run_agent_execution"): SessionDetail {
  const session = detail(phase);
  session.pending_approvals.forEach((approval) => {
    approval.metadata = { source, run_item_id: "item-1" };
  });
  return session;
}

function formalReceipt(approvalId = "B", decision: "approved" | "denied" = "approved"): AgentTaskAccepted {
  const session = formalDetail("decision_submitted");
  Object.assign(session.framework_approval_progress![0], { approval_id: approvalId, decision });
  const createdAt = "2026-10-26T00:00:00Z";
  return { session, events: [],
    output: { id: `receipt-task-${approvalId}`, role: "system", content: "Decision queued",
      created_at: createdAt, metadata: { persist_transcript: false, context_eligible: false } },
    task: { id: `task-${approvalId}`, operation: "case_approval", session_id: session.id, turn_id: "turn-1",
      request_id: "original-request", trace_id: "original-trace", run_id: "run-1", run_item_id: "item-1",
      reference_id: approvalId, parent_task_id: "original-task", status: "queued", priority: 50,
      attempt_no: 0, created_at: createdAt, updated_at: createdAt } };
}

describe("formal run item decision receipts", () => {
  beforeEach(() => { setActivePinia(createPinia()); vi.useFakeTimers(); });
  afterEach(() => {
    useSessionStore().stopWatcher(); useSessionStore().disconnectEvents();
    vi.useRealTimers(); vi.restoreAllMocks();
  });

  it.each([
    ["test_run_agent_execution", "approved"], ["test_run_agent_execution", "denied"],
    ["test_run_case_execution", "approved"], ["test_run_case_execution", "denied"],
  ] as const)("consumes %s %s admission without reporting an execution result", async (source, decision) => {
    const store = useSessionStore(); store.applySession(formalDetail("awaiting_decision", source));
    store.applyStreamingEvent({ id: "blocked-B", type: "tool.execution_blocked", session_id: "session-1",
      timestamp: "2026-10-26T00:00:00Z", payload: { approval_id: "B", tool_key: "inspect" } });
    const formal = vi.spyOn(api, "resolveTestRunItemApproval").mockResolvedValue(
      formalReceipt("B", decision));
    const generic = vi.spyOn(api, "resolveApproval");
    await store.resolveApproval("B", decision);
    expect(formal).toHaveBeenCalledWith("item-1", "B", decision, undefined);
    expect(generic).not.toHaveBeenCalled();
    expect(store.session?.framework_approval_progress?.[0].phase).toBe("decision_submitted");
    expect(store.pendingApprovals.map((item) => item.id)).toEqual(["A"]);
    expect(JSON.parse(store.messages[0].content).status).toBe("decision_submitted");
    expect(store.messages[0].metadata.tool_progress_finalized).toBe("false");
  });

  it("invalidates a formal GET captured before admission and then refreshes durable progress", async () => {
    const store = useSessionStore(); store.applySession(formalDetail());
    let release!: (value: SessionDetail) => void;
    vi.spyOn(api, "getSession").mockReturnValueOnce(new Promise((resolve) => { release = resolve; }))
      .mockResolvedValue(formalDetail("executing"));
    vi.spyOn(store, "refreshToolingData").mockResolvedValue();
    vi.spyOn(api, "resolveTestRunItemApproval").mockResolvedValue(
      formalReceipt());
    const stale = store.refreshSession();
    await store.resolveApproval("B", "approved"); release(formalDetail()); await stale;
    expect(store.session?.framework_approval_progress?.[0].phase).toBe("decision_submitted");
    await vi.advanceTimersByTimeAsync(120);
    expect(store.session?.framework_approval_progress?.[0].phase).toBe("executing");
  });

  it("preserves each overlapping formal decision when their receipt snapshots disagree", async () => {
    const store = useSessionStore(); store.applySession(formalDetail());
    type Receipt = Awaited<ReturnType<typeof api.resolveTestRunItemApproval>>;
    let finishA!: (value: Receipt) => void;
    let finishB!: (value: Receipt) => void;
    vi.spyOn(api, "resolveTestRunItemApproval").mockReturnValueOnce(new Promise((resolve) => { finishA = resolve; }))
      .mockReturnValueOnce(new Promise((resolve) => { finishB = resolve; }));
    const a = store.resolveApproval("A", "approved");
    const b = store.resolveApproval("B", "denied");
    finishA(formalReceipt("A")); await a;
    finishB(formalReceipt("B", "denied")); await b;
    expect(store.session?.framework_approval_progress?.map((item) => [item.approval_id, item.phase, item.decision]))
      .toEqual([["A", "decision_submitted", "approved"], ["B", "decision_submitted", "denied"]]);
    expect(store.pendingApprovals).toEqual([]);
  });

  it("retains a newer formal result when the decision receipt arrives after it", async () => {
    const store = useSessionStore(); store.applySession(formalDetail());
    let release!: (value: Awaited<ReturnType<typeof api.resolveTestRunItemApproval>>) => void;
    vi.spyOn(api, "resolveTestRunItemApproval").mockReturnValue(new Promise((resolve) => { release = resolve; }));
    const pending = store.resolveApproval("B", "approved");
    const newer = formalDetail("applied");
    Object.assign(newer.framework_approval_progress![0], { observed_at: "2026-10-26T00:00:02Z" });
    store.applySession(newer);
    const older = formalReceipt();
    Object.assign(older.session.framework_approval_progress![0], { observed_at: "2026-10-26T00:00:01Z" });
    release(older); await pending;
    expect(store.session?.framework_approval_progress?.[0].phase).toBe("applied");
  });
});

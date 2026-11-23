// @vitest-environment jsdom
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "../services/api";
import type { SessionDetail, ToolApprovalRequest, ToolJobDetail } from "../types";
import { useSessionStore } from "./session";

function approval(): ToolApprovalRequest {
  return {
    id: "approval-1",
    session_id: "session-1",
    tool_key: "shell",
    tool_name: "Shell",
    reason: "Requires approval",
    status: "pending",
    created_at: "2026-09-30T10:00:00Z",
    metadata: {},
  };
}

function sessionDetail(overrides: Partial<SessionDetail> = {}): SessionDetail {
  return {
    id: "session-1",
    title: "Approval test",
    status: "waiting_approval",
    messages: [],
    pending_approvals: [approval()],
    metadata: {},
    ...overrides,
  } as unknown as SessionDetail;
}

describe("approval and watcher refresh lifecycle", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.useFakeTimers();
  });

  afterEach(() => {
    const store = useSessionStore();
    store.stopWatcher();
    store.disconnectEvents();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("does not restore a resolved approval from a stale scheduled refresh", async () => {
    const store = useSessionStore();
    const currentSession = sessionDetail();
    const staleSession = sessionDetail();
    store.session = currentSession;
    vi.spyOn(api, "resolveApproval").mockResolvedValue({
      ...approval(),
      status: "approved",
    });
    vi.spyOn(api, "getSession")
      .mockResolvedValueOnce(staleSession)
      .mockResolvedValueOnce(sessionDetail({ pending_approvals: [] }));
    vi.spyOn(store, "refreshToolingData").mockResolvedValue();

    await store.resolveApproval("approval-1", "approved");
    expect(store.pendingApprovals).toHaveLength(0);

    await vi.advanceTimersByTimeAsync(120);

    expect(store.pendingApprovals).toHaveLength(0);
    expect(store.resolvedApprovalIdsBySession["session-1"]).toEqual(["approval-1"]);

    await store.refreshSession();

    expect(store.pendingApprovals).toHaveLength(0);
    expect(store.resolvedApprovalIdsBySession["session-1"]).toBeUndefined();
  });

  it("invalidates an in-flight session refresh when the watcher stops", async () => {
    const store = useSessionStore();
    const currentSession = sessionDetail({
      title: "Current state",
      status: "running",
      pending_approvals: [],
    });
    const staleSession = sessionDetail({
      title: "Stale response",
      status: "completed",
      pending_approvals: [],
    });
    store.session = currentSession;
    let resolveResponse!: (session: SessionDetail) => void;
    const response = new Promise<SessionDetail>((resolve) => {
      resolveResponse = resolve;
    });
    vi.spyOn(api, "getSession").mockReturnValue(response);
    vi.spyOn(store, "refreshToolingData").mockResolvedValue();

    const refresh = store.refreshSession();
    expect(store.refreshInFlight).toBe(true);
    store.stopWatcher();
    const clearedInFlightImmediately = !store.refreshInFlight;

    resolveResponse(staleSession);
    await refresh;

    expect(clearedInFlightImmediately).toBe(true);
    expect(store.session?.title).toBe("Current state");
    expect(store.session?.status).toBe("running");
  });

  it.each(["test_run_case_execution", "test_run_agent_execution"])(
    "routes %s through the run item and displays the next approval after refresh",
    async (source) => {
      const store = useSessionStore();
      const first = approval();
      first.metadata = { source, run_item_id: "item-1" };
      const next = { ...first, id: "approval-2" };
      store.session = sessionDetail({ pending_approvals: [first] });
      const runApproval = vi.spyOn(api, "resolveTestRunItemApproval").mockResolvedValue({
        session_id: "session-1", run_id: "run-1", run_item_id: "item-1", attempt_no: 1,
        approval_id: "approval-2", tool_job_id: "job-2", summary: "Next operation needs approval",
      } as unknown as Awaited<ReturnType<typeof api.resolveTestRunItemApproval>>);
      const genericApproval = vi.spyOn(api, "resolveApproval");
      vi.spyOn(api, "getSession").mockResolvedValue(sessionDetail({ pending_approvals: [next] }));
      vi.spyOn(store, "refreshToolingData").mockResolvedValue();

      await store.resolveApproval(first.id, "approved");
      expect(runApproval).toHaveBeenCalledWith("item-1", first.id, "approved", undefined);
      expect(genericApproval).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(120);
      expect(store.error).toBe("");
      expect(store.pendingApprovals.map((item) => item.id)).toEqual([next.id]);
    },
  );

  it("does not apply tooling results returned after the watcher stops", async () => {
    const store = useSessionStore();
    store.session = sessionDetail();
    let resolveJobs!: (jobs: Awaited<ReturnType<typeof api.listToolJobs>>) => void;
    const jobsResponse = new Promise<Awaited<ReturnType<typeof api.listToolJobs>>>(
      (resolve) => {
        resolveJobs = resolve;
      },
    );
    vi.spyOn(api, "listToolJobs").mockReturnValue(jobsResponse);
    vi.spyOn(api, "listArtifacts").mockResolvedValue([]);
    vi.spyOn(api, "listVerifications").mockResolvedValue(
      {} as Awaited<ReturnType<typeof api.listVerifications>>,
    );

    const refresh = store.refreshToolingData(true);
    store.stopWatcher();
    resolveJobs([{ id: "stale-job" }] as Awaited<ReturnType<typeof api.listToolJobs>>);
    await refresh;

    expect(store.toolJobs).toEqual([]);
    expect(store.toolingRefreshInFlight).toBe(false);
  });

  it("does not select a ToolJob detail response from the previous session", async () => {
    const store = useSessionStore();
    store.session = sessionDetail({ pending_approvals: [] });
    let resolveDetail!: (detail: ToolJobDetail) => void;
    const detailResponse = new Promise<ToolJobDetail>((resolve) => {
      resolveDetail = resolve;
    });
    vi.spyOn(api, "getToolJobDetail").mockReturnValue(detailResponse);

    const inspection = store.inspectToolJob("old-session-job");
    store.applySession(sessionDetail({ id: "session-2", title: "New session", pending_approvals: [] }));
    store.selectedToolJob = null;
    resolveDetail({ id: "old-session-job", session_id: "session-1" } as ToolJobDetail);
    await inspection;

    expect(store.session?.id).toBe("session-2");
    expect(store.selectedToolJob).toBeNull();
  });

  it("keeps the most recently requested ToolJob detail when reads finish out of order", async () => {
    const store = useSessionStore();
    store.session = sessionDetail({ pending_approvals: [] });
    let resolveFirst!: (detail: ToolJobDetail) => void;
    let resolveSecond!: (detail: ToolJobDetail) => void;
    const firstResponse = new Promise<ToolJobDetail>((resolve) => { resolveFirst = resolve; });
    const secondResponse = new Promise<ToolJobDetail>((resolve) => { resolveSecond = resolve; });
    vi.spyOn(api, "getToolJobDetail").mockImplementation((_sessionId, jobId) =>
      jobId === "first-job" ? firstResponse : secondResponse,
    );

    const firstInspection = store.inspectToolJob("first-job");
    const secondInspection = store.inspectToolJob("second-job");
    resolveSecond({ id: "second-job", session_id: "session-1" } as ToolJobDetail);
    await secondInspection;
    resolveFirst({ id: "first-job", session_id: "session-1" } as ToolJobDetail);
    await firstInspection;

    expect(store.selectedToolJob?.id).toBe("second-job");
  });
});

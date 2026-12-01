import { afterEach, describe, expect, it, vi } from "vitest";

import {
  connectEvents,
  getCurrentOperator,
  adjudicateFrameworkApprovalEffect,
  getArtifactContent,
  getSession,
  getToolJobDetail,
  indexAIStreamHistory,
  pauseSession,
  recordFrameworkApprovalTargetObservation,
  resolveApproval,
} from "./sessions.api";

describe("session API path parameters", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("sends a personal Bearer separately from the human adjudication body", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => ({ id: "audit" }) });
    vi.stubGlobal("fetch", fetchMock);
    const decision = { observer_tool_job_id: "observer", observation_sha256: "a".repeat(64),
      effect_outcome: "observed_applied" as const, note: "Reviewed original operation and GET evidence" };
    await adjudicateFrameworkApprovalEffect("session?#", "approval?#", decision, "ephemeral-fixture-credential");
    expect(fetchMock).toHaveBeenCalledExactlyOnceWith(
      "/api/v1/sessions/session%3F%23/approvals/approval%3F%23/effect-adjudication", {
        method: "POST", headers: { "Content-Type": "application/json", Authorization: "Bearer ephemeral-fixture-credential" },
        body: JSON.stringify(decision),
      });
  });

  it("loads personal identity without caching or putting credentials in the URL", async () => {
    const principal = { issuer: "local", subject: "Reviewer", credential_id: "reviewer",
      permissions: ["api.access", "framework.approvals.adjudicate"] };
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => principal });
    vi.stubGlobal("fetch", fetchMock);
    expect(await getCurrentOperator("ephemeral-personal-credential")).toEqual(principal);
    expect(fetchMock).toHaveBeenCalledExactlyOnceWith("/api/v1/auth/me", {
      method: "GET", cache: "no-store",
      headers: { "Content-Type": "application/json", Authorization: "Bearer ephemeral-personal-credential" },
    });
  });

  it("encodes session and nested IDs as path segments", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true, status: 200, json: async () => ({}), text: async () => "",
    });
    vi.stubGlobal("fetch", fetchMock);
    const sessionId = "session?part#one";
    const nestedId = "item?part#two";

    await getSession(sessionId);
    await resolveApproval(sessionId, nestedId, "approved");
    await getToolJobDetail(sessionId, nestedId);
    await getArtifactContent(sessionId, nestedId);

    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/api/v1/sessions/session%3Fpart%23one",
      "/api/v1/sessions/session%3Fpart%23one/approvals/item%3Fpart%23two",
      "/api/v1/sessions/session%3Fpart%23one/tool-jobs/item%3Fpart%23two",
      "/api/v1/sessions/session%3Fpart%23one/artifacts/item%3Fpart%23two/content",
    ]);
  });

  it("encodes the SSE session path while retaining its query cursor", () => {
    const urls: string[] = [];
    class FakeEventSource {
      constructor(url: string) { urls.push(url); }
    }
    vi.stubGlobal("EventSource", FakeEventSource);

    connectEvents("session?part#one", () => {}, "event?part#two");

    expect(urls).toEqual([
      "/api/v1/sessions/session%3Fpart%23one/events?last_event_id=event%3Fpart%23two",
    ]);
  });

  it("posts only the original encoded identity to the explicit history action", async () => {
    const result = { tool_job_id: "job?#", source_kind: "ai_stream_sdk", status: "saved", retryable: false, reason: null };
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => result });
    vi.stubGlobal("fetch", fetchMock);
    expect(await indexAIStreamHistory("session?#", "job?#")).toEqual(result);
    expect(fetchMock).toHaveBeenCalledExactlyOnceWith("/api/v1/reports/sessions/session%3F%23/jobs/job%3F%23/ai-stream-history", {
      method: "POST", headers: { "Content-Type": "application/json" },
    });
  });

  it("posts only the encoded observer ToolJob reference to the approval observation API", async () => {
    const result = { observer_tool_job_id: "observer-job", authoritative: false };
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => result });
    vi.stubGlobal("fetch", fetchMock);

    await recordFrameworkApprovalTargetObservation("session?#", "approval?#", "observer-job");

    expect(fetchMock).toHaveBeenCalledExactlyOnceWith(
      "/api/v1/sessions/session%3F%23/approvals/approval%3F%23/target-observations",
      {
        headers: { "Content-Type": "application/json" },
        method: "POST",
        body: JSON.stringify({ observer_tool_job_id: "observer-job" }),
      },
    );
  });

  it("posts a pause request to the encoded session pause endpoint", async () => {
    const result = { id: "session?#", status: "running", control_state: "pause_requested" };
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => result });
    vi.stubGlobal("fetch", fetchMock);

    expect(await pauseSession("session?#", "operator requested pause")).toEqual(result);
    expect(fetchMock).toHaveBeenCalledExactlyOnceWith(
      "/api/v1/sessions/session%3F%23/pause",
      {
        headers: { "Content-Type": "application/json" },
        method: "POST",
        body: JSON.stringify({ reason: "operator requested pause", source: "web_console" }),
      },
    );
  });
});

// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import zhCN from "../../locales/zh-CN";
import { registerLocale, setLocale } from "../../services/i18n";
import { useSessionStore } from "../../stores/session";
import type { SessionDetail } from "../../types";
import ApprovalPanel from "./ApprovalPanel.vue";

const secret = "qaop_ephemeral.fixture-personal-credential";
const principal = { issuer: "local", subject: "个人审阅者", credential_id: "reviewer",
  permissions: ["api.access", "framework.approvals.adjudicate"] };
const observation = { observer_tool_job_id: "observer", observed_at: "2026-12-01T00:00:00Z",
  authoritative: false, observation_sha256: "a".repeat(64) };
const item = { approval_id: "approval-A", tool_key: "api-test-runner", tool_name: "Create resource",
  decision: "approved", phase: "recovery_required", effect_observations: [observation] };
const ok = (body: unknown) => ({ ok: true, status: 200, json: async () => body });
const wrappers: ReturnType<typeof mount>[] = [];

beforeEach(() => { setActivePinia(createPinia()); registerLocale("zh-CN", zhCN); setLocale("zh-CN"); });
afterEach(() => { wrappers.splice(0).forEach((wrapper) => wrapper.unmount()); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

function setup(progress = item) {
  const store = useSessionStore();
  store.session = { id: "session-A", pending_approvals: [], framework_approval_progress: [progress] } as unknown as SessionDetail;
  const refresh = vi.spyOn(store, "refreshSession").mockResolvedValue();
  const fetchMock = vi.fn(async (url: string) => url === "/api/v1/auth/me" ? ok(principal) : ok({ id: "audit-A" }));
  vi.stubGlobal("fetch", fetchMock);
  const wrapper = mount(ApprovalPanel); wrappers.push(wrapper);
  return { wrapper, store, refresh, fetchMock };
}

async function identify(wrapper: ReturnType<typeof mount>) {
  await wrapper.get('input[name="personalCredential"]').setValue(secret);
  await wrapper.get('button[name="verifyOperator"]').trigger("click");
  await flushPromises();
}

async function decision(wrapper: ReturnType<typeof mount>) {
  await wrapper.get('select[name="effectOutcome"]').setValue("observed_applied");
  await wrapper.get('textarea[name="adjudicationNote"]').setValue(" Reviewed original operation and GET evidence ");
  await wrapper.get('input[name="acknowledgeLostResponse"]').setValue(true);
}

it("requires a verified personal identity and explicit failure-settlement acknowledgement", async () => {
  const { wrapper, fetchMock, refresh } = setup();
  const storage = vi.spyOn(Storage.prototype, "setItem");
  const submit = () => wrapper.get('button[name="submitEffectAdjudication"]');
  expect(submit().attributes("disabled")).toBeDefined();
  await identify(wrapper);
  expect(wrapper.text()).toContain(principal.subject);
  expect(submit().attributes("disabled")).toBeDefined();
  await decision(wrapper);
  expect(wrapper.text()).toContain("原响应丢失");
  expect(submit().attributes("disabled")).toBeUndefined();
  await wrapper.get("form.approval-effect-adjudication-form").trigger("submit");
  await flushPromises();
  const [url, request] = fetchMock.mock.calls[1] as unknown as [string, RequestInit];
  expect(url).toBe("/api/v1/sessions/session-A/approvals/approval-A/effect-adjudication");
  expect(request.headers).toEqual({ "Content-Type": "application/json", Authorization: `Bearer ${secret}` });
  expect(JSON.parse(String(request.body))).toEqual({ observer_tool_job_id: "observer", observation_sha256: observation.observation_sha256,
    effect_outcome: "observed_applied", note: "Reviewed original operation and GET evidence" });
  expect(String(request.body)).not.toContain(secret);
  expect(storage.mock.calls.some((call) => call.some((value) => String(value).includes(secret)))).toBe(false);
  expect((wrapper.get('input[name="personalCredential"]').element as HTMLInputElement).value).toBe("");
  expect(wrapper.text()).toContain("audit-A");
  expect(refresh).toHaveBeenCalledOnce();
});

it("does not grant adjudication to a server-authenticated read-only principal", async () => {
  const { wrapper, fetchMock } = setup();
  fetchMock.mockImplementation(async () => ok({ ...principal, permissions: ["api.access"] }));
  await identify(wrapper); await decision(wrapper);
  await wrapper.get("form.approval-effect-adjudication-form").trigger("submit");
  expect(fetchMock).toHaveBeenCalledTimes(1);
  expect(wrapper.text()).toContain("未授予人工裁决权限");
});

it("keeps older summaries without a server digest read-only", () => {
  const legacy = { ...item, effect_observations: [{ ...observation, observation_sha256: undefined }] };
  const { wrapper } = setup(legacy as unknown as typeof item);
  expect(wrapper.find("form.approval-effect-adjudication-form").exists()).toBe(false);
});

it("forgets credentials and ignores late identity responses after switching sessions", async () => {
  const { wrapper, fetchMock, store } = setup();
  let resolve: (response: ReturnType<typeof ok>) => void = () => {};
  fetchMock.mockImplementation(() => new Promise((done) => { resolve = done; }));
  await wrapper.get('input[name="personalCredential"]').setValue(secret);
  await wrapper.get('button[name="verifyOperator"]').trigger("click");
  store.session = { ...store.session!, id: "session-B" };
  await flushPromises();
  resolve(ok(principal)); await flushPromises();
  expect(wrapper.text()).not.toContain(principal.subject);
  expect((wrapper.get('input[name="personalCredential"]').element as HTMLInputElement).value).toBe("");
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("clears credentials on a failed submission and never retries it automatically", async () => {
  const { wrapper, fetchMock, refresh } = setup();
  await identify(wrapper); await decision(wrapper);
  fetchMock.mockImplementation(async () => ({ ok: false, status: 503, headers: new Headers({ "content-type": "application/json" }),
    json: async () => ({ detail: "Backend reconciliation unavailable" }) }) as unknown as ReturnType<typeof ok>);
  await wrapper.get("form.approval-effect-adjudication-form").trigger("submit"); await flushPromises();
  expect(fetchMock).toHaveBeenCalledTimes(2);
  expect((wrapper.get('input[name="personalCredential"]').element as HTMLInputElement).value).toBe("");
  expect(wrapper.get('button[name="submitEffectAdjudication"]').attributes("disabled")).toBeDefined();
  expect(refresh).not.toHaveBeenCalled();
  expect(wrapper.text()).not.toContain(secret);
  expect(wrapper.get('[role="alert"]').text()).toContain("暂未完成");
});

it("preserves an in-progress decision on identical polling data but clears it when the observation changes", async () => {
  const { wrapper, store, fetchMock } = setup();
  await identify(wrapper); await decision(wrapper);
  store.session = { ...store.session!, framework_approval_progress: [{ ...item,
    observed_at: "2026-12-01T00:01:00Z", effect_observations: [{ ...observation }] }] } as unknown as SessionDetail;
  await flushPromises();
  expect(wrapper.text()).toContain(principal.subject);
  expect((wrapper.get('input[name="personalCredential"]').element as HTMLInputElement).value).toBe(secret);
  expect(wrapper.get('button[name="submitEffectAdjudication"]').attributes("disabled")).toBeUndefined();
  store.session = { ...store.session!, framework_approval_progress: [{ ...item,
    effect_observations: [{ ...observation, observation_sha256: "b".repeat(64) }] }] } as unknown as SessionDetail;
  await flushPromises();
  expect(wrapper.text()).not.toContain(principal.subject);
  expect((wrapper.get('input[name="personalCredential"]').element as HTMLInputElement).value).toBe("");
  expect((wrapper.get('input[name="acknowledgeLostResponse"]').element as HTMLInputElement).checked).toBe(false);
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("does not publish a late adjudication receipt into a different session", async () => {
  const { wrapper, store, fetchMock, refresh } = setup();
  await identify(wrapper); await decision(wrapper);
  let resolve: (response: ReturnType<typeof ok>) => void = () => {};
  fetchMock.mockImplementation(() => new Promise((done) => { resolve = done; }));
  await wrapper.get("form.approval-effect-adjudication-form").trigger("submit");
  store.session = { ...store.session!, id: "session-B" };
  await flushPromises();
  resolve(ok({ id: "old-session-audit" })); await flushPromises();
  expect(wrapper.text()).not.toContain("old-session-audit");
  expect(wrapper.text()).not.toContain(principal.subject);
  expect(refresh).not.toHaveBeenCalled();
  expect((wrapper.get('input[name="personalCredential"]').element as HTMLInputElement).value).toBe("");
  expect(fetchMock).toHaveBeenCalledTimes(2);
});

it("does not render a credential echoed by an identity error", async () => {
  const { wrapper, fetchMock } = setup();
  fetchMock.mockImplementation(async () => ({ ok: false, status: 403,
    headers: new Headers({ "content-type": "application/json" }), json: async () => ({ detail: secret })
  }) as unknown as ReturnType<typeof ok>);
  await identify(wrapper);
  expect(wrapper.text()).not.toContain(secret);
  expect((wrapper.get('input[name="personalCredential"]').element as HTMLInputElement).value).toBe("");
  expect(wrapper.get('[role="alert"]').text()).toContain("个人身份无效");
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import ReportsView from "./ReportsView.vue";
import { HttpError } from "../services/http";
import { registerLocale, setLocale } from "../services/i18n";
import zhCN from "../locales/zh-CN";

const api = vi.hoisted(() => ({ listReportsPage: vi.fn(), getArtifactContent: vi.fn(), indexAIStreamHistory: vi.fn() }));
vi.mock("../services/api", () => ({ api }));

function entry(id = "session-a", job = "job-a", available = true) {
  return { session: { id, title: id, status: "completed", session_mode: "normal", runtime_mode: "interactive",
    mode_key: "performance_testing", project_id: "project", updated_at: "2026-11-17T00:00:00Z" },
    artifacts: [], verifications: [], worker_dispatches: [], report_artifacts: [], report_session_id: id,
    report_meta: { kind: "performance_testing", ready: true, tool_job_id: job, job_status: "completed",
      verdict: "inconclusive", summary: "Original measured report", metrics_persistence: { status: "not_configured" } },
    ai_stream_history_action: available ? { session_id: id, tool_job_id: job, source_kind: "ai_stream_sdk" } : null };
}
function receipt(job = "job-a", status = "saved", retryable = false) {
  return { tool_job_id: job, source_kind: "ai_stream_sdk", status, retryable,
    reason: status === "failed" ? "history_index_unconfirmed" : null };
}
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(r => { resolve = r; });
  return { promise, resolve };
}
const wrappers: ReturnType<typeof mount>[] = [];
async function view(items = [entry()]) {
  api.listReportsPage.mockResolvedValue({ items, limit: 10, offset: 0, has_more: false });
  const wrapper = mount(ReportsView); wrappers.push(wrapper); await flushPromises(); return wrapper;
}
function button(w: ReturnType<typeof mount>, label: string) {
  return w.findAll("button").find(b => b.text() === label)!;
}
beforeEach(() => {
  vi.resetAllMocks(); sessionStorage.clear(); registerLocale("zh-CN", zhCN); setLocale("zh-CN");
});
afterEach(() => { wrappers.splice(0).forEach(w => w.unmount()); });

it("only indexes on an explicit click, reports confirmation separately, and never changes the original report", async () => {
  const original = entry(); const frozen = JSON.stringify(original);
  const w = await view([original]);
  expect(api.indexAIStreamHistory).not.toHaveBeenCalled();
  expect(button(w, "保存到性能历史")).toBeDefined();
  api.indexAIStreamHistory.mockResolvedValue(receipt());
  await button(w, "保存到性能历史").trigger("click"); await flushPromises();
  expect(api.indexAIStreamHistory).toHaveBeenCalledExactlyOnceWith("session-a", "job-a");
  expect(w.text()).toContain("本次已确认保存到性能历史");
  expect(w.text()).toContain("Original measured report");
  expect(JSON.stringify(original)).toBe(frozen);
  expect(api.listReportsPage).toHaveBeenCalledOnce();
  expect(w.findAll(".grade-box").map(b => b.text())).toEqual(["需关注"]);
});

it("keeps one in-flight action, then retries only the same original after an unconfirmed receipt", async () => {
  const w = await view(); const pending = deferred<ReturnType<typeof receipt>>();
  api.indexAIStreamHistory.mockReturnValueOnce(pending.promise).mockResolvedValue(receipt());
  await button(w, "保存到性能历史").trigger("click");
  expect(button(w, "正在保存…").attributes("disabled")).toBeDefined();
  pending.resolve(receipt("job-a", "failed", true)); await flushPromises();
  expect(w.text()).toContain("保存尚未确认，可以重试");
  expect(api.indexAIStreamHistory).toHaveBeenCalledOnce();
  await button(w, "重试保存").trigger("click"); await flushPromises();
  expect(api.indexAIStreamHistory.mock.calls).toEqual([["session-a", "job-a"], ["session-a", "job-a"]]);
  expect(w.text()).toContain("本次已确认保存到性能历史");
});

it("does not offer an action when the server has not advertised it, even for an SDK-looking report", async () => {
  const w = await view([entry("session-a", "job-a", false)]);
  expect(w.text()).not.toContain("保存到性能历史");
  expect(api.indexAIStreamHistory).not.toHaveBeenCalled();
});

it.each([401, 403, 404])("shows an unavailable action for HTTP %s without a success claim or automatic retry", async status => {
  const w = await view(); api.indexAIStreamHistory.mockRejectedValue(new HttpError("PRIVATE_ERROR", status));
  await button(w, "保存到性能历史").trigger("click"); await flushPromises();
  expect(w.text()).toContain(status === 404 ? "当前无法保存此报告的性能历史" : "当前无权保存性能历史");
  expect(w.text()).not.toContain("PRIVATE_ERROR");
  expect(button(w, "重试保存")).toBeUndefined();
  expect(api.indexAIStreamHistory).toHaveBeenCalledOnce();
});

it("preserves an uncertain network failure as retryable without changing original report status", async () => {
  const w = await view(); api.indexAIStreamHistory.mockRejectedValue(new TypeError("PRIVATE_NETWORK_ERROR"));
  await button(w, "保存到性能历史").trigger("click"); await flushPromises();
  expect(w.text()).toContain("保存尚未确认，可以重试");
  expect(w.text()).not.toContain("PRIVATE_NETWORK_ERROR");
  expect(button(w, "重试保存")).toBeDefined();
});

it("does not retry a rejected original source or mistake a different Job receipt for this report", async () => {
  const w = await view(); api.indexAIStreamHistory.mockResolvedValue({ ...receipt("job-a", "failed", false), reason: "original_source_invalid" });
  await button(w, "保存到性能历史").trigger("click"); await flushPromises();
  expect(w.text()).toContain("原报告来源无法确认");
  expect(button(w, "重试保存")).toBeUndefined();
  await button(w, "刷新").trigger("click"); await flushPromises();
  expect(w.text()).not.toContain("本次已确认保存到性能历史");
});

it("ignores a late response after changing reports and does not copy a receipt to a newer execution", async () => {
  const w = await view([entry(), entry("session-b", "job-b")]); const pending = deferred<ReturnType<typeof receipt>>();
  api.indexAIStreamHistory.mockReturnValueOnce(pending.promise).mockResolvedValue(receipt("job-b"));
  await button(w, "保存到性能历史").trigger("click");
  await w.findAll(".batch-item")[1].trigger("click"); await flushPromises();
  pending.resolve(receipt()); await flushPromises();
  expect(w.text()).not.toContain("本次已确认保存到性能历史");
  await button(w, "保存到性能历史").trigger("click"); await flushPromises();
  expect(api.indexAIStreamHistory).toHaveBeenLastCalledWith("session-b", "job-b");
  expect(w.text()).toContain("本次已确认保存到性能历史");
  api.listReportsPage.mockResolvedValue({ items: [entry("session-b", "job-new")], has_more: false });
  await button(w, "刷新").trigger("click"); await flushPromises();
  expect(w.text()).not.toContain("本次已确认保存到性能历史");
  expect(button(w, "保存到性能历史")).toBeDefined();
});

it("rejects a successful receipt for a different source identity", async () => {
  const w = await view(); api.indexAIStreamHistory.mockResolvedValue(receipt("other-job"));
  await button(w, "保存到性能历史").trigger("click"); await flushPromises();
  expect(w.text()).not.toContain("本次已确认保存到性能历史");
  expect(w.text()).toContain("保存尚未确认，可以重试");
});

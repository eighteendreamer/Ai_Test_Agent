// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import zhCN from "../../locales/zh-CN";
import { registerLocale, setLocale } from "../../services/i18n";
import { useSessionStore } from "../../stores/session";
import type { SessionDetail } from "../../types";
import ApprovalPanel from "./ApprovalPanel.vue";
import RuntimeStatusPanel from "./RuntimeStatusPanel.vue";
import ConversationWorkbenchPlugin from "../../features/workbench/plugins/ConversationWorkbenchPlugin.vue";

describe("per-item approval panel", () => {
  beforeEach(() => {
    setActivePinia(createPinia()); registerLocale("zh-CN", zhCN); setLocale("zh-CN");
    vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  });
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

  it("shows human failure settlement separately from applied native approval progress", () => {
    const store = useSessionStore();
    store.session = { pending_approvals: [], framework_approval_progress: [{
      approval_id: "A", tool_name: "Create resource", decision: "approved", phase: "applied", outcome: "tool_result",
      effect_adjudication: { id: "audit", effect_outcome: "observed_applied", operator_credential_id: "reviewer",
        adjudicated_at: "2026-11-30T00:00:00Z", settled_tool_status: "failed", tool_response_recovered: false },
    }] } as unknown as SessionDetail;
    const wrapper = mount(ApprovalPanel);
    expect(wrapper.text()).toContain("人工对账已结案，原响应丢失，工具按失败处理");
    expect(wrapper.text()).toContain("人工确认观察到效果");
    expect(wrapper.text()).toContain("reviewer");
    expect(wrapper.text()).toContain("audit");
    wrapper.unmount();
  });

  it("keeps the sibling visible but read-only through pause and resume admission", async () => {
    const store = useSessionStore();
    store.session = { id: "session-1", status: "paused", is_resumable: true, pending_approvals: [{
      id: "B", tool_key: "inspect", tool_name: "Inspect B", status: "pending",
      created_at: "2026-10-26T00:00:00Z", metadata: { framework_binding_id: "binding-1" },
    }] } as unknown as SessionDetail;
    const resolve = vi.spyOn(store, "resolveApproval").mockResolvedValue();
    const resume = vi.spyOn(store, "resumeCurrentSession").mockResolvedValue();
    const panel = mount(ApprovalPanel);
    const runtime = mount(RuntimeStatusPanel);
    expect(runtime.get(".runtime-status-square-label").text()).toBe("已暂停");
    expect(panel.text()).toContain("Inspect B");
    expect(panel.text()).toContain("会话恢复后再审批");
    for (const button of panel.findAll("button")) {
      expect(button.element.disabled).toBe(true);
      await button.trigger("click");
    }
    await runtime.get(".runtime-action-btn").trigger("click");
    expect(resume).toHaveBeenCalledOnce();
    store.isResuming = true;
    await flushPromises();
    expect(runtime.get("button.runtime-action-btn").attributes("disabled")).toBeDefined();
    store.isResuming = false;
    store.session.is_resumable = false;
    await flushPromises();
    expect(runtime.find(".runtime-action-btn").exists()).toBe(false);
    expect(panel.findAll("button:disabled")).toHaveLength(2);
    expect(resolve).not.toHaveBeenCalled();
    store.session.status = "waiting_approval";
    await flushPromises();
    expect(store.watcherPhase).toBe("waiting_approval");
    expect(panel.findAll("button:enabled")).toHaveLength(2);
    await panel.get("button.primary-btn").trigger("click");
    expect(resolve).toHaveBeenCalledExactlyOnceWith("B", "approved", expect.any(String));
    panel.unmount();
    runtime.unmount();
  });

  it("allows choosing B before A and keeps recording details scoped to A", async () => {
    const store = useSessionStore();
    store.session = { id: "session-1", pending_approvals: ["A", "B"].map((id) => ({
      id, tool_key: "inspect", tool_name: id, status: "pending", reason: id, created_at: "2026-10-26T00:00:00Z",
      metadata: id === "A" ? { approval_type: "ui_recording", recording_request: { project_id: "project-A" } } : {},
    })), framework_approval_progress: [] } as unknown as SessionDetail;
    const resolve = vi.spyOn(store, "resolveApproval").mockResolvedValue();
    const wrapper = mount(ApprovalPanel);
    const cards = wrapper.findAll(".approval-sidecard");
    expect(cards).toHaveLength(2);
    expect(cards[0].text()).toContain("project-A");
    expect(cards[1].text()).not.toContain("project-A");
    await cards[1].find("button.primary-btn").trigger("click");
    expect(resolve).toHaveBeenCalledWith("B", "approved", expect.any(String));
    wrapper.unmount();
  });

  it("renders durable decided progress after all pending cards disappear", () => {
    const store = useSessionStore();
    store.session = { pending_approvals: [], framework_approval_progress: [
      { approval_id: "B", tool_name: "Inspect B", decision: "approved", phase: "decision_submitted" },
      { approval_id: "C", tool_name: "Inspect C", decision: "denied", phase: "applied", outcome: "rejected" },
      { approval_id: "D", tool_name: "Inspect D", decision: "pending", phase: "recovery_required" },
    ] } as unknown as SessionDetail;
    const wrapper = mount(ApprovalPanel);
    expect(wrapper.text()).toContain("决定已提交");
    expect(wrapper.text()).toContain("已拒绝执行");
    expect(wrapper.text()).toContain("需要恢复对账");
    expect(wrapper.text()).not.toContain("approvalPanel.decision_pending");
    expect(wrapper.findAll("button")).toHaveLength(0);
    wrapper.unmount();
  });

  it("labels a target readback as non-authoritative while reconciliation is required", () => {
    const store = useSessionStore();
    store.session = { pending_approvals: [], framework_approval_progress: [{
      approval_id: "A", tool_name: "Create resource", decision: "approved", phase: "recovery_required",
      effect_observations: [{ observer_tool_job_id: "readback-job", observed_at: "2026-11-23T08:00:00Z", authoritative: false }],
    }] } as unknown as SessionDetail;
    const wrapper = mount(ApprovalPanel);
    expect(wrapper.text()).toContain("只读观察，尚未完成对账");
    expect(wrapper.text()).toContain("readback-job");
    expect(wrapper.text()).toContain("需要恢复对账");
    expect(wrapper.findAll(".approval-evidence-inspect")).toHaveLength(1);
    expect(wrapper.find("form").exists()).toBe(false);
    wrapper.unmount();
  });

  it("keeps an adjudicated readback non-authoritative without saying human reconciliation is still missing", () => {
    const store = useSessionStore();
    store.session = { pending_approvals: [], framework_approval_progress: [{
      approval_id: "A", tool_name: "Create resource", decision: "approved", phase: "recovery_required",
      effect_observations: [{ observer_tool_job_id: "readback-job", authoritative: false }],
      effect_adjudication: { id: "audit", effect_outcome: "observed_applied", operator_credential_id: "reviewer",
        settled_tool_status: "failed", tool_response_recovered: false },
    }] } as unknown as SessionDetail;
    const wrapper = mount(ApprovalPanel);
    expect(wrapper.text()).toContain("人工对账已结案");
    expect(wrapper.get(".approval-effect-observation").text()).toContain("非权威");
    expect(wrapper.get(".approval-effect-observation").text()).not.toContain("尚未完成对账");
    expect(wrapper.text()).toContain("需要恢复对账");
    wrapper.unmount();
  });

  it("lets an operator inspect the original and readback ToolJobs without settling the approval", async () => {
    const store = useSessionStore();
    store.session = { id: "session-1", pending_approvals: [], framework_approval_progress: [{
      approval_id: "A", tool_job_id: "original-job", tool_key: "api-test-runner", tool_name: "Create resource",
      decision: "approved", phase: "recovery_required",
      effect_observations: [{ observer_tool_job_id: "readback-job", observed_at: "2026-11-23T08:00:00Z", authoritative: false }],
    }] } as unknown as SessionDetail;
    const inspect = vi.spyOn(store, "inspectToolJob").mockImplementation(async (jobId) => {
      store.selectedToolJob = {
        id: jobId, tool_name: "API test", status: "completed", summary: `evidence ${jobId}`, artifacts: [],
        input_payload: { token: "do-not-render-input" }, output_payload: { response_body: "do-not-render-output" },
      } as unknown as NonNullable<typeof store.selectedToolJob>;
    });
    const resolve = vi.spyOn(store, "resolveApproval");
    const wrapper = mount(ApprovalPanel);
    const inspectButtons = wrapper.findAll(".approval-evidence-inspect");

    expect(inspectButtons).toHaveLength(2);
    await inspectButtons[0].trigger("click");
    await flushPromises();
    expect(inspect).toHaveBeenCalledWith("original-job");
    expect(wrapper.text()).toContain("evidence original-job");
    expect(wrapper.text()).not.toContain("do-not-render-input");
    expect(wrapper.text()).not.toContain("do-not-render-output");

    const updatedButtons = wrapper.findAll(".approval-evidence-inspect");
    await updatedButtons[1].trigger("click");
    await flushPromises();
    expect(inspect).toHaveBeenLastCalledWith("readback-job");
    expect(wrapper.text()).toContain("evidence readback-job");
    expect(wrapper.text()).toContain("需要恢复对账");
    expect(resolve).not.toHaveBeenCalled();
    expect(store.session?.framework_approval_progress?.[0].phase).toBe("recovery_required");
    wrapper.unmount();
  });

  it("offers a read-only ToolJob reference field for an approved unknown API effect", async () => {
    const store = useSessionStore();
    store.session = { id: "session-1", pending_approvals: [], framework_approval_progress: [{
      approval_id: "A", tool_key: "api-test-runner", tool_name: "Create resource", decision: "approved", phase: "recovery_required",
      effect_observations: [],
    }] } as unknown as SessionDetail;
    const record = vi.spyOn(store, "recordFrameworkApprovalTargetObservation").mockResolvedValue(true);
    const wrapper = mount(ApprovalPanel);
    const input = wrapper.find('input[name="observerToolJobId"]');
    expect(input.exists()).toBe(true);
    expect(wrapper.text()).toContain("关联已完成只读 GET ToolJob");
    expect(wrapper.text()).toContain("不会发起目标请求");
    await input.setValue(" observer-job ");
    await wrapper.find("form").trigger("submit");
    expect(record).toHaveBeenCalledWith("A", "observer-job");
    wrapper.unmount();
  });

  it("keeps the workbench approval panel mounted after the final decision", () => {
    const store = useSessionStore();
    store.session = { pending_approvals: [], framework_approval_progress: [
      { approval_id: "B", tool_name: "Inspect B", decision: "approved", phase: "applying_result" },
    ] } as unknown as SessionDetail;
    const wrapper = mount(ConversationWorkbenchPlugin, { global: { stubs: {
      ChatTimeline: true, RuntimeStatusPanel: true, ChatComposer: true, RecordingTimelinePanel: true,
    } } });
    expect(wrapper.findComponent(ApprovalPanel).exists()).toBe(true);
    expect(wrapper.text()).toContain("结果入库中");
    wrapper.unmount();
  });
});

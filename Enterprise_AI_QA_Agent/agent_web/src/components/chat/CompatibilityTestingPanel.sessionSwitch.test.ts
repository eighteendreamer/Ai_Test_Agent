// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { nextTick, reactive } from "vue";
import { beforeEach, expect, it, vi } from "vitest";
import type { ChatMessage, ToolJobRecord } from "../../types";
import CompatibilityTestingPanel from "./CompatibilityTestingPanel.vue";

const api = vi.hoisted(() => ({
  listCompatibilityRunners: vi.fn(),
  listCompatibilityRunnerTasks: vi.fn(),
  getCompatibilitySummary: vi.fn(),
  getCompatibilityReport: vi.fn(),
  draftCompatibilityPlan: vi.fn(),
  requeueCompatibilityTasks: vi.fn(),
}));
const store = reactive({
  session: { id: "a" } as { id: string } | null,
  messages: [] as ChatMessage[],
  selectedModeKey: "compatibility_testing",
  recentToolJobs: [] as ToolJobRecord[],
  isBusy: false,
});
vi.mock("../../services/api", () => ({ api }));
vi.mock("../../stores/session", () => ({ useSessionStore: () => store }));
vi.mock("./AssistantMarkdown.vue", () => ({
  default: { props: ["content"], template: '<pre class="rendered-markdown">{{ content }}</pre>' },
}));

function userMessage(id: string, content: string): ChatMessage {
  return { id, role: "user", content, created_at: "2026-09-30T00:00:00Z", metadata: {} };
}

beforeEach(() => {
  vi.clearAllMocks();
  store.session = { id: "a" };
  store.messages = [];
  store.selectedModeKey = "compatibility_testing";
  store.recentToolJobs = [];
  api.listCompatibilityRunners.mockResolvedValue([]);
  api.listCompatibilityRunnerTasks.mockResolvedValue([]);
  api.getCompatibilitySummary.mockResolvedValue({ total: 0 });
  api.getCompatibilityReport.mockResolvedValue({ total_tasks: 0, artifacts: [] });
  api.draftCompatibilityPlan.mockImplementation(() => new Promise(() => {}));
  api.requeueCompatibilityTasks.mockResolvedValue({ requeued_count: 1, skipped_task_ids: [] });
});

it("does not treat another session's historical confirmation as a new draft request", async () => {
  const wrapper = mount(CompatibilityTestingPanel);
  try {
    await flushPromises();
    for (let step = 1; step <= 5; step += 1) {
      store.messages = [...store.messages, userMessage(`a-${step}`, `第 ${step} 步回答`)];
      await nextTick();
    }
    expect(wrapper.get(".wizard-eyebrow").text()).toContain("6/6");
    expect(api.draftCompatibilityPlan).not.toHaveBeenCalled();

    store.session = { id: "b" };
    store.messages = [userMessage("b-history", "可以生成")];
    await flushPromises();
    expect(api.draftCompatibilityPlan).not.toHaveBeenCalled();
    expect(wrapper.get(".wizard-eyebrow").text()).toContain("1/6");

    store.messages = [...store.messages, userMessage("b-new", "这是 Web 产品")];
    await nextTick();
    expect(wrapper.get(".wizard-eyebrow").text()).toContain("2/6");
    expect(api.draftCompatibilityPlan).not.toHaveBeenCalled();
  } finally {
    wrapper.unmount();
  }
});

it("drafts once for a new confirmation in the active session", async () => {
  const wrapper = mount(CompatibilityTestingPanel);
  try {
    await flushPromises();
    for (let step = 1; step <= 5; step += 1) {
      store.messages = [...store.messages, userMessage(`a-${step}`, `第 ${step} 步回答`)];
      await nextTick();
    }
    store.messages = [...store.messages, userMessage("a-confirm", "确认生成")];
    await nextTick();
    expect(api.draftCompatibilityPlan).toHaveBeenCalledOnce();

    store.messages = [...store.messages, userMessage("a-repeat", "再次生成")];
    await nextTick();
    expect(api.draftCompatibilityPlan).toHaveBeenCalledOnce();
  } finally {
    wrapper.unmount();
  }
});

it("shows an unknown assignment without automatic redispatch and includes it in manual retry", async () => {
  api.getCompatibilityReport.mockResolvedValue({
    total_tasks: 1, status: "recovery_required", adjudication_status: "not_assessed",
    completion_rate: 0, pass_rate: 0,
    summary: "An interrupted task needs review.", environments: [], failures: [], artifacts: [], markdown: "",
    recoverable_tasks: [{ task_id: "paused-task", status: "recovery_required" }],
  });
  const wrapper = mount(CompatibilityTestingPanel);
  try {
    await flushPromises();
    expect(wrapper.text()).toContain("待核查 1");
    expect(wrapper.text()).toContain("执行结果未知，未自动重派");
    expect(wrapper.text()).toContain("原 Runner 日志");
    expect(wrapper.text()).not.toContain("预算耗尽");
    expect(api.requeueCompatibilityTasks).not.toHaveBeenCalled();
    const retryButton = wrapper.findAll("button").find((button) => button.text() === "重跑可恢复任务");
    expect(retryButton).toBeDefined();
    await retryButton!.trigger("click");
    await flushPromises();
    expect(api.requeueCompatibilityTasks).toHaveBeenCalledWith({
      task_ids: ["paused-task"], statuses: ["failed", "cancelled", "assigned", "recovery_required"],
      reason: "manual_retry_recoverable_from_compatibility_report",
    });
  } finally {
    wrapper.unmount();
  }
});

it("shows runner completion separately from formal case adjudication", async () => {
  api.getCompatibilityReport.mockResolvedValue({
    total_tasks: 1, status: "completed", adjudication_status: "not_assessed",
    completion_rate: 100, pass_rate: 0,
    summary: "Runner tasks finished; formal case adjudication is pending.",
    environments: [{
      environment_id: "env-chrome", total: 1, completed: 1, failed: 0,
      cancelled: 0, pending: 0, artifact_count: 0, status: "completed",
    }],
    failures: [], artifacts: [], markdown: "", recoverable_tasks: [],
  });
  const wrapper = mount(CompatibilityTestingPanel);
  try {
    await flushPromises();
    expect(wrapper.text()).toContain("仅统计Runner交付");
    expect(wrapper.text()).toContain("Runner任务状态 completed");
    expect(wrapper.text()).toContain("Runner任务完成率 100%");
    expect(wrapper.text()).toContain("Runner完成 1");
    expect(wrapper.text()).not.toContain("通过 1");
    expect(wrapper.text()).not.toContain("null%");
  } finally {
    wrapper.unmount();
  }
});

function matrixQueryJob(sessionId: string, status: "passed" | "failed" | "not_run"): ToolJobRecord {
  const verdict = { passed: "通过", failed: "失败", not_run: "未裁决" }[status];
  return {
    id: `query-${sessionId}`, session_id: sessionId, turn_id: "original-turn",
    trace_id: "trace", call_id: "query-call", tool_key: "compatibility-test-runner",
    tool_name: "Compatibility", status: "partial", attempt: 1,
    input_payload: { action: "get_dispatch_result", origin_tool_job_id: "original" },
    output_payload: {
      action: "get_dispatch_result", scope: "compatibility_dispatch_observation_only", execution_authority: false,
      matrix_adjudication: { protocol: "compatibility-matrix-adjudication-v1",
        adjudication_status: status === "not_run" ? "not_assessed" : "assessed", status },
      report_markdown: `# 兼容矩阵裁决报告\n矩阵结论：${verdict}\n冻结选择 launch × chrome`,
    },
    summary: "Original query report", artifact_count: 0,
    created_at: "2026-11-21T00:00:00Z", updated_at: "2026-11-21T00:00:00Z", metadata: {},
  };
}

it.each(["passed", "failed", "not_run"] as const)(
  "shows the active session's original query report with its %s domain verdict", async (status) => {
    store.recentToolJobs = [matrixQueryJob("foreign", "passed"), matrixQueryJob("a", status)];
    const wrapper = mount(CompatibilityTestingPanel);
    try {
      await flushPromises();
      expect(wrapper.text()).toContain("当前会话矩阵裁决");
      const reports = wrapper.findAll(".rendered-markdown").map((node) => node.text());
      expect(reports).toEqual([store.recentToolJobs[1].output_payload.report_markdown]);
      store.session = { id: "b" };
      await flushPromises();
      expect(wrapper.text()).not.toContain("冻结选择 launch × chrome");
      expect(api.requeueCompatibilityTasks).not.toHaveBeenCalled();
      expect(api.draftCompatibilityPlan).not.toHaveBeenCalled();
    } finally {
      wrapper.unmount();
    }
  },
);

it("does not present a raw Runner pass claim as a governed matrix report", async () => {
  const job = matrixQueryJob("a", "passed");
  job.output_payload.action = "report";
  job.output_payload.scope = "runner_report_observation_only";
  store.recentToolJobs = [job];
  const wrapper = mount(CompatibilityTestingPanel);
  try {
    await flushPromises();
    expect(wrapper.findAll(".rendered-markdown")).toHaveLength(0);
    expect(wrapper.text()).not.toContain("当前会话矩阵裁决");
  } finally {
    wrapper.unmount();
  }
});

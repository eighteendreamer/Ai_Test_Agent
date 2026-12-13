// @vitest-environment jsdom
import { mount } from "@vue/test-utils";
import { describe, expect, it } from "vitest";

import type { ExecutionEvent } from "../../types";
import ExecutionTrace from "./ExecutionTrace.vue";

describe("Runtime graph event collection boundary", () => {
  it("keeps the trace open until the final approval has settled", async () => {
    const events: ExecutionEvent[] = [{
      id: "start", type: "runtime.turn_started", session_id: "session", turn_id: "pair",
      timestamp: "2026-12-13T12:00:00Z", payload: {},
    }];
    const wrapper = mount(ExecutionTrace, { props: { turnId: "pair", events } });
    for (const count of [2, 1, 0]) {
      events.push({
        id: `pair-${count}`, type: "turn.completed", session_id: "session", turn_id: "pair",
        timestamp: `2026-12-13T12:00:0${3 - count}Z`,
        payload: { session_status: count ? "waiting_approval" : "completed", approval_count: count },
      });
      await wrapper.setProps({ events: [...events] });
      expect(wrapper.get(".chat-execution-trace-label").text()).toBe(count ? "等待审批" : "已完成");
      expect(wrapper.get("button").attributes("aria-expanded")).toBe(String(count > 0));
    }
    wrapper.unmount();
  });

  it("does not present material persistence as application or test completion", async () => {
    const event = (type: string): ExecutionEvent => ({
      id: type,
      type,
      session_id: "session",
      timestamp: "2026-10-27T00:00:00Z",
      payload: { turn_id: "turn", message: "original fact" },
    });
    const events = [event("runtime.turn_started"), event("runtime.event_log_completed")];
    const wrapper = mount(ExecutionTrace, { props: { turnId: "turn", events } });
    expect(wrapper.find(".chat-execution-trace-label").text()).toBe("正在处理");
    expect(wrapper.find(".chat-execution-step.is-complete").exists()).toBe(false);
    await wrapper.setProps({ events: [...events, event("turn.completed")] });
    expect(wrapper.find(".chat-execution-trace-label").text()).toBe("已完成");
    wrapper.unmount();
  });
});

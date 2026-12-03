// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { reactive } from "vue";
import { afterEach, expect, it, vi } from "vitest";
import App from "./App.vue";

const state = vi.hoisted(() => ({
  route: { name: "home", fullPath: "/home?session_id=original", meta: {}, query: { session_id: "original" } },
  app: { theme: "light", fetchSystemStatus: vi.fn().mockResolvedValue(undefined) },
  session: { session: null, activity: [], workerDispatches: [], pendingApprovals: [], messages: [],
    latestTurnId: "", watcherLastSyncLabel: "--", watcherFailures: 0,
    bootstrap: vi.fn().mockResolvedValue({ agents: [], tools: [] }),
    openSession: vi.fn().mockResolvedValue(true), startWatcher: vi.fn(), stopWatcher: vi.fn(), disconnectEvents: vi.fn() },
}));
vi.mock("vue-router", () => ({ useRoute: () => reactive(state.route) }));
vi.mock("./stores/app", () => ({ useAppStore: () => state.app }));
vi.mock("./stores/session", () => ({ useSessionStore: () => state.session }));
vi.mock("./components/layout/AppSidebar.vue", () => ({ default: { template: "<div />" } }));
vi.mock("./components/layout/AppTopBar.vue", () => ({ default: { template: "<div />" } }));
vi.mock("naive-ui", () => ({ darkTheme: {}, NConfigProvider: { template: "<div><slot /></div>" },
  NDialogProvider: { template: "<div><slot /></div>" }, NMessageProvider: { template: "<div><slot /></div>" } }));
afterEach(() => vi.clearAllMocks());

it("boots a persisted session from the workbench URL and follows later task-pool selections", async () => {
  const wrapper = mount(App, { global: { stubs: { RouterView: true } } });
  try {
    await flushPromises();
    expect(state.session.bootstrap).toHaveBeenCalledWith("original");
    reactive(state.route).query.session_id = "next-original";
    await flushPromises();
    expect(state.session.openSession).toHaveBeenCalledWith("next-original");
  } finally { wrapper.unmount(); }
});

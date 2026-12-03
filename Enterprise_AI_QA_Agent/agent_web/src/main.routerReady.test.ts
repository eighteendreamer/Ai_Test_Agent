// @vitest-environment jsdom
import { expect, it, vi } from "vitest";

const ports = vi.hoisted(() => ({ mount: vi.fn(), use: vi.fn(), ready: vi.fn() }));
vi.mock("vue", async (original) => ({ ...await original<typeof import("vue")>(),
  createApp: () => ({ use: ports.use, mount: ports.mount }) }));
vi.mock("pinia", () => ({ createPinia: () => ({}) }));
vi.mock("./App.vue", () => ({ default: {} }));
vi.mock("./router", () => ({ default: { isReady: ports.ready } }));
vi.mock("./stores/app", () => ({ useAppStore: () => ({ hydrateTheme: vi.fn() }) }));
vi.mock("./stores/generalSettings", () => ({ useGeneralSettingsStore: () => ({
  hydrateGeneralSettings: vi.fn().mockResolvedValue(undefined), $subscribe: vi.fn(), language: "zh-CN" }) }));
vi.mock("./services/desktopNotifications", () => ({ registerServiceWorker: vi.fn() }));

it("waits for initial router identity before mounting the Session-creating application", async () => {
  let ready!: () => void;
  ports.ready.mockReturnValue(new Promise<void>(resolve => { ready = resolve; }));
  await import("./main");
  expect(ports.mount).not.toHaveBeenCalled();
  ready(); await Promise.resolve();
  expect(ports.mount).toHaveBeenCalledWith("#app");
});

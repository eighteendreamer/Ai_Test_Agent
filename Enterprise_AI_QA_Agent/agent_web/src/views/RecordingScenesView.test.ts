// @vitest-environment jsdom
import recordedFixture from "../test-fixtures/recorded/p5-recording-scene-product-first/version2.json";
import { flushPromises, mount } from "@vue/test-utils";
import { reactive } from "vue";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import RecordingScenesView from "./RecordingScenesView.vue";
import type { SceneBundle } from "../features/recorder/sceneApi";
import { HttpError } from "../services/http";

const mocks=vi.hoisted(()=>({getProjectOverview:vi.fn(),listRecordings:vi.fn(),listRecordingReplays:vi.fn(),runRecordingReplay:vi.fn(),list:vi.fn(),create:vi.fn(),recoverCreation:vi.fn(),get:vi.fn(),versions:vi.fn(),save:vi.fn(),recoverVersion:vi.fn(),draft:vi.fn()}));
vi.mock("../services/api",()=>({api:{getProjectOverview:mocks.getProjectOverview}}));
vi.mock("../features/recorder/recordingApi",()=>({listRecordings:mocks.listRecordings,listRecordingReplays:mocks.listRecordingReplays,runRecordingReplay:mocks.runRecordingReplay}));
vi.mock("../features/recorder/sceneApi",()=>({scenesApi:mocks}));
vi.mock("vue-router",()=>({useRoute:()=>route}));
const route=reactive({params:{projectId:""}});
const recorded=recordedFixture as SceneBundle;
const id=recorded.project_id;
const mountView=()=>mount(RecordingScenesView,{global:{stubs:{RouterLink:{template:"<a><slot /></a>"}}}});
function button(wrapper:ReturnType<typeof mountView>,label:string) { return wrapper.findAll("button").find(b=>b.text()===label)!; }

afterEach(()=>{vi.unstubAllGlobals();});
beforeEach(()=>{
  window.sessionStorage.clear();
  vi.stubGlobal("crypto", {randomUUID: () => "own-request"});
  vi.resetAllMocks();route.params.projectId=id;
  mocks.getProjectOverview.mockResolvedValue({project:{name:"实际场景项目",status:"active"}});
  mocks.listRecordings.mockResolvedValue([{id:recorded.version.source.recording_id,name:"新录制",status:"completed"}]);
  mocks.listRecordingReplays.mockResolvedValue([]);
  mocks.list.mockResolvedValue({items:[{scene_id:recorded.scene_id,name:recorded.version.content.name,version:2,step_count:recorded.version.content.steps.length}],has_more:false});
  mocks.get.mockResolvedValue(recorded);mocks.versions.mockResolvedValue([{id:recorded.version.id,version:2}]);
});

it("shows the persisted per-step replay failure report",async()=>{
  mocks.runRecordingReplay.mockResolvedValue({id:"replay-1",recording_id:recorded.version.source.recording_id,
    project_id:id,request_id:"own-request",request_hash:"hash",status:"completed",created_at:"2026-10-23T00:00:00Z",
    finished_at:"2026-10-23T00:00:01Z",error:null,report:{summary:{total:2,passed:1,failed:1,skipped:0,success_rate:.5},
      steps:[{seq:4,action:"click",strategy:"",status:"failed",error:"all strategies exhausted",elapsed_ms:10}]}});
  const wrapper=mountView();
  try {
    await flushPromises();await button(wrapper,"运行回放诊断").trigger("click");await flushPromises();
    expect(mocks.runRecordingReplay).toHaveBeenCalledTimes(1);
    expect(wrapper.get("[aria-label='回放诊断报告']").text()).toContain("all strategies exhausted");
    expect(wrapper.text()).toContain("回放完成：通过 1，失败 1，跳过 0");
  } finally { wrapper.unmount(); }
});

it("keeps a completed diagnostic that stopped for reconciliation visible after reload",async()=>{
  mocks.listRecordingReplays.mockResolvedValue([{id:"lost-form",status:"completed",report:{
    summary:{total:2,passed:0,failed:1,skipped:1,success_rate:0},
    recovery_required:{status:"required",seq:2,action:"scroll",reason:"recovery_context_unverified",policy:"stop_without_replay"},
    steps:[{seq:2,action:"scroll",strategy:"",status:"failed",error:"recovery_context_unverified",elapsed_ms:0}]}}]);
  const wrapper=mountView();
  try {
    await flushPromises();
    const report=wrapper.get("[aria-label='回放诊断报告']");
    expect(report.text()).toContain("回放已停止，需人工核对");
    expect(report.text()).toContain("无法确认新浏览器中的页面状态");
    expect(report.text()).toContain("recovery_context_unverified");
    expect(mocks.runRecordingReplay).not.toHaveBeenCalled();
  } finally { wrapper.unmount(); }
});

it("polls a durable running replay until the worker saves its report",async()=>{
  vi.useFakeTimers();
  mocks.listRecordingReplays.mockReset();
  mocks.listRecordingReplays.mockResolvedValueOnce([]).mockResolvedValue([
    {id:"replay-queued",recording_id:recorded.version.source.recording_id,project_id:id,
      request_id:"own-request",request_hash:"hash",status:"completed",created_at:"2026-10-23T00:00:00Z",
      finished_at:"2026-10-23T00:00:02Z",error:null,report:{summary:{total:1,passed:1,failed:0,skipped:0,success_rate:1},steps:[]}},
  ]);
  mocks.runRecordingReplay.mockResolvedValue({id:"replay-queued",recording_id:recorded.version.source.recording_id,
    project_id:id,request_id:"own-request",request_hash:"hash",status:"running",created_at:"2026-10-23T00:00:00Z",
    finished_at:null,error:null,report:null});
  const wrapper=mountView();
  try {
    await vi.runAllTimersAsync(); await flushPromises();
    await button(wrapper,"运行回放诊断").trigger("click"); await flushPromises();
    expect(wrapper.text()).toContain("回放已提交，等待 Worker 完成");
    await vi.advanceTimersByTimeAsync(1000); await flushPromises();
    expect(wrapper.text()).toContain("回放完成：通过 1，失败 0，跳过 0");
    expect(wrapper.get("[aria-label='回放诊断报告']").text()).toContain("completed");
  } finally { wrapper.unmount(); vi.useRealTimers(); }
});

const submittedReplay = {
  id:"own-replay", project_id:id, recording_id:recorded.version.source.recording_id,
  request_id:"own-request", request_hash:"own-hash", status:"running", report:null,
};
const completedReplay = {...submittedReplay, status:"completed",
  report:{summary:{total:1,passed:1,failed:0,skipped:0,success_rate:1},steps:[]}};

it.each(["project_id","recording_id","request_id"])("rejects a mismatched POST %s before displaying a report",async(field)=>{
  mocks.runRecordingReplay.mockResolvedValue({...completedReplay,[field]:"other"});
  const wrapper=mountView();
  try {
    await flushPromises();await button(wrapper,"运行回放诊断").trigger("click");await flushPromises();
    expect(wrapper.find("[aria-label='回放诊断报告']").exists()).toBe(false);
    expect(wrapper.get("[role=alert]").text()).toContain("身份不匹配");
    expect(mocks.runRecordingReplay).toHaveBeenCalledExactlyOnceWith(
      submittedReplay.recording_id,id,submittedReplay.request_id);
  } finally { wrapper.unmount(); }
});

it("waits for this replay across missing rows, other submissions and identity conflicts",async()=>{
  vi.useFakeTimers();
  mocks.runRecordingReplay.mockResolvedValue(submittedReplay);
  mocks.listRecordingReplays.mockResolvedValueOnce([])
    .mockResolvedValueOnce([{...completedReplay,id:"other",request_id:"other"}])
    .mockResolvedValueOnce([])
    .mockResolvedValueOnce(["id","request_hash","project_id","recording_id","request_id"].map(
      field=>({...completedReplay,[field]:"other"})))
    .mockResolvedValueOnce([completedReplay]);
  const wrapper=mountView();
  try {
    await flushPromises();await button(wrapper,"运行回放诊断").trigger("click");await flushPromises();
    for(let i=0;i<3;i++) {
      await vi.advanceTimersByTimeAsync(1000);await flushPromises();
      expect(wrapper.get("[aria-label='回放诊断报告']").text()).toContain("running");
      expect(button(wrapper,"运行回放诊断").attributes("disabled")).toBeDefined();
    }
    await vi.advanceTimersByTimeAsync(1000);await flushPromises();
    expect(wrapper.text()).toContain("回放完成：通过 1，失败 0，跳过 0");
    expect(mocks.runRecordingReplay).toHaveBeenCalledTimes(1);
  } finally { wrapper.unmount();vi.useRealTimers(); }
});

it("does not replace the submitted report with a slower initial history read",async()=>{
  let finish!: (rows:unknown[])=>void;
  mocks.listRecordingReplays.mockReturnValueOnce(new Promise(resolve=>{finish=resolve;}));
  mocks.runRecordingReplay.mockResolvedValue(completedReplay);
  const wrapper=mountView();
  try {
    await flushPromises();await button(wrapper,"运行回放诊断").trigger("click");await flushPromises();
    finish([{...submittedReplay,id:"older"}]);await flushPromises();
    expect(wrapper.get("[aria-label='回放诊断报告']").text()).toContain("completed");
  } finally { wrapper.unmount(); }
});

it("ignores an in-flight replay poll after a project switch",async()=>{
  vi.useFakeTimers();
  let finish!: (rows:unknown[])=>void;
  mocks.listRecordingReplays.mockResolvedValueOnce([]).mockReturnValueOnce(new Promise(resolve=>{finish=resolve;}));
  mocks.runRecordingReplay.mockResolvedValue(submittedReplay);
  const wrapper=mountView();
  try {
    await flushPromises();await button(wrapper,"运行回放诊断").trigger("click");await flushPromises();
    await vi.advanceTimersByTimeAsync(1000);
    mocks.listRecordings.mockResolvedValue([]);
    route.params.projectId="other";await flushPromises();
    finish([completedReplay]);await flushPromises();
    expect(wrapper.find("[aria-label='回放诊断报告']").exists()).toBe(false);
    expect(wrapper.text()).not.toContain("回放完成");
  } finally { wrapper.unmount();vi.useRealTimers(); }
});

it("reports a bounded lookup timeout without substituting an unrelated terminal result",async()=>{
  vi.useFakeTimers();
  mocks.runRecordingReplay.mockResolvedValue(submittedReplay);
  const wrapper=mountView();
  try {
    await flushPromises();await button(wrapper,"运行回放诊断").trigger("click");await flushPromises();
    await vi.advanceTimersByTimeAsync(120000);await flushPromises();
    expect(wrapper.text()).toContain("暂未查到本次回放的终态");
    expect(wrapper.text()).toContain(submittedReplay.request_id);
    expect(mocks.runRecordingReplay).toHaveBeenCalledTimes(1);
  } finally { wrapper.unmount();vi.useRealTimers(); }
});

it("recovers a lost replay response by GET after reload without using another request",async()=>{
  mocks.runRecordingReplay.mockRejectedValue(new HttpError("lost after commit",503));
  let wrapper=mountView();
  try {
    await flushPromises();await button(wrapper,"运行回放诊断").trigger("click");await flushPromises();
    expect(wrapper.get("[role=alert]").text()).toContain("own-request");
    expect(button(wrapper,"运行回放诊断").attributes("disabled")).toBeDefined();
    wrapper.unmount();
    mocks.listRecordingReplays.mockResolvedValue([{...completedReplay,id:"unrelated",request_id:"other"}]);
    wrapper=mountView();await flushPromises();
    expect(wrapper.text()).toContain("own-request");
    expect(wrapper.find(".replay-report").exists()).toBe(false);
    mocks.listRecordingReplays.mockResolvedValue([completedReplay]);
    await button(wrapper,"核对回放结果").trigger("click");await flushPromises();
    expect(wrapper.get(".replay-report").text()).toContain("own-replay");
    expect(button(wrapper,"运行回放诊断").attributes("disabled")).toBeUndefined();
    expect(mocks.runRecordingReplay).toHaveBeenCalledTimes(1);
  } finally { wrapper.unmount(); }
});

it("reuses the original identity only after an explicit retry of a missing replay",async()=>{
  let n=0;
  vi.stubGlobal("crypto",{randomUUID:()=>n++===0?"own-request":"new-request"});
  mocks.runRecordingReplay.mockRejectedValueOnce(new TypeError("response interrupted")).mockResolvedValue(completedReplay);
  const wrapper=mountView();
  try {
    await flushPromises();await button(wrapper,"运行回放诊断").trigger("click");await flushPromises();
    await button(wrapper,"核对回放结果").trigger("click");await flushPromises();
    expect(mocks.runRecordingReplay).toHaveBeenCalledTimes(1);
    await button(wrapper,"用原编号重试回放").trigger("click");await flushPromises();
    expect(mocks.runRecordingReplay).toHaveBeenCalledTimes(2);
    expect(mocks.runRecordingReplay.mock.calls[1]).toEqual(mocks.runRecordingReplay.mock.calls[0]);
    expect(wrapper.get(".replay-report").text()).toContain("own-replay");
  } finally { wrapper.unmount(); }
});

it("keeps a timed out replay bound to its response hash across reload",async()=>{
  vi.useFakeTimers();
  mocks.runRecordingReplay.mockResolvedValue(submittedReplay);
  let wrapper=mountView();
  try {
    await flushPromises();await button(wrapper,"运行回放诊断").trigger("click");await flushPromises();
    await vi.advanceTimersByTimeAsync(120000);await flushPromises();
    wrapper.unmount();
    mocks.listRecordingReplays.mockResolvedValue([{...completedReplay,request_hash:"wrong"}]);
    wrapper=mountView();await flushPromises();
    expect(wrapper.find(".replay-report").exists()).toBe(false);
    expect(button(wrapper,"运行回放诊断").attributes("disabled")).toBeDefined();
    expect(wrapper.text()).toContain("own-request");
    expect(mocks.runRecordingReplay).toHaveBeenCalledTimes(1);
  } finally { wrapper.unmount();vi.useRealTimers(); }
});

it("clears only a definitively rejected new request",async()=>{
  mocks.runRecordingReplay.mockRejectedValue(new HttpError("recording not found",404));
  const wrapper=mountView();
  try {
    await flushPromises();await button(wrapper,"运行回放诊断").trigger("click");await flushPromises();
    expect(wrapper.get("[role=alert]").text()).toContain("recording not found");
    expect(button(wrapper,"运行回放诊断").attributes("disabled")).toBeUndefined();
    expect(window.sessionStorage.length).toBe(0);
  } finally { wrapper.unmount(); }
});

it("hides pending replay identity immediately when switching projects even if the new load fails",async()=>{
  mocks.runRecordingReplay.mockRejectedValue(new HttpError("lost",503));
  const wrapper=mountView();
  try {
    await flushPromises();await button(wrapper,"运行回放诊断").trigger("click");await flushPromises();
    expect(wrapper.text()).toContain("own-request");
    mocks.getProjectOverview.mockRejectedValueOnce(new HttpError("not found",404));
    route.params.projectId="other";await flushPromises();
    expect(wrapper.text()).not.toContain("own-request");
    expect(wrapper.text()).not.toContain("核对回放结果");
    route.params.projectId=id;await flushPromises();
    expect(wrapper.text()).toContain("own-request");
    expect(mocks.runRecordingReplay).toHaveBeenCalledTimes(1);
  } finally { wrapper.unmount(); }
});

it("keeps an unknown creation identity and recovers by GET without an automatic write retry",async()=>{
  mocks.create.mockRejectedValue(new Error("connection closed after submission"));
  mocks.recoverCreation.mockResolvedValue(recorded);
  const wrapper=mountView();
  try {
    await flushPromises();await button(wrapper,"从录制创建场景").trigger("click");await flushPromises();
    expect(mocks.create).toHaveBeenCalledTimes(1);
    const identity=mocks.create.mock.calls[0]![1].request_id;
    expect(wrapper.get("[role=alert]").text()).toContain("connection closed");
    await button(wrapper,"恢复提交").trigger("click");await flushPromises();
    expect(mocks.recoverCreation).toHaveBeenCalledExactlyOnceWith(id,identity);
    expect(mocks.create).toHaveBeenCalledTimes(1);
    expect(wrapper.text()).toContain("已恢复保存结果");
  } finally { wrapper.unmount(); }
});

it("edits real JSON data from a recorded scene and prevents a malformed assertion submission",async()=>{
  const wrapper=mountView();
  try {
    await flushPromises();await wrapper.get("aside button").trigger("click");await flushPromises();
    const label=wrapper.findAll("label").find(n=>n.text().startsWith("业务断言 JSON"))!;
    await label.get("textarea").setValue("invalid json");
    await wrapper.findAll("label").find(n=>n.text().startsWith("本次修改原因"))!.get("input").setValue("实际输入");
    await button(wrapper,"保存新版本").trigger("click");await flushPromises();
    expect(mocks.save).not.toHaveBeenCalled();
    expect(wrapper.find("[role=alert]").exists()).toBe(true);
    await label.get("textarea").setValue(JSON.stringify(recorded.version.content.assertions));
    mocks.save.mockResolvedValue(recorded);
    await button(wrapper,"保存新版本").trigger("click");await flushPromises();
    expect(mocks.save).toHaveBeenCalledTimes(1);
    const saved=mocks.save.mock.calls[0]![2];
    expect(saved.content.steps).toEqual(recorded.version.content.steps);
    expect(saved.content.aliases).toEqual(recorded.version.content.aliases);
    expect(saved.parent_version_id).toBe(recorded.version.id);
  } finally { wrapper.unmount(); }
});

it("discards an earlier project response that finishes after the route switches",async()=>{
  let resolve!:(value:unknown)=>void;
  const old=new Promise(ok=>{resolve=ok});
  mocks.getProjectOverview.mockImplementation((projectId:string)=>projectId===id?old:Promise.resolve({project:{name:"另一个项目",status:"active"}}));
  mocks.list.mockImplementation((projectId:string)=>Promise.resolve({items:projectId===id?[{scene_id:recorded.scene_id,name:"原项目场景"}]:[],has_more:false}));
  const wrapper=mountView();
  try {
    await flushPromises();route.params.projectId="other";await flushPromises();
    expect(wrapper.text()).toContain("另一个项目");
    resolve({project:{name:"原项目",status:"active"}});await flushPromises();
    expect(wrapper.text()).not.toContain("原项目场景");expect(wrapper.text()).toContain("另一个项目");
  } finally { wrapper.unmount(); }
});

it("keeps the editor usable after a confirmed rejected save",async()=>{
  mocks.save.mockRejectedValue(new HttpError("scene has a newer version; reload before saving",409));
  const wrapper=mountView();
  try {
    await flushPromises();await wrapper.get("aside button").trigger("click");await flushPromises();
    await wrapper.findAll("label").find(n=>n.text().startsWith("本次修改原因"))!.get("input").setValue("并发编辑");
    await button(wrapper,"保存新版本").trigger("click");await flushPromises();
    expect(wrapper.get("[role=alert]").text()).toContain("newer version");
    expect(wrapper.find(".pending").exists()).toBe(false);
    expect(wrapper.get("fieldset").attributes("disabled")).toBeUndefined();
  } finally { wrapper.unmount(); }
});

it("restores a submitted edit identity after remount without storing business content or sending another write",async()=>{
  mocks.save.mockRejectedValue(new Error("lost response"));
  let wrapper=mountView();
  try {
    await flushPromises();await wrapper.get("aside button").trigger("click");await flushPromises();
    await wrapper.findAll("label").find(n=>n.text().startsWith("本次修改原因"))!.get("input").setValue("实际编辑");
    await button(wrapper,"保存新版本").trigger("click");await flushPromises();
    const requestId=mocks.save.mock.calls[0]![2].request_id;
    const stored=window.sessionStorage.getItem(`recording-scene-submit:${id}`)!;
    expect(stored).not.toContain("完整输入");expect(stored).not.toContain("content");
    wrapper.unmount();wrapper=mountView();await flushPromises();
    expect(wrapper.text()).toContain(requestId);
    expect(button(wrapper,"使用原身份重试").attributes("disabled")).toBeDefined();
    mocks.recoverVersion.mockResolvedValue(recorded);
    await button(wrapper,"恢复提交").trigger("click");await flushPromises();
    expect(mocks.recoverVersion).toHaveBeenCalledExactlyOnceWith(id,recorded.scene_id,requestId);
    expect(mocks.save).toHaveBeenCalledTimes(1);
  } finally { wrapper.unmount(); }
});

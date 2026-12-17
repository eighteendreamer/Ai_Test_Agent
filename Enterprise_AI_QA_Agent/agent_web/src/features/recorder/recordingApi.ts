/**
 * 录制域 API 封装（P0-10）。
 *
 * 后端契约：src/api/routes/recordings.py
 *   GET  /api/v1/recordings?project_id=&limit=&offset=   → { items, count: total matching sessions }
 *   GET  /api/v1/recordings/{id}                         → 会话 + 事件流
 *   POST /api/v1/recordings/{id}/control                 → 控制条指令
 */

import type { TestCaseRecord, TestCaseVersionRecord } from "../../types";
import { request } from "../../services/http";

export interface RecordingPublic {
  id: string;
  project_id: string;
  name: string;
  entry_url: string;
  driver_kind: string;
  status: string;
  session_id: string | null;
  approval_id: string | null;
  step_count: number;
  created_at: string;
  updated_at: string;
  started_at: string | null;
  ended_at: string | null;
  finalize_metrics: Record<string, unknown>;
  metadata: Record<string, unknown>;
}

export interface RecorderEvent {
  seq: number;
  type: string;
  timestamp: string;
  page: { url?: string; title?: string } & Record<string, unknown>;
  target: {
    locators?: {
      text?: string | null;
      role_name?: { role?: string; name?: string } | null;
      css?: string | null;
      id?: string | null;
    } & Record<string, unknown>;
    tag?: string;
  } & Record<string, unknown> | null;
  pixel: Record<string, unknown> | null;
  value: unknown;
  page_effect: Record<string, unknown>;
  screenshot_ref: string | null;
}

export interface RecordingDetail extends RecordingPublic {
  events: RecorderEvent[];
}

export interface RecordingCaseDraftResponse {
  recording_id: string;
  step_count: number;
  case: TestCaseRecord;
  version: TestCaseVersionRecord;
}

export interface RecordingReplayStep {
  seq: number;
  action: string;
  strategy: string;
  status: "passed" | "failed" | "skipped";
  error: string;
  elapsed_ms: number;
}

export interface RecordingReplayRecord {
  id: string;
  recording_id: string;
  project_id: string;
  request_id: string;
  request_hash: string;
  status: "running" | "completed" | "failed";
  created_at: string;
  finished_at: string | null;
  report: {
    summary: {total: number; passed: number; failed: number; skipped: number; success_rate: number};
    steps: RecordingReplayStep[];
    recovery_required?: {
      status: "required"; seq: number; action: string; reason: string; policy: "stop_without_replay";
    };
  } | null;
  error: string | null;
}

export async function listRecordings(limit = 20, scope: {sessionId?: string; projectId?: string} = {}): Promise<RecordingPublic[]> {
  const query = new URLSearchParams({limit: String(limit)});
  if (scope.sessionId) query.set("session_id", scope.sessionId);
  if (scope.projectId) query.set("project_id", scope.projectId);
  const response = await fetch(`/api/v1/recordings?${query.toString()}`);
  if (!response.ok) {
    throw new Error(`list recordings failed: HTTP ${response.status}`);
  }
  const body = (await response.json()) as { items?: RecordingPublic[] };
  return body.items ?? [];
}

export async function getRecordingDetail(recordingId: string): Promise<RecordingDetail> {
  const response = await fetch(`/api/v1/recordings/${encodeURIComponent(recordingId)}`);
  if (!response.ok) {
    throw new Error(`get recording failed: HTTP ${response.status}`);
  }
  return (await response.json()) as RecordingDetail;
}

export async function createRecordingCaseDraft(
  recordingId: string,
  projectId?: string,
): Promise<RecordingCaseDraftResponse> {
  const query = projectId ? `?project_id=${encodeURIComponent(projectId)}` : "";
  return request<RecordingCaseDraftResponse>(
    `/api/v1/recordings/${encodeURIComponent(recordingId)}/case-draft${query}`,
    { method: "POST" },
  );
}

export function getRecordingCaseDraft(recordingId: string, projectId?: string): Promise<RecordingCaseDraftResponse | null> {
  const query = projectId ? `?project_id=${encodeURIComponent(projectId)}` : "";
  return request(`/api/v1/recordings/${encodeURIComponent(recordingId)}/case-draft${query}`);
}

export function runRecordingReplay(recordingId: string, projectId: string, requestId: string): Promise<RecordingReplayRecord> {
  return request(`/api/v1/recordings/${encodeURIComponent(recordingId)}/replays`, {
    method: "POST",
    body: JSON.stringify({project_id: projectId, request_id: requestId}),
  });
}

export function listRecordingReplays(recordingId: string, projectId: string): Promise<RecordingReplayRecord[]> {
  const query = new URLSearchParams({project_id: projectId});
  return request(`/api/v1/recordings/${encodeURIComponent(recordingId)}/replays?${query.toString()}`);
}

/** 事件条目主标签：优先语义名（text/role name），退化到 css/id。 */
export function recorderEventLabel(event: RecorderEvent): string {
  const locators = event.target?.locators ?? {};
  const text = String(locators.text || "").trim();
  if (text) {
    return text.slice(0, 48);
  }
  const roleName = locators.role_name;
  if (roleName && typeof roleName === "object") {
    const name = String((roleName as { name?: string }).name || "").trim();
    if (name) {
      return name.slice(0, 48);
    }
  }
  const css = String(locators.css || "").trim();
  if (css) {
    return css.slice(0, 48);
  }
  const id = String(locators.id || "").trim();
  if (id) {
    return `#${id}`;
  }
  return String(event.page?.url || event.page?.title || "").slice(0, 64);
}

/** 步骤是否计入用户操作（page_scan 等辅助事件不进时间线主列表）。 */
export function isUserActionEvent(event: RecorderEvent): boolean {
  return [
    "click",
    "dblclick",
    "fill",
    "key",
    "submit",
    "scroll",
    "navigate",
    "file_change",
  ].includes(event.type);
}

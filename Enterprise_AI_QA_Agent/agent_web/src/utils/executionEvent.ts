import type { ExecutionEvent } from "../types";

export function eventTurnId(event: ExecutionEvent): string {
  const topLevel = String(event.turn_id ?? "").trim();
  return topLevel || String(event.payload?.turn_id ?? "").trim();
}

// A single Turn can persist several invocations before its approvals settle.
// Older completion events did not carry a session_status.
export function isCompletedTurn(event: ExecutionEvent): boolean {
  const status = event.payload?.session_status;
  return event.type === "turn.completed" && (status === undefined || status === "completed");
}

type TraceBoundary = "active" | "replying" | "paused" | "interrupted" | "failed" | "complete" | "waiting_approval";

const traceBoundaries = new Map<string, TraceBoundary>([
  ["turn.paused", "paused"],
  ["turn.interrupted", "interrupted"],
  ["turn.failed", "failed"],
  ["turn.resumed", "active"],
  ["tool.execution_started", "active"],
  ["assistant.stream.started", "replying"],
  ["graph.response_ready", "replying"],
  ["graph.execution_completed", "replying"],
]);

export function traceBoundary(event: ExecutionEvent) {
  if (isCompletedTurn(event)) return "complete";
  if (event.type === "turn.completed" && event.payload?.session_status === "waiting_approval") {
    return "waiting_approval";
  }
  return traceBoundaries.get(event.type);
}

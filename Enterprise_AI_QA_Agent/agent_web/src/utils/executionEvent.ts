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

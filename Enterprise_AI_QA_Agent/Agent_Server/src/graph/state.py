from __future__ import annotations

from typing import Any, NotRequired, TypedDict


class AgentGraphState(TypedDict):
    session_id: str
    turn_id: str
    trace_id: str
    user_message: str
    normalized_input: str
    session_mode: str
    runtime_mode: str
    mode_key: str
    message_count: int
    preferred_model: str
    selected_agent_key: str
    selected_agent_name: str
    selected_model_key: str
    selected_model_name: str
    selected_model_provider: str
    requested_skill_keys: list[str]
    resolved_skill_keys: list[str]
    skill_prompt_blocks: list[str]
    memory_hits: list[dict[str, Any]]
    memory_prompt_blocks: list[str]
    test_case_hits: list[dict[str, Any]]
    test_case_prompt_blocks: list[str]
    observation_hits: list[dict[str, Any]]
    observation_prompt_blocks: list[str]
    active_mcp_servers: list[dict[str, Any]]
    mcp_prompt_blocks: list[str]
    available_tool_keys: list[str]
    deferred_tool_keys: list[str]
    model_visible_tool_keys: list[str]
    allowed_tool_keys: list[str]
    approval_required_tool_keys: list[str]
    denied_tool_keys: list[str]
    permission_decisions: list[dict[str, Any]]
    pending_approvals: list[dict[str, Any]]
    plan_steps: list[str]
    system_prompt_sections: list[dict[str, Any]]
    runtime_message_sections: list[dict[str, Any]]
    system_prompt: str
    runtime_messages: list[dict[str, Any]]
    framework_messages: NotRequired[list[dict[str, Any]]]
    model_request_payload: dict[str, Any]
    model_response_summary: dict[str, Any]
    model_response_text: str
    turn_token_usage: dict[str, Any]
    model_context_window: int
    model_call_count: NotRequired[int]
    assistant_tool_call_message: dict[str, Any]
    model_tool_calls: list[dict[str, Any]]
    tool_results: list[dict[str, Any]]
    tool_messages: list[dict[str, Any]]
    worker_dispatches: list[dict[str, Any]]
    context_bundle: dict[str, Any]
    event_log: list[dict[str, Any]]
    final_response: str
    pending_turn: dict[str, Any]
    control_state: str
    interrupt_requested: bool
    interrupt_reason: str
    loop_iteration: int
    max_iterations: int
    continue_loop: bool
    termination_reason: str
    resume_at: NotRequired[str]
    pause_requested: NotRequired[bool]
    pause_reason: NotRequired[str]

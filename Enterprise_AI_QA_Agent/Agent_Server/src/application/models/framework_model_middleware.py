"""One official-model request wrapper shared by framework graph builders."""
from __future__ import annotations

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.structured_output import AutoStrategy, ProviderStrategy, ToolStrategy
from langchain_core.utils.function_calling import convert_to_openai_tool

from src.application.models.framework_model_observation import observe_framework_model
from src.application.models.framework_model_call_policy import (
    graph_branch_lineage, graph_model_logical_call_id,
)


class FrameworkModelCallMiddleware(AgentMiddleware):
    def __init__(self, *, policy, owner, model_key, branch_name=None, completed_response=None, ready_call=None):
        if completed_response is not None and ready_call is not None:
            raise ValueError("A model middleware cannot select both ready and completed calls")
        self._policy, self._owner, self._model_key, self._branch_name = policy, owner, model_key, branch_name
        self._completed_response = completed_response
        self._ready_call = ready_call
        self._root_selection_consumed = False

    def selection_for(self, execution_info):
        """Resolve the one model selection shared by graph and summary middleware."""
        selected = self._ready_call if self._ready_call is not None else self._completed_response
        # The first root call must prove the frozen request before any later
        # position may send. Child middleware also sees unrelated siblings,
        # so it always selects by the exact native position.
        if selected is not None and (self._branch_name is not None or self._root_selection_consumed):
            branch_id, _ = graph_branch_lineage(
                branch_name=self._branch_name, checkpoint_namespace=execution_info.checkpoint_ns)
            purpose = "subagent" if self._branch_name is not None else "agent"
            logical = graph_model_logical_call_id(self._owner.binding, branch_id=branch_id,
                checkpoint_namespace=execution_info.checkpoint_ns, task_id=execution_info.task_id, purpose=purpose)
            if logical != selected.intent.logical_call_id:
                selected = None
        return selected

    async def awrap_model_call(self, request, handler):
        messages = ([request.system_message] if request.system_message is not None else []) + list(request.messages)
        options = {**request.model_settings, "tool_choice": request.tool_choice}
        if request.response_format is not None:
            strategy = request.response_format
            if isinstance(strategy, ProviderStrategy):
                options["structured_output"] = strategy.to_model_kwargs()
            else:
                normalized = (strategy if isinstance(strategy, ToolStrategy) else
                    ToolStrategy(strategy.schema if isinstance(strategy, AutoStrategy) else strategy))
                options["structured_output"] = {"strategy": type(strategy).__name__, "schemas": [
                    {"name": spec.name, "description": spec.description, "schema": spec.json_schema}
                    for spec in normalized.schema_specs]}
        execution_info = request.runtime.execution_info
        selected = self.selection_for(execution_info)
        # A parent observer can describe a different physical request. Bind one
        # fresh observer per graph call; the policy still owns send permission.
        async with observe_framework_model(request.model,
                logical_call_id=f"graph:{self._owner.task_id}:{execution_info.checkpoint_ns}",
                transport=self._policy.model_transport(self._model_key)) as model:
            request = request.override(model=model)
            result = await self._policy.invoke(owner=self._owner, model=model, model_key=self._model_key,
                execution_info=execution_info, branch_name=self._branch_name,
                purpose="subagent" if self._branch_name is not None else "agent", messages=messages,
                tools=[convert_to_openai_tool(tool) for tool in request.tools], options=options,
                send=lambda: handler(request),
                **({"ready_call" if self._ready_call is not None else "completed_response": selected}
                    if selected is not None else {}))
            if selected is not None and self._branch_name is None:
                self._root_selection_consumed = True
            return result
